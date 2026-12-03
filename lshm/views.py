"""What each screen shows, as plain data: shared by the terminal UI and the desktop app.

Nothing in here knows about Textual or GTK. Keeping sorting, filtering and summaries in one
place means both front ends show the same numbers, and the logic is tested once.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from lshm.collectors.apps import AppGroup, ProcInfo
from lshm.collectors.security import SecuritySnapshot
from lshm.util import human_bytes, human_duration

SORT_NAMES = {"cpu": "CPU", "mem": "memory", "io": "disk I/O", "name": "name"}

# History windows: (seconds, label)
SPANS = [(900, "15m"), (3600, "1h"), (6 * 3600, "6h"), (86400, "24h"), (7 * 86400, "7d")]


def rate(n: float) -> str:
    return human_bytes(n, "/s")


def ago(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return "-"
    return human_duration((now or time.time()) - ts) + " ago"


# ----------------------------------------------------------------------------- apps


def group_sort_value(sort: str, g: AppGroup) -> tuple:
    return {"cpu": (g.cpu, g.mem), "mem": (g.mem, g.cpu), "io": (g.read_bps + g.write_bps, g.cpu),
            "name": (g.label.lower(),)}[sort]


def proc_sort_value(sort: str, p: ProcInfo) -> tuple:
    return {"cpu": (p.cpu, p.rss), "mem": (p.rss, p.cpu), "io": (p.read_bps + p.write_bps, p.cpu),
            "name": (p.name.lower(),)}[sort]


def group_matches(g: AppGroup, text: str) -> bool:
    f = text.strip().lower()
    return not f or f in g.label.lower() or f in g.kind or any(f in u.lower() for u in g.users)


def proc_matches(p: ProcInfo, text: str) -> bool:
    f = text.strip().lower()
    return not f or f in p.name.lower() or f in p.cmdline.lower() or f in p.user.lower()


def apps_view(groups: list[AppGroup], sort: str = "cpu", text: str = "") -> list[AppGroup]:
    """App groups matching `text`, sorted by `sort` (biggest first; names A-Z)."""
    out = [g for g in groups if group_matches(g, text)]
    out.sort(key=lambda g: group_sort_value(sort, g), reverse=sort != "name")
    return out


def procs_view(procs: list[ProcInfo], sort: str = "cpu", text: str = "",
               only_app: str | None = None, limit: int = 1000) -> list[ProcInfo]:
    """Processes (optionally of one app) matching `text`, sorted by `sort`."""
    out = [p for p in procs if (only_app is None or p.app_key == only_app) and proc_matches(p, text)]
    out.sort(key=lambda p: proc_sort_value(sort, p), reverse=sort != "name")
    return out[:limit]


# ----------------------------------------------------------------------------- security


@dataclass
class PortSummary:
    listening: int  # service sockets (client UDP sockets on ephemeral ports excluded)
    exposed: int  # of those, reachable from the network
    new: int  # first seen within the last 24h
    hidden: int  # client UDP sockets left out


def port_summary(sec: SecuritySnapshot) -> PortSummary:
    return PortSummary(
        listening=len(sec.service_ports),
        exposed=len(sec.exposed_ports),
        new=sum(p.is_new for p in sec.ports),
        hidden=len(sec.ports) - len(sec.service_ports),
    )


# ----------------------------------------------------------------------------- history


def moment_lines(bucket: dict) -> tuple[str, str, str | None]:
    """Three lines describing one history bucket: usage, I/O, and pressure stalls (if recorded)."""
    usage = (f"CPU {bucket['cpu']:.0f}% (peak {bucket['cpu_max']:.0f}%)   MEM {bucket['mem']:.0f}%   "
             f"swap {bucket['swap'] or 0:.0f}%   load {bucket['load1'] or 0:.2f}")
    io = (f"disk ↓{rate(bucket['disk_r'] or 0)} ↑{rate(bucket['disk_w'] or 0)}   "
          f"net ↓{rate(bucket['net_rx'] or 0)} ↑{rate(bucket['net_tx'] or 0)}")
    stalls = None
    if bucket.get("psi_mem") is not None:
        stalls = (f"stalls: cpu {bucket['psi_cpu'] or 0:.1f}%  mem {bucket['psi_mem'] or 0:.1f}%  "
                  f"io {bucket['psi_io'] or 0:.1f}%")
    return usage, io, stalls
