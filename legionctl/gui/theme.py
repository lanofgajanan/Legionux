"""Dark obsidian & Legion crimson GTK4 CSS theme matching the Figma design tokens."""

from __future__ import annotations

LEGION_DARK_CSS = """
window, .legion-window {
    background-color: #0A0D12;
    color: #F1F5F9;
    font-family: "Ubuntu", "Inter", sans-serif;
    font-size: 13px;
}

.legion-sidebar {
    background-color: #11161E;
    border-right: 1px solid #263040;
}

.legion-logo-box {
    background-color: #E11D48;
    color: #F1F5F9;
    border-radius: 9px;
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 700;
    font-size: 15px;
    min-width: 34px;
    min-height: 34px;
}

.legion-brand-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 700;
    font-size: 16px;
    color: #F1F5F9;
}

.legion-page-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 700;
    font-size: 22px;
    color: #F1F5F9;
}

.legion-section-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 700;
    font-size: 15px;
    color: #F1F5F9;
}

.legion-row-title {
    font-weight: 600;
    font-size: 13px;
    color: #F1F5F9;
}

.legion-subtitle, .legion-caption {
    font-size: 11px;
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
    font-weight: 700;
    font-size: 24px;
    color: #F1F5F9;
}

.legion-mono-val {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 600;
    font-size: 13px;
    color: #22D3EE;
}

.legion-mono-small {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    color: #94A3B8;
}

.legion-card {
    background-color: #171D28;
    border: 1px solid #263040;
    border-radius: 14px;
    padding: 16px 18px;
}

.legion-kpi-card {
    background-color: #171D28;
    border: 1px solid #263040;
    border-radius: 12px;
    padding: 14px 16px;
}

.legion-row {
    background-color: #1E2634;
    border: 1px solid #263040;
    border-radius: 10px;
    padding: 10px 14px;
}

.legion-inset {
    background-color: #0D1118;
    border: 1px solid #263040;
    border-radius: 10px;
    padding: 10px 14px;
}

.legion-live-strip {
    background-color: #171D28;
    border: 1px solid #263040;
    border-radius: 10px;
    padding: 6px 12px;
}

/* Sidebar Nav Buttons */
button.legion-nav-btn {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 10px;
    padding: 9px 12px;
    color: #94A3B8;
    font-weight: 500;
    box-shadow: none;
}

button.legion-nav-btn:hover {
    background-color: #171D28;
    color: #F1F5F9;
}

button.legion-nav-btn.active {
    background-color: #3A1422;
    border-color: rgba(225, 29, 72, 0.55);
    color: #F1F5F9;
    font-weight: 600;
}

/* Status Badges */
.legion-badge {
    border-radius: 999px;
    padding: 3px 10px;
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    font-weight: 600;
}
.legion-badge.ok {
    background-color: #0E2D24;
    border: 1px solid rgba(16, 185, 129, 0.4);
    color: #10B981;
}
.legion-badge.warn {
    background-color: #33240D;
    border: 1px solid rgba(245, 158, 11, 0.45);
    color: #F59E0B;
}
.legion-badge.danger {
    background-color: #3A1422;
    border: 1px solid rgba(225, 29, 72, 0.55);
    color: #FB7185;
}
.legion-badge.info {
    background-color: #0F2A36;
    border: 1px solid rgba(34, 211, 238, 0.45);
    color: #22D3EE;
}
.legion-badge.neutral {
    background-color: #1E2634;
    border: 1px solid #38465C;
    color: #94A3B8;
}

/* Buttons & Segmented Pills */
button.legion-btn {
    background-color: #1E2634;
    border: 1px solid #38465C;
    border-radius: 8px;
    padding: 7px 14px;
    color: #F1F5F9;
    font-weight: 600;
    font-size: 12px;
    box-shadow: none;
}
button.legion-btn:hover {
    background-color: #263144;
    border-color: #4B5D7A;
}
button.legion-btn.primary {
    background-color: #22D3EE;
    border-color: #22D3EE;
    color: #0A0D12;
}
button.legion-btn.primary:hover {
    background-color: #38E1FA;
}
button.legion-btn.danger {
    background-color: #3A1422;
    border-color: #E11D48;
    color: #FB7185;
}
button.legion-btn.danger:hover {
    background-color: #4D192D;
}

button.legion-pill {
    background-color: #0D1118;
    border: 1px solid #263040;
    border-radius: 8px;
    padding: 7px 13px;
    color: #94A3B8;
    font-weight: 600;
    font-size: 12px;
    box-shadow: none;
}
button.legion-pill:hover {
    border-color: #38465C;
    color: #F1F5F9;
}
button.legion-pill.active {
    background-color: #0F2A36;
    border-color: #22D3EE;
    color: #22D3EE;
}
button.legion-pill.legion {
    background-color: #E11D48;
    border-color: #E11D48;
    color: #F1F5F9;
}

/* Larger Thermal Mode Tile Cards */
button.legion-mode-tile {
    background-color: #0D1118;
    border: 1px solid #263040;
    border-radius: 12px;
    padding: 14px 14px;
    color: #94A3B8;
    box-shadow: none;
}
button.legion-mode-tile:hover {
    background-color: #141B26;
    border-color: #38465C;
    color: #F1F5F9;
}
button.legion-mode-tile.active {
    background-color: #0F2A36;
    border: 1.5px solid #22D3EE;
    color: #F1F5F9;
}
button.legion-mode-tile.legion {
    background-color: #3A1422;
    border: 1.5px solid #E11D48;
    color: #F1F5F9;
}
.legion-mode-title {
    font-family: "Space Grotesk", "Ubuntu", sans-serif;
    font-weight: 700;
    font-size: 15px;
    color: #F1F5F9;
}
.legion-mode-meta {
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-size: 11px;
    color: #94A3B8;
}

/* Compact Stepper Buttons for Fan Speed / Curve / Table */
button.legion-step-btn {
    background-color: #0D1118;
    border: 1px solid #38465C;
    border-radius: 7px;
    padding: 4px 10px;
    min-width: 32px;
    min-height: 28px;
    color: #F1F5F9;
    font-family: "JetBrains Mono", "Ubuntu Mono", monospace;
    font-weight: 700;
    font-size: 12px;
    box-shadow: none;
}
button.legion-step-btn:hover {
    background-color: #1E2634;
    border-color: #22D3EE;
    color: #22D3EE;
}

/* Switches & Scales & ProgressBars */
switch {
    background-color: #0D1118;
    border: 1px solid #38465C;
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
    background-color: #0A0D12;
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
    background-color: #8B5CF6;
}
scale.legion-crimson highlight {
    background-color: #E11D48;
}
scale slider {
    background-color: #F1F5F9;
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
    background-color: #8B5CF6;
}
progressbar.crimson progress {
    background-color: #E11D48;
}

.legion-toast {
    background-color: #171D28;
    border: 1px solid #263040;
    border-radius: 10px;
    padding: 8px 14px;
}
.legion-toast.err {
    background-color: #3A1422;
    border-color: #E11D48;
}
.legion-cyan-text { color: #22D3EE; }
.legion-emerald-text { color: #10B981; }
.legion-amber-text { color: #F59E0B; }
.legion-crimson-text { color: #FB7185; }
"""
