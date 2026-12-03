"""The fix catalogue. Each class detects one kind of problem and knows how to fix (and undo) it."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import psutil

from lshm.actions import (
    Fix, FixContext, Outcome, Proposal, Runner, is_protected, own_lineage, owned_by, user_unit,
)
from lshm.collectors.apps import AppGroup
from lshm.util import human_bytes, human_duration, run_cmd

CPU_HOG_PERCENT = 50.0  # share of the whole machine
CPU_HOG_SECONDS = 120.0
CPU_WEIGHT_LOW = 20  # systemd default is 100
MEM_STALL_PERCENT = 10.0
MEM_STALL_SECONDS = 30.0
MEM_MIN_APP = 300 * 1024 ** 2
IO_STALL_PERCENT = 20.0
IO_STALL_SECONDS = 30.0
IO_MIN_APP = 1024 ** 2  # bytes/s
POWER_BUSY_PERCENT = 70.0
POWER_BUSY_SECONDS = 60.0
DISK_FULL_PERCENT = 85.0
CLEANUP_MIN = 50 * 1024 ** 2


def _candidates(ctx: FixContext, lineage: set[int]) -> list[AppGroup]:
    """Apps the user may act on: their own, not part of the desktop session."""
    return [g for g in ctx.apps.groups if owned_by(g, ctx.user) and not is_protected(g, lineage)]


class CpuPriority(Fix):
    """An app keeps a big share of the CPU busy: give it a lower CPU weight."""

    name = "cpu"

    def detect(self, ctx: FixContext) -> list[Proposal]:
        out = []
        lineage = own_lineage()
        for g in _candidates(ctx, lineage):
            held = ctx.held(f"cpu:{g.key}", g.cpu >= CPU_HOG_PERCENT)
            if held < CPU_HOG_SECONDS:
                continue
            unit = user_unit(g)
            why = f"{g.label} has used {g.cpu:.0f}% of the CPU for {human_duration(held)}"
            if unit:
                out.append(Proposal(
                    f"cpu:{g.key}", self.name, f"Lower {g.label}'s CPU priority", why,
                    f"Other apps get the CPU first; {g.label} keeps running on what is left.",
                    command=f"systemctl --user set-property --runtime {unit} CPUWeight={CPU_WEIGHT_LOW}",
                    params={"unit": unit, "label": g.label},
                ))
            else:
                pids = [p.pid for p in g.procs]
                out.append(Proposal(
                    f"cpu:{g.key}", self.name, f"Lower {g.label}'s CPU priority", why,
                    f"Other apps get the CPU first; {g.label} keeps running on what is left.",
                    command=f"renice -n 10 -p {' '.join(map(str, pids[:8]))}{' ...' if len(pids) > 8 else ''}",
                    undoable=False,
                    warning="Can't be undone without root; restart the app to get its priority back.",
                    params={"pids": pids, "label": g.label},
                ))
        return out

    def apply(self, p: Proposal):
        if "unit" in p.params:
            unit = p.params["unit"]
            ok, before = self.run(["systemctl", "--user", "show", "-p", "CPUWeight", "--value", unit])
            prev = before.strip() if ok and before.strip().isdigit() else ""
            ok, out = self.run(["systemctl", "--user", "set-property", "--runtime", unit,
                                f"CPUWeight={CPU_WEIGHT_LOW}"])
            if not ok:
                return Outcome(False, f"Could not lower the priority: {out}"), None
            return Outcome(True, f"Lowered {p.params['label']}'s CPU priority."), {"unit": unit, "prev": prev}
        done = 0
        for pid in p.params["pids"]:
            try:
                proc = psutil.Process(pid)
                if proc.nice() < 10:
                    proc.nice(10)
                done += 1
            except psutil.NoSuchProcess:
                continue
        if not done:
            return Outcome(False, f"{p.params['label']} is no longer running."), None
        return Outcome(True, f"Lowered {p.params['label']}'s CPU priority ({done} processes)."), None

    def undo(self, params: dict) -> Outcome:
        # `CPUWeight=` alone only clears systemd's setting: the kernel's cpu.weight keeps the low
        # value. Write the old weight (or the kernel default, 100) first, then clear if it was unset.
        unit, prev = params["unit"], params["prev"]
        ok, out = self.run(["systemctl", "--user", "set-property", "--runtime", unit, f"CPUWeight={prev or 100}"])
        if ok and not prev:
            ok, out = self.run(["systemctl", "--user", "set-property", "--runtime", unit, "CPUWeight="])
        return Outcome(ok, "CPU priority restored." if ok else f"Could not restore: {out}")


class MemoryCap(Fix):
    """The system is stalling on memory: cap the biggest app so it gives memory back first."""

    name = "memory"

    def detect(self, ctx: FixContext) -> list[Proposal]:
        psi = ctx.snap.psi_mem
        held = ctx.held("memory-pressure", psi is not None and psi >= MEM_STALL_PERCENT)
        if held < MEM_STALL_SECONDS:
            return []
        apps = [g for g in _candidates(ctx, own_lineage()) if g.mem >= MEM_MIN_APP and user_unit(g)]
        if not apps:
            return []
        g = max(apps, key=lambda g: g.mem)
        unit = user_unit(g)
        cap = max(int(g.mem * 0.8) // 1024 ** 2, 256) * 1024 ** 2
        return [Proposal(
            f"memory:{g.key}", self.name, f"Cap {g.label}'s memory at {human_bytes(cap)}",
            f"Tasks stalled waiting for memory {psi:.0f}% of the time; {g.label} holds {human_bytes(g.mem)}",
            f"The kernel takes memory back from {g.label} before the rest of the system.",
            command=f"systemctl --user set-property --runtime {unit} MemoryHigh={cap}",
            warning=f"{g.label} may slow down while its memory is reclaimed or swapped.",
            params={"unit": unit, "label": g.label, "cap": cap},
        )]

    def apply(self, p: Proposal):
        ok, out = self.run(["systemctl", "--user", "set-property", "--runtime", p.params["unit"],
                            f"MemoryHigh={p.params['cap']}"])
        if not ok:
            return Outcome(False, f"Could not cap memory: {out}"), None
        return Outcome(True, f"Capped {p.params['label']} at {human_bytes(p.params['cap'])}."), {"unit": p.params["unit"]}

    def undo(self, params: dict) -> Outcome:
        ok, out = self.run(["systemctl", "--user", "set-property", "--runtime", params["unit"],
                            "MemoryHigh=infinity"])
        return Outcome(ok, "Memory cap removed." if ok else f"Could not remove the cap: {out}")


class IoPriority(Fix):
    """Tasks are waiting on the disk because of a background app: give it idle I/O priority."""

    name = "io"

    def detect(self, ctx: FixContext) -> list[Proposal]:
        psi = ctx.snap.psi_io
        held = ctx.held("io-pressure", psi is not None and psi >= IO_STALL_PERCENT)
        if held < IO_STALL_SECONDS:
            return []
        apps = [g for g in _candidates(ctx, own_lineage()) if g.read_bps + g.write_bps >= IO_MIN_APP]
        if not apps:
            return []
        g = max(apps, key=lambda g: g.read_bps + g.write_bps)
        pids = [p.pid for p in g.procs]
        return [Proposal(
            f"io:{g.key}", self.name, f"Give {g.label} idle disk priority",
            f"Tasks waited on the disk {psi:.0f}% of the time; {g.label} is using "
            f"{human_bytes(g.read_bps + g.write_bps, '/s')}",
            f"{g.label} only uses the disk when nothing else needs it.",
            command=f"ionice -c3 -p {' '.join(map(str, pids[:8]))}{' ...' if len(pids) > 8 else ''}",
            params={"pids": pids, "label": g.label},
        )]

    def apply(self, p: Proposal):
        before = {}
        for pid in p.params["pids"]:
            try:
                proc = psutil.Process(pid)
                old = proc.ionice()
                proc.ionice(psutil.IOPRIO_CLASS_IDLE)
                before[pid] = (int(old.ioclass), int(old.value))
            except psutil.NoSuchProcess:
                continue
        if not before:
            return Outcome(False, f"{p.params['label']} is no longer running."), None
        return Outcome(True, f"{p.params['label']} now has idle disk priority."), {"before": before}

    def undo(self, params: dict) -> Outcome:
        restored = 0
        for pid, (ioclass, value) in params["before"].items():
            try:
                psutil.Process(int(pid)).ionice(ioclass, value if ioclass in (1, 2) else None)
                restored += 1
            except psutil.NoSuchProcess:
                continue
        return Outcome(True, f"Disk priority restored ({restored} processes).")


class PowerProfile(Fix):
    """The CPU is busy while the power profile is power-saver on AC power."""

    name = "power"

    def __init__(self, run: Runner = run_cmd) -> None:
        super().__init__(run)
        self._cache: tuple[float, str | None] = (float("-inf"), None)

    def _profile(self, now: float) -> str | None:
        if now - self._cache[0] > 30:
            ok, out = self.run(["powerprofilesctl", "get"])
            self._cache = (now, out.strip() if ok else None)
        return self._cache[1]

    def detect(self, ctx: FixContext) -> list[Proposal]:
        held = ctx.held("cpu-busy", ctx.snap.cpu_percent >= POWER_BUSY_PERCENT)
        if held < POWER_BUSY_SECONDS:
            return []
        try:
            battery = psutil.sensors_battery()
        except Exception:
            battery = None
        if battery is not None and not battery.power_plugged:
            return []  # on battery, power-saver is the right call
        if self._profile(ctx.now) != "power-saver":
            return []
        return [Proposal(
            "power:balanced", self.name, "Switch the power profile to Balanced",
            f"The CPU has been {ctx.snap.cpu_percent:.0f}% busy for {human_duration(held)} "
            "on power-saver while on AC power",
            "The CPU may run at higher clock speeds again.",
            command="powerprofilesctl set balanced",
        )]

    def apply(self, p: Proposal):
        ok, out = self.run(["powerprofilesctl", "set", "balanced"])
        self._cache = (float("-inf"), None)
        if not ok:
            return Outcome(False, f"Could not change the power profile: {out}"), None
        return Outcome(True, "Power profile set to Balanced."), {"profile": "power-saver"}

    def undo(self, params: dict) -> Outcome:
        ok, out = self.run(["powerprofilesctl", "set", params["profile"]])
        self._cache = (float("-inf"), None)
        return Outcome(ok, "Power profile set back to power-saver." if ok else f"Could not change it: {out}")


def _dir_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _clear_dir(path: Path) -> int:
    """Delete everything inside `path` (not the directory itself). Returns bytes freed."""
    freed = 0
    if not path.is_dir():
        return 0
    for child in path.iterdir():
        try:
            size = _dir_size(child) if child.is_dir() and not child.is_symlink() else child.lstat().st_size
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
            freed += size
        except OSError:
            continue
    return freed


def _mount_of(path: str, mounts) -> object | None:
    best = None
    for m in mounts:
        mp = m.mountpoint.rstrip("/") or "/"
        if (path == mp or path.startswith(mp.rstrip("/") + "/")) and (best is None or len(mp) > len(best.mountpoint)):
            best = m
    return best


class DiskCleanup(Fix):
    """The disk holding your home folder is nearly full: empty the trash and the thumbnail cache.

    A full system disk outside your home needs root: that comes back as advice with the command.
    """

    name = "disk"

    def __init__(self, run: Runner = run_cmd, home: Path | None = None) -> None:
        super().__init__(run)
        self.home = home or Path.home()
        self._sizes: tuple[float, dict[str, int]] = (float("-inf"), {})

    def targets(self) -> dict[str, Path]:
        data = Path(os.environ.get("XDG_DATA_HOME") or self.home / ".local" / "share")
        cache = Path(os.environ.get("XDG_CACHE_HOME") or self.home / ".cache")
        return {
            "trash files": data / "Trash" / "files",
            "trash info": data / "Trash" / "info",
            "thumbnail cache": cache / "thumbnails",
        }

    def _measure(self, now: float) -> dict[str, int]:
        if now - self._sizes[0] > 300:  # walking big folders is slow: every 5 minutes at most
            self._sizes = (now, {k: _dir_size(p) for k, p in self.targets().items() if p.is_dir()})
        return self._sizes[1]

    def detect(self, ctx: FixContext) -> list[Proposal]:
        out = []
        home_mount = _mount_of(str(self.home), ctx.snap.mounts)
        if home_mount is not None and home_mount.percent >= DISK_FULL_PERCENT:
            sizes = self._measure(ctx.now)
            total = sum(sizes.values())
            if total >= CLEANUP_MIN:
                parts = ", ".join(f"{k} {human_bytes(v)}" for k, v in sizes.items() if v)
                out.append(Proposal(
                    "disk:home-cleanup", self.name, f"Free {human_bytes(total)} on {home_mount.mountpoint}",
                    f"{home_mount.mountpoint} is {home_mount.percent:.0f}% full",
                    f"Empties the trash and the thumbnail cache ({parts}).",
                    command="rm -rf ~/.local/share/Trash/{files,info}/* ~/.cache/thumbnails/*",
                    undoable=False, warning="Files in the trash are deleted permanently.",
                    params={"total": total},
                ))
        root = _mount_of("/", ctx.snap.mounts)
        if root is not None and root.percent >= DISK_FULL_PERCENT:
            out.append(Proposal(
                "disk:system", self.name, "Free space on the system disk (needs root)",
                f"/ is {root.percent:.0f}% full, {human_bytes(root.free)} left",
                "Removes downloaded package files and old system logs.",
                root_command="sudo apt-get clean && sudo journalctl --vacuum-size=200M",
            ))
        return out

    def apply(self, p: Proposal):
        freed = sum(_clear_dir(path) for path in self.targets().values())
        self._sizes = (float("-inf"), {})
        return Outcome(True, f"Freed {human_bytes(freed)}."), None


class RestartFailedUnit(Fix):
    """A systemd unit failed: restart it (user units), or show the command (system units)."""

    name = "unit"

    def detect(self, ctx: FixContext) -> list[Proposal]:
        if ctx.sec is None:
            return []
        out = []
        for u in ctx.sec.failed:
            why = f"{u.name} failed" + (f" {human_duration(ctx.now - u.since)} ago" if u.since else "")
            if u.scope == "user":
                out.append(Proposal(
                    f"unit:user:{u.name}", self.name, f"Restart {u.name}", why,
                    f"Starts {u.name} again. If it keeps failing, its log below says why.",
                    command=f"systemctl --user restart {u.name}", undoable=False,
                    params={"unit": u.name},
                ))
            else:
                out.append(Proposal(
                    f"unit:system:{u.name}", self.name, f"Restart {u.name} (needs root)", why,
                    f"Starts {u.name} again. Check its log first: systemctl status {u.name}",
                    root_command=f"sudo systemctl restart {u.name}",
                ))
        return out

    def preview(self, p: Proposal) -> str:
        if "unit" not in p.params:
            return ""
        ok, out = self.run(["journalctl", "--user", "-u", p.params["unit"], "-n", "20", "--no-pager",
                            "-o", "short"], 10)
        return out if ok else ""

    def apply(self, p: Proposal):
        ok, out = self.run(["systemctl", "--user", "restart", p.params["unit"]], 30)
        if not ok:
            return Outcome(False, f"{p.params['unit']} failed to start again: {out}"), None
        time.sleep(0.5)
        return Outcome(True, f"Restarted {p.params['unit']}."), None


def default_fixes(run: Runner = run_cmd) -> list[Fix]:
    return [CpuPriority(run), MemoryCap(run), IoPriority(run), PowerProfile(run), DiskCleanup(run),
            RestartFailedUnit(run)]
