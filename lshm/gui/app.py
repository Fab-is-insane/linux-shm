"""The LSHM desktop app (GTK 4 + libadwaita)."""

from __future__ import annotations

import threading
from collections import deque
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from lshm import __version__  # noqa: E402
from lshm.actions import FixEngine, Proposal  # noqa: E402
from lshm.collectors.apps import AppsCollector, AppsSnapshot  # noqa: E402
from lshm.collectors.security import SecuritySnapshot, collect_security  # noqa: E402
from lshm.collectors.system import SystemCollector, SystemSnapshot, system_info  # noqa: E402
from lshm.config import Config  # noqa: E402
from lshm.gui.desktop import APP_ID, install_desktop  # noqa: E402
from lshm.gui.pages import AppsPage, HistoryPage, OverviewPage, SecurityPage, badge, label  # noqa: E402
from lshm.gui.settings import GuiSettings  # noqa: E402
from lshm.insights import overall, resource_insights, security_insights  # noqa: E402
from lshm.recorder import Recorder, RecorderLock  # noqa: E402
from lshm.store import Store  # noqa: E402
from lshm.util import human_duration  # noqa: E402

TITLE = "LSHM - Linux System Health Monitor"
HISTORY_LEN = 120
NOTIFY_KINDS = {"port", "oom", "disk", "service", "resource"}
HEALTH_LEVEL = {"GOOD": "ok", "FAIR": "warn", "POOR": "crit"}
PAGES = [("overview", "Overview", "computer-symbolic"), ("apps", "Apps", "view-grid-symbolic"),
         ("security", "Security", "security-high-symbolic"), ("history", "History", "document-open-recent-symbolic")]


class LshmApplication(Adw.Application):
    def __init__(self, cfg: Config, store: Store, record: bool = True, app_id: str = APP_ID,
                 unique: bool = True) -> None:
        flags = Gio.ApplicationFlags.DEFAULT_FLAGS if unique else Gio.ApplicationFlags.NON_UNIQUE
        super().__init__(application_id=app_id, flags=flags)
        self.cfg = cfg
        self.store = store
        self.want_record = record
        self.settings = GuiSettings.load()
        self.win: MainWindow | None = None
        self.recorder: Recorder | None = None
        self.lock: RecorderLock | None = None
        self.rec_state = ""
        self.engine = FixEngine(store)
        self._engine_lock = threading.Lock()
        self.snap: SystemSnapshot | None = None
        self.apps: AppsSnapshot | None = None
        self.sec: SecuritySnapshot | None = None
        self.proposals: list[Proposal] = []
        self.insights = []
        self.health = "…"
        self.hist = {k: deque(maxlen=HISTORY_LEN) for k in ("cpu", "mem", "disk", "net")}
        self._busy = {"collect": False, "security": False}
        self._primed = False
        self._held = False
        self._told_background = False
        self._last_event_id = 0

    # -- lifecycle
    def do_startup(self) -> None:
        Adw.Application.do_startup(self)
        Gtk.Window.set_default_icon_name(APP_ID)
        css = Gtk.CssProvider()
        css.load_from_path(str(Path(__file__).with_name("style.css")))
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), css,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self._add_actions()
        if self.want_record:
            self.lock = RecorderLock(self.store.path)
            if self.lock.acquire():
                self.recorder = Recorder(self.store, self.cfg)
                self.rec_state = "Recording history"
            else:
                self.lock = None
                self.rec_state = "History recorded by `lshm record`"
        else:
            self.rec_state = "Not recording history"
        self._last_event_id = self.store.last_event_id()
        self.syscol = SystemCollector()
        self.appcol = AppsCollector()
        GLib.timeout_add(int(self.cfg.refresh * 1000), self._tick)
        GLib.timeout_add(int(self.cfg.security_interval * 1000), self._security_tick)
        self._tick()  # primes per-process CPU counters; the first real frame follows shortly
        GLib.timeout_add(800, lambda: (self._tick(), False)[1])
        self.refresh_security()

    def do_activate(self) -> None:
        if self.win is None:
            self.win = MainWindow(self)
            if self.snap is not None:
                self.win.on_data()
            if self.sec is not None:
                self.win.on_security()
        if self._held:
            self.release()
            self._held = False
        self.win.present()

    def do_shutdown(self) -> None:
        if self.lock:
            self.lock.release()
        Adw.Application.do_shutdown(self)

    def _add_actions(self) -> None:
        def simple(name, cb, accels=None):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", lambda *_: cb())
            self.add_action(act)
            if accels:
                self.set_accels_for_action(f"app.{name}", accels)

        simple("quit", self.quit, ["<Ctrl>q"])
        simple("show", self.activate)
        simple("about", self._about)
        simple("install-launcher", self._install_launcher)
        simple("fixes", lambda: self.win and self.win.open_fixes())
        keep = Gio.SimpleAction.new_stateful("keep-recording", None, GLib.Variant.new_boolean(self.settings.keep_recording))
        keep.connect("change-state", self._keep_recording_changed)
        self.add_action(keep)
        for i, (page, _t, _i) in enumerate(PAGES, start=1):
            simple(f"page-{page}", lambda p=page: self.win and self.win.show_page(p), [f"<Alt>{i}"])

    def _keep_recording_changed(self, action, value) -> None:
        action.set_state(value)
        self.settings.keep_recording = value.get_boolean()
        self.settings.save()

    def _about(self) -> None:
        about = Adw.AboutDialog(
            application_name="LSHM", application_icon=APP_ID, version=__version__,
            comments="Linux System Health Monitor: usage grouped by app, history you can travel through, "
                     "security checks and targeted fixes.",
            website="https://github.com/Fab-is-insane/linux-shm", license_type=Gtk.License.MIT_X11,
            developer_name="LSHM contributors",
        )
        about.present(self.win)

    def _install_launcher(self) -> None:
        try:
            install_desktop()
            msg = "LSHM is now in your app launcher"
        except OSError as exc:
            msg = f"Could not add LSHM to the launcher: {exc}"
        if self.win:
            self.win.toast(msg)

    # -- background mode
    def window_closing(self) -> bool:
        """Called when the window is closed. Returns True to keep running in the background."""
        if not self.settings.keep_recording or self.recorder is None:
            return False
        self.win.set_visible(False)
        if not self._held:
            self.hold()
            self._held = True
        if not self._told_background:
            self._told_background = True
            n = Gio.Notification.new("LSHM is still recording")
            n.set_body("History keeps building in the background. Open LSHM again from the app launcher, "
                       "or quit it from its menu.")
            n.set_default_action("app.show")
            n.add_button("Quit LSHM", "app.quit")
            self.send_notification("background", n)
        return True

    # -- collection (worker threads; results applied on the main loop)
    def _tick(self) -> bool:
        if not self._busy["collect"]:
            self._busy["collect"] = True
            threading.Thread(target=self._collect, daemon=True).start()
        return True

    def _collect(self) -> None:
        try:
            apps = self.appcol.collect()
            snap = self.syscol.collect()  # after apps, so even the first CPU sample spans a real interval
            if not self._primed:
                # The first pass only primes the counters: its CPU figures cover a few milliseconds
                # (they read as 99% with every app at 0%) and would be recorded as a "CPU critical" event.
                self._primed = True
                return
            if self.recorder:
                self.recorder.on_system(snap, apps)
            with self._engine_lock:
                proposals = self.engine.update(snap, apps, self.sec)
            GLib.idle_add(self._apply, snap, apps, proposals)
        except Exception as exc:  # keep the UI alive if one collection fails
            GLib.idle_add(self._report_error, f"Collection failed: {exc}")
        finally:
            self._busy["collect"] = False

    def _security_tick(self) -> bool:
        self.refresh_security()
        return True

    def refresh_security(self) -> None:
        if not self._busy["security"]:
            self._busy["security"] = True
            threading.Thread(target=self._collect_security, daemon=True).start()

    def _collect_security(self) -> None:
        try:
            sec = collect_security()
            if self.recorder:
                self.recorder.on_security(sec)
            else:
                self.store.annotate_ports(sec.ports)
            GLib.idle_add(self._apply_security, sec)
        except Exception as exc:
            GLib.idle_add(self._report_error, f"Security scan failed: {exc}")
        finally:
            self._busy["security"] = False

    def _report_error(self, msg: str) -> bool:
        if self.win:
            self.win.toast(msg)
        return False

    def _apply(self, snap: SystemSnapshot, apps: AppsSnapshot, proposals: list[Proposal]) -> bool:
        self.snap, self.apps, self.proposals = snap, apps, proposals
        self.hist["cpu"].append(snap.cpu_percent)
        self.hist["mem"].append(snap.mem_percent)
        self.hist["disk"].append(snap.disk_read_bps + snap.disk_write_bps)
        self.hist["net"].append(snap.net_rx_bps + snap.net_tx_bps)
        self._update_insights()
        if self.win and self.win.get_visible():
            self.win.on_data()
        self._notify_events()
        return False

    def _apply_security(self, sec: SecuritySnapshot) -> bool:
        self.sec = sec
        self._update_insights()
        if self.win:
            self.win.on_security()
        self._notify_events()
        return False

    def _update_insights(self) -> None:
        if self.snap is None:
            return
        self.insights = resource_insights(self.snap, self.apps, self.cfg) + security_insights(self.sec)
        self.health = overall(self.insights)

    def _notify_events(self) -> None:
        """Desktop notifications for important new events (from this app or a background recorder)."""
        try:
            events = self.store.events_after(self._last_event_id)
        except Exception:
            return
        if not events:
            return
        self._last_event_id = events[-1].id
        important = [e for e in events if e.kind in NOTIFY_KINDS and e.severity in ("warn", "crit")]
        for e in important[-3:]:
            n = Gio.Notification.new(e.title)
            if e.detail:
                n.set_body(e.detail)
            n.set_priority(Gio.NotificationPriority.HIGH if e.severity == "crit" else Gio.NotificationPriority.NORMAL)
            n.set_default_action("app.page-history")
            self.send_notification(f"event-{e.id}", n)

    # -- fixes (run off the main loop: systemctl can take a moment)
    def apply_fixes(self, proposals: list[Proposal]) -> None:
        def work():
            for p in proposals:
                with self._engine_lock:
                    out = self.engine.apply(p)
                GLib.idle_add(self._fix_done, out)
        threading.Thread(target=work, daemon=True).start()

    def undo_fix(self, applied_id: str) -> None:
        def work():
            with self._engine_lock:
                out = self.engine.undo(applied_id)
            GLib.idle_add(self._fix_done, out)
        threading.Thread(target=work, daemon=True).start()

    def _fix_done(self, out) -> bool:
        self.proposals = list(self.engine.proposals)
        if self.win:
            self.win.update_fix_button()
            self.win.toast(out.message, undo_id=out.applied_id)
        return False


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: LshmApplication) -> None:
        super().__init__(application=app, title=TITLE, default_width=1180, default_height=780)
        self.app = app
        self.paused = False
        self.set_size_request(760, 520)
        self.info = system_info()

        self.toasts = Adw.ToastOverlay()
        split = Adw.NavigationSplitView(sidebar_width_fraction=0.18, min_sidebar_width=190, max_sidebar_width=260)
        self.toasts.set_child(split)
        self.set_content(self.toasts)

        # Sidebar
        side = Adw.ToolbarView()
        side_header = Adw.HeaderBar(show_title=False)
        side.add_top_bar(side_header)
        side_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.nav = Gtk.ListBox(selection_mode=Gtk.SelectionMode.BROWSE, vexpand=True)
        self.nav.add_css_class("navigation-sidebar")
        for page, title, icon in PAGES:
            row = Gtk.ListBoxRow()
            row.page = page
            box = Gtk.Box(spacing=12, margin_top=6, margin_bottom=6, margin_start=6)
            box.append(Gtk.Image.new_from_icon_name(icon))
            box.append(label(title))
            row.set_child(box)
            self.nav.append(row)
        self.nav.connect("row-selected", self._nav_selected)
        side_box.append(self.nav)
        status = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        status.add_css_class("sidebar-status")
        health_row = Gtk.Box(spacing=8)
        health_row.append(label("Health", ("caption", "dim-label"), hexpand=True))
        self.health_badge = badge("…", "dim")
        health_row.append(self.health_badge)
        status.append(health_row)
        self.rec_label = label(app.rec_state, ("caption", "dim-label"), wrap=True)
        status.append(self.rec_label)
        self.host_label = label(f"{self.info.hostname}\n{self.info.os_name}", ("caption", "dim-label"), wrap=True)
        status.append(self.host_label)
        side_box.append(status)
        side.set_content(side_box)
        split.set_sidebar(Adw.NavigationPage(title="LSHM", child=side))

        # Content
        content = Adw.ToolbarView()
        header = Adw.HeaderBar()
        self.title = Adw.WindowTitle(title=TITLE, subtitle="")
        header.set_title_widget(self.title)
        menu = Gio.Menu()
        section = Gio.Menu()
        section.append("Keep Recording When Closed", "app.keep-recording")
        menu.append_section(None, section)
        section = Gio.Menu()
        section.append("Add to App Launcher", "app.install-launcher")
        menu.append_section(None, section)
        section = Gio.Menu()
        section.append("About LSHM", "app.about")
        section.append("Quit", "app.quit")
        menu.append_section(None, section)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu, tooltip_text="Main menu"))
        self.pause_btn = Gtk.ToggleButton(icon_name="media-playback-pause-symbolic", tooltip_text="Pause updates")
        self.pause_btn.connect("toggled", self._pause_toggled)
        header.pack_end(self.pause_btn)
        self.fix_btn = Gtk.Button(label="Fixes")
        self.fix_btn.connect("clicked", lambda *_: self.open_fixes())
        header.pack_end(self.fix_btn)
        content.add_top_bar(header)

        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.overview = OverviewPage(self)
        self.apps_page = AppsPage(self)
        self.security = SecurityPage(self)
        self.history = HistoryPage(self)
        for name, widget in (("overview", self.overview), ("apps", self.apps_page),
                             ("security", self.security), ("history", self.history)):
            self.stack.add_named(widget, name)
        content.set_content(self.stack)
        self.content_page = Adw.NavigationPage(title="Overview", child=content)
        split.set_content(self.content_page)
        self.split = split

        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 900sp"))
        bp.add_setter(split, "collapsed", True)
        self.add_breakpoint(bp)

        self.nav.select_row(self.nav.get_row_at_index(0))
        self.connect("close-request", lambda *_: app.window_closing())
        GLib.timeout_add_seconds(10, self._history_tick)

    # -- navigation
    def _nav_selected(self, _lb, row) -> None:
        if row is None:
            return
        self.stack.set_visible_child_name(row.page)
        title = dict((p, t) for p, t, _i in PAGES)[row.page]
        self.content_page.set_title(title)
        self._update_subtitle()
        self.split.set_show_content(True)
        if row.page == "apps" and self.app.apps is not None:
            self.apps_page.update(self.app.apps)
        elif row.page == "history":
            self.history.chart.reload()
            self.history.chart.grab_focus()

    def show_page(self, page: str) -> None:
        for i, (p, _t, _i) in enumerate(PAGES):
            if p == page:
                self.nav.select_row(self.nav.get_row_at_index(i))
        self.app.activate()

    def show_app(self, key: str) -> None:
        self.show_page("apps")
        self.apps_page.show_app(key)

    def _update_subtitle(self) -> None:
        page = self.stack.get_visible_child_name()
        title = dict((p, t) for p, t, _i in PAGES).get(page, "")
        up = human_duration(GLib.get_real_time() / 1e6 - self.info.boot_time)
        self.title.set_subtitle(f"{title}  ·  {self.info.hostname}  ·  up {up}")

    def _history_tick(self) -> bool:
        if self.get_visible() and self.stack.get_visible_child_name() == "history":
            self.history.refresh_live()
        return True

    # -- data
    def on_data(self) -> None:
        app = self.app
        self.update_fix_button()
        self.health_badge.set_text(app.health)
        for lvl in ("ok", "warn", "crit", "dim"):
            self.health_badge.remove_css_class(lvl)
        self.health_badge.add_css_class(HEALTH_LEVEL.get(app.health, "dim"))
        self.rec_label.set_text(("● " if app.recorder else "") + app.rec_state)
        self._update_subtitle()
        if self.paused:
            return
        self.overview.update(app.snap, app.apps, app.hist, app.cfg)
        self.overview.set_insights(app.insights)
        if self.stack.get_visible_child_name() == "apps":
            self.apps_page.update(app.apps)
        else:
            self.apps_page.snapshot = app.apps

    def on_security(self) -> None:
        self.security.update(self.app.sec)
        if self.app.snap is not None:
            self.overview.set_insights(self.app.insights)

    def update_fix_button(self) -> None:
        props = self.app.proposals
        n = len(props)
        if n:
            self.fix_btn.set_label(f"Fix {n} Issue{'s' if n != 1 else ''}")
            self.fix_btn.add_css_class("suggested-action")
            self.fix_btn.set_tooltip_text("\n".join(p.title for p in props))
        else:
            self.fix_btn.set_label("Fixes")
            self.fix_btn.remove_css_class("suggested-action")
            self.fix_btn.set_tooltip_text("No problems to fix right now")

    def open_fixes(self) -> None:
        from lshm.gui.fixes import FixDialog

        FixDialog(self).present(self)

    def _pause_toggled(self, btn) -> None:
        self.paused = btn.get_active()
        btn.set_icon_name("media-playback-start-symbolic" if self.paused else "media-playback-pause-symbolic")
        btn.set_tooltip_text("Resume updates" if self.paused else "Pause updates")
        self.toast("Display paused; history keeps recording" if self.paused else "Display resumed")

    def toast(self, message: str, undo_id: str | None = None) -> None:
        t = Adw.Toast(title=GLib.markup_escape_text(message), timeout=4)
        if undo_id:
            t.set_button_label("Undo")
            t.connect("button-clicked", lambda *_: self.app.undo_fix(undo_id))
            t.set_timeout(8)
        self.toasts.add_toast(t)
