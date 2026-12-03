"""Turns live snapshots into history rows and timeline events.

Used both by the TUI (records while it is open) and by `lshm record`
(a headless background recorder, usually run as a systemd user service).
Only one process records at a time - see RecorderLock.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from lshm.collectors.apps import AppsSnapshot
from lshm.collectors.security import SecuritySnapshot
from lshm.collectors.system import SystemSnapshot
from lshm.config import Config
from lshm.store import AppRow, Store
from lshm.util import classify, human_bytes

APP_SAMPLE_EVERY = 30.0  # seconds between per-app history rows
APPS_PER_SAMPLE = 12
PRUNE_EVERY = 3600.0
SSH_WARN_PER_HOUR = 10


class RecorderLock:
    """Advisory lock so the TUI doesn't double-record while `lshm record` runs."""

    def __init__(self, db_path: Path) -> None:
        self.path = Path(str(db_path) + ".lock")
        self._fh = None

    def acquire(self) -> bool:
        try:
            import fcntl
        except ImportError:  # non-POSIX: best effort, always succeed
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


def top_apps(apps: AppsSnapshot, n: int = APPS_PER_SAMPLE) -> list[AppRow]:
    """Union of the top apps by CPU and by memory, so both kinds of hog are kept."""
    by_cpu = sorted(apps.groups, key=lambda g: g.cpu, reverse=True)[: n // 2]
    by_mem = sorted(apps.groups, key=lambda g: g.mem, reverse=True)[: n // 2]
    chosen = {g.key: g for g in by_cpu + by_mem}
    return [
        AppRow(g.key, g.label, round(g.cpu, 2), g.mem, g.read_bps, g.write_bps, g.num_procs)
        for g in chosen.values()
    ]


def _top_text(apps: AppsSnapshot | None, metric: str) -> str:
    if apps is None:
        return ""
    if metric == "cpu":
        top = sorted(apps.groups, key=lambda g: g.cpu, reverse=True)[:3]
        return "Top: " + ", ".join(f"{g.label} {g.cpu:.0f}%" for g in top)
    top = sorted(apps.groups, key=lambda g: g.mem, reverse=True)[:3]
    return "Top: " + ", ".join(f"{g.label} {human_bytes(g.mem)}" for g in top)


class Recorder:
    def __init__(self, store: Store, cfg: Config) -> None:
        self.store = store
        self.cfg = cfg
        self._last_sample = 0.0
        self._last_apps = 0.0
        self._last_prune = 0.0
        self._armed: dict[str, bool] = {}

    # ------------------------------------------------------------- resources
    def on_system(self, snap: SystemSnapshot, apps: AppsSnapshot | None = None, force: bool = False) -> bool:
        """Record a sample if the history interval elapsed. Returns True if written."""
        if not force and snap.ts - self._last_sample < self.cfg.history_interval * 0.95:
            return False
        self._last_sample = snap.ts
        self.store.add_sample(snap.ts, {
            "cpu": snap.cpu_percent, "mem": snap.mem_percent, "swap": snap.swap_percent,
            "load1": snap.load[0], "disk_r": snap.disk_read_bps, "disk_w": snap.disk_write_bps,
            "net_rx": snap.net_rx_bps, "net_tx": snap.net_tx_bps, "psi_cpu": snap.psi_cpu,
            "psi_mem": snap.psi_mem, "psi_io": snap.psi_io, "temp": snap.cpu_temp,
        })
        if apps is not None and snap.ts - self._last_apps >= APP_SAMPLE_EVERY * 0.95:
            self._last_apps = snap.ts
            self.store.add_app_samples(snap.ts, top_apps(apps))
            self.store.add_mount_samples(snap.ts, [(m.mountpoint, m.used, m.total) for m in snap.mounts])
        self._threshold_events(snap, apps)
        if snap.ts - self._last_prune > PRUNE_EVERY:
            self._last_prune = snap.ts
            self.store.prune(snap.ts - self.cfg.retention_days * 86400)
        return True

    def _edge(self, key: str, level: str, fire_on: tuple[str, ...]) -> bool:
        """Fire once when entering `fire_on`; re-arm only after returning to ok (hysteresis)."""
        armed = self._armed.get(key, True)
        if level in fire_on and armed:
            self._armed[key] = False
            return True
        if level == "ok":
            self._armed[key] = True
        return False

    def _threshold_events(self, snap: SystemSnapshot, apps: AppsSnapshot | None) -> None:
        th = self.cfg.thresholds
        checks = [
            ("cpu", "CPU", snap.cpu_percent, th.cpu, "cpu"),
            ("mem", "Memory", snap.mem_percent, th.memory, "mem"),
        ]
        if snap.swap_total:
            checks.append(("swap", "Swap", snap.swap_percent, th.swap, "mem"))
        for key, label, value, (warn, crit), metric in checks:
            if self._edge(key, classify(value, warn, crit), ("crit",)):
                self.store.add_event(snap.ts, "resource", "crit", f"{label} critical: {value:.0f}%",
                                     _top_text(apps, metric))
        for m in snap.mounts:
            level = classify(m.percent, *th.disk)
            if self._edge(f"disk:{m.mountpoint}", level, ("warn", "crit")):
                self.store.add_event(snap.ts, "disk", level,
                                     f"Disk {m.mountpoint} {m.percent:.0f}% full",
                                     f"{human_bytes(m.free)} free of {human_bytes(m.total)}")
        if snap.psi_mem is not None and self._edge("psi_mem", classify(snap.psi_mem, 10, 25), ("crit",)):
            self.store.add_event(snap.ts, "resource", "crit",
                                 f"Memory pressure: tasks stalled {snap.psi_mem:.0f}% of the time",
                                 _top_text(apps, "mem"))

    # ------------------------------------------------------------- security
    def on_security(self, sec: SecuritySnapshot) -> list:
        """Record security signals as events. Returns ports that are new since baseline."""
        fresh = self.store.update_ports(sec.ports, sec.ts)
        for p in fresh:
            sev = "info" if p.exposure == "local" else "warn"
            self.store.add_event(sec.ts, "port", sev,
                                 f"New listening port {p.proto} {p.addr}:{p.port} ({p.process})",
                                 f"Exposure: {p.exposure}", dedupe=f"port:{p.key}:{int(sec.ts)}")

        for u in sec.failed:
            ts = u.since or sec.ts
            self.store.add_event(ts, "service", "crit", f"{u.scope} unit failed: {u.name}", u.description,
                                 dedupe=f"unit:{u.scope}:{u.name}:{int(u.since or 0)}")

        for k in sec.ooms:
            what = f"{k.process} ({human_bytes(k.rss)})" if k.rss else k.process
            self.store.add_event(k.ts, "oom", "crit", f"Out of memory: {k.killer} killed {what}",
                                 dedupe=f"oom:{int(k.ts)}:{k.pid}:{k.process}")

        # Failed SSH attempts: one event per source IP per hour, count grows as attempts arrive.
        buckets: dict[tuple[str, int], list[tuple[float, str]]] = {}
        for ts, ip, user in sec.ssh.attempts:
            buckets.setdefault((ip, int(ts // 3600)), []).append((ts, user))
        for (ip, hour), hits in buckets.items():
            users = sorted({u for _, u in hits})
            n = len(hits)
            self.store.add_event(
                min(t for t, _ in hits), "ssh", "warn" if n >= SSH_WARN_PER_HOUR else "info",
                f"{n} failed SSH login{'s' if n != 1 else ''} from {ip}",
                "Users tried: " + ", ".join(users[:8]) + (" ..." if len(users) > 8 else ""),
                dedupe=f"ssh:{ip}:{hour}", value=n,
            )
        for login in sec.ssh.accepted:
            self.store.add_event(login.ts, "ssh", "info", f"SSH login: {login.user} from {login.ip}",
                                 f"method: {login.method}",
                                 dedupe=f"sshok:{int(login.ts)}:{login.user}:{login.ip}")
        return fresh


def run_headless(store: Store, cfg: Config, stop=lambda: False, log=print, sleep=time.sleep) -> None:
    """Main loop of `lshm record`. Pass an Event's `wait` as `sleep` to wake up promptly on stop."""
    from lshm.collectors.apps import AppsCollector
    from lshm.collectors.security import collect_security
    from lshm.collectors.system import SystemCollector

    rec = Recorder(store, cfg)
    syscol, appcol = SystemCollector(), AppsCollector()
    appcol.collect()  # prime per-process CPU counters
    last_sec = 0.0
    log(f"lshm recorder: writing to {store.path} every {cfg.history_interval:g}s")
    sleep(1.0)
    while not stop():
        t0 = time.time()
        snap = syscol.collect()
        apps = appcol.collect()
        rec.on_system(snap, apps, force=True)
        if t0 - last_sec >= cfg.security_interval:
            last_sec = t0
            try:
                fresh = rec.on_security(collect_security())
                for p in fresh:
                    log(f"new listening port: {p.key} ({p.process})")
            except Exception as exc:  # keep recording even if a check breaks
                log(f"security check failed: {exc}")
        sleep(max(cfg.history_interval - (time.time() - t0), 0.5))
