"""Turning raw terminal output into text an agent can read."""

import re

import pyte

_ERASE_LINE = re.compile(r"\x1b\[[0-2]?K")
_ESCAPES = re.compile(
    r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|\x1b[PX^_].*?\x1b\\"  # DCS, SOS, PM, APC
    r"|\x1b\[[0-?]*[ -/]*[@-~]"  # CSI
    r"|\x1b[ -/]*[0-~]",  # everything else
    re.S,
)
_CONTROLS = re.compile(r"[\x00-\x07\x0b\x0c\x0e-\x1f\x7f]")
# pyte misreads CSI sequences with these private prefixes as ordinary ones.
_PYTE_UNSAFE = re.compile(rb"\x1b\[[<>=][0-?]*[ -/]*[@-~]|\x1b[PX^_].*?\x1b\\", re.S)


def _overwrite(line: str) -> str:
    """Apply carriage returns, backspaces and erases, as progress bars use them."""
    cells: list[str] = []
    col = 0
    for ch in line:
        if ch == "\r":
            col = 0
        elif ch == "\b":
            col = max(0, col - 1)
        elif ch == "\x00":  # stands for "erase line", see clean()
            del cells[col:]
        else:
            cells[col : col + 1] = [ch]
            col += 1
    return "".join(cells)


def clean(raw: bytes) -> str:
    text = raw.decode("utf-8", "replace").replace("\x00", "")
    text = _ESCAPES.sub("", _ERASE_LINE.sub("\x00", text))
    lines = []
    for line in text.split("\n"):
        line = line.rstrip("\r")
        if "\r" in line or "\b" in line:
            line = _overwrite(line)
        lines.append(_CONTROLS.sub("", line))
    return "\n".join(lines)


def shorten(text: str, limit: int) -> str:
    """Keep the beginning and the end, which is where errors live."""
    if len(text) <= limit:
        return text
    head = limit // 3
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - limit} characters omitted ...]\n{text[-tail:]}"


def render(raw: bytes, cols: int, rows: int) -> str:
    """The visible screen, for full-screen programs such as vim or htop."""
    screen = pyte.Screen(cols, rows)
    pyte.ByteStream(screen).feed(_PYTE_UNSAFE.sub(b"", raw))
    lines = [line.rstrip() for line in screen.display]
    while lines and not lines[-1]:
        lines.pop()
    cursor = f"[cursor: row {screen.cursor.y + 1}, column {screen.cursor.x + 1}]"
    return "\n".join([*lines, cursor])
