"""The tray icon, spoken directly over D-Bus: GTK 4 has none of its own.

Two standard interfaces: StatusNotifierItem for the icon, and dbusmenu for its menu.
"""

from collections.abc import Callable

from gi.repository import Gio, GLib

WATCHER = "org.kde.StatusNotifierWatcher"
ITEM = "org.kde.StatusNotifierItem"
MENU = "com.canonical.dbusmenu"
ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/StatusNotifierItem/Menu"

INTERFACES = f"""
<node>
  <interface name="{ITEM}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
  </interface>
  <interface name="{MENU}">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" direction="in"/><arg type="i" direction="in"/><arg type="as" direction="in"/>
      <arg type="u" direction="out"/><arg type="(ia{{sv}}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" direction="in"/><arg type="as" direction="in"/>
      <arg type="a(ia{{sv}})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" direction="in"/><arg type="s" direction="in"/>
      <arg type="v" direction="in"/><arg type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" direction="in"/><arg type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" direction="in"/><arg type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" direction="in"/>
      <arg type="ai" direction="out"/><arg type="ai" direction="out"/>
    </method>
  </interface>
</node>
"""


class Tray:
    """An icon whose first menu entry is also what activating the icon does."""

    def __init__(
        self,
        connection: Gio.DBusConnection,
        name: str,
        title: str,
        icon_path: str,
        entries: list[tuple[str, Callable[[], None]]],
    ) -> None:
        self.available = False  # is there a tray showing the icon?
        self._connection = connection
        self._entries = entries
        properties = {
            ITEM: {
                "Category": GLib.Variant("s", "ApplicationStatus"),
                "Id": GLib.Variant("s", name),
                "Title": GLib.Variant("s", title),
                "Status": GLib.Variant("s", "Active"),
                "IconName": GLib.Variant("s", name),
                "IconThemePath": GLib.Variant("s", icon_path),
                "ItemIsMenu": GLib.Variant("b", False),
                "Menu": GLib.Variant("o", MENU_PATH),
            },
            MENU: {
                "Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant("as", []),
            },
        }
        node = Gio.DBusNodeInfo.new_for_xml(INTERFACES)
        for path, interface in ((ITEM_PATH, ITEM), (MENU_PATH, MENU)):
            connection.register_object(
                path, node.lookup_interface(interface), self._called,
                lambda _c, _s, _p, interface, key: properties[interface][key], None,
            )  # fmt: skip
        # The tray can come and go: GNOME's, for one, leaves while the screen is locked.
        Gio.bus_watch_name_on_connection(
            connection, WATCHER, Gio.BusNameWatcherFlags.NONE, self._appeared, self._vanished
        )

    def _appeared(self, *_) -> None:
        self._connection.call(
            WATCHER, "/StatusNotifierWatcher", WATCHER, "RegisterStatusNotifierItem",
            GLib.Variant("(s)", (ITEM_PATH,)), None, Gio.DBusCallFlags.NONE, -1, None,
            self._registered,
        )  # fmt: skip

    def _registered(self, connection: Gio.DBusConnection, result: Gio.AsyncResult) -> None:
        try:
            connection.call_finish(result)
            self.available = True
        except GLib.Error:
            self.available = False

    def _vanished(self, *_) -> None:
        self.available = False

    # -- requests from the tray --------------------------------------------

    def _called(self, _connection, _sender, _path, _interface, method, params, invocation) -> None:
        args = params.unpack()
        reply = None
        if method == "Activate":
            self._entries[0][1]()
        elif method == "Event":
            self._event(args[0], args[1])
        elif method == "EventGroup":
            for number, kind, _data, _time in args[0]:
                self._event(number, kind)
            reply = GLib.Variant("(ai)", ([],))
        elif method == "GetLayout":
            reply = GLib.Variant("(u(ia{sv}av))", (1, self._layout(args[0], args[1])))
        elif method == "GetGroupProperties":
            wanted = args[0] or range(len(self._entries) + 1)
            found = [(n, self._properties(n)) for n in wanted if 0 <= n <= len(self._entries)]
            reply = GLib.Variant("(a(ia{sv}))", (found,))
        elif method == "GetProperty":
            value = self._properties(args[0]).get(args[1])
            if value is None:
                invocation.return_dbus_error(f"{MENU}.Error", "no such property")
                return
            reply = GLib.Variant("(v)", (value,))
        elif method == "AboutToShow":
            reply = GLib.Variant("(b)", (False,))
        elif method == "AboutToShowGroup":
            reply = GLib.Variant("(aiai)", ([], []))
        invocation.return_value(reply)

    def _event(self, number: int, kind: str) -> None:
        if kind == "clicked" and 1 <= number <= len(self._entries):
            # Later: the tray must get its answer even if the entry quits the program.
            GLib.idle_add(self._entries[number - 1][1])

    def _properties(self, number: int) -> dict[str, GLib.Variant]:
        """Entry 0 is the menu itself, the others count from 1."""
        if number == 0:
            return {"children-display": GLib.Variant("s", "submenu")}
        if 1 <= number <= len(self._entries):
            return {"label": GLib.Variant("s", self._entries[number - 1][0])}
        return {}

    def _layout(self, parent: int, depth: int) -> tuple:
        children = []
        if parent == 0 and depth != 0:
            children = [
                GLib.Variant("(ia{sv}av)", (n, self._properties(n), []))
                for n in range(1, len(self._entries) + 1)
            ]
        return parent, self._properties(parent), children
