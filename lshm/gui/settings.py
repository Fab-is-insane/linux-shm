"""Desktop-app preferences, kept in ~/.config/lshm/gui.json."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from lshm.util import config_dir


@dataclass
class GuiSettings:
    keep_recording: bool = False  # keep running (and recording history) after the window closes

    @classmethod
    def load(cls) -> "GuiSettings":
        try:
            data = json.loads((config_dir() / "gui.json").read_text(encoding="utf-8"))
            return cls(keep_recording=bool(data.get("keep_recording", False)))
        except (OSError, ValueError, AttributeError):
            return cls()

    def save(self) -> None:
        path = config_dir() / "gui.json"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
        except OSError:
            pass
