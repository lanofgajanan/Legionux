"""GNOME Wayland DisplayConfig (HDR BT2100, Refresh Rate, VRR) + Lenovo Panel Overdrive."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from legionctl.core.sysfs import (
    HardwareUnsupportedError,
    find_ext_module,
    read_int,
    write_text,
)

MUTTER_BUS = "org.gnome.Mutter.DisplayConfig"
MUTTER_PATH = "/org/gnome/Mutter/DisplayConfig"

COLOR_MODE_SDR = 0
COLOR_MODE_HDR_BT2100 = 2


@dataclass
class DisplayStatus:
    connector: str
    display_name: str
    vendor: str
    product: str
    width: int
    height: int
    refresh_hz: float
    current_mode_id: str
    available_refresh_rates: list[float]
    vrr_supported: bool
    vrr_enabled: bool
    hdr_supported: bool
    hdr_enabled: bool
    color_mode: int
    overdrive: bool | None
    scale: float
    is_builtin: bool
    overdrive_supported: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "DisplayStatus":
        return cls(
            connector=str(data["connector"]),
            display_name=str(data.get("display_name", data["connector"])),
            vendor=str(data.get("vendor", "")),
            product=str(data.get("product", "")),
            width=int(data.get("width", 0)),
            height=int(data.get("height", 0)),
            refresh_hz=float(data.get("refresh_hz", 60.0)),
            current_mode_id=str(data.get("current_mode_id", "")),
            available_refresh_rates=[float(r) for r in data.get("available_refresh_rates", [])],
            vrr_supported=bool(data.get("vrr_supported", False)),
            vrr_enabled=bool(data.get("vrr_enabled", False)),
            hdr_supported=bool(data.get("hdr_supported", False)),
            hdr_enabled=bool(data.get("hdr_enabled", False)),
            color_mode=int(data.get("color_mode", 0)),
            overdrive=data.get("overdrive"),
            scale=float(data.get("scale", 1.0)),
            is_builtin=bool(data.get("is_builtin", False)),
            overdrive_supported=bool(data.get("overdrive_supported", False)),
        )


class DisplayController:
    def __init__(self) -> None:
        self._dbus_proxy: Any = None

    def _proxy(self):
        if self._dbus_proxy is None:
            from gi.repository import Gio  # type: ignore

            self._dbus_proxy = Gio.DBusProxy.new_for_bus_sync(
                Gio.BusType.SESSION,
                Gio.DBusProxyFlags.NONE,
                None,
                MUTTER_BUS,
                MUTTER_PATH,
                MUTTER_BUS,
                None,
            )
        return self._dbus_proxy

    def _get_raw_state(self):
        proxy = self._proxy()
        res = proxy.call_sync("GetCurrentState", None, 0, 5000, None)
        return res.unpack()

    def get_displays(self) -> list[DisplayStatus]:
        try:
            _serial, monitors, logical_monitors, _props = self._get_raw_state()
        except Exception:
            return []

        scale_by_conn: dict[str, float] = {}
        for lm in logical_monitors:
            _x, _y, scale, _transform, _primary, lm_mons, _lm_props = lm
            for m_spec in lm_mons:
                scale_by_conn[m_spec[0]] = float(scale)

        od_supported = self.is_overdrive_supported()
        overdrive = self.get_overdrive() if od_supported else None
        results: list[DisplayStatus] = []
        for mon_info, modes, mon_props in monitors:
            conn, vendor, product, _serial_str = mon_info
            cur_mode = None
            for m in modes:
                if m[6].get("is-current"):
                    cur_mode = m
                    break
            if cur_mode is None and modes:
                cur_mode = modes[0]
            if cur_mode is None:
                continue

            mode_id, w, h, hz, _pref_scale, _scales, mode_props = cur_mode
            same_res_modes = [m for m in modes if m[1] == w and m[2] == h]
            rates = sorted({round(float(m[3]), 2) for m in same_res_modes}, reverse=True)
            vrr_supported = any(
                m[6].get("refresh-rate-mode") == "variable" for m in same_res_modes
            )
            vrr_enabled = mode_props.get("refresh-rate-mode") == "variable"

            color_mode = int(mon_props.get("color-mode", 0))
            supported_cm = list(mon_props.get("supported-color-modes", [0]))
            hdr_supported = COLOR_MODE_HDR_BT2100 in supported_cm
            hdr_enabled = color_mode == COLOR_MODE_HDR_BT2100

            results.append(
                DisplayStatus(
                    connector=conn,
                    display_name=str(mon_props.get("display-name", conn)),
                    vendor=vendor,
                    product=product.strip(),
                    width=int(w),
                    height=int(h),
                    refresh_hz=round(float(hz), 2),
                    current_mode_id=mode_id,
                    available_refresh_rates=rates,
                    vrr_supported=vrr_supported,
                    vrr_enabled=vrr_enabled,
                    hdr_supported=hdr_supported,
                    hdr_enabled=hdr_enabled,
                    color_mode=color_mode,
                    overdrive=overdrive if (mon_props.get("is-builtin", False) and od_supported) else None,
                    scale=scale_by_conn.get(conn, 1.0),
                    is_builtin=bool(mon_props.get("is-builtin", False)),
                    overdrive_supported=od_supported if mon_props.get("is-builtin", False) else False,
                )
            )
        return results

    def _apply_change(
        self,
        connector: str | None = None,
        hdr: bool | None = None,
        refresh_hz: float | None = None,
        vrr: bool | None = None,
        persistent: bool = True,
    ) -> DisplayStatus:
        from gi.repository import GLib  # type: ignore

        serial, monitors, logical_monitors, _global_props = self._get_raw_state()
        mon_by_conn = {m[0][0]: m for m in monitors}

        target_conn = connector
        if target_conn is None:
            # Prefer built-in panel
            for conn, m in mon_by_conn.items():
                if m[2].get("is-builtin"):
                    target_conn = conn
                    break
            if target_conn is None and monitors:
                target_conn = monitors[0][0][0]
        if target_conn not in mon_by_conn:
            raise ValueError(f"Display connector '{target_conn}' not found")

        new_logical = []
        for lm in logical_monitors:
            x, y, scale, transform, primary, lm_mons, _lm_props = lm
            new_lm_mons = []
            for m_spec in lm_mons:
                conn = m_spec[0]
                _mon_info, modes, mon_props = mon_by_conn[conn]
                cur_mode = next((m for m in modes if m[6].get("is-current")), modes[0])
                chosen_mode_id = cur_mode[0]
                cur_w, cur_h, cur_hz = cur_mode[1], cur_mode[2], float(cur_mode[3])
                cur_vrr = cur_mode[6].get("refresh-rate-mode") == "variable"
                cur_color_mode = int(mon_props.get("color-mode", 0))

                m_props_out: dict[str, Any] = {}
                if conn == target_conn:
                    want_hz = refresh_hz if refresh_hz is not None else cur_hz
                    want_vrr = vrr if vrr is not None else cur_vrr
                    candidates = [m for m in modes if m[1] == cur_w and m[2] == cur_h]
                    # Filter by VRR preference first
                    vrr_matches = [
                        m
                        for m in candidates
                        if (m[6].get("refresh-rate-mode") == "variable") == want_vrr
                    ]
                    pool = vrr_matches or candidates
                    best = min(pool, key=lambda m: abs(float(m[3]) - want_hz))
                    chosen_mode_id = best[0]

                    if hdr is not None:
                        supported_cm = list(mon_props.get("supported-color-modes", [0]))
                        if hdr and COLOR_MODE_HDR_BT2100 not in supported_cm:
                            raise HardwareUnsupportedError(
                                f"Display {conn} does not report BT2100 HDR support"
                            )
                        want_cm = COLOR_MODE_HDR_BT2100 if hdr else COLOR_MODE_SDR
                    else:
                        want_cm = cur_color_mode
                    m_props_out["color-mode"] = GLib.Variant("u", want_cm)
                else:
                    if cur_color_mode != 0:
                        m_props_out["color-mode"] = GLib.Variant("u", cur_color_mode)

                if mon_props.get("is-underscanning"):
                    m_props_out["underscanning"] = GLib.Variant("b", True)

                new_lm_mons.append((conn, chosen_mode_id, m_props_out))
            new_logical.append((int(x), int(y), float(scale), int(transform), bool(primary), new_lm_mons))

        method = 2 if persistent else 1
        args = GLib.Variant(
            "(uua(iiduba(ssa{sv}))a{sv})",
            (int(serial), int(method), new_logical, {}),
        )
        proxy = self._proxy()
        proxy.call_sync("ApplyMonitorsConfig", args, 0, 5000, None)
        displays = self.get_displays()
        for d in displays:
            if d.connector == target_conn:
                return d
        return displays[0]

    def set_hdr(self, enabled: bool, connector: str | None = None) -> DisplayStatus:
        return self._apply_change(connector=connector, hdr=enabled)

    def toggle_hdr(self, connector: str | None = None) -> DisplayStatus:
        displays = self.get_displays()
        if not displays:
            raise HardwareUnsupportedError("No active GNOME Wayland displays found")
        target = next((d for d in displays if connector is None and d.is_builtin), displays[0])
        if connector:
            target = next((d for d in displays if d.connector == connector), target)
        return self.set_hdr(not target.hdr_enabled, connector=target.connector)

    def set_refresh_rate(self, hz: float, connector: str | None = None) -> DisplayStatus:
        return self._apply_change(connector=connector, refresh_hz=hz)

    def set_vrr(self, enabled: bool, connector: str | None = None) -> DisplayStatus:
        return self._apply_change(connector=connector, vrr=enabled)

    def is_overdrive_supported(self) -> bool:
        from legionctl.core.sysfs import read_text

        ext = find_ext_module()
        if not ext:
            return False
        caps = read_text(ext / "capabilities") or ""
        for line in caps.splitlines():
            if line.startswith("support_overdrive="):
                try:
                    if int(line.split("=", 1)[1].strip()) > 0:
                        return True
                except ValueError:
                    pass
        return read_int(ext / "overdrive") == 1

    def get_overdrive(self) -> bool | None:
        ext = find_ext_module()
        if not ext or not self.is_overdrive_supported():
            return None
        v = read_int(ext / "overdrive")
        return None if v is None else bool(v)

    def set_overdrive(self, enabled: bool) -> None:
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh to control Panel Overdrive."
            )
        try:
            write_text(ext / "overdrive", "1" if enabled else "0")
        except OSError as exc:
            raise HardwareUnsupportedError(
                f"Panel Overdrive is not supported by this display/BIOS ({exc.strerror or exc})."
            ) from exc
        actual = read_int(ext / "overdrive")
        if actual is None or bool(actual) != enabled:
            raise HardwareUnsupportedError(
                "Panel Overdrive is not supported by this display/BIOS (WMI support_overdrive=0; hardware did not latch state)"
            )
