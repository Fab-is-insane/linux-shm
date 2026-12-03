"""SQLite-backed history: system samples, per-app samples, events, port baseline."""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples (
    ts REAL PRIMARY KEY,
    cpu REAL, mem REAL, swap REAL, load1 REAL,
    disk_r REAL, disk_w REAL, net_rx REAL, net_tx REAL,
    psi_cpu REAL, psi_mem REAL, psi_io REAL, temp REAL
);
CREATE TABLE IF NOT EXISTS app_samples (
    ts REAL NOT NULL,
    app_key TEXT NOT NULL,
    label TEXT NOT NULL,
    cpu REAL, mem INTEGER, read_bps REAL, write_bps REAL, nprocs INTEGER
);
CREATE INDEX IF NOT EXISTS app_samples_ts ON app_samples(ts);
CREATE TABLE IF NOT EXISTS mount_samples (
    ts REAL NOT NULL, mount TEXT NOT NULL, used INTEGER, total INTEGER
);
CREATE INDEX IF NOT EXISTS mount_samples_ts ON mount_samples(ts);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    value REAL,
    dedupe TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS known_ports (
    key TEXT PRIMARY KEY,
    process TEXT, exposure TEXT,
    first_seen REAL, last_seen REAL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

SAMPLE_COLUMNS = ("cpu", "mem", "swap", "load1", "disk_r", "disk_w", "net_rx", "net_tx",
                  "psi_cpu", "psi_mem", "psi_io", "temp")


@dataclass
class Event:
    id: int
    ts: float
    kind: str
    severity: str
    title: str
    detail: str


@dataclass
class AppRow:
    app_key: str
    label: str
    cpu: float
    mem: int
    read_bps: float
    write_bps: float
    nprocs: int


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            if str(path) != ":memory:":
                self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    # ------------------------------------------------------------------ writes
    def add_sample(self, ts: float, values: dict[str, float | None]) -> None:
        cols = ",".join(("ts",) + SAMPLE_COLUMNS)
        qs = ",".join("?" * (len(SAMPLE_COLUMNS) + 1))
        with self._lock:
            self.conn.execute(
                f"INSERT OR REPLACE INTO samples ({cols}) VALUES ({qs})",
                (ts, *(values.get(c) for c in SAMPLE_COLUMNS)),
            )
            self.conn.commit()

    def add_app_samples(self, ts: float, rows: list[AppRow]) -> None:
        with self._lock:
            self.conn.executemany(
                "INSERT INTO app_samples VALUES (?,?,?,?,?,?,?,?)",
                [(ts, r.app_key, r.label, r.cpu, r.mem, r.read_bps, r.write_bps, r.nprocs) for r in rows],
            )
            self.conn.commit()

    def add_mount_samples(self, ts: float, mounts: list[tuple[str, int, int]]) -> None:
        with self._lock:
            self.conn.executemany("INSERT INTO mount_samples VALUES (?,?,?,?)",
                                  [(ts, m, u, t) for m, u, t in mounts])
            self.conn.commit()

    def add_event(self, ts: float, kind: str, severity: str, title: str, detail: str = "",
                  dedupe: str | None = None, value: float | None = None) -> bool:
        """Insert an event. With `dedupe`, an existing event is updated only if `value` grew.

        Returns True when a new event row was created.
        """
        with self._lock:
            if dedupe is not None:
                row = self.conn.execute("SELECT id, value FROM events WHERE dedupe=?", (dedupe,)).fetchone()
                if row is not None:
                    if value is not None and (row["value"] is None or value > row["value"]):
                        self.conn.execute(
                            "UPDATE events SET title=?, detail=?, severity=?, value=? WHERE id=?",
                            (title, detail, severity, value, row["id"]),
                        )
                        self.conn.commit()
                    return False
            self.conn.execute(
                "INSERT INTO events (ts, kind, severity, title, detail, value, dedupe) VALUES (?,?,?,?,?,?,?)",
                (ts, kind, severity, title, detail, value, dedupe),
            )
            self.conn.commit()
            return True

    def update_ports(self, ports, now: float | None = None, new_window: float = 86400.0) -> list:
        """Record listening ports; annotate each with first_seen/is_new. Returns newly-seen ports.

        The very first run establishes a baseline, so nothing is flagged as new then.
        """
        now = now or time.time()
        fresh = []
        with self._lock:
            baseline = self.get_meta("ports_baseline")
            if baseline is None:
                self.set_meta("ports_baseline", str(now))
                baseline_ts = now
            else:
                baseline_ts = float(baseline)
            for p in ports:
                row = self.conn.execute("SELECT first_seen FROM known_ports WHERE key=?", (p.key,)).fetchone()
                if row is None:
                    self.conn.execute(
                        "INSERT INTO known_ports VALUES (?,?,?,?,?)",
                        (p.key, p.process, p.exposure, now, now),
                    )
                    p.first_seen = now
                    if now > baseline_ts and not p.transient:
                        fresh.append(p)
                else:
                    p.first_seen = row["first_seen"]
                    self.conn.execute(
                        "UPDATE known_ports SET last_seen=?, process=? WHERE key=?",
                        (now, p.process, p.key),
                    )
                p.is_new = not p.transient and p.first_seen > baseline_ts and now - p.first_seen < new_window
            self.conn.commit()
        return fresh

    def annotate_ports(self, ports, now: float | None = None, new_window: float = 86400.0) -> None:
        """Read-only variant of update_ports (used when another process is the recorder)."""
        now = now or time.time()
        baseline = self.get_meta("ports_baseline")
        if baseline is None:
            return
        with self._lock:
            for p in ports:
                row = self.conn.execute("SELECT first_seen FROM known_ports WHERE key=?", (p.key,)).fetchone()
                p.first_seen = row["first_seen"] if row else None
                p.is_new = (bool(row) and not p.transient and row["first_seen"] > float(baseline)
                            and now - row["first_seen"] < new_window)

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (key, value))
            self.conn.commit()

    def prune(self, older_than: float) -> None:
        with self._lock:
            for table in ("samples", "app_samples", "mount_samples", "events"):
                self.conn.execute(f"DELETE FROM {table} WHERE ts < ?", (older_than,))
            self.conn.execute("DELETE FROM known_ports WHERE last_seen < ?", (older_than,))
            self.conn.commit()

    # ------------------------------------------------------------------ reads
    def bounds(self) -> tuple[float, float] | None:
        with self._lock:
            row = self.conn.execute("SELECT MIN(ts) a, MAX(ts) b FROM samples").fetchone()
        if row is None or row["a"] is None:
            return None
        return row["a"], row["b"]

    def series(self, start: float, end: float, buckets: int) -> list[dict]:
        """Samples between start and end averaged into `buckets` equal time slots.

        Empty slots (recorder not running) come back as None so gaps stay visible.
        """
        buckets = max(buckets, 1)
        width = (end - start) / buckets
        if width <= 0:
            return []
        avg_cols = ",".join(f"AVG({c}) AS {c}" for c in SAMPLE_COLUMNS)
        with self._lock:
            rows = self.conn.execute(
                f"""SELECT CAST((ts - ?) / ? AS INTEGER) AS b, {avg_cols}, MAX(cpu) AS cpu_max
                    FROM samples WHERE ts >= ? AND ts < ? GROUP BY b""",
                (start, width, start, end),
            ).fetchall()
        by_bucket = {r["b"]: dict(r) for r in rows}
        return [by_bucket.get(i) for i in range(buckets)]

    def apps_near(self, ts: float, window: float = 120.0, limit: int = 8) -> tuple[float | None, list[AppRow]]:
        """Return the app sample closest to ts (within window) as (sample_ts, rows)."""
        with self._lock:
            row = self.conn.execute(
                "SELECT ts FROM app_samples WHERE ts BETWEEN ? AND ? ORDER BY ABS(ts - ?) LIMIT 1",
                (ts - window, ts + window, ts),
            ).fetchone()
            if row is None:
                return None, []
            sts = row["ts"]
            rows = self.conn.execute(
                """SELECT app_key, label, cpu, mem, read_bps, write_bps, nprocs FROM app_samples
                   WHERE ts = ? ORDER BY cpu DESC, mem DESC LIMIT ?""",
                (sts, limit),
            ).fetchall()
        return sts, [AppRow(**dict(r)) for r in rows]

    def sample_near(self, ts: float, window: float = 120.0) -> dict | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ABS(ts - ?) LIMIT 1",
                (ts - window, ts + window, ts),
            ).fetchone()
        return dict(row) if row else None

    def events(self, start: float, end: float, limit: int = 500) -> list[Event]:
        with self._lock:
            rows = self.conn.execute(
                """SELECT id, ts, kind, severity, title, detail FROM events
                   WHERE ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT ?""",
                (start, end, limit),
            ).fetchall()
        return [Event(**dict(r)) for r in rows]

    def events_after(self, last_id: int, limit: int = 50) -> list[Event]:
        """Events added after the one with id `last_id`, oldest first (for notifications)."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT id, ts, kind, severity, title, detail FROM events WHERE id > ? ORDER BY id LIMIT ?",
                (last_id, limit),
            ).fetchall()
        return [Event(**dict(r)) for r in rows]

    def last_event_id(self) -> int:
        with self._lock:
            row = self.conn.execute("SELECT MAX(id) AS m FROM events").fetchone()
        return row["m"] or 0

    def app_history(self, app_key: str, start: float, end: float) -> list[tuple[float, float, int]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT ts, cpu, mem FROM app_samples WHERE app_key=? AND ts BETWEEN ? AND ? ORDER BY ts",
                (app_key, start, end),
            ).fetchall()
        return [(r["ts"], r["cpu"], r["mem"]) for r in rows]
