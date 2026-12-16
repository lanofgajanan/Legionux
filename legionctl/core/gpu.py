"""NVIDIA NVML GPU control (Wayland-native OC & power limit) + Lenovo WMI MUX/cTGP."""

from __future__ import annotations

import atexit
import ctypes
import subprocess
import threading
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from legionctl.config import DEFAULT_GPU_OC_MAX_CORE_MHZ, DEFAULT_GPU_OC_MAX_MEM_MHZ
from legionctl.core.sysfs import find_ext_module, read_int, read_text, write_text
from legionctl.errors import HardwarePermissionError, HardwareUnsupportedError

# NVML return codes & constants
NVML_SUCCESS = 0
NVML_ERROR_NOT_SUPPORTED = 3
NVML_ERROR_NO_PERMISSION = 4
NVML_ERROR_DRIVER_NOT_LOADED = 9
NVML_ERROR_GPU_IS_LOST = 15
NVML_ERROR_RESET_REQUIRED = 17

NVML_TEMPERATURE_GPU = 0
NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_MEM = 2

NVML_COMPUTE_MODE_DEFAULT = 0
NVML_COMPUTE_MODE_PROHIBITED = 2
NVML_COMPUTE_MODE_EXCLUSIVE_PROCESS = 3

COMPUTE_MODE_MAP = {
    "default": NVML_COMPUTE_MODE_DEFAULT,
    "exclusive": NVML_COMPUTE_MODE_EXCLUSIVE_PROCESS,
    "exclusive_process": NVML_COMPUTE_MODE_EXCLUSIVE_PROCESS,
    "prohibited": NVML_COMPUTE_MODE_PROHIBITED,
}
COMPUTE_MODE_NAMES = {
    NVML_COMPUTE_MODE_DEFAULT: "default",
    NVML_COMPUTE_MODE_PROHIBITED: "prohibited",
    NVML_COMPUTE_MODE_EXCLUSIVE_PROCESS: "exclusive",
}

_PCI_DEVICES_ROOT = Path("/sys/bus/pci/devices")
_SYS_MODULE_NVIDIA = Path("/sys/module/nvidia")


@dataclass
class GpuProcess:
    pid: int
    name: str
    used_memory_mb: int
    kind: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class GpuHealthStatus:
    ok: bool
    pci_present: bool
    pci_bus_id: str | None
    runtime_power_status: str | None
    module_loaded: bool
    error_code: int | None
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class _NvmlUtilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


@dataclass
class GpuStatus:
    name: str | None
    driver_version: str | None
    temp_c: int | None
    power_draw_w: float | None
    power_limit_w: float | None
    power_default_w: float | None
    power_min_w: float | None
    power_max_w: float | None
    gpu_clock_mhz: int | None
    mem_clock_mhz: int | None
    gpu_util_pct: int | None
    mem_used_mb: int | None
    mem_total_mb: int | None
    pstate: str | None
    core_offset_mhz: int | None
    mem_offset_mhz: int | None
    max_core_offset_mhz: int
    max_mem_offset_mhz: int
    # Lenovo WMI GPU settings (via legion_wmi_ext)
    gsync_status: int | None
    igpu_mode: int | None
    gpu_working_mode: str | None
    wmi_ctgp_w: int | None
    wmi_power_boost_w: int | None
    wmi_temp_limit_c: int | None
    wmi_gpu_to_cpu_boost_w: int | None
    ext_module_loaded: bool
    power_limit_writable: bool = True
    wmi_limits_supported: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GpuStatus":
        return cls(
            name=data.get("name"),
            driver_version=data.get("driver_version"),
            temp_c=data.get("temp_c"),
            power_draw_w=data.get("power_draw_w"),
            power_limit_w=data.get("power_limit_w"),
            power_default_w=data.get("power_default_w"),
            power_min_w=data.get("power_min_w"),
            power_max_w=data.get("power_max_w"),
            gpu_clock_mhz=data.get("gpu_clock_mhz"),
            mem_clock_mhz=data.get("mem_clock_mhz"),
            gpu_util_pct=data.get("gpu_util_pct"),
            mem_used_mb=data.get("mem_used_mb"),
            mem_total_mb=data.get("mem_total_mb"),
            pstate=data.get("pstate"),
            core_offset_mhz=data.get("core_offset_mhz"),
            mem_offset_mhz=data.get("mem_offset_mhz"),
            max_core_offset_mhz=int(data.get("max_core_offset_mhz", DEFAULT_GPU_OC_MAX_CORE_MHZ)),
            max_mem_offset_mhz=int(data.get("max_mem_offset_mhz", DEFAULT_GPU_OC_MAX_MEM_MHZ)),
            gsync_status=data.get("gsync_status"),
            igpu_mode=data.get("igpu_mode"),
            gpu_working_mode=data.get("gpu_working_mode"),
            wmi_ctgp_w=data.get("wmi_ctgp_w"),
            wmi_power_boost_w=data.get("wmi_power_boost_w"),
            wmi_temp_limit_c=data.get("wmi_temp_limit_c"),
            wmi_gpu_to_cpu_boost_w=data.get("wmi_gpu_to_cpu_boost_w"),
            ext_module_loaded=bool(data.get("ext_module_loaded", False)),
            power_limit_writable=bool(data.get("power_limit_writable", True)),
            wmi_limits_supported=bool(data.get("wmi_limits_supported", True)),
        )


class _PersistentNvml:
    """Thread-safe process-wide NVML library & device handle manager."""

    _lock = threading.Lock()
    _lib: ctypes.CDLL | None = None
    _dev = ctypes.c_void_p()
    _initialized = False
    _atexit_registered = False

    @classmethod
    def acquire(cls) -> tuple[ctypes.CDLL | None, ctypes.c_void_p, bool]:
        with cls._lock:
            if not cls._atexit_registered:
                atexit.register(cls.shutdown)
                cls._atexit_registered = True
            if cls._initialized and cls._lib is not None:
                # Quick health probe in case the GPU transitioned across RTD3 suspend
                u = ctypes.c_uint()
                if cls._lib.nvmlDeviceGetTemperature(cls._dev, NVML_TEMPERATURE_GPU, ctypes.byref(u)) == NVML_SUCCESS:
                    return cls._lib, cls._dev, True
                try:
                    cls._lib.nvmlShutdown()
                except Exception:
                    pass
                cls._initialized = False
            try:
                if cls._lib is None:
                    cls._lib = ctypes.CDLL("libnvidia-ml.so.1")
                if cls._lib.nvmlInit_v2() == NVML_SUCCESS:
                    dev = ctypes.c_void_p()
                    if cls._lib.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(dev)) == NVML_SUCCESS:
                        cls._dev = dev
                        cls._initialized = True
                        return cls._lib, cls._dev, True
            except OSError:
                cls._lib = None
            cls._initialized = False
            return None, ctypes.c_void_p(), False

    @classmethod
    def shutdown(cls) -> None:
        with cls._lock:
            if cls._lib is not None and cls._initialized:
                try:
                    cls._lib.nvmlShutdown()
                except Exception:
                    pass
                cls._initialized = False


class _NvmlSession:
    def __init__(self) -> None:
        self.lib, self.dev, self.ok = _PersistentNvml.acquire()

    def close(self) -> None:
        self.ok = False

    def __enter__(self) -> "_NvmlSession":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _check_nvml_rc(rc: int, op: str) -> None:
    if rc == NVML_SUCCESS:
        return
    if rc == NVML_ERROR_NO_PERMISSION:
        raise HardwarePermissionError(
            f"NVML {op} requires root privileges. Run legionctld service or use sudo."
        )
    if rc == NVML_ERROR_NOT_SUPPORTED:
        raise HardwareUnsupportedError(f"NVML {op} is not supported in the current GPU state.")
    raise RuntimeError(f"NVML {op} failed with error code {rc}")


class GpuController:
    def get_temp_c(self) -> int | None:
        """Fast GPU temperature read via NVML without sysfs or WMI evaluations."""
        with _NvmlSession() as nv:
            if nv.ok and nv.lib:
                u = ctypes.c_uint()
                if nv.lib.nvmlDeviceGetTemperature(nv.dev, NVML_TEMPERATURE_GPU, ctypes.byref(u)) == NVML_SUCCESS:
                    return int(u.value)
        return None

    def get_status(self) -> GpuStatus:
        name = driver = pstate = None
        temp_c = gpu_clk = mem_clk = gpu_util = mem_used = mem_total = None
        pwr_draw = pwr_lim = pwr_def = pwr_min = pwr_max = None
        pwr_writable = False
        core_off = mem_off = None

        with _NvmlSession() as nv:
            if nv.ok and nv.lib:
                lib, dev = nv.lib, nv.dev
                buf = ctypes.create_string_buffer(96)
                if lib.nvmlDeviceGetName(dev, buf, 96) == NVML_SUCCESS:
                    name = buf.value.decode("utf-8", "replace")
                dbuf = ctypes.create_string_buffer(64)
                if lib.nvmlSystemGetDriverVersion(dbuf, 64) == NVML_SUCCESS:
                    driver = dbuf.value.decode("utf-8", "replace")

                u = ctypes.c_uint()
                if lib.nvmlDeviceGetTemperature(dev, NVML_TEMPERATURE_GPU, ctypes.byref(u)) == NVML_SUCCESS:
                    temp_c = int(u.value)
                if lib.nvmlDeviceGetPowerUsage(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pwr_draw = round(u.value / 1000.0, 2)
                mgmt_u = ctypes.c_uint()
                mgmt_rc = lib.nvmlDeviceGetPowerManagementLimit(dev, ctypes.byref(mgmt_u))
                pwr_writable = mgmt_rc == NVML_SUCCESS
                if lib.nvmlDeviceGetEnforcedPowerLimit(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pwr_lim = round(u.value / 1000.0, 1)
                elif pwr_writable:
                    pwr_lim = round(mgmt_u.value / 1000.0, 1)
                if lib.nvmlDeviceGetPowerManagementDefaultLimit(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pwr_def = round(u.value / 1000.0, 1)

                mn, mx = ctypes.c_uint(), ctypes.c_uint()
                if lib.nvmlDeviceGetPowerManagementLimitConstraints(dev, ctypes.byref(mn), ctypes.byref(mx)) == NVML_SUCCESS:
                    pwr_min = round(mn.value / 1000.0, 1)
                    pwr_max = round(mx.value / 1000.0, 1)

                if lib.nvmlDeviceGetClockInfo(dev, NVML_CLOCK_GRAPHICS, ctypes.byref(u)) == NVML_SUCCESS:
                    gpu_clk = int(u.value)
                if lib.nvmlDeviceGetClockInfo(dev, NVML_CLOCK_MEM, ctypes.byref(u)) == NVML_SUCCESS:
                    mem_clk = int(u.value)
                if lib.nvmlDeviceGetPerformanceState(dev, ctypes.byref(u)) == NVML_SUCCESS:
                    pstate = f"P{u.value}"

                util = _NvmlUtilization()
                if lib.nvmlDeviceGetUtilizationRates(dev, ctypes.byref(util)) == NVML_SUCCESS:
                    gpu_util = int(util.gpu)
                mem = _NvmlMemory()
                if lib.nvmlDeviceGetMemoryInfo(dev, ctypes.byref(mem)) == NVML_SUCCESS:
                    mem_used = int(mem.used // (1024 * 1024))
                    mem_total = int(mem.total // (1024 * 1024))

                ci = ctypes.c_int()
                if hasattr(lib, "nvmlDeviceGetGpcClkVfOffset"):
                    if lib.nvmlDeviceGetGpcClkVfOffset(dev, ctypes.byref(ci)) == NVML_SUCCESS:
                        core_off = int(ci.value)
                if hasattr(lib, "nvmlDeviceGetMemClkVfOffset"):
                    if lib.nvmlDeviceGetMemClkVfOffset(dev, ctypes.byref(ci)) == NVML_SUCCESS:
                        mem_off = int(ci.value)

        ext = find_ext_module()
        gsync = read_int(ext / "gsync_status") if ext else None
        igpu = read_int(ext / "igpu_mode") if ext else None
        working_mode = self._decode_working_mode(gsync, igpu)
        raw_ctgp = read_int(ext / "gpu_ctgp") if ext else None
        raw_boost = read_int(ext / "gpu_power_boost") if ext else None
        raw_temp = read_int(ext / "gpu_temp_limit") if ext else None
        raw_g2c = read_int(ext / "gpu_to_cpu_boost") if ext else None
        wmi_sup = bool((raw_ctgp and raw_ctgp > 0) or (raw_temp and raw_temp > 0)) if ext else False

        return GpuStatus(
            name=name,
            driver_version=driver,
            temp_c=temp_c,
            power_draw_w=pwr_draw,
            power_limit_w=pwr_lim,
            power_default_w=pwr_def,
            power_min_w=pwr_min,
            power_max_w=pwr_max,
            gpu_clock_mhz=gpu_clk,
            mem_clock_mhz=mem_clk,
            gpu_util_pct=gpu_util,
            mem_used_mb=mem_used,
            mem_total_mb=mem_total,
            pstate=pstate,
            core_offset_mhz=core_off,
            mem_offset_mhz=mem_off,
            max_core_offset_mhz=DEFAULT_GPU_OC_MAX_CORE_MHZ,
            max_mem_offset_mhz=DEFAULT_GPU_OC_MAX_MEM_MHZ,
            gsync_status=gsync,
            igpu_mode=igpu,
            gpu_working_mode=working_mode,
            wmi_ctgp_w=raw_ctgp if wmi_sup else None,
            wmi_power_boost_w=raw_boost if wmi_sup else None,
            wmi_temp_limit_c=raw_temp if wmi_sup else None,
            wmi_gpu_to_cpu_boost_w=raw_g2c if wmi_sup else None,
            ext_module_loaded=ext is not None,
            power_limit_writable=pwr_writable,
            wmi_limits_supported=wmi_sup,
        )

    @staticmethod
    def _decode_working_mode(gsync: int | None, igpu: int | None) -> str | None:
        if gsync is None and igpu is None:
            return None
        # Live RGCN34WW polarity: GSyncState Off (0) = Hybrid; On (1) = dGPU-Only (MUX direct)
        if gsync == 1:
            return "dgpu-only (reboot if changed)"
        if igpu == 1:
            return "igpu-only"
        if igpu == 2:
            return "hybrid-auto"
        return "hybrid"

    def set_power_limit(self, watts: int) -> int:
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            mn, mx = ctypes.c_uint(), ctypes.c_uint()
            if nv.lib.nvmlDeviceGetPowerManagementLimitConstraints(
                nv.dev, ctypes.byref(mn), ctypes.byref(mx)
            ) == NVML_SUCCESS:
                min_w = int(mn.value // 1000)
                max_w = int(mx.value // 1000)
                if watts < min_w or watts > max_w:
                    raise ValueError(f"GPU power limit {watts}W out of range [{min_w}W..{max_w}W]")
            rc = nv.lib.nvmlDeviceSetPowerManagementLimit(nv.dev, ctypes.c_uint(int(watts * 1000)))
            _check_nvml_rc(rc, "SetPowerManagementLimit")
            return watts

    def set_overclock(
        self, core_mhz: int | None = None, mem_mhz: int | None = None
    ) -> tuple[int | None, int | None]:
        if core_mhz is not None and not (0 <= core_mhz <= DEFAULT_GPU_OC_MAX_CORE_MHZ):
            raise ValueError(
                f"Core offset {core_mhz} MHz outside factory-safe range [0..{DEFAULT_GPU_OC_MAX_CORE_MHZ}] MHz"
            )
        if mem_mhz is not None and not (0 <= mem_mhz <= DEFAULT_GPU_OC_MAX_MEM_MHZ):
            raise ValueError(
                f"Memory offset {mem_mhz} MHz outside factory-safe range [0..{DEFAULT_GPU_OC_MAX_MEM_MHZ}] MHz"
            )

        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            if core_mhz is not None:
                if not hasattr(nv.lib, "nvmlDeviceSetGpcClkVfOffset"):
                    raise HardwareUnsupportedError("Driver does not export nvmlDeviceSetGpcClkVfOffset")
                rc = nv.lib.nvmlDeviceSetGpcClkVfOffset(nv.dev, ctypes.c_int(int(core_mhz)))
                _check_nvml_rc(rc, "SetGpcClkVfOffset")
            if mem_mhz is not None:
                if not hasattr(nv.lib, "nvmlDeviceSetMemClkVfOffset"):
                    raise HardwareUnsupportedError("Driver does not export nvmlDeviceSetMemClkVfOffset")
                rc = nv.lib.nvmlDeviceSetMemClkVfOffset(nv.dev, ctypes.c_int(int(mem_mhz)))
                _check_nvml_rc(rc, "SetMemClkVfOffset")
        return core_mhz, mem_mhz

    def reset_overclock(self) -> None:
        self.set_overclock(0, 0)

    def set_working_mode(self, mode: str) -> str:
        """Set Lenovo MUX / GPU Working Mode via legion_wmi_ext (reboot required for MUX switch)."""
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh first."
            )
        m = mode.strip().lower()
        if m in ("hybrid", "default"):
            write_text(ext / "gsync_status", "0")
            write_text(ext / "igpu_mode", "0")
            return "hybrid (reboot required if switching from dGPU-only)"
        if m in ("dgpu", "dgpu-only", "discrete", "gsync"):
            write_text(ext / "igpu_mode", "0")
            write_text(ext / "gsync_status", "1")
            return "dgpu-only (reboot required to switch MUX)"
        if m in ("igpu", "igpu-only"):
            write_text(ext / "gsync_status", "0")
            write_text(ext / "igpu_mode", "1")
            return "igpu-only (reboot may be required)"
        if m in ("auto", "hybrid-auto"):
            write_text(ext / "gsync_status", "0")
            write_text(ext / "igpu_mode", "2")
            return "hybrid-auto"
        raise ValueError(f"Unknown GPU mode '{mode}'. Valid: hybrid, dgpu, igpu, auto")

    def set_wmi_limit(self, name: str, value: int) -> None:
        ext = find_ext_module()
        if not ext:
            raise HardwareUnsupportedError(
                "legion_wmi_ext kernel module not loaded. Run scripts/install-system.sh first."
            )
        attr_map = {
            "ctgp": "gpu_ctgp",
            "boost": "gpu_power_boost",
            "ppab": "gpu_power_boost",
            "temp": "gpu_temp_limit",
            "temp_limit": "gpu_temp_limit",
            "gpu_to_cpu": "gpu_to_cpu_boost",
        }
        attr = attr_map.get(name.lower())
        if not attr:
            raise ValueError(f"Unknown GPU WMI setting '{name}'. Valid: ctgp, boost, temp, gpu_to_cpu")
        write_text(ext / attr, str(value))
        rb = read_int(ext / attr)
        if rb is not None and rb != int(value):
            raise HardwareUnsupportedError(
                f"GPU WMI '{name}' override is not supported by this BIOS firmware (managed by Thermal Mode)."
            )

    # --- Extended NVML Runtime Controls & Health Monitoring ---
    @staticmethod
    def find_nvidia_pci_device() -> tuple[str | None, str | None]:
        """Scan PCI sysfs for an NVIDIA (0x10de) display/3D controller."""
        if not _PCI_DEVICES_ROOT.exists():
            return None, None
        for dev in sorted(_PCI_DEVICES_ROOT.iterdir()):
            if read_text(dev / "vendor") != "0x10de":
                continue
            cls_txt = read_text(dev / "class") or ""
            if cls_txt.startswith("0x03"):
                rt_status = read_text(dev / "power" / "runtime_status")
                return dev.name, rt_status
        return None, None

    def get_persistence_mode(self) -> bool | None:
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib or not hasattr(nv.lib, "nvmlDeviceGetPersistenceMode"):
                return None
            mode = ctypes.c_uint()
            if nv.lib.nvmlDeviceGetPersistenceMode(nv.dev, ctypes.byref(mode)) == NVML_SUCCESS:
                return bool(mode.value)
        return None

    def set_persistence_mode(self, enabled: bool) -> bool:
        val = 1 if enabled else 0
        with _NvmlSession() as nv:
            if nv.ok and nv.lib and hasattr(nv.lib, "nvmlDeviceSetPersistenceMode"):
                rc = nv.lib.nvmlDeviceSetPersistenceMode(nv.dev, ctypes.c_uint(val))
                if rc == NVML_SUCCESS:
                    return enabled
                if rc != NVML_ERROR_NOT_SUPPORTED:
                    _check_nvml_rc(rc, "SetPersistenceMode")
        # Fallback to nvidia-smi CLI
        res = subprocess.run(
            ["nvidia-smi", "-pm", str(val)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "").strip()
            if "permission" in err.lower() or "insufficient" in err.lower() or "root" in err.lower():
                raise HardwarePermissionError(
                    "NVIDIA persistence mode requires root privileges. Run legionctld service or use sudo."
                )
            raise RuntimeError(f"nvidia-smi -pm {val} failed: {err}")
        return enabled

    def get_compute_mode(self) -> str | None:
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib or not hasattr(nv.lib, "nvmlDeviceGetComputeMode"):
                return None
            mode = ctypes.c_uint()
            if nv.lib.nvmlDeviceGetComputeMode(nv.dev, ctypes.byref(mode)) == NVML_SUCCESS:
                return COMPUTE_MODE_NAMES.get(int(mode.value), str(mode.value))
        return None

    def set_compute_mode(self, mode: str) -> str:
        key = mode.strip().lower()
        if key not in COMPUTE_MODE_MAP:
            raise ValueError(f"Unknown compute mode '{mode}'. Valid: default, exclusive, prohibited")
        code = COMPUTE_MODE_MAP[key]
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            if not hasattr(nv.lib, "nvmlDeviceSetComputeMode"):
                raise HardwareUnsupportedError("Driver does not export nvmlDeviceSetComputeMode")
            rc = nv.lib.nvmlDeviceSetComputeMode(nv.dev, ctypes.c_uint(code))
            _check_nvml_rc(rc, "SetComputeMode")
        return COMPUTE_MODE_NAMES[code]

    def set_locked_gpu_clocks(self, min_mhz: int, max_mhz: int) -> tuple[int, int]:
        mn, mx = int(min_mhz), int(max_mhz)
        if mn < 0 or mx < mn:
            raise ValueError(f"Invalid GPU clock range [{mn}..{mx}] MHz")
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            if not hasattr(nv.lib, "nvmlDeviceSetGpuLockedClocks"):
                raise HardwareUnsupportedError("Driver does not export nvmlDeviceSetGpuLockedClocks")
            rc = nv.lib.nvmlDeviceSetGpuLockedClocks(nv.dev, ctypes.c_uint(mn), ctypes.c_uint(mx))
            _check_nvml_rc(rc, "SetGpuLockedClocks")
        return mn, mx

    def reset_locked_gpu_clocks(self) -> None:
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            if not hasattr(nv.lib, "nvmlDeviceResetGpuLockedClocks"):
                raise HardwareUnsupportedError("Driver does not export nvmlDeviceResetGpuLockedClocks")
            rc = nv.lib.nvmlDeviceResetGpuLockedClocks(nv.dev)
            _check_nvml_rc(rc, "ResetGpuLockedClocks")

    def set_locked_mem_clocks(self, min_mhz: int, max_mhz: int) -> tuple[int, int]:
        mn, mx = int(min_mhz), int(max_mhz)
        if mn < 0 or mx < mn:
            raise ValueError(f"Invalid memory clock range [{mn}..{mx}] MHz")
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            if not hasattr(nv.lib, "nvmlDeviceSetMemoryLockedClocks"):
                raise HardwareUnsupportedError("Driver does not export nvmlDeviceSetMemoryLockedClocks")
            rc = nv.lib.nvmlDeviceSetMemoryLockedClocks(nv.dev, ctypes.c_uint(mn), ctypes.c_uint(mx))
            _check_nvml_rc(rc, "SetMemoryLockedClocks")
        return mn, mx

    def reset_locked_mem_clocks(self) -> None:
        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                raise HardwareUnsupportedError("NVIDIA NVML not available")
            if not hasattr(nv.lib, "nvmlDeviceResetMemoryLockedClocks"):
                raise HardwareUnsupportedError("Driver does not export nvmlDeviceResetMemoryLockedClocks")
            rc = nv.lib.nvmlDeviceResetMemoryLockedClocks(nv.dev)
            _check_nvml_rc(rc, "ResetMemoryLockedClocks")

    def get_processes(self) -> list[GpuProcess]:
        """List running GPU compute/graphics processes via nvidia-smi."""
        procs: dict[tuple[int, str], GpuProcess] = {}
        for kind, query in (
            ("compute", "pid,process_name,used_memory"),
            ("graphics", "pid,process_name,used_memory"),
        ):
            flag = "--query-compute-apps=" if kind == "compute" else "--query-apps="
            try:
                res = subprocess.run(
                    ["nvidia-smi", f"{flag}{query}", "--format=csv,noheader,nounits"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if res.returncode != 0:
                continue
            for line in res.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 2:
                    continue
                try:
                    pid = int(parts[0])
                except ValueError:
                    continue
                name = parts[1]
                mem_mb = 0
                if len(parts) >= 3:
                    try:
                        mem_mb = int(float(parts[2]))
                    except ValueError:
                        mem_mb = 0
                key = (pid, kind)
                procs[key] = GpuProcess(pid=pid, name=name, used_memory_mb=mem_mb, kind=kind)
        return sorted(procs.values(), key=lambda p: (p.pid, p.kind))

    def check_health(self) -> GpuHealthStatus:
        """Non-waking runtime health probe suitable for watchdogs & Safe Driver Mode."""
        bdf, rt_status = self.find_nvidia_pci_device()
        mod_loaded = _SYS_MODULE_NVIDIA.exists()
        if bdf is None:
            return GpuHealthStatus(
                ok=True,
                pci_present=False,
                pci_bus_id=None,
                runtime_power_status=None,
                module_loaded=mod_loaded,
                error_code=None,
                reason="No NVIDIA PCI device visible (iGPU-only MUX or absent)",
            )
        if rt_status == "suspended" and mod_loaded:
            return GpuHealthStatus(
                ok=True,
                pci_present=True,
                pci_bus_id=bdf,
                runtime_power_status=rt_status,
                module_loaded=True,
                error_code=None,
                reason="GPU asleep in RTD3 D3Cold",
            )
        if not mod_loaded:
            return GpuHealthStatus(
                ok=False,
                pci_present=True,
                pci_bus_id=bdf,
                runtime_power_status=rt_status,
                module_loaded=False,
                error_code=NVML_ERROR_DRIVER_NOT_LOADED,
                reason="nvidia kernel module is not loaded while dGPU PCI device is active",
            )

        with _NvmlSession() as nv:
            if not nv.ok or not nv.lib:
                return GpuHealthStatus(
                    ok=False,
                    pci_present=True,
                    pci_bus_id=bdf,
                    runtime_power_status=rt_status,
                    module_loaded=True,
                    error_code=NVML_ERROR_DRIVER_NOT_LOADED,
                    reason="NVML failed to initialize or attach to NVIDIA GPU",
                )
            u = ctypes.c_uint()
            rc = nv.lib.nvmlDeviceGetTemperature(nv.dev, NVML_TEMPERATURE_GPU, ctypes.byref(u))
            if rc == NVML_SUCCESS:
                return GpuHealthStatus(
                    ok=True,
                    pci_present=True,
                    pci_bus_id=bdf,
                    runtime_power_status=rt_status,
                    module_loaded=True,
                    error_code=None,
                    reason="NVML healthy",
                )
            fatal_msgs = {
                NVML_ERROR_DRIVER_NOT_LOADED: "NVIDIA driver not loaded (NVML error 9)",
                NVML_ERROR_GPU_IS_LOST: "NVIDIA GPU has fallen off the PCIe bus (NVML_ERROR_GPU_IS_LOST)",
                NVML_ERROR_RESET_REQUIRED: "NVIDIA GPU requires a reset (NVML_ERROR_RESET_REQUIRED)",
            }
            return GpuHealthStatus(
                ok=False,
                pci_present=True,
                pci_bus_id=bdf,
                runtime_power_status=rt_status,
                module_loaded=True,
                error_code=int(rc),
                reason=fatal_msgs.get(int(rc), f"NVML temperature probe failed with code {rc}"),
            )
