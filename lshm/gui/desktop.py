"""Put LSHM in the app launcher: a .desktop file and an icon under ~/.local/share."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from lshm.util import uninstalled_package_root

APP_ID = "io.github.fab_is_insane.LSHM"
ICON = Path(__file__).resolve().parent / "data" / f"{APP_ID}.svg"

DESKTOP_TEMPLATE = """[Desktop Entry]
Type=Application
Name=LSHM
GenericName=System Health Monitor
Comment=Linux System Health Monitor: usage by app, history and security checks
Exec={exec}
Icon={app_id}
Terminal=false
Categories=System;Monitor;GTK;
Keywords=system;monitor;cpu;memory;process;health;
StartupNotify=true
"""


def _quote(arg: str) -> str:
    """Quote an Exec argument as the desktop-entry spec requires."""
    if not any(c in arg for c in ' \t\n"\'\\><~|&;$*?#()`'):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$") + '"'


def exec_line() -> str:
    parts = [sys.executable, "-m", "lshm.gui"]
    root = uninstalled_package_root()
    if root:
        parts = ["env", f"PYTHONPATH={root}"] + parts
    return " ".join(_quote(p) for p in parts)


def data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")


def install_desktop() -> list[Path]:
    """Write the launcher entry and icon. Returns the files written."""
    apps = data_home() / "applications"
    icons = data_home() / "icons" / "hicolor" / "scalable" / "apps"
    apps.mkdir(parents=True, exist_ok=True)
    icons.mkdir(parents=True, exist_ok=True)
    desktop = apps / f"{APP_ID}.desktop"
    desktop.write_text(DESKTOP_TEMPLATE.format(exec=exec_line(), app_id=APP_ID), encoding="utf-8")
    icon = icons / f"{APP_ID}.svg"
    shutil.copyfile(ICON, icon)
    return [desktop, icon]


def uninstall_desktop() -> list[Path]:
    removed = []
    for path in (data_home() / "applications" / f"{APP_ID}.desktop",
                 data_home() / "icons" / "hicolor" / "scalable" / "apps" / f"{APP_ID}.svg"):
        if path.exists():
            path.unlink()
            removed.append(path)
    return removed


def is_installed() -> bool:
    return (data_home() / "applications" / f"{APP_ID}.desktop").exists()
