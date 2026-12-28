"""Tests for the Foc&US logic against the acceptance conditions in report Section 5.

Run from the foc_us folder:  python -m unittest discover -s tests -v
"""
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.alarm import AlarmController                      # noqa: E402
from core.session import SCHEMA_VERSION, SessionTracker, session_label  # noqa: E402
from core.settings import (DEFAULTS, has_consent, load_settings, record_consent,  # noqa: E402
                           withdraw_consent)

FPS = 10


def settings(**kw):
    s = dict(DEFAULTS, posture_delay=5, attention_delay=5)
    s.update(kw)
    return s


class AlarmTests(unittest.TestCase):
    def run_alarm(self, alarm, s, start, end, posture_bad=False, gaze_away=False, **kw):
        # time from the step index, so 5.0 is exactly 5.0 (no float drift)
        times = [start + i / FPS for i in range(round((end - start) * FPS))]
        return [(round(t, 1), alarm.update(t, posture_bad, gaze_away, s, **kw)) for t in times]

    def test_fr07_alert_starts_after_delay(self):
        a, s = AlarmController(), settings(alert_persistence="until_corrected")
        states = dict(self.run_alarm(a, s, 0, 6, posture_bad=True))
        self.assertFalse(states[4.9])
        self.assertTrue(states[5.0])
        self.assertEqual(a.kind, "posture")

    def test_fr08_until_corrected_stays_on(self):
        a, s = AlarmController(), settings(alert_persistence="until_corrected")
        self.run_alarm(a, s, 0, 6, gaze_away=True)
        self.assertTrue(all(on for _, on in self.run_alarm(a, s, 6, 200, gaze_away=True)))

    def test_fr07_alert_ends_when_corrected(self):
        a, s = AlarmController(), settings(alert_persistence="until_corrected")
        self.run_alarm(a, s, 0, 10, gaze_away=True)
        self.assertFalse(a.update(10.1, False, False, s))

    def test_fr08_once_fires_one_burst_per_episode(self):
        a, s = AlarmController(), settings(alert_persistence="once")
        states = dict(self.run_alarm(a, s, 0, 300, posture_bad=True))
        on = [t for t, v in states.items() if v]
        self.assertEqual((min(on), max(on)), (5.0, 8.9))
        a.update(300, False, False, s)                       # episode ends
        states = dict(self.run_alarm(a, s, 301, 310, posture_bad=True))
        self.assertTrue(states[306.0])                       # new episode alerts again

    def test_fr08_repeat_every_two_minutes(self):
        a, s = AlarmController(), settings(alert_persistence="repeat")
        states = dict(self.run_alarm(a, s, 0, 260, posture_bad=True))
        self.assertTrue(states[5.0] and states[125.0] and states[245.0])
        self.assertFalse(states[10.0] or states[124.0] or states[130.0])

    def test_fr08_silent_raises_no_alert(self):
        a, s = AlarmController(), settings(alert_channel="silent")
        self.assertFalse(any(v for _, v in self.run_alarm(a, s, 0, 60, posture_bad=True)))

    def test_r01_suppressed_raises_no_alert(self):
        a, s = AlarmController(), settings()
        self.assertFalse(any(v for _, v in self.run_alarm(
            a, s, 0, 60, gaze_away=True, suppressed=True)))

    def test_fr08_delay_up_to_five_minutes(self):
        a, s = AlarmController(), settings(attention_delay=300, alert_persistence="until_corrected")
        states = dict(self.run_alarm(a, s, 0, 301, gaze_away=True))
        self.assertFalse(states[299.9])
        self.assertTrue(states[300.0])

    def test_posture_alert_has_priority(self):
        a, s = AlarmController(), settings(alert_persistence="until_corrected")
        self.run_alarm(a, s, 0, 6, posture_bad=True, gaze_away=True)
        self.assertEqual(a.kind, "posture")


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "s.db")
        self.s = SessionTracker(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def feed(self, start, end, posture="good", gaze="focused"):
        for i in range(round((end - start) * FPS)):
            self.s.update(posture, gaze, now=start + i / FPS)

    def test_fr06_five_look_aways_make_five_events(self):
        self.s.start_session(now=0)
        t = 0.0
        self.feed(t, t + 10)
        t += 10
        for _ in range(5):
            self.feed(t, t + 5, gaze="away")
            self.feed(t + 5, t + 15)
            t += 15
        self.assertEqual(self.s.end_session(now=t).distraction_events, 5)

    def test_fr06_short_glances_do_not_count(self):
        self.s.start_session(now=0)
        self.feed(0, 2.5, gaze="away")
        self.feed(2.5, 10)
        self.assertEqual(self.s.end_session(now=10).distraction_events, 0)

    def test_fr06_flicker_back_does_not_split_an_episode(self):
        self.s.start_session(now=0)
        self.feed(0, 2, gaze="away")
        self.feed(2, 2.5)                     # back on screen less than 1 s
        self.feed(2.5, 5, gaze="away")
        self.feed(5, 10)
        self.assertEqual(self.s.end_session(now=10).distraction_events, 1)

    def test_fr06_leaving_the_desk_is_not_an_event(self):
        self.s.start_session(now=0)
        self.feed(0, 10)
        self.feed(10, 12, gaze="away")                      # turns away, leaves ...
        self.feed(12, 60, "no_detection", "no_detection")
        self.feed(60, 62, gaze="away")                      # ... and turns back to the screen
        self.feed(62, 70)
        self.assertEqual(self.s.live_stats(now=70)["distraction_events"], 0)
        self.feed(70, 75, gaze="away")                      # an event before leaving counts once
        self.feed(75, 90, "no_detection", "no_detection")
        self.feed(90, 95, gaze="away")
        self.feed(95, 100)
        s = self.s.end_session(now=100)
        self.assertEqual(s.distraction_events, 1)
        self.assertAlmostEqual(s.longest_focus_seconds, 12, delta=0.2)

    def test_fr05_one_state_per_second(self):
        self.s.start_session(now=0)
        self.feed(0, 7)
        summary = self.s.end_session(now=7)
        self.assertEqual(len(summary.timeline), 7)
        with closing(sqlite3.connect(self.db)) as c:
            rows = c.execute("SELECT second, posture, gaze FROM samples ORDER BY second").fetchall()
            cols = {r[1] for r in c.execute("PRAGMA table_info(samples)")}
        self.assertEqual([r[0] for r in rows], list(range(7)))
        self.assertEqual(cols, {"session_id", "second", "posture", "gaze"})   # no image data

    def test_fr03_pause_is_not_study_time(self):
        self.s.start_session(now=0)
        self.feed(0, 10)
        self.s.pause(now=10)
        self.s.update("bad", "away", now=20)        # ignored while paused
        self.s.resume(now=40)
        self.feed(40, 50)
        summary = self.s.end_session(now=50)
        self.assertAlmostEqual(summary.duration_seconds, 20)
        self.assertAlmostEqual(summary.paused_seconds, 30)
        self.assertEqual(summary.distraction_events, 0)

    def test_fr09_summary_contents(self):
        self.s.start_session(now=0)
        self.feed(0, 20)
        self.feed(20, 25, gaze="away")
        self.feed(25, 60, posture="bad")
        s = self.s.end_session(now=60)
        self.assertEqual(s.distraction_events, 1)
        self.assertAlmostEqual(s.longest_focus_seconds, 35, delta=0.2)
        self.assertEqual(len(s.timeline), 60)
        self.assertIn(s.label, ("Good", "Fair", "Needs attention"))
        self.assertAlmostEqual(s.good_posture_pct, 25 / 60 * 100, delta=2)

    def test_fr09_absence_ends_the_focus_streak(self):
        self.s.start_session(now=0)
        self.feed(0, 60)
        self.feed(60, 1260, "no_detection", "no_detection")
        self.assertAlmostEqual(self.s.live_stats(now=1260)["longest_focus"], 60, delta=0.2)
        self.feed(1260, 1350)
        s = self.s.end_session(now=1350)
        self.assertAlmostEqual(s.longest_focus_seconds, 90, delta=0.2)
        self.assertEqual(s.distraction_events, 0)

    def test_fr09_short_loss_of_detection_does_not_end_the_streak(self):
        self.s.start_session(now=0)
        self.feed(0, 10)
        self.feed(10, 12.5, "no_detection", "no_detection")
        self.feed(12.5, 20)
        self.assertAlmostEqual(self.s.end_session(now=20).longest_focus_seconds, 20, delta=0.2)

    def test_fr09_time_without_camera_images_ends_the_streak(self):
        self.s.start_session(now=0)
        self.feed(0, 10)
        self.feed(600, 620)                                 # no frame for 590 s
        self.assertAlmostEqual(self.s.end_session(now=620).longest_focus_seconds, 20, delta=0.2)

    def test_fr10_overview_and_deletion(self):
        for start in (0, 100):
            self.s.start_session(now=start)
            self.feed(start, start + 5)
            self.s.log_alert("posture", now=start + 1)
            self.s.end_session(now=start + 5)
        o = self.s.data_overview()
        self.assertEqual((o["sessions"], o["samples"], o["alerts"]), (2, 10, 2))
        first = self.s.get_past_sessions()[-1]["id"]
        self.s.delete_session(first)
        self.assertEqual(self.s.data_overview()["sessions"], 1)
        self.s.delete_all()
        o = self.s.data_overview()
        self.assertEqual((o["sessions"], o["samples"], o["alerts"]), (0, 0, 0))

    def test_could_export_csv(self):
        self.s.start_session(now=0)
        self.feed(0, 30)
        self.s.end_session(now=30)
        path = Path(self.tmp.name) / "out.csv"
        self.assertEqual(self.s.export_csv(str(path)), 1)
        with open(path, encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0]["study_minutes"], "0.5")
        self.assertEqual((rows[0]["label"], rows[0]["recovered"]), ("Good", "no"))

    def test_ex09_crashed_session_is_recovered_from_saved_states(self):
        self.s.start_session(now=0)
        self.feed(0, 20)
        self.feed(20, 25, gaze="away")
        self.feed(25, 65, posture="bad")      # rows are saved in batches of 30 seconds
        # crash: no end_session(); the next start of the app opens a new tracker
        later = SessionTracker(self.db)
        self.assertEqual(later.recover_incomplete(), 1)
        past = later.get_past_sessions()
        self.assertEqual(len(past), 1)
        r = past[0]
        self.assertEqual(r["duration_seconds"], 60)          # last saved batch ends at 59 s
        self.assertEqual(r["distraction_events"], 1)
        self.assertAlmostEqual(r["longest_focus_seconds"], 35, delta=0.2)
        self.assertEqual((r["label"], r["recovered"]), ("Fair", 1))      # 0.4 x 41.7 + 0.6 x 91.7
        self.assertEqual(session_label(r), "Fair (recovered)")
        self.assertEqual(later.recover_incomplete(), 0)       # nothing left to recover

    def test_ex09_recovered_session_does_not_end_before_its_alerts(self):
        # DEF-01: alerts are written at once, states only every 30 s
        self.s.start_session(now=1000)
        self.feed(1000, 1045, posture="bad")
        self.s.log_alert("posture", now=1040)
        later = SessionTracker(self.db)
        later.recover_incomplete()
        r = later.get_past_sessions()[0]
        self.assertEqual(r["duration_seconds"], 30)          # study time: saved states only
        self.assertEqual(r["end_time"], 1040)
        # an alert before the last saved state does not shorten the session
        later.start_session(now=2000)
        for i in range(610):
            later.update("good", "focused", now=2000 + i / 10)
        later.log_alert("posture", now=2010)
        last = SessionTracker(self.db)
        last.recover_incomplete()
        self.assertEqual(last.get_past_sessions()[0]["end_time"], 2060)

    def test_ex09_recovered_session_keeps_the_live_distraction_count(self):
        # one state per second cannot show these patterns exactly, so the live values are saved
        self.s.start_session(now=0)
        t = 0.0
        for _ in range(12):
            self.feed(t, t + 0.4)
            self.feed(t + 0.4, t + 3.2, gaze="away")    # 2.8 s: a glance, but "away" is the
            self.feed(t + 3.2, t + 5)                   # main state of three whole seconds
            self.feed(t + 5, t + 9, gaze="away")        # the only event
            self.feed(t + 9, t + 10)
            t += 10
        self.feed(t, t + 1)                             # completes the fourth batch of 30 s
        live = self.s.live_stats(now=120)
        self.assertEqual(live["distraction_events"], 12)
        later = SessionTracker(self.db)
        later.recover_incomplete()
        r = later.get_past_sessions()[0]
        self.assertEqual(r["duration_seconds"], 120)
        self.assertEqual(r["distraction_events"], live["distraction_events"])
        self.assertAlmostEqual(r["longest_focus_seconds"], live["longest_focus"], delta=0.2)

    def test_ex09_crashed_session_of_an_earlier_version_is_estimated(self):
        self.s.start_session(now=0)
        self.feed(0, 10)
        self.feed(10, 15, gaze="away")
        self.feed(15, 31)
        with closing(sqlite3.connect(self.db)) as c, c:     # those files had no live values
            c.execute("UPDATE sessions SET distraction_events=NULL, longest_focus_seconds=NULL")
        later = SessionTracker(self.db)
        later.recover_incomplete()
        r = later.get_past_sessions()[0]
        self.assertEqual((r["distraction_events"], r["longest_focus_seconds"]), (1, 15))

    def test_ex09_absence_in_a_recovered_session(self):
        self.s.start_session(now=0)
        self.feed(0, 12)
        self.feed(12, 25, "no_detection", "no_detection")
        self.feed(25, 31)
        for live_values in (True, False):                   # current and earlier versions
            with closing(sqlite3.connect(self.db)) as c, c:
                c.execute("UPDATE sessions SET end_time=NULL")
                if not live_values:
                    c.execute("UPDATE sessions SET distraction_events=NULL, "
                              "longest_focus_seconds=NULL")
            later = SessionTracker(self.db)
            later.recover_incomplete()
            r = later.get_past_sessions()[0]
            self.assertEqual(r["distraction_events"], 0)
            self.assertAlmostEqual(r["longest_focus_seconds"], 12, delta=0.2)

    def test_fr09_nobody_detected_gives_no_data(self):
        self.s.start_session(now=0)
        self.feed(0, 40, posture="no_detection", gaze="no_detection")
        self.assertFalse(self.s.live_stats(now=40)["has_data"])
        self.assertEqual(self.s.end_session(now=40).label, "No data")
        self.s.start_session(now=100)                       # the same after a crash
        self.feed(100, 140, posture="no_detection", gaze="no_detection")
        later = SessionTracker(self.db)
        later.recover_incomplete()
        self.assertEqual([session_label(r) for r in later.get_past_sessions()],
                         ["No data (recovered)", "No data"])
        path = Path(self.tmp.name) / "out.csv"
        later.export_csv(str(path))
        with open(path, encoding="utf-8") as f:
            row = list(csv.DictReader(f))[1]
        self.assertEqual((row["study_minutes"], row["overall_score"], row["posture_score"],
                          row["distraction_events"], row["label"]), ("0.7", "", "", "", "No data"))
        # a bad session is still a measured one
        later.start_session(now=200)
        for i in range(100):
            later.update("bad", "away", now=200 + i / 10)
        s = later.end_session(now=210)
        self.assertEqual((s.overall_score, s.label), (0, "Needs attention"))

    def test_ex09_empty_crashed_session_and_running_session(self):
        self.s.start_session(now=0)                          # crashed before any state was saved
        self.assertEqual(self.s.recover_incomplete(), 0)      # never touches a running session
        later = SessionTracker(self.db)
        self.assertEqual(later.recover_incomplete(), 1)
        r = later.get_past_sessions()[0]
        self.assertEqual((r["duration_seconds"], session_label(r)), (0, "No data (recovered)"))


class SchemaTests(unittest.TestCase):
    """Changes N1-N4 of report Section 8.3 (DEF-02, DEF-03)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "old.db")

    def tearDown(self):
        self.tmp.cleanup()

    def query(self, sql, *args):
        with closing(sqlite3.connect(self.db)) as c:
            rows = c.execute(sql, args).fetchall()
            c.commit()
        return rows

    def make_old_file(self, extra=""):
        """The structure of commit 300e4a5, with a session table from an even older version."""
        with closing(sqlite3.connect(self.db)) as c:
            c.executescript("""
                CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_time REAL NOT NULL, end_time REAL, duration_seconds REAL,
                    good_posture_pct REAL, bad_posture_pct REAL, focus_pct REAL,
                    distraction_events INTEGER, posture_score REAL, attention_score REAL,
                    overall_score REAL, label TEXT);
                CREATE TABLE samples (session_id INTEGER NOT NULL, second INTEGER NOT NULL,
                    posture TEXT NOT NULL, gaze TEXT NOT NULL, PRIMARY KEY (session_id, second));
                CREATE TABLE alerts (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL,
                    message TEXT);
                INSERT INTO sessions (id, start_time, end_time, overall_score, label) VALUES
                    (3, 10.5, 70.5, 81.25, 'Good'), (5, 200, 260, 40, 'Needs attention (recovered)'),
                    (8, 300, 300, 0, 'No data (recovered)'), (9, 400, 460, 55, NULL);
                INSERT INTO samples VALUES (3, 0, 'good', 'focused'),
                    (3, 1, 'no_detection', 'no_detection'), (5, 0, 'bad', 'away'),
                    (77, 0, 'good', 'focused');
                INSERT INTO alerts (id, session_id, ts, kind, message) VALUES
                    (2, 3, 20.25, 'attention', 'Stay focused! You''ve been looking away.'),
                    (4, 5, 210, 'posture', 'Sit up straight'), (6, 77, 1, 'posture', 'x');
                """ + extra)

    def test_old_file_is_upgraded_and_keeps_its_sessions(self):
        self.make_old_file()
        SessionTracker(self.db)
        self.assertEqual(self.query("PRAGMA user_version"), [(SCHEMA_VERSION,)])
        self.assertEqual(
            self.query("SELECT id, start_time, end_time, overall_score, label, recovered "
                       "FROM sessions ORDER BY id"),
            [(3, 10.5, 70.5, 81.25, "Good", 0), (5, 200, 260, 40, "Needs attention", 1),
             (8, 300, 300, 0, "No data", 1), (9, 400, 460, 55, None, 0)])
        # the rows of the deleted session 77 are gone, the others are unchanged
        self.assertEqual(self.query("SELECT * FROM samples ORDER BY session_id, second"),
                         [(3, 0, "good", "focused"), (3, 1, "no_detection", "no_detection"),
                          (5, 0, "bad", "away")])
        self.assertEqual(self.query("SELECT * FROM alerts ORDER BY id"),
                         [(2, 3, 20.25, "attention"), (4, 5, 210, "posture")])
        self.assertNotIn(b"Stay focused!", Path(self.db).read_bytes())

    def test_upgraded_and_new_files_have_the_same_tables(self):
        def structure(path):
            with closing(sqlite3.connect(path)) as c:
                return {t: (sorted(r[1:] for r in c.execute(f"PRAGMA table_info({t})")),
                            [r[2:] for r in c.execute(f"PRAGMA foreign_key_list({t})")])
                        for t, in c.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                            "AND name NOT LIKE 'sqlite_%'")}
        self.make_old_file()
        new = str(Path(self.tmp.name) / "new.db")
        for path in (self.db, new, self.db, new):       # the second start changes nothing
            SessionTracker(path)
        self.assertEqual(structure(self.db), structure(new))
        self.assertEqual(set(structure(new)), {"sessions", "samples", "alerts"})

    def test_failed_upgrade_leaves_the_file_unchanged(self):
        self.make_old_file("INSERT INTO samples VALUES (9, 0, 'slouching', 'focused');")
        dump = lambda: self.query("SELECT sql FROM sqlite_master") + self.query(
            "SELECT * FROM sessions") + self.query("SELECT * FROM samples") + self.query(
            "SELECT * FROM alerts") + self.query("PRAGMA user_version")
        before = dump()
        with self.assertRaises(sqlite3.IntegrityError):
            SessionTracker(self.db)
        self.assertEqual(dump(), before)

    def test_def03_wrong_values_and_unknown_sessions_are_rejected(self):
        s = SessionTracker(self.db)
        s.start_session(now=0)
        for sql in ("INSERT INTO samples VALUES (1, 0, 'slouching', 'focused')",
                    "INSERT INTO samples VALUES (1, 0, 'good', 'asleep')",
                    "INSERT INTO samples VALUES (99, 0, 'good', 'focused')",
                    "INSERT INTO alerts (session_id, ts, kind) VALUES (1, 0, 'noise')",
                    "INSERT INTO alerts (session_id, ts, kind) VALUES (99, 0, 'posture')",
                    "UPDATE sessions SET recovered=2"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError):
                with s._db() as conn:
                    conn.execute(sql)

    def test_every_state_of_the_detector_can_be_stored(self):
        from core.detector import AttentionLevel, PostureLevel
        s = SessionTracker(self.db)
        s.start_session(now=0)
        for i, (p, g) in enumerate(zip(PostureLevel, AttentionLevel)):
            s.update(p.name.lower(), g.name.lower(), now=i)
        for kind in AlarmController.KINDS:
            s.log_alert(kind, now=2)
        s.end_session(now=4)
        self.assertEqual(self.query("SELECT COUNT(*) FROM samples"), [(4,)])
        self.assertEqual(self.query("SELECT COUNT(*) FROM alerts"), [(2,)])

    def test_br06_delete_all_waits_for_the_running_session(self):
        s = SessionTracker(self.db)
        s.start_session(now=0)
        for i in range(400):
            s.update("good", "focused", now=i / 10)
        self.assertFalse(s.delete_all())
        for i in range(400, 900):
            s.update("good", "focused", now=i / 10)
        s.end_session(now=90)
        self.assertEqual(self.query("SELECT COUNT(*) FROM samples"), [(90,)])
        self.assertTrue(s.delete_all())
        self.assertEqual(self.query("SELECT COUNT(*) FROM samples"), [(0,)])


class SettingsTests(unittest.TestCase):
    def test_invalid_values_fall_back_to_defaults(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "settings.json"
            p.write_text(json.dumps({"posture_delay": 7, "alert_channel": "loud",
                                     "attention_delay": 300, "consent_version": 2}))
            s = load_settings(p)
        self.assertEqual(s["posture_delay"], DEFAULTS["posture_delay"])
        self.assertEqual(s["alert_channel"], DEFAULTS["alert_channel"])
        self.assertEqual(s["attention_delay"], 300)
        self.assertTrue(has_consent(s))

    def test_n5_consent_of_older_settings_files(self):
        date = "2026-01-15T10:00:00"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "settings.json"
            for accepted, version, expected in ((True, 2, True), (False, 2, False),
                                                ("yes", 2, False), (True, 1, False)):
                p.write_text(json.dumps({"consent_accepted": accepted, "consent_date": date,
                                         "consent_version": version}))
                with self.subTest(accepted=accepted, version=version):
                    s = load_settings(p)
                    self.assertEqual(has_consent(s), expected)
                    self.assertNotIn("consent_accepted", s)

    def test_fr04_consent_recorded_with_date(self):
        s = dict(DEFAULTS)
        record_consent(s)
        self.assertTrue(has_consent(s))
        self.assertRegex(s["consent_date"], r"^\d{4}-\d\d-\d\dT")

    def test_fr04_changed_consent_text_asks_again(self):
        old = dict(DEFAULTS, consent_version=1)   # older wording
        self.assertFalse(has_consent(old))
        record_consent(old)
        self.assertTrue(has_consent(old))
        withdraw_consent(old)
        self.assertFalse(has_consent(old))


class DetectorCalibrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from core.detector import FocUSDetector, PostureLevel
        cls.d, cls.Level = FocUSDetector(), PostureLevel

    @classmethod
    def tearDownClass(cls):
        cls.d.release()

    def posture(self, lean):
        lm = [SimpleNamespace(x=0.5, y=0.0, visibility=1.0) for _ in range(13)]
        lm[0].y = 0.5 - lean                       # nose above shoulders by `lean`
        lm[11].y = lm[12].y = 0.5
        return self.d._analyze_posture(lm).level

    def test_fr05_posture_judged_against_calibrated_baseline(self):
        self.d.set_baseline(0.30, 0.0, 0.0)
        self.assertEqual(self.posture(0.29), self.Level.GOOD)
        self.assertEqual(self.posture(0.24), self.Level.WARNING)
        self.assertEqual(self.posture(0.20), self.Level.BAD)
        self.d.clear_baseline()
        self.assertEqual(self.posture(0.20), self.Level.GOOD)   # absolute fallback


if __name__ == "__main__":
    unittest.main()
