"""Comprehensive unit & integration tests for VirtualMic Linux."""

from __future__ import annotations

import math
import socket
import struct
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

from virtualmic_linux.config import ServerConfig, load_config, save_config
from virtualmic_linux.dsp import AudioProcessor
from virtualmic_linux.engine import VirtualMicEngine
from virtualmic_linux.jitter import JitterBuffer
from virtualmic_linux.protocol import build_packet, parse_packet


def _make_sine_pcm(freq: float, sr: int, frames: int, channels: int = 1, amp: int = 10000) -> bytes:
    t = np.arange(frames, dtype=np.float64) / sr
    wave = (amp * np.sin(2.0 * math.pi * freq * t)).astype("<i2")
    if channels == 2:
        wave = np.repeat(wave[:, None], 2, axis=1).reshape(-1)
    return wave.tobytes()


class TestProtocol(unittest.TestCase):
    def test_valid_header_and_payload(self) -> None:
        pcm = _make_sine_pcm(440, 48000, 960, channels=2)
        pkt = build_packet(pcm, channels=2, sample_rate=48000)
        parsed = parse_packet(pkt)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed.has_header)
        self.assertEqual(parsed.channels, 2)
        self.assertEqual(parsed.sample_rate, 48000)
        self.assertEqual(parsed.pcm, pcm)

    def test_sample_rate_codes(self) -> None:
        for sr in (16000, 44100, 48000):
            pkt = build_packet(_make_sine_pcm(440, sr, 100, channels=1), channels=1, sample_rate=sr)
            parsed = parse_packet(pkt)
            assert parsed is not None
            self.assertEqual(parsed.sample_rate, sr)
            self.assertEqual(parsed.channels, 1)

    def test_rejects_bad_channel_count(self) -> None:
        pkt = bytes((0xAA, 0xBB, 9, 2)) + b"\x00" * 64
        self.assertIsNone(parse_packet(pkt))

    def test_trims_unaligned_tail_bytes(self) -> None:
        pkt = bytes((0xAA, 0xBB, 2, 2)) + b"\x01\x02\x03\x04\x05\x06\x07"
        parsed = parse_packet(pkt)
        assert parsed is not None
        self.assertEqual(len(parsed.pcm), 4)

    def test_raw_packet_without_header(self) -> None:
        pcm = _make_sine_pcm(440, 48000, 120, channels=2)
        parsed = parse_packet(pcm, default_channels=2, default_rate=48000)
        assert parsed is not None
        self.assertFalse(parsed.has_header)
        self.assertEqual(len(parsed.pcm), len(pcm))


class TestDSP(unittest.TestCase):
    def test_passthrough_48k_stereo(self) -> None:
        dsp = AudioProcessor()
        # Loud bass peak at ~0.95 FS must pass through 100% bit-exact (no waveshaper distortion).
        pcm = _make_sine_pcm(60, 48000, 960, channels=2, amp=31000)
        out, meter = dsp.process(pcm, 2, 48000, gain=1.0, soft_limiter=True)
        self.assertEqual(out, pcm)
        self.assertGreater(meter.peak_db, -1.0)

    def test_resample_16k_and_44100_to_48k(self) -> None:
        for sr in (16000, 44100):
            dsp = AudioProcessor()
            frames = (sr * 20) // 1000
            total_out_frames = 0
            for _ in range(10):
                pcm = _make_sine_pcm(440, sr, frames, channels=1, amp=10000)
                out, _ = dsp.process(pcm, 1, sr)
                total_out_frames += len(out) // 4
            # 200 ms at 48 kHz = 9600 frames (allow slight edge rounding)
            self.assertAlmostEqual(total_out_frames, 9600, delta=60)

    def test_mute_outputs_silence(self) -> None:
        dsp = AudioProcessor()
        pcm = _make_sine_pcm(440, 48000, 960, channels=2, amp=12000)
        out, meter = dsp.process(pcm, 2, 48000, muted=True)
        self.assertEqual(out, bytes(len(pcm)))
        self.assertEqual(meter.peak_linear, 0.0)

    def test_highpass_attenuates_dc_offset(self) -> None:
        dsp = AudioProcessor()
        dc = np.full(960 * 2, 8000, dtype="<i2").tobytes()
        for _ in range(15):
            out, _ = dsp.process(dc, 2, 48000, highpass_enabled=True, highpass_hz=80.0)
        arr = np.frombuffer(out, dtype="<i2")
        self.assertLess(float(np.mean(np.abs(arr))), 1200.0)

    def test_noise_gate_closes_on_quiet_signal(self) -> None:
        dsp = AudioProcessor()
        quiet = _make_sine_pcm(440, 48000, 960, channels=2, amp=10)
        closed = False
        for _ in range(30):
            out, meter = dsp.process(quiet, 2, 48000, noise_gate_enabled=True, noise_gate_db=-40.0)
            closed = meter.gate_closed
        self.assertTrue(closed)
        self.assertLess(int(np.max(np.abs(np.frombuffer(out, dtype="<i2")))), 50)

    def test_soft_limiter_prevents_wraparound(self) -> None:
        dsp = AudioProcessor()
        loud = _make_sine_pcm(440, 48000, 960, channels=2, amp=30000)
        out, meter = dsp.process(loud, 2, 48000, gain=3.0, soft_limiter=True)
        self.assertLessEqual(meter.peak_linear, 1.0)
        self.assertEqual(len(out), len(loud))


class TestJitterBuffer(unittest.TestCase):
    def test_primes_and_pops_frame_aligned(self) -> None:
        jb = JitterBuffer(target_ms=40, max_ms=120)
        chunk_20ms = bytes(3840)
        jb.push(chunk_20ms, now=0.0)
        # Not yet primed (20 ms < 40 ms)
        data, underrun = jb.pop(1920, timeout=0.005)
        self.assertEqual(data, b"")
        self.assertFalse(underrun)

        jb.push(chunk_20ms, now=0.020)
        data, underrun = jb.pop(1920, timeout=0.01)
        self.assertEqual(len(data), 1920)
        self.assertFalse(underrun)

    def test_overflow_drops_oldest_packets(self) -> None:
        jb = JitterBuffer(target_ms=20, max_ms=60)
        chunk_20ms = bytes(3840)
        for i in range(10):
            jb.push(chunk_20ms, now=i * 0.020)
        st = jb.stats(now=0.20)
        self.assertGreater(st.packets_dropped_overflow, 0)
        self.assertLessEqual(st.buffer_ms, 60.0)

    def test_underrun_counted(self) -> None:
        jb = JitterBuffer(target_ms=20, max_ms=80)
        jb.push(bytes(3840), now=0.0)
        data, underrun = jb.pop(3840, timeout=0.01)
        self.assertFalse(underrun)
        self.assertEqual(len(data), 3840)
        _, underrun2 = jb.pop(1920, timeout=0.01)
        self.assertTrue(underrun2)
        self.assertEqual(jb.stats().underruns, 1)


class TestConfig(unittest.TestCase):
    def test_roundtrip_and_clamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = ServerConfig(port=9000, gain=9.0, target_buffer_ms=5, noise_gate_enabled=True)
            save_config(cfg, path)
            loaded = load_config(path)
            self.assertEqual(loaded.port, 9000)
            self.assertEqual(loaded.gain, 3.0)
            self.assertEqual(loaded.target_buffer_ms, 10)
            self.assertTrue(loaded.noise_gate_enabled)


class TestEngineLoopback(unittest.TestCase):
    def test_end_to_end_udp_stream(self) -> None:
        cfg = ServerConfig(
            port=18777,
            bind_ip="127.0.0.1",
            mdns_enabled=False,
            create_virtual_mic=False,
            target_buffer_ms=20,
            max_buffer_ms=100,
        )
        engine = VirtualMicEngine(cfg, dry_run=True)
        self.assertTrue(engine.start())
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            pcm = _make_sine_pcm(440, 48000, 960, channels=2, amp=12000)
            pkt = build_packet(pcm, channels=2, sample_rate=48000)
            for _ in range(15):
                sock.sendto(pkt, ("127.0.0.1", cfg.port))
                time.sleep(0.015)
            # Send one malformed packet to verify graceful handling
            sock.sendto(bytes((0xAA, 0xBB, 7, 2)) + b"\x00" * 32, ("127.0.0.1", cfg.port))
            time.sleep(0.08)

            snap = engine.snapshot()
            self.assertEqual(snap.state, "CONNECTED")
            self.assertEqual(snap.packets_received, 15)
            self.assertEqual(snap.packets_malformed, 1)
            self.assertGreater(snap.peak_db, -15.0)
            self.assertEqual(snap.client_ip, "127.0.0.1")
        finally:
            sock.close()
            engine.stop()

    def test_dual_stack_accepts_ipv4_and_ipv6(self) -> None:
        cfg = ServerConfig(
            port=18778,
            bind_ip="0.0.0.0",
            mdns_enabled=False,
            create_virtual_mic=False,
            target_buffer_ms=20,
            max_buffer_ms=100,
        )
        engine = VirtualMicEngine(cfg, dry_run=True)
        self.assertTrue(engine.start())
        s4 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s6 = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) if socket.has_ipv6 else None
        try:
            pcm = _make_sine_pcm(440, 48000, 960, channels=2, amp=12000)
            pkt = build_packet(pcm, channels=2, sample_rate=48000)
            s4.sendto(pkt, ("127.0.0.1", cfg.port))
            time.sleep(0.05)
            snap4 = engine.snapshot()
            self.assertEqual(snap4.packets_received, 1)
            self.assertEqual(snap4.client_ip, "127.0.0.1")

            if s6 is not None:
                try:
                    s6.sendto(pkt, ("::1", cfg.port))
                except OSError:
                    self.skipTest("IPv6 loopback unavailable")
                time.sleep(0.05)
                snap6 = engine.snapshot()
                self.assertEqual(snap6.packets_received, 2)
                self.assertEqual(snap6.client_ip, "::1")
        finally:
            s4.close()
            if s6 is not None:
                s6.close()
            engine.stop()

    def test_dsp_bypass_keeps_volume_and_bypasses_effects(self) -> None:
        cfg = ServerConfig(
            port=18779,
            bind_ip="127.0.0.1",
            mdns_enabled=False,
            create_virtual_mic=False,
            dsp_enabled=False,
            gain=1.0,
            highpass_enabled=True,
            noise_gate_enabled=True,
            noise_gate_db=-10.0,
        )
        engine = VirtualMicEngine(cfg, dry_run=True)
        self.assertTrue(engine.start())
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            pcm = _make_sine_pcm(60, 48000, 960, channels=2, amp=15000)
            sock.sendto(build_packet(pcm, channels=2, sample_rate=48000), ("127.0.0.1", cfg.port))
            time.sleep(0.05)
            snap = engine.snapshot()
            # With DSP bypassed, gate=-10dB and HPF must NOT suppress the signal.
            self.assertEqual(snap.packets_received, 1)
            self.assertGreater(snap.peak_db, -10.0)
        finally:
            sock.close()
            engine.stop()


if __name__ == "__main__":
    unittest.main()
