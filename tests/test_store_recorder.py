import time

import pytest

from lshm.collectors.apps import AppGroup, AppsSnapshot
from lshm.collectors.security import (
    FailedUnit, ListeningPort, OomKill, SecuritySnapshot, SshLogin, SshSummary,
)
from lshm.collectors.system import Mount, SystemSnapshot, parse_psi
from lshm.config import Config
from lshm.recorder import Recorder
from lshm.store import AppRow, Store


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


def snap(ts, cpu=10.0, mem=40.0, disk_pct=50.0):
    return SystemSnapshot(
        ts=ts, cpu_percent=cpu, per_cpu=[cpu], ncpu=1, load=(0.1, 0.1, 0.1),
        mem_total=100, mem_used=int(mem), mem_available=100 - int(mem), mem_percent=mem,
        swap_total=0, swap_used=0, swap_percent=0.0,
        disk_read_bps=0, disk_write_bps=0, net_rx_bps=0, net_tx_bps=0,
        mounts=[Mount("/", "/dev/sda1", "ext4", 100, int(disk_pct), 100 - int(disk_pct), disk_pct)],
    )


def apps(ts):
    g = AppGroup("app:firefox", "app", "firefox", cpu=55.0, mem=3_000_000_000)
    return AppsSnapshot(ts, [g], [])


def test_series_buckets_and_gaps(store):
    t0 = 1_000_000.0
    for i in range(10):  # samples only in the first half of the window
        store.add_sample(t0 + i * 10, {"cpu": float(i), "mem": 50.0})
    rows = store.series(t0, t0 + 200, 20)
    assert len(rows) == 20
    assert rows[0]["cpu"] == 0.0 and rows[9]["cpu"] == 9.0
    assert all(r is None for r in rows[10:])
    assert store.bounds() == (t0, t0 + 90)


def test_event_dedupe_keeps_highest_value(store):
    assert store.add_event(100, "ssh", "info", "3 failed", dedupe="k", value=3)
    assert not store.add_event(100, "ssh", "warn", "12 failed", dedupe="k", value=12)
    assert not store.add_event(100, "ssh", "info", "5 failed", dedupe="k", value=5)  # shrinking window
    [e] = store.events(0, 200)
    assert e.title == "12 failed" and e.severity == "warn"


def test_ports_baseline_then_new(store):
    p1 = ListeningPort("tcp", "0.0.0.0", 22, 1, "sshd", "all interfaces")
    assert store.update_ports([p1], now=1000) == []  # first run = baseline, nothing is "new"
    assert not p1.is_new
    p2 = ListeningPort("tcp", "0.0.0.0", 8080, 2, "python3", "all interfaces")
    p1b = ListeningPort("tcp", "0.0.0.0", 22, 1, "sshd", "all interfaces")
    fresh = store.update_ports([p1b, p2], now=2000)
    assert [p.port for p in fresh] == [8080]
    assert p2.is_new and not p1b.is_new
    # read-only annotation gives the same answer
    p2c = ListeningPort("tcp", "0.0.0.0", 8080, 2, "python3", "all interfaces")
    store.annotate_ports([p2c], now=2100)
    assert p2c.is_new and p2c.first_seen == 2000


def test_apps_near(store):
    store.add_app_samples(100, [AppRow("app:a", "a", 5, 10, 0, 0, 1)])
    store.add_app_samples(130, [AppRow("app:b", "b", 50, 10, 0, 0, 1), AppRow("app:c", "c", 1, 99, 0, 0, 1)])
    ts, rows = store.apps_near(125)
    assert ts == 130 and [r.label for r in rows] == ["b", "c"]
    assert store.apps_near(10_000) == (None, [])


def test_recorder_threshold_hysteresis(store):
    cfg = Config()
    rec = Recorder(store, cfg)
    t = 10_000.0
    seq = [96, 97, 85, 96, 50, 96]  # crit, crit, warn, crit, ok, crit
    for i, cpu in enumerate(seq):
        rec.on_system(snap(t + i * 10, cpu=cpu), apps(t), force=True)
    cpu_events = [e for e in store.events(0, t + 1000) if e.title.startswith("CPU")]
    # Fires on first crit, stays quiet until CPU returns to normal, then fires again.
    assert len(cpu_events) == 2
    assert "firefox" in cpu_events[0].detail


def test_recorder_interval_respected(store):
    cfg = Config()
    cfg.history_interval = 10
    rec = Recorder(store, cfg)
    assert rec.on_system(snap(100.0))
    assert not rec.on_system(snap(102.0))
    assert rec.on_system(snap(110.0))


def test_recorder_disk_event(store):
    rec = Recorder(store, Config())
    rec.on_system(snap(100, disk_pct=50), force=True)
    rec.on_system(snap(110, disk_pct=90), force=True)
    rec.on_system(snap(120, disk_pct=91), force=True)
    disk = [e for e in store.events(0, 1000) if e.kind == "disk"]
    assert len(disk) == 1 and "/ 90% full" in disk[0].title


def test_recorder_security_events(store):
    rec = Recorder(store, Config())
    now = time.time()
    hour = (now // 3600) * 3600
    ssh = SshSummary(
        failures=12,
        attempts=[(hour + i, "203.0.113.9", "root") for i in range(12)],
        accepted=[SshLogin(hour + 50, "alice", "198.51.100.7", "publickey")],
    )
    sec = SecuritySnapshot(
        now, ports=[ListeningPort("tcp", "0.0.0.0", 22, 1, "sshd", "all interfaces")], ssh=ssh,
        failed=[FailedUnit("nginx.service", "system", "web", since=now - 100)],
        ooms=[OomKill(now - 50, 42, "chrome", 2 ** 30, "kernel")],
    )
    rec.on_security(sec)
    rec.on_security(sec)  # second scan must not duplicate anything
    titles = sorted(e.title for e in store.events(0, now + 10))
    assert titles == sorted([
        "12 failed SSH logins from 203.0.113.9",
        "SSH login: alice from 198.51.100.7",
        "system unit failed: nginx.service",
        "Out of memory: kernel killed chrome (1.0G)",
    ])


def test_parse_psi():
    text = "some avg10=12.34 avg60=1.00 avg300=0.50 total=123\nfull avg10=1.00 avg60=0.00 avg300=0.00 total=1\n"
    assert parse_psi(text) == 12.34
    assert parse_psi("") is None


def test_transient_udp_never_new(store):
    store.update_ports([], now=1000)  # baseline
    quic = ListeningPort("udp", "0.0.0.0", 54354, 9, "chrome", "all interfaces", transient=True)
    dns = ListeningPort("udp", "0.0.0.0", 53, 3, "dnsmasq", "all interfaces")
    fresh = store.update_ports([quic, dns], now=2000)
    assert [p.port for p in fresh] == [53]
    assert not quic.is_new and dns.is_new


def test_app_samples_every_30s(store):
    rec = Recorder(store, Config())
    for i in range(7):  # 60 seconds of 10s samples
        rec.on_system(snap(1000 + i * 10), apps(1000), force=True)
    n = store.conn.execute("SELECT COUNT(DISTINCT ts) FROM app_samples").fetchone()[0]
    assert n == 3  # t=0, 30, 60


def test_cpu_percents_from_times():
    from collections import namedtuple

    from lshm.collectors.system import cpu_percents

    T = namedtuple("T", "user nice system idle iowait guest guest_nice")
    prev = [T(100, 0, 50, 850, 0, 0, 0), T(0, 0, 0, 100, 0, 0, 0)]
    cur = [T(150, 0, 75, 875, 0, 0, 0), T(0, 0, 0, 100, 0, 0, 0)]  # core0 75% busy, core1 no change
    assert cpu_percents(prev, cur) == [75.0, 0.0]


def test_exposed_ports_counted_once_per_port():
    from lshm.insights import security_insights

    ports = [ListeningPort(proto, addr, port, None, "?", "all interfaces")
             for proto, addr, port in [("tcp", "0.0.0.0", 22), ("tcp6", "::", 22),
                                       ("udp", "0.0.0.0", 5353), ("udp6", "::", 5353)]]
    sec = SecuritySnapshot(time.time(), ports, SshSummary(), [], [])
    texts = [i.text for i in security_insights(sec)]
    assert "2 port(s) reachable from the network: 22, 5353" in texts
