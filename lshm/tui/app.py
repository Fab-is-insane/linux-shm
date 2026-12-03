"""The lshm terminal UI (Textual)."""

from __future__ import annotations

import time
from collections import deque
from datetime import datetime

from rich.text import Text
from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.coordinate import Coordinate
from textual.message import Message
from textual.widget import Widget
from textual.widgets import DataTable, Footer, Input, Static, TabbedContent, TabPane

from lshm import __version__
from lshm.collectors.apps import AppsCollector, AppsSnapshot
from lshm.collectors.security import SecuritySnapshot, collect_security
from lshm.collectors.system import SystemCollector, SystemSnapshot, system_info
from lshm.config import Config
from lshm.insights import Insight, overall, resource_insights, security_insights
from lshm.recorder import Recorder, RecorderLock
from lshm.store import Store
from lshm.tui.render import (
    LEVEL_ICON, LEVEL_STYLE, bar, block_chart, heat_row, level_text, sparkline, time_axis,
)
from lshm.util import classify, human_bytes, human_duration

HISTORY_LEN = 240  # in-memory points for live sparklines
HEALTH_STYLE = {"GOOD": "bold green", "FAIR": "bold yellow", "POOR": "bold red"}


def _rate(n: float) -> str:
    return human_bytes(n, "/s")


def _ago(ts: float | None) -> str:
    if not ts:
        return "-"
    return human_duration(time.time() - ts) + " ago"


def _num(text: str, style: str = "") -> Text:
    return Text(text, style=style, justify="right")


# =============================================================================== panels


class Panel(Widget):
    """A bordered box that re-renders itself from `self.data` at its current width."""

    DEFAULT_CSS = "Panel { height: auto; }"

    def __init__(self, title: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self.border_title = title
        self.data = None

    def set(self, data) -> None:
        self.data = data
        self.refresh(layout=True)

    def render(self):
        if self.data is None:
            return Text("collecting…", style="dim")
        return self.build(self.data, max(self.content_size.width, 20))

    def build(self, data, width: int):  # pragma: no cover - overridden
        return Text()


class CpuPanel(Panel):
    def build(self, d, width):
        snap: SystemSnapshot = d["snap"]
        th = d["cfg"].thresholds.cpu
        lvl = classify(snap.cpu_percent, *th)
        style = LEVEL_STYLE[lvl]
        t = Text()
        t.append(f"{snap.cpu_percent:5.1f}% ", style=style)
        t.append_text(bar(snap.cpu_percent, max(width - 8, 5), style))
        t.append("\n")
        t.append_text(sparkline(d["hist"], width, vmax=100, style="cyan"))
        t.append("\ncores ", style="dim")
        t.append_text(heat_row(snap.per_cpu[: width - 6],
                               lambda p: LEVEL_STYLE[classify(p, *th)]))
        extra = [f"load {snap.load[0]:.2f} {snap.load[1]:.2f} {snap.load[2]:.2f}", f"{snap.ncpu} cpus"]
        if snap.cpu_temp is not None:
            extra.append(f"{snap.cpu_temp:.0f}°C")
        if snap.psi_cpu is not None:
            extra.append(f"stall {snap.psi_cpu:.1f}%")
        t.append("\n" + "  ".join(extra), style="dim")
        return t


class MemPanel(Panel):
    def build(self, d, width):
        snap: SystemSnapshot = d["snap"]
        th = d["cfg"].thresholds
        t = Text()
        rows = [("RAM ", snap.mem_used, snap.mem_total, snap.mem_percent, th.memory)]
        if snap.swap_total:
            rows.append(("Swap", snap.swap_used, snap.swap_total, snap.swap_percent, th.swap))
        for label, used, total, pct, (w, c) in rows:
            style = LEVEL_STYLE[classify(pct, w, c)]
            head = f"{label} {human_bytes(used):>6}/{human_bytes(total):<6} {pct:3.0f}% "
            t.append(head, style="bold" if label.startswith("RAM") else "")
            t.append_text(bar(pct, max(width - len(head), 5), style))
            t.append("\n")
        if not snap.swap_total:
            t.append("Swap none\n", style="dim")
        t.append_text(sparkline(d["hist"], width, vmax=100, style="magenta"))
        info = f"\navailable {human_bytes(snap.mem_available)}"
        if snap.psi_mem is not None:
            info += f"  stall {snap.psi_mem:.1f}%"
        t.append(info, style="dim")
        return t


class DiskPanel(Panel):
    def build(self, d, width):
        snap: SystemSnapshot = d["snap"]
        th = d["cfg"].thresholds.disk
        t = Text()
        mounts = snap.mounts[:6]
        name_w = min(max((len(m.mountpoint) for m in mounts), default=4), 18)
        for m in mounts:
            style = LEVEL_STYLE[classify(m.percent, *th)]
            mp = m.mountpoint if len(m.mountpoint) <= name_w else "…" + m.mountpoint[-(name_w - 1):]
            tail = f" {m.percent:3.0f}% {human_bytes(m.free):>6} free"
            t.append(f"{mp:<{name_w}} ")
            t.append_text(bar(m.percent, max(width - name_w - len(tail) - 1, 4), style))
            t.append(tail + "\n", style=style if style != "green" else "")
        if not mounts:
            t.append("no mounted filesystems found\n", style="dim")
        t.append(f"I/O  read {_rate(snap.disk_read_bps):>9}  write {_rate(snap.disk_write_bps):>9}\n")
        t.append_text(sparkline(d["hist"], width, style="yellow"))
        if snap.psi_io is not None:
            t.append(f"\nio stall {snap.psi_io:.1f}%", style="dim")
        return t


class NetPanel(Panel):
    def build(self, d, width):
        snap: SystemSnapshot = d["snap"]
        t = Text()
        t.append(f"↓ {_rate(snap.net_rx_bps):>9}   ↑ {_rate(snap.net_tx_bps):>9}\n", style="bold")
        t.append_text(sparkline(d["hist"], width, style="blue"))
        t.append("\n")
        for nic in snap.interfaces[:4]:
            state = ("up", "green") if nic.is_up else ("down", "dim")
            ip = nic.ipv4[0] if nic.ipv4 else "no IPv4"
            t.append(f"{nic.name[:12]:<12} ")
            t.append(f"{state[0]:<4} ", style=state[1])
            t.append(f"{ip:<15} ", style="" if nic.ipv4 else "dim")
            t.append(f"↓{_rate(nic.rx_bps)} ↑{_rate(nic.tx_bps)}\n", style="dim")
        return t


class InsightsPanel(Panel):
    def build(self, insights: list[Insight], width):
        t = Text()
        order = {"crit": 0, "warn": 1, "info": 2, "ok": 3}
        for i in sorted(insights, key=lambda i: order.get(i.severity, 9)):
            t.append_text(level_text(i.severity, i.text))
            t.append("\n")
        return t


class TopAppsPanel(Panel):
    def build(self, apps: AppsSnapshot, width):
        t = Text()
        # Fixed columns take 25 cells (kind 9 + cpu 6 + mem 7 + gaps); the name gets the rest,
        # and the kind column is dropped on narrow panels so rows never wrap.
        show_kind = width >= 44
        name_w = max(width - (25 if show_kind else 15), 8)
        kind_head = f"{'KIND':<9} " if show_kind else ""
        t.append(f"{'APP':<{name_w}} {kind_head}{'CPU':>6} {'MEM':>7}\n", style="bold dim")
        fit = max(self.content_size.height - 1, 5)
        rows = sorted(apps.groups, key=lambda g: (g.cpu, g.mem), reverse=True)[:fit]
        for g in rows:
            t.append(f"{g.label[:name_w]:<{name_w}} ")
            if show_kind:
                t.append(f"{g.kind:<9} ", style="dim")
            t.append(f"{g.cpu:5.1f}% {human_bytes(g.mem):>7}\n")
        return t


class StatusBar(Widget):
    DEFAULT_CSS = "StatusBar { height: 1; background: $panel; }"

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.info = system_info()
        self.health = "…"
        self.rec_state = ""
        self.paused = False

    def render(self):
        i = self.info
        t = Text()
        t.append(f" lshm {__version__} ", style="bold reverse")
        t.append(f" {i.hostname} ", style="bold")
        t.append(f"{i.os_name} · {i.kernel} · up {human_duration(time.time() - i.boot_time)}  ", style="dim")
        t.append("health ")
        t.append(self.health, style=HEALTH_STYLE.get(self.health, "dim"))
        t.append("  ")
        if self.paused:
            t.append("⏸ PAUSED  ", style="bold yellow")
        t.append(self.rec_state, style="dim")
        return t


# =============================================================================== apps tab


class AppsView(Vertical):
    BINDINGS = [
        Binding("g", "toggle_group", "Apps/Procs"),
        Binding("c", "sort('cpu')", "Sort CPU"),
        Binding("m", "sort('mem')", "Sort Mem"),
        Binding("i", "sort('io')", "Sort I/O"),
        Binding("n", "sort('name')", "Sort Name", show=False),
        Binding("slash", "filter", "Filter"),
        Binding("escape", "back", "Back", show=False),
    ]

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.grouped = True
        self.sort_key = "cpu"
        self.only_app: str | None = None
        self.filter_text = ""
        self.snapshot: AppsSnapshot | None = None
        self._columns_mode: str | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="apps-info")
        yield Input(placeholder="filter by name, user or command… (Enter to apply, Esc to clear)", id="apps-filter")
        yield DataTable(id="apps-table", cursor_type="row", zebra_stripes=True)
        yield Static(id="apps-detail")

    def on_mount(self) -> None:
        self.query_one("#apps-filter").display = False

    # -- actions
    def action_toggle_group(self) -> None:
        self.grouped = not self.grouped
        self.only_app = None
        self.redraw()

    def action_sort(self, key: str) -> None:
        self.sort_key = key
        self.redraw()

    def action_filter(self) -> None:
        inp = self.query_one("#apps-filter", Input)
        inp.display = True
        inp.focus()

    def action_back(self) -> None:
        inp = self.query_one("#apps-filter", Input)
        if inp.display:
            inp.value = ""
            inp.display = False
            self.filter_text = ""
        elif self.only_app:
            self.only_app = None
            self.grouped = True
        self.query_one(DataTable).focus()
        self.redraw()

    @on(Input.Changed, "#apps-filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        self.filter_text = event.value.strip().lower()
        self.redraw()

    @on(Input.Submitted, "#apps-filter")
    def _filter_submitted(self) -> None:
        if not self.filter_text:
            self.query_one("#apps-filter").display = False
        self.query_one(DataTable).focus()

    @on(DataTable.RowSelected, "#apps-table")
    def _row_selected(self, event: DataTable.RowSelected) -> None:
        key = event.row_key.value if event.row_key else None
        if self.grouped and key:
            self.only_app = key
            self.grouped = False
            self.redraw()
            self.query_one(DataTable).move_cursor(row=0)

    @on(DataTable.RowHighlighted, "#apps-table")
    def _row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.update_detail()

    # -- rendering
    def update(self, snap: AppsSnapshot) -> None:
        self.snapshot = snap
        self.redraw()

    def _selected_key(self, table: DataTable) -> str | None:
        if table.row_count == 0:
            return None
        try:
            return table.coordinate_to_cell_key(Coordinate(table.cursor_row, 0)).row_key.value
        except Exception:
            return None

    def redraw(self) -> None:
        snap = self.snapshot
        table = self.query_one("#apps-table", DataTable)
        info = self.query_one("#apps-info", Static)
        if snap is None:
            return
        mode = "apps" if self.grouped else "procs"
        if mode != self._columns_mode:
            table.clear(columns=True)
            if self.grouped:
                table.add_column("App", key="name", width=28)
                table.add_column("Kind", key="kind", width=9)
                table.add_column("Procs", key="n", width=5)
                table.add_column("CPU", key="cpu", width=7)
                table.add_column("Memory", key="mem", width=8)
                table.add_column("Disk R", key="r", width=9)
                table.add_column("Disk W", key="w", width=9)
                table.add_column("Users", key="users")
            else:
                table.add_column("PID", key="pid", width=7)
                table.add_column("Name", key="name", width=18)
                table.add_column("User", key="user", width=10)
                table.add_column("CPU", key="cpu", width=7)
                table.add_column("Memory", key="mem", width=8)
                table.add_column("Disk R/W", key="io", width=17)
                table.add_column("App", key="app", width=18)
                table.add_column("Command", key="cmd")
            self._columns_mode = mode

        selected = self._selected_key(table)
        f = self.filter_text
        rows: list[tuple[str, list]] = []
        if self.grouped:
            groups = [g for g in snap.groups if not f or f in g.label.lower() or f in g.kind
                      or any(f in u.lower() for u in g.users)]
            groups.sort(key=self._group_sort, reverse=self.sort_key != "name")
            for g in groups:
                rows.append((g.key, [
                    Text(g.label[:28], style="bold" if g.cpu > 5 else ""),
                    Text(g.kind, style="dim"),
                    _num(str(g.num_procs)),
                    _num(f"{g.cpu:.1f}%", LEVEL_STYLE["warn"] if g.cpu > 50 else ""),
                    _num(human_bytes(g.mem)),
                    _num(_rate(g.read_bps) if g.read_bps else "-", "dim" if not g.read_bps else ""),
                    _num(_rate(g.write_bps) if g.write_bps else "-", "dim" if not g.write_bps else ""),
                    Text(", ".join(sorted(g.users))[:30], style="dim"),
                ]))
        else:
            labels = {g.key: g.label for g in snap.groups}
            procs = [p for p in snap.procs
                     if (self.only_app is None or p.app_key == self.only_app)
                     and (not f or f in p.name.lower() or f in p.cmdline.lower() or f in p.user.lower())]
            procs.sort(key=self._proc_sort, reverse=self.sort_key != "name")
            for p in procs[:1000]:
                io = "-" if not (p.read_bps or p.write_bps) else f"{_rate(p.read_bps)}/{_rate(p.write_bps)}"
                rows.append((str(p.pid), [
                    _num(str(p.pid)), Text(p.name[:18]), Text(p.user[:10], style="dim"),
                    _num(f"{p.cpu:.1f}%"), _num(human_bytes(p.rss)), _num(io, "dim" if io == "-" else ""),
                    Text(labels.get(p.app_key, p.app_key)[:18], style="dim"), Text(p.cmdline[:200], style="dim"),
                ]))

        table.clear()
        for key, cells in rows:
            table.add_row(*cells, key=key)
        if selected is not None:
            for idx, (key, _) in enumerate(rows):
                if key == selected:
                    table.move_cursor(row=idx, scroll=False)
                    break

        sort_names = {"cpu": "CPU", "mem": "memory", "io": "disk I/O", "name": "name"}
        t = Text()
        if self.grouped:
            t.append(f" {len(rows)} apps ", style="bold reverse")
            t.append(f"  {len(snap.procs)} processes grouped by app/service/container  ·  sorted by {sort_names[self.sort_key]}")
            t.append("   Enter: show processes  g: raw process list", style="dim")
        else:
            scope = f"processes of {next((g.label for g in snap.groups if g.key == self.only_app), self.only_app)}" \
                if self.only_app else "all processes"
            t.append(f" {len(rows)} ", style="bold reverse")
            t.append(f"  {scope}  ·  sorted by {sort_names[self.sort_key]}")
            t.append("   Esc: back  g: group by app", style="dim")
        if f:
            t.append(f"   filter: '{f}'", style="yellow")
        info.update(t)
        self.update_detail()

    def _group_sort(self, g):
        return {"cpu": (g.cpu, g.mem), "mem": (g.mem, g.cpu), "io": (g.read_bps + g.write_bps, g.cpu),
                "name": (g.label.lower(),)}[self.sort_key]

    def _proc_sort(self, p):
        return {"cpu": (p.cpu, p.rss), "mem": (p.rss, p.cpu), "io": (p.read_bps + p.write_bps, p.cpu),
                "name": (p.name.lower(),)}[self.sort_key]

    def update_detail(self) -> None:
        detail = self.query_one("#apps-detail", Static)
        store: Store | None = getattr(self.app, "store", None)
        table = self.query_one("#apps-table", DataTable)
        key = self.only_app or (self._selected_key(table) if self.grouped else None)
        if not key or store is None:
            detail.update(Text(" Select an app to see its last hour of history.", style="dim"))
            return
        now = time.time()
        hist = store.app_history(key, now - 3600, now)
        label = next((g.label for g in (self.snapshot.groups if self.snapshot else []) if g.key == key), key)
        t = Text(f" {label} - last hour ", style="bold")
        if not hist:
            t.append(" no history yet (recorded every 30s while lshm runs)", style="dim")
        else:
            # Two sparklines share what's left after the label, "CPU"/"MEM" tags and peak values.
            w = max((self.size.width - len(t.plain) - 34) // 2, 8)
            cpus = [h[1] for h in hist]
            mems = [h[2] for h in hist]
            t.append(" CPU ", style="dim")
            t.append_text(sparkline(cpus, w, style="cyan"))
            t.append(f" peak {max(cpus):.0f}%", style="dim")
            t.append("   MEM ", style="dim")
            t.append_text(sparkline(mems, w, style="magenta"))
            t.append(f" peak {human_bytes(max(mems))}", style="dim")
        detail.update(t)


# =============================================================================== security tab


class SecurityView(VerticalScroll):
    BINDINGS = [Binding("r", "app.refresh_security", "Re-scan")]

    def compose(self) -> ComposeResult:
        yield Static(id="sec-summary")
        yield Static(Text(" Listening ports", style="bold"), classes="section")
        yield DataTable(id="ports-table", cursor_type="row", zebra_stripes=True)
        yield Static(id="sec-ssh")
        yield Static(id="sec-reliability")
        yield Static(id="sec-notes")

    def on_mount(self) -> None:
        table = self.query_one("#ports-table", DataTable)
        for label, key, width in [("Port", "port", 6), ("Proto", "proto", 6), ("Address", "addr", 22),
                                  ("Exposure", "exp", 15), ("Process", "proc", 18), ("First seen", "seen", 14),
                                  ("", "new", 5)]:
            table.add_column(label, key=key, width=width)
        self.query_one("#sec-summary", Static).update(Text(" Scanning…", style="dim"))

    def update(self, sec: SecuritySnapshot) -> None:
        table = self.query_one("#ports-table", DataTable)
        table.clear()
        for p in sec.service_ports:
            exp_style = {"all interfaces": "yellow", "interface": "cyan", "local": "dim"}[p.exposure]
            table.add_row(
                _num(str(p.port), "bold"), Text(p.proto), Text(p.addr),
                Text(p.exposure, style=exp_style), Text(p.process),
                Text(_ago(p.first_seen), style="dim"),
                Text("NEW", style="bold reverse yellow") if p.is_new else Text(""),
                key=p.key,
            )

        exposed = len(sec.exposed_ports)
        s = Text()
        s.append(f" {len(sec.service_ports)} listening sockets", style="bold")
        s.append(f" · {exposed} reachable from the network" if exposed else " · all local-only",
                 style="yellow" if exposed else "green")
        new = sum(p.is_new for p in sec.ports)
        if new:
            s.append(f" · {new} new in the last 24h", style="bold yellow")
        hidden = len(sec.ports) - len(sec.service_ports)
        if hidden:
            s.append(f" · {hidden} client UDP sockets on ephemeral ports hidden", style="dim")
        s.append(f"   (scanned {datetime.fromtimestamp(sec.ts):%H:%M:%S}, r to re-scan)", style="dim")
        self.query_one("#sec-summary", Static).update(s)

        ssh = sec.ssh
        t = Text("\n SSH - last 24h", style="bold")
        if ssh.source:
            t.append(f"  (from {ssh.source})", style="dim")
        t.append("\n")
        if not ssh.available:
            t.append(f"  {ssh.note or 'unavailable'}\n", style="dim")
        else:
            style = "yellow" if ssh.failures >= 10 else ("" if ssh.failures else "green")
            t.append(f"  {ssh.failures} failed login attempts from {len(ssh.attackers)} address(es)\n", style=style)
            for a in ssh.attackers[:10]:
                users = ", ".join(sorted(a.users)[:5]) + ("…" if len(a.users) > 5 else "")
                t.append(f"  {a.ip:<40} {a.count:>5}x  last {_ago(a.last):<12} users: {users}\n")
            if ssh.accepted:
                t.append("  Successful logins:\n", style="bold")
                for login in ssh.accepted[:5]:
                    t.append(f"  ✓ {login.user} from {login.ip} via {login.method}, {_ago(login.ts)}\n", style="green")
        self.query_one("#sec-ssh", Static).update(t)

        r = Text("\n Reliability - last 24h\n", style="bold")
        if not sec.failed and not sec.ooms:
            if sec.oom_complete:
                r.append("  ✓ no failed systemd units, no out-of-memory kills\n", style="green")
            else:
                r.append("  ✓ no failed systemd units", style="green")
                r.append("  · OOM kills unknown (kernel log not readable, see note below)\n", style="dim")
        for u in sec.failed:
            r.append(f"  ✗ failed {u.scope} unit ", style="red")
            r.append(u.name, style="bold red")
            r.append(f"  {u.description}  {('since ' + _ago(u.since)) if u.since else ''}\n", style="dim")
            r.append(f"      inspect: {'systemctl --user' if u.scope == 'user' else 'systemctl'} status {u.name}\n",
                     style="dim")
        for k in sec.ooms[:10]:
            size = f" ({human_bytes(k.rss)})" if k.rss else ""
            r.append(f"  ✗ {datetime.fromtimestamp(k.ts):%a %H:%M}  {k.killer} killed ", style="red")
            r.append(f"{k.process}{size}\n", style="bold red")
        self.query_one("#sec-reliability", Static).update(r)

        notes = Text()
        for n in sec.notes:
            notes.append(f"\n ⓘ {n}", style="dim italic")
        self.query_one("#sec-notes", Static).update(notes)


# =============================================================================== history tab

SPANS = [(900, "15m"), (3600, "1h"), (6 * 3600, "6h"), (86400, "24h"), (7 * 86400, "7d")]
GUTTER = 7


class HistoryChart(Widget, can_focus=True):
    """Stacked charts of recorded history with a movable time cursor."""

    DEFAULT_CSS = "HistoryChart { height: 17; }"
    BINDINGS = [
        Binding("left", "move(-1)", "◀", show=False),
        Binding("right", "move(1)", "▶", show=False),
        Binding("shift+left", "move(-10)", "◀◀", show=False),
        Binding("shift+right", "move(10)", "▶▶", show=False),
        Binding("home", "edge(0)", "Oldest", show=False),
        Binding("end", "edge(1)", "Now", show=False),
        Binding("plus,equals_sign", "zoom(-1)", "Zoom in"),
        Binding("minus", "zoom(1)", "Zoom out"),
        Binding("left_square_bracket", "event(-1)", "Prev event"),
        Binding("right_square_bracket", "event(1)", "Next event"),
    ]

    class CursorMoved(Message):
        def __init__(self, ts: float, bucket: dict | None, width: float) -> None:
            super().__init__()
            self.ts, self.bucket, self.width = ts, bucket, width

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.span_idx = 1
        self.end = time.time()
        self.follow = True
        self.cursor_ts = self.end
        self.series: list[dict | None] = []
        self.events = []
        self.store: Store | None = None

    @property
    def span(self) -> float:
        return SPANS[self.span_idx][0]

    @property
    def start(self) -> float:
        return self.end - self.span

    @property
    def ncols(self) -> int:
        return max(self.content_size.width - GUTTER, 10)

    @property
    def bucket_width(self) -> float:
        return self.span / self.ncols

    def reload(self) -> None:
        if self.store is None or self.content_size.width == 0:
            return
        if self.follow:
            self.end = time.time()
            self.cursor_ts = self.end - self.bucket_width / 2
        self.series = self.store.series(self.start, self.end, self.ncols)
        self.events = self.store.events(self.start, self.end)
        self.refresh()
        self._announce()

    def on_resize(self) -> None:
        self.reload()

    def _col(self, ts: float) -> int:
        return min(max(int((ts - self.start) / self.bucket_width), 0), self.ncols - 1)

    def _announce(self) -> None:
        col = self._col(self.cursor_ts)
        bucket = self.series[col] if 0 <= col < len(self.series) else None
        self.post_message(self.CursorMoved(self.cursor_ts, bucket, self.bucket_width))

    def jump(self, ts: float) -> None:
        """Move the cursor to ts, panning the window if needed."""
        self.follow = False
        self.cursor_ts = ts
        if not (self.start <= ts <= self.end):
            self.end = min(ts + self.span / 2, time.time())
        self.reload()

    def action_move(self, cols: int) -> None:
        self.follow = False
        ts = self.cursor_ts + cols * self.bucket_width
        now = time.time()
        if ts > now:
            self.action_edge(1)
            return
        if ts < self.start:
            self.end -= self.start - ts
        elif ts > self.end:
            self.end = min(self.end + (ts - self.end), now)
        self.cursor_ts = ts
        self.reload()

    def action_edge(self, which: int) -> None:
        if which == 1:
            self.follow = True
        else:
            bounds = self.store.bounds() if self.store else None
            self.follow = False
            if bounds:
                self.end = bounds[0] + self.span
                self.cursor_ts = bounds[0]
        self.reload()

    def action_zoom(self, step: int) -> None:
        self.span_idx = min(max(self.span_idx + step, 0), len(SPANS) - 1)
        if not self.follow:
            self.end = min(self.cursor_ts + self.span / 2, time.time())
        self.reload()

    def action_event(self, direction: int) -> None:
        if self.store is None:
            return
        now = time.time()
        evs = self.store.events(now - 30 * 86400, now, limit=5000)
        if direction < 0:
            cands = [e for e in evs if e.ts < self.cursor_ts - self.bucket_width / 2]
            target = max(cands, key=lambda e: e.ts, default=None)
        else:
            cands = [e for e in evs if e.ts > self.cursor_ts + self.bucket_width / 2]
            target = min(cands, key=lambda e: e.ts, default=None)
        if target is None:
            self.app.notify("No more events in that direction.", timeout=2)
            return
        self.jump(target.ts)

    def render(self):
        n = self.ncols
        series = self.series + [None] * (n - len(self.series))
        cur = self._col(self.cursor_ts)

        def col(name):
            return [b[name] if b and b.get(name) is not None else None for b in series[:n]]

        def section(label, values, height, vmax, style, fmt):
            peak = max((v for v in values if v is not None), default=None)
            rows = block_chart(values, height, vmax, style, cursor=cur)
            out = []
            for i, r in enumerate(rows):
                gut = label if i == 0 else (fmt(peak) if i == 1 and peak is not None else "")
                out.append(Text(f"{gut:<{GUTTER - 1}} ", style="bold" if i == 0 else "dim") + r)
            return out

        disk = [None if b is None else (b.get("disk_r") or 0) + (b.get("disk_w") or 0) for b in series[:n]]
        net = [None if b is None else (b.get("net_rx") or 0) + (b.get("net_tx") or 0) for b in series[:n]]
        lines: list[Text] = []
        lines += section("CPU %", col("cpu"), 4, 100, "cyan", lambda p: f"{p:.0f}%")
        lines += section("MEM %", col("mem"), 4, 100, "magenta", lambda p: f"{p:.0f}%")
        dmax = max((v for v in disk if v), default=1)
        nmax = max((v for v in net if v), default=1)
        lines += section("DISK", disk, 2, dmax, "yellow", human_bytes)
        lines += section("NET", net, 2, nmax, "blue", human_bytes)

        marks = [" "] * n
        mstyle = [""] * n
        rank = {"info": 1, "warn": 2, "crit": 3}
        for e in self.events:
            c = self._col(e.ts)
            if rank.get(e.severity, 0) >= rank.get(mstyle[c], 0):
                marks[c] = "▲"
                mstyle[c] = e.severity
        ev = Text(f"{'events':<{GUTTER - 1}} ", style="bold")
        for i, (m, s) in enumerate(zip(marks, mstyle)):
            ev.append(m, style=LEVEL_STYLE.get(s, "") + (" on grey23" if i == cur else ""))
        lines.append(ev)
        lines.append(Text(" " * GUTTER) + time_axis(self.start, self.end, n))
        return Text("\n").join(lines)


class HistoryView(Vertical):
    def compose(self) -> ComposeResult:
        yield Static(id="hist-head")
        yield HistoryChart(id="hist-chart")
        with Horizontal(id="hist-bottom"):
            yield Static(id="hist-moment")
            yield DataTable(id="hist-events", cursor_type="row")

    def on_mount(self) -> None:
        table = self.query_one("#hist-events", DataTable)
        table.add_column("When", key="when", width=11)
        table.add_column("", key="sev", width=1)
        table.add_column("Event", key="title")
        self.query_one(HistoryChart).store = self.app.store

    def refresh_live(self) -> None:
        chart = self.query_one(HistoryChart)
        if chart.follow:
            chart.reload()

    @on(HistoryChart.CursorMoved)
    def _moved(self, msg: HistoryChart.CursorMoved) -> None:
        chart = self.query_one(HistoryChart)
        store: Store = self.app.store
        span_label = SPANS[chart.span_idx][1]

        head = Text()
        head.append(" Time travel ", style="bold reverse")
        head.append(f"  window {span_label}  ·  cursor ")
        head.append(f"{datetime.fromtimestamp(msg.ts):%a %d %b %H:%M:%S}", style="bold")
        head.append("  (LIVE)" if chart.follow else f"  ({human_duration(time.time() - msg.ts)} ago)",
                    style="green" if chart.follow else "yellow")
        head.append("   ←/→ move  shift: x10  +/- zoom  [ ] prev/next event  End: now", style="dim")
        bounds = store.bounds()
        if bounds is None:
            head.append("\n No history recorded yet - leave lshm open, or run `lshm record` in the background.",
                        style="yellow")
        self.query_one("#hist-head", Static).update(head)

        m = Text()
        b = msg.bucket
        if b is None:
            m.append("No samples at this moment (recorder wasn't running).\n", style="dim")
        else:
            m.append("At this moment\n", style="bold")
            m.append(f"  CPU {b['cpu']:.0f}% (peak {b['cpu_max']:.0f}%)   MEM {b['mem']:.0f}%   "
                     f"swap {b['swap'] or 0:.0f}%   load {b['load1'] or 0:.2f}\n")
            m.append(f"  disk ↓{_rate(b['disk_r'] or 0)} ↑{_rate(b['disk_w'] or 0)}   "
                     f"net ↓{_rate(b['net_rx'] or 0)} ↑{_rate(b['net_tx'] or 0)}\n")
            if b.get("psi_mem") is not None:
                m.append(f"  stalls: cpu {b['psi_cpu'] or 0:.1f}%  mem {b['psi_mem'] or 0:.1f}%  "
                         f"io {b['psi_io'] or 0:.1f}%\n", style="dim")
        sts, apps = store.apps_near(msg.ts, window=max(msg.width, 60))
        if apps:
            m.append(f"\nTop apps at {datetime.fromtimestamp(sts):%H:%M:%S}\n", style="bold")
            for a in apps[:7]:
                m.append(f"  {a.label[:24]:<24} {a.cpu:5.1f}%  {human_bytes(a.mem):>7}")
                if a.read_bps + a.write_bps > 1024:
                    m.append(f"  io {_rate(a.read_bps + a.write_bps)}", style="dim")
                m.append("\n")
        near = [e for e in chart.events if abs(e.ts - msg.ts) <= max(msg.width, 60)]
        if near:
            m.append("\nHappening here\n", style="bold")
            for e in near[:5]:
                m.append_text(level_text(e.severity, f"{datetime.fromtimestamp(e.ts):%H:%M:%S} {e.title}"))
                m.append("\n")
                if e.detail:
                    m.append(f"    {e.detail}\n", style="dim")
        self.query_one("#hist-moment", Static).update(m)

        table = self.query_one("#hist-events", DataTable)
        table.clear()
        fmt = "%a %H:%M" if chart.span > 86400 else "%H:%M:%S"
        for e in chart.events:
            table.add_row(Text(datetime.fromtimestamp(e.ts).strftime(fmt), style="dim"),
                          Text(LEVEL_ICON.get(e.severity, "•"), style=LEVEL_STYLE.get(e.severity, "")),
                          Text(e.title), key=str(e.id))
        if not chart.events:
            table.add_row("", "", Text("no events in this window", style="dim"))
        table.border_title = f"Events ({len(chart.events)})"

    @on(DataTable.RowSelected, "#hist-events")
    def _event_selected(self, event: DataTable.RowSelected) -> None:
        chart = self.query_one(HistoryChart)
        key = event.row_key.value if event.row_key else None
        for e in chart.events:
            if str(e.id) == key:
                chart.jump(e.ts)
                chart.focus()
                return


# =============================================================================== app


class LshmApp(App):
    TITLE = "lshm"
    CSS_PATH = "app.tcss"
    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("1", "show_tab('overview')", "Overview"),
        Binding("2", "show_tab('apps')", "Apps"),
        Binding("3", "show_tab('security')", "Security"),
        Binding("4", "show_tab('history')", "History"),
        Binding("space", "toggle_pause", "Pause"),
    ]

    def __init__(self, cfg: Config, store: Store, record: bool = True) -> None:
        super().__init__()
        self.cfg = cfg
        self.store = store
        self.want_record = record
        self.recorder: Recorder | None = None
        self.lock: RecorderLock | None = None
        self.paused = False
        self._busy = {"collect": False, "security": False}
        self.sec: SecuritySnapshot | None = None
        self.snap: SystemSnapshot | None = None
        self.apps_snap: AppsSnapshot | None = None
        self.hist = {k: deque(maxlen=HISTORY_LEN) for k in ("cpu", "mem", "disk", "net")}

    def compose(self) -> ComposeResult:
        yield StatusBar(id="status")
        with TabbedContent(initial="overview"):
            with TabPane("1 Overview", id="overview"):
                with Vertical(id="ov"):
                    with Horizontal(classes="row"):
                        yield CpuPanel("CPU", id="cpu")
                        yield MemPanel("Memory", id="mem")
                    with Horizontal(classes="row"):
                        yield DiskPanel("Disks", id="disk")
                        yield NetPanel("Network", id="net")
                    with Horizontal(classes="row grow"):
                        yield InsightsPanel("Insights", id="insights")
                        yield TopAppsPanel("Top apps", id="topapps")
            with TabPane("2 Apps", id="apps"):
                yield AppsView(id="appsview")
            with TabPane("3 Security", id="security"):
                yield SecurityView(id="secview")
            with TabPane("4 History", id="history"):
                yield HistoryView(id="histview")
        yield Footer()

    def on_mount(self) -> None:
        status = self.query_one(StatusBar)
        if self.want_record:
            self.lock = RecorderLock(self.store.path)
            if self.lock.acquire():
                self.recorder = Recorder(self.store, self.cfg)
                status.rec_state = "● recording history"
            else:
                status.rec_state = "history: recorded by `lshm record`"
        else:
            status.rec_state = "history: not recording"
        self.syscol = SystemCollector()
        self.appcol = AppsCollector()
        self.set_interval(self.cfg.refresh, self.tick)
        self.set_interval(self.cfg.security_interval, self.action_refresh_security)
        self.set_interval(10, self._history_tick)
        self.tick()  # primes per-process CPU counters; the real first frame follows shortly
        self.set_timer(0.8, self.tick)
        self.action_refresh_security()

    def on_unmount(self) -> None:
        if self.lock:
            self.lock.release()

    # -- timers / workers
    def tick(self) -> None:
        # Skip (rather than cancel) if the previous collection is still running: collectors
        # are stateful and not thread-safe, and on a busy machine a scan can exceed the refresh.
        if not self.paused and not self._busy["collect"]:
            self._busy["collect"] = True
            self.run_worker(self._collect, thread=True, group="collect", exit_on_error=False)

    def _collect(self) -> None:
        try:
            apps = self.appcol.collect()
            snap = self.syscol.collect()  # after apps, so even the first CPU sample spans a real interval
            if self.recorder:
                self.recorder.on_system(snap, apps)
            self.call_from_thread(self._apply, snap, apps)
        finally:
            self._busy["collect"] = False

    def action_refresh_security(self) -> None:
        if not self._busy["security"]:
            self._busy["security"] = True
            self.run_worker(self._collect_security, thread=True, group="security", exit_on_error=False)

    def _collect_security(self) -> None:
        try:
            sec = collect_security()
            if self.recorder:
                self.recorder.on_security(sec)
            else:
                self.store.annotate_ports(sec.ports)
            self.call_from_thread(self._apply_security, sec)
        finally:
            self._busy["security"] = False

    def _history_tick(self) -> None:
        if self.query_one(TabbedContent).active == "history":
            self.query_one(HistoryView).refresh_live()

    # -- applying data to widgets
    def _apply(self, snap: SystemSnapshot, apps: AppsSnapshot) -> None:
        if self.paused:
            return
        self.snap, self.apps_snap = snap, apps
        h = self.hist
        h["cpu"].append(snap.cpu_percent)
        h["mem"].append(snap.mem_percent)
        h["disk"].append(snap.disk_read_bps + snap.disk_write_bps)
        h["net"].append(snap.net_rx_bps + snap.net_tx_bps)
        self.query_one(CpuPanel).set({"snap": snap, "cfg": self.cfg, "hist": list(h["cpu"])})
        self.query_one(MemPanel).set({"snap": snap, "cfg": self.cfg, "hist": list(h["mem"])})
        self.query_one(DiskPanel).set({"snap": snap, "cfg": self.cfg, "hist": list(h["disk"])})
        self.query_one(NetPanel).set({"snap": snap, "cfg": self.cfg, "hist": list(h["net"])})
        self.query_one(TopAppsPanel).set(apps)
        self._update_insights()
        if self.query_one(TabbedContent).active == "apps":
            self.query_one(AppsView).update(apps)
        else:
            self.query_one(AppsView).snapshot = apps

    def _apply_security(self, sec: SecuritySnapshot) -> None:
        self.sec = sec
        self.query_one(SecurityView).update(sec)
        self._update_insights()

    def _update_insights(self) -> None:
        if self.snap is None:
            return
        insights = resource_insights(self.snap, self.apps_snap, self.cfg) + security_insights(self.sec)
        self.query_one(InsightsPanel).set(insights)
        status = self.query_one(StatusBar)
        status.health = overall(insights)
        status.refresh()

    # -- actions
    def action_show_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab

    @on(TabbedContent.TabActivated)
    def _tab_changed(self, event: TabbedContent.TabActivated) -> None:
        tab = self.query_one(TabbedContent).active
        if tab == "apps":
            view = self.query_one(AppsView)
            if self.apps_snap:
                view.update(self.apps_snap)
            view.query_one(DataTable).focus()
        elif tab == "history":
            chart = self.query_one(HistoryChart)
            chart.reload()
            chart.focus()
        elif tab == "security":
            self.query_one("#ports-table").focus()

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        status = self.query_one(StatusBar)
        status.paused = self.paused
        status.refresh()
