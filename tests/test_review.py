import asyncio

import pytest
from conftest import start_server

from heimdallr import review
from heimdallr.daemon import Daemon
from heimdallr.session import SessionError

pytestmark = pytest.mark.usefixtures("ssh_wrapper")


@pytest.fixture(autouse=True)
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))


def with_daemon(scenario):
    async def main():
        server = await start_server()
        daemon = Daemon()
        info = await daemon.op_connect("127.0.0.1", "bash", server.get_port())
        try:
            await scenario(daemon, info["id"])
        finally:
            await asyncio.gather(*(s.close() for s in daemon.sessions.values()))
            server.close()

    asyncio.run(main())


async def waiting(daemon):
    async with asyncio.timeout(5):
        while not (items := daemon.desk.waiting()):
            await asyncio.sleep(0.01)
    return items[0]


async def answer(daemon, call, approve, text=None):
    task = asyncio.create_task(call)
    item = await waiting(daemon)
    assert not task.done()
    daemon.op_decide(item["n"], approve, text)
    return item, await asyncio.wait_for(task, 5)


def test_outputs_wait_for_the_user():
    async def scenario(daemon, sid):
        daemon.op_review(True, False)
        item, result = await answer(daemon, daemon.op_run(sid, "echo key=123; false"), True)
        assert item["text"] == "key=123\n[exit code 1]"
        assert result == {"output": item["text"], "review": None}
        _, result = await answer(daemon, daemon.op_run(sid, "echo key=123"), True, "key=***")
        assert result == {"output": "key=***", "review": "edited"}
        for call in (
            daemon.op_run(sid, "echo key=123"),
            daemon.op_send(sid, "echo key=123", ["enter"]),
            daemon.op_screen(sid),
            daemon.op_reconnect,
        ):
            if call == daemon.op_reconnect:
                await daemon.op_close(sid, by_user=True)
                call = daemon.op_reconnect(sid)
            _, result = await answer(daemon, call, False)
            assert result["review"] == "withheld" and result["output"] == ""
            assert "123" not in str(result)

    with_daemon(scenario)


def test_an_output_not_yet_approved_is_collected_later(monkeypatch):
    monkeypatch.setattr(review, "OUTPUT_WAIT", 0.2)

    async def scenario(daemon, sid):
        daemon.op_review(True, False)
        result = await daemon.op_run(sid, "echo late")
        assert result == {"output": "", "review": "pending"}
        for call in (daemon.op_run(sid, "echo x"), daemon.op_screen(sid)):
            with pytest.raises(SessionError, match="awaits"):
                await call
        assert (await daemon.op_read(sid))["review"] == "pending"
        daemon.op_decide((await waiting(daemon))["n"], True)
        assert (await daemon.op_read(sid))["output"] == "late\n[exit code 0]"
        assert (await daemon.op_read(sid, 0))["output"] == ""

    with_daemon(scenario)


def test_commands_wait_for_the_user(tmp_path):
    mark = tmp_path / "mark"

    async def scenario(daemon, sid):
        daemon.op_review(False, True)
        with pytest.raises(SessionError, match="declined"):
            await answer(daemon, daemon.op_run(sid, f"touch {mark}"), False)
        assert not mark.exists()
        # The agent goes away: the request goes with it.
        task = asyncio.create_task(daemon.op_run(sid, f"touch {mark}"))
        await waiting(daemon)
        assert task in daemon.desk.waiters
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert daemon.desk.waiting() == [] and not mark.exists()
        _, result = await answer(daemon, daemon.op_run(sid, f"touch {mark}"), True)
        assert result["output"] == "[exit code 0]" and mark.exists()
        with pytest.raises(SessionError, match="declined"):
            await answer(daemon, daemon.op_connect("127.0.0.1"), False)
        assert daemon.sessions["127.0.0.1-2"].state == "closed"

    with_daemon(scenario)


def test_settings_are_remembered_and_fail_safe():
    assert review.Desk(print).settings == {"output": False, "commands": False}
    review.Desk(lambda event: None).configure(True, False)
    assert review.Desk(print).settings == {"output": True, "commands": False}
    review.settings_path().write_text("{broken")
    assert review.Desk(print).settings == {"output": True, "commands": True}
