import asyncio

import pytest

from heimdallr import mcp_server
from heimdallr.daemon import Daemon
from heimdallr.session import Session, SessionError


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    daemon = Daemon()
    for sid in ("web-1", "web-2"):
        daemon.sessions[sid] = Session(sid, "web", None, None, True, daemon.emit)
    return daemon


def test_a_session_answers_to_its_id_and_its_name(daemon):
    daemon.op_rename("web-1", "  the   shop ")
    session = daemon.sessions["web-1"]
    assert daemon._session("the shop") is daemon._session("web-1") is session
    assert mcp_server._describe(session.info()) == 'web-1 "the shop": web [connecting]'
    daemon.op_rename("the shop", "")
    assert session.name == ""
    for unknown in ("the shop", ""):
        with pytest.raises(SessionError, match="no session"):
            daemon._session(unknown)


@pytest.mark.parametrize("name", ["web-2", "taken", "x" * 61, "a\x1bb"])
def test_bad_names(daemon, name):
    daemon.op_rename("web-2", "taken")
    with pytest.raises(SessionError):
        daemon.op_rename("web-1", name)
    assert daemon.sessions["web-1"].name == ""


def test_new_ids_avoid_names(daemon):
    daemon.op_rename("web-1", "db-1")
    assert daemon._taken("db-1") and not daemon._taken("db-2")


def test_a_name_does_not_get_around_approval(daemon, monkeypatch):
    monkeypatch.setattr("heimdallr.review.OUTPUT_WAIT", 0.05)
    daemon.op_rename("web-1", "shop")
    daemon.op_review(True, False)
    session = daemon.sessions["web-1"]

    async def scenario():
        session._output(b"key=123")
        assert (await daemon.op_read("shop"))["review"] == "pending"
        assert [item["session"] for item in daemon.desk.waiting()] == ["web-1"]
        for sid in ("shop", "web-1"):
            with pytest.raises(SessionError, match="awaits"):
                await daemon.op_screen(sid)
        session.state = "closed"
        assert await daemon.op_close("shop") == {"state": "removed"}
        assert "web-1" not in daemon.sessions and daemon.desk.waiting() == []

    asyncio.run(scenario())
