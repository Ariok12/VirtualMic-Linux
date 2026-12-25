"""Modern GTK 4 + Libadwaita GUI for VirtualMic Linux."""

from __future__ import annotations

import math
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from . import __version__  # noqa: E402
from .audio_backend import AudioSink  # noqa: E402
from .config import ServerConfig, save_config  # noqa: E402
from .dsp import MIN_DB  # noqa: E402
from .engine import EngineSnapshot, VirtualMicEngine  # noqa: E402
from .tray import StatusNotifierTray  # noqa: E402

_CSS = """
.status-pill {
    border-radius: 999px;
    padding: 3px 10px;
    font-weight: 700;
    font-size: 11px;
    letter-spacing: 0.5px;
}
.pill-listening { background: alpha(@accent_color, 0.18); color: @accent_color; }
.pill-connected { background: alpha(#2ecc71, 0.22); color: #2ecc71; }
.pill-disconnected { background: alpha(#f39c12, 0.22); color: #f39c12; }
.pill-error { background: alpha(#e74c3c, 0.22); color: #e74c3c; }
.metric-title { font-size: 11px; opacity: 0.65; }
.metric-value { font-size: 14px; font-weight: 600; font-feature-settings: "tnum"; }
.mono-ip { font-family: monospace; font-weight: 600; font-size: 13px; }
"""


def _db_to_norm(db: float) -> float:
    """Map [-60, 0] dBFS to [0.0, 1.0]."""
    if db <= -60.0:
        return 0.0
    if db >= 0.0:
        return 1.0
    return (db + 60.0) / 60.0


def _format_duration(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


class LevelMeter(Gtk.DrawingArea):
    """Smooth segmented dBFS VU meter with peak hold."""

    def __init__(self) -> None:
        super().__init__()
        self.set_content_height(18)
        self.set_hexpand(True)
        self._rms_norm = 0.0
        self._peak_norm = 0.0
        self._hold_norm = 0.0
        self._muted = False
        self._gate_closed = False
        self.set_draw_func(self._draw)

    def update(self, rms_db: float, peak_db: float, hold_db: float, muted: bool, gate_closed: bool) -> None:
        target_rms = _db_to_norm(rms_db) if not muted else 0.0
        target_peak = _db_to_norm(peak_db) if not muted else 0.0
        self._rms_norm = max(target_rms, self._rms_norm * 0.80)
        self._peak_norm = max(target_peak, self._peak_norm * 0.78)
        self._hold_norm = _db_to_norm(hold_db) if not muted else 0.0
        self._muted = muted
        self._gate_closed = gate_closed
        self.queue_draw()

    def _draw(self, _area: Gtk.DrawingArea, cr, width: int, height: int) -> None:
        segments = 28
        gap = 3.0
        seg_w = max(2.0, (width - gap * (segments - 1)) / segments)
        radius = 2.0
        lit_count = int(round(self._peak_norm * segments))
        hold_idx = int(round(self._hold_norm * (segments - 1))) if self._hold_norm > 0.02 else -1

        for i in range(segments):
            x = i * (seg_w + gap)
            ratio = i / max(1, segments - 1)
            if self._muted:
                cr.set_source_rgba(0.6, 0.6, 0.6, 0.25)
            elif i < lit_count or i == hold_idx:
                if ratio < 0.62:
                    cr.set_source_rgba(0.18, 0.80, 0.44, 0.95 if i < lit_count else 0.75)
                elif ratio < 0.84:
                    cr.set_source_rgba(0.95, 0.77, 0.06, 0.95 if i < lit_count else 0.75)
                else:
                    cr.set_source_rgba(0.91, 0.30, 0.24, 0.95 if i < lit_count else 0.80)
            else:
                alpha = 0.14 if not self._gate_closed else 0.09
                cr.set_source_rgba(0.55, 0.55, 0.58, alpha)

            # Rounded rectangle
            cr.new_sub_path()
            cr.arc(x + seg_w - radius, radius, radius, -math.pi / 2, 0)
            cr.arc(x + seg_w - radius, height - radius, radius, 0, math.pi / 2)
            cr.arc(x + radius, height - radius, radius, math.pi / 2, math.pi)
            cr.arc(x + radius, radius, radius, math.pi, 3 * math.pi / 2)
            cr.close_path()
            cr.fill()


class VirtualMicWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application, engine: VirtualMicEngine, config: ServerConfig) -> None:
        super().__init__(application=app, title="VirtualMic Linux")
        self.set_icon_name("virtualmic-linux")
        self.engine = engine
        self.config = config
        self._sinks: list[AudioSink] = []
        self._updating_controls = False
        self._quitting = False
        self._timer_id: int | None = None

        self.set_default_size(500, 650)
        self.set_resizable(True)
        self.connect("close-request", self._on_close_request)

        icon_path = Path(__file__).resolve().parent.parent / "assets" / "virtualmic.png"
        self.tray = StatusNotifierTray(
            on_activate=self._toggle_visibility,
            on_secondary_activate=self._toggle_mute_from_tray,
            icon_path=icon_path if icon_path.exists() else None,
            title="VirtualMic Linux",
        )
        self.tray.start()

        self._build_ui()
        self._refresh_sinks()
        self._timer_id = GLib.timeout_add(50, self._tick)

    def _build_ui(self) -> None:
        toolbar_view = Adw.ToolbarView()
        self.set_content(toolbar_view)

        header = Adw.HeaderBar()
        title_widget = Adw.WindowTitle(title="VirtualMic Linux", subtitle=f"UDP {self.config.port} · v{__version__}")
        header.set_title_widget(title_widget)

        tray_btn = Gtk.Button(icon_name="go-down-symbolic", tooltip_text="Minimize to tray")
        tray_btn.connect("clicked", lambda *_: self.set_visible(False))
        header.pack_start(tray_btn)

        quit_btn = Gtk.Button(icon_name="system-shutdown-symbolic", tooltip_text="Quit server")
        quit_btn.add_css_class("destructive-action")
        quit_btn.connect("clicked", lambda *_: self.quit_app())
        header.pack_end(quit_btn)

        toolbar_view.add_top_bar(header)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        toolbar_view.set_content(scrolled)

        clamp = Adw.Clamp(maximum_size=560)
        clamp.set_margin_top(12)
        clamp.set_margin_bottom(18)
        clamp.set_margin_start(14)
        clamp.set_margin_end(14)
        scrolled.set_child(clamp)

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        clamp.set_child(root)

        # --- Connection & Level Card ---
        conn_group = Adw.PreferencesGroup(title="Stream Status")
        root.append(conn_group)

        status_row = Adw.ActionRow(title="Server", subtitle="Waiting for phone...")
        self.status_row = status_row
        self.status_pill = Gtk.Label(label="STARTING")
        self.status_pill.add_css_class("status-pill")
        self.status_pill.add_css_class("pill-listening")
        self.status_pill.set_valign(Gtk.Align.CENTER)
        status_row.add_suffix(self.status_pill)
        conn_group.add(status_row)

        primary_ip = self.engine.snapshot().local_ips[0] if self.engine.snapshot().local_ips else "127.0.0.1"
        ip_row = Adw.ActionRow(title="Connect Android App To", subtitle=f"{primary_ip}:{self.config.port}")
        self.ip_row = ip_row
        copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy IP address")
        copy_btn.set_valign(Gtk.Align.CENTER)
        copy_btn.add_css_class("flat")
        copy_btn.connect("clicked", self._on_copy_ip)
        ip_row.add_suffix(copy_btn)
        conn_group.add(ip_row)

        meter_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        meter_card.set_margin_top(8)
        meter_card.set_margin_bottom(8)
        meter_card.set_margin_start(12)
        meter_card.set_margin_end(12)

        meter_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.meter_label = Gtk.Label(label="Input Level", xalign=0)
        self.meter_label.add_css_class("metric-title")
        self.meter_label.set_hexpand(True)
        meter_header.append(self.meter_label)

        self.db_label = Gtk.Label(label="-∞ dBFS")
        self.db_label.add_css_class("metric-title")
        meter_header.append(self.db_label)
        meter_card.append(meter_header)

        meter_controls = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.meter = LevelMeter()
        meter_controls.append(self.meter)

        self.mute_btn = Gtk.ToggleButton(icon_name="audio-input-microphone-symbolic", tooltip_text="Mute mic (Ctrl+M)")
        self.mute_btn.set_active(self.config.muted)
        self.mute_btn.connect("toggled", self._on_mute_toggled)
        meter_controls.append(self.mute_btn)
        meter_card.append(meter_controls)

        meter_row = Adw.PreferencesRow()
        meter_row.set_child(meter_card)
        conn_group.add(meter_row)

        self.gain_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 200, 5)
        self.gain_scale.set_value(int(round(self.config.gain * 100)))
        self.gain_scale.set_size_request(180, -1)
        self.gain_scale.set_valign(Gtk.Align.CENTER)
        self.gain_scale.connect("value-changed", self._on_gain_changed)
        gain_pct = int(round(self.config.gain * 100))
        gain_sub = "100% (bit-exact)" if gain_pct == 100 else (f"{gain_pct}% (boosted)" if gain_pct > 100 else f"{gain_pct}%")
        self.gain_row = Adw.ActionRow(title="Incoming Volume", subtitle=gain_sub)
        self.gain_row.add_suffix(self.gain_scale)
        conn_group.add(self.gain_row)

        # --- Virtual Microphone Routing ---
        routing_group = Adw.PreferencesGroup(title="Virtual Microphone &amp; Routing")
        root.append(routing_group)

        vmic_row = Adw.ActionRow(title="VirtualMic (Phone)", subtitle="Checking PipeWire / PulseAudio...")
        self.vmic_row = vmic_row
        recreate_btn = Gtk.Button(label="Recreate", tooltip_text="Recreate PipeWire virtual microphone")
        recreate_btn.set_valign(Gtk.Align.CENTER)
        recreate_btn.connect("clicked", self._on_recreate_mic)
        vmic_row.add_suffix(recreate_btn)
        routing_group.add(vmic_row)

        self.sink_combo = Adw.ComboRow(title="Output Sink", subtitle="Route incoming audio to")
        self.sink_model = Gtk.StringList()
        self.sink_combo.set_model(self.sink_model)
        self.sink_combo.connect("notify::selected", self._on_sink_selected)
        routing_group.add(self.sink_combo)

        self.default_mic_switch = Adw.SwitchRow(
            title="Set as Default Microphone",
            subtitle="Automatically switch back on exit",
        )
        self.default_mic_switch.set_active(self.config.set_as_default_mic)
        self.default_mic_switch.connect("notify::active", self._on_default_mic_toggled)
        routing_group.add(self.default_mic_switch)

        self.monitor_switch = Adw.SwitchRow(
            title="Local Monitoring (Sidetone)",
            subtitle="Play incoming audio on your speakers/headphones",
        )
        self.monitor_switch.set_active(self.config.monitor_enabled)
        self.monitor_switch.connect("notify::active", self._on_monitor_toggled)
        routing_group.add(self.monitor_switch)

        # --- Audio DSP & Latency ---
        dsp_group = Adw.PreferencesGroup(title="Audio Processing &amp; Latency")
        root.append(dsp_group)

        self.dsp_switch = Adw.SwitchRow(
            title="Enable Audio Processing (DSP)",
            subtitle="Off = bypass HPF, noise gate, and limiter (volume stays active)",
        )
        self.dsp_switch.set_active(self.config.dsp_enabled)
        self.dsp_switch.connect("notify::active", self._on_dsp_toggled)
        dsp_group.add(self.dsp_switch)

        self.buffer_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 10, 100, 5)
        self.buffer_scale.set_value(self.config.target_buffer_ms)
        self.buffer_scale.set_size_request(170, -1)
        self.buffer_scale.set_valign(Gtk.Align.CENTER)
        self.buffer_scale.connect("value-changed", self._on_buffer_changed)
        self.buffer_row = Adw.ActionRow(title="Jitter Buffer Target", subtitle=f"{self.config.target_buffer_ms} ms")
        self.buffer_row.add_suffix(self.buffer_scale)
        dsp_group.add(self.buffer_row)

        self.hpf_switch = Adw.SwitchRow(
            title="High-Pass Filter (80 Hz)",
            subtitle="Reduce desk rumble, wind, and AC hum",
        )
        self.hpf_switch.set_active(self.config.highpass_enabled)
        self.hpf_switch.connect("notify::active", self._on_hpf_toggled)
        dsp_group.add(self.hpf_switch)

        self.gate_switch = Adw.SwitchRow(
            title="Noise Gate",
            subtitle=f"Threshold: {self.config.noise_gate_db:.0f} dBFS",
        )
        self.gate_switch.set_active(self.config.noise_gate_enabled)
        self.gate_switch.connect("notify::active", self._on_gate_toggled)
        dsp_group.add(self.gate_switch)

        self.gate_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, -65, -20, 1)
        self.gate_scale.set_value(self.config.noise_gate_db)
        self.gate_scale.set_size_request(170, -1)
        self.gate_scale.set_valign(Gtk.Align.CENTER)
        self.gate_scale.connect("value-changed", self._on_gate_db_changed)
        self.gate_row = Adw.ActionRow(title="Gate Threshold", subtitle="Raise to silence stronger background noise")
        self.gate_row.add_suffix(self.gate_scale)
        dsp_group.add(self.gate_row)
        self._update_dsp_sensitivity()

        # --- Live Telemetry Grid ---
        stats_group = Adw.PreferencesGroup(title="Live Telemetry")
        root.append(stats_group)

        grid = Gtk.Grid(column_spacing=12, row_spacing=10, column_homogeneous=True)
        grid.set_margin_top(10)
        grid.set_margin_bottom(10)
        grid.set_margin_start(14)
        grid.set_margin_end(14)

        self.m_buffer = self._make_metric(grid, 0, 0, "BUFFER")
        self.m_jitter = self._make_metric(grid, 1, 0, "JITTER")
        self.m_rate = self._make_metric(grid, 2, 0, "PACKETS / BITRATE")
        self.m_format = self._make_metric(grid, 0, 1, "FORMAT")
        self.m_drops = self._make_metric(grid, 1, 1, "DROPS / UNDERRUNS")
        self.m_mdns = self._make_metric(grid, 2, 1, "DISCOVERY")

        stats_row = Adw.PreferencesRow()
        stats_row.set_child(grid)
        stats_group.add(stats_row)

        # Keyboard shortcut: Ctrl+M to mute
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_ctrl)

    def _make_metric(self, grid: Gtk.Grid, col: int, row: int, title: str) -> Gtk.Label:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        t = Gtk.Label(label=title, xalign=0)
        t.add_css_class("metric-title")
        v = Gtk.Label(label="--", xalign=0)
        v.add_css_class("metric-value")
        box.append(t)
        box.append(v)
        grid.attach(box, col, row, 1, 1)
        return v

    def _refresh_sinks(self) -> None:
        self._updating_controls = True
        try:
            self._sinks = self.engine.list_sinks()
            while self.sink_model.get_n_items() > 0:
                self.sink_model.remove(0)
            selected_idx = 0
            for idx, sink in enumerate(self._sinks):
                label = f"{sink.description}" + (" (Virtual)" if sink.is_virtual else "")
                self.sink_model.append(label)
                if sink.name == self.config.output_sink:
                    selected_idx = idx
            if self._sinks:
                self.sink_combo.set_selected(selected_idx)
        finally:
            self._updating_controls = False

    def _on_key_pressed(self, _ctrl, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval in (Gdk.KEY_m, Gdk.KEY_M):
            self.mute_btn.set_active(not self.mute_btn.get_active())
            return True
        return False

    def _on_copy_ip(self, _btn: Gtk.Button) -> None:
        snap = self.engine.snapshot()
        ip = snap.local_ips[0] if snap.local_ips else "127.0.0.1"
        clipboard = Gdk.Display.get_default().get_clipboard()
        clipboard.set(ip)
        self.ip_row.set_subtitle(f"{ip}:{snap.port} (copied)")

    def _on_mute_toggled(self, btn: Gtk.ToggleButton) -> None:
        muted = btn.get_active()
        self.engine.set_muted(muted)
        btn.set_icon_name("microphone-sensitivity-muted-symbolic" if muted else "audio-input-microphone-symbolic")
        if muted:
            btn.add_css_class("destructive-action")
        else:
            btn.remove_css_class("destructive-action")
        save_config(self.config)

    def _toggle_mute_from_tray(self) -> None:
        self.mute_btn.set_active(not self.mute_btn.get_active())

    def _toggle_visibility(self) -> None:
        if self.get_visible():
            self.set_visible(False)
        else:
            self.present()

    def _on_sink_selected(self, combo: Adw.ComboRow, _pspec) -> None:
        if self._updating_controls:
            return
        idx = combo.get_selected()
        if 0 <= idx < len(self._sinks):
            self.engine.set_output_sink(self._sinks[idx].name)
            save_config(self.config)

    def _on_recreate_mic(self, _btn: Gtk.Button) -> None:
        self.engine.recreate_virtual_mic()
        self._refresh_sinks()

    def _on_default_mic_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        self.engine.set_default_mic(row.get_active())
        save_config(self.config)

    def _on_monitor_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        self.engine.set_monitor(row.get_active())
        save_config(self.config)

    def _on_gain_changed(self, scale: Gtk.Scale) -> None:
        pct = int(round(scale.get_value()))
        self.engine.set_gain(pct / 100.0)
        sub = "100% (bit-exact)" if pct == 100 else (f"{pct}% (boosted)" if pct > 100 else f"{pct}%")
        self.gain_row.set_subtitle(sub)
        save_config(self.config)

    def _on_buffer_changed(self, scale: Gtk.Scale) -> None:
        ms = int(round(scale.get_value()))
        self.engine.set_buffer_ms(ms)
        self.buffer_row.set_subtitle(f"{ms} ms")
        save_config(self.config)

    def _on_hpf_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        self.engine.set_highpass(row.get_active())
        save_config(self.config)

    def _update_dsp_sensitivity(self) -> None:
        dsp_on = self.dsp_switch.get_active()
        self.hpf_switch.set_sensitive(dsp_on)
        self.gate_switch.set_sensitive(dsp_on)
        self.gate_row.set_sensitive(dsp_on and self.gate_switch.get_active())
        self.gate_scale.set_sensitive(dsp_on and self.gate_switch.get_active())

    def _on_dsp_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        self.engine.set_dsp_enabled(row.get_active())
        self._update_dsp_sensitivity()
        save_config(self.config)

    def _on_gate_toggled(self, row: Adw.SwitchRow, _pspec) -> None:
        enabled = row.get_active()
        self._update_dsp_sensitivity()
        self.engine.set_noise_gate(enabled)
        save_config(self.config)

    def _on_gate_db_changed(self, scale: Gtk.Scale) -> None:
        db = float(scale.get_value())
        self.engine.set_noise_gate(self.gate_switch.get_active(), threshold_db=db)
        self.gate_switch.set_subtitle(f"Threshold: {db:.0f} dBFS")
        save_config(self.config)

    def _set_pill(self, label: str, css_class: str) -> None:
        if self.status_pill.get_label() != label:
            self.status_pill.set_label(label)
        for cls in ("pill-listening", "pill-connected", "pill-disconnected", "pill-error"):
            if cls == css_class:
                self.status_pill.add_css_class(cls)
            else:
                self.status_pill.remove_css_class(cls)

    def _tick(self) -> bool:
        if self._quitting:
            return False
        s: EngineSnapshot = self.engine.snapshot()

        if s.state == "CONNECTED":
            self._set_pill("CONNECTED", "pill-connected")
            self.status_row.set_subtitle(f"{s.client_ip}:{s.client_port} · {_format_duration(s.connected_seconds)}")
        elif s.state == "LISTENING":
            self._set_pill("LISTENING", "pill-listening")
            self.status_row.set_subtitle(f"Waiting for Android app on UDP {s.port}")
        elif s.state == "DISCONNECTED":
            self._set_pill("WAITING", "pill-disconnected")
            self.status_row.set_subtitle("Stream timed out — waiting to reconnect")
        elif s.state == "ERROR":
            self._set_pill("ERROR", "pill-error")
            self.status_row.set_subtitle(s.error_message or "Network or audio error")
        else:
            self._set_pill("STOPPED", "pill-disconnected")
            self.status_row.set_subtitle("Stopped")

        if s.virtual_mic_ready:
            self.vmic_row.set_subtitle(f"Ready · {s.audio_backend}")
        else:
            self.vmic_row.set_subtitle(s.error_message or f"Inactive ({s.audio_backend})")

        self.meter.update(s.rms_db, s.peak_db, s.peak_hold_db, s.muted, s.gate_closed)
        if s.muted:
            self.db_label.set_label("MUTED")
        elif s.peak_db <= MIN_DB + 1:
            self.db_label.set_label("-∞ dBFS")
        else:
            gate_tag = " · GATE" if s.gate_closed else ""
            self.db_label.set_label(f"{s.peak_db:.1f} dBFS{gate_tag}")

        self.m_buffer.set_label(f"{s.buffer_ms:.0f} / {s.target_buffer_ms} ms")
        self.m_jitter.set_label(f"{s.jitter_ms:.1f} ms")
        self.m_rate.set_label(f"{s.packet_rate_hz:.0f} pkt/s · {s.bitrate_kbps:.0f} kbps")
        ch_str = "Stereo" if s.input_channels == 2 else "Mono"
        self.m_format.set_label(f"{s.input_sample_rate // 1000}kHz {ch_str} → 48kHz")
        self.m_drops.set_label(f"{s.packets_dropped} / {s.underruns}")
        self.m_mdns.set_label(s.mdns_backend)

        tooltip = (
            f"{s.state} · {s.client_ip}" if s.state == "CONNECTED" else f"{s.state} on UDP {s.port}"
        )
        if s.muted:
            tooltip += " (Muted)"
        self.tray.update(tooltip, muted=s.muted, connected=(s.state == "CONNECTED"))
        return True

    def _on_close_request(self, _win: Gtk.Window) -> bool:
        if not self._quitting and self.config.minimize_to_tray and self.tray.active:
            self.set_visible(False)
            return True
        self.quit_app()
        return True

    def quit_app(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        if self._timer_id is not None:
            GLib.source_remove(self._timer_id)
            self._timer_id = None
        save_config(self.config)
        self.tray.stop()
        self.engine.stop()
        app = self.get_application()
        if app is not None:
            app.quit()


class VirtualMicGtkApp(Adw.Application):
    def __init__(self, config: ServerConfig, dry_run: bool = False) -> None:
        super().__init__(application_id="io.github.ariok12.VirtualMicLinux", flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.config = config
        self.dry_run = dry_run
        self.engine = VirtualMicEngine(config, dry_run=dry_run)
        self.win: VirtualMicWindow | None = None

    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(_CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

    def do_activate(self) -> None:
        if self.win is None:
            self.engine.start()
            self.win = VirtualMicWindow(self, self.engine, self.config)
        if self.config.start_minimized and self.win.tray.active:
            self.win.set_visible(False)
        else:
            self.win.present()


def run_gui(config: ServerConfig, dry_run: bool = False) -> int:
    app = VirtualMicGtkApp(config, dry_run=dry_run)
    return app.run(None)
