<p align="center">
  <img src="assets/virtualmic.png" alt="VirtualMic Linux" width="128" height="128">
</p>

# VirtualMic Linux

Improved Linux port of [VirtualMic-Server](https://github.com/Ariok12/VirtualMic-Server), fully compatible with the existing [VirtualMic Android app](https://github.com/Ariok12/VirtualMic) and engineered for **PipeWire** and **PulseAudio**.

## Features & Improvements Over Windows `server.py`

| Area | Legacy Windows `server.py` | VirtualMic Linux |
| --- | --- | --- |
| Virtual Mic | Manual VB-Cable install | Auto-creates real PipeWire/PulseAudio microphone (`module-null-sink` + `module-remap-source`) with optional **Set as Default Mic** (auto-restores on exit) & **Local Monitoring** |
| Format Switching | Closed & reopened stream (glitches/driver failures) | Fixed 48 kHz stereo output: **100% bit-exact passthrough** at 48 kHz stereo / 100% volume, **16-tap Blackman-sinc polyphase** upsampler for `16 kHz → 48 kHz` (~-88 dB THD+N), and **Catmull-Rom cubic** resampling for `44.1 kHz → 48 kHz` |
| Networking | IPv4-only single-threaded `recvfrom` (`SO_RCVBUF=8 KiB`) | **Dual-stack IPv6 + IPv4** (`*:8765`), decoupled RX/TX threads, `SO_RCVBUF=256 KiB`, DSCP EF (`0xB8`) Wi-Fi voice QoS, alignment & malformed-packet guards, optional IP allowlist |
| Latency / Jitter | Direct blocking write (stalls & pops) | Adaptive byte-accurate jitter buffer (configurable 10–100 ms), 3 ms click-free underrun micro-fades, and seamless crossfade drift-trimming |
| Volume & DSP | None | Always-active **Incoming Volume** slider (`0–200%`, bit-exact at `100%`), mute (`Ctrl+M`), and master **Enable Audio Processing (DSP)** toggle (80 Hz high-pass filter, noise gate with hysteresis, soft limiter above 0 dBFS) |
| Telemetry | Hardcoded `"< 5ms (LAN)"` | Real measured buffer fill (ms), RFC 3550 jitter (ms), packet rate, bitrate, drops, underruns, peak-hold dBFS |
| mDNS Discovery | Required `pip install zeroconf` | Native `avahi-publish` with automatic pure-Python multicast responder fallback |
| Desktop UI | `customtkinter` + `pystray` | Native **GTK 4 + Libadwaita** GUI + DBus `StatusNotifierItem` tray (Wayland / KDE Plasma friendly) + **headless CLI** & systemd user service |
| Dependencies | PyAudio, CustomTkinter, pystray, zeroconf | **Zero pip installs** on CachyOS/Arch/Fedora/Ubuntu (uses system Python, `numpy`, PyGObject, GTK4/Adw, `pactl`/`pacat`) |

## Requirements

No `pip` installs are needed — only standard system packages:

- Python 3.10+, `numpy`, `PyGObject` (`gi`)
- **PipeWire** (with `pipewire-pulse`) or **PulseAudio** (`pactl`, `pacat`)
- **GTK 4** + **Libadwaita 1** (optional — falls back to `--headless` CLI without a display)
- **Avahi** (`avahi-daemon` / `avahi-utils`) for native mDNS discovery (optional — includes a built-in Python fallback)

### Installing System Dependencies

```bash
# CachyOS / Arch Linux
sudo pacman -S python python-numpy python-gobject gtk4 libadwaita pipewire-pulse libpulse avahi

# Ubuntu / Debian
sudo apt install python3 python3-numpy python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 pipewire-pulse pulseaudio-utils avahi-utils

# Fedora
sudo dnf install python3 python3-numpy python3-gobject gtk4 libadwaita pipewire-pulseaudio pulseaudio-utils avahi-tools
```

## Quick Start

Clone and run straight from the repository:

```bash
git clone https://github.com/Ariok12/VirtualMic-Linux.git
cd VirtualMic-Linux
./run.sh                 # Launches GTK 4 GUI (auto-falls back to CLI if no display)
./run.sh --headless      # Terminal mode with live VU bar and telemetry
./run.sh --self-test     # End-to-end UDP loopback + DSP + jitter test
```

Install launcher, desktop menu entry, multi-size icon, systemd user service, and automatically allow `8765/udp` + `5353/udp` on active `ufw` or `firewalld`:

```bash
./install.sh
virtualmic-linux
```

Pass `--skip-firewall` if you prefer managing firewall rules yourself.

Optional headless auto-start at login:

```bash
systemctl --user enable --now virtualmic-linux.service
```

To uninstall:

```bash
./uninstall.sh
```

## Connecting From Your Android Phone

1. Ensure your PC and phone are on the same Wi-Fi network.
2. Start `virtualmic-linux`.
3. In the VirtualMic Android app, tap the search button (mDNS `_virtualmic._udp.`) or enter the IP shown in the app (`UDP 8765`).
4. Select **VirtualMic (Phone)** as your input microphone in Discord, OBS, Zoom, Chrome/Firefox, or KDE Sound Settings.

### Manual Firewall Commands

If you used `--skip-firewall` or discovery/audio is blocked:

```bash
# ufw
sudo ufw allow 8765/udp
sudo ufw allow 5353/udp

# firewalld
sudo firewall-cmd --permanent --add-port=8765/udp
sudo firewall-cmd --permanent --add-service=mdns
sudo firewall-cmd --reload
```

## CLI Options

```text
--headless, --no-gui   Run in terminal without GUI
--stats-json           Emit telemetry snapshots as NDJSON
--port PORT            UDP listen port (default: 8765)
--allow-ip IP          Accept audio only from this sender IP
--buffer-ms MS         Target jitter buffer latency (10–200 ms, default: 50)
--gain MULTIPLIER      Incoming volume multiplier (0.0–3.0, default: 1.0)
--no-dsp               Bypass HPF, noise gate, and limiter (volume stays active)
--highpass             Enable 80 Hz high-pass rumble filter
--gate-db DB           Enable noise gate at threshold dBFS (e.g. -45)
--set-default          Set VirtualMic as default system microphone while running
--monitor              Enable local monitoring (sidetone) on speakers
--no-mdns              Disable Avahi / mDNS broadcasting
--setup-mic            Create VirtualMic PipeWire device and exit
--remove-mic           Remove VirtualMic PipeWire device and exit
--self-test            Run UDP loopback + DSP + jitter test
```

## Configuration

Stored at `$XDG_CONFIG_HOME/virtualmic-linux/config.json` (usually `~/.config/virtualmic-linux/config.json`).

## Running Tests

```bash
python3 -m unittest discover -s tests -v
./run.sh --self-test
```

## Related Repositories

- **Android App:** [Ariok12/VirtualMic](https://github.com/Ariok12/VirtualMic)
- **Windows Server:** [Ariok12/VirtualMic-Server](https://github.com/Ariok12/VirtualMic-Server)

## License

MIT
