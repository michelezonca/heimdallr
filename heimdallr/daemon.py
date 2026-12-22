"""The daemon: owns the SSH sessions, so that they outlive agents and windows.

Protocol, on a Unix socket only this user can open: one JSON object per line.
    -> {"id": 1, "op": "run", "session": "web-1", "command": "ls"}
    <- {"id": 1, "result": {...}}   or   {"id": 1, "error": "..."}
After "subscribe", events arrive too: {"event": "output", "id": ..., "data": base64}
"""

import asyncio
import base64
import contextlib
import fcntl
import glob
import inspect
import itertools
import json
import os
import re
import signal
import time
from collections import deque
from pathlib import Path

from . import text as texts
from .client import socket_path
from .review import Desk
from .session import Session, SessionError

LINE_LIMIT = 8 * 1024 * 1024
MAX_UNSENT = 32 * 1024 * 1024  # a window this far behind is dropped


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
        self.subscribers: set[asyncio.StreamWriter] = set()
        self.activity: deque[dict] = deque(maxlen=500)
        self._numbers = itertools.count(1)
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

    async def op_connect(
        self, host, user=None, port=None, integrate=True, wait=20, by_user=False
    ) -> dict:
        base = re.sub(r"[^\w.-]", "", host) or "host"
        sid = next(s for n in itertools.count(1) if not self._taken(s := f"{base}-{n}"))
        session = Session(sid, host, user, port, integrate, self.emit)
        self.sessions[sid] = session
        self.emit({"event": "session", "session": session.info()})
        target = f"{user}@{host}" if user else host
        return await self._open(session, "connect", target, wait, by_user)

    async def op_reconnect(self, session, wait=20, by_user=False) -> dict:
        target = self._session(session)
        if not by_user:
            self.desk.check_nothing_held(target.id)
        return await self._open(target, "reconnect", target.host, wait, by_user)

    async def _open(self, session, action, detail, wait, by_user) -> dict:
        with self.record(session, action, detail, by_user):
            if not by_user:
                try:
                    await self.desk.ask(session.id, action, detail)
                except (SessionError, asyncio.CancelledError):
                    session.set_state("closed")
                    raise
            session.start()
            await asyncio.sleep(0)  # let it leave the "closed" state
            await session.settled(wait)
        if by_user:
            return session.info()
        output = texts.shorten(await session.read(0), 30_000)
        return session.info() | await self.desk.deliver(session.id, action, detail, output)

    async def op_run(self, session, command, timeout=60, max_chars=30_000) -> dict:
        target = self._session(session)
        with self.record(target, "run", command) as entry:
            target.check_agent()
            self.desk.check_nothing_held(target.id)
            await self.desk.ask(target.id, "run", command)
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
        return await self.desk.deliver(target.id, "run", command, output)

    async def op_send(self, session, text="", keys=(), wait=2, max_chars=30_000) -> dict:
        target = self._session(session)
        detail = " ".join([*([text] if text else []), *(f"<{key}>" for key in keys)])
        with self.record(target, "send", detail):
            target.check_agent()
            self.desk.check_nothing_held(target.id)
            await self.desk.ask(target.id, "send", detail)
            output = await target.send(text, list(keys), wait)
        output = texts.shorten(output, max_chars)
        delivered = await self.desk.deliver(target.id, "send", detail, output)
        return delivered | {"state": target.state}

    async def op_read(self, session, wait=2, max_chars=30_000) -> dict:
        target = self._session(session)
        delivered = await self.desk.collect_held(target.id)
        if delivered is None:
            output = texts.shorten(await target.read(wait), max_chars)
            delivered = await self.desk.deliver(target.id, "read", "", output)
        return delivered | {"state": target.state}

    async def op_screen(self, session) -> dict:
        target = self._session(session)
        self.desk.check_nothing_held(target.id)
        delivered = await self.desk.deliver(target.id, "screen", "", target.screen())
        return delivered | {"state": target.state}

    async def op_integrate(self, session) -> dict:
        target = self._session(session)
        with self.record(target, "integrate", ""):
            target.check_agent()
            await self.desk.ask(target.id, "integrate", "")
            await target.integrate()
            return target.info()

    async def op_close(self, session, by_user=False) -> dict:
        """Close it; if it is closed already, forget it."""
        target = self._session(session)
        if target.paused and not by_user:
            raise SessionError("the user has paused the agent on this session")
        if target.state == "closed":
            del self.sessions[target.id]
            self.desk.forget(target.id)
            self.emit({"event": "removed", "id": target.id})
            return {"state": "removed"}
        with self.record(target, "close", "", by_user):
            if not by_user:
                await self.desk.ask(target.id, "close", "")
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

    def op_review(self, output, commands) -> None:
        self.desk.configure(output, commands)

    def op_decide(self, n, approve, text=None) -> None:
        self.desk.decide(n, approve, text)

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

    async def _answer(self, line: bytes, writer: asyncio.StreamWriter) -> None:
        request_id = None
        try:
            request = json.loads(line)
            request_id = request.pop("id", None)
            op = request.pop("op")
            if op == "subscribe":
                result = self._subscribe(writer)
            else:
                method = getattr(self, f"op_{op}", None)
                if method is None:
                    raise SessionError(f"unknown operation {op!r}")
                result = method(**request)
                if inspect.isawaitable(result):
                    result = await result
            reply = {"id": request_id, "result": result}
        except SessionError as error:
            reply = {"id": request_id, "error": str(error)}
        except Exception as error:
            reply = {"id": request_id, "error": f"{type(error).__name__}: {error}"}
        writer.write(json.dumps(reply).encode() + b"\n")

    async def serve_client(self, reader, writer) -> None:
        tasks: set[asyncio.Task] = set()
        try:
            while line := await reader.readline():
                # Tasks start in creation order, so keystrokes stay in order.
                task = asyncio.create_task(self._answer(line, writer))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        except (ConnectionError, ValueError):
            pass
        finally:
            self.subscribers.discard(writer)
            for task in tasks & self.desk.waiters:
                task.cancel()  # nobody is there any more to get the answer
            writer.close()

    async def main(self) -> None:
        path = socket_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(path.with_suffix(".lock"), "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # another daemon is already serving
            path.unlink(missing_ok=True)
            os.umask(0o077)
            server = await asyncio.start_unix_server(self.serve_client, path, limit=LINE_LIMIT)
            stop = asyncio.Event()
            for signum in (signal.SIGTERM, signal.SIGINT):
                asyncio.get_running_loop().add_signal_handler(signum, stop.set)
            await stop.wait()
            server.close()
            await asyncio.gather(*(s.close() for s in self.sessions.values()))
            path.unlink(missing_ok=True)


def run() -> None:
    asyncio.run(Daemon().main())
