"""Interactive curses TUI dashboard for LegionCtl (5 tabs, live telemetry & curve editor)."""

from __future__ import annotations

import curses
import threading
import time
from typing import Any

from legionctl.client import LegionClient
from legionctl.core.nvidia_driver import NvidiaDriverStatus
from legionctl.core.telemetry import SystemSnapshot

TABS = [
    "1:Overview",
    "2:Thermal & Fans",
    "3:GPU & OC",
    "4:Display & HDR",
    "5:Battery & Sys",
    "6:NVIDIA Driver",
]


def _bar(value: float | None, vmax: float, width: int = 20) -> str:
    if value is None or vmax <= 0:
        return "[" + "-" * width + "]"
    ratio = max(0.0, min(1.0, value / vmax))
    filled = int(round(ratio * width))
    return "[" + "#" * filled + "." * (width - filled) + "]"


class LegionTUI:
    def __init__(self, stdscr: Any) -> None:
        self.scr = stdscr
        self.client = LegionClient()
        self.tab = 0
        self.sel = 0
        self.status_msg = "Use 1-6/Tab to switch tabs, Up/Down to select, Left/Right/Enter to change, q to quit."
        self.status_is_err = False
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self.snap: SystemSnapshot = self.client.get_snapshot()
        self.daemon_up = self.snap.daemon_running or self.client.daemon_available()
        self.nv_status: NvidiaDriverStatus | None = None
        self.nv_job: dict[str, Any] | None = None
        self._nv_job_id: str | None = None
        self._modal_alert: tuple[str, list[str]] | None = None
        self._force_nv_refresh = True
        self._last_refresh = time.monotonic()

    def _set_modal(self, title: str, lines: list[str]) -> None:
        self._modal_alert = (title, list(lines))

    @staticmethod
    def _is_update_reboot_pending(nv: NvidiaDriverStatus | None, nv_job: dict[str, Any] | None) -> bool:
        if nv and nv.update_available:
            return False
        if nv is not None and nv.reboot_required:
            return True
        if (
            nv_job
            and nv_job.get("state") == "ok"
            and nv_job.get("action") in ("update", "install", "rollback")
            and bool((nv_job.get("result") or {}).get("reboot_required"))
        ):
            return True
        return False

    def _refresh_nvidia(self) -> None:
        with self._lock:
            self._force_nv_refresh = True
        self._wake_evt.set()

    def _bg_poll_loop(self) -> None:
        last_snap = 0.0
        last_nv = 0.0
        last_job = 0.0
        while not self._stop_evt.is_set():
            now = time.monotonic()
            with self._lock:
                tab = self.tab
                job_id = self._nv_job_id
                force_nv = self._force_nv_refresh
                need_nv = self.nv_status is None
                prev_running = bool(self.nv_job and self.nv_job.get("state") == "running")

            # 1. Hardware telemetry snapshot every ~1.5s
            if now - last_snap >= 1.5 or force_nv:
                try:
                    snap = self.client.get_snapshot()
                    dup = snap.daemon_running or self.client.daemon_available()
                    with self._lock:
                        self.snap = snap
                        self.daemon_up = dup
                        self._last_refresh = time.monotonic()
                except Exception:
                    pass
                last_snap = time.monotonic()

            # 2. Poll active/recent NVIDIA job (0.25s while running, 2.5s idle)
            job_interval = 0.25 if (job_id or prev_running) else 2.5
            if job_id or force_nv or (tab == 5 and now - last_job >= job_interval) or (prev_running and now - last_job >= 0.25):
                try:
                    jst = self.client.get_nvidia_job_status(job_id=job_id, since=0)
                    jstate = jst.get("state")
                    with self._lock:
                        if jstate == "running":
                            self.nv_job = jst
                            self._nv_job_id = jst.get("job_id")
                            pct = float(jst.get("percent") or 0.0)
                            phase = jst.get("phase") or "working"
                            dl = f" | {jst.get('download_text')}" if jst.get("download_text") else ""
                            self._set_msg(f"[NVIDIA {jst.get('action')}] {pct:.0f}% {phase}{dl}")
                        elif jstate == "ok":
                            was_tracking = bool(self._nv_job_id or prev_running)
                            self.nv_job = jst
                            self._nv_job_id = None
                            if was_tracking:
                                self._force_nv_refresh = True
                                act = jst.get("action")
                                res = jst.get("result") or {}
                                if act in ("update", "install", "rollback"):
                                    drv_name = (
                                        f"{res.get('branch') or res.get('package') or 'NVIDIA driver'} "
                                        f"({res.get('version') or 'latest'})"
                                    )
                                    if res.get("already_up_to_date") and res.get("reboot_required"):
                                        self._set_msg(
                                            f"Update already installed: {drv_name} — REBOOT REQUIRED to apply."
                                        )
                                        self._set_modal(
                                            "REBOOT REQUIRED",
                                            [
                                                f"{drv_name} is already installed.",
                                                "Please reboot Ubuntu to finish loading the updated driver.",
                                                "",
                                                "[Press Enter, Space, or Esc to close]",
                                            ],
                                        )
                                    elif res.get("already_up_to_date"):
                                        self._set_msg(
                                            f"{drv_name} is already the newest version (no reboot needed)."
                                        )
                                    else:
                                        self._set_msg(
                                            f"Installed {drv_name} — REBOOT REQUIRED to activate updated driver."
                                        )
                                        self._set_modal(
                                            "UPDATE INSTALLED — REBOOT REQUIRED",
                                            [
                                                f"Installed {drv_name}.",
                                                "Please reboot Ubuntu to activate the updated kernel module.",
                                                "",
                                                "[Press Enter, Space, or Esc to close]",
                                            ],
                                        )
                                else:
                                    self._set_msg(
                                        f"NVIDIA {act} finished cleanly (reboot if kernel/modprobe changed)."
                                    )
                        elif jstate == "failed":
                            was_tracking = bool(self._nv_job_id or prev_running)
                            self.nv_job = jst
                            self._nv_job_id = None
                            if was_tracking:
                                self._set_msg(f"NVIDIA {jst.get('action')} failed: {jst.get('error')}", err=True)
                except Exception:
                    pass
                last_job = time.monotonic()

            # 3. Cached fast NVIDIA driver status on startup, tab 6, or explicit refresh
            if force_nv or need_nv or (tab == 5 and now - last_nv >= 5.0):
                try:
                    nv = self.client.get_nvidia_status(fast=True)
                    with self._lock:
                        self.nv_status = nv
                        self._force_nv_refresh = False
                        if nv.active_job and nv.active_job.get("state") in ("running", "ok", "failed"):
                            if not (self.nv_job and self.nv_job.get("state") == "running" and nv.active_job.get("state") != "running"):
                                self.nv_job = nv.active_job
                            if nv.active_job.get("state") == "running":
                                self._nv_job_id = nv.active_job.get("job_id")
                except Exception:
                    with self._lock:
                        self._force_nv_refresh = False
                last_nv = time.monotonic()

            with self._lock:
                wait_s = 0.25 if (self._nv_job_id or (self.nv_job and self.nv_job.get("state") == "running")) else 0.5
            self._wake_evt.wait(wait_s)
            self._wake_evt.clear()

    def _refresh(self, include_nv: bool = False) -> None:
        try:
            snap = self.client.get_snapshot()
            dup = snap.daemon_running or self.client.daemon_available()
            with self._lock:
                self.snap = snap
                self.daemon_up = dup
                self._last_refresh = time.monotonic()
        except Exception:
            pass
        if include_nv:
            self._refresh_nvidia()

    def _set_msg(self, msg: str, err: bool = False) -> None:
        self.status_msg = msg
        self.status_is_err = err

    def _safe_add(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w:
            return
        trimmed = text[: max(0, w - x - 1)]
        try:
            self.scr.addstr(y, x, trimmed, attr)
        except curses.error:
            pass

    def _items_for_tab(self) -> list[tuple[str, str, Any]]:
        """Return list of (label, value_display, action_handler(delta_or_0))."""
        pf = self.snap.power_fan
        gpu = self.snap.gpu
        disp = self.snap.displays[0] if self.snap.displays else None
        sys_st = self.snap.system
        fc = self.snap.fan_curve

        on_battery = sys_st.ac_online is False

        if self.tab == 0:
            modes = pf.available_modes or (["quiet", "balanced"] if on_battery else ["quiet", "balanced", "performance", "extreme", "custom"])
            items = [
                ("Thermal Mode", f"< {pf.thermal_mode or 'unknown'} >", ("cycle_mode", modes)),
                ("Display HDR (BT2100)", "ON" if (disp and disp.hdr_enabled) else "OFF", ("toggle_hdr", None)),
                (
                    "Refresh Rate",
                    f"{disp.refresh_hz:g} Hz" if disp else "n/a",
                    ("cycle_hz", disp.available_refresh_rates if disp else []),
                ),
                ("Fan Full Speed", "[Disabled on Battery]" if on_battery else self._onoff(pf.fan_full_speed), ("toggle_fullspeed", None)),
                ("Custom Fan Curve", "[Disabled on Battery]" if on_battery else ("ON" if fc.enabled else "OFF"), ("toggle_curve", None)),
                ("Battery Charge Mode", f"< {sys_st.charge_mode} >", ("cycle_battery", None)),
                (
                    "GPU Clock Offsets",
                    f"Core +{gpu.core_offset_mhz or 0} / Mem +{gpu.mem_offset_mhz or 0} MHz",
                    ("reset_oc", None),
                ),
            ]
            return items

        if self.tab == 1:
            modes = pf.available_modes or (["quiet", "balanced"] if on_battery else ["quiet", "balanced", "performance", "extreme", "custom"])
            items: list[tuple[str, str, Any]] = [
                ("Thermal Mode", f"< {pf.thermal_mode or 'unknown'} >", ("cycle_mode", modes)),
                ("Fan Full Speed (WMI)", "[Disabled on Battery]" if on_battery else self._onoff(pf.fan_full_speed), ("toggle_fullspeed", None)),
                ("Return All Fans to Auto", "[Enter to reset]", ("fans_auto", None)),
            ]
            for f in pf.fans:
                tgt = f"Auto ({f.rpm} RPM)" if not f.target_rpm else f"{f.target_rpm} RPM (now {f.rpm})"
                val_s = "[Disabled on Battery]" if on_battery else f"< {tgt} >"
                items.append((f"{f.label} Manual Target", val_s, ("fan_rpm", f.index)))
            for key in ("ppt_pl1_spl", "ppt_pl2_sppt", "ppt_pl3_fppt"):
                if key in pf.cpu_limits:
                    a = pf.cpu_limits[key]
                    val_s = "[Disabled on Battery]" if on_battery else f"< {a.current_w} W >"
                    items.append((f"CPU {key.upper()} ({a.min_w}..{a.max_w}W)", val_s, ("cpu_pl", key)))
            items.append(("Custom Fan Curve Daemon", "[Disabled on Battery]" if on_battery else ("ENABLED" if fc.enabled else "DISABLED"), ("toggle_curve", None)))
            for idx, pt in enumerate(fc.cpu_points):
                items.append((f"  CPU Curve Pt {idx+1} ({pt.temp_c}°C)", f"< {pt.rpm} RPM >", ("curve_pt", ("cpu", idx))))
            for idx, pt in enumerate(fc.gpu_points):
                items.append((f"  GPU Curve Pt {idx+1} ({pt.temp_c}°C)", f"< {pt.rpm} RPM >", ("curve_pt", ("gpu", idx))))
            return items

        if self.tab == 2:
            pwr_val = (
                f"< {gpu.power_limit_w or gpu.power_default_w or 50:g} W >"
                if gpu.power_limit_writable
                else f"{gpu.power_limit_w or gpu.power_default_w or 50:g} W (Thermal Mode auto)"
            )
            ctgp_s = f"< {gpu.wmi_ctgp_w} W >" if (gpu.wmi_limits_supported and gpu.wmi_ctgp_w is not None) else "Auto (BIOS)"
            boost_s = f"< {gpu.wmi_power_boost_w} W >" if (gpu.wmi_limits_supported and gpu.wmi_power_boost_w is not None) else "Auto (BIOS)"
            temp_s = f"< {gpu.wmi_temp_limit_c} °C >" if (gpu.wmi_limits_supported and gpu.wmi_temp_limit_c is not None) else "87 °C (VBIOS auto)"
            items = [
                (
                    f"GPU Power Limit ({int(gpu.power_min_w or 5)}..{int(gpu.power_max_w or 115)}W)",
                    pwr_val,
                    ("gpu_power", None),
                ),
                (
                    f"GPU Core OC (0..+{gpu.max_core_offset_mhz} MHz)",
                    f"< +{gpu.core_offset_mhz or 0} MHz >",
                    ("gpu_core_oc", None),
                ),
                (
                    f"GPU Memory OC (0..+{gpu.max_mem_offset_mhz} MHz)",
                    f"< +{gpu.mem_offset_mhz or 0} MHz >",
                    ("gpu_mem_oc", None),
                ),
                ("Reset GPU Overclock to 0", "[Enter to reset]", ("reset_oc", None)),
                (
                    "MUX / GPU Working Mode",
                    f"< {gpu.gpu_working_mode or 'needs legion_wmi_ext'} >",
                    ("cycle_gpu_mode", None),
                ),
                ("WMI cTGP Limit", ctgp_s, ("gpu_wmi", "ctgp")),
                ("WMI Dynamic Boost (PPAB)", boost_s, ("gpu_wmi", "boost")),
                ("WMI GPU Temp Limit", temp_s, ("gpu_wmi", "temp")),
            ]
            return items

        if self.tab == 3:
            rates = disp.available_refresh_rates if disp else []
            if disp and not disp.overdrive_supported and pf.ext_module_loaded:
                od_str = "n/a (unsupported)"
            else:
                od_str = self._onoff(disp.overdrive if disp else None)
            return [
                ("HDR Mode (BT2100 Wayland)", "ON" if (disp and disp.hdr_enabled) else "OFF", ("toggle_hdr", None)),
                ("Refresh Rate", f"< {disp.refresh_hz:g} Hz >" if disp else "n/a", ("cycle_hz", rates)),
                ("Variable Refresh Rate (VRR)", "ON" if (disp and disp.vrr_enabled) else "OFF", ("toggle_vrr", None)),
                ("Panel Overdrive (WMI OD)", od_str, ("toggle_od", None)),
            ]

        if self.tab == 4:
            return [
                ("Battery Charge Mode", f"< {sys_st.charge_mode} >", ("cycle_battery", None)),
                ("Always-On USB Charging", self._onoff(sys_st.usb_charging), ("vpc_toggle", "usb_charging")),
                ("Fn-Lock", self._onoff(sys_st.fn_lock), ("vpc_toggle", "fn_lock")),
                ("Camera Power", self._onoff(sys_st.camera_power), ("vpc_toggle", "camera_power")),
                ("White Keyboard Backlight", f"< {sys_st.kbd_backlight}/{sys_st.kbd_backlight_max} >", ("kbd_bl", None)),
                (
                    "Win-Key Lock (WMI)",
                    "n/a (unsupported)" if (pf.ext_module_loaded and not sys_st.win_key_lock_supported) else self._onoff(sys_st.win_key_lock),
                    ("ext_toggle", "win_key_lock"),
                ),
                (
                    "Touchpad Lock (WMI)",
                    "n/a (unsupported)" if (pf.ext_module_loaded and not sys_st.touchpad_lock_supported) else self._onoff(sys_st.touchpad_lock),
                    ("ext_toggle", "touchpad_lock"),
                ),
                ("Flip-to-Start (WMI)", self._onoff(sys_st.flip_to_start), ("ext_toggle", "flip_to_start")),
            ]

        with self._lock:
            nv = self.nv_status
            nv_job = self.nv_job
        if nv is None:
            return [("NVIDIA Driver Info", "Loading in background...", ("nv_refresh", None))]

        sm = nv.safe_mode
        mp = nv.configured_modprobe
        rtd3_val = mp.dynamic_power_management if mp.dynamic_power_management is not None else nv.live_params.get("DynamicPowerManagement", 2)
        rtd3_names = {0: "off", 1: "coarse", 2: "fine", 3: "s0ix"}
        s0ix_cfg = mp.enable_s0ix if mp.enable_s0ix is not None else bool(nv.live_params.get("EnableS0ixPowerManagement", 0))
        rebar_cfg = mp.enable_rebar if mp.enable_rebar is not None else bool(nv.live_params.get("EnableResizableBar", 0))
        vram_cfg = mp.preserve_vram if mp.preserve_vram is not None else bool(nv.live_params.get("PreserveVideoMemoryAllocations", 1))
        clk_s = "Unlocked" if not gpu.gpu_clock_mhz else f"Now {gpu.gpu_clock_mhz} MHz"

        if nv_job and nv_job.get("state") == "running":
            upd_label = "[Job in progress...]"
        elif nv.update_available:
            upd_label = f"[Update -> {nv.candidate_version or nv.latest_branch}]"
        elif self._is_update_reboot_pending(nv, nv_job):
            upd_label = "[Installed — REBOOT REQUIRED]"
        else:
            upd_label = "[Up to date — Enter to check]"

        return [
            (
                "Safe Driver Mode (iGPU Fallback)",
                "ACTIVE (iGPU)" if sm.safe_mode_active else "OFF (Normal)",
                ("nv_toggle_safemode", None),
            ),
            (
                "Crash Recovery Watchdog",
                "ON" if sm.watchdog_enabled else "OFF",
                ("nv_toggle_watchdog", None),
            ),
            (
                f"Driver ({nv.installed_branch or 'none'} | {nv.installed_version or '?'})",
                upd_label,
                ("nv_update", None),
            ),
            (
                "Rollback NVIDIA Driver",
                nv.last_rollback_target or "Enter for previous branch",
                ("nv_rollback", None),
            ),
            (
                "APT Package Pin (Hold)",
                f"HELD ({len(nv.held_packages)})" if nv.held_packages else "UNHELD",
                ("nv_toggle_hold", None),
            ),
            (
                "Notebook Dynamic Boost",
                self._onoff(nv.dynamic_boost_active if nv.dynamic_boost_active is not None else nv.dynamic_boost_enabled),
                ("nv_toggle_boost", None),
            ),
            (
                "NVML Persistence Mode",
                self._onoff(nv.persistence_mode),
                ("nv_toggle_persistence", None),
            ),
            (
                "PRIME Profile (Reboot)",
                f"< {nv.prime_mode or 'on-demand'} >",
                ("nv_cycle_prime", None),
            ),
            (
                "GPU Clock Cap Preset",
                f"< {clk_s} >",
                ("nv_cycle_clkcap", None),
            ),
            (
                "S0ix Modern Standby (Reboot)",
                self._onoff(s0ix_cfg),
                ("nv_toggle_s0ix", s0ix_cfg),
            ),
            (
                "Runtime D3 Mode (Reboot)",
                f"< {rtd3_names.get(int(rtd3_val), str(rtd3_val))} >",
                ("nv_cycle_rtd3", int(rtd3_val)),
            ),
            (
                "PCIe Resizable BAR (Reboot)",
                self._onoff(rebar_cfg),
                ("nv_toggle_rebar", rebar_cfg),
            ),
            (
                "Preserve VRAM on Suspend (Reboot)",
                self._onoff(vram_cfg),
                ("nv_toggle_vram", vram_cfg),
            ),
        ]

    @staticmethod
    def _onoff(val: bool | None) -> str:
        if val is None:
            return "n/a (load kmod)"
        return "ON" if val else "OFF"

    def _execute(self, action: tuple[str, Any], delta: int) -> None:
        kind, arg = action
        pf = self.snap.power_fan
        gpu = self.snap.gpu
        disp = self.snap.displays[0] if self.snap.displays else None
        sys_st = self.snap.system
        fc = self.snap.fan_curve

        try:
            if kind == "cycle_mode":
                modes = arg or ["quiet", "balanced", "performance", "extreme", "custom"]
                cur = pf.thermal_mode if pf.thermal_mode in modes else modes[0]
                nxt = modes[(modes.index(cur) + (delta or 1)) % len(modes)]
                res = self.client.set_thermal_mode(nxt)
                self._set_msg(f"Thermal mode -> {res}")
            elif kind == "toggle_hdr":
                d = self.client.toggle_hdr()
                self._set_msg(f"{d.connector} HDR -> {'ON (BT2100)' if d.hdr_enabled else 'OFF (SDR)'}")
            elif kind == "cycle_hz":
                rates = arg
                if not rates or not disp:
                    self._set_msg("No refresh rates available", err=True)
                    return
                idx = min(range(len(rates)), key=lambda i: abs(rates[i] - disp.refresh_hz))
                nxt = rates[(idx + (delta or 1)) % len(rates)]
                d = self.client.set_refresh_rate(nxt)
                self._set_msg(f"{d.connector} refresh rate -> {d.refresh_hz:g} Hz")
            elif kind == "toggle_vrr":
                if not disp:
                    return
                d = self.client.set_vrr(not disp.vrr_enabled)
                self._set_msg(f"{d.connector} VRR -> {'ON' if d.vrr_enabled else 'OFF'}")
            elif kind == "toggle_od":
                cur = bool(disp.overdrive) if (disp and disp.overdrive is not None) else False
                self.client.set_overdrive(not cur)
                self._set_msg(f"Panel Overdrive -> {'ON' if not cur else 'OFF'}")
            elif kind == "toggle_fullspeed":
                cur = bool(pf.fan_full_speed) if pf.fan_full_speed is not None else False
                self.client.set_fan_full_speed(not cur)
                self._set_msg(f"Fan Full Speed -> {'ON' if not cur else 'OFF'}")
            elif kind == "fans_auto":
                self.client.set_fans_auto()
                self._set_msg("All fans returned to Auto.")
            elif kind == "fan_rpm":
                idx = int(arg)
                f = next((x for x in pf.fans if x.index == idx), None)
                if not f:
                    return
                step = 200 * (delta or 1)
                cur = f.target_rpm or f.min_rpm or 1800
                nxt = max(f.min_rpm or 1800, min(f.max_rpm or 5400, cur + step))
                self.client.set_fan_target(idx, nxt)
                self._set_msg(f"{f.label} target -> {nxt} RPM (Custom mode)")
            elif kind == "cpu_pl":
                a = pf.cpu_limits[arg]
                step = (a.step_w or 1) * 5 * (delta or 1)
                nxt = max(a.min_w or 15, min(a.max_w or 150, (a.current_w or a.default_w or 65) + step))
                w = self.client.set_cpu_pl(arg, nxt)
                self._set_msg(f"{arg.upper()} -> {w} W")
            elif kind == "toggle_curve":
                self.client.update_fan_curve(enabled=not fc.enabled)
                self._set_msg(f"Custom Fan Curve -> {'ENABLED' if not fc.enabled else 'DISABLED'}")
            elif kind == "curve_pt":
                chan, idx = arg
                pts = [
                    {"temp_c": p.temp_c, "rpm": p.rpm}
                    for p in (fc.cpu_points if chan == "cpu" else fc.gpu_points)
                ]
                pts[idx]["rpm"] = max(1800, min(5400, pts[idx]["rpm"] + 200 * (delta or 1)))
                if chan == "cpu":
                    self.client.update_fan_curve(cpu_points=pts)
                else:
                    self.client.update_fan_curve(gpu_points=pts)
                self._set_msg(f"{chan.upper()} curve {pts[idx]['temp_c']}°C -> {pts[idx]['rpm']} RPM")
            elif kind == "gpu_power":
                cur = int(round(gpu.power_limit_w or gpu.power_default_w or 50))
                nxt = max(int(gpu.power_min_w or 5), min(int(gpu.power_max_w or 115), cur + 5 * (delta or 1)))
                w = self.client.set_gpu_power(nxt)
                self._set_msg(f"GPU Power Limit -> {w} W")
            elif kind == "gpu_core_oc":
                cur = gpu.core_offset_mhz or 0
                nxt = max(0, min(gpu.max_core_offset_mhz, cur + 15 * (delta or 1)))
                self.client.set_gpu_oc(core_mhz=nxt)
                self._set_msg(f"GPU Core OC -> +{nxt} MHz")
            elif kind == "gpu_mem_oc":
                cur = gpu.mem_offset_mhz or 0
                nxt = max(0, min(gpu.max_mem_offset_mhz, cur + 25 * (delta or 1)))
                self.client.set_gpu_oc(mem_mhz=nxt)
                self._set_msg(f"GPU Memory OC -> +{nxt} MHz")
            elif kind == "reset_oc":
                self.client.reset_gpu_oc()
                self._set_msg("GPU Overclock reset to 0 MHz.")
            elif kind == "cycle_gpu_mode":
                modes = ["hybrid", "dgpu", "igpu", "auto"]
                cur_str = (gpu.gpu_working_mode or "hybrid").split()[0]
                cur = cur_str if cur_str in modes else ("dgpu" if "dgpu" in cur_str else "hybrid")
                nxt = modes[(modes.index(cur) + (delta or 1)) % len(modes)]
                res = self.client.set_gpu_mode(nxt)
                self._set_msg(f"GPU Mode -> {res}")
            elif kind == "gpu_wmi":
                cur_map = {
                    "ctgp": gpu.wmi_ctgp_w or 100,
                    "boost": gpu.wmi_power_boost_w or 15,
                    "temp": gpu.wmi_temp_limit_c or 87,
                }
                step_map = {"ctgp": 5, "boost": 5, "temp": 1}
                nxt = cur_map[arg] + step_map[arg] * (delta or 1)
                self.client.set_gpu_wmi(arg, nxt)
                self._set_msg(f"GPU WMI {arg} -> {nxt}")
            elif kind == "cycle_battery":
                modes = ["conservation", "normal", "rapid"]
                cur = sys_st.charge_mode if sys_st.charge_mode in modes else "normal"
                nxt = modes[(modes.index(cur) + (delta or 1)) % len(modes)]
                res = self.client.set_battery_mode(nxt)
                self._set_msg(f"Battery Charge Mode -> {res}")
            elif kind == "vpc_toggle":
                cur = bool(getattr(sys_st, arg) or False)
                self.client.set_vpc_toggle(arg, not cur)
                self._set_msg(f"{arg} -> {'ON' if not cur else 'OFF'}")
            elif kind == "ext_toggle":
                cur = bool(getattr(sys_st, arg) or False)
                self.client.set_ext_toggle(arg, not cur)
                self._set_msg(f"{arg} -> {'ON' if not cur else 'OFF'}")
            elif kind == "kbd_bl":
                mx = sys_st.kbd_backlight_max or 2
                cur = sys_st.kbd_backlight or 0
                nxt = (cur + (delta or 1)) % (mx + 1)
                self.client.set_kbd_backlight(nxt)
                self._set_msg(f"Keyboard backlight -> {nxt}/{mx}")
            elif kind == "nv_refresh":
                self._refresh_nvidia()
                self._set_msg("Refreshed NVIDIA driver info.")
            elif kind == "nv_toggle_watchdog":
                cur = bool(self.nv_status.safe_mode.watchdog_enabled) if self.nv_status else True
                self.client.set_nvidia_watchdog(not cur)
                self._set_msg(f"NVIDIA Crash Watchdog -> {'ON' if not cur else 'OFF'}")
            elif kind == "nv_toggle_safemode":
                cur = bool(self.nv_status.safe_mode.safe_mode_active) if self.nv_status else False
                act = "safe_mode_off" if cur else "safe_mode_on"
                job = self.client.run_nvidia_job(act, {}, wait=False)
                with self._lock:
                    self._nv_job_id = job.get("job_id")
                    self.nv_job = job
                self._wake_evt.set()
                self._set_msg(f"Started {act}...")
            elif kind == "nv_update":
                if delta != 0:
                    self._set_msg("Press Enter to check or install NVIDIA driver updates.")
                    return
                with self._lock:
                    nv = self.nv_status
                    nv_job = self.nv_job
                    running_id = self._nv_job_id
                if running_id or (nv_job and nv_job.get("state") == "running"):
                    self._set_msg("An NVIDIA driver job is already running — check the progress bar above.", err=True)
                    return
                if self._is_update_reboot_pending(nv, nv_job):
                    drv_s = (
                        f"{(nv.installed_branch or nv.installed_package) if nv else 'NVIDIA driver'} "
                        f"({nv.installed_version if nv and nv.installed_version else 'installed'})"
                    )
                    if nv and nv.loaded_version and nv.installed_version and not nv.installed_version.startswith(nv.loaded_version):
                        loaded_detail = f"Currently loaded kernel module: {nv.loaded_version}"
                    else:
                        loaded_detail = "Driver update is installed and awaiting boot verification."
                    self._set_msg(f"Update already installed ({drv_s}) — REBOOT REQUIRED to apply changes.")
                    self._set_modal(
                        "UPDATE INSTALLED — REBOOT REQUIRED",
                        [
                            f"NVIDIA driver {drv_s} is already installed.",
                            loaded_detail,
                            "Please reboot your system to finish applying the update.",
                            "",
                            "[Press Enter, Space, or Esc to close]",
                        ],
                    )
                    return
                job = self.client.run_nvidia_job("update", {"latest": False}, wait=False)
                with self._lock:
                    self._nv_job_id = job.get("job_id")
                    self.nv_job = job
                self._wake_evt.set()
                self._set_msg("Checking / updating NVIDIA driver from Ubuntu repos...")
            elif kind == "nv_rollback":
                if delta != 0:
                    self._set_msg("Press Enter to roll back NVIDIA driver.")
                    return
                job = self.client.run_nvidia_job("rollback", {}, wait=False)
                with self._lock:
                    self._nv_job_id = job.get("job_id")
                    self.nv_job = job
                self._wake_evt.set()
                self._set_msg("Started NVIDIA driver rollback job...")
            elif kind == "nv_toggle_hold":
                held_now = bool(self.nv_status and self.nv_status.held_packages)
                self.client.set_nvidia_hold(not held_now)
                self._set_msg(f"NVIDIA APT Hold -> {'HELD' if not held_now else 'UNHELD'}")
            elif kind == "nv_toggle_boost":
                cur = bool(self.nv_status and (self.nv_status.dynamic_boost_active or self.nv_status.dynamic_boost_enabled))
                self.client.set_nvidia_boost(not cur)
                self._set_msg(f"Dynamic Boost (nvidia-powerd) -> {'ON' if not cur else 'OFF'}")
            elif kind == "nv_toggle_persistence":
                cur = bool(self.nv_status and self.nv_status.persistence_mode)
                self.client.set_nvidia_persistence(not cur)
                self._set_msg(f"Persistence Mode -> {'ON' if not cur else 'OFF'}")
            elif kind == "nv_cycle_prime":
                modes = ["on-demand", "nvidia", "intel"]
                cur = (self.nv_status.prime_mode if self.nv_status else "on-demand") or "on-demand"
                cur_m = cur if cur in modes else "on-demand"
                nxt = modes[(modes.index(cur_m) + (delta or 1)) % len(modes)]
                self.client.set_nvidia_prime(nxt)
                self._set_msg(f"PRIME profile -> {nxt} (reboot required)")
            elif kind == "nv_cycle_clkcap":
                caps = [None, 1500, 1800, 2100]
                cur_idx = getattr(self, "_clk_cap_idx", 0)
                nxt_idx = (cur_idx + (delta or 1)) % len(caps)
                self._clk_cap_idx = nxt_idx
                cap = caps[nxt_idx]
                if cap is None:
                    self.client.set_nvidia_clocks(reset=True)
                    self._set_msg("GPU Clocks unlocked (auto boost).")
                else:
                    self.client.set_nvidia_clocks(min_mhz=210, max_mhz=cap)
                    self._set_msg(f"GPU Clock cap -> 210..{cap} MHz")
            elif kind == "nv_toggle_s0ix":
                nxt = not bool(arg)
                job = self.client.run_nvidia_job("modprobe_update", {"enable_s0ix": nxt}, wait=False)
                with self._lock:
                    self._nv_job_id = job.get("job_id")
                    self.nv_job = job
                self._wake_evt.set()
                self._set_msg(f"Applying S0ix={nxt} + initramfs update...")
            elif kind == "nv_cycle_rtd3":
                modes = ["off", "coarse", "fine", "s0ix"]
                cur_m = modes[arg] if 0 <= int(arg) < len(modes) else "fine"
                nxt = modes[(modes.index(cur_m) + (delta or 1)) % len(modes)]
                job = self.client.run_nvidia_job("modprobe_update", {"dynamic_power_management": nxt}, wait=False)
                with self._lock:
                    self._nv_job_id = job.get("job_id")
                    self.nv_job = job
                self._wake_evt.set()
                self._set_msg(f"Applying RTD3={nxt} + initramfs update...")
            elif kind == "nv_toggle_rebar":
                nxt = not bool(arg)
                job = self.client.run_nvidia_job("modprobe_update", {"enable_rebar": nxt}, wait=False)
                with self._lock:
                    self._nv_job_id = job.get("job_id")
                    self.nv_job = job
                self._wake_evt.set()
                self._set_msg(f"Applying ReBAR={nxt} + initramfs update...")
            elif kind == "nv_toggle_vram":
                nxt = not bool(arg)
                job = self.client.run_nvidia_job("modprobe_update", {"preserve_vram": nxt}, wait=False)
                with self._lock:
                    self._nv_job_id = job.get("job_id")
                    self.nv_job = job
                self._wake_evt.set()
                self._set_msg(f"Applying PreserveVRAM={nxt} + initramfs update...")
            self._refresh(include_nv=kind.startswith("nv_"))
        except Exception as exc:
            self._set_msg(str(exc), err=True)

    def _draw(self) -> None:
        self.scr.erase()
        h, w = self.scr.getmaxyx()

        c_hdr = curses.color_pair(1) | curses.A_BOLD
        c_tab_act = curses.color_pair(2) | curses.A_BOLD
        c_sel = curses.color_pair(3) | curses.A_BOLD
        c_ok = curses.color_pair(4)
        c_warn = curses.color_pair(5)
        c_err = curses.color_pair(6) | curses.A_BOLD

        with self._lock:
            snap = self.snap
            daemon_up = self.daemon_up
            nv = self.nv_status
            nv_job = dict(self.nv_job) if self.nv_job else None
            modal = self._modal_alert
            status_msg = self.status_msg
            status_is_err = self.status_is_err

        # Header bar
        pf = snap.power_fan
        gpu = snap.gpu
        sys_st = snap.system
        if nv and nv.safe_mode.safe_mode_active:
            drv_tag = "SAFE-MODE(iGPU)"
        elif nv and nv.installed_branch:
            drv_tag = f"{nv.installed_branch} {nv.loaded_version or nv.installed_version or ''}".strip()
            if nv.reboot_required:
                drv_tag += " [REBOOT REQ]"
        elif nv is None:
            drv_tag = "loading..."
        else:
            drv_tag = "none"
        title = (
            f" LEGIONCTL TUI  |  BIOS:{snap.bios_version or '?'}  "
            f"|  Daemon:{'ON' if daemon_up else 'DIRECT'}  "
            f"|  Kmod:{'ON' if pf.ext_module_loaded else 'OFF'}  "
            f"|  DRV:{drv_tag} "
        )
        self._safe_add(0, 0, title.ljust(w - 1), c_hdr)

        # Tabs
        x = 1
        for i, t in enumerate(TABS):
            attr = c_tab_act if i == self.tab else curses.A_DIM
            label = f" {t} "
            self._safe_add(1, x, label, attr)
            x += len(label) + 1

        # Live telemetry ribbon
        f1 = pf.fans[0].rpm if len(pf.fans) > 0 else None
        f2 = pf.fans[1].rpm if len(pf.fans) > 1 else None
        cpu_str = f"CPU {pf.cpu_temp_c or 0:4.1f}°C {_bar(pf.cpu_temp_c, 100, 10)}"
        gpu_str = f"GPU {gpu.temp_c or 0:2d}°C {gpu.power_draw_w or 0:5.1f}W {_bar(gpu.power_draw_w, gpu.power_max_w or 115, 10)}"
        fan_str = f"FANS {f1 or 0}/{f2 or 0} RPM"
        bat_str = f"BAT {sys_st.battery_capacity_pct or 0}% ({'AC' if sys_st.ac_online else 'DC'})"
        self._safe_add(3, 2, f"{cpu_str}   {gpu_str}", c_ok)
        self._safe_add(4, 2, f"{fan_str}   {bat_str}   MODE: {(pf.thermal_mode or '?').upper()}", c_warn)
        self._safe_add(5, 1, "─" * max(1, w - 3), curses.A_DIM)

        # Dynamic NVIDIA job progress banner (visible whenever a job runs or on Tab 6)
        list_y = 6
        show_job = bool(nv_job and (nv_job.get("state") == "running" or (self.tab == 5 and nv_job.get("state") in ("ok", "failed"))))
        if show_job and nv_job is not None and h >= 12:
            jstate = str(nv_job.get("state") or "running")
            pct = float(nv_job.get("percent") or 0.0)
            pbar = _bar(pct, 100.0, 20)
            drv_from = nv_job.get("installed_driver") or (nv.installed_package if nv else None) or "none"
            drv_to = nv_job.get("target_driver") or ""
            arrow = f" {drv_from} -> {drv_to}" if drv_to else f" ({drv_from})"
            dl = f" | DL: {nv_job.get('download_text')}" if nv_job.get("download_text") else ""
            el = nv_job.get("elapsed_s")
            el_s = f" | {el:.1f}s" if isinstance(el, (int, float)) else ""
            jhdr = f" JOB [{nv_job.get('action')}{arrow}] {pbar} {pct:5.1f}% | {nv_job.get('phase') or 'working'}{dl}{el_s}"
            jattr = c_err if jstate == "failed" else (c_ok if jstate == "ok" else c_warn | curses.A_BOLD)
            self._safe_add(6, 2, jhdr, jattr)
            sub_txt = nv_job.get("error") if jstate == "failed" and nv_job.get("error") else (nv_job.get("current_item") or nv_job.get("detail") or "")
            if sub_txt:
                self._safe_add(7, 4, str(sub_txt), c_err if jstate == "failed" else curses.A_DIM)
                self._safe_add(8, 1, "─" * max(1, w - 3), curses.A_DIM)
                list_y = 9
            else:
                self._safe_add(7, 1, "─" * max(1, w - 3), curses.A_DIM)
                list_y = 8

        # Action list
        items = self._items_for_tab()
        if items:
            self.sel = max(0, min(len(items) - 1, self.sel))
        max_rows = max(1, h - list_y - 3)
        scroll = max(0, self.sel - max_rows + 1)
        for row_i, idx in enumerate(range(scroll, min(len(items), scroll + max_rows))):
            label, val_s, _act = items[idx]
            y = list_y + row_i
            prefix = "▸ " if idx == self.sel else "  "
            line = f"{prefix}{label:<36} {val_s}"
            self._safe_add(y, 2, line.ljust(max(1, w - 4)), c_sel if idx == self.sel else 0)

        # Footer / status bar
        self._safe_add(h - 2, 1, "─" * max(1, w - 3), curses.A_DIM)
        self._safe_add(h - 1, 2, status_msg, c_err if status_is_err else c_ok)

        # Centered modal popup (e.g. reboot required notice)
        if modal is not None and h >= 10 and w >= 36:
            m_title, m_lines = modal
            content_w = max([len(m_title) + 4, *(len(line) for line in m_lines)], default=30)
            box_w = min(w - 4, max(34, content_w + 4))
            box_h = min(h - 4, len(m_lines) + 4)
            top = max(1, (h - box_h) // 2)
            left = max(1, (w - box_w) // 2)
            inner_w = box_w - 2
            m_attr = c_warn | curses.A_BOLD
            self._safe_add(top, left, "┌" + "─" * inner_w + "┐", m_attr)
            hdr_txt = f" {m_title} ".center(inner_w, "─")
            self._safe_add(top + 1, left, "│" + hdr_txt[:inner_w] + "│", m_attr)
            max_body = box_h - 3
            for row_i in range(max_body):
                txt = m_lines[row_i] if row_i < len(m_lines) else ""
                padded = f" {txt}".ljust(inner_w)[:inner_w]
                line_attr = c_hdr if row_i == len(m_lines) - 1 and txt.startswith("[") else 0
                self._safe_add(top + 2 + row_i, left, "│", m_attr)
                self._safe_add(top + 2 + row_i, left + 1, padded, line_attr)
                self._safe_add(top + 2 + row_i, left + 1 + inner_w, "│", m_attr)
            self._safe_add(top + box_h - 1, left, "└" + "─" * inner_w + "┘", m_attr)

        self.scr.refresh()

    def run(self) -> None:
        curses.curs_set(0)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)
        curses.init_pair(2, curses.COLOR_BLACK, curses.COLOR_GREEN)
        curses.init_pair(3, curses.COLOR_BLACK, curses.COLOR_WHITE)
        curses.init_pair(4, curses.COLOR_GREEN, -1)
        curses.init_pair(5, curses.COLOR_YELLOW, -1)
        curses.init_pair(6, curses.COLOR_RED, -1)
        self.scr.timeout(120)

        bg = threading.Thread(target=self._bg_poll_loop, name="legion-tui-bg", daemon=True)
        bg.start()
        try:
            while True:
                self._draw()
                ch = self.scr.getch()
                if ch == -1:
                    continue
                if self._modal_alert is not None:
                    if ch in (10, 13, curses.KEY_ENTER, ord(" "), 27, ord("q"), ord("Q")):
                        self._modal_alert = None
                    continue
                if ch in (ord("q"), ord("Q"), 27):
                    break
                if ch in (ord("r"), ord("R")):
                    self._refresh(include_nv=True)
                    self._set_msg("Refreshing hardware telemetry & driver info...")
                elif ord("1") <= ch <= ord("6"):
                    with self._lock:
                        self.tab = ch - ord("1")
                        self.sel = 0
                    if self.tab == 5:
                        self._wake_evt.set()
                elif ch == 9:  # Tab
                    with self._lock:
                        self.tab = (self.tab + 1) % len(TABS)
                        self.sel = 0
                    if self.tab == 5:
                        self._wake_evt.set()
                elif ch == curses.KEY_BTAB:
                    with self._lock:
                        self.tab = (self.tab - 1) % len(TABS)
                        self.sel = 0
                    if self.tab == 5:
                        self._wake_evt.set()
                elif ch in (curses.KEY_UP, ord("k")):
                    items = self._items_for_tab()
                    if items:
                        self.sel = (self.sel - 1) % len(items)
                elif ch in (curses.KEY_DOWN, ord("j")):
                    items = self._items_for_tab()
                    if items:
                        self.sel = (self.sel + 1) % len(items)
                elif ch in (curses.KEY_RIGHT, ord("l"), ord("+"), ord("=")):
                    items = self._items_for_tab()
                    if items:
                        self._execute(items[self.sel][2], +1)
                elif ch in (curses.KEY_LEFT, ord("h"), ord("-")):
                    items = self._items_for_tab()
                    if items:
                        self._execute(items[self.sel][2], -1)
                elif ch in (10, 13, curses.KEY_ENTER, ord(" ")):
                    items = self._items_for_tab()
                    if items:
                        self._execute(items[self.sel][2], 0)
        finally:
            self._stop_evt.set()
            self._wake_evt.set()
            bg.join(timeout=1.0)


def run_tui() -> None:
    curses.wrapper(lambda scr: LegionTUI(scr).run())
