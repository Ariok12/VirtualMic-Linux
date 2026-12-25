#!/usr/bin/env bash
set -euo pipefail

SKIP_FIREWALL=0
for arg in "$@"; do
    case "$arg" in
        --skip-firewall) SKIP_FIREWALL=1 ;;
        -h|--help)
            echo "Usage: ./install.sh [--skip-firewall]"
            echo "  --skip-firewall   Do not modify ufw/firewalld rules"
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${XDG_BIN_HOME:-$HOME/.local/bin}"
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}"

LAUNCHER="$BIN_DIR/virtualmic-linux"
ICON_DST="$DATA_DIR/icons/hicolor/256x256/apps/virtualmic-linux.png"
DESKTOP_DST="$DATA_DIR/applications/virtualmic-linux.desktop"
SERVICE_DST="$CONFIG_DIR/systemd/user/virtualmic-linux.service"

mkdir -p "$BIN_DIR" "$(dirname "$ICON_DST")" "$(dirname "$DESKTOP_DST")" "$(dirname "$SERVICE_DST")"

cat > "$LAUNCHER" <<EOF
#!/usr/bin/env bash
set -euo pipefail
PYTHONPATH="$SCRIPT_DIR\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m virtualmic_linux.cli "\$@"
EOF
chmod +x "$LAUNCHER" "$SCRIPT_DIR/run.sh"

if [[ -f "$SCRIPT_DIR/assets/virtualmic.png" ]]; then
    cp "$SCRIPT_DIR/assets/virtualmic.png" "$ICON_DST"
fi
for sz in 48 64 128 512; do
    if [[ -f "$SCRIPT_DIR/assets/virtualmic-$sz.png" ]]; then
        sz_dir="$DATA_DIR/icons/hicolor/${sz}x${sz}/apps"
        mkdir -p "$sz_dir"
        cp "$SCRIPT_DIR/assets/virtualmic-$sz.png" "$sz_dir/virtualmic-linux.png"
    fi
done
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$DATA_DIR/icons/hicolor" >/dev/null 2>&1 || true
fi

sed "s|__LAUNCHER__|$LAUNCHER|g" "$SCRIPT_DIR/virtualmic-linux.desktop" > "$DESKTOP_DST"
sed "s|__LAUNCHER__|$LAUNCHER|g" "$SCRIPT_DIR/virtualmic-linux.service" > "$SERVICE_DST"

if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DATA_DIR/applications" >/dev/null 2>&1 || true
fi
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
fi

configure_firewall() {
    if [[ "$SKIP_FIREWALL" -eq 1 ]]; then
        echo "  Firewall: skipped (--skip-firewall)"
        return 0
    fi

    local ufw_active=0
    local firewalld_active=0

    if command -v systemctl >/dev/null 2>&1; then
        systemctl is-active --quiet ufw 2>/dev/null && ufw_active=1 || true
        systemctl is-active --quiet firewalld 2>/dev/null && firewalld_active=1 || true
    fi

    if [[ "$ufw_active" -eq 1 ]] && command -v ufw >/dev/null 2>&1; then
        echo "Detected active ufw firewall; allowing UDP 8765 (audio) and UDP 5353 (mDNS)..."
        if sudo ufw allow 8765/udp comment "VirtualMic Linux audio" && \
           sudo ufw allow 5353/udp comment "VirtualMic Linux mDNS"; then
            echo "  Firewall: ufw rules added (8765/udp, 5353/udp)"
        else
            echo "  Firewall: WARNING - failed to update ufw automatically."
            echo "            Run manually: sudo ufw allow 8765/udp && sudo ufw allow 5353/udp"
        fi
    elif [[ "$firewalld_active" -eq 1 ]] && command -v firewall-cmd >/dev/null 2>&1; then
        echo "Detected active firewalld; allowing UDP 8765 (audio) and mDNS..."
        if sudo firewall-cmd --permanent --add-port=8765/udp && \
           sudo firewall-cmd --permanent --add-service=mdns && \
           sudo firewall-cmd --reload; then
            echo "  Firewall: firewalld rules added (8765/udp, mdns)"
        else
            echo "  Firewall: WARNING - failed to update firewalld automatically."
            echo "            Run manually: sudo firewall-cmd --permanent --add-port=8765/udp && sudo firewall-cmd --permanent --add-service=mdns && sudo firewall-cmd --reload"
        fi
    else
        echo "  Firewall: no active ufw or firewalld detected"
    fi
}

echo "Installed VirtualMic Linux:"
echo "  Launcher: $LAUNCHER"
echo "  Desktop:  $DESKTOP_DST"
echo "  Icon:     $ICON_DST"
echo "  Service:  $SERVICE_DST"
configure_firewall
echo ""
echo "Quick start:"
echo "  virtualmic-linux              # Launch GTK 4 GUI"
echo "  virtualmic-linux --headless   # Run headless in terminal"
echo "  systemctl --user enable --now virtualmic-linux.service  # Optional auto-start"
