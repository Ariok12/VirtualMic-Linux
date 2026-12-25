"""Native DBus StatusNotifierItem tray icon (works on KDE Plasma Wayland with GTK 4).

Avoids pystray and GTK 3/AppIndicator conflicts by speaking the freedesktop/KDE
StatusNotifierItem protocol directly over Gio.DBus.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from gi.repository import Gio, GLib

_SNI_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
  </interface>
</node>
"""

_ITEM_PATH = "/StatusNotifierItem"
_WATCHER_NAME = "org.kde.StatusNotifierWatcher"
_WATCHER_PATH = "/StatusNotifierWatcher"
_WATCHER_IFACE = "org.kde.StatusNotifierWatcher"


class StatusNotifierTray:
    """Minimal, dependency-free StatusNotifierItem implementation for GTK 4 apps."""

    def __init__(
        self,
        *,
        on_activate: Callable[[], None],
        on_secondary_activate: Callable[[], None] | None = None,
        icon_name: str = "audio-input-microphone",
        icon_path: Path | None = None,
        title: str = "VirtualMic Server",
    ) -> None:
        self._on_activate = on_activate
        self._on_secondary = on_secondary_activate
        self._icon_name = icon_name
        self._icon_theme_path = str(icon_path.parent) if icon_path and icon_path.exists() else ""
        self._title = title
        self._tooltip_text = "Starting..."
        self._status = "Active"
        self._bus: Gio.DBusConnection | None = None
        self._reg_id: int = 0
        self._bus_name: str = ""
        self._owner_id: int = 0
        self._active = False

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> bool:
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            node_info = Gio.DBusNodeInfo.new_for_xml(_SNI_XML)
            iface_info = node_info.lookup_interface("org.kde.StatusNotifierItem")
            self._reg_id = self._bus.register_object(
                _ITEM_PATH,
                iface_info,
                self._on_method_call,
                self._on_get_property,
                None,
            )
            self._bus_name = f"org.kde.StatusNotifierItem-{GLib.get_user_name()}-virtualmic"
            self._owner_id = Gio.bus_own_name_on_connection(
                self._bus,
                self._bus_name,
                Gio.BusNameOwnerFlags.REPLACE,
                self._on_name_acquired,
                None,
            )
            self._active = True
            return True
        except Exception:
            self._active = False
            return False

    def _on_name_acquired(self, conn: Gio.DBusConnection, name: str) -> None:
        try:
            conn.call(
                _WATCHER_NAME,
                _WATCHER_PATH,
                _WATCHER_IFACE,
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (name,)),
                None,
                Gio.DBusCallFlags.NONE,
                1000,
                None,
                None,
            )
        except Exception:
            pass

    def _on_method_call(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        method: str,
        _params: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        if method in ("Activate", "ContextMenu"):
            GLib.idle_add(self._on_activate)
        elif method == "SecondaryActivate" and self._on_secondary is not None:
            GLib.idle_add(self._on_secondary)
        invocation.return_value(None)

    def _on_get_property(
        self,
        _conn: Gio.DBusConnection,
        _sender: str,
        _path: str,
        _iface: str,
        prop_name: str,
    ) -> GLib.Variant:
        if prop_name == "Category":
            return GLib.Variant("s", "Hardware")
        if prop_name == "Id":
            return GLib.Variant("s", "virtualmic-linux")
        if prop_name == "Title":
            return GLib.Variant("s", self._title)
        if prop_name == "Status":
            return GLib.Variant("s", self._status)
        if prop_name == "WindowId":
            return GLib.Variant("i", 0)
        if prop_name == "IconName":
            return GLib.Variant("s", self._icon_name)
        if prop_name == "IconThemePath":
            return GLib.Variant("s", self._icon_theme_path)
        if prop_name == "ItemIsMenu":
            return GLib.Variant("b", False)
        if prop_name == "ToolTip":
            return GLib.Variant("(sa(iiay)ss)", (self._icon_name, [], self._title, self._tooltip_text))
        return GLib.Variant("s", "")

    def update(self, tooltip: str, muted: bool = False, connected: bool = False) -> None:
        self._tooltip_text = tooltip
        new_icon = (
            "microphone-sensitivity-muted-symbolic"
            if muted
            else ("audio-input-microphone" if connected else "audio-input-microphone-symbolic")
        )
        icon_changed = new_icon != self._icon_name
        self._icon_name = new_icon

        if self._bus is not None and self._active:
            try:
                self._bus.emit_signal(
                    None,
                    _ITEM_PATH,
                    "org.kde.StatusNotifierItem",
                    "NewToolTip",
                    None,
                )
                if icon_changed:
                    self._bus.emit_signal(
                        None,
                        _ITEM_PATH,
                        "org.kde.StatusNotifierItem",
                        "NewIcon",
                        None,
                    )
            except Exception:
                pass

    def stop(self) -> None:
        self._active = False
        if self._owner_id:
            try:
                Gio.bus_unown_name(self._owner_id)
            except Exception:
                pass
            self._owner_id = 0
        if self._bus is not None and self._reg_id:
            try:
                self._bus.unregister_object(self._reg_id)
            except Exception:
                pass
            self._reg_id = 0
        self._bus = None
