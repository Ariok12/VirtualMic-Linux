"""Unified CLI / headless / GUI entry point for VirtualMic Linux."""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import socket
import struct
import sys
import time
from dataclasses import asdict

from . import __version__
from .audio_backend import PipeWireBackend
from .config import ServerConfig, load_config, save_config
from .engine import VirtualMicEngine
from .protocol import build_packet


def _has_display() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"))


def _render_bar(peak_linear: float, width: int = 16) -> str:
    lit = int(round(min(1.0, max(0.0, peak_linear)) * width))
    return "#" * lit + "." * (width - lit)


def run_headless(config: ServerConfig, *, dry_run: bool = False, stats_json: bool = False) -> int:
    engine = VirtualMicEngine(config, dry_run=dry_run)
    if not engine.start():
        snap = engine.snapshot()
        print(f"ERROR: {snap.error_message}", file=sys.stderr)
        return 1

    stop = False

    def handle_sig(_signum, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    snap = engine.snapshot()
    if not stats_json:
        ips = ", ".join(snap.local_ips)
        print(f"VirtualMic Linux v{__version__} listening on UDP {config.bind_ip}:{config.port}")
        print(f"  LAN IP(s):    {ips}")
        print(f"  Discovery:    {snap.mdns_backend}")
        print(f"  Audio:        {snap.audio_backend} | VirtualMic ready: {snap.virtual_mic_ready}")
        print(f"  Buffer/DSP:   {config.target_buffer_ms} ms | gain {int(config.gain * 100)}% | HPF {config.highpass_enabled} | Gate {config.noise_gate_enabled}")
        print("Press Ctrl+C to stop.\n")

    try:
        while not stop:
            time.sleep(0.5 if stats_json else 0.2)
            s = engine.snapshot()
            if stats_json:
                print(json.dumps(asdict(s)), flush=True)
            else:
                bar = _render_bar(s.peak_linear)
                client = f"{s.client_ip}:{s.client_port}" if s.state == "CONNECTED" else "waiting"
                sys.stdout.write(
                    f"\r[{s.state:12s}] {client:21s} |{bar}| "
                    f"buf {s.buffer_ms:4.0f}ms jit {s.jitter_ms:4.1f}ms "
                    f"{s.packet_rate_hz:3.0f}pkt/s {s.bitrate_kbps:4.0f}kbps "
                    f"drop {s.packets_dropped} und {s.underruns}   "
                )
                sys.stdout.flush()
    finally:
        if not stats_json:
            print("\nStopping VirtualMic Linux...")
        engine.stop()
    return 0


def run_self_test(port: int = 0) -> int:
    """Send synthetic 440 Hz packets over UDP loopback and verify the whole pipeline."""
    cfg = ServerConfig(
        port=port or 18765,
        bind_ip="127.0.0.1",
        mdns_enabled=False,
        create_virtual_mic=False,
        target_buffer_ms=20,
        max_buffer_ms=80,
        highpass_enabled=True,
        noise_gate_enabled=True,
        noise_gate_db=-50.0,
    )
    engine = VirtualMicEngine(cfg, dry_run=True)
    if not engine.start():
        print(f"SELF-TEST FAILED: {engine.snapshot().error_message}", file=sys.stderr)
        return 1

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sr = 44100
        frames = (sr * 20) // 1000  # 20 ms chunk (tests resampling 44.1k -> 48k!)
        phase = 0.0
        for p in range(30):
            samples = []
            for _ in range(frames):
                val = int(12000 * math.sin(phase))
                phase += 2.0 * math.pi * 440.0 / sr
                samples.append(val)
            pcm = struct.pack(f"<{len(samples)}h", *samples)
            pkt = build_packet(pcm, channels=1, sample_rate=sr)
            sock.sendto(pkt, ("127.0.0.1", cfg.port))
            time.sleep(0.020)

        time.sleep(0.015)
        snap = engine.snapshot()
        ok = (
            snap.packets_received == 30
            and snap.packets_malformed == 0
            and snap.state == "CONNECTED"
            and snap.input_sample_rate == 44100
            and snap.input_channels == 1
            and snap.peak_db > -20.0
        )
        print(json.dumps({
            "ok": ok,
            "state": snap.state,
            "packets_received": snap.packets_received,
            "packets_dropped": snap.packets_dropped,
            "packets_malformed": snap.packets_malformed,
            "underruns": snap.underruns,
            "jitter_ms": round(snap.jitter_ms, 2),
            "buffer_ms": round(snap.buffer_ms, 2),
            "bitrate_kbps": round(snap.bitrate_kbps, 1),
            "peak_db": round(snap.peak_db, 2),
            "format_in": f"{snap.input_sample_rate}Hz {snap.input_channels}ch",
            "format_out": f"{snap.output_sample_rate}Hz {snap.output_channels}ch",
        }, indent=2))
        return 0 if ok else 1
    finally:
        sock.close()
        engine.stop()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="virtualmic-linux", description="Low-latency Android-to-Linux virtual microphone server")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--headless", "--no-gui", action="store_true", help="Run in terminal without GUI")
    p.add_argument("--stats-json", action="store_true", help="Emit live telemetry as NDJSON in headless mode")
    p.add_argument("--dry-run", action="store_true", help="Do not touch PipeWire/PulseAudio")
    p.add_argument("--port", type=int, help="UDP listen port (default: 8765)")
    p.add_argument("--bind", dest="bind_ip", help="Bind IP address (default: 0.0.0.0)")
    p.add_argument("--allow-ip", dest="allowed_client_ip", help="Restrict incoming audio to one client IP")
    p.add_argument("--buffer-ms", type=int, help="Target jitter buffer latency in ms (10-200)")
    p.add_argument("--gain", type=float, help="Input gain multiplier (0.0-3.0)")
    p.add_argument("--no-dsp", action="store_true", help="Bypass all DSP (gain, HPF, gate, limiter) for pure raw passthrough")
    p.add_argument("--highpass", action="store_true", help="Enable 80 Hz high-pass rumble filter")
    p.add_argument("--gate-db", type=float, help="Enable noise gate at threshold dBFS (e.g. -45)")
    p.add_argument("--set-default", action="store_true", help="Set VirtualMic as default system microphone while running")
    p.add_argument("--monitor", action="store_true", help="Play incoming audio to local speakers for monitoring")
    p.add_argument("--no-mdns", action="store_true", help="Disable mDNS/Avahi auto-discovery")
    p.add_argument("--start-minimized", action="store_true", help="Start hidden in system tray")
    p.add_argument("--keep-mic", action="store_true", help="Keep PipeWire virtual microphone after exit")
    p.add_argument("--setup-mic", action="store_true", help="Create the PipeWire virtual microphone and exit")
    p.add_argument("--remove-mic", action="store_true", help="Remove the PipeWire virtual microphone and exit")
    p.add_argument("--self-test", action="store_true", help="Run UDP loopback + DSP + jitter buffer self-test")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.self_test:
        return run_self_test(port=args.port or 18765)

    cfg = load_config()

    if args.setup_mic:
        backend = PipeWireBackend()
        if backend.ensure_virtual_mic(cfg.virtual_sink_name, cfg.virtual_source_name, cfg.virtual_mic_description):
            print(f"Virtual microphone '{cfg.virtual_mic_description}' is ready.")
            return 0
        print(f"Failed to create virtual microphone: {backend.last_error}", file=sys.stderr)
        return 1

    if args.remove_mic:
        backend = PipeWireBackend()
        backend.remove_virtual_mic(cfg.virtual_sink_name, cfg.virtual_source_name, force=True)
        print("Virtual microphone removed.")
        return 0

    if args.port is not None:
        cfg.port = args.port
    if args.bind_ip is not None:
        cfg.bind_ip = args.bind_ip
    if args.allowed_client_ip is not None:
        cfg.allowed_client_ip = args.allowed_client_ip
    if args.buffer_ms is not None:
        cfg.target_buffer_ms = args.buffer_ms
    if args.gain is not None:
        cfg.gain = args.gain
    if args.no_dsp:
        cfg.dsp_enabled = False
    if args.highpass:
        cfg.highpass_enabled = True
    if args.gate_db is not None:
        cfg.noise_gate_enabled = True
        cfg.noise_gate_db = args.gate_db
    if args.set_default:
        cfg.set_as_default_mic = True
    if args.monitor:
        cfg.monitor_enabled = True
    if args.no_mdns:
        cfg.mdns_enabled = False
    if args.start_minimized:
        cfg.start_minimized = True
    if args.keep_mic:
        cfg.keep_virtual_mic_on_exit = True
    cfg.clamp()
    save_config(cfg)

    use_gui = (not args.headless) and (not args.stats_json) and _has_display()
    if use_gui:
        try:
            from .gui import run_gui

            return run_gui(cfg, dry_run=args.dry_run)
        except Exception as exc:
            print(f"GUI unavailable ({exc}); falling back to headless mode.", file=sys.stderr)

    return run_headless(cfg, dry_run=args.dry_run, stats_json=args.stats_json)


if __name__ == "__main__":
    raise SystemExit(main())
