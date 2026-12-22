<img src="data/io.github.michelezonca.Heimdallr.svg" alt="" width="128" align="right">

# Heimdallr

An MCP server that keeps SSH sessions open for an agent, with a window where you
can watch (and use) the same terminal live. For Linux, native on Wayland.

![The Heimdallr window](data/screenshot.png)

```
agent ──MCP (stdio)── heimdallr mcp ── agent socket ────┐
                                                       ├─ heimdallr daemon ── ssh ── server
user ──────────────── heimdallr gui ── operator socket ─┘
```

The daemon owns the connections: they stay open when you close the agent or the
window. It is made of standard parts: the system's OpenSSH (hence `~/.ssh/config`,
keys, `ssh-agent`, `known_hosts`, `ProxyJump`), the official MCP SDK, GTK 4,
libadwaita, VTE (GNOME's terminal) and systemd user services.

## The keeper of the gates

In Norse myth, Heimdallr guards Bifröst, the bridge to the realm of the gods: he
sees who comes, and sounds his horn when it matters. Here the bridge is SSH, and every
server is a realm behind its own gate. The agent may cross, but you keep the gates:

- **You hold the keys.** Passwords, passphrases and host key confirmations are
  entered by you, in the window. The agent asks for a gate to be opened; it does not
  need to know the secret that opens it.
- **You decide what passes, both ways.** Commands can wait for your approval on their
  way out, and outputs on their way back.
- **You see every crossing.** The agent works in the same terminal you are watching,
  and its actions are listed next to it.
- **You can bar the way.** Pause the agent on one session, take the keyboard for
  private input, or close the connection.

A gate stays open between one crossing and the next, so the agent does not have to
knock every time. What it may do on the other side is still up to the server: it acts with the
permissions of the account you log in with. See [Approvals](#approvals) and
[Good to know](#good-to-know) for the details and the limits.

## Installation

Run the installer from a checkout or an unpacked source distribution. It needs
Python 3.11+, OpenSSH, PyGObject, GTK 4.12+, libadwaita 1.5+ and VTE for GTK 4.
Keep the source directory in place after installation. On a Debian or Ubuntu
release with those library versions:

```sh
sudo apt install python3-venv openssh-client python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91
./install.sh
claude mcp add --scope user heimdallr -- "$HOME/.local/bin/heimdallr" mcp
heimdallr
```

When upgrading an installation with a running systemd daemon, restart it with
`systemctl --user restart heimdallr.service` before reopening the GUI or MCP
client. Restarting the daemon ends its SSH sessions.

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
- Use **Start private input** before entering sensitive text after login. The
  terminal stays visible in the window, while the agent is blocked and its
  previous output view is cleared. End private input after the program has
  finished displaying sensitive text. Remote programs can print the same text
  again after sharing resumes.
- The pause button blocks the agent's actions on that session. A command that has
  already started goes on: stop it with Ctrl+C.
- On the right is a history of agent actions with time and outcome. Full command
  text is shown when a command approval is pending.
- To rename a session, use the pencil button or double-click it in the list. The agent
  sees the name and can use it in place of the session id, which stays the same.
- Drag the edges of the side panels to resize them. The button with the two arrows in the
  sessions header swaps their sides. Both choices are remembered.
- The minimize button hides the window in the tray. Click the icon and choose **Show
  Heimdallr**, or start Heimdallr again, to bring it back. On GNOME the tray needs the
  AppIndicator extension, which Ubuntu includes; without a tray the window is minimized
  as usual. Closing the window removes the icon; the SSH sessions stay open.
- Copy and paste: Ctrl+Shift+C and Ctrl+Shift+V.

### Approvals

The shield button has two switches. They apply to all sessions, start enabled on
new installations, and remember your choices.

- **Approve outputs**: text from the remote machine waits for you before the agent can
  read it. You can share it, edit it first (the agent is told it was edited), or
  withhold it. Editing or withholding clears the original output from the
  agent's terminal view. Exit codes are part of the output.
- **Approve commands**: whatever the agent wants to do on a session waits for your yes.
  A request left alone for 10 minutes, or whose agent stopped waiting, is dropped.

While approvals are pending the agent still sees session names, their state and the host names in
your ssh config. Some MCP clients stop waiting after about a minute: an output stays
available for the agent to collect, a command has to be asked again.

## Good to know

- The agent acts with your SSH permissions. The socket roles constrain MCP
  requests. A program with arbitrary local execution under the daemon's Linux
  account can access both sockets. Use OS isolation when local agent code is untrusted.
- Heimdallr requires confirmation for an unknown destination host key and refuses
  changed keys. It honors `StrictHostKeyChecking yes` for pre-pinned keys.
  Configure host-key checking separately for each proxy or jump host.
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
