from __future__ import annotations

import json
import math
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import __version__
from .backend import has_display, is_antigravity_gui_running, is_termux
from .quota import QuotaEntry, load_quota_entries, short_plan_label
from .store import ProfileInfo, ProfileStore, suggest_profile_name

WIDGET_WIDTH = 332
DEFAULT_MARGIN = 22
MAX_OTHER_SCROLL_H = 190

CONFIG_DIR = Path(os.environ.get("AGM_HOME", str(Path.home() / ".config" / "agm")))
STATE_FILE = CONFIG_DIR / "widget.json"
PID_FILE = CONFIG_DIR / "widget.pid"
AUTOSTART_DIR = Path.home() / ".config" / "autostart"
AUTOSTART_FILE = AUTOSTART_DIR / "agm-widget.desktop"

_LOGO_GRID = [
    "....OO....",
    "...YOOR...",
    "..LYOORR..",
    "..GGTVPP..",
    ".GGCB.VM..",
    ".GTC...BD.",
    "SS......BD",
    "SS......BD",
]

_LOGO_RGB: Dict[str, Tuple[float, float, float]] = {
    "O": (1.00, 0.53, 0.00),
    "Y": (1.00, 0.84, 0.00),
    "R": (1.00, 0.37, 0.37),
    "P": (1.00, 0.37, 0.53),
    "L": (0.69, 1.00, 0.19),
    "G": (0.37, 1.00, 0.37),
    "T": (0.00, 1.00, 0.69),
    "C": (0.00, 0.84, 1.00),
    "V": (0.69, 0.53, 1.00),
    "M": (0.84, 0.37, 1.00),
    "B": (0.00, 0.69, 1.00),
    "D": (0.00, 0.53, 1.00),
    "S": (0.37, 0.69, 1.00),
}

OPACITY_PRESETS: Dict[str, float] = {
    "solid": 0.97,
    "translucent": 0.90,
    "glass": 0.78,
}


def _agm_executable() -> str:
    found = shutil.which("agm")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / "agm"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return str(Path(__file__).resolve().parent.parent / "agm")


def is_widget_available() -> Tuple[bool, str]:
    if is_termux():
        return False, "Desktop widget is only available on Linux desktops (not Termux)."
    if not has_display():
        return False, "No graphical display detected (DISPLAY/WAYLAND_DISPLAY is unset)."
    try:
        import gi

        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk  # noqa: F401
    except Exception as exc:
        return (
            False,
            f"GTK 3 (python3-gi) is required for the desktop widget ({exc}).\n"
            "Install it with: sudo apt install python3-gi gir1.2-gtk-3.0",
        )
    return True, "ok"


def _pid_is_agm_widget(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    cmdline_path = Path(f"/proc/{pid}/cmdline")
    if cmdline_path.is_file():
        try:
            raw = cmdline_path.read_bytes().decode("utf-8", errors="ignore")
            return "widget" in raw and "agm" in raw
        except OSError:
            pass
    return True


def is_widget_running() -> Optional[int]:
    if not PID_FILE.is_file():
        return None
    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except Exception:
        return None
    if _pid_is_agm_widget(pid):
        return pid
    try:
        PID_FILE.unlink()
    except OSError:
        pass
    return None


def start_widget_background() -> Tuple[bool, str]:
    ok, reason = is_widget_available()
    if not ok:
        return False, reason

    existing = is_widget_running()
    if existing is not None:
        return True, f"Desktop widget is already running (PID {existing})."

    agm_exe = _agm_executable()
    log_dir = CONFIG_DIR
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "widget.log"

    env = os.environ.copy()
    with open(log_path, "ab") as log_f:
        proc = subprocess.Popen(
            [sys.executable, agm_exe, "widget", "--foreground"],
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=log_f,
            start_new_session=True,
            close_fds=True,
            env=env,
        )

    deadline = time.time() + 2.5
    while time.time() < deadline:
        if proc.poll() is not None:
            return False, f"Widget exited early (check {log_path})."
        pid = is_widget_running()
        if pid is not None:
            return True, f"Desktop widget started (PID {pid})."
        time.sleep(0.08)

    if proc.poll() is None:
        return True, f"Desktop widget started (PID {proc.pid})."
    return False, f"Widget failed to start (check {log_path})."


def stop_widget() -> Tuple[bool, str]:
    pid = is_widget_running()
    if pid is None:
        return False, "Desktop widget is not running."

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        return False, f"Could not stop widget (PID {pid}): {exc}"

    deadline = time.time() + 2.5
    while time.time() < deadline:
        if not _pid_is_agm_widget(pid):
            break
        time.sleep(0.06)
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    try:
        if PID_FILE.is_file():
            PID_FILE.unlink()
    except OSError:
        pass
    return True, f"Stopped desktop widget (PID {pid})."


def restart_widget() -> Tuple[bool, str]:
    if is_widget_running() is not None:
        stop_widget()
    return start_widget_background()


def is_autostart_enabled() -> bool:
    return AUTOSTART_FILE.is_file()


def set_autostart(enabled: bool) -> Tuple[bool, str]:
    if enabled:
        ok, reason = is_widget_available()
        if not ok:
            return False, reason
        AUTOSTART_DIR.mkdir(parents=True, exist_ok=True)
        agm_exe = _agm_executable()
        exec_line = f"{shlex.quote(sys.executable)} {shlex.quote(agm_exe)} widget --foreground"
        content = (
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=AGM Quota Widget\n"
            "Comment=Antigravity Manager desktop quota widget\n"
            f"Exec={exec_line}\n"
            "Terminal=false\n"
            "Categories=Utility;\n"
            "X-GNOME-Autostart-enabled=true\n"
            "X-GNOME-Autostart-Delay=2\n"
        )
        AUTOSTART_FILE.write_text(content, encoding="utf-8")
        return True, f"Enabled autostart → {AUTOSTART_FILE}"

    if AUTOSTART_FILE.is_file():
        try:
            AUTOSTART_FILE.unlink()
        except OSError as exc:
            return False, f"Failed to remove {AUTOSTART_FILE}: {exc}"
        return True, "Disabled widget autostart."
    return True, "Widget autostart was already disabled."


def _load_widget_state() -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "x": None,
        "y": None,
        "locked": False,
        "compact": False,
        "layer": "desktop",  # "desktop" (keep below) or "above" (pinned on top)
        "style": "translucent",  # "solid" | "translucent" | "glass"
    }
    if not STATE_FILE.is_file():
        return defaults
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults.update(data)
    except Exception:
        pass
    return defaults


def _save_widget_state(state: Dict[str, Any]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def _find_open_agm_terminal_cmd(agm_cmd: str) -> Optional[List[str]]:
    env_term = os.environ.get("TERMINAL", "").strip()
    candidates: List[Tuple[str, List[str]]] = []
    if env_term:
        candidates.append((env_term, ["-e", agm_cmd]))

    candidates.extend(
        [
            (
                "xfce4-terminal",
                ["--geometry=94x27", "--title=AGM", "-e", agm_cmd],
            ),
            ("kitty", ["--title", "AGM", agm_cmd]),
            ("alacritty", ["-t", "AGM", "-e", agm_cmd]),
            ("gnome-terminal", ["--title=AGM", "--", agm_cmd]),
            ("konsole", ["-p", "tabtitle=AGM", "-e", agm_cmd]),
            ("mate-terminal", ["--title=AGM", "-e", agm_cmd]),
            ("tilix", ["-t", "AGM", "-e", agm_cmd]),
            ("wezterm", ["start", "--", agm_cmd]),
            ("foot", ["-T", "AGM", agm_cmd]),
            ("x-terminal-emulator", ["-e", agm_cmd]),
            ("xterm", ["-T", "AGM", "-e", agm_cmd]),
        ]
    )

    seen = set()
    for bin_name, args in candidates:
        if bin_name in seen:
            continue
        seen.add(bin_name)
        path = shutil.which(bin_name)
        if path:
            return [path, *args]
    return None


def launch_agm_in_terminal() -> Tuple[bool, str]:
    agm_exe = _agm_executable()
    cmd = _find_open_agm_terminal_cmd(agm_exe)
    if not cmd:
        return False, "No terminal emulator found in PATH."
    env = os.environ.copy()
    local_bin = str(Path.home() / ".local" / "bin")
    path_parts = env.get("PATH", "").split(":") if env.get("PATH") else []
    if local_bin not in path_parts:
        env["PATH"] = f"{local_bin}:{env.get('PATH', '')}" if env.get("PATH") else local_bin
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=env,
        )
        return True, "Opened AGM."
    except Exception as exc:
        return False, f"Failed to launch terminal: {exc}"


def _pct_rgb(pct: int) -> Tuple[float, float, float]:
    if pct >= 50:
        return (0.29, 0.87, 0.50)  # #4ade80
    if pct >= 20:
        return (0.98, 0.80, 0.08)  # #facc15
    return (0.97, 0.44, 0.44)  # #f87171


def _pct_hex(pct: int) -> str:
    if pct >= 50:
        return "#4ade80"
    if pct >= 20:
        return "#facc15"
    return "#f87171"


def _group_quota_entries(quota_dict: Optional[dict]) -> List[Tuple[str, List[QuotaEntry]]]:
    entries = load_quota_entries(quota_dict)
    if not entries:
        return []
    grouped: Dict[str, List[QuotaEntry]] = {}
    for ent in entries:
        grouped.setdefault(ent.short_group(), []).append(ent)

    win_order = {"5h": 0, "24h": 1, "7d": 2}
    grp_order = {"Gemini": 0, "Claude/GPT": 1}

    ordered: List[Tuple[str, List[QuotaEntry]]] = []
    for grp in sorted(grouped.keys(), key=lambda g: (grp_order.get(g, 99), g)):
        wins = sorted(
            grouped[grp],
            key=lambda e: (win_order.get(e.short_window(), 99), e.short_window()),
        )
        ordered.append((grp, wins))
    return ordered


def _format_synced_human(fetched_at: str) -> str:
    if not fetched_at:
        return "Not synced"
    try:
        dt = datetime.strptime(fetched_at, "%Y-%m-%d %H:%M")
        now = datetime.now()
        delta_sec = int((now - dt).total_seconds())
        if delta_sec < 60:
            return "Synced just now"
        if delta_sec < 3600:
            return f"Synced {delta_sec // 60}m ago"
        if dt.date() == now.date():
            return f"Synced {dt.strftime('%H:%M')}"
        return f"Synced {dt.strftime('%b %d %H:%M')}"
    except Exception:
        return f"Synced {fetched_at}"


def _display_account_title(prof: ProfileInfo) -> Tuple[str, str]:
    if prof.email:
        prefix = suggest_profile_name(prof.email)
        if prof.name == prefix:
            return prof.name, prof.email
        return prof.name, prof.email
    return prof.name, f"id:{prof.fingerprint[:8]}" if prof.fingerprint else ""


def _compact_pair_markup(tag: str, wins: List[QuotaEntry]) -> str:
    by_w = {e.short_window(): e for e in wins}
    e5 = by_w.get("5h")
    e7 = by_w.get("7d")
    if e5 is not None and e7 is not None:
        return (
            f"<span foreground='#6b7280'>{tag}</span> "
            f"<span foreground='{_pct_hex(e5.remaining_pct)}' weight='semibold'>{e5.remaining_pct}</span>"
            f"<span foreground='#4b5563'>/</span>"
            f"<span foreground='{_pct_hex(e7.remaining_pct)}' weight='semibold'>{e7.remaining_pct}</span>"
        )
    ent = e5 or e7 or (wins[0] if wins else None)
    if ent is not None:
        return (
            f"<span foreground='#6b7280'>{tag}</span> "
            f"<span foreground='{_pct_hex(ent.remaining_pct)}' weight='semibold'>{ent.remaining_pct}%</span>"
        )
    return f"<span foreground='#6b7280'>{tag} --</span>"


def _draw_rounded_rect(cr, x: float, y: float, w: float, h: float, r: float) -> None:
    r = min(r, w / 2.0, h / 2.0)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def run_widget_foreground(store: ProfileStore) -> int:
    ok, reason = is_widget_available()
    if not ok:
        print(f"Error: {reason}", file=sys.stderr)
        return 1

    existing = is_widget_running()
    if existing is not None and existing != os.getpid():
        print(f"AGM widget is already running (PID {existing}).")
        return 0

    import cairo
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, Gio, GLib, Gtk, Pango

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    css = b"""
    window.agm-widget {
        background-color: transparent;
        color: #f1f5f9;
        font-family: "Ubuntu", "Cantarell", "Noto Sans", sans-serif;
    }

    .agm-title {
        font-size: 13px;
        font-weight: 700;
        color: #f8fafc;
        letter-spacing: 0.5px;
    }

    .agm-ver {
        font-size: 9.5px;
        font-weight: 500;
        color: #5b667a;
    }

    window.agm-widget button.agm-icon-btn {
        background-image: none;
        background-color: rgba(255, 255, 255, 0.05);
        border: 1px solid rgba(255, 255, 255, 0.085);
        border-radius: 8px;
        color: #cbd5e1;
        margin: 0;
        padding: 0 8px;
        min-height: 26px;
        min-width: 26px;
        font-size: 11px;
        font-weight: 600;
        box-shadow: none;
        text-shadow: none;
        -gtk-icon-shadow: none;
        transition: background-color 120ms ease, border-color 120ms ease;
    }

    window.agm-widget button.agm-icon-btn.agm-icon-only {
        padding: 0;
        min-width: 26px;
    }

    window.agm-widget button.agm-icon-btn:hover {
        background-color: rgba(255, 255, 255, 0.11);
        border-color: rgba(255, 255, 255, 0.18);
        color: #ffffff;
    }

    window.agm-widget button.agm-icon-btn:active {
        background-color: rgba(122, 162, 247, 0.22);
        border-color: rgba(122, 162, 247, 0.45);
    }

    window.agm-widget button.agm-icon-btn:disabled {
        opacity: 0.45;
    }

    .agm-divider {
        background-color: rgba(255, 255, 255, 0.065);
        min-height: 1px;
    }

    .agm-hero-card {
        background-color: rgba(255, 255, 255, 0.038);
        border: 1px solid rgba(255, 255, 255, 0.08);
        border-radius: 12px;
        padding: 11px 13px 12px 13px;
    }

    .agm-acct-name {
        font-size: 12.5px;
        font-weight: 700;
        color: #f8fafc;
    }

    .agm-acct-email {
        font-size: 10.5px;
        color: #7c879b;
    }

    .agm-plan-pill {
        border-radius: 999px;
        padding: 1px 8px;
        font-size: 9.5px;
        font-weight: 700;
        letter-spacing: 0.3px;
    }

    .agm-plan-pro {
        background-color: rgba(122, 162, 247, 0.15);
        border: 1px solid rgba(122, 162, 247, 0.32);
        color: #93b4fb;
    }

    .agm-plan-ultra {
        background-color: rgba(192, 132, 252, 0.15);
        border: 1px solid rgba(192, 132, 252, 0.34);
        color: #d8b4fe;
    }

    .agm-plan-free {
        background-color: rgba(148, 163, 184, 0.12);
        border: 1px solid rgba(148, 163, 184, 0.22);
        color: #94a3b8;
    }

    .agm-plan-other {
        background-color: rgba(103, 232, 249, 0.14);
        border: 1px solid rgba(103, 232, 249, 0.30);
        color: #67e8f9;
    }

    .agm-group-hdr {
        font-size: 10.5px;
        font-weight: 600;
        color: #cbd5e1;
        letter-spacing: 0.15px;
    }

    .agm-win-lbl {
        font-family: "Ubuntu Mono", "DejaVu Sans Mono", monospace;
        font-size: 10.5px;
        font-weight: 600;
        color: #707b90;
    }

    .agm-pct-lbl {
        font-family: "Ubuntu Mono", "DejaVu Sans Mono", monospace;
        font-size: 11px;
        font-weight: 700;
    }

    .agm-reset-lbl {
        font-family: "Ubuntu Mono", "DejaVu Sans Mono", monospace;
        font-size: 10px;
        color: #6f7a8f;
    }

    .agm-section-lbl {
        font-size: 9.5px;
        font-weight: 700;
        color: #606b80;
        letter-spacing: 0.8px;
    }

    .agm-section-count {
        font-family: "Ubuntu Mono", "DejaVu Sans Mono", monospace;
        font-size: 9.5px;
        font-weight: 700;
        color: #7c879b;
        background-color: rgba(255, 255, 255, 0.055);
        border-radius: 999px;
        padding: 0 6px;
    }

    window.agm-widget button.agm-other-btn {
        background-image: none;
        background-color: rgba(255, 255, 255, 0.026);
        border: 1px solid rgba(255, 255, 255, 0.055);
        border-radius: 9px;
        margin: 0;
        padding: 4px 10px;
        min-height: 28px;
        color: #cbd5e1;
        box-shadow: none;
        text-shadow: none;
        -gtk-icon-shadow: none;
        transition: background-color 120ms ease, border-color 120ms ease;
    }

    window.agm-widget button.agm-other-btn:hover {
        background-color: rgba(255, 255, 255, 0.075);
        border-color: rgba(255, 255, 255, 0.13);
    }

    window.agm-widget button.agm-other-btn.expanded {
        background-color: rgba(122, 162, 247, 0.09);
        border-color: rgba(122, 162, 247, 0.28);
    }

    .agm-other-name {
        font-size: 11.5px;
        font-weight: 600;
        color: #d6deeb;
    }

    .agm-other-quota {
        font-family: "Ubuntu Mono", "DejaVu Sans Mono", monospace;
        font-size: 10.5px;
    }

    .agm-detail-card {
        background-color: rgba(255, 255, 255, 0.03);
        border: 1px solid rgba(255, 255, 255, 0.07);
        border-radius: 10px;
        padding: 9px 11px;
    }

    window.agm-widget button.agm-switch-btn {
        background-image: none;
        background-color: rgba(122, 162, 247, 0.16);
        border: 1px solid rgba(122, 162, 247, 0.36);
        border-radius: 7px;
        color: #bfdbfe;
        margin: 0;
        padding: 2px 10px;
        font-size: 10.5px;
        font-weight: 600;
        min-height: 22px;
        box-shadow: none;
        text-shadow: none;
    }

    window.agm-widget button.agm-switch-btn:hover {
        background-color: rgba(122, 162, 247, 0.28);
        color: #ffffff;
    }

    window.agm-widget button.agm-open-btn {
        background-image: linear-gradient(180deg, rgba(122, 162, 247, 0.24), rgba(96, 138, 232, 0.15));
        background-color: transparent;
        border: 1px solid rgba(122, 162, 247, 0.38);
        border-radius: 10px;
        color: #eef4ff;
        margin: 0;
        padding: 0 12px;
        min-height: 32px;
        font-size: 12px;
        font-weight: 600;
        letter-spacing: 0.2px;
        box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.10);
        text-shadow: none;
        -gtk-icon-shadow: none;
        transition: background-color 120ms ease, border-color 120ms ease;
    }

    window.agm-widget button.agm-open-btn:hover {
        background-image: linear-gradient(180deg, rgba(122, 162, 247, 0.34), rgba(96, 138, 232, 0.24));
        border-color: rgba(147, 180, 251, 0.62);
        color: #ffffff;
    }

    window.agm-widget button.agm-open-btn:active {
        background-image: none;
        background-color: rgba(122, 162, 247, 0.40);
    }

    .agm-status-lbl {
        font-size: 10px;
        color: #6b768c;
    }

    .agm-status-ok {
        color: #4ade80;
    }

    .agm-status-info {
        color: #7aa2f7;
    }

    .agm-status-warn {
        color: #facc15;
    }

    .agm-status-err {
        color: #f87171;
    }

    .agm-empty-lbl {
        font-size: 11px;
        color: #8a92a2;
    }

    scrolledwindow.agm-scroll,
    scrolledwindow.agm-scroll viewport {
        background: transparent;
        border: none;
    }

    scrolledwindow.agm-scroll scrollbar slider {
        background-color: rgba(255, 255, 255, 0.16);
        border-radius: 999px;
        min-width: 4px;
    }

    menu.agm-menu {
        background-color: #141722;
        border: 1px solid rgba(255, 255, 255, 0.11);
        border-radius: 10px;
        padding: 4px;
        color: #e2e8f0;
    }

    menu.agm-menu menuitem {
        padding: 5px 10px;
        border-radius: 6px;
        font-size: 12px;
    }

    menu.agm-menu menuitem:hover {
        background-color: rgba(122, 162, 247, 0.22);
        color: #ffffff;
    }
    """

    provider = Gtk.CssProvider()
    provider.load_from_data(css)
    Gtk.StyleContext.add_provider_for_screen(
        Gdk.Screen.get_default(),
        provider,
        Gtk.STYLE_PROVIDER_PRIORITY_USER,
    )

    class LogoMark(Gtk.DrawingArea):
        def __init__(self) -> None:
            super().__init__()
            self.set_size_request(20, 16)
            self.set_valign(Gtk.Align.CENTER)
            self.connect("draw", self._on_draw)

        def _on_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            rows = len(_LOGO_GRID)
            cols = len(_LOGO_GRID[0])
            cell = min(alloc.width / cols, alloc.height / rows)
            ox = (alloc.width - cols * cell) / 2.0
            oy = (alloc.height - rows * cell) / 2.0
            for r, row in enumerate(_LOGO_GRID):
                for c, ch in enumerate(row):
                    rgb = _LOGO_RGB.get(ch)
                    if rgb is None:
                        continue
                    cr.set_source_rgb(*rgb)
                    cr.rectangle(ox + c * cell, oy + r * cell, cell + 0.15, cell + 0.15)
                    cr.fill()
            return False

    class RefreshIcon(Gtk.DrawingArea):
        def __init__(self, size: int = 13) -> None:
            super().__init__()
            self.icon_size = size
            self.angle = 0.0
            self.set_size_request(size, size)
            self.set_valign(Gtk.Align.CENTER)
            self.set_halign(Gtk.Align.CENTER)
            self.connect("draw", self._on_draw)

        def set_angle(self, angle: float) -> None:
            self.angle = angle
            self.queue_draw()

        def _on_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            cx = alloc.width / 2.0
            cy = alloc.height / 2.0
            rad = min(alloc.width, alloc.height) * 0.38
            cr.save()
            cr.translate(cx, cy)
            cr.rotate(self.angle)
            cr.set_line_width(1.55)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_source_rgba(0.84, 0.88, 0.94, 0.92)
            # Open 290-degree arc
            start_a = -math.pi * 0.30
            end_a = math.pi * 1.32
            cr.arc(0, 0, rad, start_a, end_a)
            cr.stroke()
            # Crisp arrowhead at start_a
            ax = math.cos(start_a) * rad
            ay = math.sin(start_a) * rad
            cr.move_to(ax - 3.0, ay - 0.5)
            cr.line_to(ax + 0.5, ay + 0.5)
            cr.line_to(ax - 0.3, ay - 3.2)
            cr.stroke()
            cr.restore()
            return False

    class MenuDotsIcon(Gtk.DrawingArea):
        def __init__(self, size: int = 14) -> None:
            super().__init__()
            self.set_size_request(size, size)
            self.set_valign(Gtk.Align.CENTER)
            self.set_halign(Gtk.Align.CENTER)
            self.connect("draw", self._on_draw)

        def _on_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            cx = alloc.width / 2.0
            cy = alloc.height / 2.0
            cr.set_source_rgba(0.80, 0.85, 0.92, 0.88)
            for dx in (-4.2, 0.0, 4.2):
                cr.arc(cx + dx, cy, 1.25, 0, 2 * math.pi)
                cr.fill()
            return False

    class TerminalIcon(Gtk.DrawingArea):
        def __init__(self, size: int = 13) -> None:
            super().__init__()
            self.set_size_request(size, size)
            self.set_valign(Gtk.Align.CENTER)
            self.connect("draw", self._on_draw)

        def _on_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            w, h = float(alloc.width), float(alloc.height)
            cy = h / 2.0
            cr.set_line_width(1.6)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_source_rgba(0.68, 0.80, 1.0, 0.96)
            # ">" prompt
            cr.move_to(1.8, cy - 3.3)
            cr.line_to(5.4, cy)
            cr.line_to(1.8, cy + 3.3)
            cr.stroke()
            # "_" cursor
            cr.move_to(7.2, cy + 3.2)
            cr.line_to(w - 1.5, cy + 3.2)
            cr.stroke()
            return False

    class ChevronIcon(Gtk.DrawingArea):
        def __init__(self, expanded: bool = False) -> None:
            super().__init__()
            self.expanded = expanded
            self.set_size_request(10, 10)
            self.set_valign(Gtk.Align.CENTER)
            self.connect("draw", self._on_draw)

        def _on_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            cx = alloc.width / 2.0
            cy = alloc.height / 2.0
            cr.set_line_width(1.4)
            cr.set_line_cap(cairo.LINE_CAP_ROUND)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.set_source_rgba(0.55, 0.62, 0.74, 0.82)
            if self.expanded:
                cr.move_to(cx - 3.0, cy - 1.5)
                cr.line_to(cx, cy + 1.8)
                cr.line_to(cx + 3.0, cy - 1.5)
            else:
                cr.move_to(cx - 1.4, cy - 3.0)
                cr.line_to(cx + 1.8, cy)
                cr.line_to(cx - 1.4, cy + 3.0)
            cr.stroke()
            return False

    class QuotaBar(Gtk.DrawingArea):
        def __init__(self, pct: int) -> None:
            super().__init__()
            self.pct = max(0, min(100, pct))
            self.set_size_request(82, 8)
            self.set_hexpand(True)
            self.set_valign(Gtk.Align.CENTER)
            self.connect("draw", self._on_draw)

        def _on_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            w = max(8, alloc.width)
            h = 5.5
            y = (alloc.height - h) / 2.0
            radius = h / 2.0

            # Track
            _draw_rounded_rect(cr, 0, y, w, h, radius)
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.08)
            cr.fill()

            # Fill with subtle horizontal gradient
            if self.pct > 0:
                fill_w = max(h, w * (self.pct / 100.0))
                r, g, b = _pct_rgb(self.pct)
                grad = cairo.LinearGradient(0, y, fill_w, y)
                grad.add_color_stop_rgba(0.0, r * 0.82, g * 0.88, b * 0.88, 0.92)
                grad.add_color_stop_rgba(1.0, min(1.0, r * 1.05), min(1.0, g * 1.05), min(1.0, b * 1.05), 0.98)
                _draw_rounded_rect(cr, 0, y, fill_w, h, radius)
                cr.set_source(grad)
                cr.fill()
            return False

    class StatusDot(Gtk.DrawingArea):
        def __init__(self, color_rgb: Tuple[float, float, float], size: int = 8) -> None:
            super().__init__()
            self.color_rgb = color_rgb
            self.dot_size = size
            self.set_size_request(size + 2, size + 2)
            self.set_valign(Gtk.Align.CENTER)
            self.connect("draw", self._on_draw)

        def _on_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            cx = alloc.width / 2.0
            cy = alloc.height / 2.0
            rad = self.dot_size / 2.0
            r, g, b = self.color_rgb
            cr.arc(cx, cy, rad + 1.4, 0, 2 * math.pi)
            cr.set_source_rgba(r, g, b, 0.22)
            cr.fill()
            cr.arc(cx, cy, rad, 0, 2 * math.pi)
            cr.set_source_rgba(r, g, b, 0.96)
            cr.fill()
            return False

    class AgmDesktopWidget(Gtk.Window):
        def __init__(self) -> None:
            super().__init__(type=Gtk.WindowType.TOPLEVEL)
            self.store = store
            self.state = _load_widget_state()
            self.profiles: List[ProfileInfo] = []
            self.live_fp: Optional[str] = None
            self.live_email: str = ""
            self.expanded_account: Optional[str] = None
            self.busy: bool = False
            self.status_override: Optional[Tuple[str, str]] = None
            self._status_timer_id: Optional[int] = None
            self._spin_timer_id: Optional[int] = None
            self._spin_idx: int = 0
            self._last_signature: Optional[tuple] = None
            self._ready_to_save_pos: bool = False
            self._file_monitor = None
            self._reload_pending: bool = False

            self._configure_window()
            self._build_ui()
            self._apply_window_layer()
            self._position_window()
            self._setup_watchers()
            self.reload_from_disk(force=True)

            self.show_all()
            self._sync_visibility()
            GLib.timeout_add(500, self._enable_pos_saving)

        def _configure_window(self) -> None:
            self.set_title("AGM Quota Widget")
            self.set_wmclass("agm-widget", "AGMWidget")
            self.get_style_context().add_class("agm-widget")
            self.set_decorated(False)
            self.set_resizable(False)
            self.set_size_request(WIDGET_WIDTH, -1)
            self.set_skip_taskbar_hint(True)
            self.set_skip_pager_hint(True)
            self.set_type_hint(Gdk.WindowTypeHint.NORMAL)
            self.stick()
            self.set_app_paintable(True)

            screen = self.get_screen()
            visual = screen.get_rgba_visual()
            if visual is not None and screen.is_composited():
                self.set_visual(visual)

            self.add_events(
                Gdk.EventMask.BUTTON_PRESS_MASK
                | Gdk.EventMask.BUTTON_RELEASE_MASK
                | Gdk.EventMask.POINTER_MOTION_MASK
            )
            self.connect("draw", self._on_window_draw)
            self.connect("button-press-event", self._on_header_button_press)
            self.connect("configure-event", self._on_configure)
            self.connect("delete-event", self._on_close)

        def _enable_pos_saving(self) -> bool:
            self._ready_to_save_pos = True
            return False

        def _apply_window_layer(self) -> None:
            layer = self.state.get("layer", "desktop")
            if layer == "above":
                self.set_keep_below(False)
                self.set_keep_above(True)
            else:
                self.set_keep_above(False)
                self.set_keep_below(True)
            self.stick()

        def _get_workarea(self) -> Tuple[int, int, int, int]:
            display = Gdk.Display.get_default()
            if display is not None:
                mon = display.get_primary_monitor() or display.get_monitor(0)
                if mon is not None:
                    wa = mon.get_workarea()
                    if wa.width > 0 and wa.height > 0:
                        return wa.x, wa.y, wa.width, wa.height
                    geom = mon.get_geometry()
                    return geom.x, geom.y, geom.width, geom.height
            screen = self.get_screen()
            return 0, 0, screen.get_width(), screen.get_height()

        def _position_window(self, reset: bool = False) -> None:
            wx, wy, ww, wh = self._get_workarea()
            x = None if reset else self.state.get("x")
            y = None if reset else self.state.get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                tx = max(wx, min(int(x), wx + ww - WIDGET_WIDTH))
                ty = max(wy, min(int(y), wy + wh - 120))
            else:
                tx = wx + ww - WIDGET_WIDTH - DEFAULT_MARGIN
                ty = wy + DEFAULT_MARGIN
            self.move(tx, ty)
            if reset:
                self.state["x"] = tx
                self.state["y"] = ty
                _save_widget_state(self.state)

        def _on_configure(self, _widget, event) -> bool:
            if not self._ready_to_save_pos or not self.get_mapped():
                return False
            # Persist moved position once realized & settled
            if event.x != self.state.get("x") or event.y != self.state.get("y"):
                self.state["x"] = int(event.x)
                self.state["y"] = int(event.y)
                _save_widget_state(self.state)
            return False

        def _on_window_draw(self, widget, cr) -> bool:
            alloc = widget.get_allocation()
            w, h = float(alloc.width), float(alloc.height)
            screen = self.get_screen()
            composited = screen is not None and screen.is_composited()

            cr.save()
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_rgba(0, 0, 0, 0)
            cr.paint()
            cr.restore()

            style_key = self.state.get("style", "translucent")
            alpha = OPACITY_PRESETS.get(style_key, 0.90) if composited else 1.0
            radius = 16.0 if composited else 0.0

            # Outer rounded card fill with subtle vertical surface gradient
            _draw_rounded_rect(cr, 0.5, 0.5, w - 1.0, h - 1.0, radius)
            grad = cairo.LinearGradient(0, 0, 0, h)
            grad.add_color_stop_rgba(0.0, 0.082, 0.094, 0.133, alpha)
            grad.add_color_stop_rgba(1.0, 0.055, 0.063, 0.094, min(1.0, alpha + 0.03))
            cr.set_source(grad)
            cr.fill_preserve()

            # Crisp outer hairline border
            cr.set_line_width(1.0)
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.11)
            cr.stroke()

            # Faint top highlight sheen
            if composited and w > 40:
                cr.save()
                _draw_rounded_rect(cr, 1.0, 1.0, w - 2.0, h - 2.0, max(0.0, radius - 1.0))
                cr.clip()
                sheen = cairo.LinearGradient(0, 0, w, 0)
                sheen.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 0.0)
                sheen.add_color_stop_rgba(0.3, 1.0, 1.0, 1.0, 0.11)
                sheen.add_color_stop_rgba(0.7, 1.0, 1.0, 1.0, 0.11)
                sheen.add_color_stop_rgba(1.0, 1.0, 1.0, 1.0, 0.0)
                cr.set_source(sheen)
                cr.rectangle(0, 1.0, w, 1.0)
                cr.fill()
                cr.restore()

            return False

        def _on_header_button_press(self, _widget, event) -> bool:
            if event.button == 1 and not self.state.get("locked", False):
                self.begin_move_drag(
                    event.button,
                    int(event.x_root),
                    int(event.y_root),
                    event.time,
                )
                return True
            if event.button == 3:
                self._popup_menu(event)
                return True
            return False

        def _build_ui(self) -> None:
            outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            outer.set_margin_top(13)
            outer.set_margin_bottom(12)
            outer.set_margin_start(14)
            outer.set_margin_end(14)
            self.add(outer)

            # --- Header bar (draggable) ---
            header_eb = Gtk.EventBox()
            header_eb.set_visible_window(False)
            header_eb.connect("button-press-event", self._on_header_button_press)

            header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            header_eb.add(header)

            brand_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            brand_box.pack_start(LogoMark(), False, False, 0)

            title_lbl = Gtk.Label(label="AGM")
            title_lbl.get_style_context().add_class("agm-title")
            title_lbl.set_valign(Gtk.Align.CENTER)
            brand_box.pack_start(title_lbl, False, False, 0)

            ver_lbl = Gtk.Label(label=f"v{__version__}")
            ver_lbl.get_style_context().add_class("agm-ver")
            ver_lbl.set_valign(Gtk.Align.CENTER)
            ver_lbl.set_margin_top(2)
            brand_box.pack_start(ver_lbl, False, False, 0)

            header.pack_start(brand_box, True, True, 0)

            # Action icons on header right
            self.refresh_icon = RefreshIcon(size=13)
            self.btn_refresh = Gtk.Button()
            self.btn_refresh.add(self.refresh_icon)
            self.btn_refresh.get_style_context().add_class("agm-icon-btn")
            self.btn_refresh.get_style_context().add_class("agm-icon-only")
            self.btn_refresh.set_tooltip_text("Refresh active account quota")
            self.btn_refresh.set_can_focus(False)
            self.btn_refresh.connect("clicked", lambda _b: self._do_refresh_active())
            header.pack_start(self.btn_refresh, False, False, 0)

            all_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
            self.refresh_all_icon = RefreshIcon(size=11)
            all_box.pack_start(self.refresh_all_icon, False, False, 0)
            all_box.pack_start(Gtk.Label(label="All"), False, False, 0)
            self.btn_refresh_all = Gtk.Button()
            self.btn_refresh_all.add(all_box)
            self.btn_refresh_all.get_style_context().add_class("agm-icon-btn")
            self.btn_refresh_all.set_tooltip_text("Refresh quotas for all saved accounts")
            self.btn_refresh_all.set_can_focus(False)
            self.btn_refresh_all.connect("clicked", lambda _b: self._do_refresh_all())
            header.pack_start(self.btn_refresh_all, False, False, 0)

            self.btn_menu = Gtk.Button()
            self.btn_menu.add(MenuDotsIcon(size=14))
            self.btn_menu.get_style_context().add_class("agm-icon-btn")
            self.btn_menu.get_style_context().add_class("agm-icon-only")
            self.btn_menu.set_tooltip_text("Widget options")
            self.btn_menu.set_can_focus(False)
            self.btn_menu.connect("clicked", self._on_menu_clicked)
            header.pack_start(self.btn_menu, False, False, 0)

            outer.pack_start(header_eb, False, False, 0)

            # --- Active Account Hero Card ---
            self.hero_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self.hero_box.get_style_context().add_class("agm-hero-card")
            outer.pack_start(self.hero_box, False, False, 0)

            # --- Other Saved Accounts Section ---
            self.other_section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
            other_hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.other_hdr = Gtk.Label(label="OTHER ACCOUNTS", xalign=0.0)
            self.other_hdr.get_style_context().add_class("agm-section-lbl")
            other_hdr_row.pack_start(self.other_hdr, True, True, 0)

            self.other_count_lbl = Gtk.Label(xalign=1.0)
            self.other_count_lbl.get_style_context().add_class("agm-section-count")
            other_hdr_row.pack_end(self.other_count_lbl, False, False, 0)
            self.other_section.pack_start(other_hdr_row, False, False, 0)

            self.other_scroll = Gtk.ScrolledWindow()
            self.other_scroll.get_style_context().add_class("agm-scroll")
            self.other_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            self.other_scroll.set_propagate_natural_height(True)
            self.other_scroll.set_max_content_height(MAX_OTHER_SCROLL_H)

            self.other_list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
            self.other_scroll.add(self.other_list)
            self.other_section.pack_start(self.other_scroll, False, False, 0)
            outer.pack_start(self.other_section, False, False, 0)

            # --- Footer: Primary Open AGM Button + Sync Status ---
            footer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)

            open_inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
            open_inner.set_halign(Gtk.Align.CENTER)
            open_inner.pack_start(TerminalIcon(size=13), False, False, 0)
            open_inner.pack_start(Gtk.Label(label="Open AGM"), False, False, 0)

            self.btn_open = Gtk.Button()
            self.btn_open.add(open_inner)
            self.btn_open.get_style_context().add_class("agm-open-btn")
            self.btn_open.set_tooltip_text("Launch AGM in terminal")
            self.btn_open.set_can_focus(False)
            self.btn_open.connect("clicked", lambda _b: self._do_open_agm())
            footer.pack_start(self.btn_open, False, False, 0)

            meta_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            self.status_lbl = Gtk.Label(xalign=0.0)
            self.status_lbl.get_style_context().add_class("agm-status-lbl")
            self.status_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            meta_row.pack_start(self.status_lbl, True, True, 0)

            self.count_lbl = Gtk.Label(xalign=1.0)
            self.count_lbl.get_style_context().add_class("agm-status-lbl")
            meta_row.pack_end(self.count_lbl, False, False, 0)
            footer.pack_start(meta_row, False, False, 0)

            outer.pack_start(footer, False, False, 0)

        def _make_plan_pill(self, plan: str) -> Optional[Gtk.Label]:
            short = short_plan_label(plan)
            if not short:
                return None
            lbl = Gtk.Label(label=short)
            ctx = lbl.get_style_context()
            ctx.add_class("agm-plan-pill")
            low = short.lower()
            if low == "ultra":
                ctx.add_class("agm-plan-ultra")
            elif low == "pro":
                ctx.add_class("agm-plan-pro")
            elif low == "free":
                ctx.add_class("agm-plan-free")
            else:
                ctx.add_class("agm-plan-other")
            lbl.set_tooltip_text(plan)
            lbl.set_valign(Gtk.Align.CENTER)
            return lbl

        def _build_quota_matrix(
            self, quota_dict: Optional[dict], compact_rows: bool = False
        ) -> Gtk.Box:
            container = Gtk.Box(
                orientation=Gtk.Orientation.VERTICAL,
                spacing=9 if not compact_rows else 7,
            )
            grouped = _group_quota_entries(quota_dict)
            if not grouped:
                empty = Gtk.Label(
                    label="Quota not synced yet — click ↻ to fetch", xalign=0.0
                )
                empty.get_style_context().add_class("agm-empty-lbl")
                container.pack_start(empty, False, False, 0)
                return container

            for grp_name, wins in grouped:
                grp_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)

                grp_lbl = Gtk.Label(label=grp_name, xalign=0.0)
                grp_lbl.get_style_context().add_class("agm-group-hdr")
                grp_lbl.set_margin_bottom(1)
                grp_box.pack_start(grp_lbl, False, False, 0)

                for ent in wins:
                    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)

                    w_lbl = Gtk.Label(label=ent.short_window(), xalign=0.0)
                    w_lbl.get_style_context().add_class("agm-win-lbl")
                    w_lbl.set_width_chars(3)
                    row.pack_start(w_lbl, False, False, 0)

                    row.pack_start(QuotaBar(ent.remaining_pct), True, True, 0)

                    pct_lbl = Gtk.Label(xalign=1.0)
                    pct_lbl.set_markup(
                        f"<span foreground='{_pct_hex(ent.remaining_pct)}'>"
                        f"{ent.remaining_pct:>3}%</span>"
                    )
                    pct_lbl.get_style_context().add_class("agm-pct-lbl")
                    pct_lbl.set_width_chars(4)
                    row.pack_start(pct_lbl, False, False, 0)

                    rst = ent.reset_human() or "—"
                    rst_lbl = Gtk.Label(label=rst, xalign=1.0)
                    rst_lbl.get_style_context().add_class("agm-reset-lbl")
                    rst_lbl.set_width_chars(7)
                    if ent.reset_at and not ent.reset_at.startswith("1970-01-01"):
                        rst_lbl.set_tooltip_text(f"Resets at {ent.reset_at}")
                    row.pack_start(rst_lbl, False, False, 0)

                    grp_box.pack_start(row, False, False, 0)

                container.pack_start(grp_box, False, False, 0)
            return container

        def _clear_box(self, box: Gtk.Box) -> None:
            for child in list(box.get_children()):
                box.remove(child)
                child.destroy()

        def _render_ui(self) -> None:
            self._clear_box(self.hero_box)
            self._clear_box(self.other_list)

            active_prof = next((p for p in self.profiles if p.is_active), None)
            others = [p for p in self.profiles if not p.is_active]

            # --- Render Hero Card ---
            if active_prof is not None:
                title, subtitle = _display_account_title(active_prof)
                ident_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)

                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
                top.pack_start(StatusDot((0.29, 0.87, 0.50), size=8), False, False, 0)

                name_lbl = Gtk.Label(xalign=0.0)
                name_lbl.get_style_context().add_class("agm-acct-name")
                name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                same_prefix = (
                    bool(active_prof.email)
                    and "@" in active_prof.email
                    and active_prof.email.lower().startswith(f"{title.lower()}@")
                )
                if same_prefix:
                    local_part, dom_part = active_prof.email.split("@", 1)
                    name_lbl.set_markup(
                        f"{GLib.markup_escape_text(local_part)}"
                        f"<span foreground='#6b768c' weight='normal'>"
                        f"@{GLib.markup_escape_text(dom_part)}</span>"
                    )
                else:
                    name_lbl.set_text(title)
                if active_prof.email:
                    name_lbl.set_tooltip_text(active_prof.email)
                top.pack_start(name_lbl, True, True, 0)

                pill = self._make_plan_pill(active_prof.plan)
                if pill is not None:
                    top.pack_end(pill, False, False, 0)

                ident_box.pack_start(top, False, False, 0)

                if subtitle and subtitle != title and not same_prefix:
                    sub_lbl = Gtk.Label(label=subtitle, xalign=0.0)
                    sub_lbl.get_style_context().add_class("agm-acct-email")
                    sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                    sub_lbl.set_margin_start(17)
                    ident_box.pack_start(sub_lbl, False, False, 0)

                self.hero_box.pack_start(ident_box, False, False, 0)

                div = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
                div.get_style_context().add_class("agm-divider")
                div.set_margin_top(1)
                div.set_margin_bottom(1)
                self.hero_box.pack_start(div, False, False, 0)

                self.hero_box.pack_start(
                    self._build_quota_matrix(active_prof.quota), False, False, 0
                )

            elif self.live_fp:
                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
                top.pack_start(StatusDot((0.98, 0.80, 0.08), size=8), False, False, 0)
                who = self.live_email or f"id:{self.live_fp[:8]}"
                name_lbl = Gtk.Label(label=who, xalign=0.0)
                name_lbl.get_style_context().add_class("agm-acct-name")
                name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                top.pack_start(name_lbl, True, True, 0)
                self.hero_box.pack_start(top, False, False, 0)

                hint = Gtk.Label(
                    label="Unsaved active session — open AGM to save it.",
                    xalign=0.0,
                )
                hint.get_style_context().add_class("agm-empty-lbl")
                hint.set_line_wrap(True)
                self.hero_box.pack_start(hint, False, False, 0)
            else:
                top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
                top.pack_start(StatusDot((0.97, 0.44, 0.44), size=8), False, False, 0)
                name_lbl = Gtk.Label(label="Not logged in", xalign=0.0)
                name_lbl.get_style_context().add_class("agm-acct-name")
                top.pack_start(name_lbl, True, True, 0)
                self.hero_box.pack_start(top, False, False, 0)

                hint = Gtk.Label(
                    label="Click Open AGM below to sign in or switch accounts.",
                    xalign=0.0,
                )
                hint.get_style_context().add_class("agm-empty-lbl")
                hint.set_line_wrap(True)
                self.hero_box.pack_start(hint, False, False, 0)

            # --- Render Other Saved Accounts ---
            if others and not self.state.get("compact", False):
                self.other_hdr.set_text("OTHER ACCOUNTS")
                self.other_count_lbl.set_text(str(len(others)))
                if self.expanded_account not in {p.name for p in others}:
                    self.expanded_account = None

                for prof in others:
                    is_exp = prof.name == self.expanded_account
                    item_wrap = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

                    btn = Gtk.Button()
                    btn.get_style_context().add_class("agm-other-btn")
                    if is_exp:
                        btn.get_style_context().add_class("expanded")
                    btn.set_can_focus(False)
                    btn.set_tooltip_text(
                        f"{prof.email or prof.name} — click to inspect or switch"
                    )
                    btn.connect(
                        "clicked",
                        lambda _b, pname=prof.name: self._toggle_expand(pname),
                    )

                    row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=7)
                    row.pack_start(StatusDot((0.40, 0.46, 0.56), size=6), False, False, 0)

                    n_lbl = Gtk.Label(label=prof.name, xalign=0.0)
                    n_lbl.get_style_context().add_class("agm-other-name")
                    n_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                    row.pack_start(n_lbl, True, True, 0)

                    grouped = _group_quota_entries(prof.quota)
                    q_parts: List[str] = []
                    for gname, gwins in grouped:
                        tag = "G" if "gemini" in gname.lower() else ("C" if "claude" in gname.lower() else gname[0].upper())
                        q_parts.append(_compact_pair_markup(tag, gwins))
                    q_markup = "  ".join(q_parts) if q_parts else "<span foreground='#64748b'>--</span>"

                    q_lbl = Gtk.Label(xalign=1.0)
                    q_lbl.set_markup(q_markup)
                    q_lbl.get_style_context().add_class("agm-other-quota")
                    row.pack_end(ChevronIcon(expanded=is_exp), False, False, 0)
                    row.pack_end(q_lbl, False, False, 2)

                    btn.add(row)
                    item_wrap.pack_start(btn, False, False, 0)

                    if is_exp:
                        detail = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
                        detail.get_style_context().add_class("agm-detail-card")

                        d_top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                        sub = prof.email or prof.name
                        d_email = Gtk.Label(label=sub, xalign=0.0)
                        d_email.get_style_context().add_class("agm-acct-email")
                        d_email.set_ellipsize(Pango.EllipsizeMode.END)
                        d_top.pack_start(d_email, True, True, 0)

                        pill = self._make_plan_pill(prof.plan)
                        if pill is not None:
                            d_top.pack_end(pill, False, False, 0)
                        detail.pack_start(d_top, False, False, 0)

                        detail.pack_start(
                            self._build_quota_matrix(prof.quota, compact_rows=True),
                            False,
                            False,
                            0,
                        )

                        d_foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                        synced_s = _format_synced_human((prof.quota or {}).get("fetched_at", ""))
                        s_lbl = Gtk.Label(label=synced_s, xalign=0.0)
                        s_lbl.get_style_context().add_class("agm-status-lbl")
                        d_foot.pack_start(s_lbl, True, True, 0)

                        sw_btn = Gtk.Button(label="Switch here")
                        sw_btn.get_style_context().add_class("agm-switch-btn")
                        sw_btn.set_can_focus(False)
                        sw_btn.set_sensitive(not self.busy)
                        sw_btn.connect(
                            "clicked",
                            lambda _b, pname=prof.name: self._do_switch_account(pname),
                        )
                        d_foot.pack_end(sw_btn, False, False, 0)
                        detail.pack_start(d_foot, False, False, 0)

                        item_wrap.pack_start(detail, False, False, 0)

                    self.other_list.pack_start(item_wrap, False, False, 0)

            self.hero_box.show_all()
            self.other_list.show_all()
            self._sync_visibility()
            self._update_status_bar()
            GLib.idle_add(self._shrink_to_natural_height)

        def _shrink_to_natural_height(self) -> bool:
            self.resize(WIDGET_WIDTH, 1)
            return False

        def _sync_visibility(self) -> None:
            has_multi = len(self.profiles) > 1
            self.btn_refresh_all.set_visible(has_multi)
            others = [p for p in self.profiles if not p.is_active]
            show_others = bool(others) and not self.state.get("compact", False)
            self.other_section.set_visible(show_others)

        def _update_status_bar(self) -> None:
            ctx = self.status_lbl.get_style_context()
            for cls in ("agm-status-ok", "agm-status-info", "agm-status-warn", "agm-status-err"):
                ctx.remove_class(cls)

            if self.status_override is not None:
                text, kind = self.status_override
                self.status_lbl.set_text(text)
                if kind:
                    ctx.add_class(f"agm-status-{kind}")
            else:
                active_prof = next((p for p in self.profiles if p.is_active), None)
                fetched = (active_prof.quota or {}).get("fetched_at", "") if active_prof else ""
                self.status_lbl.set_text(_format_synced_human(fetched))

            n = len(self.profiles)
            self.count_lbl.set_text(f"{n} account{'s' if n != 1 else ''}")

        def _set_status(
            self, text: str, kind: str = "info", auto_clear_sec: float = 0.0
        ) -> None:
            if self._status_timer_id is not None:
                GLib.source_remove(self._status_timer_id)
                self._status_timer_id = None
            self.status_override = (text, kind)
            self._update_status_bar()
            if auto_clear_sec > 0:
                self._status_timer_id = GLib.timeout_add(
                    int(auto_clear_sec * 1000), self._clear_status_override
                )

        def _clear_status_override(self) -> bool:
            self._status_timer_id = None
            self.status_override = None
            self._update_status_bar()
            return False

        def _set_busy(self, is_busy: bool) -> None:
            self.busy = is_busy
            self.btn_refresh.set_sensitive(not is_busy)
            self.btn_refresh_all.set_sensitive(not is_busy)
            if is_busy:
                if self._spin_timer_id is None:
                    self._spin_idx = 0
                    self._spin_timer_id = GLib.timeout_add(40, self._tick_spinner)
            else:
                if self._spin_timer_id is not None:
                    GLib.source_remove(self._spin_timer_id)
                    self._spin_timer_id = None
                self.refresh_icon.set_angle(0.0)
                self.refresh_all_icon.set_angle(0.0)

        def _tick_spinner(self) -> bool:
            angle = (self._spin_idx * 0.28) % (2 * math.pi)
            self.refresh_icon.set_angle(angle)
            self.refresh_all_icon.set_angle(angle)
            self._spin_idx += 1
            return True

        def _toggle_expand(self, pname: str) -> None:
            if self.expanded_account == pname:
                self.expanded_account = None
            else:
                self.expanded_account = pname
            self._render_ui()

        def _do_open_agm(self) -> None:
            ok, msg = launch_agm_in_terminal()
            if ok:
                self._set_status("Opened AGM terminal", "ok", auto_clear_sec=2.5)
            else:
                self._set_status(msg, "err", auto_clear_sec=5.0)

        def _do_switch_account(self, pname: str) -> None:
            if self.busy:
                return
            try:
                self.store.switch_to(pname)
                self.expanded_account = None
                self.reload_from_disk(force=True)
                hint = " · restart GUI" if is_antigravity_gui_running() else ""
                self._set_status(f"Switched to {pname}{hint}", "ok", auto_clear_sec=4.0)
            except Exception as exc:
                self._set_status(f"Switch failed: {exc}", "err", auto_clear_sec=5.0)

        def _do_refresh_active(self) -> None:
            if self.busy:
                return
            self._set_busy(True)
            self._set_status("Refreshing active quota…", "info")

            def _worker() -> None:
                try:
                    matched, _ = self.store.refresh_active_quota()
                    label = matched or "active session"
                    GLib.idle_add(self._on_refresh_done, True, f"Updated {label}")
                except Exception as exc:
                    GLib.idle_add(self._on_refresh_done, False, f"Refresh failed: {exc}")

            threading.Thread(target=_worker, daemon=True).start()

        def _do_refresh_all(self) -> None:
            if self.busy:
                return
            if not self.profiles:
                self._set_status("No saved accounts to refresh", "warn", auto_clear_sec=3.0)
                return
            self._set_busy(True)
            self._set_status(f"Syncing {len(self.profiles)} accounts…", "info")
            orig_live = (self.live_fp, self.live_email)

            def _prog(pname: str, i: int, total: int) -> None:
                GLib.idle_add(
                    self._set_status,
                    f"Syncing {i}/{total} · {pname}…",
                    "info",
                    0.0,
                )

            def _done(pname: str, ok: bool, msg: str, i: int, total: int) -> None:
                def _apply() -> bool:
                    self.reload_from_disk(force=True, live_override=orig_live)
                    if ok:
                        self._set_status(f"Updated {pname} · {i}/{total}", "ok")
                    else:
                        self._set_status(f"{pname}: {msg}", "warn")
                    return False

                GLib.idle_add(_apply)

            def _worker() -> None:
                try:
                    res = self.store.refresh_all_quotas(
                        progress_cb=_prog, on_done_cb=_done
                    )
                    ok_cnt = sum(1 for ok, _ in res.values() if ok)
                    msg = f"Synced {ok_cnt}/{len(res)} accounts"
                    GLib.idle_add(
                        self._on_refresh_done,
                        ok_cnt == len(res),
                        msg,
                    )
                except Exception as exc:
                    GLib.idle_add(self._on_refresh_done, False, f"Sync failed: {exc}")

            threading.Thread(target=_worker, daemon=True).start()

        def _on_refresh_done(self, ok: bool, msg: str) -> bool:
            self._set_busy(False)
            self.reload_from_disk(force=True)
            self._set_status(msg, "ok" if ok else "err", auto_clear_sec=4.5)
            return False

        def _snapshot_signature(
            self,
            live_fp: Optional[str],
            live_email: str,
            profiles: List[ProfileInfo],
        ) -> tuple:
            return (
                live_fp,
                live_email,
                tuple(
                    (
                        p.name,
                        p.email,
                        p.plan,
                        p.is_active,
                        json.dumps(p.quota, sort_keys=True) if p.quota else "",
                    )
                    for p in profiles
                ),
            )

        def reload_from_disk(
            self,
            force: bool = False,
            live_override: Optional[Tuple[Optional[str], str]] = None,
        ) -> None:
            if self._reload_pending and not force:
                return
            self._reload_pending = True

            def _worker() -> None:
                try:
                    if live_override is not None:
                        l_fp, l_email = live_override
                    else:
                        l_fp, l_email = self.store.get_live_info()
                    profs = self.store.list_profiles(live_fp=l_fp, live_email=l_email)
                    sig = self._snapshot_signature(l_fp, l_email, profs)
                except Exception:
                    GLib.idle_add(self._finish_reload_noop)
                    return
                GLib.idle_add(self._apply_reload, l_fp, l_email, profs, sig, force)

            threading.Thread(target=_worker, daemon=True).start()

        def _finish_reload_noop(self) -> bool:
            self._reload_pending = False
            return False

        def _apply_reload(
            self,
            live_fp: Optional[str],
            live_email: str,
            profiles: List[ProfileInfo],
            sig: tuple,
            force: bool,
        ) -> bool:
            self._reload_pending = False
            if not force and sig == self._last_signature:
                return False
            self._last_signature = sig
            self.live_fp = live_fp
            self.live_email = live_email
            self.profiles = profiles
            self._render_ui()
            return False

        def _setup_watchers(self) -> None:
            # Watch profiles directory for instant updates after CLI/TUI changes
            try:
                gfile = Gio.File.new_for_path(str(self.store.profiles_dir))
                self._file_monitor = gfile.monitor_directory(
                    Gio.FileMonitorFlags.NONE, None
                )
                self._file_monitor.connect("changed", self._on_profiles_dir_changed)
            except Exception:
                self._file_monitor = None

            # Poll active keyring + profiles lightly every 5s (catches external switches)
            GLib.timeout_add_seconds(5, self._on_poll_tick)
            # Re-render local countdown timers ("2h 49m", "Synced 5m ago") every 60s
            GLib.timeout_add_seconds(60, self._on_countdown_tick)

        def _on_profiles_dir_changed(self, *_args) -> None:
            if not self.busy:
                GLib.timeout_add(180, self._debounced_reload)

        def _debounced_reload(self) -> bool:
            if not self.busy:
                self.reload_from_disk(force=False)
            return False

        def _on_poll_tick(self) -> bool:
            if not self.busy:
                self.reload_from_disk(force=False)
            return True

        def _on_countdown_tick(self) -> bool:
            if self.profiles:
                self._render_ui()
            return True

        def _on_menu_clicked(self, btn) -> None:
            self._popup_menu(None, anchor=btn)

        def _popup_menu(self, event=None, anchor=None) -> None:
            menu = Gtk.Menu()
            menu.get_style_context().add_class("agm-menu")

            def add_item(label: str, cb) -> None:
                it = Gtk.MenuItem(label=label)
                it.connect("activate", lambda _i: cb())
                menu.append(it)

            def add_check(label: str, active: bool, cb) -> None:
                it = Gtk.CheckMenuItem(label=label)
                it.set_active(active)
                it.connect("toggled", lambda w: cb(w.get_active()))
                menu.append(it)

            add_item("↻  Refresh active quota", self._do_refresh_active)
            if len(self.profiles) > 1:
                add_item("↻  Refresh all accounts", self._do_refresh_all)
            add_item("▸  Open AGM terminal", self._do_open_agm)

            menu.append(Gtk.SeparatorMenuItem())

            add_check(
                "Compact mode",
                bool(self.state.get("compact", False)),
                self._set_compact,
            )
            add_check(
                "Pin always on top",
                self.state.get("layer", "desktop") == "above",
                self._set_pin_above,
            )
            add_check(
                "Lock position",
                bool(self.state.get("locked", False)),
                self._set_locked,
            )
            add_check(
                "Start automatically on login",
                is_autostart_enabled(),
                self._set_autostart_toggle,
            )

            # Opacity submenu
            style_item = Gtk.MenuItem(label="Surface style")
            style_sub = Gtk.Menu()
            style_sub.get_style_context().add_class("agm-menu")
            cur_style = self.state.get("style", "translucent")
            for key, lbl in (
                ("translucent", "Translucent"),
                ("solid", "Solid Dark"),
                ("glass", "Subtle Glass"),
            ):
                prefix = "● " if cur_style == key else "   "
                si = Gtk.MenuItem(label=f"{prefix}{lbl}")
                si.connect("activate", lambda _i, k=key: self._set_style(k))
                style_sub.append(si)
            style_item.set_submenu(style_sub)
            menu.append(style_item)

            add_item("Reset position", lambda: self._position_window(reset=True))

            menu.append(Gtk.SeparatorMenuItem())
            add_item("✕  Close widget", self._quit_widget)

            menu.show_all()
            if anchor is not None:
                menu.popup_at_widget(
                    anchor, Gdk.Gravity.SOUTH_EAST, Gdk.Gravity.NORTH_EAST, None
                )
            elif event is not None:
                menu.popup_at_pointer(event)
            else:
                menu.popup_at_pointer(None)

        def _set_compact(self, val: bool) -> None:
            self.state["compact"] = bool(val)
            _save_widget_state(self.state)
            self._render_ui()

        def _set_pin_above(self, val: bool) -> None:
            self.state["layer"] = "above" if val else "desktop"
            _save_widget_state(self.state)
            self._apply_window_layer()

        def _set_locked(self, val: bool) -> None:
            self.state["locked"] = bool(val)
            _save_widget_state(self.state)

        def _set_autostart_toggle(self, val: bool) -> None:
            ok, msg = set_autostart(bool(val))
            self._set_status(
                "Autostart enabled" if (ok and val) else ("Autostart disabled" if ok else msg),
                "ok" if ok else "err",
                auto_clear_sec=3.5,
            )

        def _set_style(self, style_key: str) -> None:
            self.state["style"] = style_key
            _save_widget_state(self.state)
            self.queue_draw()

        def _quit_widget(self) -> None:
            self.destroy()
            Gtk.main_quit()

        def _on_close(self, *_args) -> bool:
            Gtk.main_quit()
            return False

    win = AgmDesktopWidget()

    def _handle_sigterm(*_args) -> bool:
        win.destroy()
        Gtk.main_quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _handle_sigterm)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _handle_sigterm)

    try:
        Gtk.main()
    finally:
        try:
            if PID_FILE.is_file() and PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                PID_FILE.unlink()
        except OSError:
            pass
    return 0
