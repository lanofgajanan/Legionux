"""Privileged Unix-socket JSON-RPC daemon (legionctld) + live custom fan curve loop."""

from __future__ import annotations

import grp
import json
import os
import signal
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from legionctl.config import (
    DEFAULT_SOCKET_PATH,
    LegionConfig,
    load_config,
    save_config,
)
from legionctl.core.display import DisplayController
from legionctl.core.fan_curve import FanCurveEngine
from legionctl.core.gpu import GpuController
from legionctl.core.nvidia_driver import NVIDIA_LOG_PATH, NvidiaDriverController
from legionctl.core.power_fan import (
    BATTERY_ALLOWED_MODES,
    PowerFanController,
)
from legionctl.core.sysfs import is_ac_online
from legionctl.core.system_ctrl import SystemController
from legionctl.core.telemetry import collect_snapshot
from legionctl.errors import HardwarePolicyError
from legionctl.installer import project_root, source_fingerprint


class LegionDaemon:
    def __init__(
        self,
        socket_path: str = DEFAULT_SOCKET_PATH,
        socket_group: str | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.socket_group = socket_group
        self.pf = PowerFanController()
        self.gpu = GpuController()
        self.disp = DisplayController()
        self.sys = SystemController()
        self.nvidia = NvidiaDriverController(gpu=self.gpu)

        self.cfg: LegionConfig = load_config()
        self.curve_engine = FanCurveEngine(self.cfg.fan_curve)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._last_curve_targets: dict[str, Any] = {}
        self._user_full_speed = False
        self._last_ac_online: bool | None = None
        self._last_gpu_health_check = 0.0
        self._gpu_crash_strikes = 0
        self._nvml_ever_healthy = False
        self._driver_job_lock = threading.Lock()
        self._driver_jobs: dict[str, dict[str, Any]] = {}
        self._active_driver_job_id: str | None = None
        self.fingerprint = source_fingerprint(project_root())

    def apply_boot_settings(self) -> None:
        with self._lock:
            ac_now = is_ac_online()
            if not ac_now:
                try:
                    cur_mode, _, _ = self.pf.get_thermal_mode()
                    if cur_mode not in BATTERY_ALLOWED_MODES:
                        self.pf.set_thermal_mode("balanced")
                except Exception as exc:
                    print(f"[legionctld] boot battery fallback warning: {exc}", flush=True)

            if self.cfg.apply_on_boot and self.cfg.boot_thermal_mode:
                try:
                    self.pf.set_thermal_mode(self.cfg.boot_thermal_mode)
                except Exception as exc:
                    print(f"[legionctld] boot thermal mode warning: {exc}", flush=True)

            if self.cfg.gpu_oc.enabled:
                if not ac_now:
                    print("[legionctld] skipping GPU OC boot settings on battery power.", flush=True)
                else:
                    try:
                        if self.cfg.gpu_oc.power_limit_w is not None:
                            self.gpu.set_power_limit(self.cfg.gpu_oc.power_limit_w)
                        self.gpu.set_overclock(
                            self.cfg.gpu_oc.core_offset_mhz,
                            self.cfg.gpu_oc.mem_offset_mhz,
                        )
                    except Exception as exc:
                        print(f"[legionctld] boot GPU OC warning: {exc}", flush=True)

    def _fan_curve_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = 2.0
            with self._lock:
                enabled = self.cfg.fan_curve.enabled
                interval = max(0.5, float(self.cfg.fan_curve.poll_interval_s))
                ac_now = is_ac_online()

                if self._last_ac_online is False and ac_now:
                    if not self._user_full_speed:
                        try:
                            self.pf.set_fan_full_speed(False)
                        except Exception as exc:
                            print(f"[legionctld] AC plug-in clear fullspeed warning: {exc}", flush=True)
                elif self._last_ac_online in (True, None) and not ac_now:
                    self._user_full_speed = False
                    try:
                        cur_mode, _, _ = self.pf.get_thermal_mode()
                        if cur_mode not in BATTERY_ALLOWED_MODES:
                            self.pf.set_thermal_mode("balanced")
                    except Exception as exc:
                        print(f"[legionctld] battery fallback warning: {exc}", flush=True)

                self._last_ac_online = ac_now

                if enabled and ac_now:
                    try:
                        cpu_t = self.pf.get_cpu_temp_c()
                        gpu_t = self.gpu.get_temp_c()
                        self._last_curve_targets = self.curve_engine.step(
                            self.pf, cpu_t, float(gpu_t) if gpu_t is not None else None
                        )
                    except Exception as exc:
                        print(f"[legionctld] fan curve step error: {exc}", flush=True)
            if time.monotonic() - self._last_gpu_health_check >= 15.0:
                self._last_gpu_health_check = time.monotonic()
                self._check_nvidia_watchdog()
            self._stop_event.wait(interval)

    def _check_nvidia_watchdog(self) -> None:
        try:
            sm_state = self.nvidia.get_safe_mode_state()
            if sm_state.safe_mode_active or not sm_state.watchdog_enabled:
                self._gpu_crash_strikes = 0
                return
            if sm_state.pending_verification is not None:
                # Awaiting reboot after driver install, rollback, or safe-mode off.
                self._gpu_crash_strikes = 0
                return
            if self.nvidia._get_prime_mode() == "intel":
                self._gpu_crash_strikes = 0
                return
            health = self.gpu.check_health()
            if health.ok:
                if health.module_loaded and health.runtime_power_status != "suspended":
                    self._nvml_ever_healthy = True
                self._gpu_crash_strikes = 0
                return
            crashes = self.nvidia.detect_kernel_crash_events(lines=80)
            if crashes:
                reason = crashes[-1]
                print(f"[legionctld] NVIDIA crash watchdog engaging Safe Mode: {reason}", flush=True)
                self.nvidia.enable_safe_mode(reason, update_initramfs=False)
                self._gpu_crash_strikes = 0
                return
            if self._nvml_ever_healthy and health.module_loaded:
                self._gpu_crash_strikes += 1
                if self._gpu_crash_strikes >= 3:
                    reason = health.reason
                    print(f"[legionctld] NVIDIA crash watchdog engaging Safe Mode: {reason}", flush=True)
                    self.nvidia.enable_safe_mode(reason, update_initramfs=False)
                    self._gpu_crash_strikes = 0
            else:
                self._gpu_crash_strikes = 0
        except Exception as exc:
            print(f"[legionctld] NVIDIA watchdog warning: {exc}", flush=True)

    def _start_driver_job(
        self,
        action: str,
        worker_fn: Callable[[Callable[[str], None], Callable[[dict[str, Any]], None]], Any],
        *,
        target_driver: str | None = None,
    ) -> dict[str, Any]:
        with self._driver_job_lock:
            if self._active_driver_job_id:
                active = self._driver_jobs.get(self._active_driver_job_id)
                if active and active["state"] == "running":
                    raise RuntimeError(
                        f"Another NVIDIA driver job ({active['action']}) is already running."
                    )
            _pkg, _br, _ver = self.nvidia._detect_installed_driver_pkg()
            installed_label = f"{_br} ({_ver})" if _br and _ver else (_pkg or "none")
            job_id = uuid.uuid4().hex[:12]
            job: dict[str, Any] = {
                "job_id": job_id,
                "action": action,
                "state": "running",
                "phase": "Starting job",
                "percent": 0.0,
                "current_item": None,
                "detail": None,
                "installed_driver": installed_label,
                "target_driver": target_driver,
                "download_done_bytes": 0,
                "download_total_bytes": 0,
                "download_text": None,
                "download_speed_text": None,
                "started_mono": time.monotonic(),
                "finished_mono": None,
                "logs": [],
                "result": None,
                "error": None,
                "error_type": None,
            }
            self._driver_jobs[job_id] = job
            self._active_driver_job_id = job_id

        def _append(line: str) -> None:
            with self._driver_job_lock:
                job["logs"].append(line)
            try:
                NVIDIA_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
                with NVIDIA_LOG_PATH.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

        def _progress(fields: dict[str, Any]) -> None:
            with self._driver_job_lock:
                for k in (
                    "phase",
                    "percent",
                    "current_item",
                    "detail",
                    "installed_driver",
                    "target_driver",
                    "download_done_bytes",
                    "download_total_bytes",
                    "download_text",
                    "download_speed_text",
                ):
                    if k in fields and fields[k] is not None:
                        job[k] = fields[k]

        def _runner() -> None:
            _append(f"=== NVIDIA driver job '{action}' ({job_id}) started ===")
            try:
                res = worker_fn(_append, _progress)
                with self._driver_job_lock:
                    job["result"] = res
                    job["state"] = "ok"
                    job["percent"] = 100.0
                    if not job.get("phase"):
                        job["phase"] = "Completed"
                    job["finished_mono"] = time.monotonic()
                _append(f"=== NVIDIA driver job '{action}' completed ===")
            except Exception as exc:
                _append(f"ERROR ({type(exc).__name__}): {exc}")
                with self._driver_job_lock:
                    job["error"] = str(exc)
                    job["error_type"] = type(exc).__name__
                    job["state"] = "failed"
                    job["phase"] = "Failed"
                    job["finished_mono"] = time.monotonic()
            finally:
                with self._driver_job_lock:
                    if self._active_driver_job_id == job_id:
                        self._active_driver_job_id = None

        threading.Thread(target=_runner, daemon=True).start()
        return self._get_driver_job_status(job_id=job_id, since=0, include_logs=False)

    def _get_driver_job_status(
        self,
        job_id: str | None = None,
        since: int = 0,
        *,
        include_logs: bool = True,
    ) -> dict[str, Any]:
        with self._driver_job_lock:
            jid = job_id or self._active_driver_job_id
            if jid is None and self._driver_jobs:
                jid = list(self._driver_jobs.keys())[-1]
            if not jid or jid not in self._driver_jobs:
                return {
                    "job_id": None,
                    "state": "idle",
                    "phase": "idle",
                    "percent": 0.0,
                    "logs": [],
                    "next_offset": 0,
                }
            job = self._driver_jobs[jid]
            logs = job["logs"]
            idx = max(0, min(len(logs), int(since)))
            end_mono = job["finished_mono"] or time.monotonic()
            elapsed = round(max(0.0, end_mono - job["started_mono"]), 1)
            return {
                "job_id": job["job_id"],
                "action": job["action"],
                "state": job["state"],
                "phase": job["phase"],
                "percent": job["percent"],
                "current_item": job["current_item"],
                "detail": job["detail"],
                "installed_driver": job["installed_driver"],
                "target_driver": job["target_driver"],
                "download_done_bytes": job["download_done_bytes"],
                "download_total_bytes": job["download_total_bytes"],
                "download_text": job["download_text"],
                "download_speed_text": job["download_speed_text"],
                "elapsed_s": elapsed,
                "logs": list(logs[idx:]) if include_logs else [],
                "next_offset": len(logs),
                "result": job["result"],
                "error": job["error"],
                "error_type": job["error_type"],
            }

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        with self._lock:
            if method == "ping":
                return {
                    "pong": True,
                    "pid": os.getpid(),
                    "euid": os.geteuid(),
                    "fingerprint": self.fingerprint,
                    "root": str(project_root()),
                }
            if method == "get_status":
                snap = collect_snapshot(include_display=False).to_dict()
                snap["daemon"] = {
                    "running": True,
                    "fan_curve_enabled": self.cfg.fan_curve.enabled,
                    "last_curve_targets": self._last_curve_targets,
                    "overdrive": self.disp.get_overdrive(),
                    "overdrive_supported": self.disp.is_overdrive_supported(),
                }
                return snap
            if method == "set_thermal_mode":
                mode = self.pf.set_thermal_mode(str(params["mode"]))
                self._user_full_speed = False
                if mode != "custom" and self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                return {"mode": mode}
            if method == "set_fan_target":
                if self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                fan_idx = int(params["fan_index"])
                rpm = int(params["rpm"])
                self.pf.set_fan_target(fan_idx, rpm, ensure_custom=True)
                self._user_full_speed = False
                return {"fan_index": fan_idx, "rpm": rpm}
            if method == "set_fan_table":
                if self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                self._user_full_speed = False
                if params.get("auto"):
                    self.pf.set_fans_auto()
                    return {"auto": True}
                steps = [int(s) for s in params["steps"]]
                applied = self.pf.set_fan_table_steps(steps, ensure_custom=True)
                return {"steps": applied}
            if method == "set_fans_auto":
                self.cfg.fan_curve.enabled = False
                save_config(self.cfg)
                self._user_full_speed = False
                self.pf.set_fans_auto()
                return {"auto": True}
            if method == "set_fan_full_speed":
                en = bool(params["enabled"])
                if en and self.cfg.fan_curve.enabled:
                    self.cfg.fan_curve.enabled = False
                    save_config(self.cfg)
                self.pf.set_fan_full_speed(en)
                self._user_full_speed = en
                return {"fan_full_speed": en}
            if method == "set_fan_curve":
                if params.get("enabled") is True and not is_ac_online():
                    raise HardwarePolicyError(
                        "Custom fan curve requires AC power (Custom mode is disabled on battery)."
                    )
                self.cfg.fan_curve.apply_patch(
                    enabled=params.get("enabled"),
                    hysteresis_c=params.get("hysteresis_c"),
                    poll_interval_s=params.get("poll_interval_s"),
                    cpu_points=params.get("cpu_points"),
                    gpu_points=params.get("gpu_points"),
                )
                self.curve_engine.reset()
                save_config(self.cfg)
                if self.cfg.fan_curve.enabled:
                    self._user_full_speed = False
                    if is_ac_online():
                        try:
                            cpu_t = self.pf.get_cpu_temp_c()
                            gpu_t = self.gpu.get_temp_c()
                            self._last_curve_targets = self.curve_engine.step(
                                self.pf, cpu_t, float(gpu_t) if gpu_t is not None else None
                            )
                        except Exception as exc:
                            print(f"[legionctld] immediate fan curve step error: {exc}", flush=True)
                else:
                    self._last_curve_targets = {}
                    try:
                        self.pf.set_fans_auto()
                    except Exception:
                        pass
                return self.cfg.to_dict()["fan_curve"]
            if method == "set_cpu_pl":
                w = self.pf.set_cpu_power_limit(str(params["attr"]), int(params["watts"]))
                return {"attr": params["attr"], "watts": w}
            if method == "set_cpu_ext":
                self.pf.set_ext_cpu_attr(str(params["attr"]), int(params["value"]))
                return {"attr": params["attr"], "value": int(params["value"])}
            if method == "set_gpu_power":
                w = self.gpu.set_power_limit(int(params["watts"]))
                self.cfg.gpu_oc.power_limit_w = w
                save_config(self.cfg)
                return {"watts": w}
            if method == "set_gpu_oc":
                core = params.get("core_mhz")
                mem = params.get("mem_mhz")
                c_out, m_out = self.gpu.set_overclock(
                    int(core) if core is not None else None,
                    int(mem) if mem is not None else None,
                )
                self.cfg.gpu_oc.enabled = True
                if c_out is not None:
                    self.cfg.gpu_oc.core_offset_mhz = c_out
                if m_out is not None:
                    self.cfg.gpu_oc.mem_offset_mhz = m_out
                save_config(self.cfg)
                return {"core_mhz": c_out, "mem_mhz": m_out}
            if method == "reset_gpu_oc":
                self.gpu.reset_overclock()
                self.cfg.gpu_oc.enabled = False
                self.cfg.gpu_oc.core_offset_mhz = 0
                self.cfg.gpu_oc.mem_offset_mhz = 0
                save_config(self.cfg)
                return {"reset": True}
            if method == "set_gpu_mode":
                res = self.gpu.set_working_mode(str(params["mode"]))
                return {"mode": res}
            if method == "set_gpu_wmi":
                self.gpu.set_wmi_limit(str(params["name"]), int(params["value"]))
                return {"name": params["name"], "value": int(params["value"])}
            if method == "set_overdrive":
                en = bool(params["enabled"])
                self.disp.set_overdrive(en)
                return {"overdrive": en}
            if method == "set_battery_mode":
                m = self.sys.set_battery_mode(str(params["mode"]))
                return {"mode": m}
            if method == "set_vpc_toggle":
                self.sys.set_vpc_toggle(str(params["attr"]), bool(params["enabled"]))
                return {"attr": params["attr"], "enabled": bool(params["enabled"])}
            if method == "set_ext_toggle":
                self.sys.set_ext_toggle(str(params["attr"]), bool(params["enabled"]))
                return {"attr": params["attr"], "enabled": bool(params["enabled"])}
            if method == "set_kbd_backlight":
                lvl = self.sys.set_kbd_backlight(int(params["level"]))
                return {"level": lvl}

            # --- NVIDIA Driver Management & Settings ---
            if method == "nvidia_status":
                st = self.nvidia.get_status(fast=bool(params.get("fast", False))).to_dict()
                st["active_job"] = self._get_driver_job_status(include_logs=False)
                return st
            if method == "nvidia_list":
                branches = self.nvidia.list_branches(
                    include_server=bool(params.get("include_server", False)),
                    include_incompatible=bool(params.get("include_incompatible", False)),
                )
                return {"branches": [b.to_dict() for b in branches]}
            if method == "nvidia_history":
                return {"entries": [e.to_dict() for e in self.nvidia.get_history()]}
            if method == "nvidia_processes":
                return {"processes": [p.to_dict() for p in self.gpu.get_processes()]}
            if method == "nvidia_hold":
                held = self.nvidia.set_hold(bool(params["held"]))
                return {"held": bool(params["held"]), "packages": held}
            if method == "nvidia_set_persistence":
                en = self.gpu.set_persistence_mode(bool(params["enabled"]))
                return {"persistence_mode": en}
            if method == "nvidia_set_boost":
                en = self.nvidia.set_dynamic_boost(bool(params["enabled"]))
                return {"dynamic_boost": en}
            if method == "nvidia_set_compute_mode":
                m = self.gpu.set_compute_mode(str(params["mode"]))
                return {"compute_mode": m}
            if method == "nvidia_set_prime":
                m = self.nvidia.set_prime_mode(str(params["mode"]))
                return {"prime_mode": m, "reboot_required": True}
            if method == "nvidia_set_watchdog":
                st = self.nvidia.set_watchdog_enabled(bool(params["enabled"]))
                return st.to_dict()
            if method == "nvidia_set_clocks":
                out: dict[str, Any] = {}
                if params.get("reset"):
                    self.gpu.reset_locked_gpu_clocks()
                    try:
                        self.gpu.reset_locked_mem_clocks()
                    except Exception:
                        pass
                    return {"reset": True}
                if params.get("min_mhz") is not None or params.get("max_mhz") is not None:
                    mn = int(params.get("min_mhz") or 0)
                    mx = int(params["max_mhz"])
                    out["gpu_clocks"] = list(self.gpu.set_locked_gpu_clocks(mn, mx))
                if params.get("mem_min_mhz") is not None or params.get("mem_max_mhz") is not None:
                    mmn = int(params.get("mem_min_mhz") or 0)
                    mmx = int(params["mem_max_mhz"])
                    out["mem_clocks"] = list(self.gpu.set_locked_mem_clocks(mmn, mmx))
                return out
            if method == "nvidia_job_status":
                return self._get_driver_job_status(
                    job_id=params.get("job_id"),
                    since=int(params.get("since", 0)),
                )
            if method == "nvidia_job_start":
                action = str(params["action"])
                p = dict(params.get("params") or {})
                if action in ("update", "install"):
                    return self._start_driver_job(
                        action,
                        lambda log_cb, prog_cb: self.nvidia.install_or_update(
                            target_branch=p.get("branch"),
                            latest=bool(p.get("latest", False)),
                            target_version=p.get("version"),
                            hold_after=bool(p.get("hold", False)),
                            force_proprietary=bool(p.get("force_proprietary", False)),
                            log_cb=log_cb,
                            progress_cb=prog_cb,
                        ),
                        target_driver=p.get("branch"),
                    )
                if action == "rollback":
                    return self._start_driver_job(
                        action,
                        lambda log_cb, prog_cb: self.nvidia.rollback(
                            target=p.get("target"),
                            hold=bool(p.get("hold", False)),
                            restore_settings=bool(p.get("restore_settings", False)),
                            log_cb=log_cb,
                            progress_cb=prog_cb,
                        ),
                        target_driver=p.get("target"),
                    )
                if action == "safe_mode_on":
                    return self._start_driver_job(
                        action,
                        lambda log_cb, prog_cb: self.nvidia.enable_safe_mode(
                            str(p.get("reason") or "Manual Safe Driver Mode activation"),
                            update_initramfs=bool(p.get("update_initramfs", True)),
                            log_cb=log_cb,
                            progress_cb=prog_cb,
                        ).to_dict(),
                        target_driver="amdgpu (iGPU)",
                    )
                if action == "safe_mode_off":
                    return self._start_driver_job(
                        action,
                        lambda log_cb, prog_cb: self.nvidia.disable_safe_mode(
                            restore_prime=p.get("restore_prime"),
                            update_initramfs=bool(p.get("update_initramfs", True)),
                            log_cb=log_cb,
                            progress_cb=prog_cb,
                        ).to_dict(),
                    )
                if action == "modprobe_update":
                    return self._start_driver_job(
                        action,
                        lambda log_cb, prog_cb: self.nvidia.update_modprobe_config(
                            dynamic_power_management=p.get("dynamic_power_management"),
                            dynamic_power_vram_threshold=p.get("dynamic_power_vram_threshold"),
                            enable_s0ix=p.get("enable_s0ix"),
                            preserve_vram=p.get("preserve_vram"),
                            enable_rebar=p.get("enable_rebar"),
                            drm_modeset=p.get("drm_modeset"),
                            drm_fbdev=p.get("drm_fbdev"),
                            update_initramfs=bool(p.get("update_initramfs", True)),
                            log_cb=log_cb,
                            progress_cb=prog_cb,
                        ),
                    )
                if action == "modprobe_reset":
                    return self._start_driver_job(
                        action,
                        lambda log_cb, prog_cb: self.nvidia.reset_modprobe_config(
                            update_initramfs=bool(p.get("update_initramfs", True)),
                            log_cb=log_cb,
                            progress_cb=prog_cb,
                        ),
                    )
                raise ValueError(f"Unknown NVIDIA driver job action: {action}")
            raise ValueError(f"Unknown RPC method: {method}")

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            data = b""
            while b"\n" not in data and len(data) < 256 * 1024:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            if not data:
                return
            req = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
            method = req.get("method", "")
            params = req.get("params") or {}
            try:
                result = self.dispatch(method, params)
                resp = {"ok": True, "result": result}
            except Exception as exc:
                resp = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        except Exception as exc:
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
            except Exception:
                pass
        finally:
            conn.close()

    def serve_forever(self) -> None:
        # Resolve access before touching an existing socket. An unknown group
        # must abort startup rather than grant privileged RPCs to other users.
        gid = grp.getgrnam(self.socket_group).gr_gid if self.socket_group else None
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            if not self.socket_path.is_socket():
                raise FileExistsError(f"Refusing to replace {self.socket_path}")
            self.socket_path.unlink()

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o600)
            if gid is not None:
                os.chown(self.socket_path, -1, gid)
                os.chmod(self.socket_path, 0o660)
        except OSError:
            srv.close()
            raise

        srv.listen(16)
        srv.settimeout(1.0)

        self.apply_boot_settings()
        fan_thread = threading.Thread(target=self._fan_curve_loop, daemon=True)
        fan_thread.start()

        def _stop(_sig: int, _frame: Any) -> None:
            self._stop_event.set()

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _stop)
            signal.signal(signal.SIGINT, _stop)
        print(f"[legionctld] listening on {self.socket_path}", flush=True)

        try:
            while not self._stop_event.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()
        finally:
            self._stop_event.set()
            srv.close()
            if self.socket_path.exists():
                try:
                    self.socket_path.unlink()
                except OSError:
                    pass
