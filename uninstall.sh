#!/usr/bin/env bash
set -euo pipefail

BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now virtualmic-linux.service >/dev/null 2>&1 || true
fi

rm -f "$BIN_DIR/virtualmic-linux" \
      "$DATA_DIR/icons/hicolor/48x48/apps/virtualmic-linux.png" \
      "$DATA_DIR/icons/hicolor/64x64/apps/virtualmic-linux.png" \
      "$DATA_DIR/icons/hicolor/128x128/apps/virtualmic-linux.png" \
      "$DATA_DIR/icons/hicolor/256x256/apps/virtualmic-linux.png" \
      "$DATA_DIR/icons/hicolor/512x512/apps/virtualmic-linux.png" \
      "$DATA_DIR/applications/virtualmic-linux.desktop" \
      "$CONFIG_DIR/systemd/user/virtualmic-linux.service"

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
fi
if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DATA_DIR/applications" >/dev/null 2>&1 || true
fi

echo "Removed VirtualMic Linux launcher, icon, desktop entry, and systemd unit."
echo "Config left at: $CONFIG_DIR/virtualmic-linux/config.json"
echo "Optional: remove firewall audio rule with:"
echo "  sudo ufw delete allow 8765/udp"
echo "  (or for firewalld: sudo firewall-cmd --permanent --remove-port=8765/udp && sudo firewall-cmd --reload)"
