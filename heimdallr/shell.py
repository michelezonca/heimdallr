"""Shell integration: how we learn that a remote command ended, and its status.

This is the OSC 133 "semantic prompt" convention that kitty, VS Code, Ghostty and
VTE use. The prompt of the remote shell is made to print invisible marks:

    C            a command starts running
    D;<status>   it ended, the prompt is back
    S;<kind>     sent before D: the prompt is bash's (1), zsh's (2) or a POSIX shell's (3)
    U            (local, printed by ssh's LocalCommand) authentication succeeded

Every mark carries a per-session token, so marks from other tools are ignored.
"""

import re
import shlex

BASH, ZSH, POSIX = 1, 2, 3

_BASH = r"""
__hd_d() { local e=$?; printf '\033]133;S;1;hd=TOKEN\007\033]133;D;%s;hd=TOKEN\007' "$e"; return $e; }
case "$PROMPT_COMMAND" in *__hd_d*) ;; *) PROMPT_COMMAND="__hd_d${PROMPT_COMMAND:+;$PROMPT_COMMAND}" ;; esac
PS0='\e]133;C;hd=TOKEN\a'
set +H
"""
_ZSH = r"""
__hd_d() { local e=$?; printf '\033]133;S;2;hd=TOKEN\007\033]133;D;%s;hd=TOKEN\007' "$e"; return $e; }
__hd_c() { printf '\033]133;C;hd=TOKEN\007'; }
precmd_functions=(__hd_d ${precmd_functions:#__hd_d})
preexec_functions=(${preexec_functions:#__hd_c} __hd_c)
unsetopt prompt_sp bang_hist
"""
# POSIX shells (dash, busybox ash, ksh) expand $? inside PS1. Nothing there runs
# before a command, so ours go through a function that prints the C mark.
_POSIX = r"""
hd_run() { printf '\033]133;C;hd=TOKEN\007'; eval "$1"; }
PS1="$(printf '\033]133;S;3;hd=TOKEN\007\033]133;D;')\$?$(printf ';hd=TOKEN\007')${PS1##*hd=TOKEN?}"
"""


_ANSI_C = {"\n": "\\n", "\t": "\\t", "\\": "\\\\", "'": "\\'"}


def install_command(token: str) -> str:
    def quoted(script: str) -> str:
        body = "; ".join(script.strip().splitlines())
        return shlex.quote(body.replace("TOKEN", token))

    return (
        f' if [ -n "$BASH_VERSION" ]; then eval {quoted(_BASH)};'
        f' elif [ -n "$ZSH_VERSION" ]; then eval {quoted(_ZSH)};'
        f" else eval {quoted(_POSIX)}; fi"
    )


def local_command(token: str) -> str:
    """Run by ssh on this machine, right after authentication."""
    return rf"printf '\033]133;U;hd={token}\007'"


def one_line(command: str, kind: int) -> str:
    """Make a command safe to type at a prompt.

    A newline would submit it early, a tab would trigger completion.
    """
    command = command.strip("\r\n")
    if not command.strip():
        raise ValueError("empty command")
    if kind == POSIX:
        if re.search(r"[^\n\t\x20-\x7e\x80-\U0010ffff]", command):
            raise ValueError("this shell cannot take control characters in a command")
        return f"hd_run {shlex.quote(command)}"
    if not re.search(r"[\x00-\x1f\x7f]", command):
        return command
    escaped = re.sub(
        r"[\x00-\x1f\x7f\\']", lambda m: _ANSI_C.get(m[0]) or f"\\{ord(m[0]):03o}", command
    )
    return f"eval $'{escaped}'"


class MarkParser:
    """Splits a byte stream into output and marks, which may straddle reads."""

    def __init__(self, token: str) -> None:
        self._mark = re.compile(rb"\x1b\]133;([CDSU])(?:;(\d+))?;hd=" + token.encode() + rb"\x07")
        self._partial = re.compile(rb"\x1b(?:\](?:1(?:3(?:3(?:;[^\x07\x1b]{0,60})?)?)?)?)?\Z")
        self._held = b""

    def feed(self, data: bytes) -> list[bytes | tuple[str, int | None]]:
        data = self._held + data
        self._held = b""
        if partial := self._partial.search(data):
            self._held = data[partial.start() :]
            data = data[: partial.start()]
        items: list[bytes | tuple[str, int | None]] = []
        pos = 0
        for mark in self._mark.finditer(data):
            if mark.start() > pos:
                items.append(data[pos : mark.start()])
            status = int(mark[2]) if mark[2] else None
            items.append((mark[1].decode(), status))
            pos = mark.end()
        if pos < len(data):
            items.append(data[pos:])
        return items

    def flush(self) -> bytes:
        held, self._held = self._held, b""
        return held
