# CLAUDE.md

Guidance for Claude Code working in this repository. **Keep this file up to date**: when you change architecture, commands, conventions, or finish/add a pending task below, edit the relevant section in the same change.

## What this is

**lshm** (Linux System Health Monitor) is a Python terminal app for Linux: a live TUI dashboard (Textual) plus a small CLI. It started as a basic menu-driven script (`monitor.py`) and was rewritten as the `lshm` package (commit `93d6683`). It exists to do what `top`/`htop`/`btop` don't:

1. **App-level grouping**: processes are grouped into apps/services/snaps/flatpaks/containers using systemd cgroup names, with a memory estimate that doesn't count shared libraries N times.
2. **History + time travel**: a recorder writes samples to SQLite. The History tab lets you scrub back through hours or days, with the top apps at any moment and a timeline of events.
3. **Security/reliability signals**: listening ports with exposure (local vs network), detection of new ports against a baseline, failed SSH logins by IP, successful logins, failed systemd units, and OOM kills.
4. **PSI** (`/proc/pressure/*`) as the "is the machine actually struggling?" signal.

Version 0.2.0 needs Python ≥ 3.10 and runs on Linux only (the code imports and runs on Windows for development, but the cgroup, journal, systemd and PSI features need Linux). The repo is `github.com/Fab-is-insane/linux-shm` on branch `main`. The owner develops on Windows and clones onto a Linux machine to run it for real.

This is also a university course project (Bennett University, CSET213). See "Project report" below.

## Commands

```bash
pip install -e ".[dev]"        # textual, psutil, pytest, pytest-asyncio
pytest -q                      # all tests (Linux-only ones auto-skip elsewhere)
pytest tests/test_apps.py -q   # one file

lshm                    # TUI (same as `lshm tui`); records history while open
lshm tui --no-record --refresh 1
lshm record --interval 5        # headless recorder (what the systemd service runs)
lshm report [--json] [--no-security]   # exit code 0=GOOD 1=FAIR 2=POOR
lshm events --since 6h
lshm install-service [--no-enable]     # writes ~/.config/systemd/user/lshm-record.service
lshm perms <path>
lshm --db /tmp/h.db ...         # global: alternative DB; --config <file> for config
python3 monitor.py              # backwards-compatible launcher (no install needed)
```

The default paths follow XDG: the DB is `~/.local/share/lshm/history.db` (plus `-wal`, `-shm` and `.lock` files next to it) and the config is `~/.config/lshm/config.toml` (see `config.example.toml`: `[thresholds]`, `[ui] refresh`, `[history] interval/retention_days`, `[security] interval`).

Some data needs privileges: the system journal (SSH, kernel OOM) and other users' sockets. Run `sudo lshm` or join the `adm` group. Everything degrades gracefully and the UI explains what's missing.

## Layout

```
lshm/
  cli.py                  argparse entry point (`lshm` script -> lshm.cli:main); each subcommand is cmd_<name>
  config.py               Config/Thresholds dataclasses, TOML loading (tomllib, falls back to tomli)
  util.py                 run_cmd (never raises), human_bytes/duration, classify(value,warn,crit), XDG paths, IS_LINUX
  collectors/system.py    SystemCollector -> SystemSnapshot (CPU, mem, swap, disks, net, PSI, temp), system_info()
  collectors/apps.py      AppsCollector -> AppsSnapshot (AppGroup/ProcInfo); classify_cgroup(); group_memory()
  collectors/security.py  listening_ports, parse_ssh_log/ssh_activity, failed_units, parse_oom_log/oom_kills, collect_security()
  store.py                Store: SQLite schema + reads/writes (samples, app_samples, mount_samples, events, known_ports, meta)
  recorder.py             Recorder (snapshots -> rows + events), RecorderLock, run_headless (the `lshm record` loop)
  insights.py             resource_insights/security_insights -> Insight list; overall() -> GOOD/FAIR/POOR
  tui/app.py              LshmApp (Textual) with tabs Overview/Apps/Security/History; panels, AppsView, SecurityView, HistoryChart
  tui/render.py           Rich Text helpers: bar, sparkline, heat_row, block_chart, time_axis, level_text
  tui/app.tcss            Textual CSS (shipped as package data)
monitor.py                legacy launcher; adds repo to sys.path and calls lshm.cli.main
tests/                    test_apps, test_security, test_store_recorder (pure/unit), test_tui (headless pilot), test_linux_live (Linux only)
.github/workflows/ci.yml  Ubuntu, Python 3.10 + 3.12, fail-fast off; pytest + smoke tests of `report` and `record`
```

## Architecture and data flow

- **Collectors are stateful** because rates need two samples. `SystemCollector` diffs `cpu_times` itself, and `AppsCollector` diffs per-process `cpu_times` and `io_counters` keyed by `(pid, create_time)`. The first `collect()` after construction primes the counters. Callers call `appcol.collect()` once, wait about 1 s, then collect for real (`cmd_report` and `run_headless` both do this).
- **The TUI** (`LshmApp.on_mount`):
  - `set_interval(cfg.refresh, tick)` runs `_collect` in a thread worker. That worker calls apps then system collection, `recorder.on_system`, and `call_from_thread(_apply)`.
  - `set_interval(cfg.security_interval, action_refresh_security)` runs `collect_security()` in another worker, then `recorder.on_security` (or `store.annotate_ports` when not recording).
  - A 10 s timer refreshes the History tab when it's visible.
- **Recording**: only one process writes history at a time, enforced by `RecorderLock`, an `fcntl.flock` on `<db>.lock` (a no-op on non-POSIX). The TUI tries to take the lock. If `lshm record` (the systemd service) already holds it, the TUI only reads. The status bar shows which mode is active.
- **Recorder**:
  - Writes a `samples` row each `history_interval` (default 10 s), and `app_samples` (the union of the top 6 by CPU and top 6 by memory) plus `mount_samples` every 30 s.
  - Prunes data older than `retention_days` hourly.
  - Threshold events use **hysteresis** (`_edge`): they fire once on entering crit (or warn/crit for disk) and re-arm only after the value returns to ok.
  - Security events are deduplicated with a `dedupe` key. SSH failures become one event per IP per hour, with the count updated in place via `value`.
- **Store**: SQLite in WAL mode (the recorder and TUI share the DB), `check_same_thread=False` with an `RLock` around every access. `series(start, end, buckets)` averages samples into time buckets and returns `None` for empty buckets, so gaps stay visible. The first `update_ports` call stores a `ports_baseline` in `meta`, so nothing is "new" on the first run. Ephemeral UDP ports (`transient`, from `ip_local_port_range`) are never flagged as new.
- **App grouping** (`classify_cgroup`):
  - Containers are checked first (`docker-<id>.scope`, libpod/podman, cri-containerd/crio = k8s, lxc, `machine-*.scope` = vm).
  - Then the path components are walked from the leaf. A component can be `snap.<name>.*`, `app-[<launcher>-]<AppID>-<random>.scope`, or `app-flatpak-<id>-*.scope`. Reverse-DNS IDs are shortened to their last part and `\x2d` escapes are decoded. Other cases: `*.service` → service, `init.scope` → system, `user@*.service` → "systemd --user".
  - Generic scopes (`session-*`, `vte-spawn-*`, `tmux-spawn-*`, `run-*`) return `None`. Those processes are grouped by executable name (kind `process`). Kernel threads (pid 2 or children of pid 2 with no cmdline) are grouped as `kernel`.
  - App memory = Σ(RSS − shared) + max(shared).

## Gotchas / decisions not to undo

- **Don't use `psutil.cpu_percent(None)` or `Process.cpu_percent()`.** Their baseline is stored per thread, and collection runs on Textual worker threads, so CPU would read 0 or be wrong. Diff `cpu_times` instead, as the collectors already do.
- **Workers use a busy flag (`self._busy[...]`), not `exclusive=True`.** Collectors aren't thread-safe, and cancelling a running worker would let two runs overlap. A tick is skipped while the previous one is still running.
- In `_collect`, apps are collected **before** system stats, so the first CPU sample covers a real interval.
- The TUI panels (`Panel.build(data, width)`) render at the current width. `TopAppsPanel` drops the KIND column below 44 columns, and the AppsView sparkline width is derived from the panel width. Check new layouts at 80 and 120+ columns.
- `run_cmd` returns `(ok, output)` and never raises. Keep collectors exception-safe: a broken check must not kill the TUI or the recorder (`run_headless` catches and logs security-check errors).
- Parsers (cgroup paths, sshd lines in syslog and ISO formats, `systemctl --failed`, OOM lines) are **pure functions with tests built from real-world samples**. When you fix a parser, add the input that broke it as a test case.
- The supported minimum is Python 3.10 (`pyproject.toml`, README, CI matrix). Python 3.9 was dropped after its CI job failed to install. Keep those three places in sync if this changes.

## Testing

- `test_tui.py` uses Textual's `app.run_test(size=(140, 45))` pilot with a seeded temp DB (2 h of synthetic samples and events). `asyncio_mode = "auto"` is set in `pyproject.toml`, so async tests need no decorator.
- `test_linux_live.py` runs the real collectors against the live kernel. It's skipped off Linux, so **run the full suite on Linux** before claiming something works there.
- On Windows the expected result is 51 passed, 3 skipped. On Linux all of them should pass.
- CI also smoke-tests `lshm report` (exit code ≤ 2, valid JSON) and checks that `lshm record` writes at least 3 samples in 25 s.

## Conventions

- **Commits and PRs: do NOT add `Co-Authored-By: Claude…` or "Generated with Claude Code" lines.** The owner explicitly does not want Claude attribution.
- Only commit or push when the owner asks. Commit messages should be a short imperative subject plus an optional body.
- The style is `from __future__ import annotations`, dataclasses for snapshots, type hints, and lines up to about 110 characters. Keep modules dependency-light (only `textual` and `psutil` at runtime).
- Update `README.md` when user-visible behaviour, commands or keys change. The README's keys table and "How it works" table are its main reference.

## Project report (course deliverable)

Both report `.docx` files are **gitignored on purpose**. They exist only on the owner's Windows PC, so a fresh clone (e.g. on Linux) won't have them. Don't un-ignore or commit them.

- `CSET213_Project Report Structure and Formatting Guidelines.docx` is the university's template and guidelines: Times New Roman, 16/14/12 pt headings and body, 1.5 line spacing, justified text, 2.5 cm margins, and 10 chapters in a fixed order.
- `lshm Project Report.docx` is the generated report (31 pages): title page, acknowledgement, abstract and TOC, then chapters 1–8, References, and the Appendix.
- It was generated on the owner's Windows PC by a `docx` (npm) script that is **not in this repo**. To change it here, edit the .docx directly (unzip, edit `word/document.xml`, re-zip) or ask the owner. The TOC page numbers are typed in, not a Word field, so re-check them after edits that change pagination.
- Placeholders the owner still has to fill: `<Course Name>`, `<Team Member 1-3>`, `<Faculty Name(s)>` / `<Faculty Name>`, `<Student Name N>` / `<Enrolment No.>`.
- The screenshots in the report were taken on Windows, and the History screenshot uses generated demo data (the captions say so). Retaking them on Linux would show cgroup app grouping properly.

## Pending work / status (update as things change)

- [ ] **CI has never passed yet.** The first run failed while setting up Python 3.9. The fix is in the working tree but not yet committed or pushed: CI matrix 3.10/3.12 with `fail-fast: false`, `requires-python >=3.10`, and the README updated. Once CI is green on Ubuntu, update report Section 5.2 ("Compatibility Checks") and the objectives table in Section 7.3 (they currently say "run pending").
- [ ] Two uncommitted TUI fixes in `lshm/tui/app.py`: the top-apps panel adapts to width, and the AppsView history sparkline width is derived from the panel. Commit them together with the CI fix.
- [ ] Verify on a real Linux desktop: app grouping of browsers, snaps, flatpaks and containers; PSI; SSH/OOM parsing with and without `adm`; `install-service`.
- Roadmap ideas from the README: per-app network usage (eBPF/nethogs-style), disk-full ETA and memory-leak detection from history, desktop/webhook notifications, and confirmed actions (restart a service, kill an app).
