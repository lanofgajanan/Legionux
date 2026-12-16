"""GTK4 desktop GUI for LegionCtl."""

from __future__ import annotations


def run_gui() -> None:
    """Launch the LegionCtl GTK4 desktop application."""
    from legionctl.gui.app import main

    main()


__all__ = ["run_gui"]
