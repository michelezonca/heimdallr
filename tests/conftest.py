"""A real SSH server, giving real shells on real terminals, on the loopback."""

import asyncio
import fcntl
import os
import pty
import signal
import struct
import termios

import asyncssh
import pytest

SHELLS = {
    "bash": ["bash", "--norc", "--noprofile", "-i"],
    "zsh": ["zsh", "-f", "-i"],
    "dash": ["dash", "-i"],
    "busybox": ["busybox", "sh", "-i"],
}
HOST_KEY = asyncssh.generate_private_key("ssh-ed25519")


class Server(asyncssh.SSHServer):
    connections: list = []

    def connection_made(self, conn):
        self.connections.append(conn)

    def begin_auth(self, username):
        return username == "password"

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        return password == "secret"


def _new_terminal():
    # A test run started in the background has ctrl-c ignored, and would pass it on.
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)


async def _shell(process):
    name = process.get_extra_info("username")
    argv = SHELLS.get(name, SHELLS["bash"])
    master, slave = pty.openpty()

    def resize(rows, cols):
        fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    resize(process.term_size[1], process.term_size[0])
    child = await asyncio.create_subprocess_exec(
        *argv, stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
        preexec_fn=_new_terminal,
        env={"PATH": os.environ["PATH"], "TERM": "xterm-256color", "HOME": "/nonexistent",
             "LANG": "C.UTF-8", "PS1": "$ "},
    )  # fmt: skip
    os.close(slave)
    loop = asyncio.get_running_loop()

    def output():
        try:
            data = os.read(master, 65536)
        except OSError:
            data = b""
        if data:
            process.stdout.write(data)
        else:
            loop.remove_reader(master)

    loop.add_reader(master, output)

    async def keyboard():
        while True:
            try:
                data = await process.stdin.read(65536)
            except asyncssh.TerminalSizeChanged as size:
                resize(size.height, size.width)
                continue
            if not data:
                break
            os.write(master, data)
        child.terminate()

    typing = asyncio.create_task(keyboard())
    status = await child.wait()
    await asyncio.sleep(0.05)
    typing.cancel()
    loop.remove_reader(master)
    os.close(master)
    process.exit(max(status, 0))


async def start_server():
    Server.connections = []
    return await asyncssh.listen(
        "127.0.0.1", 0, server_factory=Server, process_factory=_shell, encoding=None,
        server_host_keys=[HOST_KEY],
    )  # fmt: skip


@pytest.fixture
def ssh_wrapper(tmp_path, monkeypatch):
    """Put an `ssh` in PATH that ignores the user's own configuration."""
    config = tmp_path / "ssh_config"
    known_hosts = tmp_path / "known"
    known_hosts.write_bytes(b"heimdallr-fixture " + HOST_KEY.export_public_key())
    config.write_text(
        f"Host *\n  StrictHostKeyChecking yes\n  UserKnownHostsFile {known_hosts}\n"
        "  GlobalKnownHostsFile none\n  HostKeyAlias heimdallr-fixture\n"
        "  IdentityAgent none\n  IdentityFile none\n"
    )
    wrapper = tmp_path / "bin" / "ssh"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nexec /usr/bin/ssh -F {config} "$@"\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrapper.parent}:{os.environ['PATH']}")
    return config, known_hosts
