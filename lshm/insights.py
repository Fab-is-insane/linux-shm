"""Turn raw numbers into a short list of plain-English findings."""

from __future__ import annotations

import time
from dataclasses import dataclass

from lshm.collectors.apps import AppsSnapshot
from lshm.collectors.security import SecuritySnapshot
from lshm.collectors.system import SystemSnapshot
from lshm.config import Config
from lshm.util import classify, human_bytes, human_duration

SEVERITY_RANK = {"ok": 0, "unknown": 0, "info": 1, "warn": 2, "crit": 3}
OVERALL = {0: "GOOD", 1: "GOOD", 2: "FAIR", 3: "POOR"}


@dataclass
class Insight:
    severity: str  # ok | info | warn | crit
    category: str  # resource | security | reliability
    text: str


def overall(insights: list[Insight]) -> str:
    worst = max((SEVERITY_RANK[i.severity] for i in insights), default=0)
    return OVERALL[worst]


def resource_insights(snap: SystemSnapshot, apps: AppsSnapshot | None, cfg: Config) -> list[Insight]:
    th = cfg.thresholds
    out: list[Insight] = []

    top_cpu = max(apps.groups, key=lambda g: g.cpu) if apps and apps.groups else None
    top_mem = max(apps.groups, key=lambda g: g.mem) if apps and apps.groups else None

    lvl = classify(snap.cpu_percent, *th.cpu)
    if lvl != "ok":
        who = f" - mostly {top_cpu.label} ({top_cpu.cpu:.0f}%)" if top_cpu else ""
        out.append(Insight(lvl, "resource", f"CPU at {snap.cpu_percent:.0f}%{who}"))

    lvl = classify(snap.mem_percent, *th.memory)
    if lvl != "ok":
        who = f"; largest: {top_mem.label} {human_bytes(top_mem.mem)}" if top_mem else ""
        out.append(Insight(lvl, "resource", f"Memory at {snap.mem_percent:.0f}%{who}"))

    if snap.swap_total:
        lvl = classify(snap.swap_percent, *th.swap)
        if lvl != "ok":
            out.append(Insight(lvl, "resource",
                               f"Swap {snap.swap_percent:.0f}% used ({human_bytes(snap.swap_used)})"))

    for m in snap.mounts:
        lvl = classify(m.percent, *th.disk)
        if lvl != "ok":
            out.append(Insight(lvl, "resource",
                               f"Disk {m.mountpoint} {m.percent:.0f}% full - {human_bytes(m.free)} left"))

    # Pressure stall information: the best "is the machine actually struggling?" signal.
    if snap.psi_mem is not None and snap.psi_mem >= 10:
        out.append(Insight("crit" if snap.psi_mem >= 25 else "warn", "resource",
                           f"Memory pressure: tasks stalled {snap.psi_mem:.0f}% of the last 10s (thrashing)"))
    if snap.psi_io is not None and snap.psi_io >= 20:
        writer = ""
        if apps and apps.groups:
            g = max(apps.groups, key=lambda g: g.read_bps + g.write_bps)
            if g.read_bps + g.write_bps > 0:
                writer = f"; busiest: {g.label} {human_bytes(g.read_bps + g.write_bps, '/s')}"
        out.append(Insight("warn", "resource", f"Disk I/O bottleneck: tasks waited {snap.psi_io:.0f}% of the time{writer}"))
    if snap.psi_cpu is not None and snap.psi_cpu >= 40 and classify(snap.cpu_percent, *th.cpu) == "ok":
        out.append(Insight("warn", "resource", f"CPU contention: runnable tasks waited {snap.psi_cpu:.0f}% of the time"))

    if snap.cpu_temp is not None and snap.cpu_temp >= 90:
        out.append(Insight("warn", "resource", f"CPU is hot ({snap.cpu_temp:.0f}°C) - may be throttling"))

    if not out:
        out.append(Insight("ok", "resource", "CPU, memory and disks are within normal limits"))
    return out


def security_insights(sec: SecuritySnapshot | None) -> list[Insight]:
    if sec is None:
        return [Insight("info", "security", "Running security checks...")]
    out: list[Insight] = []
    now = time.time()

    new = [p for p in sec.ports if p.is_new]
    for p in new[:3]:
        sev = "info" if p.exposure == "local" else "warn"
        out.append(Insight(sev, "security", f"New listening port {p.port}/{p.proto} by {p.process} ({p.exposure})"))
    exposed = sorted({p.port for p in sec.exposed_ports})  # tcp/tcp6/udp on one port count once
    if exposed:
        listed = ", ".join(str(p) for p in exposed[:8]) + (", …" if len(exposed) > 8 else "")
        out.append(Insight("info", "security", f"{len(exposed)} port(s) reachable from the network: {listed}"))

    ssh = sec.ssh
    if ssh.failures:
        top = ssh.attackers[0]
        sev = "warn" if ssh.failures >= 10 else "info"
        out.append(Insight(sev, "security",
                           f"{ssh.failures} failed SSH logins in 24h from {len(ssh.attackers)} IP(s); "
                           f"top {top.ip} ({top.count}x)"))
    if ssh.accepted:
        last = ssh.accepted[0]
        out.append(Insight("info", "security",
                           f"Last SSH login: {last.user} from {last.ip}, {human_duration(now - last.ts)} ago"))

    for u in sec.failed[:4]:
        out.append(Insight("crit", "reliability", f"Failed {u.scope} unit: {u.name}"))
    if sec.ooms:
        names = ", ".join(sorted({k.process for k in sec.ooms})[:4])
        out.append(Insight("crit", "reliability", f"{len(sec.ooms)} OOM kill(s) in 24h: {names}"))

    if not out:
        out.append(Insight("ok", "security", "No failed units, OOM kills or new ports"))
    return out
