"""Whole-machine metrics: CPU, memory, swap, disks, network, pressure."""

from __future__ import annotations

import os
import platform
import socket
import time
from dataclasses import dataclass, field

import psutil

from lshm.util import IS_LINUX

# Filesystems that are never interesting for "is my disk full?"
_SKIP_FSTYPES = {
    "squashfs", "tmpfs", "devtmpfs", "overlay", "proc", "sysfs", "cgroup",
    "cgroup2", "autofs", "devpts", "mqueue", "debugfs", "tracefs", "fusectl",
    "securityfs", "pstore", "bpf", "configfs", "efivarfs", "ramfs", "nsfs",
    "fuse.portal", "fuse.gvfsd-fuse",
}


@dataclass
class Mount:
    mountpoint: str
    device: str
    fstype: str
    total: int
    used: int
    free: int
    percent: float


@dataclass
class Interface:
    name: str
    is_up: bool
    ipv4: list[str]
    rx_bps: float
    tx_bps: float


@dataclass
class SystemSnapshot:
    ts: float
    cpu_percent: float
    per_cpu: list[float]
    ncpu: int
    load: tuple[float, float, float]
    mem_total: int
    mem_used: int
    mem_available: int
    mem_percent: float
    swap_total: int
    swap_used: int
    swap_percent: float
    disk_read_bps: float
    disk_write_bps: float
    net_rx_bps: float
    net_tx_bps: float
    mounts: list[Mount] = field(default_factory=list)
    interfaces: list[Interface] = field(default_factory=list)
    cpu_temp: float | None = None
    # Pressure-stall info (Linux >= 4.20): % of time tasks were stalled, avg over 10s
    psi_cpu: float | None = None
    psi_mem: float | None = None
    psi_io: float | None = None


@dataclass
class SystemInfo:
    os_name: str
    kernel: str
    arch: str
    hostname: str
    cpu_model: str
    boot_time: float


def read_os_name(path: str = "/etc/os-release") -> str:
    try:
        with open(path, encoding="utf-8") as fh:
            data = {}
            for line in fh:
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    data[k] = v.strip('"')
        return data.get("PRETTY_NAME") or data.get("NAME") or platform.system()
    except OSError:
        return f"{platform.system()} {platform.release()}"


def _cpu_model() -> str:
    if IS_LINUX:
        try:
            with open("/proc/cpuinfo", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("model name"):
                        return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return platform.processor() or platform.machine()


def system_info() -> SystemInfo:
    return SystemInfo(
        os_name=read_os_name(),
        kernel=platform.release(),
        arch=platform.machine(),
        hostname=socket.gethostname(),
        cpu_model=_cpu_model(),
        boot_time=psutil.boot_time(),
    )


def parse_psi(text: str) -> float | None:
    """Parse /proc/pressure/* and return the 'some avg10' value."""
    for line in text.splitlines():
        if line.startswith("some"):
            for part in line.split():
                if part.startswith("avg10="):
                    try:
                        return float(part[6:])
                    except ValueError:
                        return None
    return None


def _read_psi(kind: str) -> float | None:
    if not IS_LINUX:
        return None
    try:
        with open(f"/proc/pressure/{kind}", encoding="utf-8") as fh:
            return parse_psi(fh.read())
    except OSError:
        return None


def _cpu_temp() -> float | None:
    fn = getattr(psutil, "sensors_temperatures", None)
    if fn is None:
        return None
    try:
        temps = fn()
    except Exception:
        return None
    for key in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz"):
        entries = temps.get(key)
        if entries:
            return max(e.current for e in entries)
    return None


def list_mounts() -> list[Mount]:
    mounts: list[Mount] = []
    seen_devices: set[str] = set()
    try:
        parts = psutil.disk_partitions(all=False)
    except Exception:
        return mounts
    for p in parts:
        if p.fstype in _SKIP_FSTYPES or p.mountpoint.startswith(("/snap/", "/var/snap/")):
            continue
        if p.device in seen_devices and p.device:
            continue
        try:
            u = psutil.disk_usage(p.mountpoint)
        except (OSError, PermissionError):
            continue
        if u.total == 0:
            continue
        seen_devices.add(p.device)
        mounts.append(Mount(p.mountpoint, p.device, p.fstype, u.total, u.used, u.free, u.percent))
    return mounts


def _busy_total(t) -> tuple[float, float]:
    # guest time is already included in user/nice on Linux
    total = sum(t) - getattr(t, "guest", 0.0) - getattr(t, "guest_nice", 0.0)
    idle = t.idle + getattr(t, "iowait", 0.0)
    return total - idle, total


def cpu_percents(prev, cur) -> list[float]:
    """Per-CPU busy % between two psutil.cpu_times(percpu=True) readings."""
    out = []
    for a, b in zip(prev, cur):
        busy_a, total_a = _busy_total(a)
        busy_b, total_b = _busy_total(b)
        dt = total_b - total_a
        out.append(round(min(max((busy_b - busy_a) / dt * 100, 0.0), 100.0), 1) if dt > 0 else 0.0)
    return out


class SystemCollector:
    """Stateful collector: rates (disk/network bytes per second) need two samples."""

    def __init__(self) -> None:
        self._last_ts: float | None = None
        self._last_disk = None
        self._last_net = None
        self._last_nics: dict = {}
        self._mounts_cache: list[Mount] = []
        self._mounts_ts = 0.0
        # We diff cpu_times ourselves: psutil.cpu_percent(None) keeps its baseline per thread,
        # which breaks when collection runs on worker threads.
        self._last_cpu = psutil.cpu_times(percpu=True)

    def collect(self) -> SystemSnapshot:
        now = time.time()
        dt = (now - self._last_ts) if self._last_ts else None

        cur_cpu = psutil.cpu_times(percpu=True)
        per_cpu = cpu_percents(self._last_cpu, cur_cpu)
        self._last_cpu = cur_cpu
        cpu = sum(per_cpu) / len(per_cpu) if per_cpu else 0.0
        try:
            load = os.getloadavg()
        except (AttributeError, OSError):
            load = (0.0, 0.0, 0.0)

        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()

        disk = _safe(psutil.disk_io_counters)
        net = _safe(psutil.net_io_counters)
        nics = _safe(lambda: psutil.net_io_counters(pernic=True)) or {}

        def rate(cur, prev, attr):
            if dt is None or cur is None or prev is None or dt <= 0:
                return 0.0
            return max(getattr(cur, attr) - getattr(prev, attr), 0) / dt

        snap = SystemSnapshot(
            ts=now,
            cpu_percent=round(cpu, 1),
            per_cpu=per_cpu,
            ncpu=len(per_cpu) or (os.cpu_count() or 1),
            load=tuple(load),  # type: ignore[arg-type]
            mem_total=vm.total,
            mem_used=vm.total - vm.available,
            mem_available=vm.available,
            mem_percent=vm.percent,
            swap_total=sw.total,
            swap_used=sw.used,
            swap_percent=sw.percent,
            disk_read_bps=rate(disk, self._last_disk, "read_bytes"),
            disk_write_bps=rate(disk, self._last_disk, "write_bytes"),
            net_rx_bps=rate(net, self._last_net, "bytes_recv"),
            net_tx_bps=rate(net, self._last_net, "bytes_sent"),
            cpu_temp=_cpu_temp(),
            psi_cpu=_read_psi("cpu"),
            psi_mem=_read_psi("memory"),
            psi_io=_read_psi("io"),
        )

        # Mounts change rarely and statvfs on network mounts can be slow: cache 30s.
        if now - self._mounts_ts > 30 or not self._mounts_cache:
            self._mounts_cache = list_mounts()
            self._mounts_ts = now
        snap.mounts = self._mounts_cache

        stats = _safe(psutil.net_if_stats) or {}
        addrs = _safe(psutil.net_if_addrs) or {}
        for name, counters in nics.items():
            if name == "lo" or name.startswith(("veth", "Loopback")):
                continue
            st = stats.get(name)
            ipv4 = [a.address for a in addrs.get(name, []) if a.family == socket.AF_INET]
            prev = self._last_nics.get(name)
            snap.interfaces.append(
                Interface(
                    name=name,
                    is_up=bool(st and st.isup),
                    ipv4=ipv4,
                    rx_bps=rate(counters, prev, "bytes_recv"),
                    tx_bps=rate(counters, prev, "bytes_sent"),
                )
            )
        snap.interfaces.sort(key=lambda i: (not i.is_up, not i.ipv4, i.name))

        self._last_ts, self._last_disk, self._last_net, self._last_nics = now, disk, net, nics
        return snap


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None
