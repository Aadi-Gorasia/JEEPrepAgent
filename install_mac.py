"""Validate and install the local study jobs as launchd services.

Dry run is the default. --apply replaces the collector, planner, and reviewer
jobs transactionally, backing up their old plists before loading the new ones.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from study_workflow import DEFAULT_ROOT, WORKFLOW_ROOT, IST, save_atomic
from textbook_index import MODULES

LABEL = "com.aadigorasia.jeeprepagent.workflow"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
REVIEW_LABEL = "com.aadigorasia.jeeprepagent.review"
REVIEW_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{REVIEW_LABEL}.plist"
COLLECTOR_LABEL = "com.aadigorasia.jeeprepagent.collector"
COLLECTOR_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{COLLECTOR_LABEL}.plist"
STATE_ROOT = DEFAULT_ROOT.parent / "Workflow State"
LOG_ROOT = Path.home() / "Library" / "Logs" / "JEEPrepAgent"


def validate(index_source: Path, repo: Path, python: Path) -> dict:
    if not all((repo / name).is_file() for name in ("nightly_service.py", "planner_runner.py", "daily_planner.py")) or not python.is_file():
        raise FileNotFoundError("Local service code or Python environment is missing")
    if not (DEFAULT_ROOT / "manifest.sqlite3").is_file():
        raise FileNotFoundError("Telegram import manifest is missing")
    if not index_source.is_file():
        raise FileNotFoundError("Prebuilt textbook index is missing")
    with sqlite3.connect(f"file:{index_source}?mode=ro", uri=True) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Textbook index failed integrity check")
        rows = db.execute("SELECT path FROM modules").fetchall()
        modules = db.execute("SELECT COUNT(*),COALESCE(SUM(page_count),0) FROM modules").fetchone()
    if modules[0] != sum(len(names) for names in MODULES.values()) or modules[1] < 4000:
        raise ValueError(f"Incomplete textbook index: {modules}")
    missing_paths = [path for (path,) in rows if not Path(path).is_file()]
    if missing_paths:
        raise ValueError(f"Textbook index points to missing modules: {missing_paths[:5]}")
    return {"repo": str(repo), "python": str(python), "index_source": str(index_source),
            "modules": modules[0], "pages": modules[1], "plist": str(PLIST),
            "state_root": str(STATE_ROOT), "workflow_root": str(WORKFLOW_ROOT)}


def planner_plist_data(repo: Path, python: Path) -> bytes:
    job = {"Label": LABEL, "ProgramArguments": ["/usr/bin/caffeinate", "-i",
                                                   str(python), str(repo / "planner_runner.py")],
           "WorkingDirectory": str(repo), "StartInterval": 900, "RunAtLoad": True,
           # StartInterval cannot wake a sleeping Mac. Start early enough to
           # leave several hours for retries before the 03:00 study window.
           "StartCalendarInterval": {"Hour": 20, "Minute": 0},
           "ProcessType": "Background", "ThrottleInterval": 60,
           "StandardOutPath": str(LOG_ROOT / "agent-service.log"),
           "StandardErrorPath": str(LOG_ROOT / "agent-service.error.log")}
    return plistlib.dumps(job)


def review_plist_data(repo: Path, python: Path) -> bytes:
    now = datetime.now(IST)
    daily = now.replace(hour=23, minute=0).astimezone()
    weekly = now.replace(hour=5, minute=0).astimezone()
    job = {"Label": REVIEW_LABEL,
           "ProgramArguments": ["/usr/bin/caffeinate", "-i", str(python),
                                str(repo / "nightly_service.py"), "--review-only"],
           "WorkingDirectory": str(repo), "StartInterval": 900, "RunAtLoad": True,
           "ProcessType": "Background", "ThrottleInterval": 60,
           "StartCalendarInterval": [{"Hour": daily.hour, "Minute": daily.minute},
                                      {"Weekday": 1, "Hour": weekly.hour, "Minute": weekly.minute}],
           "StandardOutPath": str(LOG_ROOT / "review-service.log"),
           "StandardErrorPath": str(LOG_ROOT / "review-service.error.log")}
    return plistlib.dumps(job)


def collector_plist_data(repo: Path, python: Path) -> bytes:
    job = {"Label": COLLECTOR_LABEL,
           "ProgramArguments": ["/usr/bin/caffeinate", "-i", str(python),
                                str(repo / "collector_service.py")],
           "WorkingDirectory": str(repo), "StartInterval": 900, "RunAtLoad": True,
           "StartCalendarInterval": {"Hour": 1, "Minute": 45},
           "ProcessType": "Background", "ThrottleInterval": 60,
           "StandardOutPath": str(LOG_ROOT / "collector-service.log"),
           "StandardErrorPath": str(LOG_ROOT / "collector-service.error.log")}
    return plistlib.dumps(job)


# Keep the previous public helper used by callers and tests.
def plist_data(repo: Path, python: Path) -> bytes:
    return planner_plist_data(repo, python)


def install(index_source: Path, repo: Path, python: Path) -> dict:
    result = validate(index_source, repo, python)
    STATE_ROOT.mkdir(parents=True, exist_ok=True)
    destination = STATE_ROOT / "textbook_index.sqlite3"
    temporary = destination.with_suffix(".installing.sqlite3")
    try:
        with sqlite3.connect(f"file:{index_source}?mode=ro", uri=True) as source, sqlite3.connect(temporary) as target:
            source.backup(target)
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)
    save_atomic(STATE_ROOT / "index_complete.json",
                json.dumps({"modules": result["modules"], "pages": result["pages"],
                            "installed_at": datetime.now(IST).isoformat()}, indent=2).encode())
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    domain = f"gui/{os.getuid()}"
    backups = {}
    plist_data_by_path = {COLLECTOR_PLIST: collector_plist_data(repo, python),
                          PLIST: planner_plist_data(repo, python),
                          REVIEW_PLIST: review_plist_data(repo, python)}
    old_data = {path: path.read_bytes() if path.exists() else None for path in plist_data_by_path}
    try:
        for path in plist_data_by_path:
            subprocess.run(["launchctl", "bootout", domain, str(path)], capture_output=True)
        for path, content in old_data.items():
            if content is not None:
                backup = path.with_name(f"{path.name}.backup-{datetime.now(IST):%Y%m%d-%H%M%S}")
                backup.write_bytes(content)
                backups[str(path)] = str(backup)
        for path, content in plist_data_by_path.items():
            save_atomic(path, content)
        for path in plist_data_by_path:
            subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True,
                           capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError):
        for path in plist_data_by_path:
            subprocess.run(["launchctl", "bootout", domain, str(path)], capture_output=True)
            content = old_data[path]
            if content is None:
                path.unlink(missing_ok=True)
            else:
                save_atomic(path, content)
                subprocess.run(["launchctl", "bootstrap", domain, str(path)], capture_output=True)
        raise
    result["backups"] = backups
    result["review_plist"] = str(REVIEW_PLIST)
    result["installed"] = True
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index-source", type=Path,
                        default=STATE_ROOT / "textbook_index.sqlite3")
    parser.add_argument("--apply", action="store_true", help="Replace the running workflow launchd job")
    args = parser.parse_args()
    repo, python = Path(__file__).resolve().parent, Path(sys.executable)
    report = install(args.index_source, repo, python) if args.apply else validate(args.index_source, repo, python)
    report["mode"] = "apply" if args.apply else "dry_run"
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
