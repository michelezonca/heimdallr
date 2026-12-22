<img src="data/io.github.michelezonca.Heimdallr.svg" alt="" width="128" align="right">

# Heimdallr

An MCP server that keeps SSH sessions open for an agent, with a window where you
can watch (and use) the same terminal live. For Linux, native on Wayland.

![The Heimdallr window](data/screenshot.png)

```
agent ──MCP (stdio)── heimdallr mcp ──┐
                                      ├─ Unix socket ─ heimdallr daemon ── ssh ── server
user ──────────────── heimdallr gui ──┘
```

The daemon owns the connections: they stay open when you close the agent or the
window. It is made of standard parts: the system's OpenSSH (hence `~/.ssh/config`,
keys, `ssh-agent`, `known_hosts`, `ProxyJump`), the official MCP SDK, GTK 4,
libadwaita, VTE (GNOME's terminal) and systemd user services.

## Installation

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91
./install.sh
claude mcp add --scope user heimdallr -- "$PWD/.venv/bin/heimdallr" mcp
heimdallr
```

For other MCP clients: command `heimdallr`, argument `mcp`, stdio transport. If the
agent runs on another PC: command `ssh`, arguments `this-pc /path/to/.venv/bin/heimdallr mcp`.

## Tools for the agent

| Tool | What it does |
|---|---|
| `ssh_sessions` | lists open sessions and configured hosts |
| `ssh_connect`, `ssh_reconnect`, `ssh_close` | open, reopen, close |
| `ssh_run` | runs a command, returns its output and exit code |
| `ssh_send` | types text and keys, for interactive programs |
| `ssh_read` | reads what is new in the terminal |
| `ssh_screen` | reads the visible screen (vim, htop, less) |
| `ssh_integrate` | makes `ssh_run` work inside `sudo -i`, `docker exec` and the like |

## The window

- The terminal is real: you can type in it at any time.
- **You enter passwords, passphrases and host key confirmations here.** The agent
  cannot type during login.
- The pause button blocks the agent's actions on that session. A command that has
  already started goes on: stop it with Ctrl+C.
- On the right is the list of the agent's commands, with time and outcome.
- To rename a session, use the pencil button or double-click it in the list. The agent
  sees the name and can use it in place of the session id, which stays the same.
- Copy and paste: Ctrl+Shift+C and Ctrl+Shift+V.

### Approvals

The shield button has two switches. They apply to all sessions and are remembered.

- **Approve outputs**: text from the remote machine waits for you before the agent can
  read it. You can share it, edit it first (the agent is told it was edited), or
  withhold it. Exit codes are part of the output.
- **Approve commands**: whatever the agent wants to do on a session waits for your yes.
  A request left alone for 10 minutes, or whose agent stopped waiting, is dropped.

Without approval the agent still sees session names, their state and the host names in
your ssh config. Some MCP clients stop waiting after about a minute: an output stays
available for the agent to collect, a command has to be asked again.

## Good to know

- The agent acts with your SSH permissions, and commands are not filtered. To limit
  it, turn on command approval, or use a remote user with few permissions and your MCP client's confirmations.
- Unless you turn on output approval, the agent can read everything that appears in
  the terminal.
- A dropped connection is retried up to 8 times. The remote shell starts afresh:
  directory, variables and running commands are lost. For long jobs, use `tmux` on
  the server.
- `ssh_run` works with bash, zsh, dash and BusyBox. With fish, or on devices without
  a Unix shell, use `ssh_send` and `ssh_read`.
- To keep the daemon alive after logout: `loginctl enable-linger`.

## Development

```sh
uv pip install --python .venv/bin/python -e '.[test]'
.venv/bin/python -m pytest
```

The tests start a real local SSH server; they do not touch `~/.ssh`.

## License

[MIT](LICENSE)
