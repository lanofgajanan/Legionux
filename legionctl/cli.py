"""Rich CLI interface for LegionCtl."""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Callable

import click
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
)

from legionctl import __version__
from legionctl.cli_render import (
    fmt_bool,
    render_nvidia_branches,
    render_nvidia_history,
    render_nvidia_job,
    render_nvidia_processes,
    render_nvidia_status,
    render_status,
)
from legionctl.client import LegionClient
from legionctl.config import DEFAULT_SOCKET_PATH
from legionctl.errors import (
    HardwarePermissionError,
    HardwarePolicyError,
    HardwareUnsupportedError,
)
from legionctl.installer import INSTALL_ROOT, check_install, run_install, wait_for_daemon

console = Console()


def _parse_bool(val: str) -> bool:
    v = val.strip().lower()
    if v in ("1", "on", "true", "yes", "enable", "enabled"):
        return True
    if v in ("0", "off", "false", "no", "disable", "disabled"):
        return False
    raise click.BadParameter(f"Expected on/off, got '{val}'")


def _parse_curve_points(spec: str) -> list[dict[str, int]]:
    points: list[dict[str, int]] = []
    for raw_pair in spec.split(","):
        item = raw_pair.strip()
        if not item:
            continue
        if ":" not in item:
            raise click.BadParameter(f"Expected TEMP:RPM pair, got '{item}'")
        temp_s, rpm_s = item.split(":", 1)
        try:
            points.append({"temp_c": int(temp_s.strip()), "rpm": int(rpm_s.strip())})
        except ValueError as exc:
            raise click.BadParameter(f"Invalid TEMP:RPM integers in '{item}'") from exc
    if not points:
        raise click.BadParameter("Curve specification cannot be empty")
    return points


def _run_action(fn: Callable[[], None]) -> None:
    try:
        fn()
    except HardwarePermissionError as exc:
        console.print(f"[bold red]Permission Error:[/] {exc}")
        console.print("[dim]Tip: Install the background service once with scripts/install-system.sh so sudo isn't needed.[/]")
        sys.exit(2)
    except HardwarePolicyError as exc:
        console.print(f"[bold yellow]Power Policy (Battery):[/] {exc}")
        sys.exit(3)
    except HardwareUnsupportedError as exc:
        console.print(f"[bold yellow]Unsupported / Module Not Loaded:[/] {exc}")
        sys.exit(3)
    except Exception as exc:
        console.print(f"[bold red]Error:[/] {exc}")
        sys.exit(1)


def _ensure_installed_interactive(no_update: bool, reexec_args: list[str]) -> None:
    if no_update or os.environ.get("LEGIONCTL_NO_UPDATE") == "1":
        return
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return

    chk = check_install()
    if not chk.needed:
        return
    if chk.source_dir is None:
        console.print("[yellow]LegionCtl source directory not found; skipping auto-update.[/]")
        return

    console.print(
        f"[cyan]LegionCtl:[/] Updating system service & kernel module ({'; '.join(chk.reasons)})..."
    )
    rc = run_install(chk.source_dir, quiet=True)
    if rc == 0:
        wait_for_daemon(timeout_s=8.0)
        installed_bin = INSTALL_ROOT / "bin" / "legionctl"
        if installed_bin.exists():
            os.execv(
                sys.executable,
                [sys.executable, str(installed_bin), "--no-update", *reexec_args],
            )
    else:
        console.print(
            f"[yellow]Update skipped or incomplete (exit {rc}); continuing in current mode.[/]"
        )


@click.group(invoke_without_command=True)
@click.version_option(__version__, prog_name="legionctl")
@click.option(
    "--no-update",
    is_flag=True,
    help="Skip automatic install/update check before launching TUI.",
)
@click.pass_context
def main(ctx: click.Context, no_update: bool) -> None:
    """Lenovo Legion hardware control suite for Ubuntu (fans, power, GPU, HDR)."""
    ctx.ensure_object(dict)["no_update"] = no_update
    if ctx.invoked_subcommand is None:
        if sys.stdin.isatty() and sys.stdout.isatty():
            _ensure_installed_interactive(no_update, reexec_args=[])
            from legionctl.tui import run_tui

            run_tui()
        else:
            click.echo(ctx.get_help())


@main.command()
@click.option("--json", "as_json", is_flag=True, help="Output complete telemetry as JSON.")
def status(as_json: bool) -> None:
    """Show live hardware telemetry and current settings."""
    client = LegionClient()
    snap = client.get_snapshot()
    daemon_ok = snap.daemon_running or client.daemon_available()
    if as_json:
        data = snap.to_dict()
        data["daemon_connected"] = daemon_ok
        click.echo(json.dumps(data, indent=2))
        return

    render_status(console, snap, daemon_ok)


# --- Thermal Mode ---
@main.command()
@click.argument("target", required=False)
def mode(target: str | None) -> None:
    """Get or set thermal mode (quiet | balanced | performance | extreme | custom)."""
    client = LegionClient()
    if target is None:
        m, raw, choices = client.get_thermal_mode()
        console.print(f"Current mode: [bold magenta]{m}[/] ({raw}) — available: {', '.join(choices)}")
        return
    _run_action(lambda: console.print(f"[green]Thermal mode set to:[/] [bold]{client.set_thermal_mode(target)}[/]"))


# --- Fan Group ---
@main.group()
def fan() -> None:
    """Control fan speeds, fan table steps, full-speed mode, and custom fan curves."""


@fan.command("status")
def fan_status() -> None:
    client = LegionClient()
    pf = client.get_fan_status()
    for f in pf.fans:
        tgt = "Auto" if not f.target_rpm else f"{f.target_rpm} RPM"
        console.print(f"{f.label}: [bold]{f.rpm} RPM[/] (target: {tgt}, range {f.min_rpm}..{f.max_rpm})")
    console.print(f"Full Speed: {fmt_bool(pf.fan_full_speed)}")


@fan.command("auto")
def fan_auto() -> None:
    """Return all fans to automatic firmware control."""
    client = LegionClient()
    _run_action(lambda: (client.set_fans_auto(), console.print("[green]Fans returned to Auto mode.[/]")))


@fan.command("set")
@click.argument("rpm", required=False, type=int)
@click.option("--cpu", "cpu_rpm", type=int, default=None, help="CPU fan target RPM (1800..5400, 0=auto).")
@click.option("--gpu", "gpu_rpm", type=int, default=None, help="GPU fan target RPM (1800..5400, 0=auto).")
def fan_set(rpm: int | None, cpu_rpm: int | None, gpu_rpm: int | None) -> None:
    """Set manual target RPM for both fans or individually (--cpu / --gpu)."""
    client = LegionClient()
    if rpm is None and cpu_rpm is None and gpu_rpm is None:
        raise click.UsageError("Provide RPM or --cpu / --gpu")

    def _do() -> None:
        if rpm is not None:
            client.set_fan_target(1, rpm)
            client.set_fan_target(2, rpm)
            console.print(f"[green]Set CPU & GPU fan target to {rpm} RPM (Custom mode).[/]")
        else:
            if cpu_rpm is not None:
                client.set_fan_target(1, cpu_rpm)
                console.print(f"[green]Set CPU fan target to {cpu_rpm} RPM.[/]")
            if gpu_rpm is not None:
                client.set_fan_target(2, gpu_rpm)
                console.print(f"[green]Set GPU fan target to {gpu_rpm} RPM.[/]")

    _run_action(_do)


@fan.command("table")
@click.argument("steps", nargs=-1, required=True)
def fan_table(steps: tuple[str, ...]) -> None:
    """Set raw 10-step EC fan table ('auto' or 10 integers in 1..10)."""
    client = LegionClient()

    def _do() -> None:
        if len(steps) == 1 and steps[0].strip().lower() in ("auto", "reset", "0"):
            client.set_fan_table(None, auto=True)
            console.print("[green]Fan table reset to Auto.[/]")
            return
        if len(steps) != 10:
            raise click.UsageError("Provide 'auto' or exactly 10 step integers (1..10).")
        parsed = [int(s) for s in steps]
        applied = client.set_fan_table(parsed, auto=False)
        console.print(f"[green]Fan table steps set to:[/] {applied}")

    _run_action(_do)


@fan.command("fullspeed")
@click.argument("state")
def fan_fullspeed(state: str) -> None:
    """Toggle hardware Fan Full Speed / Max Cooling (on | off)."""
    en = _parse_bool(state)
    client = LegionClient()
    _run_action(lambda: (client.set_fan_full_speed(en), console.print(f"[green]Fan Full Speed set to {'ON' if en else 'OFF'}.[/]")))


@fan.command("curve")
@click.argument("action", type=click.Choice(["show", "enable", "disable", "set"]))
@click.option("--cpu", "cpu_spec", default=None, help="Comma-separated CPU points, e.g. '45:1800,65:3000,85:4800'.")
@click.option("--gpu", "gpu_spec", default=None, help="Comma-separated GPU points, e.g. '45:1800,65:3200,80:4900'.")
@click.option("--hysteresis", type=int, default=None, help="Down-ramp temperature hysteresis in °C.")
def fan_curve(action: str, cpu_spec: str | None, gpu_spec: str | None, hysteresis: int | None) -> None:
    """Show, enable, disable, or edit the daemon custom fan curve."""
    client = LegionClient()
    if action == "show":
        snap = client.get_snapshot(include_display=False)
        fc = snap.fan_curve
        console.print(f"Custom Fan Curve: {fmt_bool(fc.enabled)} (hysteresis {fc.hysteresis_c}°C)")
        console.print("  CPU:", ", ".join(f"{p.temp_c}°C->{p.rpm}" for p in fc.cpu_points))
        console.print("  GPU:", ", ".join(f"{p.temp_c}°C->{p.rpm}" for p in fc.gpu_points))
        return

    cpu_points = _parse_curve_points(cpu_spec) if cpu_spec is not None else None
    gpu_points = _parse_curve_points(gpu_spec) if gpu_spec is not None else None
    if action == "set" and cpu_points is None and gpu_points is None and hysteresis is None:
        raise click.UsageError("Specify --cpu, --gpu, and/or --hysteresis with 'fan curve set'.")

    en = True if action == "enable" else (False if action == "disable" else None)

    def _do() -> None:
        res = client.update_fan_curve(
            enabled=en,
            cpu_points=cpu_points,
            gpu_points=gpu_points,
            hysteresis_c=hysteresis,
        )
        state = "enabled" if res.get("enabled") else "disabled"
        console.print(f"[green]Custom fan curve updated ({state}, hysteresis {res.get('hysteresis_c')}°C).[/]")

    _run_action(_do)


# --- CPU Group ---
@main.group()
def cpu() -> None:
    """Control CPU power limits (PL1/PL2/PL3) and thermal limits."""


@cpu.command("pl")
@click.option("--pl1", type=int, default=None, help="Sustained power limit SPL (W).")
@click.option("--pl2", type=int, default=None, help="Slow package power tracking SPPT (W).")
@click.option("--pl3", type=int, default=None, help="Fast package power tracking FPPT (W).")
@click.option("--temp-limit", type=int, default=None, help="CPU temperature limit (°C, requires legion_wmi_ext).")
@click.option("--apu-sppt", type=int, default=None, help="APU sPPT power limit (W, requires legion_wmi_ext).")
@click.option("--cross-load", type=int, default=None, help="CPU cross-load power limit (W, requires legion_wmi_ext).")
def cpu_pl(
    pl1: int | None,
    pl2: int | None,
    pl3: int | None,
    temp_limit: int | None,
    apu_sppt: int | None,
    cross_load: int | None,
) -> None:
    """Set CPU PL1/PL2/PL3 wattage and WMI extended thermal/power limits."""
    client = LegionClient()

    def _do() -> None:
        if pl1 is not None:
            w = client.set_cpu_pl("pl1", pl1)
            console.print(f"[green]CPU PL1 (SPL) set to {w}W[/]")
        if pl2 is not None:
            w = client.set_cpu_pl("pl2", pl2)
            console.print(f"[green]CPU PL2 (SPPT) set to {w}W[/]")
        if pl3 is not None:
            w = client.set_cpu_pl("pl3", pl3)
            console.print(f"[green]CPU PL3 (FPPT) set to {w}W[/]")
        if temp_limit is not None:
            client.set_cpu_ext("cpu_temp_limit", temp_limit)
            console.print(f"[green]CPU Temp Limit set to {temp_limit}°C[/]")
        if apu_sppt is not None:
            client.set_cpu_ext("apu_sppt_limit", apu_sppt)
            console.print(f"[green]APU sPPT Limit set to {apu_sppt}W[/]")
        if cross_load is not None:
            client.set_cpu_ext("cpu_cross_load", cross_load)
            console.print(f"[green]CPU Cross-Load Limit set to {cross_load}W[/]")
        if all(x is None for x in (pl1, pl2, pl3, temp_limit, apu_sppt, cross_load)):
            for k, v in client.get_cpu_limits().items():
                console.print(f"{k}: [bold]{v.current_w}W[/] (default {v.default_w}W, {v.min_w}..{v.max_w}W)")

    _run_action(_do)


# --- GPU Group ---
@main.group()
def gpu() -> None:
    """Control NVIDIA RTX GPU power limit, Wayland-native OC, and Lenovo MUX mode."""


@gpu.command("power")
@click.argument("watts", type=int)
def gpu_power(watts: int) -> None:
    """Set NVIDIA GPU power limit in watts (5..115W)."""
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]GPU power limit set to {client.set_gpu_power(watts)}W[/]"))


@gpu.command("oc")
@click.option("--core", type=int, default=None, help="Core clock offset in MHz (0..200).")
@click.option("--mem", type=int, default=None, help="Memory clock offset in MHz (0..400).")
def gpu_oc(core: int | None, mem: int | None) -> None:
    """Apply GPU Core / Memory clock offsets via NVML (works on Wayland)."""
    if core is None and mem is None:
        raise click.UsageError("Specify --core and/or --mem")
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]Applied GPU OC:[/] {client.set_gpu_oc(core, mem)}"))


@gpu.command("oc-reset")
def gpu_oc_reset() -> None:
    """Reset GPU Core & Memory offsets back to 0 MHz."""
    client = LegionClient()
    _run_action(lambda: (client.reset_gpu_oc(), console.print("[green]GPU OC reset to 0 MHz.[/]")))


@gpu.command("mode")
@click.argument("working_mode", type=click.Choice(["hybrid", "dgpu", "igpu", "auto"]))
def gpu_mode(working_mode: str) -> None:
    """Switch Lenovo MUX / GPU working mode (hybrid | dgpu | igpu | auto)."""
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]GPU working mode:[/] {client.set_gpu_mode(working_mode)}"))


@gpu.command("wmi")
@click.argument("setting", type=click.Choice(["ctgp", "boost", "temp", "gpu_to_cpu"]))
@click.argument("value", type=int)
def gpu_wmi(setting: str, value: int) -> None:
    """Set Lenovo WMI GPU tuning value (ctgp, boost, temp, gpu_to_cpu)."""
    client = LegionClient()
    _run_action(lambda: (client.set_gpu_wmi(setting, value), console.print(f"[green]GPU WMI {setting} set to {value}.[/]")))


# --- Display & HDR Group ---
@main.group()
def display() -> None:
    """Control GNOME Wayland HDR (BT2100), refresh rate, VRR, and Panel Overdrive."""


@display.command("hdr")
@click.argument("state", type=click.Choice(["on", "off", "toggle"]))
@click.option("--connector", default=None, help="Monitor connector (default: built-in eDP).")
def display_hdr(state: str, connector: str | None) -> None:
    """Enable, disable, or toggle BT2100 HDR on GNOME Wayland (no root needed!)."""
    client = LegionClient()

    def _do() -> None:
        if state == "toggle":
            d = client.toggle_hdr(connector=connector)
        else:
            d = client.set_hdr(state == "on", connector=connector)
        console.print(f"[green]{d.connector} HDR is now {'ON (BT2100)' if d.hdr_enabled else 'OFF (SDR)'}.[/]")

    _run_action(_do)


@display.command("hz")
@click.argument("rate", type=float)
@click.option("--connector", default=None, help="Monitor connector (default: built-in eDP).")
def display_hz(rate: float, connector: str | None) -> None:
    """Switch display refresh rate (e.g. 60 or 165)."""
    client = LegionClient()
    _run_action(lambda: (
        (d := client.set_refresh_rate(rate, connector=connector)),
        console.print(f"[green]{d.connector} refresh rate set to {d.refresh_hz:g} Hz.[/]"),
    ))


@display.command("vrr")
@click.argument("state", type=click.Choice(["on", "off"]))
@click.option("--connector", default=None, help="Monitor connector (default: built-in eDP).")
def display_vrr(state: str, connector: str | None) -> None:
    """Toggle Variable Refresh Rate (FreeSync / VRR)."""
    client = LegionClient()
    _run_action(lambda: (
        (d := client.set_vrr(state == "on", connector=connector)),
        console.print(f"[green]{d.connector} VRR is now {'ON' if d.vrr_enabled else 'OFF'}.[/]"),
    ))


@display.command("overdrive")
@click.argument("state")
def display_overdrive(state: str) -> None:
    """Toggle hardware Panel Overdrive (on | off)."""
    en = _parse_bool(state)
    client = LegionClient()
    _run_action(lambda: (client.set_overdrive(en), console.print(f"[green]Panel Overdrive set to {'ON' if en else 'OFF'}.[/]")))


# --- Battery & System ---
@main.command()
@click.argument("charge_mode", type=click.Choice(["normal", "conservation", "rapid"]))
def battery(charge_mode: str) -> None:
    """Set battery charge mode (normal | conservation [80%] | rapid)."""
    client = LegionClient()
    _run_action(lambda: console.print(f"[green]Battery charge mode set to:[/] [bold]{client.set_battery_mode(charge_mode)}[/]"))


@main.group("system")
def system_grp() -> None:
    """Toggle EC/WMI hardware switches (USB always-on, Fn-Lock, Camera, KBD backlight, Locks)."""


@system_grp.command("usb")
@click.argument("state")
def sys_usb(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_vpc_toggle("usb_charging", en), console.print(f"[green]Always-On USB: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("fnlock")
@click.argument("state")
def sys_fnlock(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_vpc_toggle("fn_lock", en), console.print(f"[green]Fn-Lock: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("camera")
@click.argument("state")
def sys_camera(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_vpc_toggle("camera_power", en), console.print(f"[green]Camera Power: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("kbd")
@click.argument("level", type=int)
def sys_kbd(level: int) -> None:
    """Set white keyboard backlight level (0=Off, 1=Low, 2=High)."""
    _run_action(lambda: console.print(f"[green]Keyboard backlight set to level {LegionClient().set_kbd_backlight(level)}.[/]"))


@system_grp.command("winkey")
@click.argument("state")
def sys_winkey(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_ext_toggle("win_key_lock", en), console.print(f"[green]Win-Key Lock: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("touchpad")
@click.argument("state")
def sys_touchpad(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_ext_toggle("touchpad_lock", en), console.print(f"[green]Touchpad Lock: {'ON' if en else 'OFF'}[/]")))


@system_grp.command("flip-to-start")
@click.argument("state")
def sys_flip_to_start(state: str) -> None:
    en = _parse_bool(state)
    _run_action(lambda: (LegionClient().set_ext_toggle("flip_to_start", en), console.print(f"[green]Flip-to-Start: {'ON' if en else 'OFF'}[/]")))


# --- NVIDIA Driver Group (Ubuntu Official Repos, Rollback, Settings & Safe Mode) ---
@main.group("nvidia")
def nvidia_grp() -> None:
    """Manage Ubuntu NVIDIA drivers, updates, rollback, settings, and Safe Driver Mode."""


@nvidia_grp.command("status")
@click.option("--json", "as_json", is_flag=True, help="Output NVIDIA driver status as JSON.")
def nv_status(as_json: bool) -> None:
    """Show NVIDIA driver branch, Safe Mode, and runtime/kernel module parameters."""
    st = LegionClient().get_nvidia_status()
    if as_json:
        click.echo(json.dumps(st.to_dict(), indent=2))
        return
    render_nvidia_status(console, st)


@nvidia_grp.command("list")
@click.option("--include-server", is_flag=True, help="Include -server branches.")
@click.option("--all", "show_all", is_flag=True, help="Include incompatible proprietary branches.")
def nv_list(include_server: bool, show_all: bool) -> None:
    """List available NVIDIA driver branches in Ubuntu's official repositories."""
    branches = LegionClient().list_nvidia_branches(
        include_server=include_server,
        include_incompatible=show_all,
    )
    render_nvidia_branches(console, branches)


@nvidia_grp.command("processes")
def nv_processes() -> None:
    """List processes currently using the NVIDIA GPU."""
    render_nvidia_processes(console, LegionClient().get_nvidia_processes())


@nvidia_grp.command("history")
def nv_history() -> None:
    """Show saved NVIDIA driver rollback snapshots."""
    render_nvidia_history(console, LegionClient().get_nvidia_history())


def _run_nvidia_job_with_progress(
    client: LegionClient,
    action: str,
    params: dict[str, Any],
    title: str,
    *,
    verbose: bool = False,
) -> dict[str, Any]:
    with Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(bar_width=28),
        TaskProgressColumn(),
        TextColumn("[dim]{task.fields[detail]}"),
        TimeElapsedColumn(),
        console=console,
        transient=False,
    ) as progress:
        task_id = progress.add_task(title, total=100.0, detail="starting...")

        def _on_prog(st: dict[str, Any]) -> None:
            pct = float(st.get("percent") or 0.0)
            phase = str(st.get("phase") or "working")
            drv_from = st.get("installed_driver") or "none"
            drv_to = st.get("target_driver") or ""
            hdr = f"{title} ({drv_from} -> {drv_to})" if drv_to else title
            dl = st.get("download_text") or ""
            cur = st.get("current_item") or ""
            parts = [phase]
            if dl:
                parts.append(dl)
            elif cur:
                parts.append(str(cur)[:48])
            progress.update(
                task_id,
                completed=max(0.0, min(100.0, pct)),
                description=hdr,
                detail=" | ".join(parts),
            )

        def _on_line(line: str) -> None:
            if verbose:
                progress.console.print(f"  [dim]{line}[/]")

        return client.run_nvidia_job(
            action,
            params,
            on_line=_on_line if verbose else None,
            on_progress=_on_prog,
        )


@nvidia_grp.command("job")
@click.option("--watch", is_flag=True, help="Live-watch a running NVIDIA job with a progress bar until finished.")
@click.option("--json", "as_json", is_flag=True, help="Output raw job progress JSON.")
def nv_job(watch: bool, as_json: bool) -> None:
    """Show the currently running or most recent NVIDIA driver job and progress."""
    client = LegionClient()
    st = client.get_nvidia_job_status()
    if as_json and not watch:
        click.echo(json.dumps(st, indent=2))
        return
    if not watch or st.get("state") != "running":
        if as_json:
            click.echo(json.dumps(st, indent=2))
        else:
            render_nvidia_job(console, st)
        return

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(bar_width=28),
        TaskProgressColumn(),
        TextColumn("[dim]{task.fields[detail]}"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task_id = progress.add_task(f"NVIDIA {st.get('action')}", total=100.0, detail="watching...")
        while True:
            st = client.get_nvidia_job_status(job_id=st.get("job_id"), since=0)
            pct = float(st.get("percent") or 0.0)
            phase = str(st.get("phase") or "working")
            drv_from = st.get("installed_driver") or "none"
            drv_to = st.get("target_driver") or ""
            desc = f"NVIDIA {st.get('action')} ({drv_from} -> {drv_to})" if drv_to else f"NVIDIA {st.get('action')}"
            dl = st.get("download_text") or ""
            cur = str(st.get("current_item") or "")
            detail = " | ".join(x for x in (phase, dl or cur[:48]) if x)
            progress.update(task_id, completed=max(0.0, min(100.0, pct)), description=desc, detail=detail)
            if st.get("state") != "running":
                break
            time.sleep(0.25)

    if as_json:
        click.echo(json.dumps(st, indent=2))
    else:
        render_nvidia_job(console, st)


@nvidia_grp.command("update")
@click.option("--latest", is_flag=True, help="Upgrade to the newest compatible Ubuntu -open branch.")
@click.option("--hold", "hold_after", is_flag=True, help="Pin driver packages via apt-mark hold after update.")
@click.option("--force", is_flag=True, help="Run APT update check even if an installed update is awaiting reboot.")
@click.option("--verbose", is_flag=True, help="Stream raw APT/dpkg log lines alongside the progress bar.")
def nv_update(latest: bool, hold_after: bool, force: bool, verbose: bool) -> None:
    """Update NVIDIA driver from Ubuntu's official repositories (with pre-change snapshot)."""
    client = LegionClient()

    def _do() -> None:
        if not force and not latest:
            st = client.get_nvidia_status(fast=True)
            if st.reboot_required and not st.update_available:
                console.print(
                    f"[bold yellow]NVIDIA driver update ({st.installed_package} {st.installed_version}) "
                    f"is already installed and needs a system reboot.[/] Please reboot Ubuntu to activate it "
                    f"(or pass --force to re-check APT)."
                )
                return

        res = _run_nvidia_job_with_progress(
            client,
            "update",
            {"latest": latest, "hold": hold_after},
            "Updating NVIDIA driver",
            verbose=verbose,
        )
        out = res.get("result") or {}
        if out.get("already_up_to_date") and out.get("reboot_required"):
            console.print(
                f"[bold yellow]NVIDIA driver ({out.get('package')} {out.get('version')}) "
                f"is already installed and needs a system reboot.[/] Please reboot Ubuntu to activate it."
            )
        elif out.get("already_up_to_date"):
            console.print(
                f"[bold green]NVIDIA driver is already up to date:[/] {out.get('package')} ({out.get('version')})."
            )
        else:
            console.print(
                f"[bold green]NVIDIA driver updated:[/] {out.get('package')} ({out.get('version')}) "
                f"— reboot required to load updated kernel module."
            )

    _run_action(_do)


@nvidia_grp.command("install")
@click.argument("branch")
@click.option("--version", "target_version", default=None, help="Install specific Ubuntu APT version string.")
@click.option("--hold", "hold_after", is_flag=True, help="Pin packages via apt-mark hold after install.")
@click.option("--force-proprietary", is_flag=True, help="Allow non-open package even on Blackwell GPUs.")
@click.option("--verbose", is_flag=True, help="Stream raw APT/dpkg log lines alongside the progress bar.")
def nv_install(
    branch: str,
    target_version: str | None,
    hold_after: bool,
    force_proprietary: bool,
    verbose: bool,
) -> None:
    """Install/switch to a specific Ubuntu NVIDIA branch (e.g. 620-open, 595-open, 580-open)."""
    client = LegionClient()

    def _do() -> None:
        res = _run_nvidia_job_with_progress(
            client,
            "install",
            {
                "branch": branch,
                "version": target_version,
                "hold": hold_after,
                "force_proprietary": force_proprietary,
            },
            f"Installing NVIDIA {branch}",
            verbose=verbose,
        )
        out = res.get("result") or {}
        console.print(
            f"[bold green]Installed NVIDIA branch:[/] {out.get('package')} ({out.get('version')}) "
            f"— reboot required."
        )

    _run_action(_do)


@nvidia_grp.command("rollback")
@click.argument("target", required=False)
@click.option("--hold", is_flag=True, help="Hold the rolled-back driver packages afterwards.")
@click.option("--restore-settings", is_flag=True, help="Restore saved PRIME & modprobe settings from snapshot.")
@click.option("--verbose", is_flag=True, help="Stream raw APT/dpkg log lines alongside the progress bar.")
def nv_rollback(target: str | None, hold: bool, restore_settings: bool, verbose: bool) -> None:
    """Roll back to previous driver snapshot (#id, branch name, or last saved)."""
    client = LegionClient()

    def _do() -> None:
        res = _run_nvidia_job_with_progress(
            client,
            "rollback",
            {"target": target, "hold": hold, "restore_settings": restore_settings},
            "Rolling back NVIDIA driver",
            verbose=verbose,
        )
        out = res.get("result") or {}
        console.print(
            f"[bold green]Rolled back NVIDIA driver to:[/] {out.get('package')} ({out.get('version')}) "
            f"— reboot required."
        )

    _run_action(_do)


@nvidia_grp.command("hold")
def nv_hold() -> None:
    """Pin installed NVIDIA driver packages so apt upgrade won't overwrite them."""
    _run_action(
        lambda: console.print(
            f"[green]Held {len(LegionClient().set_nvidia_hold(True))} NVIDIA packages via apt-mark hold.[/]"
        )
    )


@nvidia_grp.command("unhold")
def nv_unhold() -> None:
    """Unpin held NVIDIA driver packages."""
    _run_action(
        lambda: (LegionClient().set_nvidia_hold(False), console.print("[green]NVIDIA packages unheld.[/]"))
    )


@nvidia_grp.command("safe-mode")
@click.argument("action", type=click.Choice(["on", "off", "status"]))
@click.option("--reason", default="Manual Safe Driver Mode activation", help="Reason recorded in Safe Mode state.")
def nv_safe_mode(action: str, reason: str) -> None:
    """Switch to/from Safe Driver Mode (iGPU-only fallback with blacklisted NVIDIA modules)."""
    client = LegionClient()
    if action == "status":
        st = client.get_nvidia_status().safe_mode
        console.print(
            f"Safe Driver Mode: {'[bold red]ACTIVE (iGPU)[/]' if st.safe_mode_active else '[green]OFF (Normal)[/]'} "
            f"| Watchdog: {fmt_bool(st.watchdog_enabled)}"
        )
        if st.safe_mode_reason:
            console.print(f"Reason: {st.safe_mode_reason}")
        return

    def _do() -> None:
        if action == "on":
            _run_nvidia_job_with_progress(
                client,
                "safe_mode_on",
                {"reason": reason},
                "Enabling Safe Driver Mode",
            )
            console.print("[bold yellow]Safe Driver Mode ENABLED (iGPU fallback). Reboot to ensure clean display state.[/]")
        else:
            _run_nvidia_job_with_progress(
                client,
                "safe_mode_off",
                {},
                "Disabling Safe Driver Mode",
            )
            console.print("[bold green]Safe Driver Mode DISABLED. Reboot to re-enable the NVIDIA driver.[/]")

    _run_action(_do)


@nvidia_grp.command("watchdog")
@click.argument("state")
def nv_watchdog(state: str) -> None:
    """Enable or disable automatic NVIDIA crash recovery (on | off)."""
    en = _parse_bool(state)
    _run_action(
        lambda: (
            LegionClient().set_nvidia_watchdog(en),
            console.print(f"[green]NVIDIA crash recovery watchdog set to {'ON' if en else 'OFF'}.[/]"),
        )
    )


@nvidia_grp.command("guard-check")
@click.option("--dry-run", is_flag=True, help="Report health check decision without modifying system config.")
def nv_guard_check(dry_run: bool) -> None:
    """Run pre-display-manager NVIDIA health check (used automatically at boot)."""
    def _do() -> None:
        res = LegionClient().run_nvidia_boot_guard(dry_run=dry_run)
        console.print(f"Boot Guard: [bold]{res.get('status')}[/] — {res.get('reason') or 'OK'}")
        for crash in res.get("crashes") or []:
            console.print(f"  [yellow]Kernel fault:[/] {crash}")

    _run_action(_do)


@nvidia_grp.command("persistence")
@click.argument("state")
def nv_persistence(state: str) -> None:
    """Toggle NVML Persistence Mode (on | off)."""
    en = _parse_bool(state)
    _run_action(
        lambda: console.print(
            f"[green]NVIDIA Persistence Mode: {'ON' if LegionClient().set_nvidia_persistence(en) else 'OFF'}[/]"
        )
    )


@nvidia_grp.command("boost")
@click.argument("state")
def nv_boost(state: str) -> None:
    """Toggle Notebook Dynamic Boost via nvidia-powerd.service (on | off)."""
    en = _parse_bool(state)
    _run_action(
        lambda: console.print(
            f"[green]Dynamic Boost (nvidia-powerd): {'ON' if LegionClient().set_nvidia_boost(en) else 'OFF'}[/]"
        )
    )


@nvidia_grp.command("clocks")
@click.option("--min", "min_mhz", type=int, default=None, help="Minimum locked GPU graphics clock (MHz).")
@click.option("--max", "max_mhz", type=int, default=None, help="Maximum locked GPU graphics clock (MHz).")
@click.option("--mem-min", "mem_min_mhz", type=int, default=None, help="Minimum locked GPU memory clock (MHz).")
@click.option("--mem-max", "mem_max_mhz", type=int, default=None, help="Maximum locked GPU memory clock (MHz).")
@click.option("--reset", is_flag=True, help="Unlock GPU & memory clocks back to automatic boosting.")
def nv_clocks(
    min_mhz: int | None,
    max_mhz: int | None,
    mem_min_mhz: int | None,
    mem_max_mhz: int | None,
    reset: bool,
) -> None:
    """Lock/cap NVIDIA GPU or memory clocks via NVML, or --reset to unlock."""
    if not reset and max_mhz is None and mem_max_mhz is None:
        raise click.UsageError("Specify --max <MHz>, --mem-max <MHz>, or --reset")

    def _do() -> None:
        res = LegionClient().set_nvidia_clocks(
            min_mhz=min_mhz,
            max_mhz=max_mhz,
            mem_min_mhz=mem_min_mhz,
            mem_max_mhz=mem_max_mhz,
            reset=reset,
        )
        console.print(f"[green]NVIDIA clock lock updated:[/] {res}")

    _run_action(_do)


@nvidia_grp.command("compute-mode")
@click.argument("mode", type=click.Choice(["default", "exclusive", "prohibited"]))
def nv_compute_mode(mode: str) -> None:
    """Set NVML GPU compute mode (default | exclusive | prohibited)."""
    _run_action(
        lambda: console.print(
            f"[green]Compute mode set to:[/] [bold]{LegionClient().set_nvidia_compute_mode(mode)}[/]"
        )
    )


@nvidia_grp.command("prime")
@click.argument("profile", type=click.Choice(["on-demand", "nvidia", "intel"]))
def nv_prime(profile: str) -> None:
    """Set Ubuntu PRIME profile via prime-select (reboot/re-login required)."""
    _run_action(
        lambda: console.print(
            f"[green]PRIME profile set to:[/] [bold]{LegionClient().set_nvidia_prime(profile).get('prime_mode')}[/] (reboot required)."
        )
    )


def _apply_modprobe_cli(params: dict[str, object], label: str) -> None:
    def _do() -> None:
        _run_nvidia_job_with_progress(
            LegionClient(),
            "modprobe_update",
            params,
            f"Applying {label}",
        )
        console.print(f"[green]{label} updated (reboot required).[/]")

    _run_action(_do)


@nvidia_grp.command("s0ix")
@click.argument("state")
def nv_s0ix(state: str) -> None:
    """Enable or disable S0ix modern standby power management (reboot required)."""
    en = _parse_bool(state)
    _apply_modprobe_cli({"enable_s0ix": en}, f"S0ix Power Management -> {'ON' if en else 'OFF'}")


@nvidia_grp.command("rtd3")
@click.argument("mode", type=click.Choice(["off", "coarse", "fine", "s0ix"]))
@click.option("--vram-threshold", type=int, default=None, help="RTD3 self-refresh VRAM threshold in MB (default 200).")
def nv_rtd3(mode: str, vram_threshold: int | None) -> None:
    """Configure Runtime D3 (RTD3) dynamic GPU power management (reboot required)."""
    params: dict[str, object] = {"dynamic_power_management": mode}
    if vram_threshold is not None:
        params["dynamic_power_vram_threshold"] = vram_threshold
    _apply_modprobe_cli(params, f"Runtime D3 -> {mode}")


@nvidia_grp.command("rebar")
@click.argument("state")
def nv_rebar(state: str) -> None:
    """Toggle NVreg_EnableResizableBar kernel option (reboot required)."""
    en = _parse_bool(state)
    _apply_modprobe_cli({"enable_rebar": en}, f"Resizable BAR -> {'ON' if en else 'OFF'}")


@nvidia_grp.command("preserve-vram")
@click.argument("state")
def nv_preserve_vram(state: str) -> None:
    """Toggle NVreg_PreserveVideoMemoryAllocations & suspend services (reboot required)."""
    en = _parse_bool(state)
    _apply_modprobe_cli({"preserve_vram": en}, f"Preserve VRAM on Suspend -> {'ON' if en else 'OFF'}")


@nvidia_grp.command("drm")
@click.option("--modeset", default=None, help="on | off")
@click.option("--fbdev", default=None, help="on | off")
def nv_drm(modeset: str | None, fbdev: str | None) -> None:
    """Configure nvidia_drm kernel parameters (reboot required)."""
    if modeset is None and fbdev is None:
        raise click.UsageError("Specify --modeset and/or --fbdev")
    params: dict[str, object] = {}
    if modeset is not None:
        params["drm_modeset"] = _parse_bool(modeset)
    if fbdev is not None:
        params["drm_fbdev"] = _parse_bool(fbdev)
    _apply_modprobe_cli(params, "nvidia_drm parameters")


@nvidia_grp.command("reset-settings")
def nv_reset_settings() -> None:
    """Remove LegionCtl NVIDIA modprobe drop-in back to Ubuntu defaults."""
    _run_action(
        lambda: (
            _run_nvidia_job_with_progress(
                LegionClient(),
                "modprobe_reset",
                {},
                "Resetting NVIDIA modprobe config",
            ),
            console.print("[green]Reset /etc/modprobe.d/99-legionctl-nvidia.conf to Ubuntu defaults (reboot required).[/]"),
        )
    )


# --- Daemon & TUI ---
@main.command()
@click.option("--socket", "socket_path", default=DEFAULT_SOCKET_PATH, show_default=True)
@click.option("--group", "socket_group", default=None, help="Unix group allowed to access daemon socket.")
def daemon(socket_path: str, socket_group: str | None) -> None:
    """Run the privileged legionctld background daemon."""
    from legionctl.daemon import LegionDaemon

    LegionDaemon(socket_path=socket_path, socket_group=socket_group).serve_forever()


@main.command()
@click.pass_context
def tui(ctx: click.Context) -> None:
    """Launch the interactive LegionCtl TUI dashboard."""
    no_update = bool((ctx.obj or {}).get("no_update", False))
    _ensure_installed_interactive(no_update, reexec_args=["tui"])
    from legionctl.tui import run_tui

    run_tui()


@main.command()
@click.pass_context
def gui(ctx: click.Context) -> None:
    """Launch the interactive LegionCtl GTK4 desktop GUI."""
    no_update = bool((ctx.obj or {}).get("no_update", False))
    _ensure_installed_interactive(no_update, reexec_args=["gui"])
    try:
        from legionctl.gui import run_gui
    except ImportError as exc:
        raise click.ClickException(
            f"GTK4 GUI requires PyGObject, Cairo, and GTK4 (python3-gi, python3-gi-cairo, python3-cairo, gir1.2-gtk-4.0): {exc}"
        ) from exc

    run_gui()


@main.command("install-app")
@click.option("--user", "user_only", is_flag=True, help="Install desktop launcher in ~/.local/share/applications (no sudo).")
@click.option("--system", "system_wide", is_flag=True, help="Install desktop launcher system-wide in /usr/share/applications (requires root).")
def install_app_cmd(user_only: bool, system_wide: bool) -> None:
    """Install LegionCtl into the Ubuntu application launcher & dock."""
    import subprocess
    from pathlib import Path

    if user_only and system_wide:
        raise click.UsageError("Specify at most one of --user or --system")

    chk = check_install()
    src = chk.source_dir or Path(__file__).resolve().parent.parent
    script = src / "scripts" / "install-desktop-app.sh"
    if not script.is_file():
        raise click.ClickException(f"Desktop installer script not found: {script}")

    if system_wide:
        args = ["--system"]
    elif user_only:
        args = ["--user"]
    else:
        args = ["--system"] if os.geteuid() == 0 else ["--user"]

    res = subprocess.run(["bash", str(script), *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise click.ClickException((res.stderr or res.stdout or f"exit {res.returncode}").strip())
    console.print(f"[green]{(res.stdout or 'Installed LegionCtl Ubuntu desktop app.').strip()}[/]")


@main.command("update")
@click.option("--verbose", is_flag=True, help="Show detailed build and installation output.")
def update_cmd(verbose: bool) -> None:
    """Install or update /opt/legionctl, legion_wmi_ext.ko, hooks, and legionctld."""
    chk = check_install()
    if chk.source_dir is None:
        raise click.ClickException(
            "LegionCtl source directory not found. Set LEGIONCTL_SOURCE=/path/to/LegionCtl."
        )
    if chk.reasons:
        console.print(f"[cyan]LegionCtl:[/] {', '.join(chk.reasons)}")
    else:
        console.print("[cyan]LegionCtl:[/] Re-running install check/sync...")
    rc = run_install(chk.source_dir, quiet=not verbose)
    if rc == 0:
        wait_for_daemon(timeout_s=8.0)
    sys.exit(rc)


@main.command("help")
@click.pass_context
def help_cmd(ctx: click.Context) -> None:
    """Show CLI help message."""
    if ctx.parent is not None:
        click.echo(ctx.parent.get_help())


if __name__ == "__main__":
    main()
