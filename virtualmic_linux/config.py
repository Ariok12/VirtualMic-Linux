"""XDG-compliant configuration management for VirtualMic Linux."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, fields
from pathlib import Path

APP_NAME = "virtualmic-linux"


def get_config_dir() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / APP_NAME


def get_config_path() -> Path:
    return get_config_dir() / "config.json"


@dataclass
class ServerConfig:
    port: int = 8765
    bind_ip: str = "0.0.0.0"
    allowed_client_ip: str = ""
    mdns_enabled: bool = True
    service_name: str = "VirtualMic Linux"

    # Audio backend & routing
    create_virtual_mic: bool = True
    virtual_sink_name: str = "VirtualMic_Sink"
    virtual_source_name: str = "VirtualMic"
    virtual_mic_description: str = "VirtualMic (Phone)"
    output_sink: str = "VirtualMic_Sink"
    set_as_default_mic: bool = False
    monitor_enabled: bool = False
    monitor_sink: str = "@DEFAULT_SINK@"
    keep_virtual_mic_on_exit: bool = False

    # Jitter buffer & PipeWire output latency (milliseconds)
    target_buffer_ms: int = 50
    max_buffer_ms: int = 110
    audio_latency_ms: int = 45

    # Real-time DSP
    dsp_enabled: bool = True
    muted: bool = False
    gain: float = 1.0
    highpass_enabled: bool = False
    highpass_hz: float = 80.0
    noise_gate_enabled: bool = False
    noise_gate_db: float = -45.0
    soft_limiter: bool = True

    # UI preferences
    minimize_to_tray: bool = True
    start_minimized: bool = False
    client_timeout_s: float = 2.0

    def clamp(self) -> "ServerConfig":
        self.port = max(1024, min(65535, int(self.port)))
        self.target_buffer_ms = max(10, min(200, int(self.target_buffer_ms)))
        self.max_buffer_ms = max(self.target_buffer_ms + 20, min(500, int(self.max_buffer_ms)))
        self.audio_latency_ms = max(5, min(100, int(self.audio_latency_ms)))
        self.gain = max(0.0, min(3.0, float(self.gain)))
        self.highpass_hz = max(20.0, min(300.0, float(self.highpass_hz)))
        self.noise_gate_db = max(-70.0, min(-10.0, float(self.noise_gate_db)))
        self.client_timeout_s = max(0.5, min(30.0, float(self.client_timeout_s)))
        return self


def load_config(path: Path | None = None) -> ServerConfig:
    cfg_path = path or get_config_path()
    if not cfg_path.exists():
        return ServerConfig()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return ServerConfig()
        valid = {f.name for f in fields(ServerConfig)}
        filtered = {k: v for k, v in raw.items() if k in valid}
        return ServerConfig(**filtered).clamp()
    except (OSError, ValueError, TypeError):
        return ServerConfig()


def save_config(cfg: ServerConfig, path: Path | None = None) -> None:
    cfg.clamp()
    cfg_path = path or get_config_path()
    try:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(cfg), indent=2) + "\n", encoding="utf-8")
        tmp.replace(cfg_path)
    except OSError:
        pass
