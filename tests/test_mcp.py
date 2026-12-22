"""End to end: MCP client -> stdio server -> daemon -> ssh -> shell."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time

import pytest
from conftest import start_server
from mcp import Client, StdioServerParameters

from heimdallr import client
from heimdallr.daemon import ssh_config_hosts

pytestmark = pytest.mark.usefixtures("ssh_wrapper")


def test_ssh_config_hosts(tmp_path):
    (tmp_path / "more").write_text("Host = inner\n")
    config = tmp_path / "config"
    config.write_text(f"Host web db *.lan !x\n  User me\nInclude {tmp_path}/more\n")
    assert ssh_config_hosts(config) == ["web", "db", "inner"]


def test_runtime_rejects_nonprivate_or_linked_directories(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    directory = client.socket_path().parent
    directory.mkdir(mode=0o755)
    with pytest.raises(client.DaemonError, match="mode 0700"):
        client.connect()
    directory.rmdir()
    directory.symlink_to(tmp_path)
    with pytest.raises(client.DaemonError, match="mode 0700"):
        client.connect()


def test_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    daemon = subprocess.Popen([sys.executable, "-m", "heimdallr", "daemon"])
    subscriber = socket.socket(socket.AF_UNIX)
    try:
        for _ in range(100):
            if client.socket_path().exists():
                break
            time.sleep(0.05)
        assert client.socket_path().parent.stat().st_mode & 0o077 == 0
        asyncio.run(_talk())
        subscriber.settimeout(5)
        subscriber.connect(str(client.socket_path(operator=True)))
        subscriber.sendall(b'{"id": 0, "op": "subscribe"}\n')
        assert b'"sessions"' in subscriber.recv(65536)
    finally:
        daemon.terminate()
        try:
            assert daemon.wait(10) == 0
        finally:
            subscriber.close()
    assert not client.socket_path().exists()
    assert not client.socket_path(operator=True).exists()


async def _talk():
    server = await start_server()
    reader, writer = await asyncio.open_unix_connection(client.socket_path(operator=True), limit=2**26)
    writer.write(b'{"id": 0, "op": "subscribe"}\n')
    assert "result" in json.loads(await asyncio.wait_for(reader.readline(), 5))
    for op, params in (
        ("subscribe", {}),
        ("review", {"output": False, "commands": False}),
        ("decide", {"n": 1, "approve": True}),
        ("input", {"session": "s", "data": ""}),
        ("connect", {"host": "localhost", "by_user": True}),
    ):
        with pytest.raises(client.DaemonError, match="unavailable"):
            await client.call(op, **params)
    await client.call("review", operator=True, output=False, commands=False)
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "heimdallr", "mcp"], env=dict(os.environ)
    )
    async with Client(params) as agent:

        async def tool(name, **arguments):
            result = await agent.call_tool(name, arguments)
            return result.is_error, result.content[0].text

        names = {t.name for t in (await agent.list_tools()).tools}
        assert {"ssh_connect", "ssh_run", "ssh_send", "ssh_read", "ssh_screen"} <= names
        port = server.get_port()
        error, reply = await tool("ssh_connect", host="127.0.0.1", user="bash", port=port)
        assert not error and "127.0.0.1-1: bash@127.0.0.1 [idle]" in reply
        sid = "127.0.0.1-1"
        assert await tool("ssh_run", session=sid, command="echo hi; false") == (
            False, "hi\n[exit code 1]",
        )  # fmt: skip
        error, reply = await tool("ssh_send", session=sid, text="echo typed", keys=["enter"])
        assert not error and "typed" in reply
        error, reply = await tool("ssh_run", session="nope", command="x")
        assert error and sid in reply
        await client.call("pause", operator=True, session=sid, paused=True)
        error, reply = await tool("ssh_run", session=sid, command="echo x")
        assert error and "paused" in reply
        assert (await tool("ssh_close", session=sid))[0]
        await client.call("pause", operator=True, session=sid, paused=False)
        assert await tool("ssh_close", session=sid) == (False, f"{sid}: closed")

    events = []
    while not (events and events[-1].get("session", {}) != {} and _closed(events[-1])):
        events.append(json.loads(await asyncio.wait_for(reader.readline(), 5)))
    runs = [e["entry"] for e in events if e.get("event") == "activity"]
    assert any(e["action"] == "run" and e.get("exit_code") == 1 for e in runs)
    assert any(e["status"] == "refused" for e in runs)
    writer.close()
    server.close()


def _closed(event):
    return event.get("event") == "session" and event["session"]["state"] == "closed"
