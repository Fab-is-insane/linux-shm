"""Runs the real collectors against the live kernel. Linux only (CI runs these)."""

import sys
import time

import pytest

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")


def test_apps_collector_uses_cgroups():
    from lshm.collectors.apps import AppsCollector

    col = AppsCollector()
    col.collect()
    time.sleep(0.5)
    snap = col.collect()
    assert snap.procs and snap.groups
    kinds = {g.kind for g in snap.groups}
    assert "kernel" in kinds  # kernel threads are always present
    # On systemd hosts most daemons should be recognised as services.
    import os

    if os.path.isdir("/run/systemd/system"):
        assert "service" in kinds or "system" in kinds
    assert sum(len(g.procs) for g in snap.groups) == len(snap.procs)


def test_system_collector():
    from lshm.collectors.system import SystemCollector

    col = SystemCollector()
    time.sleep(0.3)
    snap = col.collect()
    assert 0 <= snap.cpu_percent <= 100
    assert snap.mem_total > 0
    assert any(m.mountpoint == "/" for m in snap.mounts)


def test_security_collector_does_not_crash():
    from lshm.collectors.security import collect_security

    sec = collect_security()
    assert isinstance(sec.ports, list)
    assert sec.ssh is not None
