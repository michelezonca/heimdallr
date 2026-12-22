"""Reaching the daemon, starting it when needed."""

import asyncio
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path


class DaemonError(Exception):
    pass


def socket_path(*, operator: bool = False) -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) / "heimdallr" if runtime else Path(f"/tmp/heimdallr-{os.geteuid()}")
    return base / ("operator.sock" if operator else "agent.sock")


def check_runtime(directory: Path, *, create: bool = False) -> None:
    """Keep pathname resolution inside directories controlled by root or our UID."""
    if not directory.is_absolute() or ".." in directory.parts:
        raise DaemonError(f"unsafe runtime directory: {directory}")
    uid = os.geteuid()
    for parent in reversed(directory.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            raise DaemonError(f"missing runtime directory: {parent}") from None
        sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid not in (0, uid)
            or (info.st_mode & 0o022 and not sticky_root)
        ):
            raise DaemonError(f"unsafe runtime directory: {parent}")
        if (
            os.environ.get("XDG_RUNTIME_DIR")
            and parent == directory.parent
            and (info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o700)
        ):
            raise DaemonError(f"XDG_RUNTIME_DIR must be owned by this user with mode 0700: {parent}")
    if create:
        directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != uid
        or stat.S_IMODE(info.st_mode) != 0o700
    ):
        raise DaemonError(f"runtime directory must be owned by this user with mode 0700: {directory}")


def check_socket(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise DaemonError(f"unsafe daemon socket: {path}")


def same_user(sock: socket.socket) -> bool:
    credentials = struct.Struct("iII")
    data = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size)
    _, uid, _ = credentials.unpack(data)
    return uid == os.geteuid()


def _connect(operator: bool) -> socket.socket | None:
    path = socket_path(operator=operator)
    sock = socket.socket(socket.AF_UNIX)
    try:
        check_runtime(path.parent)
        check_socket(path)
        sock.connect(str(path))
        if not same_user(sock):
            raise DaemonError("the daemon is running as a different user")
        return sock
    except (FileNotFoundError, ConnectionRefusedError):
        sock.close()
        return None
    except BaseException:
        sock.close()
        raise


def _start_daemon() -> None:
    # Prefer systemd: the daemon then outlives whichever program asked for it.
    if not os.environ.get("HEIMDALLR_NO_SYSTEMD"):
        try:
            unit = ["systemctl", "--user", "start", "heimdallr.service"]
            if subprocess.run(unit, capture_output=True, timeout=10).returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    subprocess.Popen(
        [sys.executable, "-m", "heimdallr", "daemon"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )  # fmt: skip


def connect(*, operator: bool = False) -> socket.socket:
    if sock := _connect(operator):
        return sock
    _start_daemon()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if sock := _connect(operator):
            return sock
        time.sleep(0.05)
    raise DaemonError("the heimdallr daemon did not start; try: heimdallr daemon")


async def call(op: str, *, operator: bool = False, **params) -> object:
    """One request on its own connection, so a daemon restart needs no handling."""
    sock = await asyncio.to_thread(connect, operator=operator)
    reader, writer = await asyncio.open_unix_connection(sock=sock, limit=64 * 1024 * 1024)
    try:
        writer.write(json.dumps({"id": 1, "op": op, **params}).encode() + b"\n")
        line = await reader.readline()
    finally:
        writer.close()
    if not line:
        raise DaemonError("the heimdallr daemon went away")
    reply = json.loads(line)
    if "error" in reply:
        raise DaemonError(reply["error"])
    return reply["result"]
