"""Battery charging modes, VPC2004 EC toggles, white keyboard backlight, and locks."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from legionctl.core.sysfs import (
    find_battery,
    find_ext_module,
    find_kbd_backlight,
    find_vpc2004,
    is_ac_online,
    read_int,
    read_text,
    write_text,
)
from legionctl.errors import HardwareUnsupportedError


@dataclass
class SystemStatus:
    battery_capacity_pct: int | None
    battery_status: str | None
    battery_power_w: float | None
    ac_online: bool | None
    charge_mode: str  # conservation | rapid | normal
    conservation_mode: bool | None
    rapid_charge: bool | None
    usb_charging: bool | None
    fn_lock: bool | None
    camera_power: bool | None
    kbd_backlight: int | None
    kbd_backlight_max: int | None
    flip_to_start: bool | None
    win_key_lock: bool | None
    touchpad_lock: bool | None
    win_key_lock_supported: bool = True
    touchpad_lock_supported: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SystemStatus":
        return cls(
            battery_capacity_pct=data.get("battery_capacity_pct"),
            battery_status=data.get("battery_status"),
            battery_power_w=data.get("battery_power_w"),
            ac_online=data.get("ac_online"),
            charge_mode=str(data.get("charge_mode", "normal")),
            conservation_mode=data.get("conservation_mode"),
            rapid_charge=data.get("rapid_charge"),
            usb_charging=data.get("usb_charging"),
            fn_lock=data.get("fn_lock"),
            camera_power=data.get("camera_power"),
            kbd_backlight=data.get("kbd_backlight"),
            kbd_backlight_max=data.get("kbd_backlight_max"),
            flip_to_start=data.get("flip_to_start"),
            win_key_lock=data.get("win_key_lock"),
            touchpad_lock=data.get("touchpad_lock"),
            win_key_lock_supported=bool(data.get("win_key_lock_supported", True)),
            touchpad_lock_supported=bool(data.get("touchpad_lock_supported", True)),
        )


class SystemController:
    def get_status(self) -> SystemStatus:
        vpc = find_vpc2004()
        ext = find_ext_module()
        bat = find_battery()
        kbd = find_kbd_backlight()

        cons_i = read_int(vpc / "conservation_mode") if vpc else None
        rapid_i = read_int(ext / "rapid_charge") if ext else None
        cons = None if cons_i is None else bool(cons_i)
        rapid = None if rapid_i is None else bool(rapid_i)

        if cons:
            charge_mode = "conservation"
        elif rapid:
            charge_mode = "rapid"
        else:
            charge_mode = "normal"

        pwr_uw = read_int(bat / "power_now") if bat else None
        if pwr_uw is None and bat:
            curr = read_int(bat / "current_now")
            volt = read_int(bat / "voltage_now")
            if curr is not None and volt is not None:
                pwr_uw = (curr * volt) // 1_000_000

        caps = self._parse_ext_caps(ext)
        wk_sup = caps.get("support_winkey", 1) != 0 if ext is not None else True
        tp_sup = caps.get("support_touchpad", 1) != 0 if ext is not None else True

        return SystemStatus(
            battery_capacity_pct=read_int(bat / "capacity") if bat else None,
            battery_status=read_text(bat / "status") if bat else None,
            battery_power_w=round(pwr_uw / 1_000_000.0, 2) if pwr_uw is not None else None,
            ac_online=is_ac_online(),
            charge_mode=charge_mode,
            conservation_mode=cons,
            rapid_charge=rapid,
            usb_charging=self._bool_read(vpc, "usb_charging"),
            fn_lock=self._bool_read(vpc, "fn_lock"),
            camera_power=self._bool_read(vpc, "camera_power"),
            kbd_backlight=read_int(kbd / "brightness") if kbd else None,
            kbd_backlight_max=read_int(kbd / "max_brightness") if kbd else None,
            flip_to_start=self._bool_read(ext, "flip_to_start"),
            win_key_lock=self._bool_read(ext, "win_key_lock") if wk_sup else None,
            touchpad_lock=self._bool_read(ext, "touchpad_lock") if tp_sup else None,
            win_key_lock_supported=wk_sup,
            touchpad_lock_supported=tp_sup,
        )

    @staticmethod
    def _parse_ext_caps(ext) -> dict[str, int]:
        if ext is None:
            return {}
        txt = read_text(ext / "capabilities") or ""
        out: dict[str, int] = {}
        for token in txt.split():
            if "=" in token:
                k, _, v = token.partition("=")
                try:
                    out[k.strip()] = int(v.strip(), 0)
                except ValueError:
                    pass
        return out

    @staticmethod
    def _bool_read(base, name: str) -> bool | None:
        if base is None:
            return None
        v = read_int(base / name)
        return None if v is None else bool(v)

    def set_battery_mode(self, mode: str) -> str:
        m = mode.strip().lower()
        vpc = find_vpc2004()
        ext = find_ext_module()
        if m in ("conservation", "80", "storage"):
            if ext and (ext / "rapid_charge").exists():
                try:
                    write_text(ext / "rapid_charge", "0")
                except Exception:
                    pass
            if not vpc:
                raise HardwareUnsupportedError("VPC2004 ACPI device not found")
            write_text(vpc / "conservation_mode", "1")
            return "conservation"
        if m in ("normal", "standard"):
            if ext and (ext / "rapid_charge").exists():
                try:
                    write_text(ext / "rapid_charge", "0")
                except Exception:
                    pass
            if not vpc:
                raise HardwareUnsupportedError("VPC2004 ACPI device not found")
            write_text(vpc / "conservation_mode", "0")
            return "normal"
        if m in ("rapid", "quick", "fast"):
            if vpc and (vpc / "conservation_mode").exists():
                write_text(vpc / "conservation_mode", "0")
            if not ext:
                raise HardwareUnsupportedError(
                    "Rapid Charge requires legion_wmi_ext kernel module. Run scripts/install-system.sh first."
                )
            write_text(ext / "rapid_charge", "1")
            return "rapid"
        raise ValueError(f"Unknown battery mode '{mode}'. Valid: normal, conservation, rapid")

    def set_vpc_toggle(self, attr: str, enabled: bool) -> None:
        vpc = find_vpc2004()
        if not vpc or not (vpc / attr).exists():
            raise HardwareUnsupportedError(f"VPC2004 attribute '{attr}' not found")
        write_text(vpc / attr, "1" if enabled else "0")

    def set_ext_toggle(self, attr: str, enabled: bool) -> None:
        ext = find_ext_module()
        if not ext or not (ext / attr).exists():
            raise HardwareUnsupportedError(
                f"'{attr}' requires legion_wmi_ext kernel module. Run scripts/install-system.sh first."
            )
        caps = self._parse_ext_caps(ext)
        if attr == "win_key_lock" and caps.get("support_winkey", 1) == 0:
            raise HardwareUnsupportedError("Win-Key Lock is not supported by this BIOS firmware.")
        if attr == "touchpad_lock" and caps.get("support_touchpad", 1) == 0:
            raise HardwareUnsupportedError("Touchpad Lock is not supported by this BIOS firmware.")
        target = 1 if enabled else 0
        try:
            write_text(ext / attr, str(target))
        except (OSError, RuntimeError) as exc:
            if getattr(exc, "errno", None) == 95 or "not supported" in str(exc).lower():
                raise HardwareUnsupportedError(
                    f"'{attr}' is not supported by this BIOS firmware (write rejected)."
                ) from exc
            raise
        rb = read_int(ext / attr)
        if rb is not None and rb != target:
            raise HardwareUnsupportedError(f"'{attr}' write was ignored by BIOS firmware.")

    def set_kbd_backlight(self, level: int) -> int:
        kbd = find_kbd_backlight()
        if not kbd:
            raise HardwareUnsupportedError("Keyboard backlight sysfs LED not found")
        mx = read_int(kbd / "max_brightness") or 2
        if level < 0 or level > mx:
            raise ValueError(f"Keyboard backlight must be between 0 and {mx}")
        write_text(kbd / "brightness", str(level))
        return level
