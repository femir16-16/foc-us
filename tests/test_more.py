"""Tests for Could, Should, NFR-08 and NFR-13."""
import importlib.metadata
import re
import sys
import tempfile
import shutil
import struct
import tkinter as tk
import unittest
from argparse import Namespace
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.detector import backlight_ratio   # noqa: E402
from core.session import SessionTracker      # noqa: E402


class BacklightTests(unittest.TestCase):
    def test_should_bright_background_dark_face_is_flagged(self):
        gray = np.full((480, 640), 220, dtype=np.uint8)
        gray[100:300, 250:400] = 80                      # face in shadow
        self.assertLess(backlight_ratio(gray, (250, 100, 400, 300)), 0.6)

    def test_should_even_lighting_is_not_flagged(self):
        gray = np.full((480, 640), 130, dtype=np.uint8)
        gray[100:300, 250:400] = 140
        self.assertGreater(backlight_ratio(gray, (250, 100, 400, 300)), 0.9)

    def test_empty_or_full_box_gives_no_ratio(self):
        gray = np.full((10, 10), 100, dtype=np.uint8)
        self.assertIsNone(backlight_ratio(gray, (5, 5, 5, 5)))
        self.assertIsNone(backlight_ratio(gray, (0, 0, 10, 10)))


class DeletionLeavesNoTraceTests(unittest.TestCase):
    def test_nfr08_deleted_data_is_not_left_in_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "s.db"
            s = SessionTracker(str(db))
            s.start_session(now=0)
            marker = 1234567.8901234            # stored as an 8-byte number
            s.log_alert("posture", now=marker)
            s.end_session(now=5)
            self.assertIn(struct.pack(">d", marker), db.read_bytes())
            s.delete_all()
            self.assertNotIn(struct.pack(">d", marker), db.read_bytes())


class PinnedVersionTests(unittest.TestCase):
    def test_nfr13_requirements_are_pinned_and_installed(self):
        lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        reqs = [l.split("#")[0].strip() for l in lines if l.split("#")[0].strip()]
        self.assertTrue(reqs)
        for req in reqs:
            m = re.fullmatch(r"([A-Za-z0-9_.-]+)==([0-9][^\s]*)", req)
            self.assertIsNotNone(m, f"not pinned exactly: {req}")
            self.assertEqual(importlib.metadata.version(m[1]), m[2], req)
        for model in ("pose_landmarker_lite.task", "face_landmarker.task"):
            self.assertTrue((ROOT / "models" / model).exists(), model)


class WeeklyTrendTests(unittest.TestCase):
    def test_could_one_point_per_session_in_last_7_days(self):
        from ui.dashboard import DashboardWindow
        with tempfile.TemporaryDirectory() as d:
            s = SessionTracker(str(Path(d) / "s.db"))
            noon = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
            for days_ago in (0, 1, 1, 3, 6, 9):           # the 9-day-old one is outside
                start = (noon - timedelta(days=days_ago)).timestamp()   # any time of day (DEF-05)
                s.start_session(now=start)
                s.update("good", "focused", now=start + 1)
                s.end_session(now=start + 600)
            root = tk.Tk()
            root.withdraw()
            try:
                win = DashboardWindow(root, s)
                self.assertEqual(len(win._points), 5)
                xs = [p[0] for p in win._points]
                self.assertEqual(xs, sorted(xs))            # chronological
                self.assertEqual(len(win.tree.get_children()), 6)   # table keeps all
            finally:
                root.destroy()


class NoDataScreenTests(unittest.TestCase):
    """FR-09, FR-10: a session in which nobody was detected has no score on any screen."""

    @staticmethod
    def texts(widget):
        found = [widget.cget("text")] if isinstance(widget, tk.Label) else []
        for child in widget.winfo_children():
            found += NoDataScreenTests.texts(child)
        return found

    def test_no_score_in_summary_history_and_average(self):
        from ui.dashboard import DashboardWindow
        from ui.dialogs import SummaryWindow
        with tempfile.TemporaryDirectory() as d:
            s = SessionTracker(str(Path(d) / "s.db"))
            noon = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
            summaries = []
            for start, posture, gaze in ((noon, "good", "focused"),
                                         (noon + 900, "no_detection", "no_detection")):
                s.start_session(now=start)
                s.update(posture, gaze, now=start + 1)
                summaries.append(s.end_session(now=start + 600))
            root = tk.Tk()
            root.withdraw()
            try:
                shown = self.texts(SummaryWindow(root, summaries[0]).win)
                self.assertIn("100", shown)
                self.assertIn("/ 100   Good", shown)
                shown = self.texts(SummaryWindow(root, summaries[1]).win)
                self.assertIn("No data: no one was detected", shown)
                self.assertFalse([t for t in shown if "/ 100" in t or t.endswith("of the time")])
                self.assertIn("10m 00s", shown)             # the study time is still known
                win = DashboardWindow(root, s)
                empty = win.tree.item(win.tree.get_children()[0], "values")
                self.assertEqual(empty[2:], ("—", "No data", "—", "—", "—", "—"))
                self.assertIn("Sessions: 2", win.totals.get())
                self.assertIn("Average score: 100 / 100", win.totals.get())
                self.assertEqual(len(win._points), 1)
            finally:
                root.destroy()


class ModelFileTests(unittest.TestCase):
    """D-01, DEF-04: a missing or damaged model file gives a clear message."""

    def test_d01_missing_and_damaged_model_files_are_named(self):
        from core.detector import FocUSDetector, ModelFileError
        with tempfile.TemporaryDirectory() as d:
            for name in ("pose_landmarker_lite.task", "face_landmarker.task"):
                shutil.copy(ROOT / "models" / name, d)
            face = Path(d) / "face_landmarker.task"
            face.write_bytes(b"not a model")
            with self.assertRaises(ModelFileError) as damaged:
                FocUSDetector(d)
            face.unlink()
            with self.assertRaises(ModelFileError) as missing:
                FocUSDetector(d)
        self.assertEqual(str(damaged.exception), "The model file face_landmarker.task is damaged.")
        self.assertEqual(str(missing.exception), "The model file face_landmarker.task is missing.")

    def test_d01_the_application_shows_a_message_and_stops(self):
        import main
        from core.detector import ModelFileError
        err = ModelFileError(ROOT / "models" / "face_landmarker.task", "missing")
        with mock.patch.object(main, "FocUSApp", side_effect=err), \
                mock.patch.object(main.messagebox, "showerror") as box, \
                self.assertRaises(SystemExit) as stop:
            main.main()
        self.assertEqual(stop.exception.code, main.EXIT_MODEL_FILE)
        self.assertIn("face_landmarker.task", box.call_args.args[1])


class AccessibilityTests(unittest.TestCase):
    """DEF-07: WCAG 2.2 contrast of text, and a timeline that does not rely on color."""

    @staticmethod
    def contrast(a, b):
        def luminance(h):
            v = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            v = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in v]
            return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
        hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    def test_normal_text_has_at_least_4_5_to_1(self):
        from ui.app import ALARM_DARK
        from ui.theme import C
        pairs = [("text", "bg"), ("text", "card"), ("text", "accent"), ("muted", "bg"),
                 ("muted", "card"), ("muted", "accent"), ("white", "good_btn"),
                 ("white", "bad_btn"), ("bad_text", "accent"), ("good_text", "accent")]
        for fg, bg in pairs:
            with self.subTest(fg=fg, bg=bg):
                self.assertGreaterEqual(self.contrast(C[fg], C[bg]), 4.5)
        self.assertGreaterEqual(self.contrast(C["white"], ALARM_DARK), 4.5)
        self.assertGreaterEqual(self.contrast(C["highlight"], C["accent"]), 3.0)   # large titles

    def test_timeline_states_differ_in_height_and_have_percentages(self):
        from ui.dialogs import TIMELINE_STATES, state_shares
        heights = [share for _, _, share, _ in TIMELINE_STATES]
        self.assertEqual(len(set(heights)), 4)
        shares = state_shares(["good"] * 6 + ["warning"] * 2 + ["bad"] + ["no_detection"])
        self.assertEqual(shares, {"good": 60, "warning": 20, "bad": 10, "no_detection": 10})
        self.assertEqual(set(state_shares([]).values()), {0})


class MeasurementReportTests(unittest.TestCase):
    """DEF-06: tools/measure_nfr.py keeps partial results and separates other programs' files."""

    def report(self, running=False, **kw):
        from tools import measure_nfr as m
        d = dict(frames=15000, seconds=600.0, cpu=[80.0] * 60, rss=[250 * 2**20] * 60,
                 conns={"a -> b"}, error=None, early=None, new_media=[], summary_rows=600)
        d.update(kw)
        text = m.report(d, [1.5] * 5, Namespace(minutes=30, camera=0), running)
        return text, {ln[:6]: ln[8:44].strip() for ln in text.splitlines() if ln[:4] == "NFR-"}

    def test_interrupted_run_keeps_its_values(self):
        text, v = self.report(early="the window was closed")
        self.assertIn("INTERRUPTED after 10.0 min: the window was closed", text)
        self.assertIn("25.0 frames/s", text)
        self.assertEqual(v["NFR-01"], "PASS")
        self.assertEqual(v["NFR-02"], "PASS (PRELIMINARY: 10.0 of 30 min)")
        self.assertIn("INTERRUPTED", self.report(running=True)[0])
        self.assertEqual(self.report(running=True)[1]["NFR-07"], "NOT CHECKED")

    def test_files_of_other_programs_are_listed_separately(self):
        shot = str(Path.home() / "Pictures" / "Screenshots" / "shot.png")
        own = str(ROOT / "data" / "frame.png")
        self.assertEqual(self.report()[1]["NFR-07"], "PARTIAL")
        text, v = self.report(new_media=[shot])
        self.assertEqual(v["NFR-07"], "CHECK FILES")
        self.assertIn(shot, text)
        self.assertEqual(self.report(new_media=[shot, own])[1]["NFR-07"], "FAIL")

    def test_temporary_session_data_is_deleted(self):
        from tools import measure_nfr as m
        with tempfile.TemporaryDirectory() as d, mock.patch("tempfile.tempdir", d):
            for end in (lambda: None, lambda: 1 / 0):       # a normal end and a failure
                try:
                    with m.temporary_folder() as tmp:
                        s = SessionTracker(str(Path(tmp) / "sessions.db"))
                        s.start_session(now=0)
                        s.update("good", "focused", now=1)
                        s.end_session(now=2)
                        end()
                except ZeroDivisionError:
                    pass
                self.assertEqual(list(Path(d).iterdir()), [])
            killed, other = Path(d) / (m.TEMP_PREFIX + "x"), Path(d) / "tmp_other"
            for folder in (killed, other):
                folder.mkdir()
                (folder / "sessions.db").write_text("x")
            m.delete_leftover_folders()
            self.assertEqual(list(Path(d).iterdir()), [other])      # never other programs' files

    def test_run_without_frames_does_not_fail(self):
        self.assertIn("No frames", self.report(frames=0, seconds=0.0, cpu=[], rss=[])[0])


if __name__ == "__main__":
    unittest.main()
