"""Pure text-rendering helpers (bars, sparklines, block charts) built on Rich Text."""

from __future__ import annotations

from datetime import datetime
from typing import Sequence

from rich.text import Text

LEVEL_STYLE = {"ok": "green", "info": "cyan", "warn": "yellow", "crit": "bold red", "unknown": "dim"}
LEVEL_ICON = {"ok": "✓", "info": "•", "warn": "!", "crit": "✗", "unknown": "?"}
_HBLOCKS = " ▏▎▍▌▋▊▉█"
_VBLOCKS = " ▁▂▃▄▅▆▇█"


def bar(percent: float | None, width: int, style: str = "green") -> Text:
    """Horizontal bar with 1/8-cell resolution."""
    width = max(width, 1)
    t = Text()
    if percent is None:
        return t.append("─" * width, style="dim")
    eighths = round(max(0.0, min(percent, 100.0)) / 100 * width * 8)
    full, part = divmod(eighths, 8)
    t.append("█" * full, style=style)
    if part and full < width:
        t.append(_HBLOCKS[part], style=style)
        full += 1
    t.append("·" * (width - full), style="dim")
    return t


def sparkline(values: Sequence[float | None], width: int, vmax: float | None = None,
              style: str = "cyan") -> Text:
    """One-row sparkline of the last `width` values. None renders as a gap."""
    vals = list(values)[-width:] if width > 0 else []
    known = [v for v in vals if v is not None]
    top = vmax if vmax else (max(known) if known else 1.0)
    top = top or 1.0
    t = Text(" " * (width - len(vals)))
    for v in vals:
        if v is None:
            t.append(" ")
        else:
            idx = max(1, min(8, round(v / top * 8))) if v > 0 else 0
            t.append(_VBLOCKS[idx] if idx else "▁", style=style if idx else "dim")
    return t


def heat_row(percents: Sequence[float], style_for) -> Text:
    """Per-core usage as one coloured block per core."""
    t = Text()
    for p in percents:
        idx = max(1, min(8, round(p / 100 * 8)))
        t.append(_VBLOCKS[idx], style=style_for(p))
    return t


def block_chart(values: Sequence[float | None], height: int, vmax: float, style: str,
                cursor: int | None = None) -> list[Text]:
    """Multi-row column chart, top row first. `cursor` highlights one column."""
    vmax = vmax or 1.0
    rows = [Text() for _ in range(height)]
    for col, v in enumerate(values):
        hl = " on grey23" if col == cursor else ""
        if v is None:
            for r in range(height):
                ch = "·" if r == height - 1 else " "
                rows[r].append(ch, style="dim" + hl)
            continue
        eighths = round(max(0.0, min(v / vmax, 1.0)) * height * 8)
        if v > 0 and eighths == 0:
            eighths = 1
        for r in range(height):
            level_from_bottom = height - 1 - r
            fill = eighths - level_from_bottom * 8
            ch = "█" if fill >= 8 else (_VBLOCKS[fill] if fill > 0 else " ")
            rows[r].append(ch, style=style + hl)
    return rows


def time_axis(start: float, end: float, width: int, ticks: int = 5) -> Text:
    """Row of time labels spread across `width` columns."""
    span = end - start
    fmt = "%a %H:%M" if span > 2 * 86400 else "%H:%M"
    line = [" "] * width
    for i in range(ticks):
        col = round(i * (width - 1) / max(ticks - 1, 1))
        label = datetime.fromtimestamp(start + span * col / max(width, 1)).strftime(fmt)
        pos = min(max(col - len(label) // 2, 0), max(width - len(label), 0))
        for j, ch in enumerate(label):
            if pos + j < width:
                line[pos + j] = ch
    return Text("".join(line), style="dim")


def level_text(level: str, text: str) -> Text:
    return Text.assemble((f"{LEVEL_ICON.get(level, '•')} ", LEVEL_STYLE.get(level, "")), text)
