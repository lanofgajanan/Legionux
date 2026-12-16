"""Ubuntu official-repo NVIDIA driver management, settings, rollback, and Safe Driver Mode."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from legionctl.core.gpu import GpuController
from legionctl.core.sysfs import find_ext_module, read_text, write_text
from legionctl.errors import HardwarePermissionError, HardwarePolicyError, HardwareUnsupportedError

HISTORY_PATH = Path("/etc/legionctl/nvidia-history.json")
SAFE_MODE_STATE_PATH = Path("/etc/legionctl/nvidia-safe-mode.json")
MODPROBE_DROPIN_PATH = Path("/etc/modprobe.d/99-legionctl-nvidia.conf")
SAFEMODE_BLACKLIST_PATH = Path("/etc/modprobe.d/99-legionctl-nvidia-safemode.conf")
NVIDIA_LOG_PATH = Path("/var/log/legionctl-nvidia.log")
GUARD_LOG_PATH = Path("/var/log/legionctl-nvidia-guard.log")

PROC_NVIDIA_VERSION = Path("/proc/driver/nvidia/version")
PROC_NVIDIA_PARAMS = Path("/proc/driver/nvidia/params")
PROC_NVIDIA_GPUS = Path("/proc/driver/nvidia/gpus")
SYS_DRM_PARAMS = Path("/sys/module/nvidia_drm/parameters")
SYS_MODULE_NVIDIA = Path("/sys/module/nvidia")

_SAFEMODE_MODULES = ("nvidia", "nvidia_drm", "nvidia_modeset", "nvidia_uvm", "nvidia_peermem")

_RTD3_LABELS = {
    0: "off",
    1: "coarse",
    2: "fine",
    3: "s0ix",
}
_RTD3_MODES = {
    "off": 0,
    "0": 0,
    "coarse": 1,
    "1": 1,
    "fine": 2,
    "2": 2,
    "s0ix": 3,
    "3": 3,
}

_FATAL_KERNEL_PATTERNS = (
    (re.compile(r"Xid\s*\(PCI:[^)]+\):\s*(?:48|61|62|79|94|95)\b"), "Fatal NVIDIA Xid hardware/driver fault"),
    (re.compile(r"GPU has fallen off the bus", re.IGNORECASE), "NVIDIA GPU fell off the PCIe bus"),
    (re.compile(r"RmInitAdapter failed", re.IGNORECASE), "NVIDIA RmInitAdapter firmware/driver initialization failed"),
    (re.compile(r"Failed to initialize NVML", re.IGNORECASE), "NVML failed to initialize"),
    (re.compile(r"Key was rejected by service.*nvidia|nvidia.*Key was rejected by service", re.IGNORECASE), "Secure Boot rejected unsigned NVIDIA kernel module"),
)

LogCallback = Callable[[str], None] | None
ProgressCallback = Callable[[dict[str, Any]], None] | None

_SIZE_UNITS = {
    "B": 1,
    "KB": 1000,
    "K": 1024,
    "MB": 1000 * 1000,
    "M": 1024 * 1024,
    "GB": 1000 * 1000 * 1000,
    "G": 1024 * 1024 * 1024,
    "MIB": 1024 * 1024,
    "KIB": 1024,
    "GIB": 1024 * 1024 * 1024,
}


def _parse_size_bytes(val_str: str, unit: str) -> int:
    try:
        num = float(val_str.replace(",", "."))
    except ValueError:
        return 0
    mult = _SIZE_UNITS.get(unit.strip().upper(), 1)
    return max(0, int(num * mult))


def _format_bytes(n: int) -> str:
    if n <= 0:
        return "0 B"
    if n >= 1000 * 1000 * 1000:
        return f"{n / (1000 * 1000 * 1000):.2f} GB"
    if n >= 1000 * 1000:
        return f"{n / (1000 * 1000):.1f} MB"
    if n >= 1000:
        return f"{n / 1000:.0f} KB"
    return f"{n} B"


def _emit_progress(progress_cb: ProgressCallback, **fields: Any) -> None:
    if progress_cb:
        progress_cb(dict(fields))


def _parse_apt_progress_line(
    line: str,
    state: dict[str, Any],
    *,
    stage_start: float = 15.0,
    stage_end: float = 88.0,
) -> dict[str, Any] | None:
    """Parse APT::Status-Fd (dlstatus/pmstatus) and apt-get stdout progress lines."""
    s = line.strip()
    if not s:
        return None

    dl_end = stage_start + (stage_end - stage_start) * 0.55

    # 1. APT::Status-Fd dlstatus:<pkg>:<pct>:<desc>
    if s.startswith("dlstatus:"):
        parts = s.split(":", 3)
        if len(parts) >= 4:
            try:
                pct = max(0.0, min(100.0, float(parts[2])))
            except ValueError:
                pct = 0.0
            desc = parts[3].strip()
            overall = stage_start + (pct / 100.0) * (dl_end - stage_start)
            state["percent"] = round(max(float(state.get("percent", 0.0)), overall), 1)
            state["phase"] = "Downloading packages"
            state["detail"] = desc
            m_spd = re.search(r"\(([^)]+/s)\)", desc)
            if m_spd:
                state["download_speed_text"] = m_spd.group(1)
            total = int(state.get("download_total_bytes") or 0)
            if total > 0:
                est_done = int((pct / 100.0) * total)
                if est_done > int(state.get("download_done_bytes") or 0):
                    state["download_done_bytes"] = est_done
                done_b = int(state.get("download_done_bytes") or 0)
                spd = f" @ {state['download_speed_text']}" if state.get("download_speed_text") else ""
                state["download_text"] = f"{_format_bytes(done_b)} / {_format_bytes(total)} ({pct:.0f}%{spd})"
            else:
                state["download_text"] = desc
            return dict(state)

    # 2. APT::Status-Fd pmstatus:<pkg>:<pct>:<desc>
    if s.startswith("pmstatus:"):
        parts = s.split(":", 3)
        if len(parts) >= 4:
            pkg = parts[1].strip()
            try:
                pct = max(0.0, min(100.0, float(parts[2])))
            except ValueError:
                pct = 0.0
            desc = parts[3].strip()
            overall = dl_end + (pct / 100.0) * (stage_end - dl_end)
            state["percent"] = round(max(float(state.get("percent", 0.0)), overall), 1)
            state["phase"] = "Installing & configuring packages"
            state["current_item"] = pkg
            state["detail"] = desc
            return dict(state)

    # 3. apt stdout: Need to get [done/]total MB of archives
    m_need = re.search(r"Need to get\s+(?:([\d.,]+)\s*([kKMGT]?i?B)/)?([\d.,]+)\s*([kKMGT]?i?B)\s+of archives", s)
    if m_need:
        total_b = _parse_size_bytes(m_need.group(3), m_need.group(4))
        done_b = _parse_size_bytes(m_need.group(1), m_need.group(2)) if m_need.group(1) else 0
        state["download_total_bytes"] = total_b
        state["download_done_bytes"] = max(int(state.get("download_done_bytes") or 0), done_b)
        state["phase"] = "Downloading packages"
        state["download_text"] = f"{_format_bytes(state['download_done_bytes'])} / {_format_bytes(total_b)}"
        return dict(state)

    # 4. apt stdout: Get:3 http://... pkg amd64 ver [42.5 MB]
    m_get = re.match(r"^Get:\d+\s+\S+\s+\S+\s+([^\s]+)(?:.*\[([\d.,]+)\s*([kKMGT]?i?B)\])?", s)
    if m_get:
        pkg = m_get.group(1)
        size_b = _parse_size_bytes(m_get.group(2), m_get.group(3)) if m_get.group(2) else 0
        state["download_items_done"] = int(state.get("download_items_done") or 0) + 1
        state["download_done_bytes"] = int(state.get("download_done_bytes") or 0) + size_b
        state["phase"] = "Downloading packages"
        state["current_item"] = pkg
        total = int(state.get("download_total_bytes") or 0)
        done = int(state["download_done_bytes"])
        if total > 0:
            pct_dl = min(100.0, (done / total) * 100.0)
            overall = stage_start + (pct_dl / 100.0) * (dl_end - stage_start)
            state["percent"] = round(max(float(state.get("percent", 0.0)), overall), 1)
            state["download_text"] = f"{_format_bytes(done)} / {_format_bytes(total)} ({state['download_items_done']} pkgs)"
        else:
            state["download_text"] = f"{_format_bytes(done)} ({state['download_items_done']} pkgs)"
        return dict(state)

    # 5. apt stdout: Fetched 184 MB in 12s (15.3 MB/s)
    m_fet = re.search(r"Fetched\s+([\d.,]+)\s*([kKMGT]?i?B)\s+in\s+\S+(?:\s+\(([^)]+/s)\))?", s)
    if m_fet:
        done_b = _parse_size_bytes(m_fet.group(1), m_fet.group(2))
        spd = m_fet.group(3)
        state["download_done_bytes"] = max(int(state.get("download_done_bytes") or 0), done_b)
        if not state.get("download_total_bytes"):
            state["download_total_bytes"] = state["download_done_bytes"]
        if spd:
            state["download_speed_text"] = spd
        state["percent"] = round(max(float(state.get("percent", 0.0)), dl_end), 1)
        state["phase"] = "Preparing installation"
        spd_suffix = f" @ {spd}" if spd else ""
        state["download_text"] = f"Downloaded {_format_bytes(state['download_done_bytes'])}{spd_suffix}"
        return dict(state)

    # 6. dpkg stdout: Unpacking / Setting up / update-initramfs
    m_pkg = re.match(r"^(?:Unpacking|Setting up)\s+([^\s:(]+)", s)
    if m_pkg:
        state["phase"] = "Installing packages"
        state["current_item"] = m_pkg.group(1)
        state["detail"] = s
        return dict(state)

    if s.startswith("update-initramfs:"):
        state["phase"] = "Updating initramfs"
        state["detail"] = s
        state["percent"] = round(max(float(state.get("percent", 0.0)), stage_end - 2.0), 1)
        return dict(state)

    return None


def _stream_apt_cmd(
    cmd: list[str],
    *,
    log_cb: LogCallback = None,
    progress_cb: ProgressCallback = None,
    stage_start: float = 15.0,
    stage_end: float = 88.0,
    env: dict[str, str] | None = None,
    timeout: int = 900,
) -> tuple[int, str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    state: dict[str, Any] = {
        "percent": stage_start,
        "download_done_bytes": 0,
        "download_total_bytes": 0,
        "download_items_done": 0,
    }
    state_lock = threading.Lock()
    r_fd: int | None = None
    w_fd: int | None = None
    actual_cmd = list(cmd)
    pass_fds: tuple[int, ...] = ()
    status_thread: threading.Thread | None = None

    if progress_cb and actual_cmd and actual_cmd[0] == "apt-get":
        r_fd, w_fd = os.pipe()
        actual_cmd = [actual_cmd[0], "-o", f"APT::Status-Fd={w_fd}", *actual_cmd[1:]]
        pass_fds = (w_fd,)

    try:
        proc = subprocess.Popen(
            actual_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=merged_env,
            bufsize=1,
            pass_fds=pass_fds,
        )
    except Exception:
        if w_fd is not None:
            os.close(w_fd)
        if r_fd is not None:
            os.close(r_fd)
        raise
    if w_fd is not None:
        os.close(w_fd)
        w_fd = None

    def _handle_line(raw_line: str, is_status: bool) -> None:
        if not progress_cb:
            return
        with state_lock:
            snap = _parse_apt_progress_line(
                raw_line, state, stage_start=stage_start, stage_end=stage_end
            )
        if snap:
            progress_cb(snap)

    if r_fd is not None:
        def _read_status() -> None:
            with os.fdopen(r_fd, "r", encoding="utf-8", errors="replace") as sf:
                for line in sf:
                    _handle_line(line, True)

        status_thread = threading.Thread(target=_read_status, daemon=True)
        status_thread.start()

    lines: list[str] = []
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            s = line.rstrip("\n")
            lines.append(s)
            if log_cb:
                log_cb(s)
            _handle_line(s, False)
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RuntimeError(f"Command timed out after {timeout}s: {' '.join(cmd)}")
    finally:
        if status_thread is not None:
            status_thread.join(timeout=2.0)
    return rc, "\n".join(lines)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_root(op: str) -> None:
    if os.geteuid() != 0:
        raise HardwarePermissionError(
            f"{op} requires root privileges. Run legionctld service or use sudo."
        )


def _run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(cmd, capture_output=True, text=True, env=merged_env, timeout=timeout)


def _stream_cmd(
    cmd: list[str],
    *,
    log_cb: LogCallback = None,
    env: dict[str, str] | None = None,
    timeout: int = 900,
) -> tuple[int, str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=merged_env,
        bufsize=1,
    )
    lines: list[str] = []
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            s = line.rstrip("\n")
            lines.append(s)
            if log_cb:
                log_cb(s)
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        raise RuntimeError(f"Command timed out after {timeout}s: {' '.join(cmd)}")
    return rc, "\n".join(lines)


@dataclass
class DriverBranch:
    branch: str
    package: str
    is_open: bool
    is_server: bool
    installed: bool
    installed_version: str | None
    candidate_version: str | None
    available_versions: list[str]
    kmod_package: str | None
    recommended: bool
    compatible: bool
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DriverBranch":
        return cls(
            branch=str(data["branch"]),
            package=str(data["package"]),
            is_open=bool(data.get("is_open", False)),
            is_server=bool(data.get("is_server", False)),
            installed=bool(data.get("installed", False)),
            installed_version=data.get("installed_version"),
            candidate_version=data.get("candidate_version"),
            available_versions=list(data.get("available_versions") or []),
            kmod_package=data.get("kmod_package"),
            recommended=bool(data.get("recommended", False)),
            compatible=bool(data.get("compatible", True)),
            note=str(data.get("note", "")),
        )


@dataclass
class NvidiaModprobeConfig:
    dynamic_power_management: int | None = None
    dynamic_power_vram_threshold: int | None = None
    enable_s0ix: bool | None = None
    preserve_vram: bool | None = None
    enable_rebar: bool | None = None
    drm_modeset: bool | None = None
    drm_fbdev: bool | None = None
    dropin_exists: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NvidiaModprobeConfig":
        return cls(
            dynamic_power_management=data.get("dynamic_power_management"),
            dynamic_power_vram_threshold=data.get("dynamic_power_vram_threshold"),
            enable_s0ix=data.get("enable_s0ix"),
            preserve_vram=data.get("preserve_vram"),
            enable_rebar=data.get("enable_rebar"),
            drm_modeset=data.get("drm_modeset"),
            drm_fbdev=data.get("drm_fbdev"),
            dropin_exists=bool(data.get("dropin_exists", False)),
        )


@dataclass
class DriverHistoryEntry:
    id: int
    timestamp: str
    action: str
    branch: str | None
    package: str | None
    version: str | None
    kernel: str
    prime_mode: str | None
    kmod_package: str | None = None
    modprobe: dict[str, Any] = field(default_factory=dict)
    verified: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DriverHistoryEntry":
        return cls(
            id=int(data.get("id", 0)),
            timestamp=str(data.get("timestamp", "")),
            action=str(data.get("action", "snapshot")),
            branch=data.get("branch"),
            package=data.get("package"),
            version=data.get("version"),
            kernel=str(data.get("kernel", "")),
            prime_mode=data.get("prime_mode"),
            kmod_package=data.get("kmod_package"),
            modprobe=dict(data.get("modprobe") or {}),
            verified=bool(data.get("verified", False)),
        )


@dataclass
class SafeModeState:
    safe_mode_active: bool = False
    watchdog_enabled: bool = True
    safe_mode_reason: str | None = None
    activated_at: str | None = None
    previous_prime_mode: str | None = None
    previous_gsync_status: int | None = None
    pending_verification: dict[str, Any] | None = None
    last_crash_events: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SafeModeState":
        return cls(
            safe_mode_active=bool(data.get("safe_mode_active", False)),
            watchdog_enabled=bool(data.get("watchdog_enabled", True)),
            safe_mode_reason=data.get("safe_mode_reason"),
            activated_at=data.get("activated_at"),
            previous_prime_mode=data.get("previous_prime_mode"),
            previous_gsync_status=data.get("previous_gsync_status"),
            pending_verification=data.get("pending_verification"),
            last_crash_events=list(data.get("last_crash_events") or []),
        )


@dataclass
class NvidiaDriverStatus:
    installed_package: str | None
    installed_branch: str | None
    installed_version: str | None
    loaded_version: str | None
    module_type: str  # open | proprietary | not-loaded
    requires_open_kernel: bool
    secure_boot_enabled: bool | None
    candidate_version: str | None
    update_available: bool
    latest_branch: str | None
    held_packages: list[str]
    prime_mode: str | None
    persistence_mode: bool | None
    dynamic_boost_enabled: bool | None
    dynamic_boost_active: bool | None
    compute_mode: str | None
    rtd3_status: str | None
    s0ix_supported: bool | None
    s0ix_status: str | None
    pci_bus_id: str | None
    pci_runtime_status: str | None
    live_params: dict[str, int]
    drm_params: dict[str, bool]
    configured_modprobe: NvidiaModprobeConfig
    safe_mode: SafeModeState
    reboot_required: bool
    history_count: int
    last_rollback_target: str | None
    active_job: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "NvidiaDriverStatus":
        return cls(
            installed_package=data.get("installed_package"),
            installed_branch=data.get("installed_branch"),
            installed_version=data.get("installed_version"),
            loaded_version=data.get("loaded_version"),
            module_type=str(data.get("module_type", "not-loaded")),
            requires_open_kernel=bool(data.get("requires_open_kernel", False)),
            secure_boot_enabled=data.get("secure_boot_enabled"),
            candidate_version=data.get("candidate_version"),
            update_available=bool(data.get("update_available", False)),
            latest_branch=data.get("latest_branch"),
            held_packages=list(data.get("held_packages") or []),
            prime_mode=data.get("prime_mode"),
            persistence_mode=data.get("persistence_mode"),
            dynamic_boost_enabled=data.get("dynamic_boost_enabled"),
            dynamic_boost_active=data.get("dynamic_boost_active"),
            compute_mode=data.get("compute_mode"),
            rtd3_status=data.get("rtd3_status"),
            s0ix_supported=data.get("s0ix_supported"),
            s0ix_status=data.get("s0ix_status"),
            pci_bus_id=data.get("pci_bus_id"),
            pci_runtime_status=data.get("pci_runtime_status"),
            live_params=dict(data.get("live_params") or {}),
            drm_params=dict(data.get("drm_params") or {}),
            configured_modprobe=NvidiaModprobeConfig.from_dict(data.get("configured_modprobe") or {}),
            safe_mode=SafeModeState.from_dict(data.get("safe_mode") or {}),
            reboot_required=bool(data.get("reboot_required", False)),
            history_count=int(data.get("history_count", 0)),
            last_rollback_target=data.get("last_rollback_target"),
            active_job=data.get("active_job"),
        )


class NvidiaDriverController:
    """Manages official Ubuntu NVIDIA drivers, settings, rollback, and Safe Driver Mode."""

    def __init__(self, gpu: GpuController | None = None) -> None:
        self.gpu = gpu or GpuController()
        self._cache_lock = threading.Lock()
        self._branches_cache: dict[tuple[bool, bool], tuple[float, list[DriverBranch]]] = {}
        self._requires_open_cache: bool | None = None
        self._sb_cache: bool | None = None
        self._meta_cache: tuple[float, dict[str, Any]] | None = None

    def invalidate_cache(self) -> None:
        """Clear cached branch, package, and service metadata after mutations."""
        with self._cache_lock:
            self._branches_cache.clear()
            self._meta_cache = None

    # --- Low-level inspection helpers ---
    @staticmethod
    def _branch_from_pkg(pkg: str) -> str:
        return pkg.removeprefix("nvidia-driver-")

    @staticmethod
    def _major_from_branch(branch: str) -> int:
        m = re.match(r"^(\d+)", branch)
        return int(m.group(1)) if m else 0

    @staticmethod
    def _normalize_pkg(branch_or_pkg: str) -> str:
        s = branch_or_pkg.strip()
        if s.startswith("nvidia-driver-"):
            return s
        return f"nvidia-driver-{s}"

    def _get_installed_nvidia_packages(self) -> dict[str, str]:
        try:
            res = _run_cmd(
                ["dpkg-query", "-W", "-f=${Status}\t${Package}\t${Version}\n", "*nvidia*"]
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        out: dict[str, str] = {}
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 3 and parts[0] == "install ok installed":
                out[parts[1]] = parts[2]
        return out

    def _detect_installed_driver_pkg(self, pkgs: dict[str, str] | None = None) -> tuple[str | None, str | None, str | None]:
        pkgs = pkgs if pkgs is not None else self._get_installed_nvidia_packages()
        for name, ver in sorted(pkgs.items()):
            if re.match(r"^nvidia-driver-\d+(?:-server)?(?:-open)?$", name):
                return name, self._branch_from_pkg(name), ver
        for name, ver in sorted(pkgs.items()):
            m = re.match(r"^nvidia-utils-(\d+)$", name)
            if m:
                branch = m.group(1)
                if f"nvidia-kernel-source-{branch}-open" in pkgs or any(
                    k.startswith(f"linux-modules-nvidia-{branch}-open") for k in pkgs
                ):
                    branch = f"{branch}-open"
                return f"nvidia-driver-{branch}", branch, ver
        return None, None, None

    def _read_proc_version(self) -> tuple[str | None, str]:
        txt = read_text(PROC_NVIDIA_VERSION)
        if not txt:
            return None, ("loaded" if SYS_MODULE_NVIDIA.exists() else "not-loaded")
        mod_type = "open" if "Open Kernel Module" in txt else "proprietary"
        m = re.search(r"Kernel Module\s+(?:for\s+\S+\s+)?(\d+\.\d+(?:\.\d+)?)", txt)
        if not m:
            m = re.search(r"\s(\d+\.\d+(?:\.\d+)?)\s", txt)
        return (m.group(1) if m else None), mod_type

    def _read_live_params(self) -> dict[str, int]:
        txt = read_text(PROC_NVIDIA_PARAMS)
        out: dict[str, int] = {}
        if not txt:
            return out
        for line in txt.splitlines():
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            try:
                out[k.strip()] = int(v.strip(), 0)
            except ValueError:
                pass
        return out

    def _read_gpu_power_info(self) -> tuple[str | None, bool | None, str | None]:
        rtd3 = s0ix_str = None
        s0ix_sup: bool | None = None
        if not PROC_NVIDIA_GPUS.exists():
            return rtd3, s0ix_sup, s0ix_str
        for gpu_dir in sorted(PROC_NVIDIA_GPUS.iterdir()):
            ptxt = read_text(gpu_dir / "power")
            if not ptxt:
                continue
            in_s0ix = False
            for line in ptxt.splitlines():
                s = line.strip()
                if s.startswith("Runtime D3 status:"):
                    rtd3 = s.split(":", 1)[1].strip()
                elif s.startswith("S0ix Power Management:"):
                    in_s0ix = True
                elif in_s0ix and s.startswith("Platform Support:"):
                    s0ix_sup = "supported" in s.split(":", 1)[1].lower()
                elif in_s0ix and s.startswith("Status:"):
                    s0ix_str = s.split(":", 1)[1].strip()
                    in_s0ix = False
            break
        return rtd3, s0ix_sup, s0ix_str

    def _read_drm_params(self) -> dict[str, bool]:
        out: dict[str, bool] = {}
        for key in ("modeset", "fbdev", "color_pipeline", "vblank"):
            val = read_text(SYS_DRM_PARAMS / key)
            if val is not None:
                out[key] = val.strip().upper() in ("Y", "1", "TRUE")
        return out

    def _get_held_nvidia_packages(self) -> list[str]:
        try:
            res = _run_cmd(["apt-mark", "showhold"])
        except (OSError, subprocess.SubprocessError):
            return []
        return sorted(
            line.strip()
            for line in res.stdout.splitlines()
            if "nvidia" in line.lower() and line.strip()
        )

    def _get_prime_mode(self) -> str | None:
        if not shutil.which("prime-select"):
            return None
        try:
            res = _run_cmd(["prime-select", "query"], timeout=5)
            if res.returncode == 0:
                return res.stdout.strip() or None
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    def _get_service_state(self, unit: str) -> tuple[bool | None, bool | None]:
        enabled: bool | None = None
        active: bool | None = None
        try:
            r1 = _run_cmd(["systemctl", "is-enabled", unit], timeout=5)
            out1 = r1.stdout.strip()
            if out1 in ("enabled", "static", "enabled-runtime"):
                enabled = True
            elif out1 in ("disabled", "masked"):
                enabled = False
            r2 = _run_cmd(["systemctl", "is-active", unit], timeout=5)
            out2 = r2.stdout.strip()
            if out2 == "active":
                active = True
            elif out2 in ("inactive", "failed", "dead"):
                active = False
        except (OSError, subprocess.SubprocessError):
            pass
        return enabled, active

    def _get_secure_boot_enabled(self) -> bool | None:
        with self._cache_lock:
            if self._sb_cache is not None:
                return self._sb_cache
        if not shutil.which("mokutil"):
            return None
        val: bool | None = None
        try:
            res = _run_cmd(["mokutil", "--sb-state"], timeout=5)
            txt = (res.stdout + " " + res.stderr).lower()
            if "secureboot enabled" in txt:
                val = True
            elif "secureboot disabled" in txt:
                val = False
        except (OSError, subprocess.SubprocessError):
            pass
        if val is not None:
            with self._cache_lock:
                self._sb_cache = val
        return val

    def requires_open_kernel(self) -> bool:
        """True on RTX 50-series / Blackwell GPUs that require -open kernel modules."""
        with self._cache_lock:
            if self._requires_open_cache is not None:
                return self._requires_open_cache
        found = False
        _ver, mod_type = self._read_proc_version()
        if mod_type == "open":
            found = True
        else:
            try:
                res = _run_cmd(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], timeout=5)
                if res.returncode == 0:
                    name = res.stdout.upper()
                    if "RTX 50" in name or "GB20" in name or "BLACKWELL" in name:
                        found = True
            except (OSError, subprocess.SubprocessError):
                pass
            if not found and shutil.which("lspci"):
                try:
                    res = _run_cmd(["lspci", "-d", "10de:"], timeout=5)
                    up = res.stdout.upper()
                    if "RTX 50" in up or "GB20" in up or "BLACKWELL" in up:
                        found = True
                except (OSError, subprocess.SubprocessError):
                    pass
        with self._cache_lock:
            self._requires_open_cache = found
        return found

    # --- Apt Policy & Branch Discovery (Ubuntu Official Repos Only) ---
    @staticmethod
    def _parse_apt_policy(output: str) -> dict[str, dict[str, Any]]:
        parsed: dict[str, dict[str, Any]] = {}
        cur_pkg: str | None = None
        in_table = False
        for raw in output.splitlines():
            if raw and not raw.startswith(" ") and raw.endswith(":"):
                cur_pkg = raw[:-1].strip()
                parsed[cur_pkg] = {"installed": None, "candidate": None, "versions": []}
                in_table = False
                continue
            if not cur_pkg:
                continue
            s = raw.strip()
            if s.startswith("Installed:"):
                v = s.split(":", 1)[1].strip()
                parsed[cur_pkg]["installed"] = None if v == "(none)" else v
            elif s.startswith("Candidate:"):
                v = s.split(":", 1)[1].strip()
                parsed[cur_pkg]["candidate"] = None if v == "(none)" else v
            elif s.startswith("Version table:"):
                in_table = True
            elif in_table:
                m = re.match(r"^(?:\*\*\*\s+)?([^\s]+)\s+\d+", s)
                if m:
                    ver = m.group(1)
                    if ver not in parsed[cur_pkg]["versions"]:
                        parsed[cur_pkg]["versions"].append(ver)
        return parsed

    def _discover_candidate_packages(self, include_server: bool = False) -> tuple[list[str], dict[str, str]]:
        """Return (sorted candidate metapackages, kmod_package map) from Ubuntu tools."""
        pkgs: set[str] = set()
        kmods: dict[str, str] = {}

        if shutil.which("ubuntu-drivers"):
            try:
                res = _run_cmd(["ubuntu-drivers", "list"], timeout=15)
                for line in res.stdout.splitlines():
                    line = line.strip()
                    if not line.startswith("nvidia-driver-"):
                        continue
                    pkg = line.split(",", 1)[0].strip()
                    m_km = re.search(r"provided by\s+([^\s)]+)", line)
                    if m_km:
                        kmods[pkg] = m_km.group(1)
                    pkgs.add(pkg)
            except (OSError, subprocess.SubprocessError):
                pass

        try:
            res = _run_cmd(["apt-cache", "search", "--names-only", "^nvidia-driver-[0-9]+"], timeout=15)
            for line in res.stdout.splitlines():
                name = line.split(" - ", 1)[0].strip()
                if re.match(r"^nvidia-driver-\d+(?:-server)?(?:-open)?$", name):
                    pkgs.add(name)
        except (OSError, subprocess.SubprocessError):
            pass

        filtered = []
        for p in pkgs:
            if not include_server and "-server" in p and not p.endswith("-open"):
                continue
            if not include_server and "-server" in p:
                continue
            filtered.append(p)
        return sorted(
            filtered,
            key=lambda p: (self._major_from_branch(self._branch_from_pkg(p)), p.endswith("-open"), p),
            reverse=True,
        ), kmods

    def list_branches(
        self,
        *,
        include_server: bool = False,
        include_incompatible: bool = False,
        force_refresh: bool = False,
    ) -> list[DriverBranch]:
        cache_key = (bool(include_server), bool(include_incompatible))
        if not force_refresh:
            with self._cache_lock:
                entry = self._branches_cache.get(cache_key)
                if entry and (time.monotonic() - entry[0]) < 180.0:
                    return list(entry[1])

        pkgs, kmod_map = self._discover_candidate_packages(include_server=include_server)
        installed_pkgs = self._get_installed_nvidia_packages()
        cur_pkg, _, _ = self._detect_installed_driver_pkg(installed_pkgs)
        if cur_pkg and cur_pkg not in pkgs:
            pkgs.insert(0, cur_pkg)

        if not pkgs:
            return []

        try:
            pol_res = _run_cmd(["apt-cache", "policy", *pkgs], timeout=15)
            policy = self._parse_apt_policy(pol_res.stdout)
        except (OSError, subprocess.SubprocessError):
            policy = {}

        need_open = self.requires_open_kernel()
        branches: list[DriverBranch] = []
        best_open_branch: str | None = None

        for pkg in pkgs:
            branch = self._branch_from_pkg(pkg)
            is_open = branch.endswith("-open")
            is_server = "-server" in branch
            pinfo = policy.get(pkg, {})
            cand = pinfo.get("candidate")
            inst_ver = pinfo.get("installed") or installed_pkgs.get(pkg)
            versions = list(pinfo.get("versions") or [])
            if not cand and not inst_ver:
                continue

            compatible = (not need_open) or is_open
            note = ""
            if not compatible:
                note = "Requires non-open module (unsupported on Blackwell / RTX 50-series)"
            elif not cand and inst_ver:
                note = "Local only (not in apt cache)"

            if compatible and not is_server and best_open_branch is None and cand:
                best_open_branch = branch

            branches.append(
                DriverBranch(
                    branch=branch,
                    package=pkg,
                    is_open=is_open,
                    is_server=is_server,
                    installed=(pkg == cur_pkg) or bool(pinfo.get("installed")),
                    installed_version=inst_ver,
                    candidate_version=cand,
                    available_versions=versions,
                    kmod_package=kmod_map.get(pkg),
                    recommended=False,
                    compatible=compatible,
                    note=note,
                )
            )

        for b in branches:
            if b.branch == best_open_branch:
                b.recommended = True
                break

        if not include_incompatible:
            branches = [
                b
                for b in branches
                if b.installed or (b.compatible and (not kmod_map or b.kmod_package))
            ]

        with self._cache_lock:
            self._branches_cache[cache_key] = (time.monotonic(), list(branches))
        return branches

    def _get_fast_pkg_policy(self, pkg: str | None) -> str | None:
        if not pkg:
            return None
        try:
            pol_res = _run_cmd(["apt-cache", "policy", pkg], timeout=5)
            return self._parse_apt_policy(pol_res.stdout).get(pkg, {}).get("candidate")
        except (OSError, subprocess.SubprocessError):
            return None

    @staticmethod
    def _apt_summary(pkg: str) -> str | None:
        try:
            res = _run_cmd(["apt-cache", "show", pkg], timeout=10)
            for line in res.stdout.splitlines():
                if line.startswith("Description"):
                    return line
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    # --- Status & Crash Detection ---
    def detect_kernel_crash_events(self, lines: int = 300) -> list[str]:
        """Scan kernel boot logs for fatal NVIDIA/SecureBoot errors."""
        text = ""
        if shutil.which("journalctl"):
            try:
                res = _run_cmd(["journalctl", "-k", "-b", "-n", str(lines), "--no-pager"], timeout=8)
                if res.returncode == 0:
                    text = res.stdout
            except (OSError, subprocess.SubprocessError):
                pass
        if not text and shutil.which("dmesg"):
            try:
                res = _run_cmd(["dmesg"], timeout=8)
                if res.returncode == 0:
                    text = "\n".join(res.stdout.splitlines()[-lines:])
            except (OSError, subprocess.SubprocessError):
                pass

        hits: list[str] = []
        seen: set[str] = set()
        for line in text.splitlines():
            for rx, label in _FATAL_KERNEL_PATTERNS:
                if rx.search(line):
                    entry = f"{label}: {line.strip()[:180]}"
                    if entry not in seen:
                        seen.add(entry)
                        hits.append(entry)
        return hits

    def get_status(self, *, fast: bool = False) -> NvidiaDriverStatus:
        now = time.monotonic()
        meta: dict[str, Any] | None = None
        with self._cache_lock:
            if self._meta_cache and (now - self._meta_cache[0]) < 15.0:
                meta = self._meta_cache[1]
            cached_branch_entry = self._branches_cache.get((False, False))
            cached_branches = (
                list(cached_branch_entry[1])
                if cached_branch_entry and (now - cached_branch_entry[0]) < 180.0
                else None
            )

        if meta is not None and (fast or cached_branches is not None):
            inst_pkg = meta["inst_pkg"]
            inst_branch = meta["inst_branch"]
            inst_ver = meta["inst_ver"]
            cand_ver = meta["cand_ver"]
            latest_branch = meta["latest_branch"]
            update_available = meta["update_available"]
            held_pkgs = meta["held_pkgs"]
            prime_mode = meta["prime_mode"]
            boost_en = meta["boost_en"]
            boost_act = meta["boost_act"]
            branches = cached_branches or []
        else:
            installed_pkgs = self._get_installed_nvidia_packages()
            inst_pkg, inst_branch, inst_ver = self._detect_installed_driver_pkg(installed_pkgs)
            if cached_branches is not None:
                branches = cached_branches
            elif fast:
                branches = []
            else:
                branches = self.list_branches(include_server=False, include_incompatible=False)

            cand_ver = None
            latest_branch = None
            for b in branches:
                if b.recommended and b.candidate_version:
                    latest_branch = b.branch
                if inst_pkg and b.package == inst_pkg:
                    cand_ver = b.candidate_version
            if fast and cand_ver is None and inst_pkg:
                cand_ver = self._get_fast_pkg_policy(inst_pkg)

            update_available = False
            if inst_ver and cand_ver and cand_ver != inst_ver:
                try:
                    cmp = _run_cmd(["dpkg", "--compare-versions", cand_ver, "gt", inst_ver], timeout=5)
                    update_available = cmp.returncode == 0
                except (OSError, subprocess.SubprocessError):
                    update_available = cand_ver != inst_ver
            elif latest_branch and inst_branch and latest_branch != inst_branch:
                if self._major_from_branch(latest_branch) > self._major_from_branch(inst_branch):
                    update_available = True

            held_pkgs = self._get_held_nvidia_packages()
            prime_mode = self._get_prime_mode()
            boost_en, boost_act = self._get_service_state("nvidia-powerd.service")
            with self._cache_lock:
                self._meta_cache = (
                    time.monotonic(),
                    {
                        "inst_pkg": inst_pkg,
                        "inst_branch": inst_branch,
                        "inst_ver": inst_ver,
                        "cand_ver": cand_ver,
                        "latest_branch": latest_branch,
                        "update_available": update_available,
                        "held_pkgs": held_pkgs,
                        "prime_mode": prime_mode,
                        "boost_en": boost_en,
                        "boost_act": boost_act,
                    },
                )

        loaded_ver, mod_type = self._read_proc_version()
        need_open = self.requires_open_kernel()
        bdf, rt_status = self.gpu.find_nvidia_pci_device()
        live_params = self._read_live_params()
        rtd3_str, s0ix_sup, s0ix_str = self._read_gpu_power_info()
        drm_params = self._read_drm_params()
        cfg_mp = self.get_modprobe_config()
        safe_mode = self.get_safe_mode_state()

        # Avoid waking an RTD3-suspended GPU just to query persistence/compute mode
        persistence = None if rt_status == "suspended" else self.gpu.get_persistence_mode()
        compute_mode = None if rt_status == "suspended" else self.gpu.get_compute_mode()

        history = self.get_history()
        rollback_target = None
        for entry in reversed(history):
            if entry.package and (entry.package != inst_pkg or entry.version != inst_ver):
                rollback_target = f"{entry.branch} ({entry.version})" if entry.version else entry.branch
                break
        if rollback_target is None and inst_branch:
            for b in branches:
                if b.compatible and b.branch != inst_branch and b.candidate_version:
                    rollback_target = f"{b.branch} ({b.candidate_version})"
                    break

        reboot_req = False
        if loaded_ver and inst_ver and not inst_ver.startswith(loaded_ver):
            reboot_req = True
        elif safe_mode.pending_verification is not None:
            reboot_req = True
        elif cfg_mp.dropin_exists:
            if cfg_mp.enable_s0ix is not None and bool(live_params.get("EnableS0ixPowerManagement", 0)) != cfg_mp.enable_s0ix:
                reboot_req = True
            if cfg_mp.enable_rebar is not None and bool(live_params.get("EnableResizableBar", 0)) != cfg_mp.enable_rebar:
                reboot_req = True
            if cfg_mp.dynamic_power_management is not None and live_params.get("DynamicPowerManagement") != cfg_mp.dynamic_power_management:
                reboot_req = True

        return NvidiaDriverStatus(
            installed_package=inst_pkg,
            installed_branch=inst_branch,
            installed_version=inst_ver,
            loaded_version=loaded_ver,
            module_type=mod_type,
            requires_open_kernel=need_open,
            secure_boot_enabled=self._get_secure_boot_enabled(),
            candidate_version=cand_ver,
            update_available=update_available,
            latest_branch=latest_branch,
            held_packages=held_pkgs,
            prime_mode=prime_mode,
            persistence_mode=persistence,
            dynamic_boost_enabled=boost_en,
            dynamic_boost_active=boost_act,
            compute_mode=compute_mode,
            rtd3_status=rtd3_str,
            s0ix_supported=s0ix_sup,
            s0ix_status=s0ix_str,
            pci_bus_id=bdf,
            pci_runtime_status=rt_status,
            live_params=live_params,
            drm_params=drm_params,
            configured_modprobe=cfg_mp,
            safe_mode=safe_mode,
            reboot_required=reboot_req,
            history_count=len(history),
            last_rollback_target=rollback_target,
        )

    # --- History & Snapshots ---
    def get_history(self) -> list[DriverHistoryEntry]:
        if not HISTORY_PATH.exists():
            return []
        try:
            raw = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            return [DriverHistoryEntry.from_dict(x) for x in raw.get("entries", [])]
        except (OSError, ValueError):
            return []

    def save_history(self, entries: list[DriverHistoryEntry]) -> None:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        trimmed = entries[-20:]
        HISTORY_PATH.write_text(
            json.dumps({"entries": [e.to_dict() for e in trimmed]}, indent=2) + "\n",
            encoding="utf-8",
        )

    def snapshot_current(self, action: str) -> DriverHistoryEntry:
        pkgs = self._get_installed_nvidia_packages()
        pkg, branch, ver = self._detect_installed_driver_pkg(pkgs)
        kver = os.uname().release
        kmod_pkg = None
        if branch:
            base_b = branch.replace("-open", "")
            for name in sorted(pkgs):
                if name.startswith(f"linux-modules-nvidia-{branch}") or name.startswith(f"linux-modules-nvidia-{base_b}"):
                    if kver in name or "hwe" in name:
                        kmod_pkg = name
                        break

        entries = self.get_history()
        next_id = (max((e.id for e in entries), default=0) + 1)
        entry = DriverHistoryEntry(
            id=next_id,
            timestamp=_now_iso(),
            action=action,
            branch=branch,
            package=pkg,
            version=ver,
            kernel=kver,
            prime_mode=self._get_prime_mode(),
            kmod_package=kmod_pkg,
            modprobe=self.get_modprobe_config().to_dict(),
            verified=True,
        )
        entries.append(entry)
        self.save_history(entries)
        return entry

    # --- Safe Mode State & Watchdog ---
    def get_safe_mode_state(self) -> SafeModeState:
        if not SAFE_MODE_STATE_PATH.exists():
            return SafeModeState()
        try:
            return SafeModeState.from_dict(
                json.loads(SAFE_MODE_STATE_PATH.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            return SafeModeState()

    def save_safe_mode_state(self, state: SafeModeState) -> None:
        SAFE_MODE_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        SAFE_MODE_STATE_PATH.write_text(
            json.dumps(state.to_dict(), indent=2) + "\n",
            encoding="utf-8",
        )

    def set_watchdog_enabled(self, enabled: bool) -> SafeModeState:
        _require_root("Changing crash recovery watchdog")
        state = self.get_safe_mode_state()
        state.watchdog_enabled = bool(enabled)
        self.save_safe_mode_state(state)
        self.invalidate_cache()
        return state

    @staticmethod
    def _write_safemode_blacklist() -> None:
        SAFEMODE_BLACKLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# Managed by LegionCtl Safe Driver Mode (automatic iGPU fallback).",
            "# Remove via: sudo legionctl nvidia safe-mode off",
        ]
        for mod in _SAFEMODE_MODULES:
            lines.append(f"blacklist {mod}")
            lines.append(f"install {mod} /bin/false")
        SAFEMODE_BLACKLIST_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")

    @staticmethod
    def _append_guard_log(msg: str) -> None:
        try:
            GUARD_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with GUARD_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write(f"[{_now_iso()}] {msg}\n")
        except OSError:
            pass

    def enable_safe_mode(
        self,
        reason: str,
        *,
        update_initramfs: bool = True,
        log_cb: LogCallback = None,
        progress_cb: ProgressCallback = None,
    ) -> SafeModeState:
        _require_root("Enabling NVIDIA Safe Driver Mode")
        _emit_progress(progress_cb, phase="Enabling Safe Mode (iGPU fallback)", percent=15.0, target_driver="amdgpu (iGPU)", detail=reason)
        state = self.get_safe_mode_state()
        cur_prime = self._get_prime_mode()
        if not state.safe_mode_active:
            if cur_prime and cur_prime != "intel":
                state.previous_prime_mode = cur_prime
            ext = find_ext_module()
            if ext and (ext / "gsync_status").exists():
                gs_txt = read_text(ext / "gsync_status")
                if gs_txt is not None:
                    try:
                        state.previous_gsync_status = int(gs_txt, 0)
                    except ValueError:
                        pass

        def _log(msg: str) -> None:
            self._append_guard_log(msg)
            if log_cb:
                log_cb(msg)

        _log(f"Engaging NVIDIA Safe Driver Mode (iGPU fallback): {reason}")
        self._write_safemode_blacklist()
        _emit_progress(progress_cb, phase="Blacklisting NVIDIA & switching PRIME", percent=35.0, current_item="prime-select intel")

        if shutil.which("prime-select"):
            res = _run_cmd(["prime-select", "intel"], timeout=20)
            _log(f"prime-select intel (rc={res.returncode})")

        ext = find_ext_module()
        if ext and (ext / "gsync_status").exists():
            gs_txt = read_text(ext / "gsync_status")
            if gs_txt and gs_txt.strip() == "1":
                try:
                    write_text(ext / "gsync_status", "0")
                    if (ext / "igpu_mode").exists():
                        write_text(ext / "igpu_mode", "0")
                    _log("Switched Legion WMI MUX from dGPU-only to hybrid/iGPU")
                except Exception as exc:
                    _log(f"Warning resetting WMI MUX: {exc}")

        # Skip live `modprobe -r` teardown mid-session: unloading NVIDIA/HDA kernel modules
        # while the session or PCIe device is active can leave the dGPU PCIe root port in a
        # partial state and wedge final ACPI/PCIe warm reboot. The modprobe blacklist and
        # `prime-select intel` cleanly take effect on the next boot.

        crashes = self.detect_kernel_crash_events(lines=120)
        state.safe_mode_active = True
        state.safe_mode_reason = reason
        state.activated_at = _now_iso()
        state.pending_verification = None
        if crashes:
            state.last_crash_events = crashes[-5:]
        self.save_safe_mode_state(state)

        if update_initramfs and shutil.which("update-initramfs"):
            _emit_progress(progress_cb, phase="Updating initramfs", percent=65.0, current_item="update-initramfs")
            _log("Updating initramfs to persist iGPU-only blacklist across early boot...")
            _stream_apt_cmd(
                ["update-initramfs", "-u", "-k", os.uname().release],
                log_cb=log_cb,
                progress_cb=progress_cb,
                stage_start=65.0,
                stage_end=98.0,
                timeout=300,
            )
        self.invalidate_cache()
        _emit_progress(progress_cb, phase="Safe Driver Mode enabled (iGPU fallback)", percent=100.0)
        return state

    def disable_safe_mode(
        self,
        *,
        restore_prime: str | None = None,
        update_initramfs: bool = True,
        log_cb: LogCallback = None,
        progress_cb: ProgressCallback = None,
    ) -> SafeModeState:
        _require_root("Disabling NVIDIA Safe Driver Mode")
        _emit_progress(progress_cb, phase="Restoring NVIDIA driver mode", percent=15.0)
        state = self.get_safe_mode_state()
        if SAFEMODE_BLACKLIST_PATH.exists():
            SAFEMODE_BLACKLIST_PATH.unlink()
            if log_cb:
                log_cb(f"Removed {SAFEMODE_BLACKLIST_PATH}")

        target_prime = restore_prime or state.previous_prime_mode or "on-demand"
        if target_prime not in ("on-demand", "nvidia", "intel"):
            target_prime = "on-demand"
        _emit_progress(progress_cb, phase=f"Restoring PRIME profile ({target_prime})", percent=40.0, target_driver=target_prime)
        if shutil.which("prime-select"):
            res = _run_cmd(["prime-select", target_prime], timeout=20)
            if log_cb:
                log_cb(f"Restored PRIME profile to '{target_prime}' (rc={res.returncode})")

        state.safe_mode_active = False
        state.safe_mode_reason = None
        state.activated_at = None
        state.pending_verification = (
            {"action": "safe_mode_off", "armed_at": _now_iso()}
            if target_prime != "intel"
            else None
        )
        self.save_safe_mode_state(state)

        if update_initramfs and shutil.which("update-initramfs"):
            _emit_progress(progress_cb, phase="Updating initramfs", percent=65.0, current_item="update-initramfs")
            if log_cb:
                log_cb("Updating initramfs...")
            _stream_apt_cmd(
                ["update-initramfs", "-u", "-k", os.uname().release],
                log_cb=log_cb,
                progress_cb=progress_cb,
                stage_start=65.0,
                stage_end=98.0,
                timeout=300,
            )
        self.invalidate_cache()
        _emit_progress(progress_cb, phase="Normal NVIDIA mode restored", percent=100.0)
        return state

    def run_boot_guard(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Pre-display-manager boot check: engage Safe Driver Mode if NVIDIA failed to init."""
        if not dry_run:
            _require_root("Running NVIDIA boot guard check")

        state = self.get_safe_mode_state()
        if state.safe_mode_active:
            if not dry_run:
                self._write_safemode_blacklist()
            return {"status": "safe_mode_active", "reason": state.safe_mode_reason}

        prime = self._get_prime_mode()
        if prime == "intel":
            return {"status": "skipped", "reason": "PRIME profile is already intel"}

        if not state.watchdog_enabled and state.pending_verification is None:
            return {"status": "skipped", "reason": "Crash recovery watchdog disabled"}

        bdf, rt_status = self.gpu.find_nvidia_pci_device()
        if bdf is None:
            return {"status": "skipped", "reason": "No NVIDIA PCI device visible"}

        inst_pkg, _, _ = self._detect_installed_driver_pkg()
        if inst_pkg is None:
            return {"status": "skipped", "reason": "No NVIDIA driver package installed"}

        mod_loaded = SYS_MODULE_NVIDIA.exists() and PROC_NVIDIA_VERSION.exists()
        crashes = self.detect_kernel_crash_events(lines=250)
        failure_reason: str | None = None

        if not mod_loaded:
            if crashes:
                failure_reason = crashes[-1]
            else:
                failure_reason = "NVIDIA kernel module did not initialize during boot"
        elif rt_status != "suspended":
            # Probe NVML/nvidia-smi quickly to catch RmInitAdapter / NVML init hangs
            if shutil.which("nvidia-smi"):
                try:
                    res = _run_cmd(["nvidia-smi", "-L"], timeout=5)
                    if res.returncode != 0:
                        failure_reason = f"nvidia-smi failed at boot: {(res.stderr or res.stdout).strip()[:160]}"
                except subprocess.TimeoutExpired:
                    failure_reason = "nvidia-smi hung during boot probe"
            if failure_reason is None and crashes:
                failure_reason = crashes[-1]

        if failure_reason:
            if dry_run:
                return {"status": "would_engage_safe_mode", "reason": failure_reason, "crashes": crashes}
            state.last_crash_events = crashes[-5:]
            self.save_safe_mode_state(state)
            self.enable_safe_mode(failure_reason, update_initramfs=False)
            return {"status": "engaged_safe_mode", "reason": failure_reason, "crashes": crashes}

        # Healthy boot
        verified_pending = False
        if state.pending_verification is not None:
            pending_pkg = state.pending_verification.get("target_package")
            entries = self.get_history()
            for entry in reversed(entries):
                if pending_pkg and entry.package == pending_pkg and not entry.verified:
                    entry.verified = True
                    verified_pending = True
                    break
            if verified_pending:
                self.save_history(entries)
            state.pending_verification = None
            self.save_safe_mode_state(state)

        return {"status": "healthy", "verified_pending": verified_pending, "crashes": []}

    # --- Ubuntu APT Install / Update / Rollback ---
    def install_or_update(
        self,
        target_branch: str | None = None,
        *,
        latest: bool = False,
        target_version: str | None = None,
        hold_after: bool = False,
        force_proprietary: bool = False,
        log_cb: LogCallback = None,
        progress_cb: ProgressCallback = None,
    ) -> dict[str, Any]:
        """Install or update an NVIDIA driver strictly from Ubuntu's official repos."""
        _require_root("Installing or updating NVIDIA drivers")
        if not shutil.which("apt-get"):
            raise HardwareUnsupportedError("apt-get not found on this system")

        env = {"DEBIAN_FRONTEND": "noninteractive"}
        _emit_progress(progress_cb, phase="Refreshing APT package lists", percent=2.0, detail="apt-get update")
        if log_cb:
            log_cb("Refreshing Ubuntu APT package lists...")
        rc, _ = _stream_cmd(["apt-get", "update"], log_cb=log_cb, env=env, timeout=180)
        if rc != 0:
            raise RuntimeError("apt-get update failed; check internet connectivity or apt sources.")

        _emit_progress(progress_cb, phase="Resolving Ubuntu driver branches", percent=6.0)
        installed_pkgs = self._get_installed_nvidia_packages()
        cur_pkg, cur_branch, cur_ver = self._detect_installed_driver_pkg(installed_pkgs)
        installed_label = f"{cur_branch} ({cur_ver})" if cur_branch and cur_ver else (cur_pkg or "none")

        branches = self.list_branches(include_server=True, include_incompatible=True, force_refresh=True)
        need_open = self.requires_open_kernel()

        if target_branch:
            target_pkg = self._normalize_pkg(target_branch)
            resolved_branch = self._branch_from_pkg(target_pkg)
        elif latest:
            rec = next((b for b in branches if b.recommended), None)
            if not rec:
                raise HardwareUnsupportedError("No recommended Ubuntu NVIDIA driver branch found.")
            target_pkg = rec.package
            resolved_branch = rec.branch
        else:
            if not cur_pkg:
                rec = next((b for b in branches if b.recommended), None)
                if not rec:
                    raise HardwareUnsupportedError("No installed NVIDIA driver or recommended Ubuntu branch found.")
                target_pkg = rec.package
                resolved_branch = rec.branch
            else:
                target_pkg = cur_pkg
                resolved_branch = cur_branch or self._branch_from_pkg(cur_pkg)

        is_open = resolved_branch.endswith("-open")
        if need_open and not is_open and not force_proprietary:
            raise HardwarePolicyError(
                f"Blocked non-open package '{target_pkg}': Blackwell / RTX 50-series GPUs require "
                f"an '-open' driver (e.g. nvidia-driver-{resolved_branch.split('-')[0]}-open). "
                "Pass --force-proprietary to override."
            )

        pol_res = _run_cmd(["apt-cache", "policy", target_pkg], timeout=10)
        policy = self._parse_apt_policy(pol_res.stdout).get(target_pkg, {})
        cand_ver = policy.get("candidate")
        avail_vers = policy.get("versions") or []
        if not cand_ver and not avail_vers:
            raise HardwareUnsupportedError(
                f"Package '{target_pkg}' is not available in Ubuntu's configured APT repositories."
            )

        if target_version and target_version not in avail_vers:
            raise HardwareUnsupportedError(
                f"Version '{target_version}' of '{target_pkg}' not found in APT policy ({avail_vers})."
            )

        target_label = f"{resolved_branch} ({target_version or cand_ver or 'latest'})"
        effective_ver = target_version or cand_ver
        loaded_ver, _ = self._read_proc_version()
        sm_now = self.get_safe_mode_state()
        needs_reboot = bool(
            (loaded_ver and cur_ver and not cur_ver.startswith(loaded_ver))
            or sm_now.pending_verification is not None
        )
        if cur_pkg == target_pkg and effective_ver and cur_ver == effective_ver and not sm_now.safe_mode_active:
            if hold_after:
                self.set_hold(True)
            msg = (
                f"{cur_pkg} ({cur_ver}) is already installed — system reboot required to apply it."
                if needs_reboot
                else f"{cur_pkg} ({cur_ver}) is already up to date."
            )
            if log_cb:
                log_cb(msg)
            _emit_progress(
                progress_cb,
                phase="Update already installed (reboot required)" if needs_reboot else "Already up to date",
                percent=100.0,
                installed_driver=installed_label,
                target_driver=target_label,
            )
            self.invalidate_cache()
            return {
                "package": cur_pkg,
                "branch": cur_branch or resolved_branch,
                "version": cur_ver,
                "previous_package": cur_pkg,
                "previous_version": cur_ver,
                "already_up_to_date": True,
                "reboot_required": needs_reboot,
                "held": hold_after or bool(self._get_held_nvidia_packages()),
            }

        _emit_progress(
            progress_cb,
            phase="Simulating dependencies",
            percent=10.0,
            installed_driver=installed_label,
            target_driver=target_label,
            current_item=target_pkg,
        )

        install_spec = f"{target_pkg}={target_version}" if target_version else target_pkg
        cmd_install = ["apt-get", "install", "-y"]
        if target_version or (cur_pkg and target_pkg != cur_pkg and self._major_from_branch(resolved_branch) < self._major_from_branch(cur_branch or "")):
            cmd_install.append("--allow-downgrades")
        cmd_install.append(install_spec)

        for b in branches:
            if b.package == target_pkg and b.kmod_package and not target_version:
                cmd_install.append(b.kmod_package)
                break

        # Dry-run first to guarantee clean resolution before touching working driver
        if log_cb:
            log_cb(f"Running APT dependency simulation for {install_spec}...")
        dry_rc, dry_out = _stream_cmd([*cmd_install, "-s"], log_cb=None, env=env, timeout=120)
        if dry_rc != 0:
            raise RuntimeError(f"APT dry-run failed for {install_spec}:\n{dry_out}")

        _emit_progress(progress_cb, phase="Saving rollback snapshot", percent=13.0)
        snap = self.snapshot_current(action=f"pre-install:{resolved_branch}")
        if log_cb:
            log_cb(f"Saved rollback snapshot #{snap.id}: {snap.package} ({snap.version})")

        held = self._get_held_nvidia_packages()
        if held:
            if log_cb:
                log_cb(f"Temporarily unholding {len(held)} NVIDIA package(s)...")
            _run_cmd(["apt-mark", "unhold", *held], timeout=15)

        sm_state = self.get_safe_mode_state()
        if sm_state.safe_mode_active and SAFEMODE_BLACKLIST_PATH.exists():
            SAFEMODE_BLACKLIST_PATH.unlink()
            sm_state.safe_mode_active = False
            sm_state.safe_mode_reason = None
            if sm_state.previous_prime_mode in ("on-demand", "nvidia"):
                _run_cmd(["prime-select", sm_state.previous_prime_mode], timeout=20)
        sm_state.pending_verification = {
            "target_package": target_pkg,
            "target_branch": resolved_branch,
            "previous_package": cur_pkg,
            "previous_version": cur_ver,
            "armed_at": _now_iso(),
        }
        self.save_safe_mode_state(sm_state)

        if cur_pkg and cur_pkg != target_pkg:
            cmd_install.append(f"{cur_pkg}-")

        _emit_progress(progress_cb, phase="Starting APT download & install", percent=15.0)
        if log_cb:
            log_cb(f"Executing: {' '.join(cmd_install)}")
        rc, out = _stream_apt_cmd(
            cmd_install,
            log_cb=log_cb,
            progress_cb=progress_cb,
            stage_start=15.0,
            stage_end=88.0,
            env=env,
            timeout=900,
        )
        if rc != 0:
            raise RuntimeError(f"APT install failed (exit {rc}). See {NVIDIA_LOG_PATH} for details.")

        if shutil.which("update-initramfs") and "update-initramfs" not in out:
            _emit_progress(progress_cb, phase="Updating initramfs", percent=90.0, current_item="update-initramfs")
            if log_cb:
                log_cb("Refreshing initramfs...")
            _stream_apt_cmd(
                ["update-initramfs", "-u", "-k", os.uname().release],
                log_cb=log_cb,
                progress_cb=progress_cb,
                stage_start=90.0,
                stage_end=98.0,
                timeout=300,
            )

        new_pkgs = self._get_installed_nvidia_packages()
        new_pkg, new_branch, new_ver = self._detect_installed_driver_pkg(new_pkgs)

        entries = self.get_history()
        entries.append(
            DriverHistoryEntry(
                id=(max((e.id for e in entries), default=0) + 1),
                timestamp=_now_iso(),
                action=f"installed:{new_branch or resolved_branch}",
                branch=new_branch or resolved_branch,
                package=new_pkg or target_pkg,
                version=new_ver,
                kernel=os.uname().release,
                prime_mode=self._get_prime_mode(),
                modprobe=self.get_modprobe_config().to_dict(),
                verified=False,
            )
        )
        self.save_history(entries)

        if hold_after:
            self.set_hold(True)

        self.invalidate_cache()
        _emit_progress(
            progress_cb,
            phase="Completed (reboot required)",
            percent=100.0,
            installed_driver=f"{new_branch or resolved_branch} ({new_ver or cand_ver})",
            target_driver=target_label,
        )

        return {
            "package": new_pkg or target_pkg,
            "branch": new_branch or resolved_branch,
            "version": new_ver or cand_ver,
            "previous_package": cur_pkg,
            "previous_version": cur_ver,
            "reboot_required": True,
            "held": hold_after,
        }

    def rollback(
        self,
        target: str | None = None,
        *,
        hold: bool = False,
        restore_settings: bool = False,
        log_cb: LogCallback = None,
        progress_cb: ProgressCallback = None,
    ) -> dict[str, Any]:
        _require_root("Rolling back NVIDIA driver")
        _emit_progress(progress_cb, phase="Selecting rollback snapshot", percent=1.0)
        entries = self.get_history()
        installed_pkgs = self._get_installed_nvidia_packages()
        cur_pkg, cur_branch, cur_ver = self._detect_installed_driver_pkg(installed_pkgs)

        chosen_entry: DriverHistoryEntry | None = None
        target_branch: str | None = None
        target_version: str | None = None

        if target is not None and target.isdigit():
            tid = int(target)
            chosen_entry = next((e for e in entries if e.id == tid), None)
            if chosen_entry is None:
                raise ValueError(f"Snapshot #{tid} not found in NVIDIA driver history.")
        elif target is not None:
            target_branch = self._branch_from_pkg(self._normalize_pkg(target))
        else:
            for e in reversed(entries):
                if e.package and (e.package != cur_pkg or (e.version and e.version != cur_ver)):
                    chosen_entry = e
                    break

        if chosen_entry is not None:
            target_branch = chosen_entry.branch
            if chosen_entry.package:
                pol = self._parse_apt_policy(
                    _run_cmd(["apt-cache", "policy", chosen_entry.package], timeout=10).stdout
                ).get(chosen_entry.package, {})
                if chosen_entry.version and chosen_entry.version in (pol.get("versions") or []):
                    target_version = chosen_entry.version

        if not target_branch:
            branches = [
                b for b in self.list_branches(include_server=False, include_incompatible=False)
                if b.compatible and b.candidate_version and b.branch != cur_branch
            ]
            if not branches:
                raise HardwareUnsupportedError(
                    "No earlier rollback snapshot or alternative Ubuntu -open branch available."
                )
            target_branch = branches[0].branch

        res = self.install_or_update(
            target_branch=target_branch,
            target_version=target_version,
            hold_after=hold,
            log_cb=log_cb,
            progress_cb=progress_cb,
        )

        if restore_settings and chosen_entry is not None:
            _emit_progress(progress_cb, phase="Restoring snapshot PRIME/modprobe settings", percent=99.0)
            if chosen_entry.prime_mode in ("on-demand", "nvidia", "intel"):
                try:
                    self.set_prime_mode(chosen_entry.prime_mode)
                except Exception as exc:
                    if log_cb:
                        log_cb(f"Warning restoring PRIME mode: {exc}")
            mp = chosen_entry.modprobe or {}
            if mp:
                self.update_modprobe_config(
                    dynamic_power_management=mp.get("dynamic_power_management"),
                    dynamic_power_vram_threshold=mp.get("dynamic_power_vram_threshold"),
                    enable_s0ix=mp.get("enable_s0ix"),
                    preserve_vram=mp.get("preserve_vram"),
                    enable_rebar=mp.get("enable_rebar"),
                    drm_modeset=mp.get("drm_modeset"),
                    drm_fbdev=mp.get("drm_fbdev"),
                    update_initramfs=False,
                )
        self.invalidate_cache()
        return res

    # --- Hold, Runtime Service & Modprobe Settings ---
    def set_hold(self, held: bool) -> list[str]:
        _require_root("Pinning/unpinning NVIDIA packages")
        pkgs = sorted(self._get_installed_nvidia_packages().keys())
        core_pkgs = [
            p for p in pkgs
            if p.startswith(("nvidia-driver-", "nvidia-utils-", "nvidia-kernel-common-", "nvidia-kernel-source-", "linux-modules-nvidia-"))
        ] or pkgs
        if not core_pkgs:
            raise HardwareUnsupportedError("No installed NVIDIA packages found to hold.")
        action = "hold" if held else "unhold"
        res = _run_cmd(["apt-mark", action, *core_pkgs], timeout=20)
        if res.returncode != 0:
            raise RuntimeError(f"apt-mark {action} failed: {res.stderr.strip()}")
        self.invalidate_cache()
        return core_pkgs if held else []

    def set_dynamic_boost(self, enabled: bool) -> bool:
        _require_root("Toggling nvidia-powerd Dynamic Boost")
        op = "enable" if enabled else "disable"
        res1 = _run_cmd(["systemctl", op, "--now", "nvidia-powerd.service"], timeout=20)
        if res1.returncode != 0:
            raise RuntimeError(f"systemctl {op} nvidia-powerd failed: {res1.stderr.strip()}")
        self.invalidate_cache()
        return enabled

    def set_prime_mode(self, mode: str) -> str:
        _require_root("Switching NVIDIA PRIME profile")
        m = mode.strip().lower()
        if m not in ("on-demand", "nvidia", "intel"):
            raise ValueError(f"Invalid PRIME profile '{mode}'. Valid: on-demand, nvidia, intel")
        if not shutil.which("prime-select"):
            raise HardwareUnsupportedError("prime-select is not installed on this system")
        res = _run_cmd(["prime-select", m], timeout=20)
        if res.returncode != 0:
            raise RuntimeError(f"prime-select {m} failed: {(res.stderr or res.stdout).strip()}")
        self.invalidate_cache()
        return m

    def get_modprobe_config(self) -> NvidiaModprobeConfig:
        cfg = NvidiaModprobeConfig(dropin_exists=MODPROBE_DROPIN_PATH.exists())
        if not cfg.dropin_exists:
            return cfg
        txt = read_text(MODPROBE_DROPIN_PATH) or ""
        for line in txt.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            m_nv = re.match(r"^options\s+nvidia\s+(.+)$", s)
            if m_nv:
                for tok in m_nv.group(1).split():
                    if "=" not in tok:
                        continue
                    k, v = tok.split("=", 1)
                    if k == "NVreg_DynamicPowerManagement":
                        cfg.dynamic_power_management = int(v, 0)
                    elif k == "NVreg_DynamicPowerManagementVideoMemoryThreshold":
                        cfg.dynamic_power_vram_threshold = int(v, 0)
                    elif k == "NVreg_EnableS0ixPowerManagement":
                        cfg.enable_s0ix = bool(int(v, 0))
                    elif k == "NVreg_PreserveVideoMemoryAllocations":
                        cfg.preserve_vram = bool(int(v, 0))
                    elif k == "NVreg_EnableResizableBar":
                        cfg.enable_rebar = bool(int(v, 0))
            m_drm = re.match(r"^options\s+nvidia_drm\s+(.+)$", s)
            if m_drm:
                for tok in m_drm.group(1).split():
                    if "=" not in tok:
                        continue
                    k, v = tok.split("=", 1)
                    if k == "modeset":
                        cfg.drm_modeset = bool(int(v, 0))
                    elif k == "fbdev":
                        cfg.drm_fbdev = bool(int(v, 0))
        return cfg

    def update_modprobe_config(
        self,
        *,
        dynamic_power_management: int | str | None = None,
        dynamic_power_vram_threshold: int | None = None,
        enable_s0ix: bool | None = None,
        preserve_vram: bool | None = None,
        enable_rebar: bool | None = None,
        drm_modeset: bool | None = None,
        drm_fbdev: bool | None = None,
        update_initramfs: bool = True,
        log_cb: LogCallback = None,
        progress_cb: ProgressCallback = None,
    ) -> dict[str, Any]:
        _require_root("Updating NVIDIA kernel module options")
        _emit_progress(progress_cb, phase="Writing kernel module options", percent=20.0, current_item=MODPROBE_DROPIN_PATH.name)
        cfg = self.get_modprobe_config()

        if dynamic_power_management is not None:
            if isinstance(dynamic_power_management, str):
                key = dynamic_power_management.strip().lower()
                if key not in _RTD3_MODES:
                    raise ValueError(f"Unknown RTD3 mode '{dynamic_power_management}'. Valid: off, coarse, fine, s0ix")
                cfg.dynamic_power_management = _RTD3_MODES[key]
            else:
                val = int(dynamic_power_management)
                if val not in (0, 1, 2, 3):
                    raise ValueError(f"RTD3 mode value {val} out of range [0..3]")
                cfg.dynamic_power_management = val

        if dynamic_power_vram_threshold is not None:
            thr = int(dynamic_power_vram_threshold)
            if thr < 0 or thr > 4096:
                raise ValueError(f"VRAM threshold {thr} MB out of range [0..4096]")
            cfg.dynamic_power_vram_threshold = thr

        if enable_s0ix is not None:
            cfg.enable_s0ix = bool(enable_s0ix)
        if preserve_vram is not None:
            cfg.preserve_vram = bool(preserve_vram)
            op = "enable" if cfg.preserve_vram else "disable"
            for svc in ("nvidia-suspend.service", "nvidia-resume.service", "nvidia-hibernate.service"):
                _run_cmd(["systemctl", op, svc], timeout=10)
        if enable_rebar is not None:
            cfg.enable_rebar = bool(enable_rebar)
        if drm_modeset is not None:
            cfg.drm_modeset = bool(drm_modeset)
        if drm_fbdev is not None:
            cfg.drm_fbdev = bool(drm_fbdev)

        nv_opts: list[str] = []
        if cfg.dynamic_power_management is not None:
            nv_opts.append(f"NVreg_DynamicPowerManagement={cfg.dynamic_power_management}")
        if cfg.dynamic_power_vram_threshold is not None:
            nv_opts.append(f"NVreg_DynamicPowerManagementVideoMemoryThreshold={cfg.dynamic_power_vram_threshold}")
        if cfg.enable_s0ix is not None:
            nv_opts.append(f"NVreg_EnableS0ixPowerManagement={1 if cfg.enable_s0ix else 0}")
        if cfg.preserve_vram is not None:
            nv_opts.append(f"NVreg_PreserveVideoMemoryAllocations={1 if cfg.preserve_vram else 0}")
        if cfg.enable_rebar is not None:
            nv_opts.append(f"NVreg_EnableResizableBar={1 if cfg.enable_rebar else 0}")

        drm_opts: list[str] = []
        if cfg.drm_modeset is not None:
            drm_opts.append(f"modeset={1 if cfg.drm_modeset else 0}")
        if cfg.drm_fbdev is not None:
            drm_opts.append(f"fbdev={1 if cfg.drm_fbdev else 0}")

        lines = ["# Managed by LegionCtl (overrides /etc/modprobe.d/nvidia-graphics-drivers-kms.conf)"]
        if nv_opts:
            lines.append("options nvidia " + " ".join(nv_opts))
        if drm_opts:
            lines.append("options nvidia_drm " + " ".join(drm_opts))

        MODPROBE_DROPIN_PATH.parent.mkdir(parents=True, exist_ok=True)
        MODPROBE_DROPIN_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cfg.dropin_exists = True
        if log_cb:
            log_cb(f"Wrote {MODPROBE_DROPIN_PATH}")

        if update_initramfs and shutil.which("update-initramfs"):
            _emit_progress(progress_cb, phase="Updating initramfs", percent=45.0, current_item="update-initramfs")
            if log_cb:
                log_cb("Updating initramfs to apply kernel module settings...")
            _stream_apt_cmd(
                ["update-initramfs", "-u", "-k", os.uname().release],
                log_cb=log_cb,
                progress_cb=progress_cb,
                stage_start=45.0,
                stage_end=98.0,
                timeout=300,
            )

        self.invalidate_cache()
        _emit_progress(progress_cb, phase="Kernel module options saved (reboot required)", percent=100.0)
        out = cfg.to_dict()
        out["reboot_required"] = True
        return out

    def reset_modprobe_config(
        self,
        *,
        update_initramfs: bool = True,
        log_cb: LogCallback = None,
        progress_cb: ProgressCallback = None,
    ) -> dict[str, Any]:
        _require_root("Resetting NVIDIA kernel module options")
        _emit_progress(progress_cb, phase="Resetting kernel module options", percent=25.0)
        removed = False
        if MODPROBE_DROPIN_PATH.exists():
            MODPROBE_DROPIN_PATH.unlink()
            removed = True
            if log_cb:
                log_cb(f"Removed {MODPROBE_DROPIN_PATH}")
        for svc in ("nvidia-suspend.service", "nvidia-resume.service", "nvidia-hibernate.service"):
            _run_cmd(["systemctl", "enable", svc], timeout=10)
        if removed and update_initramfs and shutil.which("update-initramfs"):
            _emit_progress(progress_cb, phase="Updating initramfs", percent=50.0, current_item="update-initramfs")
            if log_cb:
                log_cb("Updating initramfs...")
            _stream_apt_cmd(
                ["update-initramfs", "-u", "-k", os.uname().release],
                log_cb=log_cb,
                progress_cb=progress_cb,
                stage_start=50.0,
                stage_end=98.0,
                timeout=300,
            )
        self.invalidate_cache()
        _emit_progress(progress_cb, phase="Reset to Ubuntu defaults (reboot required)", percent=100.0)
        return {"reset": True, "removed": removed, "reboot_required": removed}
