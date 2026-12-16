#!/usr/bin/env bash
# Install LegionCtl's Freedesktop desktop launcher and scalable SVG icon.
#
# Usage:
#   ./scripts/install-desktop-app.sh --user
#   sudo ./scripts/install-desktop-app.sh --system [TARGET_USER]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DESKTOP_SRC="$SRC_DIR/desktop/io.legionux.LegionCtl.desktop"
ICON_SRC="$SRC_DIR/desktop/io.legionux.LegionCtl.svg"

MODE=""
TARGET_USER="${SUDO_USER:-}"

if [[ $# -gt 0 ]]; then
  case "$1" in
    --system)
      MODE="system"
      TARGET_USER="${2:-$TARGET_USER}"
      ;;
    --user)
      MODE="user"
      ;;
    *)
      echo "Usage: $0 [--user | --system [TARGET_USER]]" >&2
      exit 2
      ;;
  esac
fi

if [[ -z "$MODE" ]]; then
  if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then
    MODE="system"
  else
    MODE="user"
  fi
fi

if [[ ! -f "$DESKTOP_SRC" || ! -f "$ICON_SRC" ]]; then
  echo "Missing desktop assets in $SRC_DIR/desktop/" >&2
  exit 1
fi

if [[ "$MODE" == "system" ]]; then
  if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
    echo "System-wide desktop install requires root (--system)." >&2
    exit 1
  fi

  APP_DIR="/usr/share/applications"
  ICON_DIR="/usr/share/icons/hicolor/scalable/apps"
  install -d "$APP_DIR" "$ICON_DIR"
  install -m 0644 "$ICON_SRC" "$ICON_DIR/io.legionux.LegionCtl.svg"
  install -m 0644 "$DESKTOP_SRC" "$APP_DIR/io.legionux.LegionCtl.desktop"

  if [[ -n "$TARGET_USER" ]]; then
    USER_HOME="$(getent passwd "$TARGET_USER" 2>/dev/null | cut -d: -f6 || true)"
    if [[ -n "$USER_HOME" && -f "$USER_HOME/.local/share/applications/io.legionux.LegionCtl.desktop" ]]; then
      rm -f "$USER_HOME/.local/share/applications/io.legionux.LegionCtl.desktop"
    fi
  fi

  command -v desktop-file-validate >/dev/null 2>&1 && desktop-file-validate "$APP_DIR/io.legionux.LegionCtl.desktop" || true
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
  command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true

  echo "Installed system desktop entry: $APP_DIR/io.legionux.LegionCtl.desktop"
  exit 0
fi

# User-space installation (no sudo required)
BIN_DIR="$HOME/.local/bin"
APP_DIR="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/scalable/apps"
WRAPPER="$BIN_DIR/legionctl-gui"

install -d "$BIN_DIR" "$APP_DIR" "$ICON_DIR"
install -m 0644 "$ICON_SRC" "$ICON_DIR/io.legionux.LegionCtl.svg"

cat > "$WRAPPER" <<EOF
#!/usr/bin/env bash
set -euo pipefail
if [[ -f /opt/legionctl/legionctl/gui/app.py && -x /usr/local/bin/legionctl ]]; then
  if [[ \$# -eq 0 ]]; then
    exec /usr/local/bin/legionctl --no-update gui
  fi
  exec /usr/local/bin/legionctl --no-update "\$@"
fi
REPO_BIN="$SRC_DIR/bin/legionctl"
if [[ \$# -eq 0 ]]; then
  exec "\$REPO_BIN" --no-update gui
fi
exec "\$REPO_BIN" --no-update "\$@"
EOF
chmod 0755 "$WRAPPER"

python3 - "$DESKTOP_SRC" "$APP_DIR/io.legionux.LegionCtl.desktop" "$WRAPPER" <<'PY'
import sys
from pathlib import Path

src, dst, wrapper = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
text = src.read_text(encoding="utf-8")
text = text.replace("Exec=/usr/local/bin/legionctl --no-update gui", f"Exec={wrapper} gui")
text = text.replace("TryExec=/usr/local/bin/legionctl", f"TryExec={wrapper}")
text = text.replace("Exec=/usr/local/bin/legionctl ", f"Exec={wrapper} ")
text = text.replace("/usr/local/bin/legionctl tui", f"{wrapper} tui")
dst.write_text(text, encoding="utf-8")
PY
chmod 0644 "$APP_DIR/io.legionux.LegionCtl.desktop"

if command -v desktop-file-validate >/dev/null 2>&1; then
  desktop-file-validate "$APP_DIR/io.legionux.LegionCtl.desktop"
fi
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APP_DIR" >/dev/null 2>&1 || true
command -v gtk-update-icon-cache >/dev/null 2>&1 && gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true

echo "Installed user desktop entry: $APP_DIR/io.legionux.LegionCtl.desktop"
