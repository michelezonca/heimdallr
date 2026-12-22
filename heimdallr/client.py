"""Reaching the daemon, starting it when needed."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path


class DaemonError(Exception):
    pass


def socket_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    base = Path(runtime) if runtime else Path(tempfile.gettempdir(), f"run-{os.getuid()}")
    return base / "heimdallr" / "daemon.sock"


def _connect() -> socket.socket | None:
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.connect(str(socket_path()))
        return sock
    except (FileNotFoundError, ConnectionRefusedError):
        sock.close()
        return None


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


def connect() -> socket.socket:
    if sock := _connect():
        return sock
    _start_daemon()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if sock := _connect():
            return sock
        time.sleep(0.05)
    raise DaemonError("the heimdallr daemon did not start; try: heimdallr daemon")


async def call(op: str, **params) -> object:
    """One request on its own connection, so a daemon restart needs no handling."""
    sock = await asyncio.to_thread(connect)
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
