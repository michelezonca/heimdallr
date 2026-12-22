"""The window: a live terminal per session, and the list of what the agent did."""

import base64
import json
import re
import sys
import threading
import time
from pathlib import Path

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    gi.require_version("Vte", "3.91")
    from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango, Vte
except (ImportError, ValueError) as error:
    sys.exit(
        f"heimdallr: {error}\nThe graphical libraries are missing. On Debian/Ubuntu:\n"
        "  sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 gir1.2-vte-3.91"
    )

from . import client
from .tray import Tray

APP_ID = "io.github.michelezonca.Heimdallr"

STATES = {
    "connecting": ("Waiting for login", "warning"),
    "starting": ("Starting…", "warning"),
    "waiting": ("Reconnecting…", "warning"),
    "idle": ("Ready", "success"),
    "busy": ("Command running", "accent"),
    "raw": ("Connected", "success"),
    "closed": ("Closed", "error"),
}
ACTIONS = {
    "run": "utilities-terminal-symbolic",
    "send": "input-keyboard-symbolic",
    "connect": "network-server-symbolic",
    "reconnect": "view-refresh-symbolic",
    "integrate": "emblem-system-symbolic",
    "close": "window-close-symbolic",
}
REQUESTS = {
    "run": "The agent wants to run a command",
    "send": "The agent wants to type",
    "connect": "The agent wants to connect",
    "reconnect": "The agent wants to reconnect",
    "integrate": "The agent wants to set up this shell",
    "close": "The agent wants to close the session",
}
# GNOME's terminal palette. VTE's own has a blue that is unreadable on black.
FOREGROUND, BACKGROUND = "#ffffff", "#1d1d20"
PALETTE = (
    "#241f31 #c01c28 #2ec27e #f5c211 #1e78e4 #9841bb #0ab9dc #c0bfbc "
    "#5e5c64 #ed333b #57e389 #f8e45c #51a1ff #c061cb #4fd2fd #f6f5f4"
).split()
# Questions that programs ask the terminal. Replaying old ones from the backlog
# would make VTE type the answers into the remote shell.
QUERIES = re.compile(
    rb"\x1b\[[>=?]?[0-9;]*[cn]|\x1b\[[>?][0-9;]*[qu]|\x1b\[\??[0-9;]*\$p"
    rb"|\x1b\][0-9;]*;\?(?:\x07|\x1b\\)|\x1bP[+$]q.*?\x1b\\|\x1b\[1[0-9]t|\x1bZ"
)


# Where the side panels are, and how wide.
LAYOUT = Path(GLib.get_user_config_dir()) / "heimdallr" / "window.json"


def _load_layout() -> dict:
    layout = {"sessions": 240, "activity": 300, "swapped": False}
    try:
        saved = json.loads(LAYOUT.read_text())
        return {key: type(value)(saved.get(key, value)) for key, value in layout.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return layout


def _color(value: str) -> Gdk.RGBA:
    color = Gdk.RGBA()
    color.parse(value)
    return color


class Link(threading.Thread):
    """Connection to the daemon. Events are handed over on GTK's main loop."""

    def __init__(self, on_message, on_lost) -> None:
        super().__init__(daemon=True)
        self._on_message = on_message
        self._on_lost = on_lost
        self._sock = None
        self._lock = threading.Lock()

    def run(self) -> None:
        reason = "the daemon stopped"
        try:
            self._sock = client.connect(operator=True)
            self.send("subscribe", id=0)
            with self._sock.makefile("rb") as lines:
                for line in lines:
                    GLib.idle_add(self._on_message, json.loads(line))
        except (OSError, client.DaemonError) as error:
            reason = str(error)
        self._sock = None
        GLib.idle_add(self._on_lost, reason)

    def send(self, op: str, **params) -> None:
        sock = self._sock
        if sock is None:
            return
        try:
            with self._lock:
                sock.sendall(json.dumps({"op": op, **params}).encode() + b"\n")
        except OSError:
            pass  # the reading side reports it


class Terminal(Vte.Terminal):
    """A VTE without a process of its own: the daemon feeds it."""

    __gtype_name__ = "HeimdallrTerminal"

    def __init__(self, sid: str, link: Link) -> None:
        super().__init__(
            scrollback_lines=20000, scroll_on_output=False, scroll_on_keystroke=True,
            hexpand=True, vexpand=True, audible_bell=False,
        )  # fmt: skip
        self._sid = sid
        self._link = link
        self._size = None
        self.set_font(Pango.FontDescription("Monospace 11"))
        self.set_colors(_color(FOREGROUND), _color(BACKGROUND), [_color(c) for c in PALETTE])
        self.connect("commit", self._typed)
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._shortcut)
        self.add_controller(keys)

    def _typed(self, _terminal, typed: str, _size: int) -> None:
        data = base64.b64encode(typed.encode()).decode()
        self._link.send("input", session=self._sid, data=data)

    def _shortcut(self, _controller, key, _code, state) -> bool:
        wanted = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
        if state & wanted != wanted:
            return False
        if key in (Gdk.KEY_C, Gdk.KEY_c):
            self.copy_clipboard_format(Vte.Format.TEXT)
        elif key in (Gdk.KEY_V, Gdk.KEY_v):
            self.paste_clipboard()
        else:
            return False
        return True

    def do_size_allocate(self, width: int, height: int, baseline: int) -> None:
        Vte.Terminal.do_size_allocate(self, width, height, baseline)
        size = (self.get_column_count(), self.get_row_count())
        if size != self._size and self.get_mapped():
            self._size = size
            self._link.send("resize", session=self._sid, cols=size[0], rows=size[1])


class SessionRow(Gtk.ListBoxRow):
    def __init__(self, info: dict) -> None:
        super().__init__()
        self.sid = info["id"]
        self.waiting = False
        self.dot = Gtk.Image(icon_name="media-record-symbolic", pixel_size=10)
        self.title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.subtitle = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END)
        self.subtitle.add_css_class("caption")
        self.subtitle.add_css_class("dim-label")
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        labels.append(self.title)
        labels.append(self.subtitle)
        box = Gtk.Box(spacing=12, margin_top=8, margin_bottom=8, margin_start=6, margin_end=6)
        box.append(self.dot)
        box.append(labels)
        self.set_child(box)
        self.update(info)

    def update(self, info: dict) -> None:
        label, style = STATES[info["state"]]
        self.info = info
        self.title.set_label(info["name"] or info["id"])
        if info["paused"]:
            label, style = "Agent paused", "warning"
        if self.waiting:
            label, style = "Needs your approval", "warning"
        self.subtitle.set_label(label)
        self.dot.set_css_classes([style])

    def set_waiting(self, waiting: bool) -> None:
        self.waiting = waiting
        self.update(self.info)


class ActivityRow(Gtk.ListBoxRow):
    def __init__(self, entry: dict) -> None:
        super().__init__(activatable=False)
        self.detail = Gtk.Label(
            xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=True,
            lines=6, ellipsize=Pango.EllipsizeMode.END, css_classes=["monospace"],
        )  # fmt: skip
        self.note = Gtk.Label(xalign=0, wrap=True)
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        text.append(self.detail)
        text.append(self.note)
        icon = Gtk.Image(
            icon_name=ACTIONS.get(entry["action"], "system-run-symbolic"),
            valign=Gtk.Align.START, margin_top=2,
        )  # fmt: skip
        box = Gtk.Box(spacing=10, margin_top=6, margin_bottom=6, margin_start=6, margin_end=6)
        box.append(icon)
        box.append(text)
        self.set_child(box)
        self.update(entry)

    def update(self, entry: dict) -> None:
        self.detail.set_label(entry["detail"] or entry["action"])
        code = entry.get("exit_code")
        result, style = {
            "running": ("running…", "accent"),
            "refused": ("refused: " + entry.get("error", ""), "error"),
            "timeout": ("still running, the agent stopped waiting", "warning"),
        }.get(entry["status"], ("done", "dim-label"))
        if entry["status"] == "done" and entry["action"] == "run":
            if code is None:
                result, style = "interrupted", "error"
            else:
                result, style = f"exit code {code}", "error" if code else "success"
        clock = time.strftime("%H:%M:%S", time.localtime(entry["time"]))
        parts = [clock, result]
        if entry.get("seconds", 0) >= 1:
            parts.append(f"{entry['seconds']:g} s")
        self.note.set_label(" · ".join(parts))
        self.note.set_css_classes(["caption", style])


class ApprovalCard(Gtk.Box):
    """One request, under the terminal. It never takes the keyboard focus by itself."""

    def __init__(self, item: dict, link: Link) -> None:
        super().__init__(
            orientation=Gtk.Orientation.VERTICAL, spacing=8,
            margin_top=10, margin_bottom=10, margin_start=12, margin_end=12,
        )  # fmt: skip
        self._item = item
        self._link = link
        self._is_output = item["kind"] == "output"
        title = "Share this output with the agent?" if self._is_output else REQUESTS[item["action"]]
        labels = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, hexpand=True)
        labels.append(Gtk.Label(label=title, xalign=0, css_classes=["heading"]))
        if self._is_output:
            hint = "You can edit it first, for example to remove secrets."
            labels.append(Gtk.Label(label=hint, xalign=0, css_classes=["caption", "dim-label"]))
        self.refuse = Gtk.Button(label="Withhold" if self._is_output else "Decline")
        self.refuse.connect("clicked", lambda _: self._decide(False))
        self.approve = Gtk.Button(label="Share" if self._is_output else "Approve")
        self.approve.add_css_class("suggested-action")
        self.approve.connect("clicked", lambda _: self._decide(True))
        top = Gtk.Box(spacing=8)
        top.append(labels)
        for button in (self.refuse, self.approve):
            button.set_valign(Gtk.Align.CENTER)
            top.append(button)
        self.append(top)

        content = item["text"] if self._is_output else item["detail"]
        self.buffer = Gtk.TextBuffer(text=content)
        self.buffer.connect("changed", lambda _: self.approve.set_label("Share edited"))
        view = Gtk.TextView(
            buffer=self.buffer, monospace=True, editable=self._is_output,
            cursor_visible=self._is_output, wrap_mode=Gtk.WrapMode.WORD_CHAR,
            top_margin=8, bottom_margin=8, left_margin=8, right_margin=8,
        )  # fmt: skip
        if content:
            # Nothing may be approved unseen: show every line that fits, and always
            # show the scroll bar when some do not.
            lines = sum(1 + len(line) // 80 for line in content.split("\n"))
            height = min(20 * lines + 18, 260)
            scroller = Gtk.ScrolledWindow(
                child=view, min_content_height=height, overlay_scrolling=False,
                hscrollbar_policy=Gtk.PolicyType.NEVER, css_classes=["card"],
            )  # fmt: skip
            self.append(scroller)

    def _decide(self, approve: bool) -> None:
        for button in (self.refuse, self.approve):
            button.set_sensitive(False)
        params = {}
        if self._is_output and approve and self.approve.get_label() == "Share edited":
            start, end = self.buffer.get_bounds()
            params["text"] = self.buffer.get_text(start, end, True)
        self._link.send("decide", n=self._item["n"], approve=approve, **params)


class Window(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title="Heimdallr", default_width=1280, default_height=760)
        self.rows: dict[str, SessionRow] = {}
        self.terminals: dict[str, Terminal] = {}
        self.activity: dict[int, ActivityRow] = {}
        self.approvals: dict[int, dict] = {}
        self.review = {"output": False, "commands": False}
        self._build()
        self._place_panels(_load_layout())
        self._open_link()

    # -- layout ------------------------------------------------------------

    def _build(self) -> None:
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="New session")
        add.connect("clicked", lambda _: self._ask_host())
        self.list = Gtk.ListBox(css_classes=["navigation-sidebar"])
        self.list.set_activate_on_single_click(False)
        self.list.connect("row-activated", lambda _list, _row: self._ask_name())
        self.list.connect("row-selected", lambda _list, _row: self._show_selected())
        sidebar = Adw.ToolbarView(content=Gtk.ScrolledWindow(child=self.list, vexpand=True))
        swap = Gtk.Button(
            icon_name="object-flip-horizontal-symbolic", tooltip_text="Swap side panels"
        )
        swap.connect("clicked", lambda _: self._swap_panels())
        heading = Adw.WindowTitle(title="Sessions")
        sidebar_bar = self.sidebar_bar = Adw.HeaderBar(title_widget=heading)
        sidebar_bar.pack_start(add)
        sidebar_bar.pack_start(swap)
        sidebar_bar.pack_end(self._review_button())
        sidebar.add_top_bar(sidebar_bar)

        self.pause = Gtk.ToggleButton(icon_name="media-playback-pause-symbolic")
        self.pause.connect("toggled", self._pause_toggled)
        self.private = Gtk.ToggleButton(icon_name="changes-prevent-symbolic")
        self.private.connect("toggled", self._privacy_toggled)
        self.reopen = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Reconnect")
        self.reopen.connect("clicked", lambda _: self._send("reconnect", wait=0))
        self.rename = Gtk.Button(icon_name="document-edit-symbolic", tooltip_text="Rename session")
        self.rename.connect("clicked", lambda _: self._ask_name())
        self.end = Gtk.Button()
        self.end.connect("clicked", lambda _: self._close_clicked())
        self.show_log = Gtk.ToggleButton(
            icon_name="view-list-symbolic", active=True, tooltip_text="Agent activity"
        )
        self.heading = Adw.WindowTitle(title="Heimdallr")
        bar = self.bar = Adw.HeaderBar(title_widget=self.heading)
        bar.pack_start(self.pause)
        bar.pack_start(self.private)
        bar.pack_start(self.rename)
        bar.pack_end(self.show_log)
        bar.pack_end(self.end)
        bar.pack_end(self.reopen)

        self.banner = Adw.Banner(title="")
        self.banner.connect("button-clicked", lambda _: self._open_link())
        self.stack = Gtk.Stack(vexpand=True)
        self.stack.add_named(
            Adw.StatusPage(
                icon_name=APP_ID, title="No sessions",
                description="Sessions opened by the agent appear here.",
            ),
            "empty",
        )  # fmt: skip

        self.log = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.log.add_css_class("navigation-sidebar")
        self.log.set_placeholder(
            Gtk.Label(label="No activity yet", margin_top=24, css_classes=["dim-label"])
        )
        self.log.set_filter_func(lambda row: row.sid == self._selected())
        log_view = Gtk.ScrolledWindow(
            child=self.log, hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True
        )
        self.card = Adw.Bin(visible=False)
        main = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main.append(self.stack)
        main.append(self.card)
        log_view.add_css_class("sidebar-pane")
        log_view.set_size_request(200, -1)
        self.activity_split = self._split(log_view, main)
        log_view.bind_property(
            "visible", self.show_log, "active",
            GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE,
        )  # fmt: skip

        content = Adw.ToolbarView(content=self.activity_split)
        content.add_top_bar(bar)
        content.add_top_bar(self.banner)
        sidebar.add_css_class("sidebar-pane")
        sidebar.set_size_request(200, -1)
        self.sessions_split = self._split(sidebar, content)
        self.set_content(self.sessions_split)
        self._show_selected()

    @staticmethod
    def _split(panel: Gtk.Widget, main: Gtk.Widget) -> Gtk.Paned:
        # The panel is always the start child, so the position is its width.
        return Gtk.Paned(
            start_child=panel, end_child=main, vexpand=True,
            resize_start_child=False, shrink_start_child=False, shrink_end_child=False,
        )  # fmt: skip

    def _place_panels(self, layout: dict) -> None:
        self.sessions_split.set_position(layout["sessions"])
        self.activity_split.set_position(layout["activity"])
        self._set_swapped(layout["swapped"])

    def _set_swapped(self, swapped: bool) -> None:
        """Sessions on the left and activity on the right, or the other way round."""
        self.swapped = swapped
        # A right-to-left Paned has its start child on the right. Its children keep
        # their own direction, and the terminals stay where they are in the tree.
        left, right = Gtk.TextDirection.LTR, Gtk.TextDirection.RTL
        self.sessions_split.set_direction(right if swapped else left)
        self.activity_split.set_direction(left if swapped else right)
        # Window buttons belong to the outer corners only.
        self.sidebar_bar.set_show_start_title_buttons(not swapped)
        self.sidebar_bar.set_show_end_title_buttons(swapped)
        self.sidebar_bar.set_show_title(not swapped)  # no room next to the window buttons
        self.bar.set_show_start_title_buttons(swapped)
        self.bar.set_show_end_title_buttons(not swapped)

    def _swap_panels(self) -> None:
        self._set_swapped(not self.swapped)
        self.save_layout()

    def save_layout(self) -> None:
        layout = {
            "sessions": self.sessions_split.get_position(),
            "activity": self.activity_split.get_position(),
            "swapped": self.swapped,
        }
        try:
            LAYOUT.parent.mkdir(parents=True, exist_ok=True)
            LAYOUT.write_text(json.dumps(layout))
        except OSError as error:
            print(f"heimdallr: cannot save the window layout: {error}", file=sys.stderr)

    def do_close_request(self) -> bool:
        self.save_layout()
        return Adw.ApplicationWindow.do_close_request(self)

    def minimize_to_tray(self) -> None:
        tray = self.get_application().tray
        if tray and tray.available:
            self.set_visible(False)
        else:
            self.minimize()

    def _review_button(self) -> Gtk.MenuButton:
        self.switches = {
            "output": Adw.SwitchRow(
                title="Approve outputs", subtitle="Before the agent can read them"
            ),
            "commands": Adw.SwitchRow(title="Approve commands", subtitle="Before they are run"),
        }
        rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        for switch in self.switches.values():
            switch.connect("notify::active", lambda *_: self._review_changed())
            rows.append(switch)
        rows.set_size_request(320, -1)
        self.review_button = Gtk.MenuButton(
            icon_name="security-high-symbolic", tooltip_text="Approvals",
            popover=Gtk.Popover(child=rows),
        )  # fmt: skip
        return self.review_button

    # -- daemon ------------------------------------------------------------

    def _open_link(self) -> None:
        self.banner.set_revealed(False)
        self.link = Link(self._received, self._lost)
        self.link.start()

    def _lost(self, reason: str) -> None:
        self.banner.set_title(f"Cannot reach the daemon: {reason}")
        self.banner.set_button_label("Retry")
        self.banner.set_revealed(True)

    def _received(self, message: dict) -> None:
        if "error" in message:
            alert = Adw.AlertDialog(heading="Operation failed", body=message["error"])
            alert.add_response("ok", "Close")
            alert.present(self)
        elif message.get("id") == 0 and "event" not in message:
            self._load(message["result"])
        elif (event := message.get("event")) == "output":
            if terminal := self.terminals.get(message["id"]):
                terminal.feed(base64.b64decode(message["data"]))
        elif event == "session":
            self._update_session(message["session"])
        elif event == "removed":
            self._remove_session(message["id"])
        elif event == "activity":
            self._update_activity(message["entry"])
        elif event == "review":
            self._show_review(message["settings"])
        elif event == "approval":
            self._add_approval(message["item"])
        elif event == "decided":
            self.approvals.pop(message["n"], None)
            self._show_approvals()

    def _load(self, state: dict) -> None:
        for sid in list(self.rows):
            self._remove_session(sid)
        self.log.remove_all()
        self.activity.clear()
        self.approvals.clear()
        self._show_review(state["review"])
        for info in state["sessions"]:
            backlog = base64.b64decode(info.pop("backlog"))
            self._update_session(info)
            self.terminals[info["id"]].feed(QUERIES.sub(b"", backlog))
        for entry in state["activity"]:
            self._update_activity(entry)
        for item in state["approvals"]:
            self.approvals[item["n"]] = item
        self._show_approvals()

    def _send(self, op: str, **params) -> None:
        if sid := self._selected():
            self.link.send(op, session=sid, **params)

    # -- sessions ----------------------------------------------------------

    def _selected(self) -> str | None:
        row = self.list.get_selected_row()
        return row.sid if row else None

    def _update_session(self, info: dict) -> None:
        sid = info["id"]
        if row := self.rows.get(sid):
            row.update(info)
        else:
            row = self.rows[sid] = SessionRow(info)
            terminal = self.terminals[sid] = Terminal(sid, self.link)
            self.stack.add_named(Gtk.ScrolledWindow(child=terminal), "session:" + sid)
            self.list.append(row)
            self.list.select_row(row)
        if sid == self._selected():
            self._show_controls()

    def _remove_session(self, sid: str) -> None:
        self.stack.remove(self.stack.get_child_by_name("session:" + sid))
        del self.terminals[sid]
        self.list.remove(self.rows.pop(sid))
        if self.rows:
            self.list.select_row(next(reversed(self.rows.values())))
        self._show_selected()

    def _show_selected(self) -> None:
        sid = self._selected()
        self.stack.set_visible_child_name("session:" + sid if sid else "empty")
        if sid:
            self.terminals[sid].grab_focus()
        self._show_controls()
        self._show_approvals()
        self.log.invalidate_filter()

    def _show_controls(self) -> None:
        sid = self._selected()
        for button in (self.pause, self.private, self.rename, self.reopen, self.end):
            button.set_visible(sid is not None)
        if sid is None:
            self.heading.set_title("Heimdallr")
            self.heading.set_subtitle("")
            return
        info = self.rows[sid].info
        closed = info["state"] == "closed"
        target = f"{info['user']}@{info['host']}" if info["user"] else info["host"]
        state = STATES[info["state"]][0]
        self.heading.set_title(info["name"] or target)
        self.heading.set_subtitle(f"{target} · {state}" if info["name"] else state)
        self.reopen.set_visible(closed)
        self.pause.set_active(info["paused"])
        self.pause.set_tooltip_text("Resume the agent" if info["paused"] else "Pause the agent")
        self.private.set_active(info["private"])
        self.private.set_tooltip_text(
            "End private input" if info["private"] else "Start private input"
        )
        self.end.set_label("Remove" if closed else "Disconnect")

    def _pause_toggled(self, button: Gtk.ToggleButton) -> None:
        sid = self._selected()
        if sid and button.get_active() != self.rows[sid].info["paused"]:
            self._send("pause", paused=button.get_active())

    def _privacy_toggled(self, button: Gtk.ToggleButton) -> None:
        sid = self._selected()
        if sid and button.get_active() != self.rows[sid].info["private"]:
            self._send("privacy", enabled=button.get_active())

    def _close_clicked(self) -> None:
        sid = self._selected()
        if sid is None:
            return
        if self.rows[sid].info["state"] != "busy":
            self._send("close")
            return
        alert = Adw.AlertDialog(
            heading="Close the connection?", body="A command is running and will be interrupted."
        )
        alert.add_response("no", "Cancel")
        alert.add_response("yes", "Close")
        alert.set_response_appearance("yes", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.connect(
            "response::yes", lambda *_: self.link.send("close", session=sid)
        )
        alert.present(self)

    def _ask_name(self) -> None:
        sid = self._selected()
        if sid is None:
            return
        name = self.rows[sid].info["name"]
        entry = Gtk.Entry(text=name, placeholder_text=sid, max_length=60, activates_default=True)
        alert = Adw.AlertDialog(
            heading="Rename session", body="Leave it empty to go back to the original name.",
            extra_child=entry, default_response="rename", close_response="cancel",
        )  # fmt: skip
        alert.add_response("cancel", "Cancel")
        alert.add_response("rename", "Rename")
        alert.set_response_appearance("rename", Adw.ResponseAppearance.SUGGESTED)
        alert.connect(
            "response::rename",
            lambda *_: self.link.send("rename", session=sid, name=entry.get_text()),
        )
        alert.present(self)
        entry.grab_focus()

    def _ask_host(self) -> None:
        entry = Gtk.Entry(placeholder_text="user@host:port", activates_default=True)
        alert = Adw.AlertDialog(
            heading="New session", body="A host from ~/.ssh/config, or an address.",
            extra_child=entry, default_response="open", close_response="cancel",
        )  # fmt: skip
        alert.add_response("cancel", "Cancel")
        alert.add_response("open", "Connect")
        alert.set_response_appearance("open", Adw.ResponseAppearance.SUGGESTED)

        def opened(*_) -> None:
            target = r"(?:(.+)@)?(\[.+\]|[^:]+)(?::(\d+))?"
            match = re.fullmatch(target, entry.get_text().strip())
            if match:
                self.link.send(
                    "connect", host=match[2].strip("[]"), user=match[1],
                    port=int(match[3]) if match[3] else None, wait=0,
                )  # fmt: skip

        alert.connect("response::open", opened)
        alert.present(self)

    # -- approvals ---------------------------------------------------------

    def _show_review(self, settings: dict) -> None:
        self.review = settings
        for name, switch in self.switches.items():
            switch.set_active(settings[name])
        active = any(settings.values())
        if active:
            self.review_button.add_css_class("accent")
        else:
            self.review_button.remove_css_class("accent")

    def _review_changed(self) -> None:
        wanted = {name: switch.get_active() for name, switch in self.switches.items()}
        # While _show_review sets the switches one by one, it is not the user's doing.
        if wanted != self.review and self.review_button.get_active():
            self.link.send("review", **wanted)

    def _add_approval(self, item: dict) -> None:
        self.approvals[item["n"]] = item
        self._show_approvals()
        if not self.is_active():
            notice = Gio.Notification.new("The agent needs your approval")
            info = self.rows[item["session"]].info
            notice.set_body(info["name"] or info["id"])
            self.get_application().send_notification("approval", notice)

    def _show_approvals(self) -> None:
        waiting = {item["session"] for item in self.approvals.values()}
        for sid, row in self.rows.items():
            row.set_waiting(sid in waiting)
        if not waiting and (app := self.get_application()):
            app.withdraw_notification("approval")
        selected = self._selected()
        item = next((i for i in self.approvals.values() if i["session"] == selected), None)
        shown = getattr(self.card.get_child(), "number", None)
        if item is None:
            self.card.set_child(None)
        elif item["n"] != shown:  # do not lose edits in progress
            card = ApprovalCard(item, self.link)
            card.number = item["n"]
            self.card.set_child(card)
        self.card.set_visible(item is not None)

    # -- activity ----------------------------------------------------------

    def _update_activity(self, entry: dict) -> None:
        if row := self.activity.get(entry["n"]):
            row.update(entry)
            return
        row = ActivityRow(entry)
        row.sid = entry["session"]
        self.activity[entry["n"]] = row
        self.log.prepend(row)
        if len(self.activity) > 500:
            oldest = next(iter(self.activity))
            self.log.remove(self.activity.pop(oldest))


# The minimize button of the title bar activates this action: take it over.
Window.install_action("window.minimize", None, lambda window, *_: window.minimize_to_tray())


class App(Adw.Application):
    def __init__(self) -> None:
        super().__init__(application_id=APP_ID)
        self.window: Window | None = None
        self.tray: Tray | None = None

    def do_activate(self) -> None:
        if self.window is None:
            # Find the icon even when only the source tree is there.
            data = str(Path(__file__).parent.parent / "data")
            Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(data)
            self.window = Window(self)
            if bus := self.get_dbus_connection():
                entries = [("Show Heimdallr", self.activate), ("Quit", self._quit)]
                self.tray = Tray(bus, APP_ID, "Heimdallr", data, entries)
        self.window.present()

    def _quit(self) -> None:
        self.window.save_layout()
        self.quit()


def run() -> None:
    GLib.set_prgname(APP_ID)
    sys.exit(App().run([]))
