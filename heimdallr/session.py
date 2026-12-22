"""One SSH session: the system's own ssh client on a pseudo-terminal."""

import asyncio
import contextlib
import fcntl
import os
import pty
import re
import secrets
import struct
import termios
import time
from collections.abc import Callable

from . import shell, text

BACKLOG = 2 * 1024 * 1024  # raw output kept per session
CAPTURE = 4 * 1024 * 1024  # raw output kept per command
SCREEN_TAIL = 256 * 1024  # enough to redraw a full-screen program
RECONNECT_DELAYS = (1, 2, 5, 10, 20, 30, 60, 60)

KEYS = {
    "enter": "\r", "tab": "\t", "esc": "\x1b", "backspace": "\x7f", "space": " ",
    "up": "\x1b[A", "down": "\x1b[B", "right": "\x1b[C", "left": "\x1b[D",
    "home": "\x1b[H", "end": "\x1b[F", "delete": "\x1b[3~",
    "pageup": "\x1b[5~", "pagedown": "\x1b[6~",
    **{f"ctrl-{c}": chr(ord(c) - 96) for c in "abcdefghijklmnopqrstuvwxyz"},
    "ctrl-\\": "\x1c",
}  # fmt: skip


class SessionError(Exception):
    """A problem to report to the caller, in words."""


def _become_terminal_owner() -> None:
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


class Session:
    """States:

    connecting  ssh is running, authentication is not over (only the user may type)
    starting    authenticated, installing the shell integration
    idle        at a prompt
    busy        a command is running
    raw         connected, but without shell integration
    waiting     connection lost, will retry
    closed      ssh ended
    """

    def __init__(
        self,
        sid: str,
        host: str,
        user: str | None,
        port: int | None,
        integrate: bool,
        emit: Callable[[dict], None],
    ) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_\[][\w.:%\[\]-]*", host):
            raise SessionError(f"invalid host: {host!r}")
        if user is not None and not re.fullmatch(r"[A-Za-z0-9_][\w.@\\$-]*", user):
            raise SessionError(f"invalid user: {user!r}")
        self.id = sid
        self.name = ""  # given by the user; the id never changes
        self.host = host
        self.user = user
        self.port = port
        self.state = "connecting"
        self.paused = False
        self.private = False
        self.privacy_revision = 0
        self._wants_integration = integrate
        self._emit = emit
        self._cols, self._rows = 120, 32
        self._backlog = bytearray()
        self._agent_backlog = bytearray()
        self._total = 0  # bytes ever received
        self._agent_total = 0
        self._agent_seen = 0  # how many of them the agent has read
        self._last_output = 0.0
        self._waiters: list[asyncio.Future] = []
        self._agent_lock = asyncio.Lock()
        self._master = -1
        self._unsent = bytearray()
        self._process: asyncio.subprocess.Process | None = None
        self._supervisor: asyncio.Task | None = None
        self._installer: asyncio.Task | None = None
        self._hidden: bytearray | None = None  # output withheld while integrating
        self._kind = 0
        self._capture: bytearray | None = None
        self._capture_marked = False
        self._result: asyncio.Future | None = None
        self._closing = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._supervisor and not self._supervisor.done():
            raise SessionError("the session is already open")
        self._closing = False
        self._supervisor = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        """Run ssh, and run it again when an established connection drops."""
        attempts = 0
        established = False
        while True:
            self._was_up = False
            try:
                status = await self._run_ssh()
            except (OSError, SessionError) as error:
                self._notice(str(error))
                status = 255
            if self._was_up:
                established, attempts = True, 0
            # 255 is ssh's own failure; anything else is the remote shell's status.
            retry = established and status == 255 and not self._closing
            if not retry or attempts == len(RECONNECT_DELAYS):
                break
            delay = RECONNECT_DELAYS[attempts]
            attempts += 1
            self._notice(f"connection lost, retrying in {delay} s")
            self.set_state("waiting")
            await asyncio.sleep(delay)
        self._notice(f"session closed (exit code {status})")
        self.set_state("closed")

    async def _run_ssh(self) -> int:
        self._token = secrets.token_hex(8)
        self._marks = shell.MarkParser(self._token)
        self._kind = 0
        self.set_state("connecting")
        options = [
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
            "-o", "ConnectTimeout=20",
            # A shared connection would skip LocalCommand.
            "-o", "ControlMaster=no",
            "-o", "ControlPath=none",
            "-o", "PermitLocalCommand=yes",
            "-o", f"LocalCommand={shell.local_command(self._token)}",
        ]  # fmt: skip
        target = []
        if self.port:
            target += ["-p", str(self.port)]
        if self.user:
            target += ["-l", self.user]
        target += ["--", self.host]
        # Preserve a profile which requires a key to be known in advance.
        config = await asyncio.create_subprocess_exec(
            "ssh", "-G", *target, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(config.communicate(), 20)
        except TimeoutError:
            raise SessionError("timed out reading the OpenSSH configuration") from None
        finally:
            if config.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    config.kill()
                await config.wait()
        if config.returncode:
            raise SessionError("could not read the OpenSSH configuration")
        known_only = any(
            line in (b"stricthostkeychecking true", b"stricthostkeychecking yes")
            for line in stdout.splitlines()
        )
        checking = "yes" if known_only else "ask"
        argv = [
            "ssh", "-tt", "-o", f"StrictHostKeyChecking={checking}", "-o", "VerifyHostKeyDNS=no",
            *options, *target,
        ]
        env = os.environ | {
            "TERM": "xterm-256color",
            "SSH_ASKPASS_REQUIRE": "never",  # questions belong in the terminal
        }
        master, slave = pty.openpty()
        try:
            self._master = master
            self._apply_size()
            os.set_blocking(master, False)
            self._process = await asyncio.create_subprocess_exec(
                *argv, stdin=slave, stdout=slave, stderr=slave, env=env,
                start_new_session=True, preexec_fn=_become_terminal_owner,
            )  # fmt: skip
        except BaseException:
            self._master = -1
            os.close(master)
            raise
        finally:
            os.close(slave)
        loop = asyncio.get_running_loop()
        loop.add_reader(master, self._readable)
        try:
            status = await self._process.wait()
            while self._readable():
                pass
            return status
        finally:
            loop.remove_reader(master)
            loop.remove_writer(master)
            os.close(master)
            self._master = -1
            self._unsent.clear()
            if self._installer:
                self._installer.cancel()
            self._reveal()
            self._output(self._marks.flush())
            self._finish(None)

    async def close(self) -> None:
        self._closing = True
        if self._process and self._process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self._process.terminate()
            try:
                await asyncio.wait_for(asyncio.shield(self._supervisor), 3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self._process.kill()
        elif self._supervisor and not self._supervisor.done():
            self._supervisor.cancel()  # it was waiting to retry
            self.set_state("closed")
        elif self._supervisor is None:
            self.set_state("closed")

    def set_state(self, state: str) -> None:
        if state != self.state:
            self.state = state
            self._emit({"event": "session", "session": self.info()})
            self._wake()

    def info(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "user": self.user,
            "port": self.port,
            "state": self.state,
            "paused": self.paused,
            "private": self.private,
        }

    # -- output ------------------------------------------------------------

    def _readable(self) -> bool:
        try:
            data = os.read(self._master, 65536)
        except BlockingIOError:
            return False
        except OSError:  # EIO: the other side is gone
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(self._master)
            return False
        for item in self._marks.feed(data):
            if isinstance(item, bytes):
                self._output(item)
            else:
                self._mark(*item)
        return True

    def _output(self, data: bytes) -> None:
        if not data:
            return
        self._last_output = time.monotonic()
        if self._hidden is not None:
            if not self.private:
                self._hidden += data
            return
        self._total += len(data)
        if not self.private:
            self._backlog += data
            if len(self._backlog) > BACKLOG:
                del self._backlog[: BACKLOG // 4]
            if self.state != "connecting":
                self._agent_total += len(data)
                self._agent_backlog += data
                if len(self._agent_backlog) > BACKLOG:
                    del self._agent_backlog[: BACKLOG // 4]
                if self._capture is not None:
                    self._capture += data
                    if len(self._capture) > CAPTURE:
                        del self._capture[: CAPTURE // 4]
        self._emit({"event": "output", "id": self.id, "data": data})
        self._wake()

    def _notice(self, message: str) -> None:
        self._output(f"\r\n\x1b[0;2m── heimdallr: {message} ──\x1b[0m\r\n".encode())

    def _mark(self, mark: str, value: int | None) -> None:
        if mark == "U":
            self._was_up = True
            if self._wants_integration:
                self.set_state("starting")
                self._installer = asyncio.create_task(self._integrate_login())
            else:
                self.set_state("raw")
        elif mark == "S":
            self._kind = value or 0
        elif mark == "C":
            if self._capture is not None:
                self._capture.clear()
                self._capture_marked = True
            self.set_state("busy")
        elif mark == "D" and self._kind:
            if self._hidden is not None:
                # Swallow the echo of the installation, and redraw its prompt line.
                self._hidden = None
                self._output(b"\r\x1b[K")
            self._finish(value)
            self.set_state("idle")

    def _finish(self, status: int | None) -> None:
        if self._capture is None:
            return
        raw = bytes(self._capture)
        if not self._capture_marked:  # no C mark: the first line is the echo
            raw = raw.partition(b"\n")[2]
        self._capture = None
        if self._result and not self._result.done():
            self._result.set_result((raw, status))

    def _reveal(self) -> None:
        hidden, self._hidden = self._hidden, None
        if hidden:
            self._output(bytes(hidden))

    def backlog(self) -> bytes:
        return bytes(self._backlog)

    def discard_agent_output(self) -> None:
        self._agent_backlog.clear()
        self._agent_seen = self._agent_total
        if self._capture is not None:
            self._capture.clear()

    def set_private(self, enabled: bool) -> None:
        if enabled == self.private:
            return
        self.private = enabled
        if enabled:
            self.privacy_revision += 1
            self.discard_agent_output()
            self._backlog.clear()
            if self._hidden is not None:
                self._hidden.clear()
        self._emit({"event": "session", "session": self.info()})
        self._wake()

    # -- input -------------------------------------------------------------

    def write(self, data: bytes) -> None:
        if self._master < 0:
            raise SessionError(f"session {self.id} is not connected ({self.state})")
        self._unsent += data
        self._writable()

    def _writable(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            sent = os.write(self._master, self._unsent)
            del self._unsent[:sent]
        except BlockingIOError:
            pass
        except OSError:
            self._unsent.clear()
        if self._unsent:
            loop.add_writer(self._master, self._writable)
        else:
            loop.remove_writer(self._master)

    def resize(self, cols: int, rows: int) -> None:
        self._cols = min(max(cols, 20), 1000)
        self._rows = min(max(rows, 5), 500)
        self._apply_size()

    def _apply_size(self) -> None:
        if self._master >= 0:
            size = struct.pack("HHHH", self._rows, self._cols, 0, 0)
            fcntl.ioctl(self._master, termios.TIOCSWINSZ, size)

    # -- shell integration -------------------------------------------------

    async def _integrate_login(self) -> None:
        started = self._total
        await self._wait(lambda: self._total > started, 15)
        await self._quiet(0.5, 15)
        await self._integrate()

    async def _integrate(self) -> None:
        self._hidden = bytearray()
        self._kind = 0
        self.write(shell.install_command(self._token).encode() + b"\r")
        await self._wait(lambda: self.state == "idle", 6)
        if self.state != "idle":
            self._reveal()
            self.set_state("raw")

    async def integrate(self) -> None:
        """Do it again, in a shell started inside the session (sudo -i, docker)."""
        self.check_agent()
        async with self._agent_lock:
            self.check_agent()
            self.set_state("starting")
            self._installer = asyncio.create_task(self._integrate())
            await self._installer

    # -- waiting -----------------------------------------------------------

    def _wake(self) -> None:
        for waiter in self._waiters:
            if not waiter.done():
                waiter.set_result(None)
        self._waiters.clear()

    async def _wait(self, condition: Callable[[], bool], timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while not condition():
            waiter = asyncio.get_running_loop().create_future()
            self._waiters.append(waiter)
            try:
                await asyncio.wait_for(waiter, deadline - time.monotonic())
            except TimeoutError:
                return condition()
        return True

    async def _quiet(self, period: float, timeout: float) -> None:
        """Wait until nothing has been printed for a while."""
        deadline = time.monotonic() + timeout
        while (now := time.monotonic()) < deadline:
            left = self._last_output + period - now
            if left <= 0:
                return
            await asyncio.sleep(min(left, deadline - now))

    async def settled(self, timeout: float) -> None:
        """Wait for the connection to be usable, or to have failed."""
        await self._wait(lambda: self.state in ("idle", "raw", "closed", "busy"), timeout)

    # -- the agent's side --------------------------------------------------

    def check_unpaused(self, privacy_revision: int | None = None) -> None:
        self.check_public()
        if privacy_revision is not None and privacy_revision != self.privacy_revision:
            raise SessionError("private input interrupted this request; ask again")
        if self.paused:
            raise SessionError(
                "the user has paused the agent on this session; wait for them to resume it"
            )

    def check_public(self) -> None:
        if self.private:
            raise SessionError("the operator has enabled private input on this session")

    def check_agent(self) -> None:
        self.check_unpaused()
        if self.state == "connecting":
            raise SessionError(
                "ssh is still authenticating. Passwords and host key questions are "
                "answered by the user, in the Heimdallr window"
            )
        if self.state in ("starting", "waiting", "closed"):
            raise SessionError(f"the session is not ready (state: {self.state})")

    async def run(self, command: str, timeout: float) -> dict:
        self.check_agent()
        if self._agent_lock.locked():
            raise SessionError("another agent call is using this session")
        async with self._agent_lock:
            if self.state == "raw":
                raise SessionError(
                    "this session has no shell integration: use ssh_send and ssh_read"
                )
            if self.state == "busy":
                raise SessionError(
                    "a command is still running: use ssh_read to follow it, or "
                    "ssh_send with key ctrl-c to stop it"
                )
            try:
                line = shell.one_line(command, self._kind)
            except ValueError as error:
                raise SessionError(str(error)) from None
            self._capture = bytearray()
            self._capture_marked = False
            result = self._result = asyncio.get_running_loop().create_future()
            self.set_state("busy")
            # ctrl-u drops whatever was left half typed at the prompt.
            self.write(b"\x15" + line.encode() + b"\r")
            try:
                raw, status = await asyncio.wait_for(result, timeout)
            except TimeoutError:
                self._agent_seen = self._agent_total
                partial = bytes(self._capture or b"")
                return {"output": text.clean(partial), "exit_code": None, "running": True}
            if status is None:
                note = "\n[the connection or the shell ended before the command did]"
                return {"output": text.clean(raw) + note, "exit_code": None, "running": False}
            await self._quiet(0.05, 0.5)  # let the prompt be drawn
            self._agent_seen = self._agent_total
            return {"output": text.clean(raw), "exit_code": status, "running": False}

    async def send(self, content: str, keys: list[str], wait: float) -> str:
        self.check_agent()
        unknown = [key for key in keys if key.lower() not in KEYS]
        if unknown:
            raise SessionError(f"unknown keys {unknown}; known: {', '.join(KEYS)}")
        data = content.replace("\n", "\r") + "".join(KEYS[key.lower()] for key in keys)
        if self.state == "idle" and "\r" in data and self._kind == shell.POSIX:
            self.set_state("busy")  # no C mark will say so
        self.write(data.encode())
        return await self.read(wait)

    async def read(self, wait: float) -> str:
        """What was printed since the agent last looked."""
        await self._wait(lambda: self.private or self._agent_total > self._agent_seen, wait)
        await self._quiet(0.3, wait)
        fresh = min(self._agent_total - self._agent_seen, len(self._agent_backlog))
        self._agent_seen = self._agent_total
        return text.clean(bytes(self._agent_backlog[len(self._agent_backlog) - fresh :]))

    def screen(self) -> str:
        return text.render(bytes(self._agent_backlog[-SCREEN_TAIL:]), self._cols, self._rows)
