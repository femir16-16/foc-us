"""
Foc&US Session Tracker
Records each study session in a local SQLite file: one posture/gaze state per
second (derived data only, never images) plus a summary per session.
Every method takes an optional `now` so the logic can be tested with a fake clock.
"""
import csv
from contextlib import contextmanager
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from core.alarm import AlarmController

MIN_DISTRACTION = 3.0   # seconds off screen before an episode counts (FR-06)
RETURN_GRACE = 1.0      # seconds back on screen that end an episode
MAX_ABSENCE = 3.0       # a longer time with no one in view ends the focus streak (FR-09)
SAMPLE_BATCH = 30       # per-second rows written to disk at a time

POSTURE_WEIGHT = {"good": 1.0, "warning": 0.5, "bad": 0.0}
GAZE_WEIGHT = {"focused": 1.0, "distracted": 0.5, "away": 0.0}
POSTURE_STATES = (*POSTURE_WEIGHT, "no_detection")
GAZE_STATES = (*GAZE_WEIGHT, "no_detection")

# Database structure (report Section 8). Version 1 made the changes N1-N4: a recovered
# column, no stored alert headline, declared foreign keys and CHECK constraints.
SCHEMA_VERSION = 1          # kept in PRAGMA user_version; files made earlier have 0
RECOVERED_MARK = " (recovered)"
NO_DATA = "No data"         # label of a session in which nobody was detected
RECOVERED_COLUMN = "recovered INTEGER NOT NULL DEFAULT 0 CHECK (recovered IN (0, 1))"


def _allowed(column: str, values) -> str:
    return f"CHECK ({column} IN ({', '.join(repr(v) for v in values)}))"


CREATE_SESSIONS = f"""
    CREATE TABLE sessions (
        id                    INTEGER PRIMARY KEY AUTOINCREMENT,
        start_time            REAL NOT NULL,
        end_time              REAL,
        duration_seconds      REAL,
        good_posture_pct      REAL,
        bad_posture_pct       REAL,
        focus_pct             REAL,
        distraction_events    INTEGER,
        posture_score         REAL,
        attention_score       REAL,
        overall_score         REAL,
        longest_focus_seconds REAL,
        paused_seconds        REAL,
        label                 TEXT,
        {RECOVERED_COLUMN}
    )"""
CREATE_SAMPLES = f"""
    CREATE TABLE samples (
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        second     INTEGER NOT NULL,
        posture    TEXT NOT NULL {_allowed("posture", POSTURE_STATES)},
        gaze       TEXT NOT NULL {_allowed("gaze", GAZE_STATES)},
        PRIMARY KEY (session_id, second)
    )"""
CREATE_ALERTS = f"""
    CREATE TABLE alerts (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        ts         REAL NOT NULL,
        kind       TEXT NOT NULL {_allowed("kind", AlarmController.KINDS)}
    )"""

STORED_FIELDS = [
    "Session start and end time",
    "Active study time and paused time",
    "One posture state per second (good / warning / bad / not detected)",
    "One gaze state per second (focused / drifting / away / not detected)",
    "Distraction count, longest focus streak, scores and score label",
    "Whether a session was recovered after a crash",
    "Alert times and alert type",
]


def score_label(score: float) -> str:
    if score >= 75:
        return "Good"
    if score >= 50:
        return "Fair"
    return "Needs attention"


def session_label(row: dict) -> str:
    """Label of a stored session as shown to the student."""
    return (row["label"] or "") + (RECOVERED_MARK if row["recovered"] else "")


def has_score(row: dict) -> bool:
    """False for a stored session in which nobody was detected: its values of 0 are not
    measurements, so they are shown as "—" and left out of the average and the trend."""
    return row["label"] != NO_DATA


@dataclass
class SessionSummary:
    session_id: int
    start_time: float
    duration_seconds: float
    paused_seconds: float
    longest_focus_seconds: float
    distraction_events: int
    good_posture_pct: float
    focus_pct: float
    posture_score: float
    attention_score: float
    overall_score: float
    label: str
    timeline: List[str] = field(default_factory=list)   # posture state per second


class FocusTracker:
    """Distraction events (FR-06) and the longest focus streak (FR-09), from the gaze state at
    time t in active seconds. With no one in view (gaze "no_detection", or no camera images at
    all) for more than MAX_ABSENCE seconds the streak ends, but this is not a distraction."""

    def __init__(self):
        self.events = 0
        self._ended = 0.0                       # longest streak that is already over
        self._streak_start = 0.0
        self._last_seen = 0.0                   # last time someone was in view
        self._ep_start: Optional[float] = None  # episode with the gaze off the screen
        self._ep_counted = False
        self._return_since: Optional[float] = None

    @property
    def longest(self) -> float:
        if self._ep_counted:
            return self._ended
        return max(self._ended, self._last_seen - self._streak_start)

    def update(self, gaze: str, t: float):
        if gaze == "no_detection":
            return
        if t - self._last_seen > MAX_ABSENCE:
            self._return_since = None
            if not self._ep_counted:            # a counted episode goes on until the gaze is back
                self._ended, self._streak_start, self._ep_start = self.longest, t, None
        self._last_seen = t
        if gaze == "away":
            self._return_since = None
            if self._ep_start is None:
                self._ep_start = t
            if not self._ep_counted and t - self._ep_start >= MIN_DISTRACTION:
                self._ended = max(self._ended, self._ep_start - self._streak_start)
                self._ep_counted = True
                self.events += 1
        elif self._ep_start is not None:
            if self._return_since is None:
                self._return_since = t
            if t - self._return_since >= RETURN_GRACE:
                if self._ep_counted:
                    self._streak_start = self._return_since
                self._ep_start, self._ep_counted, self._return_since = None, False, None


class SessionTracker:
    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            data_dir = Path(__file__).parent.parent / "data"
            data_dir.mkdir(exist_ok=True)
            db_path = str(data_dir / "sessions.db")
        self.db_path = db_path
        self._init_db()
        self.session_id: Optional[int] = None
        self.is_active = False
        self.is_paused = False

    # ── Database ────────────────────────────────────────────────────────────

    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA foreign_keys = ON")    # SQLite needs this for every connection
        return conn

    @contextmanager
    def _db(self):
        conn = self._connect()
        try:
            with conn:          # commits on success, rolls back on error
                yield conn
        finally:
            conn.close()        # an open handle would keep the file locked on Windows

    def _init_db(self):
        """Create the tables, or bring a file from an earlier version to SCHEMA_VERSION.
        Everything runs in one transaction: if a step fails, the file stays as it was."""
        version = lambda: conn.execute("PRAGMA user_version").fetchone()[0]
        stored = set()
        with self._db() as conn:
            if version() >= SCHEMA_VERSION:
                return
            conn.execute("BEGIN IMMEDIATE")
            if version() >= SCHEMA_VERSION:     # another window upgraded it meanwhile
                return
            stored = {r[0] for r in conn.execute("SELECT name FROM sqlite_master "
                                                 "WHERE type='table'")}
            if "sessions" in stored:
                self._upgrade_sessions(conn)
            else:
                conn.execute(CREATE_SESSIONS)
            for table, create, columns in (
                    ("samples", CREATE_SAMPLES, "session_id, second, posture, gaze"),
                    ("alerts", CREATE_ALERTS, "id, session_id, ts, kind")):
                if table in stored:
                    conn.execute(f"ALTER TABLE {table} RENAME TO old_{table}")
                conn.execute(create)
                if table in stored:
                    # rows whose session was already deleted are not kept (BR-06)
                    conn.execute(f"INSERT INTO {table} ({columns}) SELECT {columns} "
                                 f"FROM old_{table} WHERE session_id IN (SELECT id FROM sessions)")
                    conn.execute(f"DROP TABLE old_{table}")
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        if stored:
            self._vacuum()      # the old copies are not left in free pages (NFR-08)

    @staticmethod
    def _upgrade_sessions(conn):
        existing = {row[1] for row in conn.execute("PRAGMA table_info(sessions)")}
        for column in ("longest_focus_seconds REAL", "paused_seconds REAL", "label TEXT",
                       RECOVERED_COLUMN):
            if column.split()[0] not in existing:
                conn.execute(f"ALTER TABLE sessions ADD COLUMN {column}")
        conn.execute("UPDATE sessions SET recovered=1, label=substr(label, 1, length(label) - ?) "
                     "WHERE label LIKE '%' || ?", (len(RECOVERED_MARK), RECOVERED_MARK))

    # ── Lifecycle ───────────────────────────────────────────────────────────

    def start_session(self, now: Optional[float] = None):
        now = time.time() if now is None else now
        self.start_time = now
        self.is_active, self.is_paused = True, False
        self._paused_total = 0.0
        self._pause_started: Optional[float] = None
        self._samples: List[tuple] = []        # (second, posture, gaze)
        self._unsaved = 0
        self._bucket_sec: Optional[int] = None
        self._bucket_p, self._bucket_g = Counter(), Counter()
        self._focus = FocusTracker()
        with self._db() as conn:
            self.session_id = conn.execute(
                "INSERT INTO sessions (start_time) VALUES (?)", (now,)).lastrowid

    def pause(self, now: Optional[float] = None):
        if self.is_active and not self.is_paused:
            self.is_paused = True
            self._pause_started = time.time() if now is None else now

    def resume(self, now: Optional[float] = None):
        if self.is_active and self.is_paused:
            now = time.time() if now is None else now
            self._paused_total += now - self._pause_started
            self.is_paused, self._pause_started = False, None

    def active_seconds(self, now: Optional[float] = None) -> float:
        if not self.is_active:
            return 0.0
        now = time.time() if now is None else now
        paused = self._paused_total + ((now - self._pause_started) if self.is_paused else 0.0)
        return max(0.0, now - self.start_time - paused)

    # ── Per-frame update ────────────────────────────────────────────────────

    def update(self, posture: str, gaze: str, now: Optional[float] = None):
        if not self.is_active or self.is_paused:
            return
        t = self.active_seconds(now)
        sec = int(t)
        if self._bucket_sec is not None and sec != self._bucket_sec:
            self._flush_bucket()
        self._bucket_sec = sec
        self._bucket_p[posture] += 1
        self._bucket_g[gaze] += 1
        self._focus.update(gaze, t)

    def _flush_bucket(self):
        if self._bucket_sec is None or not self._bucket_p:
            return
        row = (self._bucket_sec, self._bucket_p.most_common(1)[0][0],
               self._bucket_g.most_common(1)[0][0])
        self._samples.append(row)
        self._bucket_p, self._bucket_g = Counter(), Counter()
        self._unsaved += 1
        if self._unsaved >= SAMPLE_BATCH:
            self._save_samples()

    def _save_samples(self):
        """Write the new states, with the distraction count and longest focus streak up to
        the last of them: a crashed session is closed with these live values."""
        rows = self._samples[len(self._samples) - self._unsaved:]
        if rows:
            with self._db() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO samples (session_id, second, posture, gaze) "
                    "VALUES (?,?,?,?)", [(self.session_id, *r) for r in rows])
                conn.execute("UPDATE sessions SET distraction_events=?, longest_focus_seconds=? "
                             "WHERE id=?", (self._focus.events, self._focus.longest,
                                            self.session_id))
        self._unsaved = 0

    def log_alert(self, kind: str, now: Optional[float] = None):
        if not self.is_active:
            return
        with self._db() as conn:
            conn.execute("INSERT INTO alerts (session_id, ts, kind) VALUES (?,?,?)",
                         (self.session_id, time.time() if now is None else now, kind))

    # ── Statistics ──────────────────────────────────────────────────────────

    def _scores(self, rows):
        posture = [POSTURE_WEIGHT[p] for _, p, _ in rows if p in POSTURE_WEIGHT]
        gaze = [GAZE_WEIGHT[g] for _, _, g in rows if g in GAZE_WEIGHT]
        good = sum(1 for _, p, _ in rows if p == "good")
        on_screen = sum(1 for _, _, g in rows if g in ("focused", "distracted"))
        p_score = 100 * sum(posture) / len(posture) if posture else 0.0
        a_score = 100 * sum(gaze) / len(gaze) if gaze else 0.0
        overall = 0.4 * p_score + 0.6 * a_score
        return dict(
            good_posture_pct=100 * good / len(posture) if posture else 0.0,
            focus_pct=100 * on_screen / len(gaze) if gaze else 0.0,
            posture_score=p_score,
            attention_score=a_score,
            overall_score=overall,
            label=score_label(overall) if posture or gaze else NO_DATA,
        )

    def live_stats(self, now: Optional[float] = None) -> dict:
        t = self.active_seconds(now)
        s = self._scores(self._samples)
        return dict(duration=t, distraction_events=self._focus.events,
                    longest_focus=self._focus.longest,
                    score=s["overall_score"], label=s["label"],
                    has_data=s["label"] != NO_DATA)

    def end_session(self, now: Optional[float] = None) -> SessionSummary:
        now = time.time() if now is None else now
        if self.is_paused:
            self.resume(now)
        t = self.active_seconds(now)
        self._flush_bucket()
        self._save_samples()
        s = self._scores(self._samples)
        summary = SessionSummary(
            session_id=self.session_id, start_time=self.start_time, duration_seconds=t,
            paused_seconds=self._paused_total, longest_focus_seconds=self._focus.longest,
            distraction_events=self._focus.events,
            timeline=[p for _, p, _ in self._samples], **s)
        bad = sum(1 for _, p, _ in self._samples if p == "bad")
        detected = sum(1 for _, p, _ in self._samples if p in POSTURE_WEIGHT)
        with self._db() as conn:
            conn.execute("""
                UPDATE sessions SET end_time=?, duration_seconds=?, good_posture_pct=?,
                    bad_posture_pct=?, focus_pct=?, distraction_events=?, posture_score=?,
                    attention_score=?, overall_score=?, longest_focus_seconds=?,
                    paused_seconds=?, label=?
                WHERE id=?""", (
                now, t, summary.good_posture_pct, 100 * bad / detected if detected else 0.0,
                summary.focus_pct, summary.distraction_events, summary.posture_score,
                summary.attention_score, summary.overall_score, summary.longest_focus_seconds,
                summary.paused_seconds, summary.label, self.session_id))
        self.is_active = self.is_paused = False
        return summary

    # ── Recovery of interrupted sessions (EX-09, report issue U6) ───────────

    @staticmethod
    def _episodes(rows):
        """Distraction events and longest focus streak estimated from saved per-second
        states with the same rules. Only for files of earlier versions, which did not save
        the live values; one state per second is too coarse to give exactly the same count."""
        focus = FocusTracker()
        for sec, _, gaze in rows:
            focus.update(gaze, float(sec))
            focus.update(gaze, float(sec + 1))
        return focus.events, focus.longest

    def recover_incomplete(self) -> int:
        """Close sessions that a crash or power loss left without an end time.
        The summary is rebuilt from the states saved before the crash (at most the
        last 30 s are lost); the distraction count and longest focus streak are the live
        values saved with them. The duration ends at the last saved second. Alerts are
        written at once, so the end time is the later of the last saved second and the
        last alert (DR-04). Paused time is unknown (0) and the session is marked as
        recovered. Returns the count."""
        if self.is_active:
            return 0
        with self._db() as conn:
            open_rows = conn.execute(
                "SELECT id, start_time, distraction_events, longest_focus_seconds "
                "FROM sessions WHERE end_time IS NULL").fetchall()
            for sid, start, events, longest in open_rows:
                rows = conn.execute("SELECT second, posture, gaze FROM samples "
                                    "WHERE session_id=? ORDER BY second", (sid,)).fetchall()
                s = self._scores(rows)
                duration = float(rows[-1][0] + 1) if rows else 0.0
                last_alert = conn.execute("SELECT MAX(ts) FROM alerts WHERE session_id=?",
                                          (sid,)).fetchone()[0]
                end = max(start + duration, last_alert or 0.0)
                if events is None:
                    events, longest = self._episodes(rows)
                bad = sum(1 for _, p, _ in rows if p == "bad")
                detected = sum(1 for _, p, _ in rows if p in POSTURE_WEIGHT)
                conn.execute("""
                    UPDATE sessions SET end_time=?, duration_seconds=?, good_posture_pct=?,
                        bad_posture_pct=?, focus_pct=?, distraction_events=?, posture_score=?,
                        attention_score=?, overall_score=?, longest_focus_seconds=?,
                        paused_seconds=?, label=?, recovered=1
                    WHERE id=?""", (
                    end, duration, s["good_posture_pct"],
                    100 * bad / detected if detected else 0.0, s["focus_pct"], events,
                    s["posture_score"], s["attention_score"], s["overall_score"], longest,
                    0.0, s["label"], sid))
        return len(open_rows)

    # ── History and user data (FR-10; CSV export is a Could feature) ────────

    def get_past_sessions(self, limit: int = 100) -> List[dict]:
        with self._db() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM sessions WHERE end_time IS NOT NULL "
                                "ORDER BY start_time DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]

    def data_overview(self) -> dict:
        with self._db() as conn:
            count = lambda table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            return dict(sessions=count("sessions"), samples=count("samples"),
                        alerts=count("alerts"), db_path=self.db_path, fields=STORED_FIELDS)

    def delete_session(self, session_id: int):
        with self._db() as conn:
            # its states and alerts go with it (ON DELETE CASCADE, BR-06)
            conn.execute("DELETE FROM sessions WHERE id=?", (session_id,))
        self._vacuum()

    def delete_all(self) -> bool:
        """Delete every stored session. Refused while a session is being recorded, because
        its next states would belong to a deleted session. Returns whether it was done."""
        if self.is_active:
            return False
        with self._db() as conn:
            conn.execute("DELETE FROM sessions")
        self._vacuum()
        return True

    def _vacuum(self):
        # Rewrites the file so deleted rows are not left in free pages (NFR-08)
        conn = self._connect()
        try:
            conn.execute("VACUUM")
        finally:
            conn.close()

    def export_csv(self, path: str) -> int:
        sessions = self.get_past_sessions(limit=100000)
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["date", "study_minutes", "paused_minutes", "overall_score", "label",
                        "posture_score", "attention_score", "focus_pct", "distraction_events",
                        "longest_focus_minutes", "recovered"])
            for s in sessions:
                values = [round(s["posture_score"] or 0), round(s["attention_score"] or 0),
                          round(s["focus_pct"] or 0), s["distraction_events"] or 0,
                          round((s["longest_focus_seconds"] or 0) / 60, 1)]
                w.writerow([
                    datetime.fromtimestamp(s["start_time"]).strftime("%Y-%m-%d %H:%M"),
                    round((s["duration_seconds"] or 0) / 60, 1),
                    round((s["paused_seconds"] or 0) / 60, 1),
                    round(s["overall_score"] or 0) if has_score(s) else "", s["label"] or "",
                    *(values if has_score(s) else [""] * len(values)),
                    "yes" if s["recovered"] else "no"])
        return len(sessions)
