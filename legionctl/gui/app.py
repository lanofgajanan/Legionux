"""Main GTK4 application and 6-view LegionCtl hardware control window."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # type: ignore

from legionctl import __version__
from legionctl.client import LegionClient
from legionctl.config import (
    DEFAULT_GPU_OC_CORE_MHZ,
    DEFAULT_GPU_OC_MEM_MHZ,
    FanCurveConfig,
    FanCurvePoint,
)
from legionctl.core.nvidia_driver import NvidiaDriverStatus
from legionctl.core.telemetry import SystemSnapshot
from legionctl.gui.theme import LEGION_DARK_CSS
from legionctl.installer import check_install, run_install, wait_for_daemon
from legionctl.gui.widgets import (
    FanCurveCanvas,
    FanSpeedControlRow,
    KpiCard,
    SelectorRow,
    SliderRow,
    ThermalMonitor,
    ToggleRow,
    make_badge,
    make_button,
    make_card,
    make_label,
    set_badge,
)

VIEWS = (
    ("overview", "Overview", "Temperatures, fan speeds and system controls"),
    ("thermal", "Cooling", "Fan curves, manual cooling and CPU power limits"),
    ("gpu", "Graphics", "Clock offsets, power limits and graphics mode"),
    ("display", "Display", "Refresh rate, color and panel response"),
    ("battery", "Battery & devices", "Charging, backlight and device controls"),
    ("nvidia", "Driver", "Driver updates, rollback and recovery"),
)

NAV_ICONS = {
    "overview": "view-grid-symbolic",
    "thermal": "system-run-symbolic",
    "gpu": "preferences-system-symbolic",
    "display": "video-display-symbolic",
    "battery": "battery-symbolic",
    "nvidia": "drive-harddisk-symbolic",
}

THERMAL_MODES = (
    ("quiet", "Quiet", "Low power"),
    ("balanced", "Balanced", "Everyday use"),
    ("performance", "Performance", "Boost · AC only"),
    ("extreme", "Extreme", "Max · AC only"),
    ("custom", "Custom", "Tuned · AC only"),
)


class LegionMainWindow(Gtk.ApplicationWindow):
    CLK_CAP_PRESETS = (None, 1500, 1800, 2100)

    def __init__(self, app: Gtk.Application) -> None:
        super().__init__(application=app, title="LegionCtl — Hardware Control")
        self.set_default_size(1280, 840)
        titlebar = Gtk.HeaderBar()
        brand = Gtk.Box(spacing=9)
        brand.append(make_label("LegionCtl", css_classes=("legion-brand-title",)))
        titlebar.pack_start(brand)
        self.active_profile = make_label("Detecting profile", css_classes=("legion-caption",))
        titlebar.set_title_widget(self.active_profile)
        self.set_titlebar(titlebar)
        self.set_icon_name("io.legionux.LegionCtl")
        self.add_css_class("legion-window")

        self.client = LegionClient()
        self._lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()

        self._snap: SystemSnapshot | None = None
        self._nv_status: NvidiaDriverStatus | None = None
        self._nv_job: dict[str, Any] | None = None
        self._nv_job_id: str | None = None
        self._install_source_dir: Path | None = None
        self._force_nv_refresh = True
        self._active_view = "overview"
        self._clk_cap_idx = 0
        self._ec_step_level = 5

        self._build_layout()

        self._poll_thread = threading.Thread(
            target=self._bg_poll_loop, name="legion-gui-poll", daemon=True
        )
        self._poll_thread.start()
        self.connect("close-request", self._on_close)

    def _on_close(self, _win: Gtk.Window) -> bool:
        self._stop_evt.set()
        self._wake_evt.set()
        return False

    # --- Layout Shell ---
    def _build_layout(self) -> None:
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        root.append(self._build_navigation())

        main_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        main_col.set_hexpand(True)
        main_col.set_vexpand(True)
        main_col.set_margin_start(24)
        main_col.set_margin_end(24)
        main_col.set_margin_top(12)
        main_col.set_margin_bottom(16)

        main_col.append(self._build_page_heading())

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(120)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)

        builders = {
            "overview": self._build_overview_page,
            "thermal": self._build_thermal_page,
            "gpu": self._build_gpu_page,
            "display": self._build_display_page,
            "battery": self._build_battery_page,
            "nvidia": self._build_nvidia_page,
        }
        for key, _title, _sub in VIEWS:
            sc = Gtk.ScrolledWindow()
            sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            sc.set_hexpand(True)
            sc.set_vexpand(True)
            page = builders[key]()
            sc.set_child(page)
            for group in page:
                if group.has_css_class("settings-columns"):
                    # Reflow after GTK finishes allocating the viewport.
                    sc.get_hadjustment().connect(
                        "notify::page-size",
                        lambda adj, prop, panels: GLib.idle_add(self._fit_columns, adj, prop, panels),
                        group,
                    )
            self.stack.add_named(sc, key)

        main_col.append(self.stack)

        # Toast / status bar at bottom
        self.toast_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.toast_box.add_css_class("legion-toast")
        self.toast_lbl = make_label(
            "",
            wrap=True,
            css_classes=("legion-caption",),
            hexpand=True,
        )
        self.toast_box.append(self.toast_lbl)
        self.toast_box.set_visible(False)
        main_col.append(self.toast_box)

        root.append(main_col)
        root.append(self._build_statusbar())
        self.set_child(root)

    @staticmethod
    def _fit_columns(viewport: Gtk.Adjustment, _prop: object, group: Gtk.Box) -> None:
        # Keep both panels equally wide only when both fit without scrolling.
        minimum = max(child.measure(Gtk.Orientation.HORIZONTAL, -1)[0] for child in group)
        wide = viewport.get_page_size() >= minimum * 2 + group.get_spacing()
        group.set_homogeneous(wide)
        group.set_orientation(Gtk.Orientation.HORIZONTAL if wide else Gtk.Orientation.VERTICAL)

    def _build_navigation(self) -> Gtk.Widget:
        rail = Gtk.Box(spacing=4)
        rail.add_css_class("legion-navigation")
        self._nav_btns: dict[str, Gtk.Button] = {}
        for key, title, _ in VIEWS:
            btn = make_button(title, lambda _b, k=key: self._switch_view(k), css_class="legion-nav-btn")
            label = Gtk.Box(spacing=8)
            label.set_halign(Gtk.Align.CENTER)
            label.append(Gtk.Image.new_from_icon_name(NAV_ICONS[key]))
            label.append(make_label(title))
            btn.set_child(label)
            btn.set_hexpand(True)
            self._nav_btns[key] = btn
            rail.append(btn)
        self._nav_btns["overview"].add_css_class("active")

        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        scroller.set_child(rail)
        return scroller

    def _build_page_heading(self) -> Gtk.Box:
        heading = Gtk.Box(spacing=12)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
        self.page_title_lbl = make_label(VIEWS[0][1], css_classes=("legion-page-title",))
        self.page_sub_lbl = make_label(VIEWS[0][2], css_classes=("legion-caption",), wrap=True)
        titles.append(self.page_title_lbl)
        titles.append(self.page_sub_lbl)
        heading.append(titles)

        self.hw_power_lbl = make_badge("Power unknown")
        self.hw_power_lbl.set_valign(Gtk.Align.CENTER)
        heading.append(self.hw_power_lbl)

        self.sync_service_btn = make_button("Sync service", self._on_sync_service_clicked, variant="primary")
        self.sync_service_btn.set_valign(Gtk.Align.CENTER)
        self.sync_service_btn.set_visible(False)
        heading.append(self.sync_service_btn)

        refresh = make_button("Refresh", lambda _b: self._manual_refresh())
        refresh.set_valign(Gtk.Align.CENTER)
        refresh.set_tooltip_text("Refresh hardware and driver status")
        heading.append(refresh)
        return heading

    def _build_statusbar(self) -> Gtk.Box:
        status = Gtk.Box(spacing=8)
        status.add_css_class("legion-statusbar")
        self.daemon_badge = make_badge("Checking service")
        self.kmod_badge = make_badge("Checking bridge")
        status.append(self.daemon_badge)
        status.append(self.kmod_badge)

        self.hw_gpu_lbl = make_label("Detecting graphics", css_classes=("legion-caption",), hexpand=True)
        self.hw_gpu_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        status.append(self.hw_gpu_lbl)
        self.hw_bios_lbl = make_label("BIOS —", css_classes=("legion-mono-small",))
        status.append(self.hw_bios_lbl)
        status.append(make_label(f"v{__version__}", css_classes=("legion-muted",)))
        return status

    def _switch_view(self, key: str) -> None:
        self._active_view = key
        self.stack.set_visible_child_name(key)
        for k, btn in self._nav_btns.items():
            if k == key:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        for k, title, sub in VIEWS:
            if k == key:
                self.page_title_lbl.set_label(title)
                self.page_sub_lbl.set_label(sub)
                break
        if key == "nvidia":
            self._force_nv_refresh = True
            self._wake_evt.set()
        elif key == "gpu":
            self._refresh_gpu_processes()

    # --- Page 1: Overview (Larger Thermal Mode Card + Interactive Fan Quick Controls) ---
    def _build_overview_page(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        # Safe Driver Mode Alert Banner (visible when active)
        self.ov_safemode_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.ov_safemode_banner.add_css_class("legion-banner-danger")
        self.ov_safemode_lbl = make_label(
            "Safe Driver Mode active (iGPU fallback)",
            css_classes=("legion-row-title",),
            wrap=True,
            hexpand=True,
        )
        ov_sm_btn = make_button("Open NVIDIA Driver", lambda _b: self._switch_view("nvidia"))
        self.ov_safemode_banner.append(self.ov_safemode_lbl)
        self.ov_safemode_banner.append(ov_sm_btn)
        self.ov_safemode_banner.set_visible(False)
        box.append(self.ov_safemode_banner)

        monitors = Gtk.Box(spacing=14, homogeneous=True)
        monitors.add_css_class("settings-columns")
        self.kpi_cpu = ThermalMonitor("CPU package")
        self.kpi_gpu = ThermalMonitor("NVIDIA GPU", gpu=True)
        monitors.append(self.kpi_cpu)
        monitors.append(self.kpi_gpu)

        self.ov_mode_badge = make_badge("Detecting", "neutral")
        self.ov_mode_badge.set_visible(False)
        mode_card, _ = make_card(
            "Performance profile",
            trailing=self.ov_mode_badge,
            spacing=12,
        )
        mode_card.add_css_class("legion-profile-deck")
        mode_grid = Gtk.FlowBox()
        mode_grid.set_homogeneous(True)
        mode_grid.set_selection_mode(Gtk.SelectionMode.NONE)
        mode_grid.set_min_children_per_line(1)
        mode_grid.set_max_children_per_line(5)
        mode_grid.set_column_spacing(6)
        mode_grid.set_row_spacing(6)
        self._ov_mode_tiles: dict[str, Gtk.Button] = {}
        for key, label, meta in THERMAL_MODES:
            tile = Gtk.Button()
            tile.add_css_class("legion-mode-tile")
            tile.set_size_request(-1, 58)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            inner.set_valign(Gtk.Align.CENTER)
            t_lbl = make_label(label, css_classes=("legion-mode-title",))
            m_lbl = make_label(meta, css_classes=("legion-mode-meta",), wrap=True)
            inner.append(t_lbl)
            inner.append(m_lbl)
            content = Gtk.Box(spacing=10)
            content.set_halign(Gtk.Align.CENTER)
            icon = Gtk.Image.new_from_icon_name({
                "quiet": "audio-volume-low-symbolic",
                "balanced": "media-playlist-repeat-symbolic",
                "performance": "media-seek-forward-symbolic",
                "extreme": "weather-storm-symbolic",
                "custom": "preferences-system-symbolic",
            }[key])
            icon.set_pixel_size(21)
            content.append(icon)
            content.append(inner)
            tile.set_child(content)
            tile.connect("clicked", lambda _b, m=key: self._run_async(f"Thermal mode -> {m}", lambda: self.client.set_thermal_mode(m)))
            self._ov_mode_tiles[key] = tile
            mode_grid.append(tile)
            mode_grid.get_child_at_index(len(self._ov_mode_tiles) - 1).set_focusable(False)
        mode_card.append(mode_grid)
        box.append(mode_card)
        box.append(monitors)

        # 2-Column Quick Controls
        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        cols.set_homogeneous(True)
        cols.add_css_class("settings-columns")

        left_card, _ = make_card("Cooling & power", spacing=4)
        self.ov_fan_quick = SelectorRow(
            "Fan target",
            "Custom mode · 200 RPM steps",
            self._step_all_fans,
        )
        self.ov_fullspeed_row = ToggleRow(
            "Fan full speed",
            "Run both fans at maximum speed",
            lambda en: self._run_async(f"Fan Full Speed -> {'ON' if en else 'OFF'}", lambda: self.client.set_fan_full_speed(en)),
        )
        self.ov_curve_row = ToggleRow(
            "Custom fan curve",
            "Use the saved temperature curve",
            lambda en: self._run_async(f"Custom Fan Curve -> {'ON' if en else 'OFF'}", lambda: self.client.update_fan_curve(enabled=en)),
        )
        self.ov_bat_row = SelectorRow(
            "Charging",
            "Normal, conservation or rapid",
            self._cycle_battery_mode,
        )
        for w in (self.ov_fan_quick, self.ov_fullspeed_row, self.ov_curve_row, self.ov_bat_row):
            left_card.append(w)

        right_card, _ = make_card("Display & graphics", spacing=4)
        self.ov_hdr_row = ToggleRow(
            "HDR",
            "Use BT.2100 color",
            lambda en: self._run_async(f"Display HDR -> {'ON' if en else 'OFF'}", lambda: self.client.set_hdr(en)),
        )
        self.ov_hz_row = SelectorRow(
            "Refresh rate",
            "Choose a supported rate",
            self._cycle_refresh_rate,
        )
        self.ov_oc_row = SelectorRow(
            "GPU clock offsets",
            "Core / memory in MHz",
            self._step_quick_gpu_oc,
        )
        self.ov_reset_oc_btn = make_button(
            "Reset GPU OC to 0 MHz",
            lambda _b: self._run_async("GPU OC reset to 0 MHz", self.client.reset_gpu_oc),
            variant="secondary",
        )
        for w in (self.ov_hdr_row, self.ov_hz_row, self.ov_oc_row, self.ov_reset_oc_btn):
            right_card.append(w)

        cols.append(left_card)
        cols.append(right_card)
        box.append(cols)
        return box

    # --- Page 2: Thermal & Fans (Interactive Fan Speed Controls + EC Table + Curve) ---
    def _build_thermal_page(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        cols.set_homogeneous(True)
        cols.add_css_class("settings-columns")

        auto_btn = make_button(
            "Return All to Auto",
            lambda _b: self._run_async("All fans returned to Auto", self.client.set_fans_auto),
        )
        fan_card, _ = make_card("Fan speed & manual targets", "Steppers, presets, and 10-step fan table", auto_btn)

        self.th_fullspeed_row = ToggleRow(
            "Fan full speed",
            "Override auto fan curve to maximum RPM",
            lambda en: self._run_async(f"Fan Full Speed -> {'ON' if en else 'OFF'}", lambda: self.client.set_fan_full_speed(en)),
        )
        self.th_fan1_ctrl = FanSpeedControlRow(
            "CPU fan target",
            lambda rpm: self._set_manual_fan(0, rpm),
            lambda: self._run_async("All fans returned to Auto", self.client.set_fans_auto),
            accent="cyan",
        )
        self.th_fan2_ctrl = FanSpeedControlRow(
            "GPU fan target",
            lambda rpm: self._set_manual_fan(1, rpm),
            lambda: self._run_async("All fans returned to Auto", self.client.set_fans_auto),
            accent="amber",
        )

        # Interactive 10-Step EC Fan Table Bar
        ec_row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        ec_row.add_css_class("legion-row")
        ec_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        ec_hdr.append(make_label("Hardware fan table level", css_classes=("legion-row-title",), hexpand=True))
        self.th_ec_lbl = make_label("Default ramp: 1..10 (1800–5400 RPM)", css_classes=("legion-mono-small",))
        ec_hdr.append(self.th_ec_lbl)
        ec_row.append(ec_hdr)

        ec_pills = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        ec_pills.set_homogeneous(True)
        self._ec_step_btns: dict[int, Gtk.Button] = {}
        for step_idx in range(1, 11):
            b = make_button(
                str(step_idx),
                lambda _b, s=step_idx: self._apply_ec_step(s),
                css_class="legion-pill",
            )
            self._ec_step_btns[step_idx] = b
            ec_pills.append(b)
        ec_row.append(ec_pills)

        for w in (self.th_fullspeed_row, self.th_fan1_ctrl, self.th_fan2_ctrl, ec_row):
            fan_card.append(w)

        # CPU Power Limits
        self.th_cpu_reset_btn = make_button(
            "Reset Defaults",
            lambda _b: self._reset_cpu_defaults(),
            variant="secondary",
        )
        cpu_card, _ = make_card(
            "CPU power limits",
            "Sustained and boost package power caps (AC required)",
            self.th_cpu_reset_btn,
        )
        self.th_pl1 = SliderRow(
            "Sustained limit (PL1)", 40, 95, 1, "W", "BIOS default: 65 W • Range: 40 – 95 W",
            lambda w: self._run_async(f"CPU PL1 -> {w} W", lambda: self.client.set_cpu_pl("ppt_pl1_spl", w)),
            accent="cyan",
        )
        self.th_pl2 = SliderRow(
            "Short boost limit (PL2)", 45, 100, 1, "W", "BIOS default: 85 W • Range: 45 – 100 W",
            lambda w: self._run_async(f"CPU PL2 -> {w} W", lambda: self.client.set_cpu_pl("ppt_pl2_sppt", w)),
            accent="emerald",
        )
        self.th_pl3 = SliderRow(
            "Peak boost limit (PL3)", 55, 125, 1, "W", "BIOS default: 102 W • Range: 55 – 125 W",
            lambda w: self._run_async(f"CPU PL3 -> {w} W", lambda: self.client.set_cpu_pl("ppt_pl3_fppt", w)),
            accent="crimson",
        )
        for w in (self.th_pl1, self.th_pl2, self.th_pl3):
            cpu_card.append(w)

        self.th_hyst_badge = make_badge("Hysteresis 3 °C", "ok")
        curve_card, _ = make_card("Fan curve editor", "Set fan speed at each temperature point", self.th_hyst_badge)
        curve_card.add_css_class("legion-feature")

        self.th_curve_toggle = ToggleRow(
            "Enable custom fan curve",
            "Overrides built-in fan table while on AC power",
            lambda en: self._run_async(f"Fan Curve -> {'ENABLED' if en else 'DISABLED'}", lambda: self.client.update_fan_curve(enabled=en)),
        )
        self.th_hyst_row = SelectorRow(
            "Cooling hysteresis",
            "Default: 3 °C • Temperature drop required before stepping fans down",
            self._step_hysteresis,
        )

        plot_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        plot_wrap.add_css_class("legion-inset")
        self.curve_canvas = FanCurveCanvas(
            on_curve_commit=self._on_canvas_curve_commit,
            on_selection_changed=self._on_canvas_selection_changed,
        )
        plot_wrap.append(self.curve_canvas)

        # Series filter + Point P1..P6 selector pills
        sel_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._curve_ch_btns: dict[str, Gtk.Button] = {}
        for ch_key, ch_lbl in (("both", "Both"), ("cpu", "CPU"), ("gpu", "GPU")):
            b = make_button(
                ch_lbl,
                lambda _b, ck=ch_key: self._select_curve_channel(ck),
                css_class="legion-pill",
            )
            if ch_key == "both":
                b.add_css_class("active")
            self._curve_ch_btns[ch_key] = b
            sel_bar.append(b)

        sel_spacer = Gtk.Box()
        sel_spacer.set_hexpand(True)
        sel_bar.append(sel_spacer)

        self._curve_pt_btns: dict[int, Gtk.Button] = {}
        for pt_idx in range(6):
            b = make_button(
                f"P{pt_idx + 1}",
                lambda _b, idx=pt_idx: self._select_curve_point_idx(idx),
                css_class="legion-pill",
            )
            if pt_idx == 2:
                b.add_css_class("active")
            self._curve_pt_btns[pt_idx] = b
            sel_bar.append(b)
        plot_wrap.append(sel_bar)

        self.th_curve_status_lbl = make_label(
            "Standby — drag points on graph or step below, then enable curve to control fans.",
            css_classes=("legion-mono-small", "legion-cyan-text"),
            wrap=True,
        )
        plot_wrap.append(self.th_curve_status_lbl)

        self.th_sel_temp_row = SelectorRow(
            "Selected point temperature",
            "Nudge selected anchor temperature (±2 °C, clamped between neighbors)",
            lambda d: self._step_selected_curve_point(temp_delta=2 * d, rpm_delta=0),
        )
        self.th_sel_rpm_row = SelectorRow(
            "Selected point fan speed",
            "Nudge selected anchor speed (±100 RPM, range 1800–5400 RPM)",
            lambda d: self._step_selected_curve_point(temp_delta=0, rpm_delta=100 * d),
        )

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        btn_row.append(
            make_button(
                "Enable & Apply Curve",
                lambda _b: self._run_async("Enabled custom fan curve", lambda: self.client.update_fan_curve(enabled=True)),
                variant="primary",
            )
        )
        btn_row.append(
            make_button(
                "Reset Default Curve",
                lambda _b: self._reset_default_curve(),
                variant="secondary",
            )
        )

        for w in (plot_wrap, self.th_curve_toggle, self.th_hyst_row, self.th_sel_temp_row, self.th_sel_rpm_row, btn_row):
            curve_card.append(w)
        box.append(curve_card)
        cols.append(fan_card)
        cols.append(cpu_card)
        box.append(cols)
        return box

    # --- Page 3: GPU & OC ---
    def _build_gpu_page(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)

        self.gpu_safemode_banner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.gpu_safemode_banner.add_css_class("legion-banner-danger")
        self.gpu_safemode_lbl = make_label(
            "Safe Driver Mode is active — NVIDIA driver blacklisted (iGPU fallback)",
            css_classes=("legion-row-title",),
            wrap=True,
            hexpand=True,
        )
        gpu_sm_btn = make_button("Manage in NVIDIA Driver", lambda _b: self._switch_view("nvidia"))
        self.gpu_safemode_banner.append(self.gpu_safemode_lbl)
        self.gpu_safemode_banner.append(gpu_sm_btn)
        self.gpu_safemode_banner.set_visible(False)
        box.append(self.gpu_safemode_banner)

        kpi_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        kpi_row.set_homogeneous(True)
        self.gpu_kpi_temp = KpiCard("Temperature & power", accent="cyan")
        self.gpu_kpi_clk = KpiCard("Core & memory clock", accent="cyan")
        self.gpu_kpi_vram = KpiCard("VRAM usage", accent="cyan")
        for k in (self.gpu_kpi_temp, self.gpu_kpi_clk, self.gpu_kpi_vram):
            kpi_row.append(k)
        box.append(kpi_row)

        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        cols.set_homogeneous(True)
        cols.add_css_class("settings-columns")

        oc_hdr_btns = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.gpu_legion_oc_btn = make_button(
            f"Legion OC (+{DEFAULT_GPU_OC_CORE_MHZ}/+{DEFAULT_GPU_OC_MEM_MHZ})",
            lambda _b: self._run_async(
                f"Applied Legion Space OC (+{DEFAULT_GPU_OC_CORE_MHZ}/+{DEFAULT_GPU_OC_MEM_MHZ} MHz)",
                lambda: self.client.set_gpu_oc(
                    core_mhz=DEFAULT_GPU_OC_CORE_MHZ,
                    mem_mhz=DEFAULT_GPU_OC_MEM_MHZ,
                ),
            ),
            variant="secondary",
        )
        reset_btn = make_button(
            "Reset OC to 0",
            lambda _b: self._run_async("GPU Overclock reset to 0", self.client.reset_gpu_oc),
            variant="danger",
        )
        oc_hdr_btns.append(self.gpu_legion_oc_btn)
        oc_hdr_btns.append(reset_btn)
        oc_card, _ = make_card("Power & clock offsets", "Tune the NVIDIA GPU through NVML")
        oc_card.append(oc_hdr_btns)
        self.gpu_power_slider = SliderRow(
            "GPU power limit", 5, 115, 5, "W", "Stock default: 50 W • Perf/Max: 100–115 W • Range: 5 – 115 W",
            lambda w: self._run_async(f"GPU Power Limit -> {w} W", lambda: self.client.set_gpu_power(w)),
            accent="emerald",
        )
        self.gpu_core_slider = SliderRow(
            "Core clock offset", 0, 200, 10, "MHz",
            f"Stock: +0 MHz • Legion Space OC default: +{DEFAULT_GPU_OC_CORE_MHZ} MHz • Max: +200 MHz (Stock boost: 3090 MHz)",
            lambda m: self._run_async(f"GPU Core OC -> +{m} MHz", lambda: self.client.set_gpu_oc(core_mhz=m)),
            accent="violet",
            prefix="+",
        )
        self.gpu_mem_slider = SliderRow(
            "Memory clock offset", 0, 400, 25, "MHz",
            f"Stock: +0 MHz • Legion Space OC default: +{DEFAULT_GPU_OC_MEM_MHZ} MHz • Max: +400 MHz (Stock mem: 12001 MHz)",
            lambda m: self._run_async(f"GPU Mem OC -> +{m} MHz", lambda: self.client.set_gpu_oc(mem_mhz=m)),
            accent="cyan",
            prefix="+",
        )
        for w in (self.gpu_power_slider, self.gpu_core_slider, self.gpu_mem_slider):
            oc_card.append(w)

        mux_card, _ = make_card("Graphics mode", "Choose which GPU drives the display")
        self.gpu_mode_summary_lbl = make_label(
            "BIOS MUX: -- • Ubuntu PRIME: --",
            css_classes=("legion-mono-small", "legion-cyan-text"),
        )
        mux_card.append(self.gpu_mode_summary_lbl)
        mux_pills = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mux_pills.set_homogeneous(True)
        self._mux_btns: dict[str, Gtk.Button] = {}
        for mode, label in (("hybrid", "Hybrid"), ("dgpu", "dGPU Only"), ("igpu", "iGPU Only"), ("auto", "Auto")):
            b = make_button(
                label,
                lambda _b, m=mode: self._run_async(f"GPU Mode -> {m}", lambda: self.client.set_gpu_mode(m)),
                css_class="legion-mode-tile",
            )
            self._mux_btns[mode] = b
            mux_pills.append(b)
        mux_card.append(mux_pills)
        mux_card.add_css_class("legion-feature")
        box.append(mux_card)

        firmware_card, _ = make_card("Firmware power limits", "Limits provided by the Legion kernel bridge")

        self.gpu_wmi_ctgp = SliderRow(
            "Configurable TGP limit", 20, 115, 5, "W", "Default: BIOS Auto (100 W Perf / 115 W Max) • Range: 20 – 115 W",
            lambda v: self._run_async(f"WMI cTGP -> {v} W", lambda: self.client.set_gpu_wmi("ctgp", v)),
            accent="cyan",
        )
        self.gpu_wmi_boost = SliderRow(
            "Dynamic boost budget", 0, 25, 5, "W", "Default: BIOS Auto (15–25 W) • Range: 0 – 25 W",
            lambda v: self._run_async(f"WMI Dynamic Boost -> {v} W", lambda: self.client.set_gpu_wmi("boost", v)),
            accent="amber",
        )
        self.gpu_wmi_temp = SliderRow(
            "GPU thermal target", 75, 87, 1, "°C", "Stock default: 87 °C • Range: 75 – 87 °C",
            lambda v: self._run_async(f"WMI GPU Temp Limit -> {v} °C", lambda: self.client.set_gpu_wmi("temp", v)),
            accent="crimson",
        )
        for w in (self.gpu_wmi_ctgp, self.gpu_wmi_boost, self.gpu_wmi_temp):
            firmware_card.append(w)

        self.gpu_proc_badge = make_badge("0 active", "neutral")
        proc_card, _ = make_card("Active GPU processes", "Compute and render processes on the dGPU", self.gpu_proc_badge)
        self.gpu_proc_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        proc_card.append(self.gpu_proc_list)

        cols.append(oc_card)
        cols.append(firmware_card)
        box.append(cols)
        box.append(proc_card)
        return box

    # --- Page 4: Display & HDR ---
    def _build_display_page(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        self.disp_hdr_badge = make_badge("SDR", "neutral")
        mon_card, _ = make_card(
            "Active display",
            "Current resolution, refresh rate and color mode",
            self.disp_hdr_badge,
        )
        mon_card.add_css_class("legion-feature")
        mon_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)

        bezel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        bezel.add_css_class("legion-display")
        bezel.set_size_request(260, 140)
        bezel.set_valign(Gtk.Align.CENTER)
        self.disp_res_lbl = make_label("-- × --", css_classes=("legion-mono-kpi",), xalign=0.5)
        self.disp_meta_lbl = make_label("-- Hz • --× Scale", css_classes=("legion-mono-small", "legion-cyan-text"), xalign=0.5)
        bdg_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        bdg_row.set_halign(Gtk.Align.CENTER)
        self.disp_b_hdr = make_badge("SDR", "neutral")
        self.disp_b_vrr = make_badge("VRR OFF", "neutral")
        self.disp_b_od = make_badge("OD --", "neutral")
        bdg_row.append(self.disp_b_hdr)
        bdg_row.append(self.disp_b_vrr)
        bdg_row.append(self.disp_b_od)
        bezel.append(self.disp_res_lbl)
        bezel.append(self.disp_meta_lbl)
        bezel.append(bdg_row)

        info_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        info_col.set_hexpand(True)
        self.disp_connector_lbl = make_label("Connector: --", css_classes=("legion-row-title",))
        self.disp_mode_lbl = make_label("Mode ID: --", wrap=True, css_classes=("legion-mono-small",))
        self.disp_color_lbl = make_label("Color Mode: --", css_classes=("legion-caption",))
        for w in (self.disp_connector_lbl, self.disp_mode_lbl, self.disp_color_lbl):
            r = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            r.add_css_class("legion-row")
            r.append(w)
            info_col.append(r)

        mon_row.append(bezel)
        mon_row.append(info_col)
        mon_card.append(mon_row)
        box.append(mon_card)

        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        cols.set_homogeneous(True)
        cols.add_css_class("settings-columns")

        wl_card, _ = make_card("Color & refresh rate")
        self.disp_hdr_toggle = ToggleRow(
            "HDR Mode (BT2100 Wayland)",
            "Use BT.2100 color on supported displays",
            lambda en: self._run_async(f"HDR -> {'ON' if en else 'OFF'}", lambda: self.client.set_hdr(en)),
        )
        self.disp_vrr_toggle = ToggleRow(
            "Variable Refresh Rate (VRR)",
            "Match the refresh rate to the frame rate",
            lambda en: self._run_async(f"VRR -> {'ON' if en else 'OFF'}", lambda: self.client.set_vrr(en)),
        )
        hz_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hz_row.add_css_class("legion-row")
        hz_row.append(make_label("Refresh Rate", css_classes=("legion-row-title",), hexpand=True))
        self.disp_hz_pills = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        hz_row.append(self.disp_hz_pills)
        for w in (self.disp_hdr_toggle, hz_row):
            wl_card.append(w)

        od_card, _ = make_card("Panel response")
        self.disp_od_toggle = ToggleRow(
            "Panel Overdrive",
            "Reduces LCD pixel response time when supported by panel & BIOS",
            lambda en: self._run_async(f"Panel Overdrive -> {'ON' if en else 'OFF'}", lambda: self.client.set_overdrive(en)),
        )
        od_card.append(self.disp_vrr_toggle)
        od_card.append(self.disp_od_toggle)

        cols.append(wl_card)
        cols.append(od_card)
        box.append(cols)
        return box

    # --- Page 5: Battery & System ---
    def _build_battery_page(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        self.bat_badge = make_badge("Detecting", "neutral")
        bat_card, _ = make_card(
            "Battery charge mode",
            "Choose a charging policy for this laptop.",
            self.bat_badge,
        )
        bat_card.add_css_class("legion-feature")
        bat_pills = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        bat_pills.set_homogeneous(True)
        self._bat_btns: dict[str, Gtk.Button] = {}
        for mode, label, description in (
            ("conservation", "Conservation", "Limit the maximum charge"),
            ("normal", "Normal", "Charge to 100%"),
            ("rapid", "Rapid", "Charge faster"),
        ):
            b = make_button(
                label,
                lambda _b, m=mode: self._run_async(f"Battery Mode -> {m}", lambda: self.client.set_battery_mode(m)),
                css_class="legion-mode-tile",
            )
            label_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            label_box.append(make_label(label, css_classes=("legion-mode-title",)))
            label_box.append(make_label(description, css_classes=("legion-caption",), wrap=True))
            b.set_child(label_box)
            b.set_size_request(-1, 56)
            self._bat_btns[mode] = b
            bat_pills.append(b)
        self.charge_bar = Gtk.ProgressBar()
        self.charge_bar.add_css_class("emerald")
        bat_card.append(self.charge_bar)
        bat_card.append(bat_pills)
        box.append(bat_card)

        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        cols.set_homogeneous(True)
        cols.add_css_class("settings-columns")

        vpc_card, _ = make_card("Keyboard, USB & camera")
        self.sys_usb_row = ToggleRow(
            "Always-on USB charging",
            "Keep USB-A port powered while suspended or off",
            lambda en: self._run_async(f"USB Charging -> {'ON' if en else 'OFF'}", lambda: self.client.set_vpc_toggle("usb_charging", en)),
        )
        self.sys_fn_row = ToggleRow(
            "Fn-Lock",
            "Use top-row keys as F1–F12 instead of media keys",
            lambda en: self._run_async(f"Fn-Lock -> {'ON' if en else 'OFF'}", lambda: self.client.set_vpc_toggle("fn_lock", en)),
        )
        self.sys_cam_row = ToggleRow(
            "Camera power",
            "Hardware camera power switch",
            lambda en: self._run_async(f"Camera Power -> {'ON' if en else 'OFF'}", lambda: self.client.set_vpc_toggle("camera_power", en)),
        )
        self.sys_kbd_row = SelectorRow(
            "White keyboard backlight",
            "Adjust keyboard brightness level",
            self._step_kbd_backlight,
        )
        for w in (self.sys_usb_row, self.sys_fn_row, self.sys_cam_row, self.sys_kbd_row):
            vpc_card.append(w)

        wmi_card, _ = make_card("Input locks & startup")
        self.sys_winkey_row = ToggleRow(
            "Win-Key lock",
            "Disable Super/Win key during fullscreen gaming",
            lambda en: self._run_async(f"Win-Key Lock -> {'ON' if en else 'OFF'}", lambda: self.client.set_ext_toggle("win_key_lock", en)),
        )
        self.sys_tp_row = ToggleRow(
            "Touchpad lock",
            "Disable built-in touchpad",
            lambda en: self._run_async(f"Touchpad Lock -> {'ON' if en else 'OFF'}", lambda: self.client.set_ext_toggle("touchpad_lock", en)),
        )
        self.sys_flip_row = ToggleRow(
            "Flip-to-Start",
            "Automatically power on laptop when opening the lid",
            lambda en: self._run_async(f"Flip-to-Start -> {'ON' if en else 'OFF'}", lambda: self.client.set_ext_toggle("flip_to_start", en)),
        )
        for w in (self.sys_winkey_row, self.sys_tp_row, self.sys_flip_row):
            wmi_card.append(w)

        cols.append(vpc_card)
        cols.append(wmi_card)
        box.append(cols)
        return box

    # --- Page 6: NVIDIA Driver & Safe Mode ---
    def _build_nvidia_page(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        self.nv_badge = make_badge("Checking...", "neutral")
        drv_card, _ = make_card("NVIDIA driver", "Manage the Ubuntu driver package", self.nv_badge)
        drv_card.add_css_class("legion-feature")
        self.nv_summary_lbl = make_label("Checking installed NVIDIA driver…", css_classes=("legion-caption",), wrap=True)
        drv_card.append(self.nv_summary_lbl)

        self.nv_job_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.nv_job_box.add_css_class("legion-inset")
        j_hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.nv_job_lbl = make_label("Idle", wrap=True, css_classes=("legion-mono-small",), hexpand=True)
        self.nv_job_pct_lbl = make_label("0%", css_classes=("legion-mono-val",))
        j_hdr.append(self.nv_job_lbl)
        j_hdr.append(self.nv_job_pct_lbl)
        self.nv_job_bar = Gtk.ProgressBar()
        self.nv_job_bar.add_css_class("amber")
        self.nv_job_box.append(j_hdr)
        self.nv_job_box.append(self.nv_job_bar)
        self.nv_job_box.set_visible(False)
        drv_card.append(self.nv_job_box)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.nv_update_btn = make_button(
            "Check for Updates",
            self._on_nv_update_clicked,
            variant="primary",
        )
        self.nv_rollback_btn = make_button(
            "Rollback Driver",
            lambda _b: self._start_nv_job("rollback", {}, "Rolling back NVIDIA driver..."),
            variant="secondary",
        )
        self.nv_hold_btn = make_button(
            "APT Pin: --",
            lambda _b: self._toggle_nv_hold(),
            variant="secondary",
        )
        btn_row.append(self.nv_update_btn)
        btn_row.append(self.nv_rollback_btn)
        btn_row.append(self.nv_hold_btn)
        drv_card.append(btn_row)
        box.append(drv_card)

        cols = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)
        cols.set_homogeneous(True)
        cols.add_css_class("settings-columns")

        guard_card, _ = make_card("Safe Driver Mode & PRIME", "Pre-GDM & runtime iGPU crash recovery")
        self.nv_safemode_row = ToggleRow(
            "Safe Driver Mode (iGPU Fallback)",
            "Default: OFF • Blacklist NVIDIA modules & reset WMI MUX off dGPU-only",
            self._toggle_safe_mode,
        )
        self.nv_watchdog_row = ToggleRow(
            "Crash Recovery Watchdog",
            "Default: ON • Detect Xid 79 / fallen off bus without waking RTD3",
            lambda en: self._run_async(
                f"Crash Watchdog -> {'ON' if en else 'OFF'}",
                lambda: self.client.set_nvidia_watchdog(en),
                refresh_nv=True,
            ),
        )
        prime_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        prime_row.add_css_class("legion-row")
        prime_row.append(make_label("PRIME Profile (Reboot)", css_classes=("legion-row-title",), hexpand=True))
        self._prime_btns: dict[str, Gtk.Button] = {}
        for pmode in ("on-demand", "nvidia", "intel"):
            b = make_button(
                pmode,
                lambda _b, m=pmode: self._run_async(
                    f"PRIME -> {m} (reboot required)",
                    lambda: self.client.set_nvidia_prime(m),
                    refresh_nv=True,
                ),
                css_class="legion-pill",
            )
            self._prime_btns[pmode] = b
            prime_row.append(b)
        self.nv_clkcap_row = SelectorRow(
            "GPU Clock Cap Preset",
            "Default: Unlocked (Max boost 3090 MHz) • Presets: Unlocked / 1500 / 1800 / 2100 MHz",
            self._cycle_clk_cap,
        )
        for w in (self.nv_safemode_row, self.nv_watchdog_row, prime_row, self.nv_clkcap_row):
            guard_card.append(w)

        mp_card, _ = make_card("Kernel Modprobe & Power (Reboot)", "/etc/modprobe.d/99-legionctl-nvidia.conf")
        self.nv_boost_row = ToggleRow(
            "Notebook Dynamic Boost (nvidia-powerd)",
            "Default: ON • Share thermal headroom between CPU & GPU",
            lambda en: self._run_async(
                f"Dynamic Boost -> {'ON' if en else 'OFF'}",
                lambda: self.client.set_nvidia_boost(en),
                refresh_nv=True,
            ),
        )
        self.nv_persist_row = ToggleRow(
            "NVML Persistence Mode",
            "Default: OFF (recommended for RTD3 sleep) • Keep driver loaded when idle",
            lambda en: self._run_async(
                f"Persistence Mode -> {'ON' if en else 'OFF'}",
                lambda: self.client.set_nvidia_persistence(en),
                refresh_nv=True,
            ),
        )
        self.nv_s0ix_row = ToggleRow(
            "S0ix Modern Standby (Reboot)",
            "Default: ON • EnableS0ixPowerManagement",
            lambda en: self._start_nv_job("modprobe_update", {"enable_s0ix": en}, f"Applying S0ix={en}..."),
        )
        self.nv_rtd3_row = SelectorRow(
            "Runtime D3 Mode (Reboot)",
            "Default: fine (2) • DynamicPowerManagement",
            self._cycle_rtd3,
        )
        self.nv_rebar_row = ToggleRow(
            "PCIe Resizable BAR (Reboot)",
            "Default: OFF • EnableResizableBar",
            lambda en: self._start_nv_job("modprobe_update", {"enable_rebar": en}, f"Applying ReBAR={en}..."),
        )
        for w in (self.nv_boost_row, self.nv_persist_row, self.nv_s0ix_row, self.nv_rtd3_row, self.nv_rebar_row):
            mp_card.append(w)

        cols.append(guard_card)
        cols.append(mp_card)
        box.append(cols)
        return box

    # --- Action Helpers ---
    def _set_toast(self, msg: str, err: bool = False) -> None:
        self.toast_box.set_visible(bool(msg))
        self.toast_lbl.set_label(msg)
        if err:
            self.toast_box.add_css_class("err")
        else:
            self.toast_box.remove_css_class("err")

    def _run_async(self, label: str, fn: Callable[[], Any], *, refresh_nv: bool = False) -> None:
        def _worker() -> None:
            try:
                fn()
                snap = self.client.get_snapshot()
                dup = snap.daemon_running or self.client.daemon_available()
                GLib.idle_add(self._apply_snapshot, snap, dup)
                if refresh_nv:
                    nv = self.client.get_nvidia_status(fast=True)
                    with self._lock:
                        self._nv_status = nv
                    GLib.idle_add(self._apply_nvidia_status, nv)
                GLib.idle_add(self._set_toast, label, False)
            except Exception as exc:
                GLib.idle_add(self._set_toast, str(exc), True)

        threading.Thread(target=_worker, daemon=True).start()

    def _manual_refresh(self) -> None:
        self._force_nv_refresh = True
        self._wake_evt.set()
        self._set_toast("Refreshing hardware telemetry & driver info...")

    def _set_manual_fan(self, slot_idx: int, rpm: int) -> None:
        fan_index = slot_idx + 1
        label = "CPU Fan" if slot_idx == 0 else "GPU Fan"
        if self._snap and len(self._snap.power_fan.fans) > slot_idx:
            f = self._snap.power_fan.fans[slot_idx]
            fan_index = f.index
            label = f.label
        self._run_async(
            f"{label} -> {rpm} RPM",
            lambda: self.client.set_fan_target(fan_index, rpm),
        )

    def _step_all_fans(self, delta: int) -> None:
        if not self._snap or not self._snap.power_fan.fans:
            return
        fans = self._snap.power_fan.fans
        base = fans[0].target_rpm or fans[0].rpm or 2800
        nxt = max(1800, min(5400, base + 200 * delta))

        def _do() -> None:
            for f in fans:
                self.client.set_fan_target(f.index, nxt)

        self._run_async(f"All fans -> {nxt} RPM (Custom mode)", _do)

    def _apply_ec_step(self, step_level: int) -> None:
        self._ec_step_level = step_level
        steps = [min(10, max(1, step_level - 4 + i // 2)) for i in range(10)]
        self._run_async(f"EC Fan Table -> level {step_level} ({steps})", lambda: self.client.set_fan_table(steps))

    def _step_hysteresis(self, delta: int) -> None:
        if not self._snap:
            return
        cur = self._snap.fan_curve.hysteresis_c
        nxt = max(0, min(15, cur + delta))
        self._run_async(f"Fan curve hysteresis -> {nxt} °C", lambda: self.client.update_fan_curve(hysteresis_c=nxt))

    def _select_curve_channel(self, ch_key: str) -> None:
        self.curve_canvas.set_active_channel(ch_key)
        for k, btn in self._curve_ch_btns.items():
            if k == ch_key:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self._sync_selected_curve_controls()

    def _select_curve_point_idx(self, idx: int) -> None:
        ch = self.curve_canvas.selected_channel
        if self.curve_canvas.active_channel in ("cpu", "gpu"):
            ch = self.curve_canvas.active_channel
        self.curve_canvas.set_selection(ch, idx)
        self._sync_selected_curve_controls()

    def _on_canvas_selection_changed(self, _channel: str, _idx: int) -> None:
        self._sync_selected_curve_controls()

    def _sync_selected_curve_controls(self) -> None:
        on_bat = bool(self._snap and self._snap.system.ac_online is False)
        sel_ch = self.curve_canvas.selected_channel
        sel_idx = self.curve_canvas.selected_index
        sel_pt = self.curve_canvas.get_selected_point()

        for idx, btn in self._curve_pt_btns.items():
            if idx == sel_idx:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

        if sel_pt is not None:
            tag = f"{sel_ch.upper()} P{sel_idx + 1}"
            self.th_sel_temp_row.set_value(
                f"{sel_pt.temp_c} °C",
                sensitive=not on_bat,
                desc=f"Editing {tag} temperature (±2 °C, clamped between neighbors)",
            )
            self.th_sel_rpm_row.set_value(
                f"{sel_pt.rpm:,} RPM",
                sensitive=not on_bat,
                desc=f"Editing {tag} fan speed (±100 RPM, range 1800–5400 RPM)",
            )
        else:
            self.th_sel_temp_row.set_value("--", sensitive=False)
            self.th_sel_rpm_row.set_value("--", sensitive=False)

    def _on_canvas_curve_commit(self, channel: str, points: list[FanCurvePoint]) -> None:
        payload = [{"temp_c": p.temp_c, "rpm": p.rpm} for p in points]
        if self._snap is not None:
            copied = [FanCurvePoint(p.temp_c, p.rpm) for p in points]
            if channel == "cpu":
                self._snap.fan_curve.cpu_points = copied
            else:
                self._snap.fan_curve.gpu_points = copied
        self._sync_selected_curve_controls()
        idx = self.curve_canvas.selected_index
        pt = points[min(idx, len(points) - 1)]
        if channel == "cpu":
            self._run_async(
                f"CPU curve P{idx + 1} -> {pt.temp_c}°C : {pt.rpm:,} RPM",
                lambda: self.client.update_fan_curve(cpu_points=payload),
            )
        else:
            self._run_async(
                f"GPU curve P{idx + 1} -> {pt.temp_c}°C : {pt.rpm:,} RPM",
                lambda: self.client.update_fan_curve(gpu_points=payload),
            )

    def _step_selected_curve_point(self, *, temp_delta: int, rpm_delta: int) -> None:
        if not self._snap:
            return
        channel = self.curve_canvas.selected_channel
        pts = list(
            self._snap.fan_curve.cpu_points
            if channel == "cpu"
            else self._snap.fan_curve.gpu_points
        )
        if not pts:
            return
        idx = max(0, min(self.curve_canvas.selected_index, len(pts) - 1))
        min_t = (pts[idx - 1].temp_c + 2) if idx > 0 else 35
        max_t = (pts[idx + 1].temp_c - 2) if idx < len(pts) - 1 else 100
        cur = pts[idx]
        new_t = cur.temp_c if min_t > max_t else max(min_t, min(max_t, cur.temp_c + temp_delta))
        new_rpm = max(1800, min(5400, cur.rpm + rpm_delta))
        if new_t == cur.temp_c and new_rpm == cur.rpm:
            return
        pts[idx] = FanCurvePoint(temp_c=new_t, rpm=new_rpm)
        if channel == "cpu":
            self.curve_canvas.update_data(pts, self._snap.fan_curve.gpu_points, self._snap.power_fan.cpu_temp_c, float(self._snap.gpu.temp_c) if self._snap.gpu.temp_c is not None else None)
        else:
            self.curve_canvas.update_data(self._snap.fan_curve.cpu_points, pts, self._snap.power_fan.cpu_temp_c, float(self._snap.gpu.temp_c) if self._snap.gpu.temp_c is not None else None)
        self._on_canvas_curve_commit(channel, pts)

    def _reset_cpu_defaults(self) -> None:
        fallback = {"ppt_pl1_spl": 65, "ppt_pl2_sppt": 85, "ppt_pl3_fppt": 102}
        targets: dict[str, int] = dict(fallback)
        if self._snap and self._snap.power_fan.cpu_limits:
            for key, default_val in fallback.items():
                attr = self._snap.power_fan.cpu_limits.get(key)
                if attr and attr.default_w is not None:
                    targets[key] = attr.default_w

        def _do() -> None:
            for key, watts in targets.items():
                self.client.set_cpu_pl(key, watts)

        self._run_async(
            f"CPU PL reset to BIOS defaults ({targets['ppt_pl1_spl']}/{targets['ppt_pl2_sppt']}/{targets['ppt_pl3_fppt']} W)",
            _do,
        )

    def _reset_default_curve(self) -> None:
        d = FanCurveConfig()
        cpu = [{"temp_c": p.temp_c, "rpm": p.rpm} for p in d.cpu_points]
        gpu = [{"temp_c": p.temp_c, "rpm": p.rpm} for p in d.gpu_points]
        self._run_async(
            "Reset fan curve to defaults",
            lambda: self.client.update_fan_curve(cpu_points=cpu, gpu_points=gpu, hysteresis_c=d.hysteresis_c),
        )

    def _cycle_battery_mode(self, delta: int) -> None:
        modes = ["conservation", "normal", "rapid"]
        cur = self._snap.system.charge_mode if self._snap else "normal"
        idx = modes.index(cur) if cur in modes else 1
        nxt = modes[(idx + delta) % len(modes)]
        self._run_async(f"Battery Mode -> {nxt}", lambda: self.client.set_battery_mode(nxt))

    def _cycle_refresh_rate(self, delta: int) -> None:
        if not self._snap or not self._snap.displays:
            return
        d = self._snap.displays[0]
        rates = d.available_refresh_rates
        if not rates:
            return
        idx = min(range(len(rates)), key=lambda i: abs(rates[i] - d.refresh_hz))
        nxt = rates[(idx + delta) % len(rates)]
        self._run_async(f"Refresh Rate -> {nxt:g} Hz", lambda: self.client.set_refresh_rate(nxt))

    def _step_quick_gpu_oc(self, delta: int) -> None:
        if not self._snap:
            return
        cur = self._snap.gpu.core_offset_mhz or 0
        nxt = max(0, min(self._snap.gpu.max_core_offset_mhz, cur + 15 * delta))
        self._run_async(f"GPU Core OC -> +{nxt} MHz", lambda: self.client.set_gpu_oc(core_mhz=nxt))

    def _step_kbd_backlight(self, delta: int) -> None:
        if not self._snap:
            return
        mx = self._snap.system.kbd_backlight_max or 2
        cur = self._snap.system.kbd_backlight or 0
        nxt = (cur + delta) % (mx + 1)
        self._run_async(f"Keyboard backlight -> {nxt}/{mx}", lambda: self.client.set_kbd_backlight(nxt))

    def _refresh_gpu_processes(self) -> None:
        def _worker() -> None:
            try:
                procs = self.client.get_nvidia_processes()
                GLib.idle_add(self._render_gpu_processes, procs)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _render_gpu_processes(self, procs: list[Any]) -> None:
        while child := self.gpu_proc_list.get_first_child():
            self.gpu_proc_list.remove(child)
        set_badge(self.gpu_proc_badge, f"{len(procs)} active", "info" if procs else "neutral")
        if not procs:
            self.gpu_proc_list.append(make_label("No active dGPU processes (RTD3 idle).", css_classes=("legion-caption",)))
            return
        for p in procs[:5]:
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            row.add_css_class("legion-inset")
            row.append(make_label(p.name, css_classes=("legion-mono-val",)))
            row.append(make_label(f"PID {p.pid} • {p.kind}", css_classes=("legion-caption",), hexpand=True))
            row.append(make_label(f"{p.used_memory_mb} MB", css_classes=("legion-mono-small", "legion-cyan-text")))
            self.gpu_proc_list.append(row)

    def _start_nv_job(self, action: str, params: dict[str, Any], msg: str) -> None:
        def _worker() -> None:
            try:
                job = self.client.run_nvidia_job(action, params, wait=False)
                with self._lock:
                    self._nv_job = job
                    self._nv_job_id = job.get("job_id")
                self._wake_evt.set()
                GLib.idle_add(self._set_toast, msg, False)
            except Exception as exc:
                GLib.idle_add(self._set_toast, str(exc), True)

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def _is_nv_update_reboot_pending(nv: NvidiaDriverStatus | None, nv_job: dict[str, Any] | None) -> bool:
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

    def _show_info_dialog(self, title: str, detail: str) -> None:
        try:
            dlg = Gtk.AlertDialog(message=title, detail=detail, buttons=["OK"])
            dlg.show(self)
        except Exception:
            self._set_toast(f"{title}: {detail}", False)

    def _on_nv_update_clicked(self, _btn: Gtk.Button | None = None) -> None:
        with self._lock:
            nv = self._nv_status
            nv_job = self._nv_job
            running_id = self._nv_job_id
        if running_id or (nv_job and nv_job.get("state") == "running"):
            self._set_toast("An NVIDIA driver job is already running — watch the progress bar.", True)
            return
        if self._is_nv_update_reboot_pending(nv, nv_job):
            drv_s = (
                f"{(nv.installed_branch or nv.installed_package) if nv else 'NVIDIA driver'} "
                f"({nv.installed_version if nv and nv.installed_version else 'installed'})"
            )
            if nv and nv.loaded_version and nv.installed_version and not nv.installed_version.startswith(nv.loaded_version):
                loaded_detail = f"Currently loaded kernel module: {nv.loaded_version}."
            else:
                loaded_detail = "Driver update is installed and awaiting boot verification."
            self._set_toast(f"Update already installed ({drv_s}) — REBOOT REQUIRED to apply.", False)
            self._show_info_dialog(
                "Update Already Installed — Reboot Required",
                f"NVIDIA driver {drv_s} is already installed.\n{loaded_detail}\nPlease reboot your system to apply the update.",
            )
            return
        self._start_nv_job("update", {"latest": False}, "Checking / updating NVIDIA driver...")

    def _toggle_nv_hold(self) -> None:
        held = bool(self._nv_status and self._nv_status.held_packages)
        self._run_async(
            f"NVIDIA APT Hold -> {'HELD' if not held else 'UNHELD'}",
            lambda: self.client.set_nvidia_hold(not held),
            refresh_nv=True,
        )

    def _toggle_safe_mode(self, enabled: bool) -> None:
        act = "safe_mode_on" if enabled else "safe_mode_off"
        self._start_nv_job(act, {}, f"Started {act}...")

    def _cycle_clk_cap(self, delta: int) -> None:
        self._clk_cap_idx = (self._clk_cap_idx + delta) % len(self.CLK_CAP_PRESETS)
        cap = self.CLK_CAP_PRESETS[self._clk_cap_idx]
        if cap is None:
            self._run_async("GPU Clocks unlocked", lambda: self.client.set_nvidia_clocks(reset=True), refresh_nv=True)
        else:
            self._run_async(
                f"GPU Clock cap -> 210..{cap} MHz",
                lambda: self.client.set_nvidia_clocks(min_mhz=210, max_mhz=cap),
                refresh_nv=True,
            )

    def _cycle_rtd3(self, delta: int) -> None:
        modes = ["off", "coarse", "fine", "s0ix"]
        cur = 2
        if self._nv_status:
            mp_val = self._nv_status.configured_modprobe.dynamic_power_management
            if mp_val is not None:
                cur = int(mp_val)
            else:
                cur = int(self._nv_status.live_params.get("DynamicPowerManagement", 2))
        nxt = modes[(cur + delta) % len(modes)]
        self._start_nv_job("modprobe_update", {"dynamic_power_management": nxt}, f"Applying RTD3={nxt}...")

    def _set_sync_btn_state(self, visible: bool, tooltip: str = "") -> bool:
        self.sync_service_btn.set_visible(visible)
        if tooltip:
            self.sync_service_btn.set_tooltip_text(
                f"Sync /opt/legionctl, kmod & legionctld ({tooltip})"
            )
        return False

    def _on_sync_service_clicked(self, _btn: Gtk.Button | None = None) -> None:
        src = self._install_source_dir
        if src is None:
            chk = check_install()
            src = chk.source_dir
        if src is None:
            self._set_toast("LegionCtl source directory not found.", True)
            return
        self.sync_service_btn.set_sensitive(False)
        self.sync_service_btn.set_label("Syncing...")
        self._set_toast("Updating background service & desktop launcher (password prompt)...")

        def _worker() -> None:
            try:
                rc = run_install(src, quiet=True)
                if rc == 0:
                    wait_for_daemon(timeout_s=8.0)
                    GLib.idle_add(self._set_sync_btn_state, False, "")
                    self._force_nv_refresh = True
                    self._wake_evt.set()
                    GLib.idle_add(
                        self._set_toast,
                        "LegionCtl service, kernel module, and desktop app updated.",
                        False,
                    )
                else:
                    GLib.idle_add(
                        self._set_toast,
                        f"Service sync exited with code {rc} (canceled or failed).",
                        True,
                    )
            except Exception as exc:
                GLib.idle_add(self._set_toast, str(exc), True)
            finally:
                GLib.idle_add(self.sync_service_btn.set_label, "Sync Service")
                GLib.idle_add(self.sync_service_btn.set_sensitive, True)

        threading.Thread(target=_worker, daemon=True).start()

    # --- Background Polling Loop ---
    def _bg_poll_loop(self) -> None:
        last_snap = 0.0
        last_nv = 0.0
        last_job = 0.0
        checked_install = False
        while not self._stop_evt.is_set():
            if not checked_install:
                checked_install = True
                try:
                    chk = check_install()
                    if chk.needed and chk.source_dir is not None:
                        self._install_source_dir = chk.source_dir
                        GLib.idle_add(self._set_sync_btn_state, True, "; ".join(chk.reasons))
                except Exception:
                    pass
            now = time.monotonic()
            with self._lock:
                job_id = self._nv_job_id
                prev_running = bool(self._nv_job and self._nv_job.get("state") == "running")
                force_nv = self._force_nv_refresh
                need_nv = self._nv_status is None
                active_view = self._active_view

            if now - last_snap >= 1.5 or force_nv:
                try:
                    snap = self.client.get_snapshot()
                    dup = snap.daemon_running or self.client.daemon_available()
                    GLib.idle_add(self._apply_snapshot, snap, dup)
                except Exception:
                    pass
                last_snap = time.monotonic()

            if job_id or prev_running or (active_view == "nvidia" and now - last_job >= 0.5):
                try:
                    jst = self.client.get_nvidia_job_status(job_id=job_id, since=0)
                    jstate = jst.get("state")
                    was_tracking = bool(job_id or prev_running)
                    with self._lock:
                        self._nv_job = jst
                        if jstate in ("ok", "failed", "idle"):
                            if was_tracking and jstate in ("ok", "failed"):
                                self._force_nv_refresh = True
                            self._nv_job_id = None
                        elif jstate == "running":
                            self._nv_job_id = jst.get("job_id")
                    GLib.idle_add(self._apply_nv_job, jst)
                    if was_tracking and jstate == "ok":
                        act = jst.get("action")
                        res = jst.get("result") or {}
                        if act in ("update", "install", "rollback"):
                            drv_name = (
                                f"{res.get('branch') or res.get('package') or 'NVIDIA driver'} "
                                f"({res.get('version') or 'latest'})"
                            )
                            if res.get("already_up_to_date") and res.get("reboot_required"):
                                GLib.idle_add(
                                    self._set_toast,
                                    f"Update already installed: {drv_name} — REBOOT REQUIRED.",
                                    False,
                                )
                                GLib.idle_add(
                                    self._show_info_dialog,
                                    "Update Already Installed — Reboot Required",
                                    f"{drv_name} is already installed.\nPlease reboot Ubuntu to finish loading the updated driver.",
                                )
                            elif res.get("already_up_to_date"):
                                GLib.idle_add(
                                    self._set_toast,
                                    f"{drv_name} is already up to date (no reboot needed).",
                                    False,
                                )
                            elif res.get("reboot_required", True):
                                GLib.idle_add(
                                    self._set_toast,
                                    f"Installed {drv_name} — REBOOT REQUIRED to activate updated driver.",
                                    False,
                                )
                                GLib.idle_add(
                                    self._show_info_dialog,
                                    "Update Installed — Reboot Required",
                                    f"Installed {drv_name}.\nPlease reboot Ubuntu to activate the updated kernel module.",
                                )
                        elif res.get("reboot_required"):
                            GLib.idle_add(self._set_toast, f"NVIDIA {act} completed (reboot required).", False)
                        else:
                            GLib.idle_add(self._set_toast, f"NVIDIA {act} completed.", False)
                    elif was_tracking and jstate == "failed":
                        GLib.idle_add(
                            self._set_toast,
                            f"NVIDIA {jst.get('action')} failed: {jst.get('error')}",
                            True,
                        )
                except Exception:
                    pass
                last_job = time.monotonic()

            if force_nv or need_nv or (active_view == "nvidia" and now - last_nv >= 5.0):
                try:
                    nv = self.client.get_nvidia_status(fast=True)
                    with self._lock:
                        self._nv_status = nv
                        self._force_nv_refresh = False
                    GLib.idle_add(self._apply_nvidia_status, nv)
                except Exception:
                    with self._lock:
                        self._force_nv_refresh = False
                last_nv = time.monotonic()

            self._wake_evt.wait(0.35 if job_id else 0.75)
            self._wake_evt.clear()

    # --- UI State Sync (Main Thread) ---
    def _apply_snapshot(self, snap: SystemSnapshot, daemon_up: bool) -> bool:
        self._snap = snap
        pf = snap.power_fan
        gpu = snap.gpu
        disp = snap.displays[0] if snap.displays else None
        sys_st = snap.system
        fc = snap.fan_curve
        on_bat = sys_st.ac_online is False

        # Power and hardware status
        set_badge(self.daemon_badge, "Daemon active" if daemon_up else "Direct mode", "ok" if daemon_up else "neutral")
        set_badge(self.kmod_badge, "Bridge loaded" if pf.ext_module_loaded else "Bridge off", "ok" if pf.ext_module_loaded else "warn")
        self.hw_bios_lbl.set_label(f"BIOS: {snap.bios_version or '?'}")
        self.hw_gpu_lbl.set_label(gpu.name or "Graphics unavailable")
        self.hw_gpu_lbl.set_tooltip_text(gpu.name or None)
        source = {True: "AC", False: "Battery", None: "Power unknown"}[sys_st.ac_online]
        capacity = sys_st.battery_capacity_pct
        set_badge(self.hw_power_lbl, f"{source} · {capacity}%" if capacity is not None else source,
                  "ok" if sys_st.ac_online else "neutral")

        f1 = pf.fans[0].rpm if pf.fans else None
        f2 = pf.fans[1].rpm if len(pf.fans) > 1 else None

        limits = []
        for name, key in (("PL1", "ppt_pl1_spl"), ("PL2", "ppt_pl2_sppt")):
            limit = pf.cpu_limits.get(key)
            if limit and limit.current_w is not None:
                limits.append(f"{name} {limit.current_w} W")
        limits.append("Curve on" if fc.enabled else "Curve off")
        self.kpi_cpu.update(pf.cpu_temp_c, f1, "   ·   ".join(limits))
        graphics = [gpu.gpu_working_mode or "Graphics"]
        if gpu.power_draw_w is not None:
            graphics.append(f"{gpu.power_draw_w:.1f} W")
        if gpu.driver_version:
            graphics.append(f"{gpu.core_offset_mhz or 0:+} / {gpu.mem_offset_mhz or 0:+} MHz")
        self.kpi_gpu.update(gpu.temp_c, f2, "   ·   ".join(graphics))

        # Overview Thermal Mode Tiles
        cur_mode = pf.thermal_mode or "unknown"
        self.ov_mode_badge.set_visible(on_bat)
        if on_bat:
            set_badge(self.ov_mode_badge, "Connect AC for Performance, Extreme or Custom", "warn")
        self.active_profile.set_label(f"{cur_mode.title()} profile  ·  {source}")
        avail = set(pf.available_modes or [])
        for key, btn in self._ov_mode_tiles.items():
            btn.remove_css_class("active")
            btn.remove_css_class("legion")
            if key == cur_mode:
                btn.add_css_class("legion" if key == "extreme" else "active")
            needs_ac = on_bat and key in {"performance", "extreme", "custom"}
            btn.set_sensitive(not needs_ac and (not avail or key in avail))
            btn.set_tooltip_text("Connect AC power to enable this profile" if needs_ac else None)

        # Overview Quick Controls
        tgt_s = f"{pf.fans[0].target_rpm} RPM" if (pf.fans and pf.fans[0].target_rpm) else f"Auto ({f1 or 0})"
        self.ov_fan_quick.set_value(tgt_s, sensitive=not on_bat)
        self.ov_fullspeed_row.set_state(pf.fan_full_speed, sensitive=not on_bat)
        self.ov_curve_row.set_state(fc.enabled, sensitive=not on_bat)
        self.ov_bat_row.set_value(sys_st.charge_mode.title())
        self.ov_hdr_row.set_state(disp.hdr_enabled if disp else None, sensitive=disp is not None)
        self.ov_hz_row.set_value(f"{disp.refresh_hz:g} Hz" if disp else "n/a", sensitive=bool(disp and disp.available_refresh_rates))
        self.ov_oc_row.set_value(f"+{gpu.core_offset_mhz or 0} / +{gpu.mem_offset_mhz or 0}")

        # Thermal & Fans Page
        self.th_fullspeed_row.set_state(pf.fan_full_speed, sensitive=not on_bat)
        if len(pf.fans) > 0:
            f = pf.fans[0]
            self.th_fan1_ctrl.update_channel(rpm=f.rpm, target_rpm=f.target_rpm, min_rpm=f.min_rpm, max_rpm=f.max_rpm, sensitive=not on_bat)
        if len(pf.fans) > 1:
            f = pf.fans[1]
            self.th_fan2_ctrl.update_channel(rpm=f.rpm, target_rpm=f.target_rpm, min_rpm=f.min_rpm, max_rpm=f.max_rpm, sensitive=not on_bat)
        for s_idx, b in self._ec_step_btns.items():
            if s_idx == self._ec_step_level:
                b.add_css_class("active")
            else:
                b.remove_css_class("active")
            b.set_sensitive(not on_bat and pf.ext_module_loaded)

        self.th_cpu_reset_btn.set_sensitive(not on_bat and bool(pf.cpu_limits))
        for attr_key, slider in (
            ("ppt_pl1_spl", self.th_pl1),
            ("ppt_pl2_sppt", self.th_pl2),
            ("ppt_pl3_fppt", self.th_pl3),
        ):
            if attr_key in pf.cpu_limits:
                a = pf.cpu_limits[attr_key]
                cap_parts: list[str] = []
                if a.default_w is not None:
                    cap_parts.append(f"BIOS default: {a.default_w} W")
                if a.min_w is not None and a.max_w is not None:
                    cap_parts.append(f"Range: {a.min_w} – {a.max_w} W")
                slider.set_value(
                    a.current_w,
                    min_val=a.min_w,
                    max_val=a.max_w,
                    sensitive=not on_bat,
                    caption=" • ".join(cap_parts) if cap_parts else None,
                )

        set_badge(self.th_hyst_badge, f"Hysteresis {fc.hysteresis_c} °C", "ok" if fc.enabled else "neutral")
        self.th_curve_toggle.set_state(fc.enabled, sensitive=not on_bat)
        self.th_hyst_row.set_value(f"{fc.hysteresis_c} °C", sensitive=not on_bat)
        self.curve_canvas.set_editable(not on_bat)
        self.curve_canvas.update_data(
            fc.cpu_points,
            fc.gpu_points,
            pf.cpu_temp_c,
            float(gpu.temp_c) if gpu.temp_c is not None else None,
        )
        self._sync_selected_curve_controls()
        if on_bat:
            self.th_curve_status_lbl.set_label("Disabled on battery power — connect AC power to run custom fan curve.")
        elif fc.enabled:
            ct = snap.last_curve_targets or {}
            c_tgt = ct.get("cpu_target_rpm")
            g_tgt = ct.get("gpu_target_rpm")
            ec_st = ct.get("ec_step")
            if c_tgt or g_tgt:
                self.th_curve_status_lbl.set_label(
                    f"Active — CPU target {c_tgt or 0:,} RPM • GPU target {g_tgt or 0:,} RPM • Hardware step {ec_st or '-'}"
                )
            else:
                self.th_curve_status_lbl.set_label("Active — daemon curve loop controlling fans.")
        else:
            self.th_curve_status_lbl.set_label(
                "Standby — click/drag dots on the graph or step below, then enable curve to control fans."
            )

        # GPU & OC Page
        self.gpu_kpi_temp.update_values(f"{gpu.temp_c or 0} °C", f"{gpu.power_draw_w or 0:.1f} / {gpu.power_limit_w or 115:.0f} W • {gpu.pstate or 'P?'}", (gpu.power_draw_w or 0) / (gpu.power_max_w or 115.0))
        self.gpu_kpi_clk.update_values(f"{gpu.gpu_clock_mhz or 0:,} MHz", f"Mem {gpu.mem_clock_mhz or 0:,} MHz • +{gpu.core_offset_mhz or 0}/+{gpu.mem_offset_mhz or 0}", (gpu.gpu_clock_mhz or 0) / 2500.0)
        self.gpu_kpi_vram.update_values(f"{gpu.mem_used_mb or 0:,} MB", f"{gpu.mem_total_mb or 8192:,} MB Total • Util {gpu.gpu_util_pct or 0}%", (gpu.mem_used_mb or 0) / max(1, gpu.mem_total_mb or 8192))

        if gpu.power_limit_writable:
            pwr_cap_txt = (
                f"Stock default: {gpu.power_default_w or 50:g} W • "
                f"Perf/Max: 100–{gpu.power_max_w or 115:g} W • "
                f"Range: {gpu.power_min_w or 5:g} – {gpu.power_max_w or 115:g} W"
            )
        else:
            pwr_cap_txt = (
                f"Auto-managed by Lenovo Thermal Mode & Dynamic Boost "
                f"(current ceiling {gpu.power_limit_w or gpu.power_default_w or 50:g} W, max {gpu.power_max_w or 115:g} W)"
            )
        self.gpu_power_slider.set_value(
            gpu.power_limit_w or gpu.power_default_w,
            min_val=gpu.power_min_w or 5,
            max_val=gpu.power_max_w or 115,
            sensitive=bool(gpu.driver_version) and gpu.power_limit_writable,
            caption=pwr_cap_txt,
        )
        has_nvml = bool(gpu.driver_version)
        self.gpu_legion_oc_btn.set_sensitive(has_nvml)
        self.gpu_core_slider.set_value(gpu.core_offset_mhz or 0, max_val=gpu.max_core_offset_mhz, sensitive=has_nvml)
        self.gpu_mem_slider.set_value(gpu.mem_offset_mhz or 0, max_val=gpu.max_mem_offset_mhz, sensitive=has_nvml)
        cur_mux = (gpu.gpu_working_mode or "hybrid").split()[0]
        with self._lock:
            nv_now = self._nv_status
        prime_s = (nv_now.prime_mode if nv_now and nv_now.prime_mode else "unknown")
        sm_tag = " • SAFE MODE (iGPU fallback)" if (nv_now and nv_now.safe_mode.safe_mode_active) else ""
        self.gpu_mode_summary_lbl.set_label(
            f"BIOS MUX: {gpu.gpu_working_mode or 'unknown'} • Ubuntu PRIME: {prime_s}{sm_tag}"
        )
        for m, btn in self._mux_btns.items():
            btn.remove_css_class("active")
            btn.remove_css_class("legion")
            if m == cur_mux:
                btn.add_css_class("legion" if m == "dgpu" else "active")
            btn.set_sensitive(gpu.ext_module_loaded)

        wmi_gpu_ok = gpu.ext_module_loaded and gpu.wmi_limits_supported
        wmi_unavail_txt = "Managed automatically by BIOS Thermal Mode (manual WMI override unsupported on this BIOS)"
        self.gpu_wmi_ctgp.set_value(
            gpu.wmi_ctgp_w if wmi_gpu_ok else None,
            sensitive=wmi_gpu_ok and gpu.wmi_ctgp_w is not None,
            caption="Default: BIOS Auto (100 W Perf / 115 W Max) • Range: 20 – 115 W" if wmi_gpu_ok else wmi_unavail_txt,
        )
        self.gpu_wmi_boost.set_value(
            gpu.wmi_power_boost_w if wmi_gpu_ok else None,
            sensitive=wmi_gpu_ok and gpu.wmi_power_boost_w is not None,
            caption="Default: BIOS Auto (15–25 W) • Range: 0 – 25 W" if wmi_gpu_ok else wmi_unavail_txt,
        )
        self.gpu_wmi_temp.set_value(
            gpu.wmi_temp_limit_c if wmi_gpu_ok else None,
            sensitive=wmi_gpu_ok and gpu.wmi_temp_limit_c is not None,
            caption="Stock default: 87 °C • Range: 75 – 87 °C" if wmi_gpu_ok else wmi_unavail_txt,
        )

        # Display & HDR Page
        if disp:
            set_badge(self.disp_hdr_badge, "BT2100 HDR" if disp.hdr_enabled else "SDR", "info" if disp.hdr_enabled else "neutral")
            self.disp_res_lbl.set_label(f"{disp.width} × {disp.height}")
            self.disp_meta_lbl.set_label(f"{disp.refresh_hz:g} Hz • {disp.scale:g}× Scale")
            set_badge(self.disp_b_hdr, "HDR" if disp.hdr_enabled else "SDR", "info" if disp.hdr_enabled else "neutral")
            set_badge(self.disp_b_vrr, "VRR on" if disp.vrr_enabled else "VRR off", "ok" if disp.vrr_enabled else "neutral")
            if disp.overdrive_supported:
                set_badge(
                    self.disp_b_od,
                    "Overdrive on" if disp.overdrive else "Overdrive off",
                    "warn" if disp.overdrive else "neutral",
                )
            else:
                set_badge(self.disp_b_od, "Overdrive N/A", "neutral")
            self.disp_connector_lbl.set_label(f"Connector: {disp.connector} ({disp.display_name})")
            self.disp_mode_lbl.set_label(f"Mode ID: {disp.current_mode_id}")
            self.disp_color_lbl.set_label(f"Color Mode: {disp.color_mode} ({'HDR BT2100' if disp.hdr_enabled else 'SDR'})")
            self.disp_hdr_toggle.set_state(disp.hdr_enabled, sensitive=disp.hdr_supported)
            self.disp_vrr_toggle.set_state(disp.vrr_enabled, sensitive=disp.vrr_supported)
            if not pf.ext_module_loaded:
                self.disp_od_toggle.set_state(
                    None,
                    sensitive=False,
                    desc="Load kernel bridge (Sync Service) to detect Panel Overdrive support",
                )
            elif not disp.overdrive_supported:
                self.disp_od_toggle.set_state(
                    False,
                    sensitive=False,
                    desc="Not supported by this display or BIOS (WMI IsSupportOD = 0)",
                )
            else:
                self.disp_od_toggle.set_state(
                    bool(disp.overdrive),
                    sensitive=True,
                    desc="Reduces LCD pixel response time when supported by panel & BIOS",
                )

            while child := self.disp_hz_pills.get_first_child():
                self.disp_hz_pills.remove(child)
            for hz in disp.available_refresh_rates:
                b = make_button(
                    f"{hz:g} Hz",
                    lambda _b, r=hz: self._run_async(f"Refresh Rate -> {r:g} Hz", lambda: self.client.set_refresh_rate(r)),
                    css_class="legion-pill",
                )
                if abs(hz - disp.refresh_hz) < 0.5:
                    b.add_css_class("active")
                self.disp_hz_pills.append(b)

        # Battery & Sys Page
        self.charge_bar.set_visible(capacity is not None)
        self.charge_bar.set_fraction((capacity or 0) / 100)
        charge = [f"{capacity}%" if capacity is not None else "Charge unavailable"]
        if sys_st.battery_status:
            charge.append(sys_st.battery_status)
        if sys_st.battery_power_w is not None:
            charge.append(f"{sys_st.battery_power_w:.1f} W")
        set_badge(self.bat_badge, "  ·  ".join(charge), "ok" if capacity is not None else "neutral")
        for m, btn in self._bat_btns.items():
            btn.remove_css_class("active")
            btn.remove_css_class("legion")
            if m == sys_st.charge_mode:
                btn.add_css_class("legion" if m == "rapid" else "active")
        self.sys_usb_row.set_state(sys_st.usb_charging)
        self.sys_fn_row.set_state(sys_st.fn_lock)
        self.sys_cam_row.set_state(sys_st.camera_power)
        self.sys_kbd_row.set_value(f"{sys_st.kbd_backlight or 0} / {sys_st.kbd_backlight_max or 2}")
        if not pf.ext_module_loaded:
            self.sys_winkey_row.set_state(None, sensitive=False)
            self.sys_tp_row.set_state(None, sensitive=False)
        else:
            if sys_st.win_key_lock_supported:
                self.sys_winkey_row.set_state(
                    bool(sys_st.win_key_lock),
                    sensitive=True,
                    desc="Disable Super/Win key during fullscreen gaming",
                )
            else:
                self.sys_winkey_row.set_state(
                    False,
                    sensitive=False,
                    desc="Not supported by this BIOS (WMI IsSupportDisableWinKey = 0)",
                )
            if sys_st.touchpad_lock_supported:
                self.sys_tp_row.set_state(
                    bool(sys_st.touchpad_lock),
                    sensitive=True,
                    desc="Disable built-in touchpad",
                )
            else:
                self.sys_tp_row.set_state(
                    False,
                    sensitive=False,
                    desc="Not supported by this BIOS (WMI IsSupportDisableTP = 0)",
                )
        self.sys_flip_row.set_state(sys_st.flip_to_start, sensitive=pf.ext_module_loaded)

        return False

    def _apply_nvidia_status(self, nv: NvidiaDriverStatus) -> bool:
        self._nv_status = nv
        sm = nv.safe_mode
        mp = nv.configured_modprobe
        if sm.safe_mode_active:
            set_badge(self.nv_badge, "Safe mode (iGPU)", "danger")
            reason_s = sm.safe_mode_reason or "iGPU fallback engaged"
            self.ov_safemode_lbl.set_label(f"Safe Driver Mode active (iGPU fallback): {reason_s}")
            self.gpu_safemode_lbl.set_label(f"Safe Driver Mode active (PRIME={nv.prime_mode or 'intel'}): {reason_s}")
            self.ov_safemode_banner.set_visible(True)
            self.gpu_safemode_banner.set_visible(True)
        else:
            self.ov_safemode_banner.set_visible(False)
            self.gpu_safemode_banner.set_visible(False)
            if nv.update_available:
                set_badge(self.nv_badge, f"Update -> {nv.candidate_version or nv.latest_branch}", "warn")
            elif nv.reboot_required:
                set_badge(self.nv_badge, "Reboot required", "warn")
            else:
                set_badge(self.nv_badge, "Up to date", "ok")

        if self._snap is not None:
            self.gpu_mode_summary_lbl.set_label(
                f"BIOS MUX: {self._snap.gpu.gpu_working_mode or 'unknown'} • Ubuntu PRIME: {nv.prime_mode or 'unknown'}"
                + (" • SAFE MODE (iGPU fallback)" if sm.safe_mode_active else "")
            )

        self.nv_summary_lbl.set_label(
            f"Installed: {nv.installed_package or 'none'} ({nv.installed_version or '?'}) • Loaded: {nv.loaded_version or 'none'} • {nv.module_type}"
        )
        self.nv_hold_btn.set_label(f"APT Pin: {'HELD' if nv.held_packages else 'UNHELD'}")
        self.nv_rollback_btn.set_label(f"Rollback ({nv.last_rollback_target or 'prev'})")

        with self._lock:
            nv_job = dict(self._nv_job) if self._nv_job else None
        running = bool(nv_job and nv_job.get("state") == "running")
        if running:
            self.nv_update_btn.set_label("Updating...")
        elif nv.update_available:
            self.nv_update_btn.set_label(f"Update -> {nv.candidate_version or nv.latest_branch}")
        elif self._is_nv_update_reboot_pending(nv, nv_job):
            self.nv_update_btn.set_label("Installed (Reboot Required)")
        else:
            self.nv_update_btn.set_label("Check for Updates")
        self.nv_update_btn.set_sensitive(not running)

        self.nv_safemode_row.set_state(sm.safe_mode_active)
        self.nv_watchdog_row.set_state(sm.watchdog_enabled)
        for pmode, btn in self._prime_btns.items():
            if pmode == (nv.prime_mode or "on-demand"):
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

        cap = self.CLK_CAP_PRESETS[self._clk_cap_idx]
        clk_s = "Unlocked" if cap is None else f"≤{cap} MHz"
        self.nv_clkcap_row.set_value(clk_s)

        self.nv_boost_row.set_state(nv.dynamic_boost_active if nv.dynamic_boost_active is not None else nv.dynamic_boost_enabled)
        self.nv_persist_row.set_state(nv.persistence_mode)
        s0ix_cfg = mp.enable_s0ix if mp.enable_s0ix is not None else bool(nv.live_params.get("EnableS0ixPowerManagement", 0))
        rebar_cfg = mp.enable_rebar if mp.enable_rebar is not None else bool(nv.live_params.get("EnableResizableBar", 0))
        rtd3_val = mp.dynamic_power_management if mp.dynamic_power_management is not None else nv.live_params.get("DynamicPowerManagement", 2)
        rtd3_names = {0: "off", 1: "coarse", 2: "fine", 3: "s0ix"}

        self.nv_s0ix_row.set_state(s0ix_cfg)
        self.nv_rtd3_row.set_value(f"< {rtd3_names.get(int(rtd3_val), str(rtd3_val))} >")
        self.nv_rebar_row.set_state(rebar_cfg)
        return False

    def _apply_nv_job(self, jst: dict[str, Any]) -> bool:
        state = jst.get("state")
        running = state == "running"
        self.nv_update_btn.set_sensitive(not running)
        if state in ("running", "failed") or (state == "ok" and self._active_view == "nvidia"):
            self.nv_job_box.set_visible(True)
            pct = float(jst.get("percent") or 0.0)
            self.nv_job_bar.set_fraction(max(0.0, min(1.0, pct / 100.0)))
            self.nv_job_pct_lbl.set_label(f"{pct:.0f}%")
            drv_from = jst.get("installed_driver") or (self._nv_status.installed_package if self._nv_status else None)
            drv_to = jst.get("target_driver")
            arrow = f" ({drv_from or 'none'} -> {drv_to})" if drv_to else ""
            phase = jst.get("error") if state == "failed" else (jst.get("phase") or state)
            parts = [f"JOB [{jst.get('action')}{arrow}]", str(phase)]
            if jst.get("download_text"):
                dl_s = str(jst.get("download_text"))
                if jst.get("download_speed_text") and "@" not in dl_s:
                    dl_s += f" @ {jst.get('download_speed_text')}"
                parts.append(dl_s)
            elif jst.get("current_item"):
                parts.append(str(jst.get("current_item")))
            el = jst.get("elapsed_s")
            if isinstance(el, (int, float)):
                parts.append(f"{el:.1f}s")
            self.nv_job_lbl.set_label(" • ".join(parts))
        else:
            self.nv_job_box.set_visible(False)
        if running:
            self.nv_update_btn.set_label("Updating...")
        elif self._nv_status is not None:
            if self._nv_status.update_available:
                self.nv_update_btn.set_label(f"Update -> {self._nv_status.candidate_version or self._nv_status.latest_branch}")
            elif self._is_nv_update_reboot_pending(self._nv_status, jst):
                self.nv_update_btn.set_label("Installed (Reboot Required)")
            else:
                self.nv_update_btn.set_label("Check for Updates")
        return False


class LegionGuiApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="io.legionux.LegionCtl")

    def do_activate(self) -> None:
        Gtk.Window.set_default_icon_name("io.legionux.LegionCtl")
        provider = Gtk.CssProvider()
        provider.load_from_data(LEGION_DARK_CSS.encode("utf-8"))
        display = Gdk.Display.get_default()
        if display is not None:
            Gtk.StyleContext.add_provider_for_display(
                display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )
        win = self.props.active_window
        if win is None:
            win = LegionMainWindow(self)
        win.present()


def main() -> None:
    GLib.set_application_name("LegionCtl")
    GLib.set_prgname("io.legionux.LegionCtl")
    app = LegionGuiApp()
    app.run(sys.argv[:1])
