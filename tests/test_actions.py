import os
import shutil
import subprocess
import sys
import time

import psutil
import pytest

from lshm.actions import FixEngine, can_close, close_app, current_user, is_protected, user_unit
from lshm.actions.fixes import (
    CpuPriority, DiskCleanup, IoPriority, MemoryCap, PowerProfile, RestartFailedUnit,
)
from lshm.collectors.apps import AppGroup, AppsSnapshot, ProcInfo
from lshm.collectors.security import FailedUnit, SecuritySnapshot, SshSummary
from lshm.collectors.system import Mount, SystemSnapshot
from lshm.store import Store

# Fixes act on Linux processes, cgroups and systemd; they don't exist on Windows.
pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")

USER = "alice"
UID = os.getuid() if hasattr(os, "getuid") else 1000
SCOPE = f"/user.slice/user-{UID}.slice/user@{UID}.service/app.slice/app-gnome-firefox-4211.scope"
GB = 1024 ** 3


class FakeRun:
    def __init__(self, outputs=None):
        self.calls = []
        self.outputs = outputs or {}

    def __call__(self, cmd, timeout=5.0):
        self.calls.append(cmd)
        for prefix, result in self.outputs.items():
            if " ".join(cmd).startswith(prefix):
                return result
        return True, ""


def proc(pid, name="firefox", user=USER, cgroup=SCOPE, cpu=0.0, rss=0):
    return ProcInfo(pid, 1, name, user, name, cpu, rss, 0, 0, 0, "running", "app:firefox", cgroup)


def group(name="firefox", kind="app", cpu=0.0, mem=0, procs=None, user=USER, io=0.0):
    procs = procs or [proc(4211, name, user)]
    return AppGroup(f"{kind}:{name}", kind, name, cpu=cpu, mem=mem, read_bps=io, procs=procs, users={user})


def snap(ts, cpu=10.0, psi_mem=0.0, psi_io=0.0, mounts=None):
    return SystemSnapshot(
        ts=ts, cpu_percent=cpu, per_cpu=[cpu], ncpu=1, load=(0, 0, 0), mem_total=8 * GB, mem_used=4 * GB,
        mem_available=4 * GB, mem_percent=50, swap_total=0, swap_used=0, swap_percent=0,
        disk_read_bps=0, disk_write_bps=0, net_rx_bps=0, net_tx_bps=0, mounts=mounts or [],
        psi_mem=psi_mem, psi_io=psi_io,
    )


def engine(fix, store=None):
    return FixEngine(store=store, fixes=[fix], user=USER)


def run_for(eng, seconds, groups, **snap_kw):
    """Feed the engine one snapshot every 10 s for `seconds`; return the last proposals."""
    t0 = 1_000_000.0
    out = []
    for i in range(int(seconds // 10) + 1):
        out = eng.update(snap(t0 + i * 10, **snap_kw), AppsSnapshot(t0 + i * 10, groups, []), None)
    return out


# ----------------------------------------------------------------------------- detection


def test_cpu_hog_needs_two_minutes():
    hog = [group(cpu=80)]
    assert run_for(engine(CpuPriority(FakeRun())), 110, hog) == []
    [p] = run_for(engine(CpuPriority(FakeRun())), 120, hog)
    assert p.title == "Lower firefox's CPU priority"
    assert p.command.endswith("app-gnome-firefox-4211.scope CPUWeight=20") and p.undoable


def test_cpu_hog_resets_when_it_calms_down():
    eng = engine(CpuPriority(FakeRun()))
    t0 = 1_000_000.0
    for i, cpu in enumerate([80] * 11 + [10] + [80] * 5):
        props = eng.update(snap(t0 + i * 10), AppsSnapshot(t0, [group(cpu=cpu)], []), None)
    assert props == []


def test_protected_and_foreign_apps_never_proposed():
    shell = group("gnome-shell", "service", cpu=90, procs=[proc(10, "gnome-shell")])
    other = group("postgres", "service", cpu=90, procs=[proc(11, "postgres", user="postgres")], user="postgres")
    kernel = group("kernel threads", "kernel", cpu=90)
    mine = group("python3", "process", cpu=90, procs=[proc(os.getpid(), "python3", cgroup=None)])
    assert is_protected(shell) and is_protected(kernel) and is_protected(mine, {os.getpid()})
    assert run_for(engine(CpuPriority(FakeRun())), 200, [shell, other, kernel, mine]) == []


def test_cpu_hog_without_scope_falls_back_to_renice():
    g = group("blender", "process", cpu=90, procs=[proc(5000, "blender", cgroup="/user.slice/session-3.scope")])
    [p] = run_for(engine(CpuPriority(FakeRun())), 120, [g])
    assert p.command.startswith("renice -n 10 -p 5000") and not p.undoable and "root" in p.warning


def test_user_unit_requires_one_user_scope():
    assert user_unit(group()) == "app-gnome-firefox-4211.scope"
    split = group(procs=[proc(1), proc(2, cgroup=SCOPE.replace("4211", "4212"))])
    assert user_unit(split) is None
    assert user_unit(group(procs=[proc(1, cgroup="/system.slice/nginx.service")])) is None


def test_memory_cap_targets_biggest_app():
    apps = [group(mem=3 * GB), group("slack", mem=1 * GB, procs=[proc(7, "slack", cgroup=SCOPE.replace("firefox", "slack"))])]
    eng = engine(MemoryCap(FakeRun()))
    assert run_for(eng, 20, apps, psi_mem=30) == []
    [p] = run_for(engine(MemoryCap(FakeRun())), 30, apps, psi_mem=30)
    assert p.id == "memory:app:firefox" and "2.4G" in p.title and "slow down" in p.warning


def test_io_priority_targets_busiest_app():
    apps = [group(io=50e6), group("tracker", io=5e6, procs=[proc(8, "tracker")])]
    [p] = run_for(engine(IoPriority(FakeRun())), 30, apps, psi_io=40)
    assert p.title == "Give firefox idle disk priority"


def test_power_profile_only_on_power_saver_and_ac(monkeypatch):
    monkeypatch.setattr(psutil, "sensors_battery", lambda: None)  # desktop: no battery
    saver = FakeRun({"powerprofilesctl get": (True, "power-saver\n")})
    [p] = run_for(engine(PowerProfile(saver)), 60, [], cpu=95)
    assert p.command == "powerprofilesctl set balanced"
    balanced = FakeRun({"powerprofilesctl get": (True, "balanced\n")})
    assert run_for(engine(PowerProfile(balanced)), 60, [], cpu=95) == []


def test_failed_units_user_restart_system_advice():
    sec = SecuritySnapshot(0, [], SshSummary(), [FailedUnit("sync.service", "user", ""),
                                                 FailedUnit("nginx.service", "system", "")], [])
    eng = engine(RestartFailedUnit(FakeRun()))
    user_p, sys_p = eng.update(snap(1.0), AppsSnapshot(1.0, [], []), sec)
    assert user_p.command == "systemctl --user restart sync.service" and not user_p.advice_only
    assert sys_p.advice_only and sys_p.root_command == "sudo systemctl restart nginx.service"
    assert not eng.apply(sys_p).ok


def test_disk_cleanup(tmp_path, monkeypatch):
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    trash = tmp_path / ".local/share/Trash/files"
    thumbs = tmp_path / ".cache/thumbnails/large"
    trash.mkdir(parents=True)
    thumbs.mkdir(parents=True)
    with open(trash / "old.iso", "wb") as fh:  # sparse: counts 60 MB without using disk
        fh.truncate(60 * 1024 ** 2)
    (thumbs / "a.png").write_bytes(b"x" * 1000)
    keep = tmp_path / "Documents/keep.txt"
    keep.parent.mkdir()
    keep.write_text("mine")
    fix = DiskCleanup(FakeRun(), home=tmp_path)
    mounts = [Mount("/", "/dev/sda1", "ext4", 100 * GB, 90 * GB, 10 * GB, 90.0)]
    props = engine(fix).update(snap(1.0, mounts=mounts), AppsSnapshot(1.0, [], []), None)
    home, system = props
    assert home.id == "disk:home-cleanup" and not home.undoable
    assert system.advice_only and "apt-get clean" in system.root_command
    out = engine(fix).apply(home)
    assert out.ok and not (trash / "old.iso").exists() and keep.exists() and trash.is_dir()


# ----------------------------------------------------------------------------- engine


def test_apply_undo_and_cooldown():
    run = FakeRun({"systemctl --user show": (True, "[not set]\n")})
    store = Store(":memory:")
    eng = engine(CpuPriority(run), store)
    [p] = run_for(eng, 120, [group(cpu=80)])
    out = eng.apply(p)
    assert out.ok and out.applied_id == p.id
    assert run.calls[-1][-1] == "CPUWeight=20"
    assert run_for(eng, 0, [group(cpu=80)]) == []  # applied: not proposed again
    assert eng.undo(p.id).ok
    # The kernel default is written back first, then systemd's setting is cleared.
    assert [c[-1] for c in run.calls[-2:]] == ["CPUWeight=100", "CPUWeight="]
    assert run_for(eng, 300, [group(cpu=80)]) == []  # cooling down after an undo
    titles = [e.title for e in store.events(0, time.time() + 1)]
    assert "Fix applied: Lower firefox's CPU priority" in titles and "Fix undone: Lower firefox's CPU priority" in titles
    store.close()


def test_broken_detector_is_skipped():
    class Boom(CpuPriority):
        def detect(self, ctx):
            raise RuntimeError("bug")

    assert engine(Boom(FakeRun())).update(snap(1.0), AppsSnapshot(1.0, [], []), None) == []


# ----------------------------------------------------------------------------- real system (Linux)

needs_user_systemd = pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("systemd-run") is None
    or subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True).returncode != 0,
    reason="needs a systemd user session",
)


@needs_user_systemd
def test_cpu_weight_apply_undo_on_throwaway_scope():
    unit = f"lshm-test-{os.getpid()}.scope"
    child = subprocess.Popen(["systemd-run", "--user", "--scope", f"--unit={unit}", "-q", "sleep", "60"])
    try:
        for _ in range(50):
            sleeper = [c for c in psutil.Process(child.pid).children() if c.name() == "sleep"] or \
                      ([psutil.Process(child.pid)] if psutil.Process(child.pid).name() == "sleep" else [])
            if sleeper:
                break
            time.sleep(0.1)
        pid = sleeper[0].pid
        with open(f"/proc/{pid}/cgroup") as fh:
            cgroup = fh.read().strip().split("::", 1)[1]
        g = AppGroup("app:sleep", "app", "sleep", cpu=90,
                     procs=[ProcInfo(pid, 1, "sleep", current_user(), "sleep 60", 90, 0, 0, 0, 0, "S", "app:sleep", cgroup)],
                     users={current_user()})
        eng = FixEngine(fixes=[CpuPriority()])
        [p] = run_for(eng, 120, [g])
        weight = f"/sys/fs/cgroup{cgroup}/cpu.weight"
        assert eng.apply(p).ok
        assert open(weight).read().strip() == "20"
        assert eng.undo(p.id).ok
        assert not os.path.exists(weight) or open(weight).read().strip() == "100"
    finally:
        subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True)
        child.wait(timeout=10)


def test_close_app_terminates_own_process():
    child = subprocess.Popen(["sleep", "60"])
    try:
        g = AppGroup("process:sleep", "process", "sleep",
                     procs=[ProcInfo(child.pid, os.getpid(), "sleep", current_user(), "sleep 60", 0, 0, 0, 0, 0,
                                     "S", "process:sleep")], users={current_user()})
        assert can_close(g)[0]
        assert close_app(g).ok
        assert child.wait(timeout=5) == -15  # SIGTERM
    finally:
        if child.poll() is None:
            child.kill()


def test_cannot_close_desktop_or_self():
    shell = group("gnome-shell", "service", procs=[proc(10, "gnome-shell", user=current_user())], user=current_user())
    me = group("python3", "process", procs=[proc(os.getpid(), "python3", user=current_user())], user=current_user())
    assert not can_close(shell)[0] and not can_close(me)[0]
