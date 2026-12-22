"""Reusable GTK4 widgets for LegionCtl."""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Any, Callable, Iterable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, Gtk  # type: ignore

try:
    import gi._gi_cairo  # type: ignore  # noqa: F401
    _HAS_GI_CAIRO = True
except ImportError:
    _HAS_GI_CAIRO = False

try:
    import cairo  # type: ignore
    _HAS_PYCAIRO = True
except ImportError:
    cairo = None  # type: ignore
    _HAS_PYCAIRO = False

from legionctl.config import FanCurvePoint

CPU_COLOR = (1, 103 / 255, 109 / 255)
GPU_COLOR = (72 / 255, 221 / 255, 237 / 255)


def make_label(
    text: str,
    *,
    css_classes: Iterable[str] = (),
    xalign: float = 0.0,
    wrap: bool = False,
    hexpand: bool = False,
) -> Gtk.Label:
    lbl = Gtk.Label(label=text)
    lbl.set_xalign(xalign)
    lbl.set_wrap(wrap)
    lbl.set_hexpand(hexpand)
    for cls in css_classes:
        lbl.add_css_class(cls)
    return lbl


def make_badge(text: str, tone: str = "neutral") -> Gtk.Label:
    lbl = make_label(text, css_classes=("legion-badge", tone), xalign=0.5)
    lbl.set_valign(Gtk.Align.CENTER)
    return lbl


def set_badge(badge: Gtk.Label, text: str, tone: str) -> None:
    badge.set_label(text)
    for old in ("ok", "warn", "danger", "info", "neutral"):
        badge.remove_css_class(old)
    badge.add_css_class(tone)


def make_button(
    label: str,
    on_click: Callable[[Gtk.Button], None] | None = None,
    *,
    variant: str = "secondary",
    css_class: str = "legion-btn",
) -> Gtk.Button:
    btn = Gtk.Button(label=label)
    btn.add_css_class(css_class)
    if variant in ("primary", "danger", "active", "legion"):
        btn.add_css_class(variant)
    if on_click is not None:
        btn.connect("clicked", on_click)
    return btn


def make_card(
    title: str,
    subtitle: str | None = None,
    trailing: Gtk.Widget | None = None,
    *,
    spacing: int = 12,
) -> tuple[Gtk.Box, Gtk.Box]:
    """Create a styled card container and return ``(card_box, content_box)``."""
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)
    card.add_css_class("legion-card")

    hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    hdr.set_valign(Gtk.Align.CENTER)

    tcol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
    tcol.set_hexpand(True)
    tcol.append(make_label(title, css_classes=("legion-section-title",)))
    if subtitle:
        tcol.append(make_label(subtitle, css_classes=("legion-caption",), wrap=True))
    hdr.append(tcol)

    if trailing is not None:
        hdr.append(trailing)

    card.append(hdr)
    return card, card


def _texture(surface: Any) -> Gdk.MemoryTexture:
    surface.flush()
    return Gdk.MemoryTexture.new(
        surface.get_width(), surface.get_height(),
        Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
        GLib.Bytes.new(bytes(surface.get_data())), surface.get_stride(),
    )


class ThermalMonitor(Gtk.Box):
    """Paired temperature and fan readout with a rolling minute of local history."""

    def __init__(self, title: str, *, gpu: bool = False) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("legion-card")
        accent = "legion-cyan-text" if gpu else "legion-crimson-text"
        self.rgb = GPU_COLOR if gpu else CPU_COLOR
        self.samples: deque[tuple[float, float | None]] = deque(maxlen=240)
        self.set_orientation(Gtk.Orientation.HORIZONTAL)
        self.set_spacing(14)
        gauge = Gtk.Overlay()
        self.dial = Gtk.Picture()
        self.dial.set_size_request(126, 126)
        gauge.set_child(self.dial)
        self.value = make_label("— °C", css_classes=("legion-temperature",), xalign=0.5)
        gauge.add_overlay(self.value)
        self.append(gauge)

        history = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7, hexpand=True)
        self.append(history)
        header = Gtk.Box(spacing=8)
        header.append(make_label(title, css_classes=("legion-section-title",), hexpand=True))
        self.fan = make_label("Fan — RPM", css_classes=("legion-mono-val", accent))
        header.append(self.fan)
        history.append(header)
        self.plot = Gtk.Picture()
        self.plot.set_size_request(-1, 70)
        self.plot.add_css_class("legion-plot")
        if hasattr(Gtk, "ContentFit"):
            self.plot.set_content_fit(Gtk.ContentFit.FILL)
        self.plot.set_tooltip_text("Last 60 seconds · 0–110 °C")
        self.plot.set_visible(cairo is not None)
        history.append(self.plot)
        footer = Gtk.Box(spacing=8)
        self.details = make_label("", css_classes=("legion-caption",), hexpand=True, wrap=True)
        footer.append(self.details)
        if cairo is not None:
            footer.append(make_label("60 s", css_classes=("legion-muted",)))
        history.append(footer)

    def update(self, temp: float | None, rpm: int | None, details: str) -> None:
        self.value.set_label(f"{temp:.1f} °C" if temp is not None else "— °C")
        self.fan.set_label(f"Fan  {rpm:,} RPM" if rpm is not None else "Fan — RPM")
        self.details.set_label(details)
        if cairo is None:
            return
        self._draw_dial(temp)
        now = time.monotonic()
        self.samples.append((now, temp))
        while self.samples[0][0] < now - 60:
            self.samples.popleft()
        width, height = max(320, self.plot.get_width()), 70
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, width, height)
        cr = cairo.Context(surface)
        cr.set_source_rgba(*self.rgb, 0.15)
        cr.set_line_width(1)
        for y in (4.5, 35.5, 66.5):
            cr.move_to(0, y)
            cr.line_to(width, y)
        cr.stroke()
        fill = cairo.LinearGradient(0, 0, 0, height)
        fill.add_color_stop_rgba(0, *self.rgb, 0.52)
        fill.add_color_stop_rgba(1, *self.rgb, 0.01)
        last = None
        for ts, sample in self.samples:
            if sample is None:
                last = None
                continue
            x = width - 4 - (now - ts) * (width - 8) / 60
            y = 66 - min(110, max(0, sample)) * 62 / 110
            if last is not None and ts - last[0] <= 3:
                _, px, py = last
                cr.move_to(px, py)
                cr.line_to(x, y)
                cr.line_to(x, height)
                cr.line_to(px, height)
                cr.set_source(fill)
                cr.fill()
                cr.move_to(px, py)
                cr.line_to(x, y)
                cr.set_source_rgb(*self.rgb)
                cr.set_line_width(2)
                cr.set_line_cap(cairo.LINE_CAP_ROUND)
                cr.stroke()
            last = ts, x, y
        if last is not None:
            cr.set_source_rgb(*self.rgb)
            cr.arc(x, y, 3, 0, math.tau)
            cr.fill()
        self.plot.set_paintable(_texture(surface))

    def _draw_dial(self, temp: float | None) -> None:
        """Render the same 0–110 °C scale as the trace at double resolution."""
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 252, 252)
        cr = cairo.Context(surface)
        cr.scale(2, 2)
        start = math.radians(135)
        sweep = math.radians(270)
        level = min(1, max(0, (temp or 0) / 110))
        cr.set_line_width(7)
        for i in range(48):
            angle = start + i * sweep / 48
            cr.set_source_rgba(*self.rgb, 1 if i < level * 48 else 0.16)
            cr.arc(63, 63, 56, angle, angle + sweep / 48 * 0.75)
            cr.stroke()
        cr.set_line_width(1.5)
        cr.set_source_rgba(*self.rgb, 0.6)
        cr.arc(63, 63, 48, start, start + level * sweep)
        cr.stroke()
        self.dial.set_paintable(_texture(surface))


class KpiCard(Gtk.Box):
    """Compact telemetry card with KPI value, meter bar, and subtext."""

    def __init__(self, label: str, accent: str = "cyan") -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("legion-kpi-card")
        self.set_hexpand(True)

        self.title_lbl = make_label(label, css_classes=("legion-caption",))
        self.value_lbl = make_label("--", css_classes=("legion-mono-kpi",))
        self.bar = Gtk.ProgressBar()
        self.bar.set_fraction(0.0)
        if accent == "crimson":
            self.bar.add_css_class("crimson")
        self.sub_lbl = make_label("--", css_classes=("legion-mono-small",), wrap=True)

        self.append(self.title_lbl)
        self.append(self.value_lbl)
        self.append(self.bar)
        self.append(self.sub_lbl)

    def update_values(self, value: str, subtext: str, fraction: float) -> None:
        self.value_lbl.set_label(value)
        self.sub_lbl.set_label(subtext)
        self.bar.set_fraction(max(0.0, min(1.0, fraction)))


class ToggleRow(Gtk.Box):
    """Settings row with title, description, and a guarded Gtk.Switch."""

    def __init__(
        self,
        title: str,
        description: str,
        on_toggle: Callable[[bool], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("legion-row")
        self._on_toggle = on_toggle
        self._syncing = False

        tcol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        tcol.set_hexpand(True)
        tcol.set_valign(Gtk.Align.CENTER)
        self.title_lbl = make_label(title, css_classes=("legion-row-title",))
        self.desc_lbl = make_label(description, css_classes=("legion-caption",), wrap=True)
        tcol.append(self.title_lbl)
        tcol.append(self.desc_lbl)

        self.switch = Gtk.Switch()
        self.switch.set_valign(Gtk.Align.CENTER)
        self.switch.connect("notify::active", self._handle_notify)

        self.append(tcol)
        self.append(self.switch)

    def _handle_notify(self, sw: Gtk.Switch, _pspec: object) -> None:
        if self._syncing:
            return
        self._on_toggle(bool(sw.get_active()))

    def set_state(self, active: bool | None, *, sensitive: bool = True, desc: str | None = None) -> None:
        self._syncing = True
        try:
            self.switch.set_active(bool(active))
            self.switch.set_sensitive(sensitive and active is not None)
            if desc is not None:
                self.desc_lbl.set_label(desc)
        finally:
            self._syncing = False


class SliderRow(Gtk.Box):
    """Settings row with title, mono value readout, Gtk.Scale, and range caption."""

    def __init__(
        self,
        title: str,
        min_val: float,
        max_val: float,
        step: float,
        unit: str,
        range_caption: str,
        on_commit: Callable[[int], None],
        *,
        accent: str = "cyan",
        prefix: str = "",
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("legion-row")
        self._unit = unit
        self._prefix = prefix
        self._on_commit = on_commit
        self._syncing = False
        self._debounce_id: int | None = None

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.title_lbl = make_label(title, css_classes=("legion-row-title",), hexpand=True)
        self.val_lbl = make_label("--", css_classes=("legion-mono-val",), xalign=1.0)
        top.append(self.title_lbl)
        top.append(self.val_lbl)

        self.adj = Gtk.Adjustment(
            value=min_val,
            lower=min_val,
            upper=max_val,
            step_increment=step,
            page_increment=step * 2,
        )
        self.scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.adj)
        self.scale.set_draw_value(False)
        self.scale.set_hexpand(True)
        if accent != "cyan":
            self.scale.add_css_class(f"legion-{accent}")
        self.scale.connect("value-changed", self._on_value_changed)

        self.caption_lbl = make_label(range_caption, css_classes=("legion-muted",), wrap=True)

        self.append(top)
        self.append(self.scale)
        self.append(self.caption_lbl)

    def _format_val(self, v: float) -> str:
        iv = int(round(v))
        return f"{self._prefix}{iv} {self._unit}".strip()

    def _on_value_changed(self, scale: Gtk.Scale) -> None:
        val = int(round(scale.get_value()))
        self.val_lbl.set_label(self._format_val(val))
        if self._syncing:
            return
        if self._debounce_id is not None:
            GLib.source_remove(self._debounce_id)
        self._debounce_id = GLib.timeout_add(180, self._fire_commit, val)

    def _fire_commit(self, val: int) -> bool:
        self._debounce_id = None
        if self.scale.is_sensitive() and self.adj.get_lower() <= val <= self.adj.get_upper():
            self._on_commit(val)
        return False

    def set_value(
        self,
        val: float | None,
        *,
        min_val: float | None = None,
        max_val: float | None = None,
        sensitive: bool = True,
        caption: str | None = None,
    ) -> None:
        self._syncing = True
        try:
            if min_val is not None:
                self.adj.set_lower(min_val)
            if max_val is not None:
                self.adj.set_upper(max_val)
            self.scale.set_sensitive(sensitive)
            if caption is not None:
                self.caption_lbl.set_label(caption)
            if val is not None:
                self.adj.set_value(val)
                self.val_lbl.set_label(self._format_val(val))
            else:
                self.val_lbl.set_label("n/a")
        finally:
            self._syncing = False


class SelectorRow(Gtk.Box):
    """Settings row with title, subtitle, and < value > stepper buttons."""

    def __init__(
        self,
        title: str,
        description: str,
        on_step: Callable[[int], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("legion-row")

        tcol = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        tcol.set_hexpand(True)
        tcol.set_valign(Gtk.Align.CENTER)
        self.title_lbl = make_label(title, css_classes=("legion-row-title",))
        self.desc_lbl = make_label(description, css_classes=("legion-caption",), wrap=True)
        tcol.append(self.title_lbl)
        tcol.append(self.desc_lbl)

        ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        ctrl.set_valign(Gtk.Align.CENTER)
        self.prev_btn = make_button("‹", lambda _b: on_step(-1), css_class="legion-step-btn")
        self.val_lbl = make_label("--", css_classes=("legion-mono-val",), xalign=0.5)
        self.val_lbl.set_size_request(94, -1)
        self.next_btn = make_button("›", lambda _b: on_step(+1), css_class="legion-step-btn")

        ctrl.append(self.prev_btn)
        ctrl.append(self.val_lbl)
        ctrl.append(self.next_btn)

        self.append(tcol)
        self.append(ctrl)

    def set_value(self, value: str, *, sensitive: bool = True, desc: str | None = None) -> None:
        self.val_lbl.set_label(value)
        self.prev_btn.set_sensitive(sensitive)
        self.next_btn.set_sensitive(sensitive)
        if desc is not None:
            self.desc_lbl.set_label(desc)


class FanSpeedControlRow(Gtk.Box):
    """Interactive fan channel row: −/+ 200 RPM steppers, slider, Auto & quick presets."""

    PRESETS = (2200, 3000, 3600, 4600, 5400)

    def __init__(
        self,
        title: str,
        on_set_rpm: Callable[[int], None],
        on_auto: Callable[[], None],
        *,
        accent: str = "cyan",
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.add_css_class("legion-row")
        self._on_set_rpm = on_set_rpm
        self._on_auto = on_auto
        self._syncing = False
        self._debounce_id: int | None = None
        self._min_rpm = 1800
        self._max_rpm = 5400
        self._current_target = 3000

        # Header: Channel title + Live RPM badge + Target RPM
        hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.title_lbl = make_label(title, css_classes=("legion-row-title",), hexpand=True)
        self.live_badge = make_badge("-- RPM", "neutral")
        self.target_lbl = make_label("Auto", css_classes=("legion-mono-val",), xalign=1.0)
        hdr.append(self.title_lbl)
        hdr.append(self.live_badge)
        hdr.append(self.target_lbl)

        # Slider
        self.adj = Gtk.Adjustment(
            value=3000,
            lower=1800,
            upper=5400,
            step_increment=200,
            page_increment=400,
        )
        self.scale = Gtk.Scale(orientation=Gtk.Orientation.HORIZONTAL, adjustment=self.adj)
        self.scale.set_draw_value(False)
        self.scale.set_hexpand(True)
        if accent != "cyan":
            self.scale.add_css_class(f"legion-{accent}")
        self.scale.connect("value-changed", self._on_scale_changed)

        # Interactive Controls Row: −/+ steppers | Auto | Quick RPM presets
        ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.dec_btn = make_button("−", lambda _b: self._nudge(-200), css_class="legion-step-btn")
        self.dec_btn.set_tooltip_text("Decrease target by 200 RPM")
        self.inc_btn = make_button("+", lambda _b: self._nudge(+200), css_class="legion-step-btn")
        self.inc_btn.set_tooltip_text("Increase target by 200 RPM")
        step_lbl = make_label("Step 200", css_classes=("legion-muted",))
        sep = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        self.auto_btn = make_button("Auto", lambda _b: self._on_auto(), css_class="legion-pill")
        ctrl.append(self.dec_btn)
        ctrl.append(step_lbl)
        ctrl.append(self.inc_btn)
        ctrl.append(sep)
        ctrl.append(self.auto_btn)

        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        ctrl.append(spacer)
        ctrl.append(make_label("Presets", css_classes=("legion-muted",)))

        self._preset_btns: dict[int, Gtk.Button] = {}
        for rpm in self.PRESETS:
            b = make_button(f"{rpm}", lambda _b, r=rpm: self._commit(r), css_class="legion-pill")
            b.set_tooltip_text(f"Set target speed to {rpm:,} RPM")
            self._preset_btns[rpm] = b
            ctrl.append(b)

        self.append(hdr)
        self.append(self.scale)
        self.append(ctrl)

    def _nudge(self, delta: int) -> None:
        nxt = max(self._min_rpm, min(self._max_rpm, self._current_target + delta))
        self._commit(nxt)

    def _commit(self, rpm: int) -> None:
        self._current_target = rpm
        self._on_set_rpm(rpm)

    def _on_scale_changed(self, scale: Gtk.Scale) -> None:
        val = int(round(scale.get_value() / 100.0) * 100)
        self.target_lbl.set_label(f"{val:,} RPM")
        if self._syncing:
            return
        if self._debounce_id is not None:
            GLib.source_remove(self._debounce_id)
        self._debounce_id = GLib.timeout_add(180, self._fire_scale, val)

    def _fire_scale(self, val: int) -> bool:
        self._debounce_id = None
        if self.scale.is_sensitive() and self.adj.get_lower() <= val <= self.adj.get_upper():
            self._commit(val)
        return False

    def update_channel(
        self,
        *,
        rpm: int | None,
        target_rpm: int | None,
        min_rpm: int | None,
        max_rpm: int | None,
        sensitive: bool = True,
    ) -> None:
        self._syncing = True
        try:
            self._min_rpm = min_rpm or 1800
            self._max_rpm = max_rpm or 5400
            self.adj.set_lower(self._min_rpm)
            self.adj.set_upper(self._max_rpm)

            live_txt = f"{rpm:,} RPM" if rpm is not None else "-- RPM"
            set_badge(self.live_badge, live_txt, "info" if rpm else "neutral")

            if target_rpm:
                self._current_target = target_rpm
                self.target_lbl.set_label(f"Target: {target_rpm:,} RPM")
                self.adj.set_value(target_rpm)
                self.auto_btn.remove_css_class("active")
            else:
                self._current_target = rpm or 3000
                self.target_lbl.set_label("Mode: Auto")
                self.adj.set_value(max(self._min_rpm, min(self._max_rpm, self._current_target)))
                self.auto_btn.add_css_class("active")

            for preset_rpm, btn in self._preset_btns.items():
                if target_rpm == preset_rpm:
                    btn.add_css_class("active")
                else:
                    btn.remove_css_class("active")
                btn.set_sensitive(sensitive)

            for w in (self.scale, self.dec_btn, self.inc_btn, self.auto_btn):
                w.set_sensitive(sensitive)
        finally:
            self._syncing = False


class FanCurveCanvas(Gtk.Box):
    """Interactive Cairo plot of piecewise-linear CPU (cyan) and GPU (crimson) fan curves.

    Supports clicking to select any CPU/GPU anchor point and dragging points directly
    across temperature (X) and RPM (Y) in both Gtk.DrawingArea and pycairo Gtk.Picture modes.
    """

    PAD_L = 44.0
    PAD_R = 18.0
    PAD_T = 22.0
    PAD_B = 26.0
    T_MIN = 35.0
    T_MAX = 100.0
    R_MIN = 1500.0
    R_MAX = 5600.0

    def __init__(
        self,
        *,
        on_curve_commit: Callable[[str, list[FanCurvePoint]], None] | None = None,
        on_selection_changed: Callable[[str, int], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_size_request(-1, 210)
        self.set_hexpand(True)
        self._on_curve_commit = on_curve_commit
        self._on_selection_changed = on_selection_changed

        self._cpu_points: list[FanCurvePoint] = []
        self._gpu_points: list[FanCurvePoint] = []
        self._cpu_temp: float | None = None
        self._gpu_temp: float | None = None

        self._active_channel: str = "both"  # "both" | "cpu" | "gpu"
        self._selected_channel: str = "cpu"
        self._selected_idx: int = 2
        self._hover_node: tuple[str, int] | None = None
        self._dragging: bool = False
        self._drag_moved: bool = False
        self._drag_start_xy: tuple[float, float] = (0.0, 0.0)
        self._editable: bool = True
        self._last_surf_size: tuple[int, int] = (520, 210)

        self._drawing_area: Gtk.DrawingArea | None = None
        self._picture: Gtk.Picture | None = None
        self._fallback_lbl: Gtk.Label | None = None

        if _HAS_GI_CAIRO:
            area = Gtk.DrawingArea()
            area.set_content_height(210)
            area.set_hexpand(True)
            area.set_draw_func(lambda _a, cr, w, h: self._on_area_draw(cr, w, h))
            self._drawing_area = area
            self.append(area)
            self._attach_controllers(area)
        elif _HAS_PYCAIRO and cairo is not None:
            pic = Gtk.Picture()
            pic.set_hexpand(True)
            pic.set_size_request(-1, 210)
            pic.set_can_shrink(True)
            if hasattr(pic, "set_content_fit") and hasattr(Gtk, "ContentFit"):
                pic.set_content_fit(Gtk.ContentFit.FILL)
            self._picture = pic
            pic.connect("map", self._on_plot_mapped)
            self.append(pic)
            self._attach_controllers(pic)
            self._render_surface_texture()
        else:
            lbl = make_label(
                "Fan curve preview ready (install python3-gi-cairo or python3-cairo for live plot).",
                css_classes=("legion-mono-small",),
                wrap=True,
                xalign=0.5,
            )
            lbl.set_valign(Gtk.Align.CENTER)
            lbl.set_vexpand(True)
            self._fallback_lbl = lbl
            self.append(lbl)

    @property
    def selected_channel(self) -> str:
        return self._selected_channel

    @property
    def selected_index(self) -> int:
        return self._selected_idx

    @property
    def active_channel(self) -> str:
        return self._active_channel

    def set_editable(self, editable: bool) -> None:
        self._editable = bool(editable)

    def set_active_channel(self, channel: str) -> None:
        if channel in ("both", "cpu", "gpu"):
            self._active_channel = channel
            if channel in ("cpu", "gpu") and self._selected_channel != channel:
                pts = self._points_for(channel)
                self._selected_channel = channel
                self._selected_idx = min(self._selected_idx, max(0, len(pts) - 1))
                if self._on_selection_changed:
                    self._on_selection_changed(self._selected_channel, self._selected_idx)
            self._redraw()

    def set_selection(self, channel: str, index: int) -> None:
        if channel not in ("cpu", "gpu"):
            return
        pts = self._points_for(channel)
        self._selected_channel = channel
        self._selected_idx = max(0, min(index, max(0, len(pts) - 1)))
        self._redraw()
        if self._on_selection_changed:
            self._on_selection_changed(self._selected_channel, self._selected_idx)

    def get_selected_point(self) -> FanCurvePoint | None:
        pts = self._points_for(self._selected_channel)
        if not pts:
            return None
        idx = max(0, min(self._selected_idx, len(pts) - 1))
        return pts[idx]

    def _points_for(self, channel: str) -> list[FanCurvePoint]:
        return self._cpu_points if channel == "cpu" else self._gpu_points

    def _interactive_widget(self) -> Gtk.Widget:
        if self._drawing_area is not None:
            return self._drawing_area
        if self._picture is not None:
            return self._picture
        return self

    def _attach_controllers(self, target: Gtk.Widget) -> None:
        drag = Gtk.GestureDrag()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        target.add_controller(drag)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", self._on_leave)
        target.add_controller(motion)

    def _widget_to_surface_xy(self, wx: float, wy: float) -> tuple[float, float, int, int]:
        sw, sh = self._last_surf_size
        target = self._interactive_widget()
        aw = float(target.get_width() or sw)
        ah = float(target.get_height() or sh)
        sx = wx * (sw / aw) if aw > 0 else wx
        sy = wy * (sh / ah) if ah > 0 else wy
        return sx, sy, sw, sh

    @classmethod
    def _point_to_xy(cls, temp_c: float, rpm: float, width: int, height: int) -> tuple[float, float]:
        plot_w = max(40.0, width - cls.PAD_L - cls.PAD_R)
        plot_h = max(40.0, height - cls.PAD_T - cls.PAD_B)
        tx_ratio = max(0.0, min(1.0, (temp_c - cls.T_MIN) / (cls.T_MAX - cls.T_MIN)))
        ry_ratio = max(0.0, min(1.0, (rpm - cls.R_MIN) / (cls.R_MAX - cls.R_MIN)))
        return cls.PAD_L + tx_ratio * plot_w, cls.PAD_T + plot_h - ry_ratio * plot_h

    @classmethod
    def _xy_to_point(cls, sx: float, sy: float, width: int, height: int) -> tuple[int, int]:
        plot_w = max(40.0, width - cls.PAD_L - cls.PAD_R)
        plot_h = max(40.0, height - cls.PAD_T - cls.PAD_B)
        tx_ratio = max(0.0, min(1.0, (sx - cls.PAD_L) / plot_w))
        ry_ratio = max(0.0, min(1.0, (cls.PAD_T + plot_h - sy) / plot_h))
        temp_c = int(round(cls.T_MIN + tx_ratio * (cls.T_MAX - cls.T_MIN)))
        raw_rpm = cls.R_MIN + ry_ratio * (cls.R_MAX - cls.R_MIN)
        rpm = max(1800, min(5400, int(round(raw_rpm / 50.0) * 50)))
        return temp_c, rpm

    def _hit_test(self, wx: float, wy: float, max_dist: float = 28.0) -> tuple[str, int] | None:
        sx, sy, sw, sh = self._widget_to_surface_xy(wx, wy)
        if self._active_channel == "cpu":
            channels = ["cpu"]
        elif self._active_channel == "gpu":
            channels = ["gpu"]
        else:
            other = "gpu" if self._selected_channel == "cpu" else "cpu"
            channels = [self._selected_channel, other]

        best: tuple[str, int] | None = None
        best_d2 = max_dist * max_dist
        for ch in channels:
            pts = self._points_for(ch)
            for idx, pt in enumerate(pts):
                px, py = self._point_to_xy(pt.temp_c, pt.rpm, sw, sh)
                d2 = (sx - px) ** 2 + (sy - py) ** 2
                # Slight preference (< 1.5 px) for first channel on overlapping nodes
                if d2 < best_d2 - (2.0 if best is not None and best[0] != ch else 0.0):
                    best_d2 = d2
                    best = (ch, idx)
        return best

    def _set_cursor_name(self, name: str | None) -> None:
        target = self._interactive_widget()
        try:
            target.set_cursor_from_name(name)
        except Exception:
            pass

    def _on_motion(self, _ctrl: Gtk.EventControllerMotion, x: float, y: float) -> None:
        if self._dragging:
            return
        hit = self._hit_test(x, y, max_dist=22.0)
        if hit != self._hover_node:
            self._hover_node = hit
            self._set_cursor_name("grab" if (hit and self._editable) else None)
            self._redraw()

    def _on_leave(self, _ctrl: Gtk.EventControllerMotion) -> None:
        if not self._dragging and self._hover_node is not None:
            self._hover_node = None
            self._set_cursor_name(None)
            self._redraw()

    def _on_drag_begin(self, _gesture: Gtk.GestureDrag, start_x: float, start_y: float) -> None:
        hit = self._hit_test(start_x, start_y, max_dist=32.0)
        if hit is None:
            self._dragging = False
            self._drag_moved = False
            return
        ch, idx = hit
        self._selected_channel = ch
        self._selected_idx = idx
        self._drag_start_xy = (start_x, start_y)
        self._dragging = self._editable
        self._drag_moved = False
        if self._editable:
            self._set_cursor_name("grabbing")
        self._redraw()
        if self._on_selection_changed:
            self._on_selection_changed(ch, idx)

    def _apply_drag_offset(self, offset_x: float, offset_y: float) -> bool:
        if not self._dragging or not self._editable:
            return False
        pts = self._points_for(self._selected_channel)
        if not pts or not (0 <= self._selected_idx < len(pts)):
            return False
        wx = self._drag_start_xy[0] + offset_x
        wy = self._drag_start_xy[1] + offset_y
        sx, sy, sw, sh = self._widget_to_surface_xy(wx, wy)
        raw_t, raw_rpm = self._xy_to_point(sx, sy, sw, sh)

        idx = self._selected_idx
        min_t = (pts[idx - 1].temp_c + 2) if idx > 0 else 35
        max_t = (pts[idx + 1].temp_c - 2) if idx < len(pts) - 1 else 100
        if min_t > max_t:
            clamped_t = pts[idx].temp_c
        else:
            clamped_t = max(min_t, min(max_t, raw_t))

        new_pt = FanCurvePoint(temp_c=clamped_t, rpm=raw_rpm)
        if new_pt.temp_c == pts[idx].temp_c and new_pt.rpm == pts[idx].rpm:
            return False
        pts[idx] = new_pt
        return True

    def _on_drag_update(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if not self._dragging or not self._editable:
            return
        if not self._drag_moved and abs(offset_x) < 2.0 and abs(offset_y) < 2.0:
            return
        self._drag_moved = True
        if self._apply_drag_offset(offset_x, offset_y):
            self._redraw()
            if self._on_selection_changed:
                self._on_selection_changed(self._selected_channel, self._selected_idx)

    def _on_drag_end(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if not self._dragging:
            return
        if self._drag_moved:
            self._apply_drag_offset(offset_x, offset_y)
        was_moved = self._drag_moved
        self._dragging = False
        self._drag_moved = False
        self._set_cursor_name("grab" if self._hover_node else None)
        self._redraw()
        if was_moved and self._on_curve_commit:
            pts = list(self._points_for(self._selected_channel))
            self._on_curve_commit(self._selected_channel, pts)

    def _on_area_draw(self, cr: Any, w: int, h: int) -> None:
        self._last_surf_size = (max(1, int(w)), max(1, int(h)))
        self._draw_to_cairo(cr, w, h)

    def _on_plot_mapped(self, picture: Gtk.Picture) -> None:
        # The editor can receive its first readings before it has an allocation.
        def redraw_when_allocated(widget: Gtk.Picture, _clock: Gdk.FrameClock) -> bool:
            if not widget.get_width():
                return GLib.SOURCE_CONTINUE
            self._render_surface_texture()
            return GLib.SOURCE_REMOVE

        picture.add_tick_callback(redraw_when_allocated)

    def _redraw(self) -> None:
        if self._drawing_area is not None:
            self._drawing_area.queue_draw()
        elif self._picture is not None:
            self._render_surface_texture()
        elif self._fallback_lbl is not None:
            self._update_fallback_text()

    def _render_surface_texture(self) -> None:
        if self._picture is None or cairo is None:
            return
        w = max(520, int(self._picture.get_width() or self.get_width() or 520))
        h = int(self._picture.get_height() or 210)
        if h < 160:
            h = 210
        self._last_surf_size = (w, h)
        surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
        cr = cairo.Context(surf)
        self._draw_to_cairo(cr, w, h)
        self._picture.set_paintable(_texture(surf))

    def _update_fallback_text(self) -> None:
        if self._fallback_lbl is None:
            return
        cpu_s = ", ".join(f"{p.temp_c}C:{p.rpm}" for p in self._cpu_points) or "none"
        gpu_s = ", ".join(f"{p.temp_c}C:{p.rpm}" for p in self._gpu_points) or "none"
        self._fallback_lbl.set_label(f"CPU Curve: {cpu_s}\nGPU Curve: {gpu_s}")

    def update_data(
        self,
        cpu_points: list[FanCurvePoint],
        gpu_points: list[FanCurvePoint],
        cpu_temp: float | None = None,
        gpu_temp: float | None = None,
    ) -> None:
        self._cpu_temp = cpu_temp
        self._gpu_temp = gpu_temp
        # Do not clobber user's in-progress drag from background telemetry poll
        if not self._dragging:
            self._cpu_points = [FanCurvePoint(p.temp_c, p.rpm) for p in cpu_points]
            self._gpu_points = [FanCurvePoint(p.temp_c, p.rpm) for p in gpu_points]
            pts = self._points_for(self._selected_channel)
            if pts:
                self._selected_idx = max(0, min(self._selected_idx, len(pts) - 1))
        self._redraw()

    def _draw_to_cairo(self, cr: Any, width: int, height: int) -> None:
        pad_l, pad_r, pad_t, pad_b = self.PAD_L, self.PAD_R, self.PAD_T, self.PAD_B
        plot_w = max(40.0, width - pad_l - pad_r)
        plot_h = max(40.0, height - pad_t - pad_b)

        def tx(temp_c: float) -> float:
            return self._point_to_xy(temp_c, self.R_MIN, width, height)[0]

        def ry(rpm: float) -> float:
            return self._point_to_xy(self.T_MIN, rpm, width, height)[1]

        # Background
        cr.set_source_rgb(13 / 255, 17 / 255, 24 / 255)
        cr.rectangle(0, 0, width, height)
        cr.fill()

        # Horizontal gridlines & RPM labels
        cr.set_font_size(10)
        for rpm_tick in (1800, 3000, 4200, 5400):
            y = ry(rpm_tick)
            cr.set_source_rgba(38 / 255, 48 / 255, 64 / 255, 0.9)
            cr.set_line_width(1.0)
            cr.move_to(pad_l, y)
            cr.line_to(pad_l + plot_w, y)
            cr.stroke()
            cr.set_source_rgb(100 / 255, 116 / 255, 139 / 255)
            cr.move_to(4, y + 3)
            cr.show_text(f"{rpm_tick}")

        # X-axis temp labels
        for temp_tick in (40, 55, 70, 85, 95):
            x = tx(temp_tick)
            cr.set_source_rgba(38 / 255, 48 / 255, 64 / 255, 0.5)
            cr.move_to(x, pad_t)
            cr.line_to(x, pad_t + plot_h)
            cr.stroke()
            cr.set_source_rgb(100 / 255, 116 / 255, 139 / 255)
            cr.move_to(x - 10, height - 6)
            cr.show_text(f"{temp_tick}°C")

        def draw_series(ch: str, pts: list[FanCurvePoint], rgb: tuple[float, float, float]) -> None:
            if not pts:
                return
            dimmed = self._active_channel not in ("both", ch)
            alpha_scale = 0.35 if dimmed else 1.0

            # Translucent area fill underneath curve
            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.12 * alpha_scale)
            base_y = pad_t + plot_h
            for idx, pt in enumerate(pts):
                px, py = tx(pt.temp_c), ry(pt.rpm)
                if idx == 0:
                    cr.move_to(px, base_y)
                    cr.line_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.line_to(tx(pts[-1].temp_c), base_y)
            cr.close_path()
            cr.fill()

            cr.set_source_rgba(rgb[0], rgb[1], rgb[2], alpha_scale)
            cr.set_line_width(2.4 if not dimmed else 1.5)
            for idx, pt in enumerate(pts):
                px, py = tx(pt.temp_c), ry(pt.rpm)
                if idx == 0:
                    cr.move_to(px, py)
                else:
                    cr.line_to(px, py)
            cr.stroke()

            for idx, pt in enumerate(pts):
                px, py = tx(pt.temp_c), ry(pt.rpm)
                is_sel = (self._selected_channel == ch and self._selected_idx == idx)
                is_hov = (self._hover_node == (ch, idx))

                if is_sel or is_hov:
                    cr.set_source_rgba(rgb[0], rgb[1], rgb[2], 0.28 if is_sel else 0.18)
                    cr.arc(px, py, 9.5 if is_sel else 8.0, 0, 6.2831853)
                    cr.fill()

                radius = 5.6 if is_sel else (5.0 if is_hov else 4.4)
                cr.set_source_rgba(rgb[0], rgb[1], rgb[2], alpha_scale)
                cr.arc(px, py, radius, 0, 6.2831853)
                cr.fill()

                if is_sel:
                    cr.set_source_rgb(248 / 255, 250 / 255, 252 / 255)
                    cr.set_line_width(1.8)
                else:
                    cr.set_source_rgb(11 / 255, 14 / 255, 19 / 255)
                    cr.set_line_width(1.5)
                cr.arc(px, py, radius, 0, 6.2831853)
                cr.stroke()

        # Draw unselected channel first so selected channel's handles sit cleanly on top
        if self._selected_channel == "gpu":
            draw_series("cpu", self._cpu_points, CPU_COLOR)
            draw_series("gpu", self._gpu_points, GPU_COLOR)
        else:
            draw_series("gpu", self._gpu_points, GPU_COLOR)
            draw_series("cpu", self._cpu_points, CPU_COLOR)

        # Live temperature vertical crosshairs & top labels
        if self._cpu_temp is not None:
            cx = tx(self._cpu_temp)
            cr.set_source_rgba(*CPU_COLOR, 0.70)
            cr.set_line_width(1.2)
            cr.set_dash([4.0, 3.0])
            cr.move_to(cx, pad_t)
            cr.line_to(cx, pad_t + plot_h)
            cr.stroke()
            cr.set_dash([])
            cr.move_to(min(pad_l + plot_w - 52, cx + 4), pad_t + 12)
            cr.show_text(f"CPU {self._cpu_temp:.0f}°C")
        if self._gpu_temp is not None:
            gx = tx(self._gpu_temp)
            cr.set_source_rgba(*GPU_COLOR, 0.75)
            cr.set_line_width(1.2)
            cr.set_dash([4.0, 3.0])
            cr.move_to(gx, pad_t)
            cr.line_to(gx, pad_t + plot_h)
            cr.stroke()
            cr.set_dash([])
            cr.move_to(min(pad_l + plot_w - 52, gx + 4), pad_t + 24)
            cr.show_text(f"GPU {self._gpu_temp:.0f}°C")

        # Top header strip: Legend (left) + Selected point readout (right)
        cr.set_font_size(10)
        cr.set_source_rgb(*CPU_COLOR)
        cr.arc(pad_l + 6, 10, 3.5, 0, 6.2831853)
        cr.fill()
        cr.set_source_rgb(148 / 255, 163 / 255, 184 / 255)
        cr.move_to(pad_l + 14, 13)
        cr.show_text("CPU")

        cr.set_source_rgb(*GPU_COLOR)
        cr.arc(pad_l + 48, 10, 3.5, 0, 6.2831853)
        cr.fill()
        cr.set_source_rgb(148 / 255, 163 / 255, 184 / 255)
        cr.move_to(pad_l + 56, 13)
        cr.show_text("GPU  •  Click or drag any dot")

        sel_pt = self.get_selected_point()
        if sel_pt is not None:
            ch_lbl = self._selected_channel.upper()
            info_txt = f"{ch_lbl} P{self._selected_idx + 1}: {sel_pt.temp_c}°C  /  {sel_pt.rpm:,} RPM"
            if self._selected_channel == "cpu":
                cr.set_source_rgb(*CPU_COLOR)
            else:
                cr.set_source_rgb(*GPU_COLOR)
            ext = cr.text_extents(info_txt)
            cr.move_to(max(pad_l + 190, width - pad_r - ext.width), 13)
            cr.show_text(info_txt)
