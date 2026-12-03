"""The Fix dialog: what LSHM can fix, what it will do, and undo for what it did."""

from __future__ import annotations

import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from lshm.actions import Proposal  # noqa: E402
from lshm.gui.pages import action_row, copy_text, label, level_icon  # noqa: E402
from lshm.util import human_duration  # noqa: E402


class FixDialog(Adw.Dialog):
    def __init__(self, win) -> None:
        super().__init__(title="Fixes", content_width=640, content_height=640)
        self.win = win
        self.app = win.app
        self.checks: list[tuple[Gtk.CheckButton, Proposal]] = []

        view = Adw.ToolbarView()
        view.add_top_bar(Adw.HeaderBar())
        page = Adw.PreferencesPage()
        view.set_content(page)
        bottom = Gtk.Box(halign=Gtk.Align.CENTER, margin_top=12, margin_bottom=12)
        self.apply_btn = Gtk.Button(label="Apply Selected", sensitive=False)
        self.apply_btn.add_css_class("suggested-action")
        self.apply_btn.add_css_class("pill")
        self.apply_btn.connect("clicked", self._apply)
        bottom.append(self.apply_btn)
        view.add_bottom_bar(bottom)
        self.set_child(view)

        proposals = list(self.app.proposals)
        fixable = [p for p in proposals if not p.advice_only]
        advice = [p for p in proposals if p.advice_only]
        applied = self.app.engine.undoable()

        if not proposals and not applied:
            page.add(self._empty())
            bottom.set_visible(False)
            return

        if fixable:
            group = Adw.PreferencesGroup(
                title="Suggested fixes",
                description="Each one targets a problem LSHM found. Nothing runs until you tick it and press Apply.",
            )
            for p in fixable:
                group.add(self._fix_row(p))
            page.add(group)
        else:
            bottom.set_visible(False)

        if advice:
            group = Adw.PreferencesGroup(
                title="Needs root",
                description="LSHM doesn't run anything as root. Copy the command and run it in a terminal.",
            )
            for p in advice:
                group.add(self._advice_row(p))
            page.add(group)

        if applied:
            group = Adw.PreferencesGroup(title="Applied this session")
            for a in applied:
                row = action_row(a.proposal.title, f"applied {human_duration(time.time() - a.ts)} ago")
                undo = Gtk.Button(label="Undo", valign=Gtk.Align.CENTER)
                undo.connect("clicked", self._undo, a.proposal.id)
                row.add_suffix(undo)
                group.add(row)
            page.add(group)

    def _empty(self) -> Gtk.Widget:
        group = Adw.PreferencesGroup()
        status = Adw.StatusPage(
            icon_name="object-select-symbolic", title="Nothing to Fix",
            description="LSHM suggests fixes when it sees a real problem: an app hogging the CPU for "
                        "minutes, memory or disk pressure, a disk filling up, or a failed service.",
        )
        group.add(status)
        return group

    def _fix_row(self, p: Proposal) -> Gtk.Widget:
        row = Adw.ExpanderRow(title=p.title, subtitle=p.reason)
        row.set_use_markup(False)
        check = Gtk.CheckButton(valign=Gtk.Align.CENTER)
        check.connect("toggled", lambda *_: self.apply_btn.set_sensitive(any(c.get_active() for c, _ in self.checks)))
        row.add_prefix(check)
        self.checks.append((check, p))
        row.add_row(action_row("What happens", p.effect))
        if p.command:
            cmd = action_row("Equivalent command", p.command)
            cmd.add_css_class("property")
            row.add_row(cmd)
        undo = action_row("Undo", "Available afterwards in this dialog" if p.undoable else "This fix can't be undone")
        row.add_row(undo)
        if p.warning:
            warn = action_row("Warning", p.warning)
            warn.add_prefix(level_icon("warn"))
            row.add_row(warn)
        if p.fix == "unit":
            log = label("Loading log…", ("monospace", "caption"), wrap=True)
            log.set_selectable(True)
            log.set_margin_top(8)
            log.set_margin_bottom(8)
            log.set_margin_start(12)
            log.set_margin_end(12)
            log_row = Adw.PreferencesRow(child=log, activatable=False)
            row.add_row(log_row)

            def load(*_):
                if row.get_expanded() and log.get_text() == "Loading log…":
                    log.set_text(self.app.engine.preview(p) or "(no recent log lines)")
            row.connect("notify::expanded", load)
        return row

    def _advice_row(self, p: Proposal) -> Gtk.Widget:
        row = Adw.ExpanderRow(title=p.title, subtitle=p.reason)
        row.set_use_markup(False)
        row.add_prefix(level_icon("info"))
        row.add_row(action_row("What it does", p.effect))
        cmd = action_row("Run in a terminal", p.root_command)
        cmd.add_css_class("property")
        copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy command", valign=Gtk.Align.CENTER)
        copy.add_css_class("flat")
        copy.connect("clicked", lambda *_: (copy_text(self, p.root_command), self.win.toast("Command copied")))
        cmd.add_suffix(copy)
        row.add_row(cmd)
        return row

    def _apply(self, _btn) -> None:
        chosen = [p for c, p in self.checks if c.get_active()]
        self.close()
        self.app.apply_fixes(chosen)

    def _undo(self, btn, applied_id: str) -> None:
        btn.set_sensitive(False)
        self.close()
        self.app.undo_fix(applied_id)
