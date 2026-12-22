#!/usr/bin/env bash
# Idempotent LegionCtl system installer / updater.
#
#   sudo ./scripts/install-system.sh            # verbose
#   sudo ./scripts/install-system.sh --quiet    # used by plain `legionctl` auto-update
#
# Installs a root-owned copy to /opt/legionctl, builds + signs legion_wmi_ext.ko
# (only when its source changed), reloads it only when the loaded copy is stale,
# installs kernel-upgrade hooks, (re)starts legionctld.service, and records
# /etc/legionctl/install.json so `legionctl` knows when to update again.
set -euo pipefail

QUIET=0
[[ "${1:-}" == "--quiet" ]] && QUIET=1

if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  echo "Please run with sudo: sudo $0"
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
if [[ -n "${SUDO_USER:-}" ]]; then
  TARGET_USER="$SUDO_USER"
elif [[ -n "${PKEXEC_UID:-}" ]]; then
  TARGET_USER="$(id -nu "$PKEXEC_UID")"
else
  TARGET_USER="$(logname 2>/dev/null || echo root)"
fi
TARGET_GROUP="$(id -gn "$TARGET_USER")"
KVER="$(uname -r)"

INSTALL_ROOT="/opt/legionctl"
STATE_DIR="/etc/legionctl"
LOG="/var/log/legionctl-install.log"
SOCK="/run/legionctl/legionctld.sock"

: > "$LOG"
step() { echo "==> $*"; echo "==> $*" >> "$LOG"; }
run() {
  if [[ "$QUIET" -eq 1 ]]; then
    "$@" >> "$LOG" 2>&1
  else
    "$@" 2>&1 | tee -a "$LOG"
    return "${PIPESTATUS[0]}"
  fi
}
trap 'echo "LegionCtl install failed — see $LOG" >&2' ERR

step "Installing LegionCtl from $SRC_DIR (kernel $KVER, user $TARGET_USER)"

# 1. Stop the daemon so code + kernel module can be swapped safely.
systemctl stop legionctld.service 2>/dev/null || true

# 2. Root-owned install copy (a root daemon must not execute user-writable code).
step "Copying files to $INSTALL_ROOT"
STAGE="$(mktemp -d /opt/.legionctl.XXXXXX)"
for item in legionctl kmod bin scripts desktop README.md pyproject.toml; do
  [[ -e "$SRC_DIR/$item" ]] && cp -a "$SRC_DIR/$item" "$STAGE/"
done
find "$STAGE" -name "__pycache__" -type d -prune -exec rm -rf {} +
find "$STAGE/kmod" -maxdepth 1 -type f ! -name "legion_wmi_ext.c" ! -name "Makefile" -delete
find "$STAGE/kmod" -maxdepth 1 -name ".*" -type f -delete
chown -R root:root "$STAGE"
chmod -R u=rwX,go=rX "$STAGE"
chmod 755 "$STAGE/bin/legionctl" "$STAGE"/scripts/*.sh
rm -rf "$INSTALL_ROOT.old"
[[ -d "$INSTALL_ROOT" ]] && mv "$INSTALL_ROOT" "$INSTALL_ROOT.old"
mv "$STAGE" "$INSTALL_ROOT"
rm -rf "$INSTALL_ROOT.old"

# 3. Kernel module (rebuilds only when source changed).
step "Building kernel module (skipped if unchanged)"
KMOD_STATUS="failed"
if run "$INSTALL_ROOT/scripts/build-kmod.sh" "$KVER"; then
  echo "legion_wmi_ext" > /etc/modules-load.d/legion_wmi_ext.conf
  KO="/lib/modules/$KVER/extra/legion_wmi_ext.ko"
  FILE_SRCV="$(modinfo -F srcversion "$KO" 2>/dev/null || true)"
  LOADED_SRCV="$(cat /sys/module/legion_wmi_ext/srcversion 2>/dev/null || true)"
  if [[ -n "$LOADED_SRCV" && "$LOADED_SRCV" == "$FILE_SRCV" ]]; then
    KMOD_STATUS="loaded"
  else
    step "Loading kernel module"
    modprobe -r legion_wmi_ext 2>/dev/null || true
    if modprobe legion_wmi_ext >> "$LOG" 2>&1; then
      KMOD_STATUS="loaded"
    elif mokutil --sb-state 2>/dev/null | grep -qi "SecureBoot enabled"; then
      KMOD_STATUS="rejected"
    fi
  fi
else
  echo "WARNING: kernel module build failed (see $LOG); continuing without it."
fi

# 4. Auto-rebuild on kernel upgrades (both image and headers triggers).
step "Installing kernel upgrade hooks"
for hookdir in /etc/kernel/postinst.d /etc/kernel/header_postinst.d; do
  mkdir -p "$hookdir"
  cat > "$hookdir/legion-wmi-ext" <<'EOF'
#!/bin/sh
# Rebuild LegionCtl's legion_wmi_ext.ko for newly installed kernels.
[ -x /opt/legionctl/scripts/build-kmod.sh ] || exit 0
/opt/legionctl/scripts/build-kmod.sh "$1" >> /var/log/legionctl-kmod.log 2>&1 || true
exit 0
EOF
  chmod 755 "$hookdir/legion-wmi-ext"
done

# 5. CLI entrypoint.
ln -sf "$INSTALL_ROOT/bin/legionctl" /usr/local/bin/legionctl

# 6. Daemon service.
step "Starting legionctld.service"
mkdir -p "$STATE_DIR"
cat > /etc/systemd/system/legionctld.service <<EOF
[Unit]
Description=LegionCtl Hardware Control Daemon (Lenovo Legion)
After=systemd-modules-load.service multi-user.target

[Service]
Type=simple
UMask=0022
ExecStart=/usr/bin/python3 $INSTALL_ROOT/bin/legionctl daemon --socket $SOCK --group $TARGET_GROUP
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF
cat > /etc/systemd/system/legionctl-nvidia-guard.service <<EOF
[Unit]
Description=LegionCtl NVIDIA Driver Boot Guard (Automatic iGPU Safe Mode Fallback)
After=systemd-modules-load.service local-fs.target
Before=display-manager.service gdm.service gdm3.service sddm.service lightdm.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $INSTALL_ROOT/bin/legionctl nvidia guard-check
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable legionctld.service legionctl-nvidia-guard.service >> "$LOG" 2>&1
systemctl restart legionctld.service

for _ in $(seq 1 40); do
  [[ -S "$SOCK" ]] && break
  sleep 0.25
done

if ! systemctl is-active --quiet legionctld.service || [[ ! -S "$SOCK" ]]; then
  echo "LegionCtl daemon failed to start. Check journalctl -u legionctld.service." >&2
  exit 1
fi

# 7. Desktop application entry & icon.
step "Installing Ubuntu desktop application entry & icon"
run "$INSTALL_ROOT/scripts/install-desktop-app.sh" --system "$TARGET_USER"

# 8. Record install state (fingerprint lets `legionctl` detect future changes).
python3 - "$SRC_DIR" "$KVER" "$KMOD_STATUS" <<'PY' >> "$LOG" 2>&1
import sys
sys.path.insert(0, "/opt/legionctl")
from legionctl.installer import write_install_state
print(write_install_state(sys.argv[1], sys.argv[2], sys.argv[3]))
PY

trap - ERR
case "$KMOD_STATUS" in
  loaded)   KMSG="kernel module loaded" ;;
  rejected) KMSG="kernel module rejected by Secure Boot — run: sudo $INSTALL_ROOT/scripts/setup-secureboot-mok.sh" ;;
  *)        KMSG="kernel module unavailable (see $LOG)" ;;
esac
echo "==> Done: daemon running, $KMSG."
