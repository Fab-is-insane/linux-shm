"""Command-line entry point: `lshm [tui|record|report|events|install-service|perms]`."""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import stat
import sys
import threading
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from lshm import __version__
from lshm.config import load_config
from lshm.util import IS_LINUX, default_db_path, human_bytes, run_cmd


def _parse_since(text: str) -> float:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhdw]?)", text.strip())
    if not m:
        raise argparse.ArgumentTypeError("use e.g. 30m, 6h, 2d")
    mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]
    return float(m.group(1)) * mult


def _open_store(args):
    from lshm.store import Store

    return Store(Path(args.db) if args.db else default_db_path())


# ----------------------------------------------------------------------------- commands


def cmd_tui(args, cfg) -> int:
    from lshm.tui.app import LshmApp

    if args.refresh:
        cfg.refresh = args.refresh
    store = _open_store(args)
    try:
        LshmApp(cfg, store, record=not args.no_record).run()
    finally:
        store.close()
    return 0


def cmd_record(args, cfg) -> int:
    from lshm.recorder import RecorderLock, run_headless

    if args.interval:
        cfg.history_interval = args.interval
    store = _open_store(args)
    lock = RecorderLock(store.path)
    if not lock.acquire():
        print(f"Another lshm recorder is already writing to {store.path}", file=sys.stderr)
        return 1
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    try:
        run_headless(store, cfg, stop=stopping.is_set, log=lambda m: print(m, flush=True),
                     sleep=stopping.wait)
    finally:
        lock.release()
        store.close()
    return 0


def cmd_report(args, cfg) -> int:
    from lshm.collectors.apps import AppsCollector
    from lshm.collectors.security import collect_security
    from lshm.collectors.system import SystemCollector, system_info
    from lshm.insights import SEVERITY_RANK, overall, resource_insights, security_insights

    syscol, appcol = SystemCollector(), AppsCollector()
    appcol.collect()
    time.sleep(1.0)
    snap, apps = syscol.collect(), appcol.collect()
    sec = None if args.no_security else collect_security()
    insights = resource_insights(snap, apps, cfg) + (security_insights(sec) if sec else [])
    health = overall(insights)
    info = system_info()
    notes = []
    if sec:
        notes = list(sec.notes) + ([sec.ssh.note] if sec.ssh.note else [])

    if args.json:
        out = {
            "host": asdict(info),
            "health": health,
            "cpu_percent": snap.cpu_percent,
            "load": snap.load,
            "memory": {"total": snap.mem_total, "used": snap.mem_used, "percent": snap.mem_percent},
            "swap": {"total": snap.swap_total, "used": snap.swap_used, "percent": snap.swap_percent},
            "pressure": {"cpu": snap.psi_cpu, "memory": snap.psi_mem, "io": snap.psi_io},
            "mounts": [asdict(m) for m in snap.mounts],
            "top_apps": [
                {"app": g.label, "kind": g.kind, "cpu": round(g.cpu, 2), "mem": g.mem, "procs": g.num_procs}
                for g in apps.groups[:10]
            ],
            "insights": [asdict(i) for i in insights],
        }
        if sec:
            out["listening_ports"] = [asdict(p) for p in sec.ports]
            out["failed_units"] = [asdict(u) for u in sec.failed]
            out["oom_kills"] = [asdict(k) for k in sec.ooms]
            out["ssh_failures_24h"] = sec.ssh.failures if sec.ssh.available else None
            out["notes"] = notes
        print(json.dumps(out, indent=2, default=str))
    else:
        icon = {"ok": "✓", "info": "•", "warn": "!", "crit": "✗"}
        print(f"{info.hostname} - {info.os_name} - kernel {info.kernel}")
        print(f"CPU {snap.cpu_percent:.0f}%  ·  RAM {snap.mem_percent:.0f}% of {human_bytes(snap.mem_total)}"
              f"  ·  swap {snap.swap_percent:.0f}%  ·  load {snap.load[0]:.2f}")
        for m in snap.mounts:
            print(f"Disk {m.mountpoint}: {m.percent:.0f}% used, {human_bytes(m.free)} free")
        print("\nTop apps:")
        for g in apps.groups[:5]:
            print(f"  {g.label[:30]:<30} {g.kind:<9} {g.cpu:5.1f}% {human_bytes(g.mem):>7}")
        print("\nInsights:")
        for i in sorted(insights, key=lambda i: -SEVERITY_RANK[i.severity]):
            print(f"  {icon.get(i.severity, '•')} {i.text}")
        for n in notes:
            print(f"  ⓘ {n}")
        print(f"\nOverall health: {health}")
    return {"GOOD": 0, "FAIR": 1, "POOR": 2}[health]


def cmd_events(args, cfg) -> int:
    store = _open_store(args)
    now = time.time()
    events = store.events(now - args.since, now, limit=args.limit)
    if not events:
        print("No events recorded in that period.")
    for e in reversed(events):
        print(f"{datetime.fromtimestamp(e.ts):%Y-%m-%d %H:%M:%S}  {e.severity:<4}  {e.title}"
              + (f"\n{'':25}{e.detail}" if e.detail else ""))
    store.close()
    return 0


SERVICE_TEMPLATE = """[Unit]
Description=lshm system health history recorder
After=default.target

[Service]
Type=simple
{env}ExecStart="{exe}" -m lshm record
Restart=on-failure
RestartSec=10
Nice=10

[Install]
WantedBy=default.target
"""


def cmd_install_service(args, cfg) -> int:
    if not IS_LINUX:
        print("systemd services are only available on Linux.", file=sys.stderr)
        return 1
    unit_dir = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "lshm-record.service"
    # Running from a clone (`python3 monitor.py`) rather than an install: `-m lshm` only
    # resolves if systemd is told where the package lives.
    pkg_root = Path(__file__).resolve().parent.parent
    env = "" if pkg_root.name in ("site-packages", "dist-packages") else f'Environment="PYTHONPATH={pkg_root}"\n'
    unit.write_text(SERVICE_TEMPLATE.format(exe=sys.executable, env=env), encoding="utf-8")
    print(f"Wrote {unit}")
    if args.no_enable:
        print("Enable it with: systemctl --user enable --now lshm-record.service")
        return 0
    for cmd in (["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", "lshm-record.service"]):
        ok, out = run_cmd(cmd, timeout=20)
        if not ok:
            print(f"`{' '.join(cmd)}` failed: {out}", file=sys.stderr)
            return 1
    print("Recorder enabled and started. History will now build up in the background.")
    print("Tip: to keep recording while you are logged out, run: loginctl enable-linger $USER")
    return 0


def cmd_perms(args, cfg) -> int:
    path = os.path.expanduser(args.path)
    try:
        st = os.stat(path)
    except OSError as exc:
        print(f"{path}: {exc.strerror}", file=sys.stderr)
        return 1
    mode = stat.S_IMODE(st.st_mode)
    rwx = stat.filemode(st.st_mode)
    try:
        import grp
        import pwd

        owner, group = pwd.getpwuid(st.st_uid).pw_name, grp.getgrgid(st.st_gid).gr_name
    except (ImportError, KeyError):
        owner, group = str(st.st_uid), str(st.st_gid)
    print(f"{path}\n  {rwx}  ({mode:04o})  owner {owner}  group {group}")
    print(f"  owner : {rwx[1:4]}\n  group : {rwx[4:7]}\n  others: {rwx[7:10]}")
    warnings = []
    is_dir = stat.S_ISDIR(st.st_mode)
    if is_dir and mode & stat.S_IWOTH:
        if mode & stat.S_ISVTX:
            print("  • world-writable with sticky bit: anyone can create files, only owners can delete them"
                  " (normal for shared dirs like /tmp)")
        else:
            warnings.append("world-writable directory without sticky bit: users can delete others' files")
    elif mode & stat.S_IWOTH:
        warnings.append("world-writable: any user can modify it")
    if mode & stat.S_ISUID:
        warnings.append("setuid: runs with the owner's privileges")
    if mode & stat.S_ISGID:
        warnings.append("setgid: new files inherit the directory's group" if is_dir
                        else "setgid: runs with the group's privileges")
    for w in warnings:
        print(f"  ! {w}")
    return 0


# ----------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="lshm", description="Linux System Health Monitor")
    p.add_argument("--version", action="version", version=f"lshm {__version__}")
    p.add_argument("--db", help="history database path (default: ~/.local/share/lshm/history.db)")
    p.add_argument("--config", help="config file (default: ~/.config/lshm/config.toml)")
    sub = p.add_subparsers(dest="command")

    t = sub.add_parser("tui", help="interactive dashboard (default)")
    t.add_argument("--no-record", action="store_true", help="don't write history while open")
    t.add_argument("--refresh", type=float, help="refresh interval in seconds")

    r = sub.add_parser("record", help="record history in the background (for systemd)")
    r.add_argument("--interval", type=float, help="seconds between samples (default 10)")

    rep = sub.add_parser("report", help="one-shot health report; exit code 0=GOOD 1=FAIR 2=POOR")
    rep.add_argument("--json", action="store_true", help="machine-readable output")
    rep.add_argument("--no-security", action="store_true", help="skip port/log/service checks")

    e = sub.add_parser("events", help="print the recorded event timeline")
    e.add_argument("--since", type=_parse_since, default=86400.0, help="e.g. 30m, 6h, 7d (default 24h)")
    e.add_argument("--limit", type=int, default=200)

    s = sub.add_parser("install-service", help="install & start the recorder as a systemd user service")
    s.add_argument("--no-enable", action="store_true", help="only write the unit file")

    pm = sub.add_parser("perms", help="explain a file's permissions and flag risky ones")
    pm.add_argument("path")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(Path(args.config) if args.config else None)
    command = args.command or "tui"
    if command == "tui" and not hasattr(args, "no_record"):
        args.no_record, args.refresh = False, None
    handler = {
        "tui": cmd_tui, "record": cmd_record, "report": cmd_report, "events": cmd_events,
        "install-service": cmd_install_service, "perms": cmd_perms,
    }[command]
    try:
        return handler(args, cfg)
    except KeyboardInterrupt:
        return 130
