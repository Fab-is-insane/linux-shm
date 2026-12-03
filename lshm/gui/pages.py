"""The four pages of the LSHM window: Overview, Apps, Security, History."""

from __future__ import annotations

import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

from lshm.actions import can_close, close_app, still_running  # noqa: E402
from lshm.collectors.apps import AppsSnapshot  # noqa: E402
from lshm.collectors.security import SecuritySnapshot  # noqa: E402
from lshm.collectors.system import SystemSnapshot  # noqa: E402
from lshm.gui.charts import COLORS, CoreBars, HistoryChart, LineGraph, UsageBar  # noqa: E402
from lshm.insights import Insight  # noqa: E402
from lshm.util import classify, human_bytes, human_duration  # noqa: E402
from lshm.views import (  # noqa: E402
    SORT_NAMES, SPANS, ago, apps_view, group_sort_value, moment_lines, port_summary, proc_sort_value, procs_view,
    rate,
)

LEVEL_ICON = {"ok": "object-select-symbolic", "info": "dialog-information-symbolic",
              "warn": "dialog-warning-symbolic", "crit": "dialog-error-symbolic"}
LEVEL_ORDER = {"crit": 0, "warn": 1, "info": 2, "ok": 3}


def label(text: str = "", css: tuple = (), xalign: float = 0.0, ellipsize: bool = False,
          wrap: bool = False, hexpand: bool = False, width: int | None = None) -> Gtk.Label:
    lb = Gtk.Label(label=text, xalign=xalign, hexpand=hexpand)
    for c in css:
        lb.add_css_class(c)
    if ellipsize:
        lb.set_ellipsize(Pango.EllipsizeMode.END)
    if wrap:
        lb.set_wrap(True)
        lb.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if width:
        lb.set_size_request(width, -1)
    return lb


def badge(text: str, level: str) -> Gtk.Label:
    lb = label(text, ("badge", level), xalign=0.5)
    lb.set_valign(Gtk.Align.CENTER)
    return lb


def level_icon(level: str) -> Gtk.Image:
    img = Gtk.Image.new_from_icon_name(LEVEL_ICON.get(level, LEVEL_ICON["info"]))
    img.add_css_class(f"level-{level}")
    return img


def action_row(title: str, subtitle: str = "") -> Adw.ActionRow:
    row = Adw.ActionRow(title=title, subtitle=subtitle)
    row.set_use_markup(False)
    return row


def copy_text(widget: Gtk.Widget, text: str) -> None:
    provider = Gdk.ContentProvider.new_for_bytes("text/plain;charset=utf-8", GLib.Bytes.new(text.encode()))
    widget.get_clipboard().set_content(provider)


class GroupRows:
    """Rows of an Adw.PreferencesGroup that are rebuilt on every update."""

    def __init__(self, group: Adw.PreferencesGroup) -> None:
        self.group = group
        self.rows: list[Gtk.Widget] = []

    def clear(self) -> None:
        for r in self.rows:
            self.group.remove(r)
        self.rows = []

    def add(self, row: Gtk.Widget) -> Gtk.Widget:
        self.group.add(row)
        self.rows.append(row)
        return row


# =============================================================================== overview


class StatCard(Gtk.Box):
    def __init__(self, title: str, color: str, vmax: float | None = None) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.add_css_class("card")
        self.add_css_class("stat")
        head = Gtk.Box(spacing=8)
        head.append(label(title, ("heading",), hexpand=True))
        self.value = label("…", ("stat-value",), xalign=1)
        head.append(self.value)
        self.append(head)
        self.graph = LineGraph(color, height=64, vmax=vmax)
        self.append(self.graph)
        self.extra = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.append(self.extra)
        self.caption = label("", ("caption", "dim-label"), wrap=True)
        self.append(self.caption)


class BarRow(Gtk.Box):
    """`name  [bar]  detail` on one line."""

    def __init__(self, name: str, name_width: int = 64) -> None:
        super().__init__(spacing=10)
        self.name = label(name, ("caption",), ellipsize=True, width=name_width)
        self.bar = UsageBar()
        self.detail = label("", ("caption", "numeric"), xalign=1, width=150)
        self.append(self.name)
        self.append(self.bar)
        self.append(self.detail)


class OverviewPage(Gtk.ScrolledWindow):
    def __init__(self, win) -> None:
        super().__init__(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.win = win
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                      margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        clamp = Adw.Clamp(maximum_size=1400, child=box)
        self.set_child(clamp)

        grid = Gtk.Grid(column_spacing=12, row_spacing=12, column_homogeneous=True)
        self.cpu = StatCard("CPU", COLORS["cpu"], vmax=100)
        self.cores = CoreBars()
        self.cpu.extra.append(self.cores)
        self.mem = StatCard("Memory", COLORS["mem"], vmax=100)
        self.ram_row, self.swap_row = BarRow("RAM"), BarRow("Swap")
        self.mem.extra.append(self.ram_row)
        self.mem.extra.append(self.swap_row)
        self.disk = StatCard("Disks", COLORS["disk"])
        self.mount_rows: dict[str, BarRow] = {}
        self.net = StatCard("Network", COLORS["net"])
        self.nic_label = label("", ("caption", "numeric"), wrap=True)
        self.net.extra.append(self.nic_label)
        grid.attach(self.cpu, 0, 0, 1, 1)
        grid.attach(self.mem, 1, 0, 1, 1)
        grid.attach(self.disk, 0, 1, 1, 1)
        grid.attach(self.net, 1, 1, 1, 1)
        box.append(grid)

        lower = Gtk.Box(spacing=12, homogeneous=True)
        self.insights = Adw.PreferencesGroup(title="Insights")
        self.insight_rows = GroupRows(self.insights)
        self._insight_key: tuple = ()
        lower.append(self.insights)
        self.top = Adw.PreferencesGroup(title="Top apps", description="Grouped by app, service or container")
        self.top_rows: list[tuple[Adw.ActionRow, Gtk.Label]] = []
        for _ in range(8):
            row = action_row("")
            row.set_activatable(True)
            value = label("", ("numeric", "dim-label"), xalign=1)
            row.add_suffix(value)
            row.connect("activated", self._top_activated)
            row.app_key = None
            row.set_visible(False)
            self.top.add(row)
            self.top_rows.append((row, value))
        lower.append(self.top)
        box.append(lower)

    def _top_activated(self, row) -> None:
        if row.app_key:
            self.win.show_app(row.app_key)

    def update(self, snap: SystemSnapshot, apps: AppsSnapshot, hist: dict, cfg) -> None:
        th = cfg.thresholds
        # CPU
        self.cpu.value.set_text(f"{snap.cpu_percent:.0f}%")
        self.cpu.graph.set_values(hist["cpu"])
        self.cores.set([(p, classify(p, *th.cpu)) for p in snap.per_cpu])
        extra = [f"load {snap.load[0]:.2f} {snap.load[1]:.2f} {snap.load[2]:.2f}", f"{snap.ncpu} CPUs"]
        if snap.cpu_temp is not None:
            extra.append(f"{snap.cpu_temp:.0f} °C")
        if snap.psi_cpu is not None:
            extra.append(f"waiting {snap.psi_cpu:.1f}%")
        self.cpu.caption.set_text("  ·  ".join(extra))
        # Memory
        self.mem.value.set_text(f"{snap.mem_percent:.0f}%")
        self.mem.graph.set_values(hist["mem"])
        self.ram_row.bar.set(snap.mem_percent, classify(snap.mem_percent, *th.memory))
        self.ram_row.detail.set_text(f"{human_bytes(snap.mem_used)} / {human_bytes(snap.mem_total)}")
        self.swap_row.set_visible(bool(snap.swap_total))
        if snap.swap_total:
            self.swap_row.bar.set(snap.swap_percent, classify(snap.swap_percent, *th.swap))
            self.swap_row.detail.set_text(f"{human_bytes(snap.swap_used)} / {human_bytes(snap.swap_total)}")
        cap = f"available {human_bytes(snap.mem_available)}"
        if snap.psi_mem is not None:
            cap += f"  ·  stalled {snap.psi_mem:.1f}%"
        self.mem.caption.set_text(cap + ("" if snap.swap_total else "  ·  no swap"))
        # Disks
        self.disk.value.set_text(rate(snap.disk_read_bps + snap.disk_write_bps))
        self.disk.graph.set_values(hist["disk"])
        seen = set()
        for m in snap.mounts[:6]:
            seen.add(m.mountpoint)
            row = self.mount_rows.get(m.mountpoint)
            if row is None:
                row = self.mount_rows[m.mountpoint] = BarRow(m.mountpoint, 90)
                row.set_tooltip_text(f"{m.device} ({m.fstype})")
                self.disk.extra.append(row)
            row.bar.set(m.percent, classify(m.percent, *th.disk))
            row.detail.set_text(f"{m.percent:.0f}%  ·  {human_bytes(m.free)} free")
        for mp in [mp for mp in self.mount_rows if mp not in seen]:
            self.disk.extra.remove(self.mount_rows.pop(mp))
        cap = f"read {rate(snap.disk_read_bps)}  ·  write {rate(snap.disk_write_bps)}"
        if snap.psi_io is not None:
            cap += f"  ·  waiting {snap.psi_io:.1f}%"
        self.disk.caption.set_text(cap)
        # Network
        self.net.value.set_text(rate(snap.net_rx_bps + snap.net_tx_bps))
        self.net.graph.set_values(hist["net"])
        self.net.caption.set_text(f"↓ {rate(snap.net_rx_bps)}  ·  ↑ {rate(snap.net_tx_bps)}")
        lines = []
        for nic in snap.interfaces[:4]:
            ip = nic.ipv4[0] if nic.ipv4 else "no IPv4"
            lines.append(f"{nic.name}  {'up' if nic.is_up else 'down'}  {ip}  ↓{rate(nic.rx_bps)} ↑{rate(nic.tx_bps)}")
        self.nic_label.set_text("\n".join(lines))
        # Top apps
        top = sorted(apps.groups, key=lambda g: (g.cpu, g.mem), reverse=True)[:len(self.top_rows)]
        for i, (row, value) in enumerate(self.top_rows):
            if i < len(top):
                g = top[i]
                row.set_title(g.label)
                row.set_subtitle(f"{g.kind} · {g.num_procs} process{'es' if g.num_procs != 1 else ''}")
                value.set_text(f"{g.cpu:5.1f}%   {human_bytes(g.mem)}")
                row.app_key = g.key
                row.set_visible(True)
            else:
                row.set_visible(False)

    def set_insights(self, insights: list[Insight]) -> None:
        ordered = sorted(insights, key=lambda i: LEVEL_ORDER.get(i.severity, 9))
        key = tuple((i.severity, i.text) for i in ordered)
        if key == self._insight_key:
            return
        self._insight_key = key
        self.insight_rows.clear()
        for i in ordered:
            row = action_row(i.text)
            row.add_prefix(level_icon(i.severity))
            self.insight_rows.add(row)


# =============================================================================== apps


APP_COLS = [("App", None, 0.0), ("Kind", 80, 0.0), ("Procs", 50, 1.0), ("CPU", 60, 1.0),
            ("Memory", 72, 1.0), ("Disk read", 84, 1.0), ("Disk write", 84, 1.0)]
PROC_COLS = [("PID", 56, 1.0), ("Name", 110, 0.0), ("User", 72, 0.0), ("CPU", 52, 1.0), ("Memory", 64, 1.0),
             ("Disk R/W", 104, 1.0), ("App", 100, 0.0), ("Command", None, 0.0)]


class Table(Gtk.Box):
    """A header plus a ListBox whose rows are kept (and re-sorted) across updates."""

    def __init__(self, cols) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.cols = cols
        header = Gtk.Box(spacing=12)
        header.add_css_class("table-header")
        for title, width, xalign in cols:
            header.append(label(title, xalign=xalign, width=width, hexpand=width is None, ellipsize=True))
        self.append(header)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.listbox.set_sort_func(self._sort)
        self.listbox.set_filter_func(lambda row: row.visible_flag)
        scroller = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER, child=self.listbox)
        self.append(scroller)
        self.rows: dict[str, Gtk.ListBoxRow] = {}
        self.descending = True

    def _sort(self, a, b) -> int:
        if a.sort_value == b.sort_value:
            return 0
        less = a.sort_value < b.sort_value
        return (1 if less else -1) if self.descending else (-1 if less else 1)

    def _new_row(self, key: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.key = key
        row.data, row.sort_value, row.visible_flag = None, (), True  # sort/filter run on append
        box = Gtk.Box(spacing=12)
        box.add_css_class("table-row")
        row.cells = []
        for _title, width, xalign in self.cols:
            lb = label("", ("numeric",) if xalign == 1.0 else (), xalign=xalign, width=width,
                       hexpand=width is None, ellipsize=True)
            row.cells.append(lb)
            box.append(lb)
        row.set_child(box)
        self.listbox.append(row)
        self.rows[key] = row
        return row

    def update(self, items: list[tuple[str, object, tuple, list[str], bool]], descending: bool) -> None:
        """items: (key, data, sort_value, cell_texts, visible)."""
        self.descending = descending
        seen = set()
        for key, data, sort_value, texts, visible in items:
            seen.add(key)
            row = self.rows.get(key) or self._new_row(key)
            row.data, row.sort_value, row.visible_flag = data, sort_value, visible
            for lb, text in zip(row.cells, texts):
                if lb.get_text() != text:
                    lb.set_text(text)
        for key in [k for k in self.rows if k not in seen]:
            self.listbox.remove(self.rows.pop(key))
        self.listbox.invalidate_sort()
        self.listbox.invalidate_filter()

    def selected_data(self):
        row = self.listbox.get_selected_row()
        return getattr(row, "data", None) if row is not None else None

    def select_key(self, key: str) -> None:
        row = self.rows.get(key)
        if row is not None:
            self.listbox.select_row(row)
            row.grab_focus()


SORT_KEYS = ["cpu", "mem", "io", "name"]


class AppsPage(Gtk.Box):
    def __init__(self, win) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.snapshot: AppsSnapshot | None = None
        self.only_app: str | None = None
        self.grouped = True

        bar = Gtk.Box(spacing=8, margin_top=12, margin_bottom=6, margin_start=12, margin_end=12)
        self.back = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Back to all apps", visible=False)
        self.back.connect("clicked", lambda *_: self.show_groups())
        bar.append(self.back)
        self.search = Gtk.SearchEntry(placeholder_text="Filter by name, user or command", hexpand=True)
        self.search.connect("search-changed", lambda *_: self.redraw())
        bar.append(self.search)
        bar.append(label("Sort by", ("dim-label",)))
        self.sort = Gtk.DropDown.new_from_strings(["CPU", "Memory", "Disk I/O", "Name"])
        self.sort.connect("notify::selected", lambda *_: self.redraw())
        bar.append(self.sort)
        self.group_toggle = Gtk.ToggleButton(label="Group by app", active=True)
        self.group_toggle.connect("toggled", self._group_toggled)
        bar.append(self.group_toggle)
        self.append(bar)
        self.info = label("", ("dim-label", "caption"), xalign=0, ellipsize=True)
        self.info.set_margin_start(14)
        self.info.set_margin_bottom(4)
        self.append(self.info)

        self.stack = Gtk.Stack(vexpand=True)
        self.apps_table = Table(APP_COLS)
        self.procs_table = Table(PROC_COLS)
        self.stack.add_named(self.apps_table, "apps")
        self.stack.add_named(self.procs_table, "procs")
        self.append(self.stack)
        self.apps_table.listbox.connect("row-activated", self._app_activated)
        self.apps_table.listbox.connect("row-selected", lambda *_: self.update_detail())
        self.procs_table.listbox.connect("row-selected", lambda *_: self.update_detail())

        # Detail bar for the selected app
        detail = Gtk.Box(spacing=16, margin_top=6, margin_bottom=12, margin_start=12, margin_end=12)
        detail.add_css_class("card")
        detail.add_css_class("detail-bar")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.CENTER)
        text.set_size_request(200, -1)
        self.detail_title = label("Select an app", ("heading",), ellipsize=True)
        self.detail_sub = label("", ("caption", "dim-label"), ellipsize=True)
        text.append(self.detail_title)
        text.append(self.detail_sub)
        detail.append(text)
        graphs = Gtk.Box(spacing=12, hexpand=True)
        self.detail_cpu, self.detail_mem = LineGraph(COLORS["cpu"], 40), LineGraph(COLORS["mem"], 40)
        self.detail_cpu_lb = label("CPU, last hour", ("caption", "dim-label"), ellipsize=True)
        self.detail_mem_lb = label("Memory, last hour", ("caption", "dim-label"), ellipsize=True)
        for lb, graph in ((self.detail_cpu_lb, self.detail_cpu), (self.detail_mem_lb, self.detail_mem)):
            col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True)
            col.append(lb)
            col.append(graph)
            graphs.append(col)
        detail.append(graphs)
        buttons = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
        self.procs_btn = Gtk.Button(label="Processes")
        self.procs_btn.connect("clicked", lambda *_: self._drill(self._detail_key))
        self.close_btn = Gtk.Button(label="Close App…")
        self.close_btn.add_css_class("destructive-action")
        self.close_btn.connect("clicked", self._close_clicked)
        buttons.append(self.procs_btn)
        buttons.append(self.close_btn)
        detail.append(buttons)
        self.append(detail)
        self._detail_key: str | None = None
        self._detail_loaded = (None, 0.0)

    # -- state
    @property
    def sort_key(self) -> str:
        return SORT_KEYS[self.sort.get_selected()]

    def _group_toggled(self, btn) -> None:
        self.grouped = btn.get_active()
        self.only_app = None
        self.redraw()

    def _app_activated(self, _lb, row) -> None:
        self._drill(row.key)

    def _drill(self, key: str | None) -> None:
        if not key:
            return
        self.only_app = key
        self.grouped = False
        self.redraw()

    def show_groups(self) -> None:
        self.only_app = None
        self.grouped = True
        if not self.group_toggle.get_active():
            self.group_toggle.set_active(True)
        self.redraw()

    def show_app(self, key: str) -> None:
        self.show_groups()
        self.search.set_text("")
        GLib.idle_add(lambda: (self.apps_table.select_key(key), False)[1])

    def update(self, snap: AppsSnapshot) -> None:
        self.snapshot = snap
        self.redraw()

    def redraw(self) -> None:
        snap = self.snapshot
        if snap is None:
            return
        sort, text = self.sort_key, self.search.get_text()
        descending = sort != "name"
        self.back.set_visible(self.only_app is not None)
        if self.grouped and self.only_app is None:
            self.stack.set_visible_child_name("apps")
            shown = {g.key for g in apps_view(snap.groups, sort, text)}
            items = []
            for g in snap.groups:
                items.append((g.key, g, group_sort_value(sort, g), [
                    g.label, g.kind, str(g.num_procs), f"{g.cpu:.1f}%", human_bytes(g.mem),
                    rate(g.read_bps) if g.read_bps else "–", rate(g.write_bps) if g.write_bps else "–",
                ], g.key in shown))
            self.apps_table.update(items, descending)
            self.info.set_text(f"{len(shown)} apps  ·  {len(snap.procs)} processes grouped by app, service or "
                               f"container  ·  sorted by {SORT_NAMES[sort]}  ·  double-click an app to see its processes")
        else:
            self.stack.set_visible_child_name("procs")
            labels = {g.key: g.label for g in snap.groups}
            shown_procs = procs_view(snap.procs, sort, text, self.only_app)
            shown = {p.pid for p in shown_procs}
            items = []
            for p in snap.procs:
                io = "–" if not (p.read_bps or p.write_bps) else f"{rate(p.read_bps)} / {rate(p.write_bps)}"
                items.append((str(p.pid), p, proc_sort_value(sort, p), [
                    str(p.pid), p.name, p.user, f"{p.cpu:.1f}%", human_bytes(p.rss), io,
                    labels.get(p.app_key, p.app_key), p.cmdline,
                ], p.pid in shown))
            self.procs_table.update(items, descending)
            scope = f"processes of {labels.get(self.only_app, self.only_app)}" if self.only_app else "all processes"
            self.info.set_text(f"{len(shown)} {scope}  ·  sorted by {SORT_NAMES[sort]}")
        self.update_detail()

    # -- detail bar
    def _current_group(self):
        snap = self.snapshot
        if snap is None:
            return None
        if self.stack.get_visible_child_name() == "apps":
            return self.apps_table.selected_data()
        key = self.only_app
        if key is None:
            proc = self.procs_table.selected_data()
            key = proc.app_key if proc is not None else None
        return next((g for g in snap.groups if g.key == key), None)

    def update_detail(self) -> None:
        g = self._current_group()
        self._detail_key = g.key if g else None
        self.procs_btn.set_sensitive(g is not None and self.only_app is None)
        if g is None:
            self.detail_title.set_text("Select an app")
            self.detail_sub.set_text("Its last hour of history and actions appear here.")
            self.close_btn.set_sensitive(False)
            self.detail_cpu.set_values([])
            self.detail_mem.set_values([])
            return
        self.detail_title.set_text(g.label)
        self.detail_sub.set_text(f"{g.kind}  ·  {g.num_procs} process{'es' if g.num_procs != 1 else ''}  ·  "
                                 f"{', '.join(sorted(g.users))[:40]}")
        ok, why = can_close(g)
        self.close_btn.set_sensitive(ok)
        self.close_btn.set_tooltip_text(why or "Ask every process of this app to quit")
        # History from the store: reload when the app changes, else every 30 s.
        now = time.time()
        if self._detail_loaded[0] != g.key or now - self._detail_loaded[1] > 30:
            self._detail_loaded = (g.key, now)
            hist = self.win.app.store.app_history(g.key, now - 3600, now)
            cpus, mems = [h[1] for h in hist], [h[2] for h in hist]
            self.detail_cpu.points = self.detail_mem.points = max(len(hist), 2)
            self.detail_cpu.set_values(cpus)
            self.detail_mem.set_values(mems)
            if hist:
                self.detail_cpu_lb.set_text(f"CPU, last hour  ·  peak {max(cpus):.0f}%")
                self.detail_mem_lb.set_text(f"Memory, last hour  ·  peak {human_bytes(max(mems))}")
            else:
                self.detail_cpu_lb.set_text("CPU, last hour  ·  no history yet (sampled every 30 s)")
                self.detail_mem_lb.set_text("Memory, last hour")

    def _close_clicked(self, _btn) -> None:
        g = self._current_group()
        if g is None:
            return
        dialog = Adw.AlertDialog(
            heading=f"Close {g.label}?",
            body=f"Unsaved work in {g.label} may be lost. LSHM asks its {g.num_procs} "
                 f"process{'es' if g.num_procs != 1 else ''} to quit (SIGTERM).",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("close", "Close App")
        dialog.set_response_appearance("close", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, r: r == "close" and self._do_close(g))
        dialog.present(self.win)

    def _do_close(self, g) -> None:
        out = close_app(g, store=self.win.app.store)
        self.win.toast(out.message)
        if out.ok:
            GLib.timeout_add_seconds(5, self._check_closed, g)

    def _check_closed(self, g) -> bool:
        if still_running(g):
            dialog = Adw.AlertDialog(
                heading=f"{g.label} is still running",
                body="It did not quit within 5 seconds. Force quit (SIGKILL) ends it immediately; "
                     "any unsaved work is lost.",
            )
            dialog.add_response("cancel", "Leave It Running")
            dialog.add_response("kill", "Force Quit")
            dialog.set_response_appearance("kill", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")
            dialog.connect("response", lambda _d, r: r == "kill" and
                           self.win.toast(close_app(g, force=True, store=self.win.app.store).message))
            dialog.present(self.win)
        return False


# =============================================================================== security


class SecurityPage(Adw.PreferencesPage):
    def __init__(self, win) -> None:
        super().__init__()
        self.win = win
        self.ports = Adw.PreferencesGroup(title="Listening ports", description="Scanning…")
        rescan = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Scan again", valign=Gtk.Align.CENTER)
        rescan.add_css_class("flat")
        rescan.connect("clicked", lambda *_: win.app.refresh_security())
        self.ports.set_header_suffix(rescan)
        self.ssh = Adw.PreferencesGroup(title="SSH logins — last 24 hours")
        self.reliability = Adw.PreferencesGroup(title="Reliability — last 24 hours")
        self.notes = Adw.PreferencesGroup(title="Missing data")
        for g in (self.ports, self.ssh, self.reliability, self.notes):
            self.add(g)
        self.notes.set_visible(False)
        self.rows = {g: GroupRows(g) for g in (self.ports, self.ssh, self.reliability, self.notes)}

    def update(self, sec: SecuritySnapshot) -> None:
        ps = port_summary(sec)
        desc = f"{ps.listening} listening sockets  ·  "
        desc += f"{ps.exposed} reachable from the network" if ps.exposed else "all local-only"
        if ps.new:
            desc += f"  ·  {ps.new} new in the last 24 h"
        if ps.hidden:
            desc += f"  ·  {ps.hidden} client UDP sockets hidden"
        desc += f"  ·  scanned {datetime.fromtimestamp(sec.ts):%H:%M:%S}"
        self.ports.set_description(desc)
        rows = self.rows[self.ports]
        rows.clear()
        exposure_level = {"all interfaces": "warn", "interface": "info", "local": "dim"}
        for p in sec.service_ports:
            seen = f"first seen {datetime.fromtimestamp(p.first_seen):%d %b %H:%M}" if p.first_seen else "not recorded"
            row = action_row(f"{p.port}/{p.proto}", f"{p.addr}  ·  {p.process}  ·  {seen}")
            if p.is_new:
                row.add_suffix(badge("NEW", "crit"))
            row.add_suffix(badge(p.exposure, exposure_level[p.exposure]))
            rows.add(row)
        if not sec.service_ports:
            rows.add(action_row("No listening ports"))

        ssh, rows = sec.ssh, self.rows[self.ssh]
        rows.clear()
        self.ssh.set_description(f"From {ssh.source}" if ssh.source else "")
        if not ssh.available:
            row = action_row("Not available", ssh.note or "")
            row.add_prefix(level_icon("info"))
            rows.add(row)
        else:
            level = "warn" if ssh.failures >= 10 else ("info" if ssh.failures else "ok")
            row = action_row(f"{ssh.failures} failed login attempt{'s' if ssh.failures != 1 else ''}",
                             f"from {len(ssh.attackers)} address{'es' if len(ssh.attackers) != 1 else ''}")
            row.add_prefix(level_icon(level))
            rows.add(row)
            for a in ssh.attackers[:10]:
                users = ", ".join(sorted(a.users)[:5]) + ("…" if len(a.users) > 5 else "")
                row = action_row(a.ip, f"tried: {users}")
                row.add_suffix(label(f"{a.count}×  ·  last {ago(a.last)}", ("numeric", "dim-label")))
                rows.add(row)
            for login in ssh.accepted[:5]:
                row = action_row(f"{login.user} logged in from {login.ip}", f"{login.method}, {ago(login.ts)}")
                row.add_prefix(level_icon("ok"))
                rows.add(row)

        rows = self.rows[self.reliability]
        rows.clear()
        for u in sec.failed:
            since = f"  ·  failed {ago(u.since)}" if u.since else ""
            row = action_row(f"Failed {u.scope} unit: {u.name}", (u.description or "") + since)
            row.add_prefix(level_icon("crit"))
            cmd = f"systemctl{' --user' if u.scope == 'user' else ''} status {u.name}"
            copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=f"Copy “{cmd}”", valign=Gtk.Align.CENTER)
            copy.add_css_class("flat")
            copy.connect("clicked", lambda _b, c=cmd: (copy_text(self, c), self.win.toast(f"Copied: {c}")))
            row.add_suffix(copy)
            rows.add(row)
        for k in sec.ooms[:10]:
            size = f" ({human_bytes(k.rss)})" if k.rss else ""
            row = action_row(f"Out of memory: {k.killer} killed {k.process}{size}",
                             f"{datetime.fromtimestamp(k.ts):%a %H:%M}")
            row.add_prefix(level_icon("crit"))
            rows.add(row)
        if not sec.failed and not sec.ooms:
            text = ("No failed systemd units, no out-of-memory kills" if sec.oom_complete
                    else "No failed systemd units  ·  OOM kills unknown (kernel log not readable)")
            row = action_row(text)
            row.add_prefix(level_icon("ok" if sec.oom_complete else "info"))
            rows.add(row)

        rows = self.rows[self.notes]
        rows.clear()
        notes = list(sec.notes)
        self.notes.set_visible(bool(notes))
        for n in notes:
            row = action_row(n)
            row.add_prefix(level_icon("info"))
            rows.add(row)


# =============================================================================== history


class HistoryPage(Gtk.Box):
    def __init__(self, win) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.win = win
        store = win.app.store
        bar = Gtk.Box(spacing=8, margin_top=12, margin_start=12, margin_end=12)
        self.span = Gtk.DropDown.new_from_strings([f"Last {lb}" for _s, lb in SPANS])
        self.span.set_selected(1)
        self.span.connect("notify::selected", lambda *_: self.chart.set_span(self.span.get_selected()))
        bar.append(self.span)
        prev = Gtk.Button(icon_name="go-previous-symbolic", tooltip_text="Previous event  [")
        prev.connect("clicked", lambda *_: self._step(-1))
        nxt = Gtk.Button(icon_name="go-next-symbolic", tooltip_text="Next event  ]")
        nxt.connect("clicked", lambda *_: self._step(1))
        events_box = Gtk.Box()
        events_box.add_css_class("linked")
        events_box.append(prev)
        events_box.append(nxt)
        bar.append(events_box)
        self.live_btn = Gtk.Button(label="Now", tooltip_text="Back to live  (End)")
        self.live_btn.connect("clicked", lambda *_: self.chart.live())
        bar.append(self.live_btn)
        self.cursor_label = label("", ("numeric",), hexpand=True, xalign=1, ellipsize=True)
        bar.append(self.cursor_label)
        self.append(bar)
        hint = label("Click or drag on the chart to travel in time  ·  scroll to zoom  ·  ← → step  ·  "
                     "[ ] jump between events", ("caption", "dim-label"), ellipsize=True)
        hint.set_margin_start(14)
        self.append(hint)

        self.chart = HistoryChart(store, win.app.cfg.history_interval)
        self.chart.set_margin_start(12)
        self.chart.set_margin_end(12)
        self.chart.connect("cursor-moved", self._moved)
        self.append(self.chart)

        bottom = Gtk.Box(spacing=12, homogeneous=True, vexpand=True, margin_start=12, margin_end=12, margin_bottom=12)
        self.moment = label("", wrap=True)
        self.moment.set_valign(Gtk.Align.START)
        self.moment.set_selectable(True)
        moment_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        moment_card.add_css_class("card")
        moment_card.add_css_class("detail-bar")
        moment_card.append(Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                              child=self.moment))
        bottom.append(moment_card)
        events_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.events_title = label("Events", ("heading",))
        events_col.append(self.events_title)
        self.events = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE)
        self.events.add_css_class("boxed-list")
        self.events.connect("row-activated", self._event_activated)
        events_col.append(Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                             child=self.events))
        bottom.append(events_col)
        self.append(bottom)
        self._event_ids: tuple = ()

    def _step(self, direction: int) -> None:
        if not self.chart.step_event(direction):
            self.win.toast("No more events in that direction.")

    def refresh_live(self) -> None:
        if self.chart.follow:
            self.chart.reload()

    def _event_activated(self, _lb, row) -> None:
        if getattr(row, "event_ts", None):
            self.chart.jump(row.event_ts)
            self.chart.grab_focus()

    def _moved(self, chart: HistoryChart) -> None:
        store = self.win.app.store
        ts = chart.cursor_ts
        when = f"{datetime.fromtimestamp(ts):%a %d %b  %H:%M:%S}"
        state = "LIVE" if chart.follow else f"{human_duration(time.time() - ts)} ago"
        self.cursor_label.set_markup(f"<b>{when}</b>  <span alpha='60%'>({state})</span>")
        self.live_btn.set_sensitive(not chart.follow)
        if self.span.get_selected() != chart.span_idx:
            self.span.set_selected(chart.span_idx)

        parts = []
        b = chart.bucket_at_cursor()
        if store.bounds() is None:
            parts.append("<b>No history recorded yet.</b>\nLSHM records while it is open; turn on "
                         "“Keep recording when closed” in the menu to fill the gaps.")
        elif b is None:
            parts.append("<b>No samples at this moment</b>\n<span alpha='60%'>LSHM wasn't recording then.</span>")
        else:
            usage, io, stalls = moment_lines(b)
            parts.append(f"<b>At this moment</b>\n{GLib.markup_escape_text(usage)}\n{GLib.markup_escape_text(io)}")
            if stalls:
                parts.append(f"<span alpha='60%'>{GLib.markup_escape_text(stalls)}</span>")
        window = max(chart.bucket_width, 60)
        sts, apps = store.apps_near(ts, window=window)
        if apps:
            lines = [f"\n<b>Top apps at {datetime.fromtimestamp(sts):%H:%M:%S}</b>"]
            for a in apps[:7]:
                io = f"  ·  io {rate(a.read_bps + a.write_bps)}" if a.read_bps + a.write_bps > 1024 else ""
                lines.append(f"{GLib.markup_escape_text(a.label[:28])}  —  {a.cpu:.1f}%  ·  {human_bytes(a.mem)}{io}")
            parts.append("\n".join(lines))
        near = [e for e in chart.events if abs(e.ts - ts) <= window]
        if near:
            lines = ["\n<b>Happening here</b>"]
            for e in near[:5]:
                lines.append(f"{datetime.fromtimestamp(e.ts):%H:%M:%S}  {GLib.markup_escape_text(e.title)}")
            parts.append("\n".join(lines))
        self.moment.set_markup("\n".join(parts))

        ids = tuple(e.id for e in chart.events)
        if ids != self._event_ids:
            self._event_ids = ids
            while (child := self.events.get_first_child()) is not None:
                self.events.remove(child)
            fmt = "%a %H:%M" if chart.span > 86400 else "%H:%M:%S"
            for e in chart.events:
                row = action_row(e.title, f"{datetime.fromtimestamp(e.ts):{fmt}}" + (f"  ·  {e.detail}" if e.detail else ""))
                row.add_prefix(level_icon(e.severity if e.severity in LEVEL_ICON else "info"))
                row.set_activatable(True)
                row.event_ts = e.ts
                self.events.append(row)
            if not chart.events:
                self.events.append(action_row("No events in this window"))
            self.events_title.set_text(f"Events ({len(chart.events)})")
