"""PipeWire / PulseAudio virtual microphone management and low-latency pacat writer.

Uses `pactl` and `pacat`, which work natively on both PipeWire (via pipewire-pulse)
and PulseAudio without requiring PyAudio or PortAudio compilation.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from dataclasses import dataclass


@dataclass(slots=True)
class AudioSink:
    name: str
    description: str
    is_virtual: bool = False


class PipeWireBackend:
    """Manages virtual microphone creation, default source switching, and monitoring."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.pactl_path = shutil.which("pactl")
        self.pacat_path = shutil.which("pacat")
        self._created_modules: list[int] = []
        self._loopback_module: int | None = None
        self._previous_default_source: str | None = None
        self._last_error: str = ""

    @property
    def last_error(self) -> str:
        return self._last_error

    def is_available(self) -> bool:
        if not self.pactl_path:
            self._last_error = "pactl not found (install pipewire-pulse or pulseaudio-utils)"
            return False
        res = self._run(["info"], timeout=2.0)
        if res is None or res.returncode != 0:
            err = (res.stderr if res else "").strip() or "Audio server unreachable"
            self._last_error = err
            return False
        self._last_error = ""
        return True

    def server_name(self) -> str:
        res = self._run(["info"], timeout=2.0)
        if res is None or res.returncode != 0:
            return "Unavailable"
        for line in res.stdout.splitlines():
            if line.lower().startswith("server name:"):
                return line.split(":", 1)[1].strip()
        return "PulseAudio-compatible"

    def _run(self, args: list[str], timeout: float = 3.0) -> subprocess.CompletedProcess[str] | None:
        if not self.pactl_path:
            return None
        try:
            return subprocess.run(
                [self.pactl_path, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            self._last_error = str(exc)
            return None

    def list_sinks(self) -> list[AudioSink]:
        res = self._run(["list", "sinks"], timeout=3.0)
        if res is None or res.returncode != 0:
            return []
        sinks: list[AudioSink] = []
        current_name = ""
        current_desc = ""
        for line in res.stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith("Sink #"):
                if current_name:
                    sinks.append(
                        AudioSink(
                            name=current_name,
                            description=current_desc or current_name,
                            is_virtual="virtualmic" in current_name.lower(),
                        )
                    )
                current_name = ""
                current_desc = ""
            elif stripped.startswith("Name:"):
                current_name = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("Description:"):
                current_desc = stripped.split(":", 1)[1].strip()
        if current_name:
            sinks.append(
                AudioSink(
                    name=current_name,
                    description=current_desc or current_name,
                    is_virtual="virtualmic" in current_name.lower(),
                )
            )
        return sinks

    def sink_exists(self, sink_name: str) -> bool:
        res = self._run(["list", "sinks", "short"], timeout=2.0)
        if res is None or res.returncode != 0:
            return False
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1].strip() == sink_name:
                return True
        return False

    def source_exists(self, source_name: str) -> bool:
        res = self._run(["list", "sources", "short"], timeout=2.0)
        if res is None or res.returncode != 0:
            return False
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[1].strip() == source_name:
                return True
        return False

    def get_default_source(self) -> str | None:
        res = self._run(["get-default-source"], timeout=2.0)
        if res is None or res.returncode != 0:
            return None
        val = res.stdout.strip()
        return val or None

    def set_default_source(self, source_name: str) -> bool:
        res = self._run(["set-default-source", source_name], timeout=2.0)
        if res is None or res.returncode != 0:
            return False
        return True

    def _find_modules_for_name(self, name: str) -> list[int]:
        res = self._run(["list", "modules", "short"], timeout=2.0)
        if res is None or res.returncode != 0:
            return []
        ids: list[int] = []
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3 and name in parts[2]:
                try:
                    ids.append(int(parts[0]))
                except ValueError:
                    pass
        return ids

    def _load_module(self, module_name: str, args: list[str]) -> int | None:
        res = self._run(["load-module", module_name, *args], timeout=4.0)
        if res is None or res.returncode != 0:
            self._last_error = (res.stderr if res else "load-module failed").strip()
            return None
        try:
            return int(res.stdout.strip())
        except ValueError:
            return None

    def _unload_module(self, module_id: int) -> None:
        self._run(["unload-module", str(module_id)], timeout=2.0)

    def ensure_virtual_mic(
        self,
        sink_name: str = "VirtualMic_Sink",
        source_name: str = "VirtualMic",
        description: str = "VirtualMic (Phone)",
        rate: int = 48000,
        channels: int = 2,
    ) -> bool:
        """Create the virtual null-sink and remap-source microphone if not already present."""
        with self._lock:
            if not self.is_available():
                return False

            safe_sink_desc = description.replace(" ", "_") + "_Sink"
            safe_source_desc = description.replace(" ", "_")

            if not self.sink_exists(sink_name):
                mod_id = self._load_module(
                    "module-null-sink",
                    [
                        f"sink_name={sink_name}",
                        f"sink_properties=device.description={safe_sink_desc}",
                        f"rate={rate}",
                        f"channels={channels}",
                        "format=s16le",
                    ],
                )
                if mod_id is None:
                    return False
                self._created_modules.append(mod_id)

            if not self.source_exists(source_name):
                mod_id = self._load_module(
                    "module-remap-source",
                    [
                        f"master={sink_name}.monitor",
                        f"source_name={source_name}",
                        f"source_properties=device.description={safe_source_desc}",
                        f"rate={rate}",
                        f"channels={channels}",
                        "format=s16le",
                        "remix=no",
                    ],
                )
                if mod_id is None:
                    return False
                self._created_modules.append(mod_id)

            self._last_error = ""
            return True

    def recreate_virtual_mic(
        self,
        sink_name: str = "VirtualMic_Sink",
        source_name: str = "VirtualMic",
        description: str = "VirtualMic (Phone)",
    ) -> bool:
        self.remove_virtual_mic(sink_name=sink_name, source_name=source_name, force=True)
        return self.ensure_virtual_mic(sink_name=sink_name, source_name=source_name, description=description)

    def apply_default_mic(self, enabled: bool, source_name: str = "VirtualMic") -> bool:
        with self._lock:
            if enabled:
                current = self.get_default_source()
                if current and current != source_name and self._previous_default_source is None:
                    self._previous_default_source = current
                return self.set_default_source(source_name)
            else:
                if self._previous_default_source:
                    ok = self.set_default_source(self._previous_default_source)
                    self._previous_default_source = None
                    return ok
                return True

    def set_monitor_loopback(
        self,
        enabled: bool,
        sink_name: str = "VirtualMic_Sink",
        monitor_sink: str = "@DEFAULT_SINK@",
        latency_ms: int = 20,
    ) -> bool:
        with self._lock:
            if self._loopback_module is not None:
                self._unload_module(self._loopback_module)
                self._loopback_module = None
            if not enabled:
                return True
            if not self.is_available():
                return False
            args = [
                f"source={sink_name}.monitor",
                f"latency_msec={max(5, min(200, int(latency_ms)))}",
            ]
            if monitor_sink and monitor_sink != "@DEFAULT_SINK@":
                args.append(f"sink={monitor_sink}")
            mod_id = self._load_module("module-loopback", args)
            if mod_id is not None:
                self._loopback_module = mod_id
                return True
            return False

    def remove_virtual_mic(
        self,
        sink_name: str = "VirtualMic_Sink",
        source_name: str = "VirtualMic",
        force: bool = False,
    ) -> None:
        with self._lock:
            if self._loopback_module is not None:
                self._unload_module(self._loopback_module)
                self._loopback_module = None

            if self._previous_default_source:
                self.set_default_source(self._previous_default_source)
                self._previous_default_source = None

            # Unload source before sink (reverse creation order).
            for mod_id in reversed(self._created_modules):
                self._unload_module(mod_id)
            self._created_modules.clear()

            if force:
                for name in (source_name, sink_name):
                    for mod_id in self._find_modules_for_name(name):
                        self._unload_module(mod_id)


class PacatWriter:
    """Writes raw s16le 48kHz stereo PCM to a PulseAudio/PipeWire sink via pacat."""

    def __init__(
        self,
        sink_name: str,
        sample_rate: int = 48000,
        channels: int = 2,
        latency_ms: int = 15,
    ) -> None:
        self.sink_name = sink_name
        self.sample_rate = sample_rate
        self.channels = channels
        self.latency_ms = latency_ms
        self._proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._last_start_attempt = 0.0
        self.last_error: str = ""
        self.pacat_path = shutil.which("pacat")

    def start(self) -> bool:
        with self._lock:
            return self._start_locked()

    def _start_locked(self) -> bool:
        self._stop_locked()
        if not self.pacat_path:
            self.last_error = "pacat not found"
            return False
        now = time.monotonic()
        if now - self._last_start_attempt < 0.5:
            return False
        self._last_start_attempt = now

        cmd = [
            self.pacat_path,
            "--playback",
            "--raw",
            "--format=s16le",
            f"--rate={self.sample_rate}",
            f"--channels={self.channels}",
            "--volume=65536",
            f"--latency-msec={max(30, int(self.latency_ms))}",
            f"--process-time-msec={max(10, min(25, int(self.latency_ms) // 3))}",
            "--client-name=VirtualMic",
            "--stream-name=Phone Audio Stream",
        ]
        if self.sink_name:
            cmd.extend(["-d", self.sink_name])

        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            self.last_error = ""
            return True
        except OSError as exc:
            self.last_error = str(exc)
            self._proc = None
            return False

    def is_alive(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def switch_sink(self, sink_name: str, latency_ms: int | None = None) -> bool:
        with self._lock:
            self.sink_name = sink_name
            if latency_ms is not None:
                self.latency_ms = latency_ms
            self._last_start_attempt = 0.0
            return self._start_locked()

    def write(self, data: bytes) -> bool:
        if not data:
            return True
        with self._lock:
            if self._proc is None or self._proc.poll() is not None:
                if not self._start_locked():
                    return False
            assert self._proc is not None
            stdin = self._proc.stdin
            if stdin is None:
                return False
            try:
                stdin.write(data)
                return True
            except (BrokenPipeError, OSError) as exc:
                self.last_error = str(exc)
                self._stop_locked()
                return False

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.kill()
            except OSError:
                pass
        if proc.stderr:
            try:
                err = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                if err and not self.last_error:
                    self.last_error = err
            except OSError:
                pass


class NullAudioWriter:
    """No-op audio sink writer used for headless self-tests and dry runs."""

    def __init__(self) -> None:
        self.bytes_written = 0
        self.last_error = ""

    def start(self) -> bool:
        return True

    def is_alive(self) -> bool:
        return True

    def switch_sink(self, sink_name: str, latency_ms: int | None = None) -> bool:
        return True

    def write(self, data: bytes) -> bool:
        self.bytes_written += len(data)
        return True

    def stop(self) -> None:
        pass
