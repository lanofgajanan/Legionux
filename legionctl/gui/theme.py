"""Refined dark precision-instrument GTK4 CSS theme for LegionCtl."""

from __future__ import annotations

LEGION_DARK_CSS = """
window, .legion-window {
    background-color: #0A0C11;
    color: #EFF4FA;
    font-family: "Ubuntu", "Inter", sans-serif;
    font-size: 13px;
}

*:focus-visible {
    outline: 2px solid #48DDED;
    outline-offset: 2px;
}

.legion-navigation {
    background: #10131B;
    padding: 0 20px;
    border-bottom: 1px solid #2B303C;
}

.legion-statusbar {
    background: #10131B;
    border-top: 1px solid #272F3A;
    padding: 7px 24px;
}

.legion-statusbar .legion-caption {
    margin-left: 8px;
}

.legion-profile-deck, .legion-feature {
    background-image: linear-gradient(115deg, #1C202C, #141823 72%, #1D2232);
    border: 1px solid #303749;
}

.legion-display {
    background-image: linear-gradient(135deg, #192B40, #18263A 45%, #302340);
    border: 3px solid #454D61;
    border-radius: 8px;
    padding: 20px 28px;
}

flowboxchild {
    padding: 0;
}

.legion-brand-title {
    font-family: "Ubuntu Sans", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 16px;
    color: #EFF4FA;
}

.legion-page-title {
    font-family: "Ubuntu Sans", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 25px;
    color: #EFF4FA;
}

.legion-section-title {
    font-family: "Ubuntu Sans", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 15px;
    color: #EFF4FA;
}

.legion-row-title {
    font-weight: 500;
    font-size: 13px;
    color: #EFF4FA;
}

.legion-subtitle, .legion-caption {
    font-size: 12px;
    color: #A2AEC2;
}

.legion-muted {
    font-size: 11px;
    color: #A2AEC2;
}

.legion-mono {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
}

.legion-mono-kpi {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 600;
    font-size: 22px;
    color: #EFF4FA;
}

.legion-mono-val {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 600;
    font-size: 12px;
    color: #48DDED;
}

.legion-mono-small {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    color: #A2AEC2;
}

.legion-card {
    background-color: #151922;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 9px;
    padding: 14px 16px;
}

.legion-kpi-card {
    background-color: #151922;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 9px;
    padding: 16px;
}

headerbar {
    background: #0A0C11;
    color: #EFF4FA;
    box-shadow: none;
}

headerbar button, headerbar image {
    color: #EFF4FA;
}

.legion-plot {
    background: transparent;
    border-radius: 6px;
    padding: 4px 8px;
}

.legion-temperature {
    font-size: 22px;
    font-weight: 600;
    font-feature-settings: "tnum";
}

.legion-row {
    border-top: 1px solid #282F3D;
    padding: 6px 0;
}

button {
    background-image: none;
    text-shadow: none;
}

button:disabled {
    opacity: 0.55;
}

.legion-inset {
    background-color: #0D1118;
    border: 1px solid rgba(241, 245, 249, 0.07);
    border-radius: 8px;
    padding: 12px;
}

.legion-live-strip {
    background-color: #151922;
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
    padding: 6px 10px;
    min-height: 28px;
    color: #A2AEC2;
    font-weight: 500;
    box-shadow: none;
}

button.legion-nav-btn:hover {
    background-color: #151922;
    color: #EFF4FA;
}

button.legion-nav-btn.active {
    background-image: linear-gradient(to top, rgba(255, 91, 107, 0.15), transparent);
    border-bottom: 2px solid #FF596D;
    border-radius: 0;
    color: #FFFFFF;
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
    color: #63E2AF;
}
.legion-badge.warn {
    background-color: rgba(245, 158, 11, 0.12);
    border: 1px solid rgba(245, 158, 11, 0.35);
    color: #FFB959;
}
.legion-badge.danger {
    background-color: rgba(225, 29, 72, 0.16);
    border: 1px solid rgba(225, 29, 72, 0.45);
    color: #FF676D;
}
.legion-badge.info {
    background-color: rgba(72, 221, 237, 0.12);
    border: 1px solid rgba(72, 221, 237, 0.32);
    color: #48DDED;
}
.legion-badge.neutral {
    background-color: #222836;
    border: 1px solid rgba(241, 245, 249, 0.08);
    color: #A2AEC2;
}

/* Buttons & Segmented Pills */
button.legion-btn {
    background-color: #222836;
    border: 1px solid rgba(241, 245, 249, 0.10);
    border-radius: 8px;
    padding: 8px 14px;
    color: #EFF4FA;
    font-weight: 500;
    font-size: 12px;
    box-shadow: none;
}
button.legion-btn:hover {
    background-color: #242C3A;
    border-color: rgba(241, 245, 249, 0.20);
}
button.legion-btn.primary {
    background-color: #48DDED;
    border-color: #48DDED;
    color: #0A0C11;
    font-weight: 600;
}
button.legion-btn.primary:hover {
    background-color: #FFFFFF;
}
button.legion-btn.danger {
    background-color: rgba(225, 29, 72, 0.16);
    border-color: rgba(225, 29, 72, 0.55);
    color: #FF676D;
}
button.legion-btn.danger:hover {
    background-color: #E11D48;
    color: #EFF4FA;
}
button.legion-btn.active {
    background-color: rgba(72, 221, 237, 0.14);
    border-color: #48DDED;
    color: #48DDED;
}

button.legion-pill {
    background-color: #10131B;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 8px;
    padding: 6px 10px;
    color: #A2AEC2;
    font-weight: 500;
    font-size: 12px;
    box-shadow: none;
}
button.legion-pill:hover {
    border-color: rgba(241, 245, 249, 0.18);
    color: #EFF4FA;
}
button.legion-pill.active {
    background-color: rgba(72, 221, 237, 0.14);
    border-color: #48DDED;
    color: #48DDED;
    font-weight: 600;
}
button.legion-pill.legion {
    background-color: rgba(225, 29, 72, 0.18);
    border-color: #E11D48;
    color: #EFF4FA;
    font-weight: 600;
}

/* Thermal Mode Tile Cards */
button.legion-mode-tile {
    background-color: #0D1118;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 10px;
    padding: 4px 10px;
    color: #A2AEC2;
    box-shadow: none;
}
button.legion-mode-tile:hover {
    background-color: #151922;
    border-color: rgba(241, 245, 249, 0.18);
    color: #EFF4FA;
}
button.legion-mode-tile.active {
    background-image: linear-gradient(115deg, #482331, #271C29);
    border: 1px solid #FF6575;
    color: #EFF4FA;
}
button.legion-mode-tile.legion {
    background-color: rgba(225, 29, 72, 0.16);
    border: 1px solid #E11D48;
    color: #EFF4FA;
}
button.legion-mode-tile.active image, button.legion-mode-tile.active .legion-mode-meta {
    color: #FF9DA7;
}
.legion-mode-title {
    font-family: "Ubuntu Sans", "Ubuntu", sans-serif;
    font-weight: 600;
    font-size: 15px;
    color: #EFF4FA;
}
.legion-mode-meta {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    color: #A2AEC2;
}

/* Compact Stepper Buttons for Fan Speed / Curve / Selectors */
button.legion-step-btn {
    background-color: #10131B;
    border: 1px solid rgba(241, 245, 249, 0.10);
    border-radius: 8px;
    padding: 4px 7px;
    min-width: 18px;
    min-height: 22px;
    color: #EFF4FA;
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 600;
    font-size: 13px;
    box-shadow: none;
}
button.legion-step-btn:hover {
    background-color: #222836;
    border-color: #48DDED;
    color: #48DDED;
}

/* Switches, Scales, Scrollbars & ProgressBars */
switch, switch slider, scale trough, scale highlight, scale slider {
    background-image: none;
    box-shadow: none;
}

switch {
    background-color: #10131B;
    border: 1px solid rgba(241, 245, 249, 0.14);
    border-radius: 999px;
    min-width: 44px;
    min-height: 24px;
}
switch:checked {
    background-color: #48DDED;
    border-color: #48DDED;
}
switch slider {
    background-color: #A2AEC2;
    border-radius: 999px;
    min-width: 18px;
    min-height: 18px;
    margin: 2px;
}
switch:checked slider {
    background-color: #0A0C11;
}

scale trough {
    background-color: #303747;
    border: none;
    border-radius: 999px;
    min-height: 6px;
}
scale highlight {
    background-color: #48DDED;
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
    background-color: #48DDED;
}
scale.legion-crimson highlight {
    background-color: #E11D48;
}
scale slider {
    background-color: #EFF4FA;
    border: 2px solid #48DDED;
    border-radius: 999px;
    min-width: 18px;
    min-height: 18px;
    margin: -6px;
}

scrollbar trough {
    background-color: #303747;
    border: none;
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
    background-color: #303747;
    border: none;
    border-radius: 999px;
    min-height: 6px;
}
progressbar progress {
    background-color: #48DDED;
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
    background-color: #48DDED;
}
progressbar.crimson progress {
    background-color: #E11D48;
}

.legion-toast {
    background-color: #151922;
    border: 1px solid rgba(241, 245, 249, 0.08);
    border-radius: 8px;
    padding: 8px 12px;
}
.legion-toast.err {
    background-color: rgba(225, 29, 72, 0.16);
    border-color: rgba(225, 29, 72, 0.50);
}
.legion-cyan-text { color: #48DDED; }
.legion-emerald-text { color: #63E2AF; }
.legion-amber-text { color: #FFB959; }
.legion-crimson-text { color: #FF676D; }
"""
