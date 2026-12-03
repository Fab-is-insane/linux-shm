"""Targeted fixes for problems lshm has detected.

Not a generic "optimizer": each fix is tied to one problem lshm can see (an app hogging the
CPU, memory pressure, a disk filling up...), is described before it runs, needs the user to
confirm it, and is undone where the kernel allows. Nothing here needs root: problems that do
come back as advice with the `sudo` command to run instead.

    engine = FixEngine(store)
    proposals = engine.update(snap, apps, sec)   # call on every refresh
    outcome = engine.apply(proposals[0])         # after the user confirms
    engine.undo(outcome.applied_id)
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Callable

from lshm.collectors.apps import AppGroup, AppsSnapshot
from lshm.collectors.security import SecuritySnapshot
from lshm.collectors.system import SystemSnapshot
from lshm.util import run_cmd

Runner = Callable[[list], "tuple[bool, str]"]

# Never throttled, capped or closed: the desktop itself, and the session plumbing.
PROTECTED_NAMES = frozenset({
    "gnome-shell", "Xwayland", "Xorg", "systemd", "dbus-daemon", "dbus-broker", "gdm", "gdm3",
    "gnome-session-binary", "gnome-session-service", "mutter", "pipewire", "pipewire-pulse",
    "wireplumber", "pulseaudio", "kwin_wayland", "kwin_x11", "plasmashell", "sddm", "lightdm",
})

UNDO_COOLDOWN = 600.0  # after an undo, don't propose the same fix again for 10 minutes


@dataclass
class Proposal:
    id: str  # stable for the same problem, e.g. "cpu:app:firefox"
    fix: str  # which Fix handles it
    title: str  # "Lower firefox's CPU priority"
    reason: str  # why: "firefox has used 87% CPU for 3m"
    effect: str  # what will happen, in plain words
    command: str = ""  # the equivalent command, shown for transparency
    undoable: bool = True
    warning: str = ""
    params: dict = field(default_factory=dict)
    root_command: str | None = None  # set = advice only: needs root, shown with this command

    @property
    def advice_only(self) -> bool:
        return self.root_command is not None


@dataclass
class Outcome:
    ok: bool
    message: str
    applied_id: str | None = None  # set when the fix can be undone


@dataclass
class Applied:
    proposal: Proposal
    ts: float
    undo: dict | None  # parameters for Fix.undo; None = can't be undone


@dataclass
class FixContext:
    snap: SystemSnapshot
    apps: AppsSnapshot
    sec: SecuritySnapshot | None
    now: float
    held: Callable[[str, bool], float]  # held(key, condition) -> seconds the condition has been true
    user: str


class Fix:
    """One kind of fix. Subclasses implement detect/apply (and undo when possible)."""

    name = "fix"

    def __init__(self, run: Runner = run_cmd) -> None:
        self.run = run

    def detect(self, ctx: FixContext) -> list[Proposal]:  # pragma: no cover - overridden
        return []

    def preview(self, p: Proposal) -> str:
        """Extra detail fetched when the user looks at a proposal (e.g. recent log lines)."""
        return ""

    def apply(self, p: Proposal) -> tuple[Outcome, dict | None]:  # pragma: no cover - overridden
        raise NotImplementedError

    def undo(self, params: dict) -> Outcome:
        return Outcome(False, "This fix can't be undone.")


# ----------------------------------------------------------------------------- helpers


def current_user() -> str:
    try:
        import pwd  # Unix only: keep this module importable on Windows for development

        return pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError):  # pragma: no cover
        import getpass

        return getpass.getuser()


def own_lineage(pid: int | None = None) -> set[int]:
    """This process and its ancestors (the terminal or launcher lshm runs in)."""
    import psutil

    pids: set[int] = set()
    try:
        p = psutil.Process(pid or os.getpid())
        while p is not None and p.pid > 1:
            pids.add(p.pid)
            p = p.parent()
    except psutil.Error:
        pass
    return pids


def is_protected(g: AppGroup, lineage: set[int] | frozenset = frozenset()) -> bool:
    if g.kind in ("kernel", "system"):
        return True
    if g.name in PROTECTED_NAMES or any(p.name in PROTECTED_NAMES for p in g.procs):
        return True
    return any(p.pid in lineage for p in g.procs)


def owned_by(g: AppGroup, user: str) -> bool:
    return bool(g.procs) and g.users == {user}


def user_unit(g: AppGroup, uid: int | None = None) -> str | None:
    """The systemd *user* unit all of an app's processes live in, if there is exactly one.

    `systemctl --user set-property` then throttles the whole app (all its processes) at once.
    """
    uid = os.getuid() if uid is None else uid
    cgroups = {p.cgroup for p in g.procs}
    if len(cgroups) != 1:
        return None
    path = cgroups.pop()
    if not path or f"/user@{uid}.service/" not in path:
        return None
    unit = path.rstrip("/").rsplit("/", 1)[-1]
    if unit == "init.scope" or not unit.endswith((".scope", ".service")):
        return None
    return unit


# ----------------------------------------------------------------------------- engine


class FixEngine:
    def __init__(self, store=None, fixes: list[Fix] | None = None, run: Runner = run_cmd,
                 user: str | None = None) -> None:
        from lshm.actions.fixes import default_fixes

        self.store = store
        self.fixes = {f.name: f for f in (fixes if fixes is not None else default_fixes(run))}
        self.user = user or current_user()
        self.applied: dict[str, Applied] = {}
        self.proposals: list[Proposal] = []
        self._since: dict[str, float] = {}
        self._cooldown: dict[str, float] = {}
        self._seen: set[str] = set()

    def _held(self, key: str, cond: bool) -> float:
        self._seen.add(key)
        if not cond:
            self._since.pop(key, None)
            return 0.0
        start = self._since.setdefault(key, self._now)
        return self._now - start

    def update(self, snap: SystemSnapshot, apps: AppsSnapshot, sec: SecuritySnapshot | None,
               now: float | None = None) -> list[Proposal]:
        """Re-check every fix against the latest data. Returns the current proposals."""
        self._now = now or snap.ts
        self._seen = set()
        ctx = FixContext(snap, apps, sec, self._now, self._held, self.user)
        out: list[Proposal] = []
        for fix in self.fixes.values():
            try:
                found = fix.detect(ctx)
            except Exception:  # a broken detector must never take the UI down
                continue
            for p in found:
                if p.id in self.applied or self._cooldown.get(p.id, 0) > self._now:
                    continue
                out.append(p)
        # Forget conditions no detector looked at this round (e.g. the app exited).
        for key in list(self._since):
            if key not in self._seen:
                del self._since[key]
        self.proposals = out
        return out

    def preview(self, p: Proposal) -> str:
        fix = self.fixes.get(p.fix)
        try:
            return fix.preview(p) if fix else ""
        except Exception as exc:
            return f"(could not load details: {exc})"

    def apply(self, p: Proposal) -> Outcome:
        if p.advice_only:
            return Outcome(False, f"This needs root. Run: {p.root_command}")
        fix = self.fixes[p.fix]
        try:
            outcome, undo = fix.apply(p)
        except Exception as exc:
            return Outcome(False, f"{p.title} failed: {exc}")
        if not outcome.ok:
            return outcome
        now = time.time()
        self.applied[p.id] = Applied(p, now, undo)
        self.proposals = [q for q in self.proposals if q.id != p.id]
        self._log(now, f"Fix applied: {p.title}", p.effect)
        outcome.applied_id = p.id if undo is not None else None
        return outcome

    def undo(self, applied_id: str) -> Outcome:
        a = self.applied.get(applied_id)
        if a is None:
            return Outcome(False, "Nothing to undo.")
        if a.undo is None:
            return Outcome(False, f"{a.proposal.title} can't be undone.")
        try:
            outcome = self.fixes[a.proposal.fix].undo(a.undo)
        except Exception as exc:
            outcome = Outcome(False, f"Undo failed: {exc}")
        # Drop the record either way: a failed undo usually means the app has exited.
        del self.applied[applied_id]
        now = time.time()
        self._cooldown[applied_id] = now + UNDO_COOLDOWN
        if outcome.ok:
            self._log(now, f"Fix undone: {a.proposal.title}", outcome.message)
        return outcome

    def undoable(self) -> list[Applied]:
        return sorted((a for a in self.applied.values() if a.undo is not None), key=lambda a: -a.ts)

    def _log(self, ts: float, title: str, detail: str) -> None:
        if self.store is not None:
            try:
                self.store.add_event(ts, "action", "info", title, detail)
            except Exception:
                pass


# ----------------------------------------------------------------------------- manual close


def can_close(g: AppGroup, user: str | None = None, lineage: set[int] | None = None) -> tuple[bool, str]:
    user = user or current_user()
    if is_protected(g, own_lineage() if lineage is None else lineage):
        return False, f"{g.label} is part of the desktop session (or runs lshm itself)."
    if not owned_by(g, user):
        return False, f"{g.label} has processes of other users; closing it needs root."
    return True, ""


def close_app(g: AppGroup, force: bool = False, store=None) -> Outcome:
    """Send SIGTERM (or SIGKILL with force) to every process of an app the user owns."""
    import psutil

    ok, why = can_close(g)
    if not ok:
        return Outcome(False, why)
    sent = 0
    for p in g.procs:
        try:
            proc = psutil.Process(p.pid)
            proc.kill() if force else proc.terminate()
            sent += 1
        except psutil.NoSuchProcess:
            continue
        except psutil.Error as exc:
            return Outcome(False, f"Could not signal {p.name} ({p.pid}): {exc}")
    verb = "Force-quit" if force else "Closed"
    if store is not None:
        try:
            store.add_event(time.time(), "action", "warn" if force else "info", f"{verb} {g.label}",
                            f"{'SIGKILL' if force else 'SIGTERM'} sent to {sent} process(es)")
        except Exception:
            pass
    return Outcome(True, f"{verb} {g.label} ({sent} process{'es' if sent != 1 else ''}).")


def still_running(g: AppGroup) -> list[int]:
    import psutil

    return [p.pid for p in g.procs if psutil.pid_exists(p.pid)]
