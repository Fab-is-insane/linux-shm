"""Security & reliability signals.

* Listening ports - what is reachable on this machine, by which process/app,
  and whether it is exposed on all interfaces or only on localhost.
* SSH logins     - failed attempts grouped by source IP + successful logins.
* Failed systemd units (system and user).
* OOM kills      - kernel OOM killer and systemd-oomd, with what got killed.

Everything here is read-only. Data that needs extra privileges (system
journal, other users' sockets) degrades gracefully with a note explaining
how to see more (e.g. `sudo lshm` or joining the `adm` group).
"""

from __future__ import annotations

import re
import socket
import time
from dataclasses import dataclass, field
from datetime import datetime

import psutil

from lshm.util import IS_LINUX, run_cmd

# --------------------------------------------------------------------------- ports


@dataclass
class ListeningPort:
    proto: str  # tcp / tcp6 / udp / udp6
    addr: str
    port: int
    pid: int | None
    process: str
    exposure: str  # "local" | "all interfaces" | "interface"
    first_seen: float | None = None
    is_new: bool = False
    # UDP socket on an ephemeral port: a client (DNS, QUIC, WebRTC...), not a service.
    transient: bool = False

    @property
    def key(self) -> str:
        return f"{self.proto}/{self.addr}:{self.port}"


def exposure_of(addr: str) -> str:
    if addr.startswith("127.") or addr in ("::1", "localhost") or addr.startswith("::ffff:127."):
        return "local"
    if addr in ("0.0.0.0", "::", "*", ""):
        return "all interfaces"
    return "interface"


def ephemeral_range(path: str = "/proc/sys/net/ipv4/ip_local_port_range") -> tuple[int, int]:
    try:
        with open(path, encoding="utf-8") as fh:
            lo, hi = fh.read().split()[:2]
        return int(lo), int(hi)
    except (OSError, ValueError):
        return (32768, 60999) if IS_LINUX else (49152, 65535)


def listening_ports() -> tuple[list[ListeningPort], str | None]:
    """Return (ports, note)."""
    note = None
    try:
        conns = psutil.net_connections(kind="inet")
    except psutil.AccessDenied:
        return [], "Listing sockets needs more privileges on this OS (try sudo)."
    except Exception as exc:  # pragma: no cover
        return [], f"Could not list sockets: {exc}"

    names: dict[int, str] = {}
    ports: dict[str, ListeningPort] = {}
    eph_lo, eph_hi = ephemeral_range()
    missing_pid = False
    for c in conns:
        is_tcp = c.type == socket.SOCK_STREAM
        if is_tcp and c.status != psutil.CONN_LISTEN:
            continue
        if not is_tcp and c.raddr:  # UDP "listening" == bound with no peer
            continue
        if not c.laddr:
            continue
        v6 = c.family == socket.AF_INET6
        proto = ("tcp" if is_tcp else "udp") + ("6" if v6 else "")
        addr, port = c.laddr.ip, c.laddr.port
        pname = "?"
        if c.pid:
            if c.pid not in names:
                try:
                    names[c.pid] = psutil.Process(c.pid).name()
                except psutil.Error:
                    names[c.pid] = "?"
            pname = names[c.pid]
        else:
            missing_pid = True
        lp = ListeningPort(proto, addr, port, c.pid, pname, exposure_of(addr),
                           transient=not is_tcp and eph_lo <= port <= eph_hi)
        ports.setdefault(lp.key, lp)

    if missing_pid and IS_LINUX:
        note = "Some sockets belong to other users; run with sudo to see their processes."
    order = {"all interfaces": 0, "interface": 1, "local": 2}
    return sorted(ports.values(), key=lambda p: (order[p.exposure], p.port, p.proto)), note


# --------------------------------------------------------------------------- ssh

_RE_FAILED = re.compile(
    r"Failed (?P<method>\S+) for (?P<invalid>invalid user )?(?P<user>\S+) from (?P<ip>\S+)"
)
_RE_INVALID = re.compile(r"Invalid user (?P<user>\S*) from (?P<ip>\S+)")
_RE_ACCEPTED = re.compile(r"Accepted (?P<method>\S+) for (?P<user>\S+) from (?P<ip>\S+)")

# "Nov 26 10:00:00 host sshd[1]: msg" or ISO "2024-11-26T10:00:00.123+00:00 host sshd[1]: msg"
_RE_SYSLOG_TS = re.compile(r"^(?P<ts>[A-Z][a-z]{2}\s+\d+\s+\d\d:\d\d:\d\d)\s")
_RE_ISO_TS = re.compile(r"^(?P<ts>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:[+-]\d\d:?\d\d|Z)?)\s")


@dataclass
class SshAttacker:
    ip: str
    count: int = 0
    users: set[str] = field(default_factory=set)
    first: float = 0.0
    last: float = 0.0


@dataclass
class SshLogin:
    ts: float
    user: str
    ip: str
    method: str


@dataclass
class SshSummary:
    failures: int = 0
    attackers: list[SshAttacker] = field(default_factory=list)
    accepted: list[SshLogin] = field(default_factory=list)
    attempts: list[tuple[float, str, str]] = field(default_factory=list)  # (ts, ip, user)
    source: str = ""
    note: str | None = None
    available: bool = True


def _parse_line_ts(line: str, now: float) -> tuple[float | None, str]:
    """Split a log line into (timestamp, rest). Supports short-unix, ISO and syslog."""
    first, _, rest = line.partition(" ")
    try:
        return float(first), rest
    except ValueError:
        pass
    m = _RE_ISO_TS.match(line)
    if m:
        try:
            return datetime.fromisoformat(m.group("ts").replace("Z", "+00:00")).timestamp(), line[m.end():]
        except ValueError:
            return None, line
    m = _RE_SYSLOG_TS.match(line)
    if m:
        year = datetime.fromtimestamp(now).year
        try:
            dt = datetime.strptime(f"{year} {m.group('ts')}", "%Y %b %d %H:%M:%S")
        except ValueError:
            return None, line
        ts = dt.timestamp()
        if ts > now + 86400:  # December log read in January
            ts = dt.replace(year=year - 1).timestamp()
        return ts, line[m.end():]
    return None, line


def parse_ssh_log(lines: list[str], since: float, now: float | None = None) -> SshSummary:
    """Summarise sshd log lines. Lines may be journalctl short-unix, ISO or syslog format."""
    now = now or time.time()
    summary = SshSummary()
    attackers: dict[str, SshAttacker] = {}

    def hit(ip: str, user: str, ts: float) -> None:
        a = attackers.get(ip)
        if a is None:
            a = attackers[ip] = SshAttacker(ip, first=ts)
        a.count += 1
        a.users.add(user or "?")
        a.first = min(a.first, ts)
        a.last = max(a.last, ts)
        summary.failures += 1
        summary.attempts.append((ts, ip, user or "?"))

    for raw in lines:
        if "sshd" not in raw and "Failed" not in raw and "Invalid user" not in raw and "Accepted" not in raw:
            continue
        ts, rest = _parse_line_ts(raw.strip(), now)
        if ts is None:
            ts = now
        if ts < since:
            continue
        m = _RE_FAILED.search(rest)
        if m:
            # "Failed ... for invalid user X" duplicates the preceding "Invalid user X" line.
            if not m.group("invalid"):
                hit(m.group("ip"), m.group("user"), ts)
            continue
        m = _RE_INVALID.search(rest)
        if m:
            hit(m.group("ip"), m.group("user"), ts)
            continue
        m = _RE_ACCEPTED.search(rest)
        if m:
            summary.accepted.append(SshLogin(ts, m.group("user"), m.group("ip"), m.group("method")))

    summary.attackers = sorted(attackers.values(), key=lambda a: a.count, reverse=True)
    summary.accepted.sort(key=lambda s: s.ts, reverse=True)
    return summary


_PERM_HINTS = ("insufficient permissions", "not seeing messages from other users", "No journal files were")

# No -q: it also hides the "you are not seeing messages from other users" hint, which is how
# we tell "no SSH failures" apart from "can't read the system journal". Parsers skip hint lines.
_JOURNALCTL = ["journalctl", "--no-pager", "-o", "short-unix"]


def ssh_activity(hours: float = 24.0) -> SshSummary:
    if not IS_LINUX:
        return SshSummary(available=False, note="SSH log analysis is Linux-only.")
    since = time.time() - hours * 3600
    ok, out = run_cmd(
        [*_JOURNALCTL, "--since", f"-{int(hours)}h", "-t", "sshd", "-t", "sshd-session"],
        timeout=15,
    )
    limited = any(h in out for h in _PERM_HINTS)
    if ok and not limited:
        s = parse_ssh_log(out.splitlines(), since)
        s.source = "systemd journal"
        return s
    for path in ("/var/log/auth.log", "/var/log/secure"):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[-20000:]
        except FileNotFoundError:
            continue
        except PermissionError:
            return SshSummary(
                available=False, source=path,
                note="No permission to read SSH logs. Run `sudo lshm` or add yourself to the 'adm' group.",
            )
        s = parse_ssh_log(lines, since)
        s.source = path
        return s
    if limited:
        return SshSummary(
            available=False, source="systemd journal",
            note="Journal access is limited. Run `sudo lshm` or add yourself to 'adm'/'systemd-journal'.",
        )
    return SshSummary(available=False, note="No SSH logs found (sshd may not be installed).")


# --------------------------------------------------------------------------- services


@dataclass
class FailedUnit:
    name: str
    scope: str  # "system" | "user"
    description: str
    since: float | None = None


def parse_failed_units(text: str, scope: str) -> list[FailedUnit]:
    units = []
    for line in text.splitlines():
        line = line.strip().lstrip("●× ").strip()
        if not line or line.startswith(("0 loaded", "UNIT", "LOAD")):
            continue
        parts = line.split(None, 4)
        if len(parts) < 4 or parts[2] != "failed":
            continue
        units.append(FailedUnit(parts[0], scope, parts[4] if len(parts) > 4 else ""))
    return units


def parse_state_change(text: str, boot_time: float) -> dict[str, float]:
    """Parse `systemctl show -p Id -p StateChangeTimestampMonotonic u1 u2 ...`."""
    out: dict[str, float] = {}
    for block in text.split("\n\n"):
        props = dict(l.split("=", 1) for l in block.strip().splitlines() if "=" in l)
        uid, mono = props.get("Id"), props.get("StateChangeTimestampMonotonic")
        if uid and mono and mono.isdigit() and int(mono) > 0:
            out[uid] = boot_time + int(mono) / 1e6
    return out


def failed_units() -> tuple[list[FailedUnit], str | None]:
    if not IS_LINUX:
        return [], "systemd is Linux-only."
    result: list[FailedUnit] = []
    note = None
    for scope, extra in (("system", []), ("user", ["--user"])):
        ok, out = run_cmd(["systemctl", *extra, "--failed", "--plain", "--no-legend", "--no-pager"])
        if not ok:
            if scope == "system":
                note = "systemctl unavailable (not a systemd system?)."
            continue
        units = parse_failed_units(out, scope)
        if units:
            ok2, out2 = run_cmd(["systemctl", *extra, "show", "-p", "Id", "-p",
                                 "StateChangeTimestampMonotonic", *[u.name for u in units]])
            if ok2:
                since = parse_state_change(out2, psutil.boot_time())
                for u in units:
                    u.since = since.get(u.name)
        result.extend(units)
    return result, note


# --------------------------------------------------------------------------- oom


@dataclass
class OomKill:
    ts: float
    pid: int | None
    process: str
    rss: int | None  # bytes, when known
    killer: str  # "kernel" | "systemd-oomd" | "cgroup"


_RE_OOM_KERNEL = re.compile(
    r"(?P<cg>Memory cgroup out of memory: )?Killed process (?P<pid>\d+) \((?P<name>[^)]*)\)"
    r"(?:.*?anon-rss:(?P<rss>\d+)kB)?"
)
_RE_OOMD = re.compile(r"[Kk]illed (?P<unit>\S+) due to (?P<why>memory pressure|swap)")


def parse_oom_log(lines: list[str], now: float | None = None) -> list[OomKill]:
    now = now or time.time()
    kills: list[OomKill] = []
    for raw in lines:
        if "illed" not in raw:
            continue
        ts, rest = _parse_line_ts(raw.strip(), now)
        ts = ts or now
        m = _RE_OOM_KERNEL.search(rest)
        if m:
            rss = int(m.group("rss")) * 1024 if m.group("rss") else None
            kills.append(OomKill(ts, int(m.group("pid")), m.group("name"), rss,
                                 "cgroup" if m.group("cg") else "kernel"))
            continue
        m = _RE_OOMD.search(rest)
        if m:
            from lshm.collectors.apps import classify_cgroup

            cls = classify_cgroup(m.group("unit"))
            name = cls[1] if cls else m.group("unit").rsplit("/", 1)[-1]
            kills.append(OomKill(ts, None, name, None, "systemd-oomd"))
    kills.sort(key=lambda k: k.ts, reverse=True)
    return kills


def oom_kills(hours: float = 24.0) -> tuple[list[OomKill], str | None]:
    if not IS_LINUX:
        return [], "OOM history is Linux-only."
    lines: list[str] = []
    note = None
    base = [*_JOURNALCTL, "--since", f"-{int(hours)}h"]
    ok, out = run_cmd([*base, "-k"], timeout=15)
    if ok:
        if any(h in out for h in _PERM_HINTS):
            note = "Kernel log access is limited; run with sudo for complete OOM history."
        lines += out.splitlines()
    else:
        note = "journalctl unavailable; OOM history not shown."
    ok, out = run_cmd([*base, "-u", "systemd-oomd"], timeout=10)
    if ok:
        lines += out.splitlines()
    return parse_oom_log(lines), note


# --------------------------------------------------------------------------- bundle


@dataclass
class SecuritySnapshot:
    ts: float
    ports: list[ListeningPort]
    ssh: SshSummary
    failed: list[FailedUnit]
    ooms: list[OomKill]
    notes: list[str] = field(default_factory=list)
    oom_complete: bool = True  # False when the kernel log couldn't be (fully) read

    @property
    def exposed_ports(self) -> list[ListeningPort]:
        return [p for p in self.ports if p.exposure != "local" and not p.transient]

    @property
    def service_ports(self) -> list[ListeningPort]:
        return [p for p in self.ports if not p.transient]


def collect_security(hours: float = 24.0) -> SecuritySnapshot:
    ports, n1 = listening_ports()
    ssh = ssh_activity(hours)
    failed, n2 = failed_units()
    ooms, n3 = oom_kills(hours)
    notes = [n for n in (n1, n2, n3) if n]  # the SSH section shows its own note
    return SecuritySnapshot(time.time(), ports, ssh, failed, ooms, notes, oom_complete=n3 is None)

