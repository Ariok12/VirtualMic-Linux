"""Core headless VirtualMic server engine (UDP receiver + DSP + jitter buffer + PipeWire output)."""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass

from .audio_backend import AudioSink, NullAudioWriter, PacatWriter, PipeWireBackend
from .config import ServerConfig
from .dsp import MIN_DB, OUTPUT_CHANNELS, OUTPUT_SAMPLE_RATE, AudioProcessor
from .jitter import JitterBuffer
from .mdns import MdnsPublisher
from .protocol import SERVICE_TYPE, get_local_ipv4_addresses, parse_packet

# 10 ms frame at 48 kHz, stereo, s16le = 480 * 2 * 2 = 1920 bytes
PLAYBACK_CHUNK_MS = 10
PLAYBACK_CHUNK_BYTES = (OUTPUT_SAMPLE_RATE * OUTPUT_CHANNELS * 2 * PLAYBACK_CHUNK_MS) // 1000
UDP_RCVBUF_BYTES = 262144  # 256 KiB (32x larger than legacy Windows server's 8 KiB)


@dataclass(slots=True)
class EngineSnapshot:
    state: str = "STOPPED"  # STOPPED | LISTENING | CONNECTED | DISCONNECTED | ERROR
    error_message: str = ""
    client_ip: str = ""
    client_port: int = 0
    unexpected_sender: str = ""
    connected_seconds: float = 0.0
    local_ips: tuple[str, ...] = ()
    port: int = 8765
    mdns_backend: str = "Disabled"
    audio_backend: str = "Unavailable"
    virtual_mic_ready: bool = False
    active_sink: str = ""
    input_sample_rate: int = 48000
    input_channels: int = 2
    output_sample_rate: int = OUTPUT_SAMPLE_RATE
    output_channels: int = OUTPUT_CHANNELS
    rms_db: float = MIN_DB
    peak_db: float = MIN_DB
    peak_hold_db: float = MIN_DB
    rms_linear: float = 0.0
    peak_linear: float = 0.0
    gate_closed: bool = False
    buffer_ms: float = 0.0
    target_buffer_ms: int = 30
    jitter_ms: float = 0.0
    packet_rate_hz: float = 0.0
    bitrate_kbps: float = 0.0
    packets_received: int = 0
    packets_dropped: int = 0
    packets_malformed: int = 0
    underruns: int = 0
    muted: bool = False
    gain: float = 1.0


class VirtualMicEngine:
    """Thread-safe low-latency VirtualMic receiver engine."""

    def __init__(self, config: ServerConfig, dry_run: bool = False) -> None:
        self.config = config.clamp()
        self.dry_run = dry_run
        self.backend = PipeWireBackend()
        self.mdns = MdnsPublisher()
        self.dsp = AudioProcessor(out_rate=OUTPUT_SAMPLE_RATE, out_channels=OUTPUT_CHANNELS)
        self.jitter = JitterBuffer(
            sample_rate=OUTPUT_SAMPLE_RATE,
            channels=OUTPUT_CHANNELS,
            target_ms=self.config.target_buffer_ms,
            max_ms=self.config.max_buffer_ms,
        )
        self._writer: PacatWriter | NullAudioWriter | None = None

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._rx_thread: threading.Thread | None = None
        self._tx_thread: threading.Thread | None = None
        self._sock: socket.socket | None = None

        # Live mutable state
        self._state = "STOPPED"
        self._error_message = ""
        self._client_ip = ""
        self._client_port = 0
        self._unexpected_sender = ""
        self._connected_at = 0.0
        self._last_packet_mono = 0.0
        self._local_ips: tuple[str, ...] = tuple(get_local_ipv4_addresses())
        self._virtual_mic_ready = False
        self._audio_backend_name = "Dry Run" if dry_run else "Unavailable"
        self._in_rate = 48000
        self._in_channels = 2
        self._rms_db = MIN_DB
        self._peak_db = MIN_DB
        self._peak_hold_db = MIN_DB
        self._peak_hold_at = 0.0
        self._rms_linear = 0.0
        self._peak_linear = 0.0
        self._gate_closed = False

    def start(self) -> bool:
        with self._lock:
            if self._rx_thread is not None and self._rx_thread.is_alive():
                return True
            self._stop_event.clear()
            self._error_message = ""
            self._unexpected_sender = ""
            self._local_ips = tuple(get_local_ipv4_addresses())
            self.dsp.reset()
            self.jitter.clear()
            self.jitter.configure(self.config.target_buffer_ms, self.config.max_buffer_ms)

        # 1. Setup PipeWire/PulseAudio virtual microphone (unless dry_run)
        if self.dry_run:
            self._virtual_mic_ready = True
            self._audio_backend_name = "Dry Run (No Audio Output)"
            self._writer = NullAudioWriter()
        else:
            if self.backend.is_available():
                self._audio_backend_name = self.backend.server_name()
                if self.config.create_virtual_mic:
                    self._virtual_mic_ready = self.backend.ensure_virtual_mic(
                        sink_name=self.config.virtual_sink_name,
                        source_name=self.config.virtual_source_name,
                        description=self.config.virtual_mic_description,
                    )
                    if self._virtual_mic_ready and self.config.set_as_default_mic:
                        self.backend.apply_default_mic(True, self.config.virtual_source_name)
                    if self._virtual_mic_ready and self.config.monitor_enabled:
                        self.backend.set_monitor_loopback(
                            True,
                            sink_name=self.config.virtual_sink_name,
                            monitor_sink=self.config.monitor_sink,
                            latency_ms=self.config.audio_latency_ms + 5,
                        )
                else:
                    self._virtual_mic_ready = False
                target_sink = self.config.output_sink
                if self.config.create_virtual_mic and not self.backend.sink_exists(target_sink):
                    target_sink = self.config.virtual_sink_name
                self._writer = PacatWriter(
                    sink_name=target_sink,
                    sample_rate=OUTPUT_SAMPLE_RATE,
                    channels=OUTPUT_CHANNELS,
                    latency_ms=self.config.audio_latency_ms,
                )
                self._writer.start()
            else:
                self._audio_backend_name = "Unavailable"
                self._virtual_mic_ready = False
                self._error_message = self.backend.last_error or "PipeWire/PulseAudio unavailable"
                self._writer = NullAudioWriter()

        # 2. Bind UDP socket (dual-stack IPv6+IPv4 by default so Android mDNS works
        #    whether it resolves IPv4 or IPv6), with enlarged receive buffer and voice QoS.
        sock: socket.socket | None = None
        bind_target = self.config.bind_ip.strip() or "0.0.0.0"
        use_dual_stack = bind_target in ("0.0.0.0", "::", "*")
        try:
            if use_dual_stack and socket.has_ipv6:
                try:
                    sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                    try:
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, UDP_RCVBUF_BYTES)
                    except OSError:
                        pass
                    try:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_TCLASS, 0xB8)
                    except OSError:
                        pass
                    sock.bind(("::", self.config.port))
                except OSError:
                    if sock is not None:
                        sock.close()
                    sock = None

            if sock is None:
                family = socket.AF_INET6 if ":" in bind_target else socket.AF_INET
                sock = socket.socket(family, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, UDP_RCVBUF_BYTES)
                except OSError:
                    pass
                try:
                    tos_level = socket.IPPROTO_IPV6 if family == socket.AF_INET6 else socket.IPPROTO_IP
                    tos_opt = socket.IPV6_TCLASS if family == socket.AF_INET6 else socket.IP_TOS
                    sock.setsockopt(tos_level, tos_opt, 0xB8)
                except OSError:
                    pass
                sock.bind((bind_target if bind_target != "*" else "0.0.0.0", self.config.port))

            sock.settimeout(0.25)
            self._sock = sock
        except OSError as exc:
            if sock is not None:
                sock.close()
            self._state = "ERROR"
            self._error_message = f"Failed to bind UDP {bind_target}:{self.config.port} ({exc})"
            if self._writer:
                self._writer.stop()
                self._writer = None
            return False

        # 3. Publish mDNS service for Android one-tap discovery
        if self.config.mdns_enabled:
            self.mdns.start(
                service_name=self.config.service_name,
                service_type=SERVICE_TYPE,
                ip=self._local_ips[0],
                port=self.config.port,
            )

        self._state = "LISTENING"
        self._rx_thread = threading.Thread(target=self._receive_loop, daemon=True, name="virtualmic-rx")
        self._tx_thread = threading.Thread(target=self._playback_loop, daemon=True, name="virtualmic-tx")
        self._rx_thread.start()
        self._tx_thread.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

        if self._rx_thread is not None:
            self._rx_thread.join(timeout=1.5)
            self._rx_thread = None
        if self._tx_thread is not None:
            self._tx_thread.join(timeout=1.5)
            self._tx_thread = None

        self.mdns.stop()

        if self._writer is not None:
            self._writer.stop()
            self._writer = None

        if not self.dry_run and not self.config.keep_virtual_mic_on_exit:
            self.backend.remove_virtual_mic(
                sink_name=self.config.virtual_sink_name,
                source_name=self.config.virtual_source_name,
                force=False,
            )
            self._virtual_mic_ready = False

        with self._lock:
            self._state = "STOPPED"
            self._client_ip = ""
            self._client_port = 0
            self._rms_db = MIN_DB
            self._peak_db = MIN_DB
            self._rms_linear = 0.0
            self._peak_linear = 0.0

    # --- Runtime controls ---

    def list_sinks(self) -> list[AudioSink]:
        if self.dry_run:
            return [AudioSink(name=self.config.virtual_sink_name, description="VirtualMic Sink (Dry Run)", is_virtual=True)]
        return self.backend.list_sinks()

    def set_output_sink(self, sink_name: str) -> None:
        self.config.output_sink = sink_name
        if self._writer is not None:
            self._writer.switch_sink(sink_name, self.config.audio_latency_ms)

    def set_buffer_ms(self, target_ms: int) -> None:
        self.config.target_buffer_ms = max(10, min(200, int(target_ms)))
        self.config.max_buffer_ms = self.config.target_buffer_ms + 60
        self.jitter.configure(self.config.target_buffer_ms, self.config.max_buffer_ms)

    def set_dsp_enabled(self, enabled: bool) -> None:
        self.config.dsp_enabled = bool(enabled)

    def set_muted(self, muted: bool) -> None:
        self.config.muted = bool(muted)

    def set_gain(self, gain: float) -> None:
        self.config.gain = max(0.0, min(3.0, float(gain)))

    def set_highpass(self, enabled: bool) -> None:
        self.config.highpass_enabled = bool(enabled)

    def set_noise_gate(self, enabled: bool, threshold_db: float | None = None) -> None:
        self.config.noise_gate_enabled = bool(enabled)
        if threshold_db is not None:
            self.config.noise_gate_db = max(-70.0, min(-10.0, float(threshold_db)))

    def set_default_mic(self, enabled: bool) -> bool:
        self.config.set_as_default_mic = bool(enabled)
        if self.dry_run or not self._virtual_mic_ready:
            return False
        return self.backend.apply_default_mic(enabled, self.config.virtual_source_name)

    def set_monitor(self, enabled: bool, monitor_sink: str | None = None) -> bool:
        self.config.monitor_enabled = bool(enabled)
        if monitor_sink is not None:
            self.config.monitor_sink = monitor_sink
        if self.dry_run or not self._virtual_mic_ready:
            return False
        return self.backend.set_monitor_loopback(
            enabled,
            sink_name=self.config.virtual_sink_name,
            monitor_sink=self.config.monitor_sink,
            latency_ms=self.config.audio_latency_ms + 5,
        )

    def recreate_virtual_mic(self) -> bool:
        if self.dry_run:
            return True
        ok = self.backend.recreate_virtual_mic(
            sink_name=self.config.virtual_sink_name,
            source_name=self.config.virtual_source_name,
            description=self.config.virtual_mic_description,
        )
        self._virtual_mic_ready = ok
        if ok:
            if self.config.output_sink == self.config.virtual_sink_name and self._writer is not None:
                self._writer.switch_sink(self.config.virtual_sink_name, self.config.audio_latency_ms)
            if self.config.set_as_default_mic:
                self.backend.apply_default_mic(True, self.config.virtual_source_name)
            if self.config.monitor_enabled:
                self.backend.set_monitor_loopback(True, sink_name=self.config.virtual_sink_name, monitor_sink=self.config.monitor_sink)
        else:
            self._error_message = self.backend.last_error
        return ok

    # --- Worker threads ---

    def _receive_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return

        while not self._stop_event.is_set():
            try:
                data, addr = sock.recvfrom(16384)
            except socket.timeout:
                now = time.monotonic()
                with self._lock:
                    if (
                        self._state == "CONNECTED"
                        and self._last_packet_mono > 0
                        and (now - self._last_packet_mono) > self.config.client_timeout_s
                    ):
                        self._state = "DISCONNECTED"
                        self._rms_db = MIN_DB
                        self._peak_db = MIN_DB
                        self._rms_linear = 0.0
                        self._peak_linear = 0.0
                        self._unexpected_sender = ""
                continue
            except OSError:
                break

            sender_ip, sender_port = addr[0], addr[1]
            if sender_ip.startswith("::ffff:"):
                sender_ip = sender_ip[7:]
            allowed = self.config.allowed_client_ip.strip()
            if allowed and sender_ip != allowed:
                with self._lock:
                    self._unexpected_sender = sender_ip
                continue

            parsed = parse_packet(data, default_channels=self._in_channels, default_rate=self._in_rate)
            if parsed is None:
                self.jitter.record_malformed()
                continue

            now = time.monotonic()
            dsp_on = self.config.dsp_enabled
            processed, meter = self.dsp.process(
                parsed.pcm,
                parsed.channels,
                parsed.sample_rate,
                gain=self.config.gain,
                muted=self.config.muted,
                highpass_enabled=self.config.highpass_enabled if dsp_on else False,
                highpass_hz=self.config.highpass_hz,
                noise_gate_enabled=self.config.noise_gate_enabled if dsp_on else False,
                noise_gate_db=self.config.noise_gate_db,
                soft_limiter=self.config.soft_limiter if dsp_on else False,
            )
            self.jitter.push(processed, wire_bytes=len(data), now=now)

            with self._lock:
                if self._state != "CONNECTED" or self._client_ip != sender_ip:
                    self._connected_at = now
                self._state = "CONNECTED"
                self._client_ip = sender_ip
                self._client_port = sender_port
                self._last_packet_mono = now
                self._in_rate = parsed.sample_rate
                self._in_channels = parsed.channels
                self._rms_db = meter.rms_db
                self._peak_db = meter.peak_db
                self._rms_linear = meter.rms_linear
                self._peak_linear = meter.peak_linear
                self._gate_closed = meter.gate_closed
                if meter.peak_db >= self._peak_hold_db or (now - self._peak_hold_at) > 1.5:
                    self._peak_hold_db = meter.peak_db
                    self._peak_hold_at = now

    def _playback_loop(self) -> None:
        interval = PLAYBACK_CHUNK_MS / 1000.0
        next_deadline = time.monotonic() + interval
        while not self._stop_event.is_set():
            now = time.monotonic()
            wait_s = next_deadline - now
            if wait_s > 0.0:
                if self._stop_event.wait(wait_s):
                    break
            elif wait_s < -(interval * 4):
                # Re-sync after OS stall so we never burst-drain the jitter buffer.
                next_deadline = now
            next_deadline += interval

            chunk, _underrun = self.jitter.pop(PLAYBACK_CHUNK_BYTES, timeout=0.005)
            if not chunk:
                continue
            writer = self._writer
            if writer is not None:
                writer.write(chunk)

    # --- Telemetry ---

    def snapshot(self) -> EngineSnapshot:
        now = time.monotonic()
        j = self.jitter.stats(now=now)
        with self._lock:
            state = self._state
            connected_s = (now - self._connected_at) if state == "CONNECTED" and self._connected_at > 0 else 0.0
            # Gentle visual decay between packets or when idle
            if state != "CONNECTED" or (now - self._last_packet_mono) > 0.15:
                rms_linear = self._rms_linear * 0.5
                peak_linear = self._peak_linear * 0.5
                rms_db = MIN_DB if rms_linear < 1e-4 else self._rms_db
                peak_db = MIN_DB if peak_linear < 1e-4 else self._peak_db
            else:
                rms_linear = self._rms_linear
                peak_linear = self._peak_linear
                rms_db = self._rms_db
                peak_db = self._peak_db
            peak_hold = MIN_DB if (now - self._peak_hold_at) > 1.5 and state != "CONNECTED" else self._peak_hold_db

            return EngineSnapshot(
                state=state,
                error_message=self._error_message,
                client_ip=self._client_ip,
                client_port=self._client_port,
                unexpected_sender=self._unexpected_sender,
                connected_seconds=connected_s,
                local_ips=self._local_ips,
                port=self.config.port,
                mdns_backend=self.mdns.backend_name if self.config.mdns_enabled else "Disabled",
                audio_backend=self._audio_backend_name,
                virtual_mic_ready=self._virtual_mic_ready,
                active_sink=self.config.output_sink,
                input_sample_rate=self._in_rate,
                input_channels=self._in_channels,
                output_sample_rate=OUTPUT_SAMPLE_RATE,
                output_channels=OUTPUT_CHANNELS,
                rms_db=rms_db,
                peak_db=peak_db,
                peak_hold_db=peak_hold,
                rms_linear=rms_linear,
                peak_linear=peak_linear,
                gate_closed=self._gate_closed,
                buffer_ms=j.buffer_ms,
                target_buffer_ms=j.target_ms,
                jitter_ms=j.jitter_ms,
                packet_rate_hz=j.packet_rate_hz,
                bitrate_kbps=j.bitrate_kbps,
                packets_received=j.packets_received,
                packets_dropped=j.packets_dropped_overflow,
                packets_malformed=j.packets_malformed,
                underruns=j.underruns,
                muted=self.config.muted,
                gain=self.config.gain,
            )
