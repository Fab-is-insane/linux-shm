# CLAUDE.md

Guidance for Claude Code working in this repository. **Keep this file up to date**: when you change architecture, commands, conventions, or finish/add a pending task below, edit the relevant section in the same change.

## What this is

**lshm** (Linux System Health Monitor) is a Python app for Linux with three front ends on one core: a GTK 4 + libadwaita desktop app called **LSHM** (`lshm-gui`), a live TUI dashboard (Textual, `lshm`) and a small CLI. It started as a basic menu-driven script (`monitor.py`) and was rewritten as the `lshm` package (commit `93d6683`). It exists to do what `top`/`htop`/`btop` don't:

1. **App-level grouping**: processes are grouped into apps/services/snaps/flatpaks/containers using systemd cgroup names, with a memory estimate that doesn't count shared libraries N times.
2. **History + time travel**: a recorder writes samples to SQLite. The History tab lets you scrub back through hours or days, with the top apps at any moment and a timeline of events.
3. **Security/reliability signals**: listening ports with exposure (local vs network), detection of new ports against a baseline, failed SSH logins by IP, successful logins, failed systemd units, and OOM kills.
4. **PSI** (`/proc/pressure/*`) as the "is the machine actually struggling?" signal.
5. **Targeted fixes** (`lshm/actions/`): when a real problem is detected, the desktop app's Fix button offers a fix the user reviews and opts into, with undo where the kernel allows. Nothing runs as root.

Version 0.2.0 needs Python ≥ 3.10 and runs on Linux only (the desktop app: Debian 13 / Ubuntu 24.04+, libadwaita ≥ 1.5; only Debian and Ubuntu are supported) (the code imports and runs on Windows for development, but the cgroup, journal, systemd and PSI features need Linux). The repo is `github.com/Fab-is-insane/linux-shm` on branch `main`. The owner develops on Windows and clones onto a Linux machine to run it for real.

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

# Desktop app (Linux): needs apt's PyGObject, so the venv must see system packages
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-venv
python3 -m venv --system-site-packages .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/lshm-gui                      # or: python3 -m lshm.gui  [--db PATH] [--no-record]
.venv/bin/lshm-gui --install-desktop    # .desktop file + icon in ~/.local/share (app id io.github.fab_is_insane.LSHM)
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
  views.py                UI-independent view-models shared by TUI and GUI: apps_view/procs_view (filter+sort),
                          group/proc_sort_value, port_summary, moment_lines, SPANS, rate/ago
  actions/__init__.py     Fix framework: Proposal, Outcome, FixEngine (update/apply/undo, logs "action" events),
                          protected apps, user_unit(); manual close_app/can_close
  actions/fixes.py        The catalogue: CpuPriority, MemoryCap, IoPriority, PowerProfile, DiskCleanup, RestartFailedUnit
  gui/app.py              LshmApplication (Adw.Application: timers, worker threads, recorder, notifications,
                          background mode) and MainWindow (sidebar + header "LSHM - Linux System Health Monitor")
  gui/pages.py            OverviewPage, AppsPage (Table = persistent ListBox rows), SecurityPage, HistoryPage
  gui/charts.py           Cairo drawing: LineGraph, UsageBar, CoreBars, HistoryChart (drag/scroll/keys)
  gui/fixes.py            FixDialog (opt-in fixes, root-only advice with copy button, undo list)
  gui/desktop.py          APP_ID, .desktop/icon install; gui/settings.py (~/.config/lshm/gui.json); style.css; data/*.svg
  tui/app.py              LshmApp (Textual) with tabs Overview/Apps/Security/History; panels, AppsView, SecurityView, HistoryChart
  tui/render.py           Rich Text helpers: bar, sparkline, heat_row, block_chart, time_axis, level_text
  tui/app.tcss            Textual CSS (shipped as package data)
monitor.py                legacy launcher; adds repo to sys.path and calls lshm.cli.main
tests/                    test_apps, test_security, test_store_recorder, test_views (pure/unit), test_tui (headless pilot),
                          test_actions + test_linux_live (Linux only)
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
- **The desktop app** mirrors the TUI's data flow: `LshmApplication` owns the collectors, recorder/lock and `FixEngine` (so recording continues with the window hidden). `GLib.timeout_add` ticks start `threading.Thread` workers with the same busy flags; results come back via `GLib.idle_add` and go to `MainWindow.on_data()/on_security()`. New events (`store.events_after(id)`) of kind port/oom/disk/service/resource at warn/crit become `Gio.Notification`s. With "Keep Recording When Closed", closing hides the window and `hold()`s the app.
- **Fixes**: `FixEngine.update(snap, apps, sec)` runs every detector each tick; conditions must hold for a while (`held(key, cond)`, e.g. CPU ≥ 50% of the machine for 120 s). Proposals are skipped once applied, and for 10 min after an undo. Apply/undo run in a worker thread (`app.apply_fixes/undo_fix`), and each is logged as an `action` event. Whole-app throttling uses the app's systemd *user* scope (`systemctl --user set-property --runtime <scope> CPUWeight=…/MemoryHigh=…`); cpu and memory controllers are delegated to `user@.service` on Debian/Ubuntu. Problems that need root come back as advice (`Proposal.root_command`) and are never executed.
- **Store**: SQLite in WAL mode (the recorder and TUI share the DB), `check_same_thread=False` with an `RLock` around every access. `series(start, end, buckets)` averages samples into time buckets and returns `None` for empty buckets, so gaps stay visible. The first `update_ports` call stores a `ports_baseline` in `meta`, so nothing is "new" on the first run. Ephemeral UDP ports (`transient`, from `ip_local_port_range`) are never flagged as new.
- **App grouping** (`classify_cgroup`):
  - Containers are checked first (`docker-<id>.scope`, libpod/podman, cri-containerd/crio = k8s, lxc, `machine-*.scope` = vm).
  - Then the path components are walked from the leaf. A component can be `snap.<name>.*`, `app-[<launcher>-]<AppID>-<random>.scope`, or `app-flatpak-<id>-*.scope`. Reverse-DNS IDs are shortened to their last part and `\x2d` escapes are decoded. Other cases: `*.service` → service, `init.scope` → system, `user@*.service` → "systemd --user".
  - Generic scopes (`session-*`, `vte-spawn-*`, `tmux-spawn-*`, `run-*`) return `None`. Those processes are grouped by executable name (kind `process`). Kernel threads (pid 2 or children of pid 2 with no cmdline) are grouped as `kernel`.
  - App memory = Σ(RSS − shared) + max(shared).

## Gotchas / decisions not to undo

- **Don't use `psutil.cpu_percent(None)` or `Process.cpu_percent()`.** Their baseline is stored per thread, and collection runs on Textual worker threads, so CPU would read 0 or be wrong. Diff `cpu_times` instead, as the collectors already do.
- **Workers use a busy flag (`self._busy[...]`), not `exclusive=True`.** Collectors aren't thread-safe, and cancelling a running worker would let two runs overlap. A tick is skipped while the previous one is still running.
- In `_collect`, apps are collected **before** system stats, so the first CPU sample covers a real interval. The very first pass (TUI and GUI) only primes the counters and is discarded: it spans a few milliseconds, reads as ~99% CPU with every app at 0%, and used to be recorded as a false "CPU critical" event.
- The TUI panels (`Panel.build(data, width)`) render at the current width. `TopAppsPanel` drops the KIND column below 44 columns, and the AppsView sparkline width is derived from the panel width. Check new layouts at 80 and 120+ columns.
- `run_cmd` returns `(ok, output)` and never raises. Keep collectors exception-safe: a broken check must not kill the TUI or the recorder (`run_headless` catches and logs security-check errors).
- Parsers (cgroup paths, sshd lines in syslog and ISO formats, `systemctl --failed`, OOM lines) are **pure functions with tests built from real-world samples**. When you fix a parser, add the input that broke it as a test case.
- The supported minimum is Python 3.10 (`pyproject.toml`, README, CI matrix). Python 3.9 was dropped after its CI job failed to install. Keep those three places in sync if this changes.

- **Undoing `CPUWeight` must write the weight before clearing it.** `set-property CPUWeight=` alone only clears systemd's setting and leaves the kernel's `cpu.weight` at 20 (found on systemd 257). `CpuPriority.undo` writes the old value (or 100), then clears; `test_cpu_weight_apply_undo_on_throwaway_scope` checks the real cgroup file.
- `renice` can't be undone without root (an unprivileged user can't lower niceness), so the no-scope CPU fix is marked not undoable. `ionice` back to the old class works unprivileged.
- **Fixes never touch** kernel/system groups, `PROTECTED_NAMES` (gnome-shell, Xwayland, systemd, dbus, pipewire…), other users' processes, or LSHM's own process and its ancestors (the terminal it runs in). Closing an app is a manual action only (SIGTERM, then Force Quit after a second confirmation), never a one-click fix.
- **Keep `gi` out of tests and out of modules the TUI/CLI import.** Only `lshm/gui/` imports GTK; CI and the Windows dev setup have no PyGObject. `lshm/actions` must stay importable on Windows (`pwd` is imported lazily).
- GUI layout: every label that can grow must ellipsize or wrap, or the window's minimum width explodes (the sidebar collapses below 900sp; the app must fit 1024 px wide with the sidebar). The Apps tables use fixed-width columns (`APP_COLS`/`PROC_COLS`).

## Testing

- `test_tui.py` uses Textual's `app.run_test(size=(140, 45))` pilot with a seeded temp DB (2 h of synthetic samples and events). `asyncio_mode = "auto"` is set in `pyproject.toml`, so async tests need no decorator.
- `test_linux_live.py` runs the real collectors against the live kernel. It's skipped off Linux, so **run the full suite on Linux** before claiming something works there.
- On Linux all 81 tests should pass (`test_actions` also applies and undoes a fix on a throwaway `systemd-run --user --scope`, skipped without a user session). On Windows the Linux-only tests (`test_linux_live`, `test_actions`) are skipped.
- The desktop app has no automated tests (by decision: it's checked by hand on Debian 13 / Ubuntu 24.04). It can be driven headlessly with `gtk4-broadwayd :7` and `GDK_BACKEND=broadway BROADWAY_DISPLAY=:7`, rendering `Gtk.WidgetPaintable` snapshots to PNG; pass `unique=False` and a different `app_id` to `LshmApplication`, and stub `send_notification` so nothing reaches the real desktop.
- CI also smoke-tests `lshm report` (exit code ≤ 2, valid JSON) and checks that `lshm record` writes at least 3 samples in 25 s.

## Conventions

- **Commits and PRs: do NOT add `Co-Authored-By: Claude…` or "Generated with Claude Code" lines.** The owner explicitly does not want Claude attribution.
- Only commit or push when the owner asks. Commit messages should be a short imperative subject plus an optional body.
- The style is `from __future__ import annotations`, dataclasses for snapshots, type hints, and lines up to about 110 characters. Keep modules dependency-light: only `textual` and `psutil` are pip dependencies. The desktop app uses PyGObject, GTK 4 and libadwaita from apt (never a pip dependency).
- Update `README.md` when user-visible behaviour, commands or keys change. The README's keys table and "How it works" table are its main reference.

## Project report (course deliverable)

The template and the report are **gitignored on purpose** (`.gitignore`), and the generator lives in `report/`, which is excluded locally through `.git/info/exclude`. None of it is in the repo: it exists only on the owner's Linux machine. Don't un-ignore or commit any of it.

- `CSET213_Project Report Structure and Formatting Guidelines.docx` (repo root) is the university's template. Follow it strictly: A4, 2.5 cm margins, Times New Roman; "CHAPTER n" + title 16 pt bold centred, sections `n.m.` 14 pt bold, subsections `n.m.k.` 12 pt bold; body 12 pt justified at 1.5 spacing; figure and table numbers + captions centred, 11 pt bold (table captions above, figure captions below); page numbers centred in the footer starting at Chapter 1; references alphabetical, numbered, single-spaced with a 10 mm hanging indent; acknowledgement and abstract at most 250 words; TOC lists the 10 chapters with page numbers; each chapter starts on a new page.
- `lshm Project Report.docx` (repo root, 33 pages) is **generated, never edited by hand**: change `report/build.js` and rebuild with `report/build.sh` (needs `.venv`, node, LibreOffice and poppler). The build runs `report/facts.py` (test counts per file, module sizes and library versions, read from the code), builds the .docx with the `docx` npm package, renders it to PDF and fills the TOC page numbers from where each chapter actually starts (two passes). Code snippets are read from the source files (`pyDef`), and figures are referenced by key (`fig("overview")`): the build fails if a figure's number doesn't match `ORDER`.
- Screenshots: `report/shots.py` (run with `gtk4-broadwayd :7` running) starts a demo app `app-demo-cpuhog.scope` (three `yes` processes), runs the desktop app headlessly until it proposes the CPU fix (about 2 min), applies it and saves every page to `report/figures/`. `report/make_figures.py` (needs cairosvg) draws the architecture, wireframe and fix-lifecycle diagrams and the TUI screenshots from that run's history.
- When the app changes, update the report in the same change: the affected chapter text in `build.js`, the screenshots if the UI changed, then `report/build.sh`.
- `LSHM Study Guide.pdf` (repo root, gitignored, 8 pages) is the owner's own compact study/demo/viva guide, not a deliverable. Source: `report/guide.html` (uses `report/figures/`). Rebuild with WeasyPrint: `python -c "import weasyprint; weasyprint.HTML('report/guide.html').write_pdf('LSHM Study Guide.pdf')"` (headless Brave hangs here). Keep it bullets and tables, no long paragraphs; update it when features change.
- `LSHM Presentation.pptx` (repo root, gitignored, 8 slides with speaker notes) is the presentation for the teacher, built from the report's content and screenshots. It uses a dark theme in the app's own colours. It was generated on the owner's Windows PC with a `pptxgenjs` script that is not in the repo, so edit the .pptx directly in PowerPoint if it needs changes.
- Solo project: author, enrolment number, supervisor and course (Linux and Shell Programming, CSET213) are set in `D` at the top of `build.js`. No placeholders remain.

## Pending work / status (update as things change)

- [x] CI is green on Ubuntu with Python 3.10 and 3.12 (runs for `4da6d42` and `c131a2e`).
- [x] Verified on Debian 13 (GNOME, systemd 257, kernel 6.12): full test suite, `report`, `record`, lock, `events`, `perms`, `install-service` unit (`systemd-analyze verify`), app grouping, PSI, SSH/OOM without `adm` (now reported as "not available" instead of 0).
- [ ] Not yet verified: SSH/OOM parsing *with* `adm` or sudo; snaps, flatpaks and containers; the desktop app on Ubuntu 24.04, and on a real GNOME session (launcher entry, notifications, background mode). It was tested headlessly via Broadway only.
- [x] Project report regenerated from the template for the desktop app, with screenshots from a real run on Debian 13; all details filled in.
- Roadmap ideas from the README: per-app network usage (eBPF/nethogs-style), disk-full ETA and memory-leak detection from history, webhook notifications.
