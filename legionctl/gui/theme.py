"""Refined dark precision-instrument GTK4 CSS theme for LegionCtl."""

from __future__ import annotations

LEGION_DARK_CSS = """
window, .legion-window {
    background-color: #0B0E13;
    color: #EDF2F7;
    font-family: "Ubuntu", "Inter", sans-serif;
    font-size: 13px;
}

*:focus-visible {
    outline: 2px solid #22D3EE;
    outline-offset: 2px;
}

.legion-sidebar {
    background-color: #11151C;
    border-right: 1px solid rgba(241, 245, 249, 0.08);
}

.legion-logo-box {
    background-color: #E11D48;
    color: #EDF2F7;
    border-radius: 8px;
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 15px;
    min-width: 32px;
    min-height: 32px;
}

.legion-brand-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 16px;
    color: #EDF2F7;
}

.legion-page-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 20px;
    color: #EDF2F7;
}

.legion-section-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 14px;
    color: #EDF2F7;
}

.legion-row-title {
    font-weight: 500;
    font-size: 13px;
    color: #EDF2F7;
}

.legion-subtitle, .legion-caption {
    font-size: 12px;
    color: #94A3B8;
}

.legion-muted {
    font-size: 11px;
    color: #64748B;
}

.legion-mono {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
}

.legion-mono-kpi {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 600;
    font-size: 22px;
    color: #EDF2F7;
}

.legion-mono-val {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 600;
    font-size: 12px;
    color: #22D3EE;
}

.legion-mono-small {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    color: #94A3B8;
}

.legion-card {
    background-color: #161B24;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 12px;
    padding: 16px 20px;
}

.legion-kpi-card {
    background-color: #161B24;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 12px;
    padding: 16px;
}

.legion-row {
    background-color: #1C222D;
    border: 1px solid rgba(241, 245, 249, 0.06);
    border-radius: 8px;
    padding: 12px;
}

.legion-inset {
    background-color: #0D1118;
    border: 1px solid rgba(241, 245, 249, 0.07);
    border-radius: 8px;
    padding: 12px;
}

.legion-live-strip {
    background-color: #161B24;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 8px;
    padding: 6px 12px;
}

.legion-banner-warn {
    background-color: rgba(245, 158, 11, 0.10);
    border: 1px solid rgba(245, 158, 11, 0.35);
    border-radius: 10px;
    padding: 12px 16px;
}

.legion-banner-danger {
    background-color: rgba(225, 29, 72, 0.14);
    border: 1px solid rgba(225, 29, 72, 0.45);
    border-radius: 10px;
    padding: 12px 16px;
}

/* Sidebar Nav Buttons */
button.legion-nav-btn {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 8px 12px;
    min-height: 36px;
    color: #94A3B8;
    font-weight: 500;
    box-shadow: none;
}

button.legion-nav-btn:hover {
    background-color: #161B24;
    color: #EDF2F7;
}

button.legion-nav-btn.active {
    background-color: #1C222D;
    border-color: rgba(34, 211, 238, 0.35);
    color: #EDF2F7;
    font-weight: 600;
}

/* Status Badges */
.legion-badge {
    border-radius: 6px;
    padding: 4px 8px;
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    font-weight: 600;
}
.legion-badge.ok {
    background-color: rgba(16, 185, 129, 0.12);
    border: 1px solid rgba(16, 185, 129, 0.32);
    color: #34D399;
}
.legion-badge.warn {
    background-color: rgba(245, 158, 11, 0.12);
    border: 1px solid rgba(245, 158, 11, 0.35);
    color: #FBBF24;
}
.legion-badge.danger {
    background-color: rgba(225, 29, 72, 0.16);
    border: 1px solid rgba(225, 29, 72, 0.45);
    color: #FB7185;
}
.legion-badge.info {
    background-color: rgba(34, 211, 238, 0.12);
    border: 1px solid rgba(34, 211, 238, 0.32);
    color: #22D3EE;
}
.legion-badge.neutral {
    background-color: #1C222D;
    border: 1px solid rgba(241, 245, 249, 0.08);
    color: #94A3B8;
}

/* Buttons & Segmented Pills */
button.legion-btn {
    background-color: #1C222D;
    border: 1px solid rgba(241, 245, 249, 0.10);
    border-radius: 8px;
    padding: 8px 14px;
    color: #EDF2F7;
    font-weight: 500;
    font-size: 12px;
    box-shadow: none;
}
button.legion-btn:hover {
    background-color: #242C3A;
    border-color: rgba(241, 245, 249, 0.20);
}
button.legion-btn.primary {
    background-color: #EDF2F7;
    border-color: #EDF2F7;
    color: #0B0E13;
    font-weight: 600;
}
button.legion-btn.primary:hover {
    background-color: #FFFFFF;
}
button.legion-btn.danger {
    background-color: rgba(225, 29, 72, 0.16);
    border-color: rgba(225, 29, 72, 0.55);
    color: #FB7185;
}
button.legion-btn.danger:hover {
    background-color: #E11D48;
    color: #EDF2F7;
}
button.legion-btn.active {
    background-color: rgba(34, 211, 238, 0.14);
    border-color: #22D3EE;
    color: #22D3EE;
}

button.legion-pill {
    background-color: #11151C;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 8px;
    padding: 6px 10px;
    color: #94A3B8;
    font-weight: 500;
    font-size: 12px;
    box-shadow: none;
}
button.legion-pill:hover {
    border-color: rgba(241, 245, 249, 0.18);
    color: #EDF2F7;
}
button.legion-pill.active {
    background-color: rgba(34, 211, 238, 0.14);
    border-color: #22D3EE;
    color: #22D3EE;
    font-weight: 600;
}
button.legion-pill.legion {
    background-color: rgba(225, 29, 72, 0.18);
    border-color: #E11D48;
    color: #EDF2F7;
    font-weight: 600;
}

/* Thermal Mode Tile Cards */
button.legion-mode-tile {
    background-color: #0D1118;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 10px;
    padding: 12px 16px;
    color: #94A3B8;
    box-shadow: none;
}
button.legion-mode-tile:hover {
    background-color: #161B24;
    border-color: rgba(241, 245, 249, 0.18);
    color: #EDF2F7;
}
button.legion-mode-tile.active {
    background-color: rgba(34, 211, 238, 0.12);
    border: 1.5px solid #22D3EE;
    color: #EDF2F7;
}
button.legion-mode-tile.legion {
    background-color: rgba(225, 29, 72, 0.16);
    border: 1.5px solid #E11D48;
    color: #EDF2F7;
}
.legion-mode-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 14px;
    color: #EDF2F7;
}
.legion-mode-meta {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    color: #94A3B8;
}

/* Compact Stepper Buttons for Fan Speed / Curve / Selectors */
button.legion-step-btn {
    background-color: #11151C;
    border: 1px solid rgba(241, 245, 249, 0.10);
    border-radius: 8px;
    padding: 4px 10px;
    min-width: 32px;
    min-height: 28px;
    color: #EDF2F7;
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 600;
    font-size: 13px;
    box-shadow: none;
}
button.legion-step-btn:hover {
    background-color: #1C222D;
    border-color: #22D3EE;
    color: #22D3EE;
}

/* Switches, Scales, Scrollbars & ProgressBars */
switch {
    background-color: #11151C;
    border: 1px solid rgba(241, 245, 249, 0.14);
    border-radius: 999px;
    min-width: 44px;
    min-height: 24px;
}
switch:checked {
    background-color: #22D3EE;
    border-color: #22D3EE;
}
switch slider {
    background-color: #94A3B8;
    border-radius: 999px;
    min-width: 18px;
    min-height: 18px;
    margin: 2px;
}
switch:checked slider {
    background-color: #0B0E13;
}

scale trough {
    background-color: #0D1118;
    border-radius: 999px;
    min-height: 6px;
}
scale highlight {
    background-color: #22D3EE;
    border-radius: 999px;
    min-height: 6px;
}
scale.legion-amber highlight {
    background-color: #F59E0B;
}
scale.legion-emerald highlight {
    background-color: #10B981;
}
scale.legion-violet highlight {
    background-color: #22D3EE;
}
scale.legion-crimson highlight {
    background-color: #E11D48;
}
scale slider {
    background-color: #EDF2F7;
    border: 2px solid #22D3EE;
    border-radius: 999px;
    min-width: 18px;
    min-height: 18px;
    margin: -6px;
}

scrollbar trough {
    background-color: #0D1118;
    border-radius: 999px;
}
scrollbar slider {
    background-color: #38465C;
    border: 0px solid transparent;
    border-radius: 999px;
    min-width: 8px;
    min-height: 8px;
    margin: 2px;
}
scrollbar slider:hover {
    background-color: #4B5D7A;
}

progressbar trough {
    background-color: #0D1118;
    border-radius: 999px;
    min-height: 6px;
}
progressbar progress {
    background-color: #22D3EE;
    border-radius: 999px;
    min-height: 6px;
}
progressbar.emerald progress {
    background-color: #10B981;
}
progressbar.amber progress {
    background-color: #F59E0B;
}
progressbar.violet progress {
    background-color: #22D3EE;
}
progressbar.crimson progress {
    background-color: #E11D48;
}

.legion-toast {
    background-color: #161B24;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 8px;
    padding: 8px 12px;
}
.legion-toast.err {
    background-color: rgba(225, 29, 72, 0.16);
    border-color: rgba(225, 29, 72, 0.50);
}
.legion-cyan-text { color: #22D3EE; }
.legion-emerald-text { color: #34D399; }
.legion-amber-text { color: #FBBF24; }
.legion-crimson-text { color: #FB7185; }
"""
