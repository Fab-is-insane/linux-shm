"""Cairo-drawn charts: live line graphs, usage bars, per-core bars and the History chart."""

from __future__ import annotations

import math
import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, GObject, Gtk, PangoCairo  # noqa: E402

from lshm.util import human_bytes  # noqa: E402
from lshm.views import SPANS  # noqa: E402

# GNOME palette: readable on light and dark backgrounds.
COLORS = {
    "cpu": "#3584e4", "mem": "#9141ac", "disk": "#e66100", "net": "#2190a4",
    "ok": "#2ec27e", "info": "#3584e4", "warn": "#e5a50a", "crit": "#e01b24", "unknown": "#9a9996",
}


def rgb(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _fg(widget: Gtk.Widget) -> tuple[float, float, float]:
    c = widget.get_color()
    return c.red, c.green, c.blue


def _round_rect(cr, x, y, w, h, r):
    r = min(r, h / 2, w / 2)
    if w <= 0 or h <= 0:
        return
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _text(widget, cr, x, y, markup, align="left", alpha=1.0):
    layout = widget.create_pango_layout(None)
    layout.set_markup(markup, -1)
    w, _h = layout.get_pixel_size()
    if align == "right":
        x -= w
    elif align == "center":
        x -= w / 2
    r, g, b = _fg(widget)
    cr.set_source_rgba(r, g, b, alpha)
    cr.move_to(x, y)
    PangoCairo.show_layout(cr, layout)
    return w


class LineGraph(Gtk.DrawingArea):
    """A filled line of the last `points` values, newest on the right."""

    def __init__(self, color: str, height: int = 64, vmax: float | None = None, points: int = 120) -> None:
        super().__init__()
        self.set_content_height(height)
        self.set_hexpand(True)
        self.color = rgb(color)
        self.vmax = vmax
        self.points = points
        self.values: list[float] = []
        self.set_draw_func(self._draw)

    def set_values(self, values) -> None:
        self.values = [v or 0.0 for v in list(values)[-self.points:]]
        self.queue_draw()

    def _draw(self, _area, cr, w, h) -> None:
        fr, fg, fb = _fg(self)
        cr.set_line_width(1)
        cr.set_source_rgba(fr, fg, fb, 0.10)
        for frac in (0.0, 0.5, 1.0):
            y = round(frac * (h - 1)) + 0.5
            cr.move_to(0, y)
            cr.line_to(w, y)
        cr.stroke()
        vals = self.values
        if len(vals) < 2:
            return
        top = self.vmax or max(max(vals), 1e-9)
        step = w / max(self.points - 1, 1)
        x0 = w - (len(vals) - 1) * step
        pts = [(x0 + i * step, h - 1 - min(v / top, 1.0) * (h - 3)) for i, v in enumerate(vals)]
        r, g, b = self.color
        cr.move_to(pts[0][0], h)
        for x, y in pts:
            cr.line_to(x, y)
        cr.line_to(pts[-1][0], h)
        cr.close_path()
        cr.set_source_rgba(r, g, b, 0.18)
        cr.fill()
        cr.move_to(*pts[0])
        for p in pts[1:]:
            cr.line_to(*p)
        cr.set_source_rgba(r, g, b, 1.0)
        cr.set_line_width(1.6)
        cr.stroke()


class UsageBar(Gtk.DrawingArea):
    """A rounded horizontal bar coloured by level (ok / warn / crit)."""

    def __init__(self, height: int = 8) -> None:
        super().__init__()
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self.percent = 0.0
        self.level = "ok"
        self.set_draw_func(self._draw)

    def set(self, percent: float, level: str) -> None:
        self.percent, self.level = max(0.0, min(percent, 100.0)), level
        self.queue_draw()

    def _draw(self, _area, cr, w, h) -> None:
        fr, fg, fb = _fg(self)
        cr.set_source_rgba(fr, fg, fb, 0.12)
        _round_rect(cr, 0, 0, w, h, h / 2)
        cr.fill()
        fill = w * self.percent / 100
        if fill > 0:
            cr.set_source_rgb(*rgb(COLORS.get(self.level, COLORS["ok"])))
            _round_rect(cr, 0, 0, max(fill, h), h, h / 2)
            cr.fill()


class CoreBars(Gtk.DrawingArea):
    """One small vertical bar per CPU core."""

    def __init__(self, height: int = 26) -> None:
        super().__init__()
        self.set_content_height(height)
        self.set_hexpand(True)
        self.cores: list[tuple[float, str]] = []
        self.set_draw_func(self._draw)

    def set(self, cores: list[tuple[float, str]]) -> None:
        self.cores = cores
        self.queue_draw()

    def _draw(self, _area, cr, w, h) -> None:
        n = len(self.cores)
        if not n:
            return
        gap = 3
        bw = min(max((w - gap * (n - 1)) / n, 2), 18)
        fr, fg, fb = _fg(self)
        for i, (pct, level) in enumerate(self.cores):
            x = i * (bw + gap)
            cr.set_source_rgba(fr, fg, fb, 0.10)
            _round_rect(cr, x, 0, bw, h, 2)
            cr.fill()
            fh = h * max(pct, 0) / 100
            if fh > 0.5:
                cr.set_source_rgb(*rgb(COLORS.get(level, COLORS["ok"])))
                _round_rect(cr, x, h - fh, bw, fh, 2)
                cr.fill()


class HistoryChart(Gtk.DrawingArea):
    """Recorded CPU / memory / disk / network history with a time cursor.

    Click or drag to move the cursor, scroll to zoom (15 minutes to 7 days), arrow keys to step.
    """

    __gsignals__ = {"cursor-moved": (GObject.SignalFlags.RUN_FIRST, None, ())}

    GUTTER = 96
    AXIS_H = 22
    EVENTS_H = 16
    SECTIONS = [("CPU", "cpu", 100.0, 3), ("Memory", "mem", 100.0, 3), ("Disk", "disk", None, 2),
                ("Network", "net", None, 2)]

    def __init__(self, store, sample_interval: float = 10.0) -> None:
        super().__init__()
        self.store = store
        self.sample_interval = sample_interval  # a column narrower than this would show gaps
        self.span_idx = 1
        self.end = time.time()
        self.follow = True
        self.cursor_ts = self.end
        self.series: list[dict | None] = []
        self.events = []
        self.set_content_height(320)
        self.set_hexpand(True)
        self.set_focusable(True)
        self.add_css_class("history-chart")
        self.set_draw_func(self._draw)

        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", lambda g, x, y: (self.grab_focus(), self._cursor_from_x(x)))
        drag.connect("drag-update", self._on_drag)
        self.add_controller(drag)
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", lambda c, dx, dy: (self.zoom(1 if dy > 0 else -1), True)[1])
        self.add_controller(scroll)
        self.connect("resize", self._on_resize)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

    # -- geometry
    @property
    def span(self) -> float:
        return SPANS[self.span_idx][0]

    @property
    def start(self) -> float:
        return self.end - self.span

    def _plot(self) -> tuple[float, float]:
        w = self.get_width()
        return self.GUTTER, max(w - self.GUTTER - 12, 50)

    @property
    def ncols(self) -> int:
        return max(min(int(self._plot()[1] // 3), int(self.span / self.sample_interval)), 10)

    @property
    def bucket_width(self) -> float:
        return self.span / self.ncols

    def _col(self, ts: float) -> int:
        return min(max(int((ts - self.start) / self.bucket_width), 0), self.ncols - 1)

    def bucket_at_cursor(self) -> dict | None:
        c = self._col(self.cursor_ts)
        return self.series[c] if 0 <= c < len(self.series) else None

    # -- data
    def reload(self) -> None:
        if self.follow:
            self.end = time.time()
            self.cursor_ts = self.end - self.bucket_width / 2
        self.series = self.store.series(self.start, self.end, self.ncols)
        self.events = self.store.events(self.start, self.end)
        self.queue_draw()
        self.emit("cursor-moved")

    def _on_resize(self, _area, _w, _h) -> None:
        if len(self.series) != self.ncols:
            GLib.idle_add(lambda: (self.reload(), False)[1])

    # -- navigation
    def jump(self, ts: float) -> None:
        self.follow = False
        self.cursor_ts = ts
        if not (self.start <= ts <= self.end):
            self.end = min(ts + self.span / 2, time.time())
        self.reload()

    def move(self, cols: int) -> None:
        ts = self.cursor_ts + cols * self.bucket_width
        now = time.time()
        if ts > now:
            self.live()
            return
        self.follow = False
        if ts < self.start:
            self.end -= self.start - ts
        elif ts > self.end:
            self.end = min(ts, now)
        self.cursor_ts = ts
        self.reload()

    def live(self) -> None:
        self.follow = True
        self.reload()

    def oldest(self) -> None:
        bounds = self.store.bounds()
        if bounds:
            self.follow = False
            self.end = bounds[0] + self.span
            self.cursor_ts = bounds[0]
            self.reload()

    def set_span(self, idx: int) -> None:
        self.span_idx = min(max(idx, 0), len(SPANS) - 1)
        if not self.follow:
            self.end = min(self.cursor_ts + self.span / 2, time.time())
        self.reload()

    def zoom(self, step: int) -> None:
        self.set_span(self.span_idx + step)

    def step_event(self, direction: int) -> bool:
        now = time.time()
        evs = self.store.events(now - 30 * 86400, now, limit=5000)
        half = self.bucket_width / 2
        if direction < 0:
            target = max((e for e in evs if e.ts < self.cursor_ts - half), key=lambda e: e.ts, default=None)
        else:
            target = min((e for e in evs if e.ts > self.cursor_ts + half), key=lambda e: e.ts, default=None)
        if target is None:
            return False
        self.jump(target.ts)
        return True

    def _cursor_from_x(self, x: float) -> None:
        px, pw = self._plot()
        ts = self.start + (x - px) / pw * self.span
        self.follow = False
        self.cursor_ts = min(max(ts, self.start), min(self.end, time.time()))
        self.queue_draw()
        self.emit("cursor-moved")

    def _on_drag(self, gesture, dx, dy) -> None:
        ok, sx, _sy = gesture.get_start_point()
        if ok:
            self._cursor_from_x(sx + dx)

    def _on_key(self, _ctl, keyval, _code, state) -> bool:
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        k = Gdk.keyval_name(keyval)
        if k in ("Left", "Right"):
            self.move((10 if shift else 1) * (-1 if k == "Left" else 1))
        elif k == "Home":
            self.oldest()
        elif k == "End":
            self.live()
        elif k in ("plus", "equal", "KP_Add"):
            self.zoom(-1)
        elif k in ("minus", "KP_Subtract"):
            self.zoom(1)
        elif k == "bracketleft":
            self.step_event(-1)
        elif k == "bracketright":
            self.step_event(1)
        else:
            return False
        return True

    # -- drawing
    def _values(self, key: str) -> list[float | None]:
        out = []
        for b in self.series[: self.ncols]:
            if b is None:
                out.append(None)
            elif key == "disk":
                out.append((b.get("disk_r") or 0) + (b.get("disk_w") or 0))
            elif key == "net":
                out.append((b.get("net_rx") or 0) + (b.get("net_tx") or 0))
            else:
                out.append(b.get(key))
        return out

    def _draw(self, _area, cr, w, h) -> None:
        px, pw = self._plot()
        n = self.ncols
        colw = pw / n
        fr, fg, fb = _fg(self)
        body_h = h - self.AXIS_H - self.EVENTS_H - 12
        total_weight = sum(s[3] for s in self.SECTIONS)
        y = 8.0
        cur = self._col(self.cursor_ts)
        for label, key, vmax, weight in self.SECTIONS:
            sec_h = body_h * weight / total_weight - 6
            vals = self._values(key)
            known = [v for v in vals if v is not None]
            peak = max(known) if known else None
            top = vmax or max(peak or 0, 1.0)
            # gutter: name and peak
            _text(self, cr, 10, y, f"<b>{label}</b>")
            if peak is not None:
                peak_txt = f"{peak:.0f}%" if vmax else human_bytes(peak, "/s")
                _text(self, cr, 10, y + 18, f"<small>peak {peak_txt}</small>", alpha=0.6)
            # baseline
            cr.set_source_rgba(fr, fg, fb, 0.15)
            cr.set_line_width(1)
            cr.move_to(px, y + sec_h + 0.5)
            cr.line_to(px + pw, y + sec_h + 0.5)
            cr.stroke()
            r, g, b = rgb(COLORS[key])
            for i, v in enumerate(vals):
                x = px + i * colw
                if v is None:
                    if i % 2 == 0:
                        cr.set_source_rgba(fr, fg, fb, 0.18)
                        cr.rectangle(x, y + sec_h - 1, max(colw - 1, 1), 1)
                        cr.fill()
                    continue
                bh = min(v / top, 1.0) * (sec_h - 2)
                if v > 0 and bh < 1:
                    bh = 1
                cr.set_source_rgba(r, g, b, 0.85 if i == cur else 0.55)
                cr.rectangle(x, y + sec_h - bh, colw + 0.3, bh)
                cr.fill()
            y += sec_h + 6

        # events
        rank = {"info": 1, "warn": 2, "crit": 3}
        marks: dict[int, str] = {}
        for e in self.events:
            c = self._col(e.ts)
            if rank.get(e.severity, 0) >= rank.get(marks.get(c, ""), 0):
                marks[c] = e.severity
        _text(self, cr, 10, y - 1, "<small>Events</small>", alpha=0.6)
        for c, sev in marks.items():
            x = px + (c + 0.5) * colw
            cr.set_source_rgb(*rgb(COLORS.get(sev, COLORS["info"])))
            cr.move_to(x, y + 2)
            cr.line_to(x + 5, y + 12)
            cr.line_to(x - 5, y + 12)
            cr.close_path()
            cr.fill()
        y += self.EVENTS_H

        # time axis
        fmt = "%a %H:%M" if self.span > 2 * 86400 else "%H:%M"
        for i in range(5):
            frac = i / 4
            ts = self.start + self.span * frac
            align = "left" if i == 0 else ("right" if i == 4 else "center")
            _text(self, cr, px + pw * frac, y + 2, f"<small>{datetime.fromtimestamp(ts):{fmt}}</small>",
                  align=align, alpha=0.6)

        # cursor
        cx = px + (cur + 0.5) * colw
        ar, ag, ab = rgb(COLORS["info"])
        cr.set_source_rgba(ar, ag, ab, 0.9)
        cr.set_line_width(1.5)
        cr.move_to(cx, 4)
        cr.line_to(cx, y)
        cr.stroke()
