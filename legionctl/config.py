"""Persistent configuration, custom fan curves, and hardware safety limits."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


# Factory-safe OC presets & limits extracted from Legion Space SEOverClock/2_parameters.json
DEFAULT_GPU_OC_CORE_MHZ = 150
DEFAULT_GPU_OC_MEM_MHZ = 300
DEFAULT_GPU_OC_MAX_CORE_MHZ = 200
DEFAULT_GPU_OC_MAX_MEM_MHZ = 400
DEFAULT_FAN_MIN_RPM = 1800
DEFAULT_FAN_MAX_RPM = 5400

DEFAULT_SOCKET_PATH = "/run/legionctl/legionctld.sock"


@dataclass
class FanCurvePoint:
    temp_c: int
    rpm: int

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "FanCurvePoint":
        temp_c = int(data["temp_c"])
        rpm = int(data["rpm"])
        if not (0 <= temp_c <= 115):
            raise ValueError(f"Curve point temp_c={temp_c} out of valid range [0..115]")
        if not (0 <= rpm <= 6500):
            raise ValueError(f"Curve point rpm={rpm} out of valid range [0..6500]")
        return cls(temp_c=temp_c, rpm=rpm)


@dataclass
class FanCurveConfig:
    enabled: bool = False
    hysteresis_c: int = 3
    poll_interval_s: float = 2.0
    cpu_points: list[FanCurvePoint] = field(
        default_factory=lambda: [
            FanCurvePoint(45, 1800),
            FanCurvePoint(55, 2300),
            FanCurvePoint(65, 3000),
            FanCurvePoint(75, 3900),
            FanCurvePoint(85, 4800),
            FanCurvePoint(92, 5400),
        ]
    )
    gpu_points: list[FanCurvePoint] = field(
        default_factory=lambda: [
            FanCurvePoint(45, 1800),
            FanCurvePoint(55, 2400),
            FanCurvePoint(65, 3200),
            FanCurvePoint(72, 4100),
            FanCurvePoint(80, 4900),
            FanCurvePoint(85, 5400),
        ]
    )

    def apply_patch(
        self,
        *,
        enabled: bool | None = None,
        hysteresis_c: int | None = None,
        poll_interval_s: float | None = None,
        cpu_points: list[dict[str, int]] | None = None,
        gpu_points: list[dict[str, int]] | None = None,
    ) -> None:
        if enabled is not None:
            self.enabled = bool(enabled)
        if hysteresis_c is not None:
            h = int(hysteresis_c)
            if h < 0 or h > 20:
                raise ValueError(f"hysteresis_c={h} out of valid range [0..20]")
            self.hysteresis_c = h
        if poll_interval_s is not None:
            p = float(poll_interval_s)
            if p < 0.5 or p > 60.0:
                raise ValueError(f"poll_interval_s={p} out of valid range [0.5..60.0]")
            self.poll_interval_s = p
        if cpu_points is not None:
            self.cpu_points = sorted(
                [FanCurvePoint.from_dict(p) for p in cpu_points],
                key=lambda x: x.temp_c,
            )
        if gpu_points is not None:
            self.gpu_points = sorted(
                [FanCurvePoint.from_dict(p) for p in gpu_points],
                key=lambda x: x.temp_c,
            )


@dataclass
class GpuOcConfig:
    enabled: bool = False
    core_offset_mhz: int = 0
    mem_offset_mhz: int = 0
    power_limit_w: int | None = None


@dataclass
class LegionConfig:
    fan_curve: FanCurveConfig = field(default_factory=FanCurveConfig)
    gpu_oc: GpuOcConfig = field(default_factory=GpuOcConfig)
    apply_on_boot: bool = False
    boot_thermal_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LegionConfig":
        fc_raw = data.get("fan_curve", {})
        cpu_pts = [
            FanCurvePoint(int(p["temp_c"]), int(p["rpm"]))
            for p in fc_raw.get("cpu_points", [])
        ]
        gpu_pts = [
            FanCurvePoint(int(p["temp_c"]), int(p["rpm"]))
            for p in fc_raw.get("gpu_points", [])
        ]
        fc = FanCurveConfig(
            enabled=bool(fc_raw.get("enabled", False)),
            hysteresis_c=int(fc_raw.get("hysteresis_c", 3)),
            poll_interval_s=float(fc_raw.get("poll_interval_s", 2.0)),
        )
        if cpu_pts:
            fc.cpu_points = sorted(cpu_pts, key=lambda x: x.temp_c)
        if gpu_pts:
            fc.gpu_points = sorted(gpu_pts, key=lambda x: x.temp_c)

        oc_raw = data.get("gpu_oc", {})
        oc = GpuOcConfig(
            enabled=bool(oc_raw.get("enabled", False)),
            core_offset_mhz=int(oc_raw.get("core_offset_mhz", 0)),
            mem_offset_mhz=int(oc_raw.get("mem_offset_mhz", 0)),
            power_limit_w=(
                int(oc_raw["power_limit_w"])
                if oc_raw.get("power_limit_w") is not None
                else None
            ),
        )
        return cls(
            fan_curve=fc,
            gpu_oc=oc,
            apply_on_boot=bool(data.get("apply_on_boot", False)),
            boot_thermal_mode=data.get("boot_thermal_mode"),
        )


def get_config_path() -> Path:
    if os.geteuid() == 0:
        return Path("/etc/legionctl/config.json")
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "legionctl" / "config.json"


def load_config(path: Path | None = None) -> LegionConfig:
    p = path or get_config_path()
    if not p.exists():
        # Fall back to system config if running as regular user
        sys_p = Path("/etc/legionctl/config.json")
        if p != sys_p and sys_p.exists():
            p = sys_p
        else:
            return LegionConfig()
    try:
        return LegionConfig.from_dict(json.loads(p.read_text(encoding="utf-8")))
    except Exception:
        return LegionConfig()


def save_config(cfg: LegionConfig, path: Path | None = None) -> Path:
    p = path or get_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(cfg.to_dict(), indent=2) + "\n", encoding="utf-8")
    return p
