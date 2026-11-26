"""User configuration, loaded from ~/.config/lshm/config.toml if present.

Example config.toml:

    [thresholds]
    cpu = [70, 90]        # warn, critical (%)
    memory = [80, 95]
    swap = [50, 80]
    disk = [85, 95]

    [history]
    interval = 10         # seconds between recorded samples
    retention_days = 7
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from lshm.util import config_dir

try:  # Python 3.11+
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - older Pythons
    try:
        import tomli as _toml  # type: ignore[no-redef]
    except ModuleNotFoundError:
        _toml = None  # type: ignore[assignment]


@dataclass
class Thresholds:
    cpu: tuple[float, float] = (70.0, 90.0)
    memory: tuple[float, float] = (80.0, 95.0)
    swap: tuple[float, float] = (50.0, 80.0)
    disk: tuple[float, float] = (85.0, 95.0)


@dataclass
class Config:
    thresholds: Thresholds = field(default_factory=Thresholds)
    refresh: float = 2.0  # TUI refresh (seconds)
    history_interval: float = 10.0  # recorder sample interval (seconds)
    retention_days: float = 7.0
    security_interval: float = 60.0  # how often to run the slower security checks
    source: Path | None = None


def _pair(value, default: tuple[float, float]) -> tuple[float, float]:
    try:
        warn, crit = (float(v) for v in value)
        return (warn, crit)
    except (TypeError, ValueError):
        return default


def load_config(path: Path | None = None) -> Config:
    cfg = Config()
    path = path or (config_dir() / "config.toml")
    if _toml is None or not path.is_file():
        return cfg
    try:
        data = _toml.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    cfg.source = path
    t = data.get("thresholds", {})
    th = cfg.thresholds
    cfg.thresholds = Thresholds(
        cpu=_pair(t.get("cpu"), th.cpu),
        memory=_pair(t.get("memory"), th.memory),
        swap=_pair(t.get("swap"), th.swap),
        disk=_pair(t.get("disk"), th.disk),
    )
    ui = data.get("ui", {})
    cfg.refresh = float(ui.get("refresh", cfg.refresh))
    hist = data.get("history", {})
    cfg.history_interval = float(hist.get("interval", cfg.history_interval))
    cfg.retention_days = float(hist.get("retention_days", cfg.retention_days))
    sec = data.get("security", {})
    cfg.security_interval = float(sec.get("interval", cfg.security_interval))
    return cfg
