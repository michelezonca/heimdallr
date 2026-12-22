"""The approval desk: what the user must see before it goes through.

Two independent switches, kept across restarts:
    output    text from the remote machine waits here before the agent gets it
    commands  actions of the agent wait here before they happen
"""

import asyncio
import itertools
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .session import SessionError

# MCP clients give up on slow calls, often after 60 s. An output that is not approved
# in this time stays on the desk, and the agent collects it with another call.
OUTPUT_WAIT = 45
# A command is dropped instead: it must not run later, with nobody expecting it.
COMMAND_WAIT = 600


def settings_path() -> Path:
    config = os.environ.get("XDG_CONFIG_HOME") or Path("~/.config").expanduser()
    return Path(config) / "heimdallr" / "settings.json"


def _load() -> dict[str, bool]:
    try:
        saved = json.loads(settings_path().read_text())
        return {key: saved[key] is not False for key in ("output", "commands")}
    except (OSError, ValueError, KeyError, TypeError):
        return {"output": True, "commands": True}  # unreadable: err on the safe side


@dataclass
class Item:
    n: int
    session: str
    kind: str  # "output" or "command"
    action: str
    detail: str
    text: str
    # The text to let through, or None for a refusal.
    decision: asyncio.Future = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )

    def public(self) -> dict:
        names = ("n", "session", "kind", "action", "detail", "text")
        return {name: getattr(self, name) for name in names}


class Desk:
    def __init__(self, emit: Callable[[dict], None]) -> None:
        self.settings = _load()
        self.waiters: set[asyncio.Task] = set()
        self._emit = emit
        self._items: dict[int, Item] = {}
        self._numbers = itertools.count(1)

    # -- the agent's side --------------------------------------------------

    async def ask(self, session: str, action: str, detail: str) -> None:
        """Return if the action may go ahead, raise if not."""
        if not self.settings["commands"]:
            return
        item = self._put(session, "command", action, detail, "")
        try:
            if not await self._decided(item, COMMAND_WAIT):
                raise SessionError("the user did not answer the approval request; nothing was done")
            if item.decision.result() is None:
                raise SessionError("the user declined this action")
        finally:
            self._drop(item)

    async def deliver(self, session: str, action: str, detail: str, text: str) -> dict:
        """What the agent gets in place of this text."""
        if not self.settings["output"] or not text.strip():
            return {"output": text, "review": None}
        return await self._collect(self._put(session, "output", action, detail, text))

    async def collect_held(self, session: str) -> dict | None:
        held = self._held(session)
        return await self._collect(held) if held else None

    def check_nothing_held(self, session: str) -> None:
        if self._held(session):
            raise SessionError(
                "an earlier output of this session awaits the user's approval: "
                "collect it with ssh_read first"
            )

    def _held(self, session: str) -> Item | None:
        items = self._items.values()
        return next((i for i in items if i.session == session and i.kind == "output"), None)

    async def _collect(self, item: Item) -> dict:
        if not await self._decided(item, OUTPUT_WAIT):
            return {"output": "", "review": "pending"}
        self._drop(item)
        text = item.decision.result()
        if text is None:
            return {"output": "", "review": "withheld"}
        return {"output": text, "review": None if text == item.text else "edited"}

    async def _decided(self, item: Item, timeout: float) -> bool:
        task = asyncio.current_task()
        self.waiters.add(task)
        try:
            await asyncio.wait([item.decision], timeout=timeout)
        finally:
            self.waiters.discard(task)
        return item.decision.done()

    def _put(self, session: str, kind: str, action: str, detail: str, text: str) -> Item:
        item = Item(next(self._numbers), session, kind, action, detail, text)
        self._items[item.n] = item
        self._emit({"event": "approval", "item": item.public()})
        return item

    def _drop(self, item: Item) -> None:
        self._items.pop(item.n, None)
        if not item.decision.done():
            item.decision.set_result(None)
            self._emit({"event": "decided", "n": item.n})

    # -- the user's side ---------------------------------------------------

    def configure(self, output: bool, commands: bool) -> None:
        self.settings = {"output": bool(output), "commands": bool(commands)}
        self._emit({"event": "review", "settings": self.settings})
        path = settings_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(self.settings))
        except OSError as error:
            raise SessionError(f"active now, but not saved for next time: {error}") from None

    def waiting(self) -> list[dict]:
        return [item.public() for item in self._items.values() if not item.decision.done()]

    def decide(self, n: int, approve: bool, text: str | None) -> str | None:
        item = self._items.get(n)
        if item is None or item.decision.done():
            raise SessionError("this request is no longer waiting")
        allowed = item.text if text is None or item.kind == "command" else text
        item.decision.set_result(allowed if approve else None)
        self._emit({"event": "decided", "n": n})
        if item.kind == "output" and (not approve or allowed != item.text):
            return item.session
        return None

    def forget(self, session: str) -> None:
        for item in [i for i in self._items.values() if i.session == session]:
            self._drop(item)
