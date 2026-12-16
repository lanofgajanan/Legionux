"""Transparent client API for CLI, TUI, and future GUI frontends.

Routes privileged hardware writes and unified telemetry queries through the
legionctld Unix socket when available, and runs GNOME Wayland Display/HDR calls
directly in the active user session.
"""

from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from typing import Any, Callable

from legionctl.config import DEFAULT_SOCKET_PATH, load_config, save_config
from legionctl.core.display import DisplayController, DisplayStatus
from legionctl.core.gpu import GpuController, GpuProcess
from legionctl.core.nvidia_driver import (
    DriverBranch,
    DriverHistoryEntry,
    NvidiaDriverController,
    NvidiaDriverStatus,
    SafeModeState,
)
from legionctl.core.power_fan import PowerFanController, PowerFanStatus, PowerLimitAttr
from legionctl.core.sysfs import is_ac_online
from legionctl.core.system_ctrl import SystemController
from legionctl.core.telemetry import SystemSnapshot, collect_snapshot
from legionctl.errors import (
    DaemonConnectionError,
    HardwarePermissionError,
    HardwarePolicyError,
    HardwareUnsupportedError,
)


class LegionClient:
    def __init__(self, socket_path: str = DEFAULT_SOCKET_PATH) -> None:
        self.socket_path = Path(socket_path)
        self._pf: PowerFanController | None = None
        self._gpu: GpuController | None = None
        self._disp: DisplayController | None = None
        self._sys: SystemController | None = None
        self._nvidia: NvidiaDriverController | None = None

    @property
    def pf(self) -> PowerFanController:
        if self._pf is None:
            self._pf = PowerFanController()
        return self._pf

    @property
    def gpu(self) -> GpuController:
        if self._gpu is None:
            self._gpu = GpuController()
        return self._gpu

    @property
    def disp(self) -> DisplayController:
        if self._disp is None:
            self._disp = DisplayController()
        return self._disp

    @property
    def sys(self) -> SystemController:
        if self._sys is None:
            self._sys = SystemController()
        return self._sys

    @property
    def nvidia(self) -> NvidiaDriverController:
        if self._nvidia is None:
            self._nvidia = NvidiaDriverController(gpu=self.gpu)
        return self._nvidia

    def daemon_available(self) -> bool:
        if not self.socket_path.exists():
            return False
        try:
            self._rpc("ping", {})
            return True
        except Exception:
            return False

    def _rpc(self, method: str, params: dict[str, Any], timeout: float = 5.0) -> Any:
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(timeout)
            try:
                s.connect(str(self.socket_path))
                payload = (json.dumps({"method": method, "params": params}) + "\n").encode("utf-8")
                s.sendall(payload)
                buf = b""
                while b"\n" not in buf:
                    chunk = s.recv(8192)
                    if not chunk:
                        break
                    buf += chunk
            finally:
                s.close()
            if not buf:
                raise DaemonConnectionError("Empty response from legionctld")
            resp = json.loads(buf.split(b"\n", 1)[0].decode("utf-8"))
        except DaemonConnectionError:
            raise
        except (OSError, ValueError) as exc:
            raise DaemonConnectionError(str(exc)) from exc

        if not resp.get("ok"):
            err_type = resp.get("error_type", "")
            msg = resp.get("error", "Unknown daemon error")
            if err_type == "HardwarePolicyError":
                raise HardwarePolicyError(msg)
            if err_type == "HardwarePermissionError":
                raise HardwarePermissionError(msg)
            if err_type == "HardwareUnsupportedError":
                raise HardwareUnsupportedError(msg)
            if err_type == "ValueError":
                raise ValueError(msg)
            raise RuntimeError(msg)
        return resp.get("result")

    def _call_priv(self, method: str, params: dict[str, Any], direct_fn) -> Any:
        if self.socket_path.exists():
            try:
                return self._rpc(method, params)
            except DaemonConnectionError:
                pass
            except ValueError as exc:
                if not str(exc).startswith("Unknown RPC method:"):
                    raise
        return direct_fn()

    # --- Telemetry & Read Facades ---
    def get_snapshot(self, include_display: bool = True) -> SystemSnapshot:
        if self.socket_path.exists():
            try:
                raw = self._rpc("get_status", {})
                snap = SystemSnapshot.from_dict(raw)
                if include_display:
                    snap.displays = self.disp.get_displays()
                    daemon_info = raw.get("daemon") or {}
                    daemon_od = daemon_info.get("overdrive")
                    daemon_od_sup = daemon_info.get("overdrive_supported")
                    for d in snap.displays:
                        if d.is_builtin:
                            if daemon_od_sup is not None:
                                d.overdrive_supported = bool(daemon_od_sup)
                            if daemon_od is not None and d.overdrive is None and d.overdrive_supported:
                                d.overdrive = bool(daemon_od)
                return snap
            except DaemonConnectionError:
                pass
        return collect_snapshot(include_display=include_display)

    def get_thermal_mode(self) -> tuple[str | None, str | None, list[str]]:
        return self.pf.get_thermal_mode()

    def get_fan_status(self) -> PowerFanStatus:
        return self.pf.get_status()

    def get_cpu_limits(self) -> dict[str, PowerLimitAttr]:
        return self.pf.get_cpu_limits()

    # --- Thermal & Fan ---
    def set_thermal_mode(self, mode: str) -> str:
        res = self._call_priv(
            "set_thermal_mode",
            {"mode": mode},
            lambda: {"mode": self.pf.set_thermal_mode(mode)},
        )
        return str(res["mode"])

    def set_fan_target(self, fan_index: int, rpm: int) -> None:
        self._call_priv(
            "set_fan_target",
            {"fan_index": fan_index, "rpm": rpm},
            lambda: self.pf.set_fan_target(fan_index, rpm, ensure_custom=True),
        )

    def set_fan_table(self, steps: list[int] | None, auto: bool = False) -> list[int] | None:
        if auto:
            self._call_priv("set_fan_table", {"auto": True}, lambda: self.pf.set_fans_auto())
            return None
        assert steps is not None
        res = self._call_priv(
            "set_fan_table",
            {"steps": [int(s) for s in steps]},
            lambda: {"steps": self.pf.set_fan_table_steps(steps, ensure_custom=True)},
        )
        return list(res.get("steps", steps))

    def set_fans_auto(self) -> None:
        self._call_priv("set_fans_auto", {}, lambda: self.pf.set_fans_auto())

    def set_fan_full_speed(self, enabled: bool) -> None:
        self._call_priv(
            "set_fan_full_speed",
            {"enabled": enabled},
            lambda: self.pf.set_fan_full_speed(enabled),
        )

    def update_fan_curve(
        self,
        enabled: bool | None = None,
        cpu_points: list[dict[str, int]] | None = None,
        gpu_points: list[dict[str, int]] | None = None,
        hysteresis_c: int | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if enabled is not None:
            params["enabled"] = enabled
        if cpu_points is not None:
            params["cpu_points"] = cpu_points
        if gpu_points is not None:
            params["gpu_points"] = gpu_points
        if hysteresis_c is not None:
            params["hysteresis_c"] = hysteresis_c

        def _direct() -> dict[str, Any]:
            if enabled is True and not is_ac_online():
                raise HardwarePolicyError(
                    "Custom fan curve requires AC power (Custom mode is disabled on battery)."
                )
            cfg = load_config()
            cfg.fan_curve.apply_patch(
                enabled=enabled,
                hysteresis_c=hysteresis_c,
                cpu_points=cpu_points,
                gpu_points=gpu_points,
            )
            save_config(cfg)
            return cfg.to_dict()["fan_curve"]

        return self._call_priv("set_fan_curve", params, _direct)

    def set_cpu_pl(self, attr: str, watts: int) -> int:
        res = self._call_priv(
            "set_cpu_pl",
            {"attr": attr, "watts": watts},
            lambda: {"watts": self.pf.set_cpu_power_limit(attr, watts)},
        )
        return int(res["watts"])

    def set_cpu_ext(self, attr: str, value: int) -> None:
        self._call_priv(
            "set_cpu_ext",
            {"attr": attr, "value": value},
            lambda: self.pf.set_ext_cpu_attr(attr, value),
        )

    # --- GPU ---
    def set_gpu_power(self, watts: int) -> int:
        res = self._call_priv(
            "set_gpu_power",
            {"watts": watts},
            lambda: {"watts": self.gpu.set_power_limit(watts)},
        )
        return int(res["watts"])

    def set_gpu_oc(self, core_mhz: int | None = None, mem_mhz: int | None = None) -> dict[str, Any]:
        return self._call_priv(
            "set_gpu_oc",
            {"core_mhz": core_mhz, "mem_mhz": mem_mhz},
            lambda: dict(zip(("core_mhz", "mem_mhz"), self.gpu.set_overclock(core_mhz, mem_mhz))),
        )

    def reset_gpu_oc(self) -> None:
        self._call_priv("reset_gpu_oc", {}, lambda: self.gpu.reset_overclock())

    def set_gpu_mode(self, mode: str) -> str:
        res = self._call_priv(
            "set_gpu_mode",
            {"mode": mode},
            lambda: {"mode": self.gpu.set_working_mode(mode)},
        )
        return str(res["mode"])

    def set_gpu_wmi(self, name: str, value: int) -> None:
        self._call_priv(
            "set_gpu_wmi",
            {"name": name, "value": value},
            lambda: self.gpu.set_wmi_limit(name, value),
        )

    # --- Display & HDR (Wayland session calls run directly without root!) ---
    def set_hdr(self, enabled: bool, connector: str | None = None) -> DisplayStatus:
        return self.disp.set_hdr(enabled, connector=connector)

    def toggle_hdr(self, connector: str | None = None) -> DisplayStatus:
        return self.disp.toggle_hdr(connector=connector)

    def set_refresh_rate(self, hz: float, connector: str | None = None) -> DisplayStatus:
        return self.disp.set_refresh_rate(hz, connector=connector)

    def set_vrr(self, enabled: bool, connector: str | None = None) -> DisplayStatus:
        return self.disp.set_vrr(enabled, connector=connector)

    def set_overdrive(self, enabled: bool) -> None:
        self._call_priv(
            "set_overdrive",
            {"enabled": enabled},
            lambda: self.disp.set_overdrive(enabled),
        )

    # --- Battery & System ---
    def set_battery_mode(self, mode: str) -> str:
        res = self._call_priv(
            "set_battery_mode",
            {"mode": mode},
            lambda: {"mode": self.sys.set_battery_mode(mode)},
        )
        return str(res["mode"])

    def set_vpc_toggle(self, attr: str, enabled: bool) -> None:
        self._call_priv(
            "set_vpc_toggle",
            {"attr": attr, "enabled": enabled},
            lambda: self.sys.set_vpc_toggle(attr, enabled),
        )

    def set_ext_toggle(self, attr: str, enabled: bool) -> None:
        self._call_priv(
            "set_ext_toggle",
            {"attr": attr, "enabled": enabled},
            lambda: self.sys.set_ext_toggle(attr, enabled),
        )

    def set_kbd_backlight(self, level: int) -> int:
        res = self._call_priv(
            "set_kbd_backlight",
            {"level": level},
            lambda: {"level": self.sys.set_kbd_backlight(level)},
        )
        return int(res["level"])

    # --- NVIDIA Driver Management, Settings & Safe Mode ---
    def get_nvidia_status(self, fast: bool = False) -> NvidiaDriverStatus:
        raw = self._call_priv(
            "nvidia_status",
            {"fast": fast},
            lambda: self.nvidia.get_status(fast=fast).to_dict(),
        )
        return NvidiaDriverStatus.from_dict(raw)

    def list_nvidia_branches(
        self, include_server: bool = False, include_incompatible: bool = False
    ) -> list[DriverBranch]:
        raw = self._call_priv(
            "nvidia_list",
            {"include_server": include_server, "include_incompatible": include_incompatible},
            lambda: {
                "branches": [
                    b.to_dict()
                    for b in self.nvidia.list_branches(
                        include_server=include_server,
                        include_incompatible=include_incompatible,
                    )
                ]
            },
        )
        return [DriverBranch.from_dict(b) for b in raw.get("branches", [])]

    def get_nvidia_history(self) -> list[DriverHistoryEntry]:
        raw = self._call_priv(
            "nvidia_history",
            {},
            lambda: {"entries": [e.to_dict() for e in self.nvidia.get_history()]},
        )
        return [DriverHistoryEntry.from_dict(e) for e in raw.get("entries", [])]

    def get_nvidia_processes(self) -> list[GpuProcess]:
        raw = self._call_priv(
            "nvidia_processes",
            {},
            lambda: {"processes": [p.to_dict() for p in self.gpu.get_processes()]},
        )
        return [
            GpuProcess(
                pid=int(p["pid"]),
                name=str(p["name"]),
                used_memory_mb=int(p["used_memory_mb"]),
                kind=str(p["kind"]),
            )
            for p in raw.get("processes", [])
        ]

    def set_nvidia_hold(self, held: bool) -> list[str]:
        res = self._call_priv(
            "nvidia_hold",
            {"held": held},
            lambda: {"held": held, "packages": self.nvidia.set_hold(held)},
        )
        return list(res.get("packages", []))

    def set_nvidia_persistence(self, enabled: bool) -> bool:
        res = self._call_priv(
            "nvidia_set_persistence",
            {"enabled": enabled},
            lambda: {"persistence_mode": self.gpu.set_persistence_mode(enabled)},
        )
        return bool(res.get("persistence_mode", enabled))

    def set_nvidia_boost(self, enabled: bool) -> bool:
        res = self._call_priv(
            "nvidia_set_boost",
            {"enabled": enabled},
            lambda: {"dynamic_boost": self.nvidia.set_dynamic_boost(enabled)},
        )
        return bool(res.get("dynamic_boost", enabled))

    def set_nvidia_compute_mode(self, mode: str) -> str:
        res = self._call_priv(
            "nvidia_set_compute_mode",
            {"mode": mode},
            lambda: {"compute_mode": self.gpu.set_compute_mode(mode)},
        )
        return str(res.get("compute_mode", mode))

    def set_nvidia_clocks(
        self,
        *,
        min_mhz: int | None = None,
        max_mhz: int | None = None,
        mem_min_mhz: int | None = None,
        mem_max_mhz: int | None = None,
        reset: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"reset": reset}
        if min_mhz is not None:
            params["min_mhz"] = min_mhz
        if max_mhz is not None:
            params["max_mhz"] = max_mhz
        if mem_min_mhz is not None:
            params["mem_min_mhz"] = mem_min_mhz
        if mem_max_mhz is not None:
            params["mem_max_mhz"] = mem_max_mhz

        def _direct() -> dict[str, Any]:
            out: dict[str, Any] = {}
            if reset:
                self.gpu.reset_locked_gpu_clocks()
                try:
                    self.gpu.reset_locked_mem_clocks()
                except Exception:
                    pass
                return {"reset": True}
            if min_mhz is not None or max_mhz is not None:
                assert max_mhz is not None
                out["gpu_clocks"] = list(self.gpu.set_locked_gpu_clocks(min_mhz or 0, max_mhz))
            if mem_min_mhz is not None or mem_max_mhz is not None:
                assert mem_max_mhz is not None
                out["mem_clocks"] = list(self.gpu.set_locked_mem_clocks(mem_min_mhz or 0, mem_max_mhz))
            return out

        return self._call_priv("nvidia_set_clocks", params, _direct)

    def set_nvidia_prime(self, mode: str) -> dict[str, Any]:
        return self._call_priv(
            "nvidia_set_prime",
            {"mode": mode},
            lambda: {"prime_mode": self.nvidia.set_prime_mode(mode), "reboot_required": True},
        )

    def set_nvidia_watchdog(self, enabled: bool) -> SafeModeState:
        res = self._call_priv(
            "nvidia_set_watchdog",
            {"enabled": enabled},
            lambda: self.nvidia.set_watchdog_enabled(enabled).to_dict(),
        )
        return SafeModeState.from_dict(res)

    def run_nvidia_boot_guard(self, *, dry_run: bool = False) -> dict[str, Any]:
        return self.nvidia.run_boot_guard(dry_run=dry_run)

    def get_nvidia_job_status(self, job_id: str | None = None, since: int = 0) -> dict[str, Any]:
        if self.socket_path.exists():
            try:
                return self._rpc("nvidia_job_status", {"job_id": job_id, "since": since})
            except DaemonConnectionError:
                pass
        return {"job_id": None, "state": "idle", "logs": [], "next_offset": 0}

    def run_nvidia_job(
        self,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        on_line: Callable[[str], None] | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        wait: bool = True,
    ) -> dict[str, Any]:
        p = dict(params or {})

        def _prog_cb(fields: dict[str, Any]) -> None:
            if on_progress:
                snap = dict(fields)
                snap.setdefault("action", action)
                snap.setdefault("state", "running")
                on_progress(snap)

        def _direct() -> Any:
            if action in ("update", "install"):
                res = self.nvidia.install_or_update(
                    target_branch=p.get("branch"),
                    latest=bool(p.get("latest", False)),
                    target_version=p.get("version"),
                    hold_after=bool(p.get("hold", False)),
                    force_proprietary=bool(p.get("force_proprietary", False)),
                    log_cb=on_line,
                    progress_cb=_prog_cb,
                )
            elif action == "rollback":
                res = self.nvidia.rollback(
                    target=p.get("target"),
                    hold=bool(p.get("hold", False)),
                    restore_settings=bool(p.get("restore_settings", False)),
                    log_cb=on_line,
                    progress_cb=_prog_cb,
                )
            elif action == "safe_mode_on":
                res = self.nvidia.enable_safe_mode(
                    str(p.get("reason") or "Manual Safe Driver Mode activation"),
                    update_initramfs=bool(p.get("update_initramfs", True)),
                    log_cb=on_line,
                    progress_cb=_prog_cb,
                ).to_dict()
            elif action == "safe_mode_off":
                res = self.nvidia.disable_safe_mode(
                    restore_prime=p.get("restore_prime"),
                    update_initramfs=bool(p.get("update_initramfs", True)),
                    log_cb=on_line,
                    progress_cb=_prog_cb,
                ).to_dict()
            elif action == "modprobe_update":
                res = self.nvidia.update_modprobe_config(
                    dynamic_power_management=p.get("dynamic_power_management"),
                    dynamic_power_vram_threshold=p.get("dynamic_power_vram_threshold"),
                    enable_s0ix=p.get("enable_s0ix"),
                    preserve_vram=p.get("preserve_vram"),
                    enable_rebar=p.get("enable_rebar"),
                    drm_modeset=p.get("drm_modeset"),
                    drm_fbdev=p.get("drm_fbdev"),
                    update_initramfs=bool(p.get("update_initramfs", True)),
                    log_cb=on_line,
                    progress_cb=_prog_cb,
                )
            elif action == "modprobe_reset":
                res = self.nvidia.reset_modprobe_config(
                    update_initramfs=bool(p.get("update_initramfs", True)),
                    log_cb=on_line,
                    progress_cb=_prog_cb,
                )
            else:
                raise ValueError(f"Unknown NVIDIA driver job action: {action}")
            return {"job_id": "direct", "action": action, "state": "ok", "percent": 100.0, "result": res}

        if not self.socket_path.exists():
            return _direct()
        try:
            started = self._rpc("nvidia_job_start", {"action": action, "params": p}, timeout=10.0)
        except DaemonConnectionError:
            return _direct()
        except ValueError as exc:
            if str(exc).startswith("Unknown RPC method:"):
                return _direct()
            raise

        if on_progress:
            on_progress(started)
        if not wait:
            return started

        job_id = started["job_id"]
        offset = 0
        while True:
            st = self._rpc("nvidia_job_status", {"job_id": job_id, "since": offset}, timeout=10.0)
            for line in st.get("logs") or []:
                if on_line:
                    on_line(line)
            if on_progress:
                on_progress(st)
            offset = int(st.get("next_offset", offset))
            if st["state"] == "ok":
                return st
            if st["state"] == "failed":
                err_type = st.get("error_type", "")
                msg = st.get("error", "NVIDIA driver job failed")
                if err_type == "HardwarePolicyError":
                    raise HardwarePolicyError(msg)
                if err_type == "HardwarePermissionError":
                    raise HardwarePermissionError(msg)
                if err_type == "HardwareUnsupportedError":
                    raise HardwareUnsupportedError(msg)
                if err_type == "ValueError":
                    raise ValueError(msg)
                raise RuntimeError(msg)
            time.sleep(0.25)
