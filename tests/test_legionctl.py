"""Unit and integration tests for LegionCtl core, daemon RPC, and CLI."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from click.testing import CliRunner

from legionctl import installer
from legionctl.cli import main as cli_main
from legionctl.client import LegionClient
from legionctl.config import FanCurveConfig, FanCurvePoint, LegionConfig
from legionctl.core import nvidia_driver, sysfs
from legionctl.core.fan_curve import FanCurveEngine
from legionctl.core.gpu import GpuHealthStatus, GpuStatus
from legionctl.core.nvidia_driver import NvidiaDriverController, SafeModeState
from legionctl.core.power_fan import FanChannelStatus, PowerFanStatus, PowerLimitAttr
from legionctl.core.system_ctrl import SystemStatus
from legionctl.core.telemetry import SystemSnapshot
from legionctl.daemon import LegionDaemon
from legionctl.errors import HardwarePermissionError, HardwarePolicyError, HardwareUnsupportedError


class FanCurveEngineTests(unittest.TestCase):
    def test_gradual_cooling_eventually_ramps_down(self) -> None:
        cfg = FanCurveConfig(
            enabled=True,
            hysteresis_c=3,
            cpu_points=[FanCurvePoint(45, 1800), FanCurvePoint(65, 3800)],
            gpu_points=[],
        )
        engine = FanCurveEngine(cfg)

        # Ramp up to 65°C -> 3800 RPM (anchor=65)
        cpu_rpm, _ = engine.compute_targets(65.0, None)
        self.assertEqual(cpu_rpm, 3800)

        # Gradual 1°C/poll cooling should hold 3800 until temp <= 62°C (anchor 65 - 3 = 62)
        cpu_rpm, _ = engine.compute_targets(64.0, None)
        self.assertEqual(cpu_rpm, 3800)
        cpu_rpm, _ = engine.compute_targets(63.0, None)
        self.assertEqual(cpu_rpm, 3800)

        # Reaches 62°C (65 - 62 >= 3°C): must step down cleanly (not stay stuck!)
        cpu_rpm, _ = engine.compute_targets(62.0, None)
        self.assertEqual(cpu_rpm, 3500)

        # Immediate ramp UP should never wait for hysteresis
        cpu_rpm, _ = engine.compute_targets(65.0, None)
        self.assertEqual(cpu_rpm, 3800)

        # Reset clears anchor state
        engine.reset()
        cpu_rpm, _ = engine.compute_targets(45.0, None)
        self.assertEqual(cpu_rpm, 1800)


class ConfigTests(unittest.TestCase):
    def test_apply_patch_validates_and_sorts(self) -> None:
        cfg = LegionConfig()
        cfg.fan_curve.apply_patch(
            enabled=True,
            hysteresis_c=4,
            cpu_points=[{"temp_c": 80, "rpm": 4500}, {"temp_c": 50, "rpm": 2100}],
        )
        self.assertTrue(cfg.fan_curve.enabled)
        self.assertEqual(cfg.fan_curve.hysteresis_c, 4)
        self.assertEqual([(p.temp_c, p.rpm) for p in cfg.fan_curve.cpu_points], [(50, 2100), (80, 4500)])

        with self.assertRaises(ValueError):
            cfg.fan_curve.apply_patch(cpu_points=[{"temp_c": 150, "rpm": 3000}])

        reloaded = LegionConfig.from_dict(cfg.to_dict())
        self.assertEqual(reloaded.fan_curve.cpu_points, cfg.fan_curve.cpu_points)


class SysfsCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_root = sysfs._SYS_ROOT
        sysfs.clear_sysfs_cache()

    def tearDown(self) -> None:
        sysfs._SYS_ROOT = self._orig_root
        sysfs.clear_sysfs_cache()

    def test_sysfs_path_cache_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hw0 = root / "class" / "hwmon" / "hwmon0"
            hw0.mkdir(parents=True)
            (hw0 / "name").write_text("k10temp\n", encoding="utf-8")

            sysfs._SYS_ROOT = root
            self.assertEqual(sysfs.find_hwmon("k10temp"), hw0)

            # Cached return even without needing to re-scan unless removed
            with mock.patch.object(sysfs, "_probe_hwmon", side_effect=AssertionError("should hit cache")):
                self.assertEqual(sysfs.find_hwmon("k10temp"), hw0)

            # Remove hwmon0 -> create hwmon1: self-healing invalidation re-probes
            shutil.rmtree(hw0)
            hw1 = root / "class" / "hwmon" / "hwmon1"
            hw1.mkdir(parents=True)
            (hw1 / "name").write_text("k10temp\n", encoding="utf-8")

            self.assertEqual(sysfs.find_hwmon("k10temp"), hw1)

            # Verify kbd backlight probe does not raise when missing or present
            self.assertIsNone(sysfs.find_kbd_backlight())
            kbd = root / "class" / "leds" / "platform::kbd_backlight"
            kbd.mkdir(parents=True)
            self.assertEqual(sysfs.find_kbd_backlight(), kbd)


class DaemonClientRpcTests(unittest.TestCase):
    def _dummy_snapshot(self) -> SystemSnapshot:
        return SystemSnapshot(
            bios_version="RGCN34WW",
            kernel_release="7.0.0-test",
            power_fan=PowerFanStatus(
                thermal_mode="balanced",
                thermal_mode_raw="balanced",
                available_modes=["quiet", "balanced"],
                cpu_temp_c=45.0,
                fans=[FanChannelStatus(1, "CPU Fan", 1800, 0, 1800, 5400)],
                fan_full_speed=False,
                cpu_limits={"ppt_pl1_spl": PowerLimitAttr("ppt_pl1_spl", "PL1", 45, 45, 15, 115, 1)},
                cpu_temp_limit_c=95,
                apu_sppt_limit_w=65,
                cpu_cross_load_w=85,
                ext_module_loaded=True,
                ac_online=False,
            ),
            gpu=GpuStatus(
                "RTX 5060 Mobile", "570.0", 42, 8.5, 115.0, 100.0, 5.0, 115.0,
                210, 405, 0, 512, 8192, "P8", 0, 0, 200, 400, 0, 0, "hybrid",
                100, 15, 87, 0, True,
            ),
            displays=[],
            system=SystemStatus(80, "Discharging", 12.5, False, "conservation", True, False, True, True, False, 1, 2, True, False, False),
            fan_curve=FanCurveConfig(enabled=True),
            gpu_oc_saved=LegionConfig().gpu_oc,
        )

    def test_bad_group_preserves_existing_socket_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "daemon.sock"
            path.write_text("keep")
            with mock.patch("legionctl.daemon.load_config", return_value=LegionConfig()):
                daemon = LegionDaemon(socket_path=str(path), socket_group="missing")
            with mock.patch("legionctl.daemon.grp.getgrnam", side_effect=KeyError):
                with self.assertRaises(KeyError):
                    daemon.serve_forever()
            daemon.socket_group = None
            with self.assertRaises(FileExistsError):
                daemon.serve_forever()
            self.assertEqual(path.read_text(), "keep")

    def test_rpc_error_propagation_and_unified_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "legionctld.sock"
            with mock.patch("legionctl.daemon.load_config", return_value=LegionConfig()):
                daemon = LegionDaemon(socket_path=str(sock_path))

            daemon._last_curve_targets = {"cpu_target_rpm": 2300, "gpu_target_rpm": 2400, "ec_step": 4}
            daemon.pf.set_thermal_mode = mock.Mock(
                side_effect=HardwarePolicyError("disabled on battery")
            )
            daemon.pf.set_fans_auto = mock.Mock(
                side_effect=HardwarePermissionError("root required")
            )
            daemon.disp.get_overdrive = mock.Mock(return_value=True)

            # Avoid real sysfs during boot settings
            with mock.patch.object(daemon, "apply_boot_settings"), mock.patch.object(
                daemon, "_fan_curve_loop"
            ), mock.patch("legionctl.daemon.collect_snapshot", return_value=self._dummy_snapshot()):
                t = threading.Thread(target=daemon.serve_forever, daemon=True)
                t.start()
                # Wait until socket binds
                for _ in range(50):
                    if sock_path.exists():
                        break
                    threading.Event().wait(0.02)
                try:
                    self.assertEqual(sock_path.stat().st_mode & 0o777, 0o600)
                    client = LegionClient(socket_path=str(sock_path))

                    # 1. HardwarePolicyError MUST NOT fall through to direct_fn()
                    with mock.patch.object(client.pf, "set_thermal_mode") as direct_mode:
                        with self.assertRaises(HardwarePolicyError):
                            client.set_thermal_mode("extreme")
                        direct_mode.assert_not_called()

                    # 2. HardwarePermissionError (an OSError subclass) MUST NOT fall through!
                    with mock.patch.object(client.pf, "set_fans_auto") as direct_auto:
                        with self.assertRaises(HardwarePermissionError):
                            client.set_fans_auto()
                        direct_auto.assert_not_called()

                    # 3. get_snapshot uses daemon get_status and preserves daemon_running + curve targets
                    snap = client.get_snapshot(include_display=False)
                    self.assertTrue(snap.daemon_running)
                    self.assertEqual(snap.last_curve_targets["ec_step"], 4)
                    self.assertEqual(snap.power_fan.thermal_mode, "balanced")
                finally:
                    daemon._stop_event.set()
                    t.join(timeout=3.0)

    def test_missing_socket_falls_back_to_direct(self) -> None:
        client = LegionClient(socket_path="/tmp/nonexistent-legionctld-test.sock")
        with mock.patch.object(client.pf, "set_fans_auto") as direct_auto:
            client.set_fans_auto()
            direct_auto.assert_called_once()


class InstallerTests(unittest.TestCase):
    def test_source_fingerprint_tracks_edits_and_ignores_pycache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "legionctl").mkdir()
            (root / "legionctl" / "__init__.py").write_text("__version__ = '1'\n", encoding="utf-8")
            (root / "legionctl" / "__pycache__").mkdir()
            (root / "legionctl" / "__pycache__" / "foo.pyc").write_bytes(b"123")

            fp1 = installer.source_fingerprint(root)
            self.assertIsNotNone(fp1)
            (root / "legionctl" / "__pycache__" / "foo.pyc").write_bytes(b"456")
            self.assertEqual(installer.source_fingerprint(root), fp1)

            (root / "legionctl" / "__init__.py").write_text("__version__ = '2'\n", encoding="utf-8")
            self.assertNotEqual(installer.source_fingerprint(root), fp1)

    def test_check_install_detects_missing_stale_and_synced_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            (src / "legionctl").mkdir(parents=True)
            (src / "scripts").mkdir(parents=True)
            (src / "legionctl" / "__init__.py").write_text("__version__ = '1'\n", encoding="utf-8")
            (src / "scripts" / "install-system.sh").write_text("#!/bin/bash\n", encoding="utf-8")

            state_file = root / "etc" / "install.json"
            mods_root = root / "lib_modules"
            kver = "7.0.0-test"
            ko = mods_root / kver / "extra" / "legion_wmi_ext.ko"
            ko.parent.mkdir(parents=True)
            ko.write_bytes(b"\x00srcversion=ABC123DEF456\x00")

            sys_mod = root / "sys_module"
            sys_mod.mkdir()
            (sys_mod / "srcversion").write_text("ABC123DEF456\n", encoding="utf-8")
            ext_sysfs = root / "ext_sysfs"
            ext_sysfs.mkdir()

            fp = installer.source_fingerprint(src)
            assert fp is not None

            with mock.patch.object(installer, "STATE_FILE", state_file), mock.patch.object(
                installer, "MODULES_ROOT", mods_root
            ), mock.patch.object(installer, "SYS_MODULE_DIR", sys_mod), mock.patch.object(
                installer, "EXT_SYSFS_DIR", ext_sysfs
            ), mock.patch.object(
                installer.os, "uname", return_value=mock.Mock(release=kver)
            ), mock.patch.dict(
                installer.os.environ, {"LEGIONCTL_SOURCE": str(src)}
            ):
                # 1. Missing install.json -> needed
                c1 = installer.check_install()
                self.assertTrue(c1.needed)

                # 2. Synced state, matching ko + daemon fingerprint -> not needed
                installer.write_install_state(str(src), kver, "loaded", path=state_file)
                with mock.patch.object(installer, "_daemon_fingerprint", return_value=(True, fp)):
                    c2 = installer.check_install()
                    self.assertFalse(c2.needed, c2.reasons)

                # 3. Daemon running outdated code -> needed
                with mock.patch.object(installer, "_daemon_fingerprint", return_value=(True, "stale-fp")):
                    c3 = installer.check_install()
                    self.assertTrue(c3.needed)

                # 4. Source code edited -> needed
                (src / "legionctl" / "__init__.py").write_text("__version__ = '2'\n", encoding="utf-8")
                with mock.patch.object(installer, "_daemon_fingerprint", return_value=(True, fp)):
                    c4 = installer.check_install()
                    self.assertTrue(c4.needed)


class NvidiaDriverTests(unittest.TestCase):
    def test_blackwell_requires_open_and_branch_parsing(self) -> None:
        policy_txt = (
            "nvidia-driver-620-open:\n"
            "  Installed: 620.73.04-0ubuntu0.26.04.1\n"
            "  Candidate: 620.73.04-0ubuntu0.26.04.1\n"
            "  Version table:\n"
            " *** 620.73.04-0ubuntu0.26.04.1 500\n"
            "        500 http://in.archive.ubuntu.com/ubuntu resolute-updates/restricted amd64 Packages\n"
            "nvidia-driver-595-open:\n"
            "  Installed: (none)\n"
            "  Candidate: 595.112.07-0ubuntu0.26.04.1\n"
            "  Version table:\n"
            "     595.112.07-0ubuntu0.26.04.1 500\n"
            "     595.58.03-0ubuntu2 500\n"
            "nvidia-driver-595:\n"
            "  Installed: (none)\n"
            "  Candidate: 595.112.07-0ubuntu0.26.04.1\n"
            "  Version table:\n"
            "     595.112.07-0ubuntu0.26.04.1 500\n"
        )
        parsed = NvidiaDriverController._parse_apt_policy(policy_txt)
        self.assertEqual(parsed["nvidia-driver-620-open"]["installed"], "620.73.04-0ubuntu0.26.04.1")
        self.assertEqual(parsed["nvidia-driver-595-open"]["versions"], ["595.112.07-0ubuntu0.26.04.1", "595.58.03-0ubuntu2"])

        ctl = NvidiaDriverController()
        with mock.patch("legionctl.core.nvidia_driver.os.geteuid", return_value=0), mock.patch(
            "legionctl.core.nvidia_driver.shutil.which", return_value="/usr/bin/apt-get"
        ), mock.patch(
            "legionctl.core.nvidia_driver._stream_cmd", return_value=(0, "")
        ), mock.patch.object(
            ctl, "_get_installed_nvidia_packages", return_value={"nvidia-driver-620-open": "620.73.04"}
        ), mock.patch.object(
            ctl, "list_branches", return_value=[]
        ), mock.patch.object(
            ctl, "requires_open_kernel", return_value=True
        ):
            with self.assertRaises(HardwarePolicyError):
                ctl.install_or_update("595")

    def test_modprobe_dropin_safe_mode_and_boot_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hist_path = root / "nvidia-history.json"
            sm_path = root / "nvidia-safe-mode.json"
            mp_path = root / "99-legionctl-nvidia.conf"
            bl_path = root / "99-legionctl-nvidia-safemode.conf"
            guard_log = root / "guard.log"
            sys_mod = root / "sys_module_nvidia"
            proc_ver = root / "proc_nvidia_version"

            ctl = NvidiaDriverController()
            ctl.gpu.find_nvidia_pci_device = mock.Mock(return_value=("0000:01:00.0", "active"))

            with mock.patch.object(nvidia_driver, "HISTORY_PATH", hist_path), mock.patch.object(
                nvidia_driver, "SAFE_MODE_STATE_PATH", sm_path
            ), mock.patch.object(
                nvidia_driver, "MODPROBE_DROPIN_PATH", mp_path
            ), mock.patch.object(
                nvidia_driver, "SAFEMODE_BLACKLIST_PATH", bl_path
            ), mock.patch.object(
                nvidia_driver, "GUARD_LOG_PATH", guard_log
            ), mock.patch.object(
                nvidia_driver, "SYS_MODULE_NVIDIA", sys_mod
            ), mock.patch.object(
                nvidia_driver, "PROC_NVIDIA_VERSION", proc_ver
            ), mock.patch(
                "legionctl.core.nvidia_driver.os.geteuid", return_value=0
            ), mock.patch(
                "legionctl.core.nvidia_driver._run_cmd", return_value=mock.Mock(returncode=0, stdout="on-demand\n", stderr="")
            ):
                # 1. Modprobe dropin write + parse roundtrip
                ctl.update_modprobe_config(
                    dynamic_power_management="s0ix",
                    dynamic_power_vram_threshold=256,
                    enable_s0ix=True,
                    enable_rebar=True,
                    drm_modeset=True,
                    drm_fbdev=True,
                    update_initramfs=False,
                )
                parsed_mp = ctl.get_modprobe_config()
                self.assertEqual(parsed_mp.dynamic_power_management, 3)
                self.assertEqual(parsed_mp.dynamic_power_vram_threshold, 256)
                self.assertTrue(parsed_mp.enable_s0ix)
                self.assertTrue(parsed_mp.enable_rebar)
                self.assertTrue(parsed_mp.drm_modeset)

                # 2. Boot guard detects missing nvidia module + fatal crash -> engages Safe Mode!
                with mock.patch.object(
                    ctl, "_detect_installed_driver_pkg", return_value=("nvidia-driver-620-open", "620-open", "620.73.04")
                ), mock.patch.object(
                    ctl, "detect_kernel_crash_events", return_value=["Fatal NVIDIA Xid hardware/driver fault: Xid 79"]
                ), mock.patch(
                    "legionctl.core.nvidia_driver.find_ext_module", return_value=None
                ):
                    guard_res = ctl.run_boot_guard(dry_run=False)
                    self.assertEqual(guard_res["status"], "engaged_safe_mode")
                    self.assertTrue(bl_path.exists())
                    self.assertIn("blacklist nvidia", bl_path.read_text(encoding="utf-8"))
                    sm_state = ctl.get_safe_mode_state()
                    self.assertTrue(sm_state.safe_mode_active)
                    self.assertEqual(sm_state.previous_prime_mode, "on-demand")

                    # Disable Safe Mode cleanly restores PRIME, removes blacklist, and arms reboot verification
                    sm_off = ctl.disable_safe_mode(update_initramfs=False)
                    self.assertFalse(sm_off.safe_mode_active)
                    self.assertFalse(bl_path.exists())
                    self.assertIsNotNone(sm_off.pending_verification)
                    self.assertEqual(sm_off.pending_verification.get("action"), "safe_mode_off")

                # 3. Healthy boot clears pending_verification
                sys_mod.mkdir()
                proc_ver.write_text("NVRM version: 620.73.04\n", encoding="utf-8")
                with mock.patch.object(
                    ctl, "_get_installed_nvidia_packages", return_value={"nvidia-driver-620-open": "620.73.04"}
                ):
                    snap = ctl.snapshot_current("installed:620-open")
                    snap.verified = False
                    ctl.save_history([snap])

                sm_pending = SafeModeState(
                    safe_mode_active=False,
                    watchdog_enabled=True,
                    pending_verification={"target_package": "nvidia-driver-620-open"},
                )
                ctl.save_safe_mode_state(sm_pending)
                with mock.patch.object(
                    ctl, "_detect_installed_driver_pkg", return_value=("nvidia-driver-620-open", "620-open", "620.73.04")
                ), mock.patch.object(
                    ctl, "detect_kernel_crash_events", return_value=[]
                ), mock.patch(
                    "legionctl.core.nvidia_driver.shutil.which", return_value=None
                ):
                    healthy_res = ctl.run_boot_guard(dry_run=False)
                    self.assertEqual(healthy_res["status"], "healthy")
                    self.assertTrue(healthy_res["verified_pending"])
                    self.assertIsNone(ctl.get_safe_mode_state().pending_verification)
                    self.assertTrue(ctl.get_history()[-1].verified)

    def test_async_daemon_nvidia_job_streaming(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "legionctld.sock"
            with mock.patch("legionctl.daemon.load_config", return_value=LegionConfig()):
                daemon = LegionDaemon(socket_path=str(sock_path))

            def _fake_modprobe(**kwargs):
                cb = kwargs.get("log_cb")
                pcb = kwargs.get("progress_cb")
                if pcb:
                    pcb(
                        {
                            "phase": "Downloading packages",
                            "percent": 42.5,
                            "current_item": "nvidia-driver-620-open",
                            "installed_driver": "nvidia-driver-595-open (595.10)",
                            "target_driver": "nvidia-driver-620-open",
                            "download_done_bytes": 50_000_000,
                            "download_total_bytes": 100_000_000,
                            "download_text": "50.0 MB / 100.0 MB (50%) @ 25.0 MB/s",
                            "download_speed_text": "25.0 MB/s",
                        }
                    )
                if cb:
                    cb("step 1: writing modprobe")
                    cb("step 2: done")
                return {"enable_s0ix": True, "reboot_required": True}

            daemon.nvidia.update_modprobe_config = mock.Mock(side_effect=_fake_modprobe)
            with mock.patch.object(daemon, "apply_boot_settings"), mock.patch.object(
                daemon, "_fan_curve_loop"
            ):
                t = threading.Thread(target=daemon.serve_forever, daemon=True)
                t.start()
                for _ in range(50):
                    if sock_path.exists():
                        break
                    threading.Event().wait(0.02)
                try:
                    self.assertEqual(sock_path.stat().st_mode & 0o777, 0o600)
                    client = LegionClient(socket_path=str(sock_path))
                    idle_st = client.get_nvidia_job_status()
                    self.assertEqual(idle_st["state"], "idle")
                    streamed: list[str] = []
                    prog_events: list[dict] = []
                    res = client.run_nvidia_job(
                        "modprobe_update",
                        {"enable_s0ix": True, "update_initramfs": False},
                        on_line=streamed.append,
                        on_progress=prog_events.append,
                    )
                    self.assertEqual(res["state"], "ok")
                    self.assertTrue(any("step 1" in line for line in streamed))
                    self.assertEqual(res["percent"], 100.0)
                    self.assertIsInstance(res.get("elapsed_s"), float)
                    self.assertTrue(any(p.get("download_text") for p in prog_events))

                    latest = client.get_nvidia_job_status(job_id=res["job_id"])
                    self.assertEqual(latest["installed_driver"], "nvidia-driver-595-open (595.10)")
                    self.assertEqual(latest["target_driver"], "nvidia-driver-620-open")
                    self.assertIn("25.0 MB/s", latest["download_text"])
                finally:
                    daemon._stop_event.set()
                    t.join(timeout=3.0)

    def test_parse_apt_progress_line_and_fast_status_cache(self) -> None:
        from legionctl.core.nvidia_driver import _parse_apt_progress_line

        st: dict = {}
        _parse_apt_progress_line("Need to get 412 MB of archives.", st)
        self.assertEqual(st["download_total_bytes"], 412_000_000)
        self.assertEqual(st["phase"], "Downloading packages")
        self.assertIn("412.0 MB", st["download_text"])

        _parse_apt_progress_line("Get:1 https://archive.ubuntu.com/ubuntu noble nvidia-driver-620-open [12.5 MB]", st)
        self.assertEqual(st["current_item"], "nvidia-driver-620-open")
        self.assertEqual(st["phase"], "Downloading packages")
        self.assertGreater(st["percent"], 0.0)

        _parse_apt_progress_line("dlstatus:al:50.0:Downloading package 1 of 4 (24.5 MB/s)", st)
        self.assertEqual(st["phase"], "Downloading packages")
        self.assertEqual(st["download_speed_text"], "24.5 MB/s")
        self.assertIn("50%", st["download_text"])

        _parse_apt_progress_line("Fetched 412 MB in 16s (25.1 MB/s)", st)
        self.assertEqual(st["download_done_bytes"], 412_000_000)

        _parse_apt_progress_line("pmstatus:nvidia-driver-620-open:60.0:Unpacking nvidia-driver-620-open", st)
        self.assertEqual(st["current_item"], "nvidia-driver-620-open")
        self.assertEqual(st["phase"], "Installing & configuring packages")
        self.assertGreater(st["percent"], 50.0)

        _parse_apt_progress_line("update-initramfs: Generating /boot/initrd.img-7.0.0-48-generic", st)
        self.assertEqual(st["phase"], "Updating initramfs")

        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            ctl = NvidiaDriverController()
            ctl.gpu.find_nvidia_pci_device = mock.Mock(return_value=("0000:01:00.0", "active"))
            ctl.gpu.get_persistence_mode = mock.Mock(return_value=False)
            ctl.gpu.get_compute_mode = mock.Mock(return_value="default")
            with mock.patch.object(nvidia_driver, "HISTORY_PATH", tpath / "hist.json"), mock.patch.object(
                nvidia_driver, "SAFE_MODE_STATE_PATH", tpath / "safe.json"
            ), mock.patch.object(
                nvidia_driver, "MODPROBE_DROPIN_PATH", tpath / "99.conf"
            ), mock.patch.object(
                ctl, "list_branches", return_value=[]
            ) as mock_branches, mock.patch.object(
                ctl, "_get_installed_nvidia_packages", return_value={"nvidia-driver-620-open": "620.73.04"}
            ) as mock_installed, mock.patch.object(
                ctl, "_detect_installed_driver_pkg", return_value=("nvidia-driver-620-open", "620-open", "620.73.04")
            ) as mock_pkg, mock.patch.object(
                ctl, "_get_fast_pkg_policy", return_value="620.73.04"
            ) as mock_policy, mock.patch.object(
                ctl, "_read_proc_version", return_value=("620.73.04", "open")
            ), mock.patch.object(
                ctl, "_get_held_nvidia_packages", return_value=[]
            ) as mock_held, mock.patch.object(
                ctl, "_get_prime_mode", return_value="on-demand"
            ), mock.patch.object(
                ctl, "requires_open_kernel", return_value=True
            ), mock.patch.object(
                ctl, "_read_live_params", return_value={}
            ), mock.patch.object(
                ctl, "_read_gpu_power_info", return_value=("enabled", True, "enabled")
            ), mock.patch.object(
                ctl, "_read_drm_params", return_value={"modeset": True, "fbdev": True}
            ), mock.patch.object(
                ctl, "_get_service_state", return_value=(False, False)
            ), mock.patch.object(
                ctl, "_get_secure_boot_enabled", return_value=False
            ):
                st1 = ctl.get_status(fast=True)
                self.assertEqual(st1.installed_branch, "620-open")
                self.assertEqual(mock_branches.call_count, 0)
                self.assertEqual(mock_installed.call_count, 1)
                self.assertEqual(mock_pkg.call_count, 1)
                self.assertEqual(mock_policy.call_count, 1)
                self.assertEqual(mock_held.call_count, 1)

                st2 = ctl.get_status(fast=True)
                self.assertEqual(st2.installed_branch, "620-open")
                # fast=True second call must reuse cached metadata inside _meta_cache
                self.assertEqual(mock_branches.call_count, 0)
                self.assertEqual(mock_installed.call_count, 1)
                self.assertEqual(mock_pkg.call_count, 1)
                self.assertEqual(mock_policy.call_count, 1)
                self.assertEqual(mock_held.call_count, 1)

                ctl.invalidate_cache()
                ctl.get_status(fast=True)
                self.assertEqual(mock_branches.call_count, 0)
                self.assertEqual(mock_installed.call_count, 2)
                self.assertEqual(mock_pkg.call_count, 2)
                self.assertEqual(mock_policy.call_count, 2)
                self.assertEqual(mock_held.call_count, 2)

    def test_install_or_update_short_circuits_when_reboot_pending(self) -> None:
        from legionctl.core.nvidia_driver import DriverBranch, SafeModeState

        ctl = NvidiaDriverController()
        fake_branch = DriverBranch.from_dict(
            {
                "branch": "620-open",
                "package": "nvidia-driver-620-open",
                "is_open": True,
                "recommended": True,
                "compatible": True,
                "installed": True,
                "installed_version": "620.73.04-0ubuntu0.26.04.1",
                "candidate_version": "620.73.04-0ubuntu0.26.04.1",
            }
        )
        with mock.patch("legionctl.core.nvidia_driver.os.geteuid", return_value=0), mock.patch(
            "legionctl.core.nvidia_driver.shutil.which", return_value="/usr/bin/apt-get"
        ), mock.patch(
            "legionctl.core.nvidia_driver._stream_cmd", return_value=(0, "")
        ), mock.patch(
            "legionctl.core.nvidia_driver._stream_apt_cmd"
        ) as mock_apt_stream, mock.patch(
            "legionctl.core.nvidia_driver._run_cmd",
            return_value=mock.Mock(
                returncode=0,
                stdout="nvidia-driver-620-open:\n  Installed: 620.73.04-0ubuntu0.26.04.1\n  Candidate: 620.73.04-0ubuntu0.26.04.1\n  Version table:\n *** 620.73.04-0ubuntu0.26.04.1 500\n",
                stderr="",
            ),
        ), mock.patch.object(
            ctl, "_get_installed_nvidia_packages", return_value={"nvidia-driver-620-open": "620.73.04-0ubuntu0.26.04.1"}
        ), mock.patch.object(
            ctl, "_detect_installed_driver_pkg", return_value=("nvidia-driver-620-open", "620-open", "620.73.04-0ubuntu0.26.04.1")
        ), mock.patch.object(
            ctl, "list_branches", return_value=[fake_branch]
        ), mock.patch.object(
            ctl, "requires_open_kernel", return_value=True
        ), mock.patch.object(
            ctl, "_read_proc_version", return_value=("595.112.07", "open")
        ), mock.patch.object(
            ctl, "get_safe_mode_state", return_value=SafeModeState(safe_mode_active=False, pending_verification={"target_package": "nvidia-driver-620-open"})
        ), mock.patch.object(
            ctl, "_get_held_nvidia_packages", return_value=[]
        ):
            logs: list[str] = []
            progs: list[dict] = []
            res = ctl.install_or_update(log_cb=logs.append, progress_cb=progs.append)
            self.assertEqual(mock_apt_stream.call_count, 0)
            self.assertTrue(res["already_up_to_date"])
            self.assertTrue(res["reboot_required"])
            self.assertTrue(any("reboot required" in line.lower() for line in logs))
            self.assertEqual(progs[-1]["percent"], 100.0)

    def test_tui_update_button_reboot_required_check(self) -> None:
        from legionctl.core.nvidia_driver import NvidiaDriverStatus, SafeModeState
        from legionctl.tui import LegionTUI

        dummy_snap = DaemonClientRpcTests()._dummy_snapshot()
        scr = mock.MagicMock()
        scr.getmaxyx.return_value = (30, 120)

        with mock.patch("legionctl.tui.LegionClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.get_snapshot.return_value = dummy_snap
            cli.daemon_available.return_value = True
            cli.run_nvidia_job.return_value = {"job_id": "j123", "state": "running", "action": "update", "percent": 0.0}

            tui = LegionTUI(scr)
            tui.tab = 5
            tui.nv_status = NvidiaDriverStatus.from_dict(
                {
                    "installed_package": "nvidia-driver-620-open",
                    "installed_branch": "620-open",
                    "installed_version": "620.73.04-0ubuntu0.26.04.1",
                    "loaded_version": "595.112.07",
                    "update_available": False,
                    "reboot_required": True,
                }
            )
            items = tui._items_for_tab()
            drv_item = next(item for item in items if item[2] == ("nv_update", None))
            self.assertEqual(drv_item[1], "[Installed — REBOOT REQUIRED]")

            # Case 1: reboot pending -> alerts user via status_msg + modal, does NOT start APT job
            tui._execute(("nv_update", None), 0)
            self.assertEqual(cli.run_nvidia_job.call_count, 0)
            self.assertIn("REBOOT REQUIRED", tui.status_msg)
            self.assertIsNotNone(tui._modal_alert)
            with mock.patch("legionctl.tui.curses.color_pair", return_value=0):
                tui._draw()
            self.assertTrue(scr.addstr.called)

            # Case 2: update available & no reboot pending -> starts update job
            tui._modal_alert = None
            tui.nv_status = NvidiaDriverStatus.from_dict(
                {
                    "installed_package": "nvidia-driver-595-open",
                    "installed_branch": "595-open",
                    "installed_version": "595.112.07",
                    "loaded_version": "595.112.07",
                    "candidate_version": "595.120.00",
                    "update_available": True,
                    "reboot_required": False,
                }
            )
            tui._execute(("nv_update", None), 0)
            cli.run_nvidia_job.assert_called_once_with("update", {"latest": False}, wait=False)


class CliSmokeTests(unittest.TestCase):
    def test_new_cli_commands_help_and_json_status(self) -> None:
        runner = CliRunner()
        for args in (
            [],
            ["help"],
            ["--help"],
            ["--no-update", "--help"],
            ["tui", "--help"],
            ["gui", "--help"],
            ["install-app", "--help"],
            ["update", "--help"],
            ["fan", "table", "--help"],
            ["fan", "curve", "--help"],
            ["cpu", "pl", "--help"],
            ["system", "flip-to-start", "--help"],
            ["nvidia", "--help"],
            ["nvidia", "status", "--help"],
            ["nvidia", "job", "--help"],
            ["nvidia", "update", "--help"],
            ["nvidia", "install", "--help"],
            ["nvidia", "rollback", "--help"],
            ["nvidia", "safe-mode", "--help"],
            ["nvidia", "guard-check", "--help"],
        ):
            res = runner.invoke(cli_main, args)
            self.assertEqual(res.exit_code, 0, f"failed args={args}: {res.output}")

        dummy = DaemonClientRpcTests()._dummy_snapshot()
        with mock.patch("legionctl.cli.LegionClient.get_snapshot", return_value=dummy), mock.patch(
            "legionctl.cli.LegionClient.daemon_available", return_value=False
        ):
            res = runner.invoke(cli_main, ["status", "--json"])
            self.assertEqual(res.exit_code, 0, res.output)
            payload = json.loads(res.output)
            self.assertEqual(payload["bios_version"], "RGCN34WW")
            self.assertIn("last_curve_targets", payload)

        from legionctl.core.nvidia_driver import NvidiaDriverStatus, SafeModeState

        reboot_st = NvidiaDriverStatus.from_dict(
            {
                "installed_package": "nvidia-driver-620-open",
                "installed_branch": "620-open",
                "installed_version": "620.73.04-0ubuntu0.26.04.1",
                "loaded_version": "595.112.07",
                "update_available": False,
                "reboot_required": True,
            }
        )
        with mock.patch("legionctl.cli.LegionClient.get_nvidia_status", return_value=reboot_st), mock.patch(
            "legionctl.cli.LegionClient.run_nvidia_job"
        ) as mock_job:
            res = runner.invoke(cli_main, ["--no-update", "nvidia", "update"])
            self.assertEqual(res.exit_code, 0, res.output)
            self.assertEqual(mock_job.call_count, 0)
            self.assertIn("reboot", res.output.lower())


class GuiTests(unittest.TestCase):
    def test_thermal_monitor_and_responsive_columns(self) -> None:
        try:
            from legionctl.gui import widgets
            from legionctl.gui.app import Gtk, Gdk, LegionMainWindow
        except (ImportError, ValueError) as exc:
            self.skipTest(str(exc))
        if Gdk.Display.get_default() is None:
            self.skipTest("GTK display unavailable")

        with mock.patch.object(widgets, "cairo", None):
            monitor = widgets.ThermalMonitor("CPU")
            monitor.update(None, 0, "Idle")
            self.assertFalse(monitor.plot.get_visible())
            self.assertEqual(monitor.value.get_label(), "— °C")
            self.assertIn("0 RPM", monitor.fan.get_label())

        if widgets.cairo is not None:
            monitor = widgets.ThermalMonitor("GPU", gpu=True)
            with mock.patch.object(widgets, "time") as clock:
                clock.monotonic.side_effect = [0, 1, 61]
                monitor.update(63, 2500, "Hybrid")
                monitor.update(None, None, "Hybrid")
                monitor.update(55, 2100, "Hybrid")
            self.assertEqual(list(monitor.samples), [(1, None), (61, 55)])
            self.assertIsNotNone(monitor.plot.get_paintable())
            self.assertEqual(monitor.value.get_label(), "55.0 °C")

        columns = Gtk.Box(spacing=16)
        for width in (300, 400):
            panel = Gtk.Box()
            panel.set_size_request(width, -1)
            columns.append(panel)
        viewport = Gtk.Adjustment(upper=1200)
        viewport.connect("notify::page-size", LegionMainWindow._fit_columns, columns)
        for size, wide in ((900, True), (720, False), (816, True)):
            viewport.set_page_size(size)
            self.assertEqual(columns.get_homogeneous(), wide)
            self.assertEqual(columns.get_orientation(),
                             Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL)


    def test_gui_css_canvas_fallback_and_reboot_guard(self) -> None:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            gi.require_version("Gio", "2.0")
            from gi.repository import Gdk, Gio, Gtk  # type: ignore
        except Exception as exc:
            self.skipTest(f"GTK4 not available: {exc}")

        from legionctl.config import FanCurvePoint
        from legionctl.core.nvidia_driver import NvidiaDriverStatus
        import legionctl.gui.widgets as gui_widgets
        from legionctl.gui.theme import LEGION_DARK_CSS
        from legionctl.gui.app import LegionGuiApp, LegionMainWindow

        Gtk.init()

        # 1. CSS parses with 0 errors
        css_errors: list[str] = []
        provider = Gtk.CssProvider()
        provider.connect("parsing-error", lambda _p, _s, err: css_errors.append(err.message))
        provider.load_from_data(LEGION_DARK_CSS.encode("utf-8"))
        self.assertEqual(css_errors, [])

        # 2. FanCurveCanvas renders cleanly via pycairo MemoryTexture when gi._gi_cairo is absent
        with mock.patch.object(gui_widgets, "_HAS_GI_CAIRO", False):
            canvas = gui_widgets.FanCurveCanvas()
            canvas.update_data(
                [FanCurvePoint(temp_c=45, rpm=2000), FanCurvePoint(temp_c=85, rpm=5000)],
                [FanCurvePoint(temp_c=50, rpm=2200), FanCurvePoint(temp_c=80, rpm=4800)],
                cpu_temp=62.0,
                gpu_temp=58.0,
            )
            self.assertIsNotNone(canvas._picture)
            paintable = canvas._picture.get_paintable()
            self.assertIsNotNone(paintable)
            self.assertGreaterEqual(paintable.get_width(), 520)
            self.assertEqual(paintable.get_height(), 210)

        # 3. Reboot-pending guard on Update Driver button & download progress rendering
        dummy_snap = DaemonClientRpcTests()._dummy_snapshot()
        app = LegionGuiApp()
        app.set_application_id("io.legionux.LegionCtl.TestCurve")
        app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
        app.register(None)
        with mock.patch("legionctl.gui.app.LegionClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.get_snapshot.return_value = dummy_snap
            cli.daemon_available.return_value = True
            cli.get_nvidia_status.return_value = NvidiaDriverStatus.from_dict(
                {
                    "installed_package": "nvidia-driver-620-open",
                    "installed_branch": "620-open",
                    "installed_version": "620.73.04-0ubuntu0.26.04.1",
                    "loaded_version": "595.112.07",
                    "update_available": False,
                    "reboot_required": True,
                }
            )
            cli.get_nvidia_job_status.return_value = {"state": "idle", "percent": 0.0}
            cli.run_nvidia_job.return_value = {"job_id": "g1", "state": "running", "action": "update", "percent": 0.0}

            win = LegionMainWindow(app)
            try:
                nv_reboot = cli.get_nvidia_status.return_value
                win._apply_nvidia_status(nv_reboot)
                self.assertEqual(win.nv_update_btn.get_label(), "Installed (Reboot Required)")

                with mock.patch.object(win, "_show_info_dialog") as mock_dlg:
                    win._on_nv_update_clicked()
                    self.assertEqual(cli.run_nvidia_job.call_count, 0)
                    self.assertEqual(mock_dlg.call_count, 1)
                    self.assertIn("Reboot Required", mock_dlg.call_args[0][0])

                win._apply_nv_job(
                    {
                        "state": "running",
                        "action": "update",
                        "percent": 42.0,
                        "phase": "Downloading packages",
                        "installed_driver": "nvidia-driver-595-open",
                        "target_driver": "nvidia-driver-620-open",
                        "download_text": "168.0 MB / 400.0 MB (42%) @ 22.0 MB/s",
                        "elapsed_s": 7.5,
                    }
                )
                lbl = win.nv_job_lbl.get_label()
                self.assertIn("400.0 MB", lbl)
                self.assertIn("nvidia-driver-620-open", lbl)

                nv_avail = NvidiaDriverStatus.from_dict(
                    {
                        "installed_package": "nvidia-driver-595-open",
                        "installed_branch": "595-open",
                        "installed_version": "595.112.07",
                        "loaded_version": "595.112.07",
                        "candidate_version": "595.120.00",
                        "update_available": True,
                        "reboot_required": False,
                    }
                )
                win._apply_nvidia_status(nv_avail)
                self.assertIn("Update ->", win.nv_update_btn.get_label())
                with mock.patch.object(win, "_start_nv_job") as mock_start:
                    win._on_nv_update_clicked()
                    mock_start.assert_called_once_with(
                        "update", {"latest": False}, "Checking / updating NVIDIA driver..."
                    )

                # Verify clean fan stepper labels (− / + instead of -200), reverse-engineered defaults, and Panel Overdrive guard
                from legionctl.config import DEFAULT_GPU_OC_CORE_MHZ, DEFAULT_GPU_OC_MEM_MHZ
                from legionctl.core.display import DisplayStatus

                self.assertEqual(DEFAULT_GPU_OC_CORE_MHZ, 150)
                self.assertEqual(DEFAULT_GPU_OC_MEM_MHZ, 300)
                self.assertIsNotNone(win.gpu_legion_oc_btn)
                self.assertIsNotNone(win.th_cpu_reset_btn)
                self.assertIn("+150 MHz", win.gpu_core_slider.caption_lbl.get_label())
                self.assertIn("3090 MHz", win.gpu_core_slider.caption_lbl.get_label())
                self.assertIn("+300 MHz", win.gpu_mem_slider.caption_lbl.get_label())
                self.assertIn("12001 MHz", win.gpu_mem_slider.caption_lbl.get_label())
                self.assertEqual(win.nv_clkcap_row.val_lbl.get_label(), "Unlocked")

                self.assertEqual(win.th_fan1_ctrl.dec_btn.get_label(), "−")
                self.assertEqual(win.th_fan1_ctrl.inc_btn.get_label(), "+")

                dummy_snap.power_fan.cpu_limits["ppt_pl1_spl"] = PowerLimitAttr(
                    "ppt_pl1_spl", "PL1", 65, 65, 40, 95, 1
                )
                dummy_snap.displays = [
                    DisplayStatus(
                        connector="eDP-2",
                        display_name="Built-in display",
                        vendor="AUO",
                        product="B153UAN02.H",
                        width=1920,
                        height=1200,
                        refresh_hz=165.0,
                        current_mode_id="1920x1200@165.000+vrr",
                        available_refresh_rates=[165.0, 60.0],
                        vrr_supported=True,
                        vrr_enabled=True,
                        hdr_supported=True,
                        hdr_enabled=True,
                        color_mode=2,
                        overdrive=None,
                        scale=1.0,
                        is_builtin=True,
                        overdrive_supported=False,
                    )
                ]
                dummy_snap.power_fan.available_modes = ["quiet", "balanced", "performance", "extreme", "custom"]
                dummy_snap.system.ac_online = False
                win._apply_snapshot(dummy_snap, True)
                for mode in ("performance", "extreme", "custom"):
                    self.assertFalse(win._ov_mode_tiles[mode].get_sensitive())
                self.assertTrue(win._ov_mode_tiles["balanced"].get_sensitive())
                dummy_snap.system.ac_online = True
                win._apply_snapshot(dummy_snap, True)
                self.assertTrue(win._ov_mode_tiles["performance"].get_sensitive())
                self.assertFalse(win.disp_od_toggle.switch.get_sensitive())
                self.assertIn("65 W", win.th_pl1.caption_lbl.get_label())
                self.assertIn("40 – 95 W", win.th_pl1.caption_lbl.get_label())
            finally:
                win.close()

    def test_display_overdrive_readback_verification(self) -> None:
        from legionctl.core.display import DisplayController

        disp = DisplayController()
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp)
            (ext / "capabilities").write_text("support_overdrive=0\n", encoding="utf-8")
            (ext / "overdrive").write_text("0\n", encoding="utf-8")

            with mock.patch("legionctl.core.display.find_ext_module", return_value=ext):
                self.assertFalse(disp.is_overdrive_supported())
                self.assertIsNone(disp.get_overdrive())
                # Simulating firmware silently ignoring write -> readback remains 0
                with mock.patch("legionctl.core.display.write_text"):
                    with self.assertRaises(HardwareUnsupportedError):
                        disp.set_overdrive(True)

                # When firmware/sysfs latches 1 cleanly, set_overdrive(True) succeeds
                (ext / "capabilities").write_text("support_overdrive=1\n", encoding="utf-8")
                with mock.patch(
                    "legionctl.core.display.write_text",
                    side_effect=lambda p, v: p.write_text(f"{v}\n", encoding="utf-8"),
                ):
                    disp.set_overdrive(True)
                    self.assertTrue(disp.get_overdrive())

    def test_desktop_app_files_and_user_install(self) -> None:
        import os
        import shutil
        import subprocess

        root = Path(__file__).resolve().parent.parent
        desktop_src = root / "desktop" / "io.legionux.LegionCtl.desktop"
        icon_src = root / "desktop" / "io.legionux.LegionCtl.svg"
        script = root / "scripts" / "install-desktop-app.sh"
        self.assertTrue(desktop_src.is_file())
        self.assertTrue(icon_src.is_file())
        self.assertTrue(script.is_file())

        dtxt = desktop_src.read_text(encoding="utf-8")
        self.assertIn("StartupWMClass=io.legionux.LegionCtl", dtxt)
        self.assertIn("Icon=io.legionux.LegionCtl", dtxt)
        if shutil.which("desktop-file-validate"):
            v = subprocess.run(["desktop-file-validate", str(desktop_src)], capture_output=True, text=True)
            self.assertEqual(v.returncode, 0, v.stdout + v.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["HOME"] = tmp
            res = subprocess.run(["bash", str(script), "--user"], env=env, capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            tpath = Path(tmp)
            wrapper = tpath / ".local" / "bin" / "legionctl-gui"
            installed_desktop = tpath / ".local" / "share" / "applications" / "io.legionux.LegionCtl.desktop"
            installed_icon = tpath / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "io.legionux.LegionCtl.svg"
            self.assertTrue(wrapper.is_file())
            self.assertTrue(os.access(wrapper, os.X_OK))
            self.assertTrue(installed_desktop.is_file())
            self.assertTrue(installed_icon.is_file())
            if shutil.which("desktop-file-validate"):
                v2 = subprocess.run(["desktop-file-validate", str(installed_desktop)], capture_output=True, text=True)
                self.assertEqual(v2.returncode, 0, v2.stdout + v2.stderr)

    def test_safe_mode_no_live_modprobe_unload_and_watchdog_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sm_path = root / "nvidia-safe-mode.json"
            bl_path = root / "99-legionctl-nvidia-safemode.conf"
            guard_log = root / "guard.log"

            ctl = NvidiaDriverController()
            ctl.gpu.find_nvidia_pci_device = mock.Mock(return_value=("0000:01:00.0", "active"))

            with mock.patch.object(nvidia_driver, "SAFE_MODE_STATE_PATH", sm_path), mock.patch.object(
                nvidia_driver, "SAFEMODE_BLACKLIST_PATH", bl_path
            ), mock.patch.object(
                nvidia_driver, "GUARD_LOG_PATH", guard_log
            ), mock.patch(
                "legionctl.core.nvidia_driver.os.geteuid", return_value=0
            ), mock.patch(
                "legionctl.core.nvidia_driver.find_ext_module", return_value=None
            ), mock.patch.object(
                ctl, "detect_kernel_crash_events", return_value=[]
            ), mock.patch(
                "legionctl.core.nvidia_driver._run_cmd",
                return_value=mock.Mock(returncode=0, stdout="on-demand\n", stderr=""),
            ) as run_cmd_mock:
                sm = ctl.enable_safe_mode("Test reason", update_initramfs=False)
                self.assertTrue(sm.safe_mode_active)
                self.assertIsNone(sm.pending_verification)
                called_cmds = [call.args[0] for call in run_cmd_mock.call_args_list]
                self.assertFalse(any(cmd[:2] == ["modprobe", "-r"] for cmd in called_cmds))

            with mock.patch("legionctl.daemon.load_config", return_value=LegionConfig()):
                daemon = LegionDaemon(socket_path=str(root / "legionctld.sock"))

            daemon.nvidia._get_prime_mode = mock.Mock(return_value="on-demand")
            daemon.nvidia.enable_safe_mode = mock.Mock()
            daemon.nvidia.detect_kernel_crash_events = mock.Mock(return_value=[])

            unhealthy_no_mod = GpuHealthStatus(
                ok=False,
                pci_present=True,
                pci_bus_id="0000:01:00.0",
                runtime_power_status="active",
                module_loaded=False,
                error_code=9,
                reason="NVML failed to initialize or attach to NVIDIA GPU",
            )
            unhealthy_with_mod = GpuHealthStatus(
                ok=False,
                pci_present=True,
                pci_bus_id="0000:01:00.0",
                runtime_power_status="active",
                module_loaded=True,
                error_code=15,
                reason="NVIDIA GPU is lost",
            )
            healthy = GpuHealthStatus(
                ok=True,
                pci_present=True,
                pci_bus_id="0000:01:00.0",
                runtime_power_status="active",
                module_loaded=True,
                error_code=0,
                reason="NVML healthy",
            )

            # 1. Pending verification pauses watchdog even if NVML cannot attach yet
            daemon.nvidia.get_safe_mode_state = mock.Mock(
                return_value=SafeModeState(
                    safe_mode_active=False,
                    watchdog_enabled=True,
                    pending_verification={"action": "safe_mode_off"},
                )
            )
            daemon.gpu.check_health = mock.Mock(return_value=unhealthy_no_mod)
            for _ in range(4):
                daemon._check_nvidia_watchdog()
            daemon.nvidia.enable_safe_mode.assert_not_called()

            # 2. Without pending_verification, if NVML was never healthy and no fatal kernel fault occurred,
            #    watchdog does not trap user in Safe Mode
            daemon.nvidia.get_safe_mode_state = mock.Mock(
                return_value=SafeModeState(safe_mode_active=False, watchdog_enabled=True)
            )
            for _ in range(4):
                daemon._check_nvidia_watchdog()
            daemon.nvidia.enable_safe_mode.assert_not_called()

            # 3. Once NVML has been healthy in this session, 3 consecutive failures with module loaded engage Safe Mode
            daemon.gpu.check_health = mock.Mock(return_value=healthy)
            daemon._check_nvidia_watchdog()
            self.assertTrue(daemon._nvml_ever_healthy)

            daemon.gpu.check_health = mock.Mock(return_value=unhealthy_with_mod)
            daemon._check_nvidia_watchdog()
            daemon._check_nvidia_watchdog()
            daemon.nvidia.enable_safe_mode.assert_not_called()
            daemon._check_nvidia_watchdog()
            daemon.nvidia.enable_safe_mode.assert_called_once_with("NVIDIA GPU is lost", update_initramfs=False)

            # 4. A real fatal kernel fault engages Safe Mode immediately even before NVML was ever healthy
            daemon.nvidia.enable_safe_mode.reset_mock()
            daemon._nvml_ever_healthy = False
            daemon.gpu.check_health = mock.Mock(return_value=unhealthy_no_mod)
            daemon.nvidia.detect_kernel_crash_events = mock.Mock(
                return_value=["Fatal NVIDIA Xid hardware/driver fault: Xid 79"]
            )
            daemon._check_nvidia_watchdog()
            daemon.nvidia.enable_safe_mode.assert_called_once_with(
                "Fatal NVIDIA Xid hardware/driver fault: Xid 79",
                update_initramfs=False,
            )

    def test_interactive_fan_curve_canvas_and_hardware_capability_guards(self) -> None:
        try:
            import gi

            gi.require_version("Gtk", "4.0")
            gi.require_version("Gdk", "4.0")
            gi.require_version("Gio", "2.0")
            from gi.repository import Gio, Gtk  # type: ignore
        except Exception as exc:
            self.skipTest(f"GTK4 not available: {exc}")

        import legionctl.gui.widgets as gui_widgets
        from legionctl.core.nvidia_driver import NvidiaDriverStatus
        from legionctl.core.system_ctrl import SystemController
        from legionctl.gui.app import LegionGuiApp, LegionMainWindow

        Gtk.init()

        commits: list[tuple[str, list[FanCurvePoint]]] = []
        selections: list[tuple[str, int]] = []
        d_cfg = FanCurveConfig()
        canvas = gui_widgets.FanCurveCanvas(
            on_curve_commit=lambda ch, pts: commits.append((ch, pts)),
            on_selection_changed=lambda ch, idx: selections.append((ch, idx)),
        )
        canvas.update_data(d_cfg.cpu_points, d_cfg.gpu_points, cpu_temp=52.0, gpu_temp=48.0)
        sw, sh = canvas._last_surf_size

        # 1. Click without movement selects GPU point 4 (72°C, 4100 RPM) without firing commit
        gx, gy = canvas._point_to_xy(72, 4100, sw, sh)
        canvas._on_drag_begin(None, gx, gy)  # type: ignore[arg-type]
        canvas._on_drag_end(None, 0.0, 0.0)  # type: ignore[arg-type]
        self.assertEqual((canvas.selected_channel, canvas.selected_index), ("gpu", 3))
        self.assertEqual(len(commits), 0)

        # 2. Dragging CPU point 3 (65°C, 3000 RPM) clamps X between neighbors (55+2=57..75-2=73)
        #    and ignores background poll overwrite mid-drag, committing once on drag-end
        cx, cy = canvas._point_to_xy(65, 3000, sw, sh)
        tx_far, ty_high = canvas._point_to_xy(90, 4400, sw, sh)
        canvas._on_drag_begin(None, cx, cy)  # type: ignore[arg-type]
        self.assertEqual((canvas.selected_channel, canvas.selected_index), ("cpu", 2))
        canvas._on_drag_update(None, tx_far - cx, ty_high - cy)  # type: ignore[arg-type]
        # Background poll mid-drag must not clobber active drag point
        canvas.update_data(d_cfg.cpu_points, d_cfg.gpu_points, cpu_temp=54.0, gpu_temp=49.0)
        dragged_pt = canvas.get_selected_point()
        self.assertIsNotNone(dragged_pt)
        self.assertEqual(dragged_pt.temp_c, 73)  # Clamped below neighbor 75°C - 2°C
        self.assertGreaterEqual(dragged_pt.rpm, 4350)
        self.assertLessEqual(dragged_pt.rpm, 4450)
        canvas._on_drag_end(None, tx_far - cx, ty_high - cy)  # type: ignore[arg-type]
        self.assertEqual(len(commits), 1)
        self.assertEqual(commits[0][0], "cpu")
        self.assertEqual(commits[0][1][2].temp_c, 73)

        # 3. Verify SystemController capability guard for unsupported win_key_lock / touchpad_lock
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp)
            (ext / "capabilities").write_text(
                "support_winkey=0\nsupport_touchpad=0\n", encoding="utf-8"
            )
            (ext / "win_key_lock").write_text("1\n", encoding="utf-8")
            (ext / "touchpad_lock").write_text("1\n", encoding="utf-8")
            (ext / "flip_to_start").write_text("1\n", encoding="utf-8")
            sctl = SystemController()
            with mock.patch("legionctl.core.system_ctrl.find_ext_module", return_value=ext):
                st = sctl.get_status()
                self.assertTrue(st.win_key_lock_supported)
                self.assertFalse(st.touchpad_lock_supported)
                self.assertEqual(st.win_key_lock, True)
                self.assertIsNone(st.touchpad_lock)
                sctl.set_ext_toggle("win_key_lock", False)
                self.assertEqual((ext / "win_key_lock").read_text().strip(), "0")
                with self.assertRaises(HardwareUnsupportedError):
                    sctl.set_ext_toggle("touchpad_lock", False)

        # 4. Verify GUI 1-based fan channel indexes, P1..P6 curve point editing, and unsupported guards
        dummy_snap = DaemonClientRpcTests()._dummy_snapshot()
        dummy_snap.power_fan.ac_online = True
        dummy_snap.system.ac_online = True
        dummy_snap.power_fan.fans = [
            FanChannelStatus(1, "CPU Fan", 1800, 0, 1800, 5400),
            FanChannelStatus(2, "GPU Fan", 1800, 0, 1800, 5400),
        ]
        dummy_snap.gpu.power_limit_writable = False
        dummy_snap.gpu.wmi_limits_supported = False
        dummy_snap.system.win_key_lock_supported = True
        dummy_snap.system.touchpad_lock_supported = False

        app = LegionGuiApp()
        app.set_application_id("io.legionux.LegionCtl.TestCurve2")
        app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
        app.register(None)
        with mock.patch("legionctl.gui.app.LegionClient") as mock_cli_cls:
            cli = mock_cli_cls.return_value
            cli.get_snapshot.return_value = dummy_snap
            cli.daemon_available.return_value = True
            cli.get_nvidia_status.return_value = NvidiaDriverStatus.from_dict(
                {"installed_package": "nvidia-driver-620-open", "loaded_version": "620.73.04"}
            )
            cli.get_nvidia_job_status.return_value = {"state": "idle", "percent": 0.0}

            win = LegionMainWindow(app)
            try:
                win._apply_snapshot(dummy_snap, True)
                # Unsupported VBIOS / WMI controls are cleanly insensitive instead of throwing or sticking ON
                self.assertFalse(win.gpu_power_slider.scale.get_sensitive())
                self.assertFalse(win.gpu_wmi_ctgp.scale.get_sensitive())
                self.assertTrue(win.sys_winkey_row.switch.get_sensitive())
                self.assertFalse(win.sys_tp_row.switch.get_sensitive())

                # Synchronous _run_async execution check for 1-based fan index and curve point stepper
                def _sync_run(_lbl, fn, **_kw):
                    fn()

                with mock.patch.object(win, "_run_async", side_effect=_sync_run):
                    win._set_manual_fan(0, 2600)
                    cli.set_fan_target.assert_called_with(1, 2600)
                    win._set_manual_fan(1, 3200)
                    cli.set_fan_target.assert_called_with(2, 3200)

                    win._select_curve_channel("gpu")
                    win._select_curve_point_idx(3)  # P4 (72°C, 4100 RPM)
                    win._step_selected_curve_point(temp_delta=2, rpm_delta=200)
                    cli.update_fan_curve.assert_called_once()
                    sent_gpu = cli.update_fan_curve.call_args.kwargs["gpu_points"]
                    self.assertEqual(sent_gpu[3]["temp_c"], 74)
                    self.assertEqual(sent_gpu[3]["rpm"], 4300)
            finally:
                win.close()

        # 5. Daemon set_fan_curve immediately steps curve_engine when enabled on AC
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("legionctl.daemon.load_config", return_value=LegionConfig()), mock.patch(
                "legionctl.daemon.save_config"
            ), mock.patch("legionctl.daemon.is_ac_online", return_value=True):
                daemon = LegionDaemon(socket_path=str(Path(tmp) / "legionctld.sock"))
                daemon.pf.get_cpu_temp_c = mock.Mock(return_value=65.0)
                daemon.gpu.get_temp_c = mock.Mock(return_value=55)
                daemon.curve_engine.step = mock.Mock(
                    return_value={"cpu_target_rpm": 3000, "gpu_target_rpm": 2400, "ec_step": 6}
                )
                daemon.dispatch("set_fan_curve", {"enabled": True})
                daemon.curve_engine.step.assert_called_once()
                self.assertEqual(daemon._last_curve_targets["ec_step"], 6)


if __name__ == "__main__":
    unittest.main()
