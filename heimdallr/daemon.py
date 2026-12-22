"""The daemon: owns the SSH sessions, so that they outlive agents and windows.

Protocol, on private Unix sockets for MCP and the operator: one JSON object per line.
    -> {"id": 1, "op": "run", "session": "web-1", "command": "ls"}
    <- {"id": 1, "result": {...}}   or   {"id": 1, "error": "..."}
After "subscribe", events arrive too: {"event": "output", "id": ..., "data": base64}
"""

import asyncio
import base64
import contextlib
import fcntl
import functools
import glob
import inspect
import itertools
import json
import os
import re
import signal
import stat
import time
from collections import deque
from pathlib import Path

from . import text as texts
from .client import DaemonError, check_runtime, check_socket, same_user, socket_path
from .review import Desk
from .session import Session, SessionError

LINE_LIMIT = 8 * 1024 * 1024
MAX_UNSENT = 32 * 1024 * 1024  # a window this far behind is dropped
AGENT_OPS = {
    "hosts", "list", "connect", "reconnect", "run", "send", "read", "screen", "integrate", "close",
}
OPERATOR_ACTIONS = {"connect", "reconnect", "close"}
OPERATOR_OPS = OPERATOR_ACTIONS | {
    "hosts", "input", "resize", "pause", "rename", "privacy", "review", "decide",
}


def ssh_config_hosts(path: Path = Path("~/.ssh/config"), depth: int = 0) -> list[str]:
    """Host aliases from the user's ssh configuration."""
    hosts: list[str] = []
    try:
        lines = path.expanduser().read_text(errors="replace").splitlines()
    except OSError:
        return hosts
    for line in lines:
        match = re.match(r"\s*(host|include)(?:\s*=\s*|\s+)(.+)", line, re.I)
        if not match:
            continue
        words = [word.strip('"') for word in match[2].split()]
        if match[1].lower() == "host":
            hosts += [word for word in words if not re.search(r"[*?!]", word)]
        elif depth < 8:
            for word in words:
                pattern = Path("~/.ssh").expanduser() / Path(word).expanduser()
                for name in sorted(glob.glob(str(pattern))):
                    hosts += ssh_config_hosts(Path(name), depth + 1)
    return list(dict.fromkeys(hosts))


class Daemon:
    def __init__(self) -> None:
        self.sessions: dict[str, Session] = {}
        self.clients: set[asyncio.StreamWriter] = set()
        self.subscribers: set[asyncio.StreamWriter] = set()
        self.activity: deque[dict] = deque(maxlen=500)
        self._numbers = itertools.count(1)
        self._agent_requests: set[str] = set()
        self._stopping = False
        self.desk = Desk(self.emit)

    # -- events ------------------------------------------------------------

    def emit(self, event: dict) -> None:
        if not self.subscribers:
            return
        if isinstance(event.get("data"), bytes):
            event = event | {"data": base64.b64encode(event["data"]).decode()}
        line = json.dumps(event).encode() + b"\n"
        for writer in list(self.subscribers):
            if writer.transport.get_write_buffer_size() > MAX_UNSENT:
                self.subscribers.discard(writer)
                writer.transport.abort()
            else:
                writer.write(line)

    @contextlib.contextmanager
    def record(self, session: Session, action: str, detail: str, by_user: bool = False):
        """List something the agent does in the window's activity panel."""
        if by_user:
            yield {}
            return
        entry = {
            "n": next(self._numbers),
            "session": session.id,
            "time": time.time(),
            "action": action,
            "detail": detail,
            "status": "running",
        }
        self.activity.append(entry)
        self.emit({"event": "activity", "entry": entry})
        try:
            yield entry
            if entry["status"] == "running":
                entry["status"] = "done"
        except SessionError as error:
            entry["status"] = "refused"
            entry["error"] = str(error)
            raise
        except asyncio.CancelledError:
            entry["status"] = "refused"
            entry["error"] = "the agent stopped waiting"
            raise
        finally:
            entry["seconds"] = round(time.time() - entry["time"], 1)
            self.emit({"event": "activity", "entry": entry})

    # -- operations: the agent's -------------------------------------------

    def _session(self, sid: str) -> Session:
        """Find a session by its id, or by the name the user gave it."""
        if sid in self.sessions:
            return self.sessions[sid]
        for session in self.sessions.values():
            if sid and session.name == sid:
                return session
        known = ", ".join(self.sessions) or "none"
        raise SessionError(f"no session {sid!r}; open sessions: {known}")

    def _taken(self, name: str) -> bool:
        return name in self.sessions or any(s.name == name for s in self.sessions.values())

    def op_hosts(self) -> list[str]:
        return ssh_config_hosts()

    def op_list(self) -> list[dict]:
        return [session.info() for session in self.sessions.values()]

    @contextlib.contextmanager
    def _agent_request(self, sid: str):
        if sid in self._agent_requests:
            raise SessionError("another agent request is using this session")
        self._agent_requests.add(sid)
        try:
            yield
        finally:
            self._agent_requests.discard(sid)

    async def _deliver(self, session: Session, action: str, output: str, revision: int) -> dict:
        if session.private or revision != session.privacy_revision:
            return {"output": "", "review": "withheld"}
        return await self.desk.deliver(session.id, action, "", output)

    async def op_connect(
        self, host, user=None, port=None, integrate=True, wait=20, by_user=False
    ) -> dict:
        base = re.sub(r"[^\w.-]", "", host) or "host"
        sid = next(
            sid for n in itertools.count(1)
            if not self._taken(sid := f"{base}-{n}") and sid not in self._agent_requests
        )
        session = Session(sid, host, user, port, integrate, self.emit)
        self.sessions[sid] = session
        self.emit({"event": "session", "session": session.info()})
        target = f"{user}@{host}" if user else host
        guard = contextlib.nullcontext() if by_user else self._agent_request(sid)
        with guard:
            return await self._open(session, "connect", target, wait, by_user)

    async def op_reconnect(self, session, wait=20, by_user=False) -> dict:
        target = self._session(session)
        if not by_user:
            target.check_unpaused()
            self.desk.check_nothing_held(target.id)
        if target.state != "closed":
            raise SessionError("the session is already open")
        return await self._open(target, "reconnect", target.host, wait, by_user)

    async def _open(self, session, action, detail, wait, by_user) -> dict:
        revision = session.privacy_revision
        with self.record(session, action, detail, by_user):
            if not by_user:
                try:
                    await self.desk.ask(session.id, action, detail)
                    session.check_unpaused(revision)
                except (SessionError, asyncio.CancelledError):
                    if action == "connect":
                        session.set_state("closed")
                    raise
            if self.sessions.get(session.id) is not session or (
                action == "connect" and session.state == "closed"
            ):
                raise SessionError("the operator closed this session")
            session.start()
            await asyncio.sleep(0)  # let it leave the "closed" state
            await session.settled(wait)
        if by_user:
            return session.info()
        output = texts.shorten(await session.read(0), 30_000)
        return session.info() | await self._deliver(session, action, output, revision)

    async def op_run(self, session, command, timeout=60, max_chars=30_000) -> dict:
        target = self._session(session)
        revision = target.privacy_revision
        with self.record(target, "run", "") as entry:
            target.check_agent()
            self.desk.check_nothing_held(target.id)
            await self.desk.ask(target.id, "run", command)
            target.check_unpaused(revision)
            result = await target.run(command, timeout)
            entry["exit_code"] = result["exit_code"]
            if result["running"]:
                entry["status"] = "timeout"
        if result["running"]:
            status = f"[still running after {timeout:g} s]"
        elif result["exit_code"] is None:
            status = "[exit code unknown]"
        else:
            status = f"[exit code {result['exit_code']}]"
        output = texts.shorten(result["output"].rstrip("\n"), max_chars)
        output = f"{output}\n{status}" if output else status
        return await self._deliver(target, "run", output, revision)

    async def op_send(self, session, text="", keys=(), wait=2, max_chars=30_000) -> dict:
        target = self._session(session)
        revision = target.privacy_revision
        detail = " ".join([*([text] if text else []), *(f"<{key}>" for key in keys)])
        with self.record(target, "send", ""):
            target.check_agent()
            self.desk.check_nothing_held(target.id)
            await self.desk.ask(target.id, "send", detail)
            target.check_unpaused(revision)
            output = await target.send(text, list(keys), wait)
        output = texts.shorten(output, max_chars)
        delivered = await self._deliver(target, "send", output, revision)
        return delivered | {"state": target.state}

    async def op_read(self, session, wait=2, max_chars=30_000) -> dict:
        target = self._session(session)
        target.check_public()
        revision = target.privacy_revision
        delivered = await self.desk.collect_held(target.id)
        if delivered is None:
            output = texts.shorten(await target.read(wait), max_chars)
            delivered = await self._deliver(target, "read", output, revision)
        return delivered | {"state": target.state}

    async def op_screen(self, session) -> dict:
        target = self._session(session)
        target.check_public()
        self.desk.check_nothing_held(target.id)
        delivered = await self._deliver(target, "screen", target.screen(), target.privacy_revision)
        return delivered | {"state": target.state}

    async def op_integrate(self, session) -> dict:
        target = self._session(session)
        revision = target.privacy_revision
        with self.record(target, "integrate", ""):
            target.check_agent()
            self.desk.check_nothing_held(target.id)
            await self.desk.ask(target.id, "integrate", "")
            target.check_unpaused(revision)
            await target.integrate()
            return target.info()

    async def op_close(self, session, by_user=False) -> dict:
        """Close it; if it is closed already, forget it."""
        target = self._session(session)
        revision = target.privacy_revision
        with self.record(target, "close", "", by_user):
            if not by_user:
                target.check_unpaused()
                await self.desk.ask(target.id, "close", "")
                target.check_unpaused(revision)
            if self.sessions.get(target.id) is not target:
                return {"state": "removed"}
            if target.state == "closed":
                del self.sessions[target.id]
                self.desk.forget(target.id)
                self.emit({"event": "removed", "id": target.id})
                return {"state": "removed"}
            await target.close()
        return {"state": target.state}

    # -- operations: the user's, from the window ---------------------------

    def op_input(self, session, data) -> None:
        self._session(session).write(base64.b64decode(data))

    def op_resize(self, session, cols, rows) -> None:
        self._session(session).resize(cols, rows)

    def op_pause(self, session, paused) -> None:
        target = self._session(session)
        target.paused = bool(paused)
        self.emit({"event": "session", "session": target.info()})

    def op_rename(self, session, name) -> None:
        """An empty name goes back to the id."""
        target = self._session(session)
        name = " ".join(name.split())
        if len(name) > 60 or not name.isprintable():
            raise SessionError("a name has at most 60 characters, all printable")
        if name == target.id:
            name = ""
        if name and name != target.name and self._taken(name):
            raise SessionError(f"another session is already called {name!r}")
        target.name = name
        self.emit({"event": "session", "session": target.info()})

    def op_privacy(self, session, enabled) -> None:
        target = self._session(session)
        if enabled:
            self.desk.forget(target.id)
        target.set_private(bool(enabled))

    def op_review(self, output, commands) -> None:
        self.desk.configure(output, commands)

    def op_decide(self, n, approve, text=None) -> None:
        if (sid := self.desk.decide(n, approve, text)) is not None:
            self._session(sid).discard_agent_output()

    # -- connections -------------------------------------------------------

    def _subscribe(self, writer: asyncio.StreamWriter) -> dict:
        self.subscribers.add(writer)
        return {
            "sessions": [
                s.info() | {"backlog": base64.b64encode(s.backlog()).decode()}
                for s in self.sessions.values()
            ],
            "activity": list(self.activity),
            "review": self.desk.settings,
            "approvals": self.desk.waiting(),
        }

    async def _answer(self, line: bytes, writer: asyncio.StreamWriter, operator: bool) -> None:
        request_id = None
        try:
            request = json.loads(line)
            request_id = request.pop("id", None)
            op = request.pop("op")
            if operator and op == "subscribe":
                result = self._subscribe(writer)
            else:
                if op not in (OPERATOR_OPS if operator else AGENT_OPS) or "by_user" in request:
                    raise SessionError(f"operation {op!r} is unavailable on this socket")
                if operator and op in OPERATOR_ACTIONS:
                    request["by_user"] = True
                method = getattr(self, f"op_{op}")
                sid = request.get("session")
                if isinstance(sid, str) and not operator:
                    sid = self._session(sid).id  # a name must not get around the guard
                guard = (
                    self._agent_request(sid)
                    if isinstance(sid, str) and not operator
                    else contextlib.nullcontext()
                )
                with guard:
                    result = method(**request)
                    if inspect.isawaitable(result):
                        result = await result
            reply = {"id": request_id, "result": result}
        except SessionError as error:
            reply = {"id": request_id, "error": str(error)}
        except Exception as error:
            reply = {"id": request_id, "error": f"{type(error).__name__}: {error}"}
        writer.write(json.dumps(reply).encode() + b"\n")

    async def serve_client(self, reader, writer, *, operator: bool = False) -> None:
        tasks: set[asyncio.Task] = set()
        try:
            if self._stopping or not same_user(writer.get_extra_info("socket")):
                return
            self.clients.add(writer)
            while line := await reader.readline():
                # Tasks start in creation order, so keystrokes stay in order.
                task = asyncio.create_task(self._answer(line, writer, operator))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        except (ConnectionError, ValueError):
            pass
        finally:
            self.clients.discard(writer)
            self.subscribers.discard(writer)
            for task in tasks if not operator else tasks & self.desk.waiters:
                task.cancel()  # nobody is there any more to get the answer
            writer.close()

    async def main(self) -> None:
        agent_path, operator_path = socket_path(), socket_path(operator=True)
        os.umask(0o077)
        check_runtime(agent_path.parent, create=True)
        lock_path = agent_path.with_name("daemon.lock")
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(lock_path, flags, 0o600), "r+") as lock:
            info = os.fstat(lock.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise DaemonError(f"unsafe daemon lock: {lock_path}")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # another daemon is already serving
            os.fchmod(lock.fileno(), 0o600)
            for path in (agent_path, operator_path):
                try:
                    check_socket(path)
                except FileNotFoundError:
                    continue
                path.unlink()
            stop = asyncio.Event()
            for signum in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(signum, stop.set)
            async with contextlib.AsyncExitStack() as stack:
                for path, operator in ((operator_path, True), (agent_path, False)):
                    handler = functools.partial(self.serve_client, operator=operator)
                    server = await asyncio.start_unix_server(handler, path, limit=LINE_LIMIT)
                    stack.callback(path.unlink, missing_ok=True)
                    await stack.enter_async_context(server)
                await stop.wait()
                self._stopping = True
                for writer in self.clients:
                    writer.transport.abort()
            await asyncio.gather(*(s.close() for s in self.sessions.values()))


def run() -> None:
    asyncio.run(Daemon().main())
