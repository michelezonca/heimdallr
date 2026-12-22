import asyncio
import shutil
import time

import asyncssh
import pytest
from conftest import SHELLS, Server, start_server

from heimdallr.session import Session, SessionError

pytestmark = pytest.mark.usefixtures("ssh_wrapper")


def with_session(user, scenario, **options):
    async def main():
        server = await start_server()
        output = bytearray()

        def emit(event):
            if event["event"] == "output":
                output.extend(event["data"])

        session = Session(
            "s", "127.0.0.1", user, server.get_port(), options.get("integrate", True), emit
        )
        session.start()
        try:
            await session.settled(options.get("settle", 20))
            await scenario(session, output)
        finally:
            await session.close()
            server.close()

    asyncio.run(main())


@pytest.mark.parametrize("name", SHELLS)
def test_run(name):
    if not shutil.which(SHELLS[name][0]):
        pytest.skip(f"{name} not installed")

    async def scenario(session, output):
        assert session.state == "idle"
        assert b"PS1" not in output and b"PROMPT_COMMAND" not in output

        async def run(command, timeout=10):
            result = await session.run(command, timeout)
            return result["output"], result["exit_code"]

        assert await run("echo hello") == ("hello\n", 0)
        assert await run("false") == ("", 1)
        assert await run("cd /usr; X='a b'") == ("", 0)
        assert await run('pwd; echo "$X!"') == ("/usr\na b!\n", 0)
        assert await run('for i in 1 2; do\n\techo "n\'$i"\ndone; (exit 3)') == ("n'1\nn'2\n", 3)
        assert await run("cat <<'EOF'\nx\\n $HOME\nEOF") == ("x\\n $HOME\n", 0)
        assert await run("printf 'è ✓ no newline'") == ("è ✓ no newline", 0)
        assert await run("echo " + "x" * 300) == ("x" * 300 + "\n", 0)
        assert (await run("seq 1 100000"))[0].endswith("\n99999\n100000\n")
        out, status = await run("echo )")
        assert status != 0 and ("syntax" in out.lower() or "parse" in out.lower())
        assert await run("echo still fine") == ("still fine\n", 0)

    with_session(name, scenario)


@pytest.mark.parametrize("name", ["bash", "zsh", "dash"])
def test_timeout_then_interrupt(name):
    async def scenario(session, output):
        result = await session.run("echo begin; sleep 30", 1)
        assert result == {"output": result["output"], "exit_code": None, "running": True}
        assert "begin" in result["output"]
        with pytest.raises(SessionError, match="still running"):
            await session.run("echo no", 1)
        await session.send("", ["ctrl-c"], 1)
        await session.settled(1)
        assert session.state == "idle"
        assert (await session.run("echo back", 5))["output"] == "back\n"

    with_session(name, scenario)


def test_half_typed_text_is_dropped_and_interactive_input_works():
    async def scenario(session, output):
        session.write(b"rm -rf something")
        await asyncio.sleep(0.2)
        assert (await session.run("echo safe", 5))["output"] == "safe\n"
        result = await session.run("read -p 'name? ' n; echo \"hi $n\"", 0.5)
        assert result["running"] and result["output"] == "name? "
        assert "hi bob" in await session.send("bob", ["enter"], 2)
        assert session.state == "idle"

    with_session("bash", scenario)


def test_nested_shell():
    async def scenario(session, output):
        assert (await session.run("bash --norc", 1))["running"]
        await session.integrate()
        assert session.state == "idle"
        assert (await session.run("echo $SHLVL; false", 5))["exit_code"] == 1
        assert (await session.run("exit 4", 5))["exit_code"] == 4
        assert (await session.run("echo outer", 5))["output"] == "outer\n"

    with_session("bash", scenario)


def test_screen_shows_full_screen_programs():
    async def scenario(session, output):
        await session.run("printf '\\033[2J\\033[3;5Hmiddle\\033[>4;1m'; sleep 1", 0.5)
        assert session.screen().splitlines()[2] == "    middle"

    with_session("bash", scenario)


def test_password_is_the_users_business():
    async def scenario(session, output):
        assert session.state == "connecting"
        assert b"password:" in output.lower()
        for attempt in (session.run("x", 1), session.send("secret", ["enter"], 1)):
            with pytest.raises(SessionError, match="authenticating"):
                await attempt
        session.write(b"secret\r")  # what the window does
        await session.settled(10)
        assert (await session.run("echo in", 5))["output"] == "in\n"
        assert b"secret" not in output

    with_session("password", scenario, settle=2)


def test_unknown_key_prompts_even_under_permissive_profile(ssh_wrapper):
    config, known_hosts = ssh_wrapper
    config.write_text(config.read_text().replace("Checking yes", "Checking no"))
    known_hosts.write_text("")

    async def scenario(session, output):
        assert session.state == "connecting"
        assert b"Are you sure you want to continue connecting" in output
        assert "continue connecting" not in await session.read(0)
        with pytest.raises(SessionError, match="authenticating"):
            await session.send("yes", ["enter"], 0)
        session.write(b"yes\r")
        await session.settled(10)
        assert session.state == "idle"

    with_session("bash", scenario, settle=2)


@pytest.mark.parametrize("checking, changed", [("yes", False), ("no", True)])
def test_host_key_policy_refuses_connection(ssh_wrapper, checking, changed):
    config, known_hosts = ssh_wrapper
    config.write_text(config.read_text().replace("Checking yes", f"Checking {checking}"))
    key = asyncssh.generate_private_key("ssh-ed25519")
    known_hosts.write_bytes(b"heimdallr-fixture " + key.export_public_key() if changed else b"")

    async def scenario(session, output):
        assert session.state == "closed"
        assert b"Host key verification failed" in output

    with_session("bash", scenario)


def test_resize():
    async def scenario(session, output):
        session.resize(91, 27)
        await asyncio.sleep(0.3)
        assert (await session.run("stty size", 5))["output"] == "27 91\n"

    with_session("bash", scenario)


def test_pause():
    async def scenario(session, output):
        session.paused = True
        with pytest.raises(SessionError, match="paused"):
            await session.run("echo x", 1)

    with_session("bash", scenario)


def test_reconnects_when_the_connection_drops():
    async def scenario(session, output):
        running = asyncio.create_task(session.run("sleep 30", 20))
        await asyncio.sleep(0.5)
        Server.connections[-1].abort()
        result = await asyncio.wait_for(running, 5)
        assert result["exit_code"] is None and not result["running"]
        assert session.state in ("closed", "waiting")
        await session.settled(10)
        assert (await session.run("echo again", 5))["output"] == "again\n"

    with_session("bash", scenario)


def test_logout_closes_without_retrying():
    async def scenario(session, output):
        await session.run("exit 3", 5)
        await asyncio.sleep(0.3)
        assert session.state == "closed"
        with pytest.raises(SessionError, match="not ready"):
            await session.run("echo x", 1)

    with_session("bash", scenario)


def test_raw_session():
    async def scenario(session, output):
        assert session.state == "raw"
        await session.read(1)
        assert "42" in await session.send("echo $((6*7))", ["enter"], 1)

    with_session("bash", scenario, integrate=False)


@pytest.mark.parametrize("host", ["-oProxyCommand=x", "a b", "", "a;b"])
def test_hosts_cannot_be_options(host):
    with pytest.raises(SessionError):
        Session("s", host, None, None, True, lambda event: None)


def test_heavy_output_is_not_slow():
    async def scenario(session, output):
        start = time.monotonic()
        result = await session.run("head -c 20000000 /dev/zero | tr '\\0' 'a' | fold -w 100", 60)
        assert result["exit_code"] == 0
        assert time.monotonic() - start < 30

    with_session("bash", scenario)
