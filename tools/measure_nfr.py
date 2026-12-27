"""
Measures the Foc&US non-functional requirements that one person can check on the
reference laptop: NFR-01 (frame rate), NFR-02 (CPU), NFR-03 (start-up time),
NFR-04 (memory growth, no crash) and NFR-07 (no images stored or sent).
NFR-08 and NFR-13 are covered by the unit tests; NFR-05/06/09/10/12 need other
people and NFR-11 a second computer.

usage, from the foc_us folder (the webcam is on for the whole run):
    python tools/measure_nfr.py --minutes 10     # full NFR-01 run
    python tools/measure_nfr.py --minutes 30     # full NFR-02 run
    python tools/measure_nfr.py --minutes 180    # full NFR-04 run
Shorter runs are reported as PRELIMINARY. A run that ends early keeps the values measured
so far and is marked INTERRUPTED; a progress report is saved every minute. Do not take
screenshots during a run: new files in Pictures and Videos are listed for checking.
Your real settings and session data are
not touched: the run uses a temporary folder and deletes it at the end. If a run is killed,
its folder is deleted at the start of the next run. Results go to test_results/.
"""
import argparse
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

REQUIRED_MINUTES = {"NFR-01": 10, "NFR-02": 30, "NFR-04": 180}
MEDIA_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp",
             ".mp4", ".avi", ".mov", ".mkv", ".wmv"}
STOPPED = "the application stopped"
TEMP_PREFIX = "foc_us_nfr_"
USER_MEDIA_DIRS = [Path.home() / "Pictures", Path.home() / "Videos"]
SOURCE_PATTERNS = r"imwrite|VideoWriter|\.save\(|socket|requests|urllib|http\.client"


def temporary_folder():
    """Folder for the settings and per-second states of one measurement, deleted after it."""
    return tempfile.TemporaryDirectory(prefix=TEMP_PREFIX, ignore_cleanup_errors=True)


def delete_leftover_folders():
    """A run that was killed could not delete its own folder."""
    for folder in Path(tempfile.gettempdir()).glob(TEMP_PREFIX + "*"):
        shutil.rmtree(folder, ignore_errors=True)


def redirect_storage(tmp: Path, consent: bool):
    """Point the app at temporary settings and database files."""
    import core.settings as cs
    import ui.app as appmod
    from core.session import SessionTracker
    path = tmp / "settings.json"
    s = dict(cs.DEFAULTS, alert_channel="silent")
    if consent:   # the person running the measurement consents by starting it
        cs.record_consent(s)
    cs.save_settings(s, path)
    appmod.load_settings = lambda: cs.load_settings(path)
    appmod.save_settings = lambda s: cs.save_settings(s, path)
    appmod.SessionTracker = lambda: SessionTracker(str(tmp / "sessions.db"))
    return appmod


def startup_probe():
    """Child process: build the main window, report ready, exit."""
    import tkinter as tk
    with temporary_folder() as tmp:
        appmod = redirect_storage(Path(tmp), consent=False)
        root = tk.Tk()
        app = appmod.FocUSApp(root)
        root.update()
        print("READY", flush=True)
        app.on_close()


def measure_startup(reps=5):
    times = []
    for _ in range(reps):
        t0 = time.perf_counter()
        p = subprocess.Popen([sys.executable, __file__, "--startup-probe"], cwd=ROOT,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        for line in p.stdout:
            if line.startswith("READY"):
                times.append(time.perf_counter() - t0)
                break
        p.wait()
    return times


def snapshot(dirs):
    files = {}
    for d in dirs:
        if not d.exists():
            continue
        for p in d.rglob("*"):
            try:
                if p.is_file() and "__pycache__" not in p.parts:
                    files[p] = p.stat().st_mtime
            except OSError:
                pass
    return files


def source_hits():
    hits = []
    for f in [ROOT / "main.py", *ROOT.glob("core/*.py"), *ROOT.glob("ui/*.py")]:
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(SOURCE_PATTERNS, line):
                hits.append(f"{f.relative_to(ROOT)}:{n}: {line.strip()}")
    return hits


def run_session(minutes, camera, on_progress=lambda data: None):
    """Measure until the session has run for `minutes`. If it ends earlier (window closed,
    End Session pressed, crash), the values measured so far are kept (DEF-06)."""
    with temporary_folder() as tmp:
        return _run_session(Path(tmp), minutes, camera, on_progress)


def _run_session(tmp, minutes, camera, on_progress):
    import psutil
    import tkinter as tk
    appmod = redirect_storage(tmp, consent=True)
    proc = psutil.Process()
    watched = [ROOT, *USER_MEDIA_DIRS]
    before = snapshot(watched)
    root = tk.Tk()
    app = appmod.FocUSApp(root)
    app.settings["camera_index"] = camera
    data = dict(frames=0, seconds=0.0, cpu=[], rss=[], conns=set(), error=None, early=None,
                started=False, done=False, new_media=[], summary_rows=0)
    original = app.detector.process_frame

    def counted(frame):
        if app.state == "running":
            data["frames"] += 1
        return original(frame)
    app.detector.process_frame = counted

    def note_time():
        if app.session.is_active:
            data["started"] = True
            data["seconds"] = app.session.active_seconds()      # paused time is not measured
            data["summary_rows"] = int(data["seconds"])

    def new_media():
        after = snapshot(watched)
        return sorted(str(p) for p, m in after.items()
                      if p.suffix.lower() in MEDIA_EXT and before.get(p) != m)

    def sample():
        if data["done"]:
            return
        if app.state == "running":
            if not data["cpu"] and not data["rss"]:
                proc.cpu_percent(None)          # prime the counter
            else:
                data["cpu"].append(proc.cpu_percent(None))
            data["rss"].append(proc.memory_info().rss)
            for c in proc.net_connections(kind="inet"):
                data["conns"].add(f"{c.laddr} -> {c.raddr} {c.status}")
        root.after(10_000, sample)

    def save_progress():
        if not data["done"]:
            note_time()
            on_progress(data)
            root.after(60_000, save_progress)

    def finish(early=None):
        if data["done"]:
            return
        note_time()
        data["done"], data["early"] = True, early
        try:
            if app.state in ("running", "paused"):
                app._start_or_end()             # end session
            data["summary_rows"] = app.session.data_overview()["samples"]
        except Exception as e:                  # report, don't hide, a crash
            data["error"] = repr(e)
        app.on_close()

    def watch():
        if data["done"]:
            return
        note_time()
        if data["seconds"] >= minutes * 60:
            return finish()
        if data["started"] and app.state == "idle":
            return finish("the session was ended in the window")
        root.after(500, watch)

    def start():
        app._start_or_end()
        if app.state != "calibrating":
            data["error"] = "camera could not be opened"
            data["done"] = True
            app.on_close()
            return
        sample()
        save_progress()
        watch()

    root.protocol("WM_DELETE_WINDOW", lambda: finish("the window was closed"))
    root.after(500, start)
    root.mainloop()
    if not data["done"]:
        data["early"] = STOPPED
    data["new_media"] = new_media()
    return data


def verdict(ok, nfr, minutes):
    if not ok:
        return "FAIL"
    need = REQUIRED_MINUTES.get(nfr)
    if need is None or minutes >= need:
        return "PASS"
    return f"PASS (PRELIMINARY: {minutes:.1f} of {need} min)"


def split_media(paths):
    """Files in the Foc&US folder, and files in the user's own media folders."""
    own = [p for p in paths if Path(p).is_relative_to(ROOT)]
    return own, [p for p in paths if p not in own]


def report(d, startup, a, running=False) -> str:
    import psutil
    cores = psutil.cpu_count()
    measured = d["seconds"] / 60
    lines = [f"Foc&US non-functional requirement measurements, {datetime.now():%Y-%m-%d %H:%M}",
             f"Reference laptop: {platform.processor()}, {psutil.cpu_count(logical=False)} cores / "
             f"{cores} threads, {psutil.virtual_memory().total / 2**30:.1f} GB RAM, "
             f"{platform.platform()}, Python {platform.python_version()}",
             f"Session length: {measured:.1f} of {a.minutes:g} min (camera {a.camera}); "
             f"temporary data only"]
    if running:
        lines.append("INTERRUPTED: this is the last progress report; the run did not reach its end")
    elif d["early"]:
        lines.append(f"INTERRUPTED after {measured:.1f} min: {d['early']}")
    lines.append("")
    if d["error"]:
        lines.append(f"RUN ERROR: {d['error']}")
    elif not d["frames"] or not d["seconds"]:
        lines.append("No frames were measured.")
    else:
        fps = d["frames"] / d["seconds"]
        cpu_core = statistics.mean(d["cpu"]) if d["cpu"] else 0.0
        cpu_total = cpu_core / cores
        rss = d["rss"]
        k = max(1, len(rss) // 5)
        growth = (statistics.mean(rss[-k:]) / statistics.mean(rss[:k]) - 1) * 100 if rss else 0
        hits = source_hits()
        own, other = split_media(d["new_media"])
        stopped = d["early"] == STOPPED
        rows = [
            ("NFR-01", f"{fps:.1f} frames/s (threshold >= 10)", fps >= 10),
            ("NFR-02", f"{cpu_total:.1f}% of total CPU ({cpu_core:.0f}% of one core; "
                       f"threshold <= 50%)" if d["cpu"] else "no CPU value: the run was too short",
             cpu_total <= 50 if d["cpu"] else "NOT MEASURED"),
            ("NFR-03", f"ready in {max(startup):.1f} s at worst, {statistics.mean(startup):.1f} s "
                       f"average over {len(startup)} launches (threshold <= 10 s)",
             len(startup) == 5 and max(startup) <= 10),
            ("NFR-04", f"{'the application stopped' if stopped else 'no crash'}; memory {rss[0] / 2**20:.0f} -> {rss[-1] / 2**20:.0f} MB "
                       f"(highest {max(rss) / 2**20:.0f}), growth {growth:+.1f}% first vs last "
                       f"fifth (threshold <= 20%)" if rss else "no memory value",
             growth <= 20 and not stopped if rss else "NOT MEASURED"),
            ("NFR-07", f"{len(own)} image/video files written in the Foc&US folder, {len(other)} new "
                       f"in Pictures or Videos, {len(hits)} save or network calls in Foc&US code, "
                       f"{len(d['conns'])} HTTPS connections"
                       + (" opened by the MediaPipe library (usage metrics to Google; encrypted, "
                          "content cannot be inspected; Google states no input images are sent)"
                          if d["conns"] else ""),
             "NOT CHECKED" if running else "FAIL" if own or hits else "CHECK FILES" if other
             else "PARTIAL" if d["conns"] else True),
        ]
        for nfr, text, ok in rows:
            v = ok if isinstance(ok, str) else verdict(ok, nfr, measured)
            lines.append(f"{nfr}  {v:<36} {text}")
        lines.append(f"\nPer-second records saved: {d['summary_rows']}")
        for label, items in (
                ("Connections", sorted(d["conns"])),
                ("New media files in the Foc&US folder", own),
                ("New media files in Pictures or Videos (other programs, such as the Windows "
                 "screenshot tool, also write here; check each one)", other),
                ("Source hits", hits)):
            lines += [f"{label}:"] + [f"  {i}" for i in items] if items else []
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=2)
    ap.add_argument("--camera", type=int, default=0)
    ap.add_argument("--startup-probe", action="store_true")
    a = ap.parse_args()
    if a.startup_probe:
        return startup_probe()

    delete_leftover_folders()
    print("Measuring start-up time (5 launches)…", flush=True)
    startup = measure_startup()
    print(f"Running a {a.minutes:g}-minute session with the webcam…", flush=True)
    out_dir = ROOT / "test_results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"nfr_{datetime.now():%Y%m%d_%H%M}.txt"

    def progress(data):         # kept if this process is killed before the end
        out.write_text(report(data, startup, a, running=True), encoding="utf-8")

    d = run_session(a.minutes, a.camera, progress)
    text = report(d, startup, a)
    out.write_text(text, encoding="utf-8")
    print(text + f"\nSaved to {out}")


if __name__ == "__main__":
    main()
