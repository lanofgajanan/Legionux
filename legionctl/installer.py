"""Install-state detection and one-command self-update for LegionCtl.

Running plain ``legionctl`` compares the source tree, the installed copy in
/opt/legionctl, the running daemon, and the loaded kernel module. If anything
is stale it re-runs ``scripts/install-system.sh`` with a single privilege
prompt, then the TUI starts.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

INSTALL_ROOT = Path("/opt/legionctl")
STATE_FILE = Path("/etc/legionctl/install.json")
SOCKET_PATH = Path("/run/legionctl/legionctld.sock")
SYS_MODULE_DIR = Path("/sys/module/legion_wmi_ext")
EXT_SYSFS_DIR = Path("/sys/kernel/legion_wmi_ext")
MODULES_ROOT = Path("/lib/modules")

# Files whose content defines an installed "version" of LegionCtl.
_FINGERPRINT_PATTERNS = (
    "legionctl/**/*.py",
    "kmod/legion_wmi_ext.c",
    "kmod/Makefile",
    "bin/legionctl",
    "scripts/install-system.sh",
    "scripts/build-kmod.sh",
    "scripts/install-desktop-app.sh",
    "desktop/io.legionux.LegionCtl.desktop",
    "desktop/io.legionux.LegionCtl.svg",
)


def project_root() -> Path:
    """Root of the tree this code was imported from (source checkout or /opt copy)."""
    return Path(__file__).resolve().parent.parent


def _fingerprint_files(root: Path) -> list[Path]:
    files: set[Path] = set()
    for pattern in _FINGERPRINT_PATTERNS:
        for p in root.glob(pattern):
            if p.is_file() and "__pycache__" not in p.parts:
                files.add(p)
    return sorted(files, key=lambda p: p.relative_to(root).as_posix())


def source_fingerprint(root: Path | None = None) -> str | None:
    """Deterministic SHA-256 over all version-defining files under ``root``."""
    root = root or project_root()
    files = _fingerprint_files(root)
    if not files:
        return None
    h = hashlib.sha256()
    for p in files:
        h.update(p.relative_to(root).as_posix().encode("utf-8"))
        h.update(b"\0")
        try:
            h.update(p.read_bytes())
        except OSError:
            return None
        h.update(b"\0")
    return h.hexdigest()


def load_install_state(path: Path | None = None) -> dict[str, Any] | None:
    p = path or STATE_FILE
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_install_state(
    source_dir: str,
    kernel: str,
    kmod_status: str,
    path: Path | None = None,
) -> dict[str, Any]:
    """Called by install-system.sh (as root) after a successful install."""
    state = {
        "source_dir": source_dir,
        "fingerprint": source_fingerprint(Path(source_dir)),
        "kernel": kernel,
        "kmod_status": kmod_status,
    }
    p = path or STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state


def _is_source_tree(p: Path) -> bool:
    return (p / "scripts" / "install-system.sh").is_file() and (p / "legionctl").is_dir()


def find_source_dir(state: dict[str, Any] | None) -> Path | None:
    env = os.environ.get("LEGIONCTL_SOURCE")
    if env and _is_source_tree(Path(env)):
        return Path(env)
    here = project_root()
    if here != INSTALL_ROOT and _is_source_tree(here):
        return here
    if state and state.get("source_dir"):
        p = Path(state["source_dir"])
        if _is_source_tree(p):
            return p
    if _is_source_tree(INSTALL_ROOT):
        return INSTALL_ROOT
    return None


def _ko_srcversion(ko: Path) -> str | None:
    """Read ``srcversion=`` from a .ko's .modinfo section without needing modinfo."""
    try:
        data = ko.read_bytes()
    except OSError:
        return None
    idx = data.find(b"srcversion=")
    if idx < 0:
        return None
    end = data.find(b"\0", idx)
    return data[idx + len(b"srcversion="):end].decode("ascii", "replace").strip() or None


def _daemon_fingerprint() -> tuple[bool, str | None]:
    """Return (reachable, fingerprint) from the running daemon's ping RPC."""
    if not SOCKET_PATH.exists():
        return False, None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        try:
            s.connect(str(SOCKET_PATH))
            s.sendall(b'{"method": "ping", "params": {}}\n')
            buf = b""
            while b"\n" not in buf:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
        finally:
            s.close()
        resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        if not resp.get("ok"):
            return True, None
        return True, (resp.get("result") or {}).get("fingerprint")
    except (OSError, ValueError):
        return False, None


@dataclass
class InstallCheck:
    reasons: list[str] = field(default_factory=list)
    source_dir: Path | None = None

    @property
    def needed(self) -> bool:
        return bool(self.reasons)


def check_install() -> InstallCheck:
    state = load_install_state()
    src = find_source_dir(state)
    check = InstallCheck(source_dir=src)

    if state is None:
        check.reasons.append("LegionCtl system components are not installed yet")
        return check

    src_fp = source_fingerprint(src) if src else None
    if src_fp and src_fp != state.get("fingerprint"):
        check.reasons.append("Source code changed since the last install")

    kver = os.uname().release
    ko = MODULES_ROOT / kver / "extra" / "legion_wmi_ext.ko"
    if not ko.exists():
        check.reasons.append(f"Kernel module is not built for the running kernel ({kver})")
    elif state.get("kmod_status") == "loaded":
        loaded = None
        try:
            loaded = (SYS_MODULE_DIR / "srcversion").read_text(encoding="utf-8").strip()
        except OSError:
            pass
        if loaded is None or not EXT_SYSFS_DIR.exists():
            check.reasons.append("Kernel module legion_wmi_ext is not loaded")
        elif loaded != _ko_srcversion(ko):
            check.reasons.append("Loaded kernel module is older than the installed one")

    reachable, daemon_fp = _daemon_fingerprint()
    if not reachable:
        check.reasons.append("Background daemon (legionctld) is not running")
    elif daemon_fp != state.get("fingerprint"):
        check.reasons.append("Background daemon is running outdated code")

    return check


def run_install(source_dir: Path, quiet: bool = True) -> int:
    """Run install-system.sh with a single privilege prompt. Returns exit code."""
    script = source_dir / "scripts" / "install-system.sh"
    args = ["bash", str(script)] + (["--quiet"] if quiet else [])
    if os.geteuid() == 0:
        cmd = args
    elif sys.stdin.isatty() and shutil.which("sudo"):
        cmd = ["sudo", *args]
    elif shutil.which("pkexec"):
        cmd = ["pkexec", *args]
    else:
        return 127
    try:
        return subprocess.call(cmd)
    except KeyboardInterrupt:
        return 130


def wait_for_daemon(timeout_s: float = 8.0) -> bool:
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        reachable, _ = _daemon_fingerprint()
        if reachable:
            return True
        time.sleep(0.25)
    return False
