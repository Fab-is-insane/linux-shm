from datetime import datetime

from lshm.collectors.security import (
    exposure_of, parse_failed_units, parse_oom_log, parse_ssh_log, parse_state_change,
)

NOW = datetime(2026, 11, 26, 12, 0, 0).timestamp()


def test_ssh_journal_short_unix():
    t = NOW - 600
    lines = [
        f"{t:.6f} host sshd[100]: Invalid user admin from 203.0.113.9 port 51022",
        f"{t+1:.6f} host sshd[100]: Failed password for invalid user admin from 203.0.113.9 port 51022 ssh2",
        f"{t+2:.6f} host sshd[101]: Failed password for root from 203.0.113.9 port 51030 ssh2",
        f"{t+3:.6f} host sshd[102]: Failed publickey for alice from 198.51.100.7 port 4000 ssh2",
        f"{t+4:.6f} host sshd[103]: Accepted publickey for alice from 198.51.100.7 port 4001 ssh2: ED25519 SHA256:x",
        f"{t+5:.6f} host sshd-session[104]: Invalid user oracle from 2001:db8::1 port 22",
        f"{NOW - 200000:.6f} host sshd[1]: Failed password for root from 192.0.2.1 port 1 ssh2",  # too old
    ]
    s = parse_ssh_log(lines, since=NOW - 86400, now=NOW)
    # The "Failed password for invalid user" line must not double count the "Invalid user" line.
    assert s.failures == 4
    by_ip = {a.ip: a for a in s.attackers}
    assert by_ip["203.0.113.9"].count == 2
    assert by_ip["203.0.113.9"].users == {"admin", "root"}
    assert by_ip["2001:db8::1"].users == {"oracle"}
    assert "192.0.2.1" not in by_ip
    assert s.attackers[0].ip == "203.0.113.9"
    assert [(a.user, a.ip, a.method) for a in s.accepted] == [("alice", "198.51.100.7", "publickey")]
    assert len(s.attempts) == 4


def test_ssh_syslog_and_iso_formats():
    lines = [
        "Nov 26 11:00:00 host sshd[1]: Failed password for root from 10.0.0.5 port 22 ssh2",
        "2026-11-26T11:30:00.123456+00:00 host sshd[2]: Invalid user test from 10.0.0.6 port 22",
        "Nov 20 11:00:00 host sshd[1]: Failed password for root from 10.0.0.7 port 22 ssh2",  # too old
        "Nov 26 11:00:00 host CRON[5]: pam_unix(cron:session): session opened",
    ]
    s = parse_ssh_log(lines, since=NOW - 86400, now=NOW)
    assert {a.ip for a in s.attackers} == {"10.0.0.5", "10.0.0.6"}


def test_failed_units():
    text = (
        "nginx.service         loaded failed failed A high performance web server\n"
        "● snapd.seeded.service loaded failed failed Wait until snapd is fully seeded\n"
        "foo.mount loaded active mounted not failed\n"
    )
    units = parse_failed_units(text, "system")
    assert [u.name for u in units] == ["nginx.service", "snapd.seeded.service"]
    assert units[0].description == "A high performance web server"
    assert parse_failed_units("", "user") == []


def test_state_change():
    text = "Id=nginx.service\nStateChangeTimestampMonotonic=5000000\n\nId=bad.service\nStateChangeTimestampMonotonic=0\n"
    assert parse_state_change(text, boot_time=1000.0) == {"nginx.service": 1005.0}


def test_oom_log():
    t = NOW - 3600
    lines = [
        f"{t:.6f} host kernel: Out of memory: Killed process 4242 (chrome) total-vm:9000000kB, "
        "anon-rss:2097152kB, file-rss:0kB, shmem-rss:0kB, UID:1000 pgtables:100kB oom_score_adj:300",
        f"{t+60:.6f} host kernel: Memory cgroup out of memory: Killed process 77 (java) total-vm:1kB, anon-rss:1024kB",
        f"{t+120:.6f} host systemd-oomd[600]: Killed /user.slice/user-1000.slice/user@1000.service/app.slice/"
        "app-gnome-firefox-1234.scope due to memory pressure for /user.slice/user-1000.slice/user@1000.service "
        "being 72.39% > 50.00% for > 20s with reclaim activity",
        f"{t:.6f} host kernel: usb 1-1: new device",
    ]
    kills = parse_oom_log(lines, now=NOW)
    assert [(k.process, k.killer) for k in kills] == [
        ("firefox", "systemd-oomd"), ("java", "cgroup"), ("chrome", "kernel"),
    ]
    chrome = kills[-1]
    assert chrome.pid == 4242 and chrome.rss == 2 * 1024 ** 3


def test_exposure():
    assert exposure_of("127.0.0.1") == "local"
    assert exposure_of("::1") == "local"
    assert exposure_of("127.0.0.53") == "local"
    assert exposure_of("0.0.0.0") == "all interfaces"
    assert exposure_of("::") == "all interfaces"
    assert exposure_of("192.168.1.10") == "interface"


JOURNAL_HINT = (
    "Hint: You are currently not seeing messages from other users and the system.\n"
    "      Users in groups 'adm', 'systemd-journal' can see all messages.\n"
    "      Pass -q to turn off this notice.\n"
    "-- No entries --"
)


def test_ssh_unreadable_journal_is_not_zero_failures(monkeypatch, tmp_path):
    # Unprivileged users get an empty journal plus a hint; that must not read as "0 failed logins".
    import builtins

    from lshm.collectors import security

    monkeypatch.setattr(security, "IS_LINUX", True)
    cmds = []
    monkeypatch.setattr(security, "run_cmd", lambda cmd, timeout=5: (cmds.append(cmd), (True, JOURNAL_HINT))[1])
    real_open = builtins.open
    monkeypatch.setattr(builtins, "open", lambda p, *a, **k: real_open(tmp_path / "missing", *a, **k)
                        if str(p).startswith("/var/log/") else real_open(p, *a, **k))
    s = security.ssh_activity()
    assert not s.available and "sudo" in s.note
    kills, note = security.oom_kills()
    assert kills == [] and note and "limited" in note
    # -q would suppress the hint on a real system, making the journal look readable but empty.
    assert cmds and not any("-q" in c for c in cmds)
