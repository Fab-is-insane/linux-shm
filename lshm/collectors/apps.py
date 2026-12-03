"""Group processes into the *apps* a human recognises.

htop/top show ~400 PIDs. What you usually want to know is "Firefox is using
3 GB" or "the postgres container is hammering the disk". On modern Linux
systemd already tracks this for us: every process lives in a cgroup whose
name encodes the app, service, snap, flatpak or container it belongs to.

  /system.slice/nginx.service                         -> service  nginx
  /user.slice/.../app-gnome-firefox-4211.scope        -> app      firefox
  /user.slice/.../snap.spotify.spotify-<uuid>.scope   -> snap     spotify
  /user.slice/.../app-flatpak-org.gimp.GIMP-881.scope -> flatpak  GIMP
  /system.slice/docker-3f2a....scope                  -> container docker 3f2a...

Processes that don't map to anything meaningful (login shells, terminals,
non-systemd systems, other OSes) are grouped by executable name instead.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

import psutil

from lshm.util import IS_LINUX

_HEX_ID = re.compile(r"^[0-9a-f]{12,}$")
_ESCAPE = re.compile(r"\\x([0-9a-fA-F]{2})")
_SCOPE_RANDOM = re.compile(r"-[0-9a-fA-F]+$")  # trailing "-4211" or "-<hex>"
_SNAP_UUID = re.compile(r"-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

# Scopes that just mean "something a user started from a shell/terminal" -
# grouping by executable is more useful for those.
_GENERIC_SCOPE = re.compile(r"^(session-\w+|vte-spawn-.*|tmux-spawn-.*|run-.*|dbus-:.*)\.scope$")

KIND_ORDER = ("app", "flatpak", "snap", "container", "service", "system", "process", "kernel")


def _unescape(s: str) -> str:
    return _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), s)


def _friendly_app_id(app_id: str) -> str:
    """'org.gnome.Nautilus' -> 'Nautilus', 'firefox_firefox' -> 'firefox'."""
    app_id = _unescape(app_id)
    if app_id.endswith(".desktop"):
        app_id = app_id[: -len(".desktop")]
    if "_" in app_id and app_id.split("_")[0] == app_id.split("_")[-1]:
        app_id = app_id.split("_")[0]
    if app_id.count(".") >= 2:  # reverse-DNS id
        app_id = app_id.rsplit(".", 1)[-1]
    return app_id


def cgroup_path(cgroup_file_text: str) -> str | None:
    """Extract the systemd cgroup path from /proc/<pid>/cgroup contents (v1 or v2)."""
    fallback = None
    for line in cgroup_file_text.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hid, controllers, path = parts
        if hid == "0" and controllers == "":
            return path  # cgroup v2 unified hierarchy
        if controllers == "name=systemd":
            fallback = path
        elif fallback is None and (".slice" in path or ".scope" in path or "docker" in path):
            fallback = path
    return fallback


def classify_cgroup(path: str | None) -> tuple[str, str] | None:
    """Map a cgroup path to (kind, name), or None if it doesn't identify an app."""
    if not path or path == "/":
        return None
    comps = [c for c in path.split("/") if c]

    # Containers first: they can appear anywhere in the path.
    for i, c in enumerate(comps):
        m = re.match(r"^(docker|libpod|cri-containerd|crio)-([0-9a-f]{12,})\.scope$", c)
        if m:
            runtime = {"docker": "docker", "libpod": "podman"}.get(m.group(1), "k8s")
            return ("container", f"{runtime} {m.group(2)[:12]}")
        if c in ("docker", "lxc") and i + 1 < len(comps) and _HEX_ID.match(comps[i + 1]):
            return ("container", f"{c} {comps[i + 1][:12]}")
        if c.startswith("lxc.payload."):
            return ("container", f"lxc {c[len('lxc.payload.'):]}")
        if c.startswith("machine-") and c.endswith(".scope"):
            return ("container", f"vm {_unescape(c[8:-6])}")

    for c in reversed(comps):
        if c.endswith(".slice"):
            continue
        if c == "init.scope":
            return ("system", "systemd")
        if _GENERIC_SCOPE.match(c):
            return None

        if c.startswith("snap."):
            # snap.<snap>.<app>-<uuid>.scope  or  snap.<snap>.<app>.service
            name = c[5:].split(".", 1)[0]
            return ("snap", _unescape(name))

        if c.startswith("app-") and (c.endswith(".scope") or c.endswith(".service")):
            body = c[4:]
            if body.endswith(".scope"):
                body = body[:-6]
                stripped = _SNAP_UUID.sub("", body)
                body = stripped if stripped != body else _SCOPE_RANDOM.sub("", body)
            else:
                body = body[:-8].split("@", 1)[0]
            if body.startswith("flatpak-"):
                return ("flatpak", _friendly_app_id(body[8:]))
            # app[-<launcher>]-<ApplicationID>; dashes inside the ID are escaped as \x2d
            parts = body.split("-")
            app_id = "-".join(parts[1:]) if len(parts) > 1 else parts[0]
            return ("app", _friendly_app_id(app_id) or body)

        if c.startswith("user@") and c.endswith(".service"):
            return ("system", "systemd --user")

        if c.endswith(".service"):
            name = _unescape(c[:-8].split("@", 1)[0])
            return ("service", name)

        if c.endswith(".scope"):
            return None
        # Unknown component (e.g. cgroup v1 path without systemd) - not an app.
        return None
    return None


@dataclass
class ProcInfo:
    pid: int
    ppid: int
    name: str
    user: str
    cmdline: str
    cpu: float  # percent of the WHOLE machine (0-100)
    rss: int
    shared: int
    read_bps: float
    write_bps: float
    status: str
    app_key: str
    cgroup: str | None = None  # e.g. /user.slice/.../app.slice/app-gnome-firefox-4211.scope


@dataclass
class AppGroup:
    key: str
    kind: str
    name: str
    cpu: float = 0.0
    mem: int = 0
    read_bps: float = 0.0
    write_bps: float = 0.0
    procs: list[ProcInfo] = field(default_factory=list)
    users: set[str] = field(default_factory=set)

    @property
    def num_procs(self) -> int:
        return len(self.procs)

    @property
    def label(self) -> str:
        """Display name; containers get their main process appended."""
        if self.kind == "container" and self.procs:
            top = max(self.procs, key=lambda p: p.rss)
            return f"{self.name} ({top.name})"
        return self.name


@dataclass
class AppsSnapshot:
    ts: float
    groups: list[AppGroup]
    procs: list[ProcInfo]


@dataclass
class _Static:
    name: str
    user: str
    cmdline: str
    ppid: int
    kind: str
    group: str
    cgroup: str | None = None


def _read_cgroup(pid: int) -> str | None:
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as fh:
            return cgroup_path(fh.read())
    except OSError:
        return None


def process_label(name: str, exe: str) -> str:
    """Name to group a non-app process under.

    The executable's basename beats `name` (Linux truncates comm to 15 chars), but only
    when it agrees with it: versioned installs like ~/.local/share/claude/versions/2.1.285
    run as "claude", and a basename of "2.1.285" means nothing to a human.
    """
    base = os.path.basename(exe).removesuffix(".exe") if exe else ""
    name = "" if name == "?" else name.removesuffix(".exe")
    if base and base.startswith(name[:15]):
        return base
    return name or base


def group_memory(procs: list[ProcInfo]) -> int:
    """Approximate memory of a group without counting shared libraries N times.

    Summing RSS badly overstates multi-process apps (a browser with 30
    processes maps the same libraries 30 times). We count each process's
    private part (rss - shared) plus the largest shared part once.
    """
    if not procs:
        return 0
    private = sum(max(p.rss - p.shared, 0) for p in procs)
    return private + max(p.shared for p in procs)


class AppsCollector:
    def __init__(self) -> None:
        self._static: dict[tuple[int, float], _Static] = {}
        self._last_io: dict[tuple[int, float], tuple[float, int, int]] = {}
        self._last_cpu: dict[tuple[int, float], tuple[float, float]] = {}
        self._ncpu = psutil.cpu_count() or 1

    def _load_static(self, p: psutil.Process) -> _Static:
        name = _try(p.name, "?")
        exe = _try(p.exe, "") or ""
        cmd = _try(p.cmdline, []) or []
        user = _try(p.username, "?") or "?"
        ppid = _try(p.ppid, 0) or 0

        cgroup = _read_cgroup(p.pid) if IS_LINUX else None
        cls = classify_cgroup(cgroup)
        if cls is None:
            if IS_LINUX and (p.pid == 2 or ppid == 2) and not cmd:
                cls = ("kernel", "kernel threads")
            else:
                cls = ("process", process_label(name, exe) or f"pid {p.pid}")
        return _Static(name, user, " ".join(cmd) or f"[{name}]", ppid, cls[0], cls[1], cgroup)

    def collect(self) -> AppsSnapshot:
        now = time.time()
        procs: list[ProcInfo] = []
        groups: dict[str, AppGroup] = {}
        seen: set[tuple[int, float]] = set()

        for p in psutil.process_iter():
            if p.pid == 0:  # Windows/BSD "idle" pseudo-process
                continue
            try:
                with p.oneshot():
                    key = (p.pid, p.create_time())
                    st = self._static.get(key)
                    if st is None:
                        st = self._static[key] = self._load_static(p)
                    ct = p.cpu_times()
                    mi = p.memory_info()
                    status = _try(p.status, "?")
                    io = _try(p.io_counters, None)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                continue
            except psutil.AccessDenied:
                continue
            seen.add(key)

            # CPU share of the whole machine since the previous pass (diffed here rather than via
            # Process.cpu_percent, whose state is per-thread in recent psutil).
            used = ct.user + ct.system
            prev_cpu = self._last_cpu.get(key)
            cpu = 0.0
            if prev_cpu is not None and now > prev_cpu[0]:
                cpu = max(used - prev_cpu[1], 0.0) / (now - prev_cpu[0]) * 100 / self._ncpu
            self._last_cpu[key] = (now, used)

            read_bps = write_bps = 0.0
            if io is not None:
                prev = self._last_io.get(key)
                if prev is not None and now > prev[0]:
                    dt = now - prev[0]
                    read_bps = max(io.read_bytes - prev[1], 0) / dt
                    write_bps = max(io.write_bytes - prev[2], 0) / dt
                self._last_io[key] = (now, io.read_bytes, io.write_bytes)

            app_key = f"{st.kind}:{st.group}"
            info = ProcInfo(
                pid=p.pid, ppid=st.ppid, name=st.name, user=st.user, cmdline=st.cmdline,
                cpu=cpu, rss=mi.rss, shared=getattr(mi, "shared", 0),
                read_bps=read_bps, write_bps=write_bps, status=status, app_key=app_key, cgroup=st.cgroup,
            )
            procs.append(info)
            g = groups.get(app_key)
            if g is None:
                g = groups[app_key] = AppGroup(app_key, st.kind, st.group)
            g.procs.append(info)
            g.users.add(st.user)
            g.cpu += cpu
            g.read_bps += read_bps
            g.write_bps += write_bps

        for g in groups.values():
            g.mem = group_memory(g.procs)

        # Forget processes that exited.
        for k in list(self._static):
            if k not in seen:
                self._static.pop(k, None)
                self._last_io.pop(k, None)
                self._last_cpu.pop(k, None)

        ordered = sorted(groups.values(), key=lambda g: (g.cpu, g.mem), reverse=True)
        return AppsSnapshot(now, ordered, procs)


def _try(fn, default):
    try:
        return fn()
    except (psutil.Error, OSError):
        return default
