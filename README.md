# lshm — Linux System Health Monitor

A live terminal dashboard for Linux that answers the questions `top`/`htop`/`btop` leave to you:

- **"Which *app* is eating my machine?"** Usage is grouped by app, service, snap, flatpak and container, not 400 raw PIDs.
- **"What happened at 3am?"** A lightweight recorder keeps history you can scrub back through, with the top apps at every moment and a timeline of events.
- **"Is anything off security-wise?"** It shows new listening ports, ports exposed to the network, failed SSH logins, failed services and OOM kills.

```
 lshm 0.2.0  web01 Ubuntu 24.04.1 LTS · 6.8.0-49-generic · up 3d 4h  health FAIR  ● recording history
 1 Overview  2 Apps  3 Security  4 History
╭─ CPU ──────────────────────────────╮╭─ Memory ─────────────────────────────╮
│  34.2% █████████████▋·············· ││ RAM   9.8G/15.6G   63% ███████████··· │
│ ▂▂▃▅▇▆▅▃▂▂▃▃▂▁▁▂▃▅▆▇█▇▅▃▂▂▃▂▂▁▂▂▃▄ ││ Swap  0.2G/4.0G     5% ▌············ │
│ cores ▃▅█▂▁▁▇▃                      ││ ▅▅▅▅▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆▆ │
│ load 1.23 0.98 0.77  8 cpus 61°C    ││ available 5.8G  stall 0.0%           │
╰─────────────────────────────────────╯╰──────────────────────────────────────╯
╭─ Insights ──────────────────────────────────────╮╭─ Top apps ──────────────────────╮
│ ✗ Failed system unit: nginx.service             ││ APP           KIND      CPU  MEM │
│ ! New listening port 8080/tcp by python3 (all…) ││ firefox       app     21.0% 3.1G │
│ ! 214 failed SSH logins in 24h from 9 IP(s)     ││ postgresql    service  4.2% 410M │
│ • 3 port(s) reachable from the network: 22, 80… ││ docker 3f2a…  container 2.0% 1.2G│
╰─────────────────────────────────────────────────╯╰─────────────────────────────────╯
```

## What's different from htop / btop / glances

| | htop/btop | lshm |
|---|---|---|
| Grouping | per process (or tree) | **per app/service/container**, read from systemd cgroups: Firefox's 30 processes become one row, and its memory is counted without adding up shared libraries 30 times |
| History | none (live only) | **time travel**: scrub through hours or days of recorded CPU/mem/disk/net and see which apps were on top at that moment |
| Events | none | timeline of CPU/memory/disk-full spikes, OOM kills, failed services, new ports and SSH brute-force bursts |
| Security | none | listening ports with exposure (local vs network), **new-port detection** against a baseline, failed SSH logins by IP, successful logins |
| "Is it struggling?" | CPU % | also **pressure stall info (PSI)**: the kernel's measure of how long tasks actually waited on CPU, memory or I/O |
| Scripting | – | `lshm report --json`, with exit codes for cron/monitoring |

## Install

Requires Linux and Python 3.10+.

```bash
# recommended: isolated install that puts `lshm` on your PATH
pipx install git+https://github.com/Fab-is-insane/linux-shm.git

# or from a clone
git clone https://github.com/Fab-is-insane/linux-shm.git && cd linux-shm
pip install .            # or: pipx install .
```

Without installing, `pip install textual psutil && python3 monitor.py` also works.

## Usage

```bash
lshm                    # the dashboard (records history while open)
lshm install-service    # record history in the background (systemd user service)
lshm report             # one-shot health report; exit code 0=GOOD 1=FAIR 2=POOR
lshm report --json      # same, machine-readable
lshm events --since 6h  # print the event timeline
lshm perms ~/.ssh/id_ed25519   # explain permissions, flag risky ones (setuid, world-writable…)
```

Some data needs extra privileges: other users' sockets, and the system journal (SSH logs, kernel OOM messages). Run `sudo lshm`, or add yourself to the `adm` group (`sudo usermod -aG adm $USER`). Everything degrades gracefully and the UI tells you what's missing.

### Keys

| Where | Keys |
|---|---|
| everywhere | `1`–`4` switch tabs · `space` pause · `q` quit |
| Apps | `Enter` drill into an app's processes · `Esc` back · `g` toggle apps/raw processes · `c` `m` `i` `n` sort by CPU/memory/IO/name · `/` filter |
| Security | `r` re-scan now |
| History | `←` `→` move cursor (`shift` = ×10) · `+` `-` zoom (15m → 7d) · `[` `]` jump to previous/next event · `End` back to live · `Enter` on an event jumps to it |

### Background recording

The dashboard records history while it is open. To have history from when you weren't looking, run:

```bash
lshm install-service            # writes ~/.config/systemd/user/lshm-record.service and starts it
loginctl enable-linger $USER    # optional: keep recording while logged out
```

Only one process records at a time. If the service is running, the dashboard just reads from it. By default it keeps a sample every 10 s (top apps every 30 s) for 7 days, stored at `~/.local/share/lshm/history.db`. That's about 4–5 MB a day (around 30 MB for the default 7 days).

### Configuration

Copy [`config.example.toml`](config.example.toml) to `~/.config/lshm/config.toml` to change thresholds, refresh rate, history interval or retention.

## How it works

| Feature | Linux source |
|---|---|
| CPU, memory, swap, disk, network | `/proc/stat`, `/proc/meminfo`, `/proc/diskstats`, `/proc/net/dev` (via `psutil`) |
| Pressure stalls | `/proc/pressure/{cpu,memory,io}` (kernel ≥ 4.20) |
| App grouping | `/proc/<pid>/cgroup`: systemd names every cgroup after its unit, e.g. `app-gnome-firefox-4211.scope`, `nginx.service`, `snap.spotify.…scope`, `app-flatpak-org.gimp.GIMP-…scope`, `docker-<id>.scope`. Unrecognised processes (shells, non-systemd systems) are grouped by executable |
| App memory | Σ(RSS − shared) + max(shared): avoids counting the same shared libraries once per process |
| Listening ports | `/proc/net/{tcp,udp}{,6}` (via `psutil`); new ports are compared against a baseline stored in the history DB |
| SSH logins | `journalctl -t sshd -t sshd-session`, falling back to `/var/log/auth.log` / `/var/log/secure` |
| Failed units | `systemctl [--user] --failed` |
| OOM kills | `journalctl -k` (kernel OOM killer) and `journalctl -u systemd-oomd` |
| History | SQLite in WAL mode, so the recorder and the dashboard can use it at the same time |

### Project layout

```
lshm/
  collectors/system.py    whole-machine metrics + PSI
  collectors/apps.py      process -> app grouping (cgroup classifier)
  collectors/security.py  ports, SSH log parser, failed units, OOM parser
  store.py                SQLite history (samples, per-app samples, events, port baseline)
  recorder.py             turns snapshots into history rows + timeline events
  insights.py             plain-English findings + overall GOOD/FAIR/POOR
  tui/                    Textual app (app.py, render.py, app.tcss)
  cli.py                  `lshm` command
tests/                    unit tests with real-world log/cgroup samples + headless UI tests
```

## Development

```bash
pip install -e ".[dev]"
pytest
```

The parsers (cgroup names, sshd/journal/syslog lines, OOM messages, `systemctl` output) are pure functions with tests built from real-world samples. The UI is exercised headlessly with Textual's test pilot. CI runs everything on Ubuntu, including live smoke tests of the recorder and collectors.

## Roadmap ideas

- Per-app network usage (needs eBPF or `nethogs`-style packet accounting)
- Disk-full ETA and memory-leak detection (steady per-app RSS growth) from the recorded history
- Desktop notifications / webhook on critical events
- Optional actions (stop/restart a service, kill an app) behind a confirmation
