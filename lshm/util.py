"""Small shared helpers: running commands, formatting, standard paths."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

IS_LINUX = sys.platform.startswith("linux")


def run_cmd(cmd: list[str], timeout: float = 5.0) -> tuple[bool, str]:
    """Run a command and return (ok, output). Never raises."""
    if shutil.which(cmd[0]) is None:
        return False, f"command not found: {cmd[0]}"
    try:
        out = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            text=True,
            errors="replace",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    return out.returncode == 0, out.stdout.strip()


def human_bytes(n: float | None, suffix: str = "") -> str:
    """Format a byte count using binary units: 1536 -> '1.5K'."""
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "K", "M", "G", "T", "P"):
        if abs(n) < 1024 or unit == "P":
            if unit == "B":
                return f"{n:.0f}{unit}{suffix}"
            return f"{n:.1f}{unit}{suffix}"
        n /= 1024
    return f"{n:.1f}P{suffix}"  # pragma: no cover


def human_duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def classify(value: float | None, warn: float, crit: float) -> str:
    """Return 'ok' / 'warn' / 'crit' (or 'unknown' when value is None)."""
    if value is None:
        return "unknown"
    if value >= crit:
        return "crit"
    if value >= warn:
        return "warn"
    return "ok"


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(Path.home(), ".local", "share")
    return Path(base) / "lshm"


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(Path.home(), ".config")
    return Path(base) / "lshm"


def default_db_path() -> Path:
    return data_dir() / "history.db"


def uninstalled_package_root() -> Path | None:
    """The folder holding the lshm package when it runs from a clone instead of an install.

    Launchers (systemd units, .desktop files) start `python -m lshm...` from another directory,
    so they need it on PYTHONPATH in that case.
    """
    root = Path(__file__).resolve().parent.parent
    return None if root.name in ("site-packages", "dist-packages") else root
