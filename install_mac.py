"""Validate and install the local Ollama workflow as the existing launchd job.

Dry run is the default. --apply replaces only the workflow job, preserving the
Telegram collector and all study files. The old plist is backed up first.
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

from study_workflow import DEFAULT_ROOT, ICLOUD_WORKFLOW_ROOT, IST, save_atomic
from textbook_index import MODULES

LABEL = "com.aadigorasia.jeeprepagent.workflow"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
STATE_ROOT = DEFAULT_ROOT.parent / "Workflow State"
LOG_ROOT = Path.home() / "Library" / "Logs" / "JEEPrepAgent"


def validate(index_source: Path, repo: Path, python: Path) -> dict:
    if not (repo / "nightly_service.py").is_file() or not python.is_file():
        raise FileNotFoundError("Local service code or Python environment is missing")
    if not (DEFAULT_ROOT / "manifest.sqlite3").is_file():
        raise FileNotFoundError("Telegram import manifest is missing")
    if not index_source.is_file():
        raise FileNotFoundError("Prebuilt textbook index is missing")
    with sqlite3.connect(f"file:{index_source}?mode=ro", uri=True) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Textbook index failed integrity check")
        modules = db.execute("SELECT COUNT(*),COALESCE(SUM(page_count),0) FROM modules").fetchone()
    if modules[0] != sum(len(names) for names in MODULES.values()) or modules[1] < 4000:
        raise ValueError(f"Incomplete textbook index: {modules}")
    return {"repo": str(repo), "python": str(python), "index_source": str(index_source),
            "modules": modules[0], "pages": modules[1], "plist": str(PLIST),
            "state_root": str(STATE_ROOT), "workflow_root": str(ICLOUD_WORKFLOW_ROOT)}


def plist_data(repo: Path, python: Path) -> bytes:
    job = {"Label": LABEL, "ProgramArguments": [str(python), str(repo / "nightly_service.py")],
           "WorkingDirectory": str(repo), "StartInterval": 900, "RunAtLoad": True,
           "ProcessType": "Background", "ThrottleInterval": 60,
           "StandardOutPath": str(LOG_ROOT / "agent-service.log"),
           "StandardErrorPath": str(LOG_ROOT / "agent-service.error.log")}
    return plistlib.dumps(job)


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
    old = PLIST.read_bytes() if PLIST.exists() else None
    backup = PLIST.with_name(f"{PLIST.name}.backup-{datetime.now(IST):%Y%m%d-%H%M%S}")
    if old is not None:
        backup.write_bytes(old)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", domain, str(PLIST)], capture_output=True)
    try:
        save_atomic(PLIST, plist_data(repo, python))
        subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], check=True,
                       capture_output=True, text=True)
    except (OSError, subprocess.CalledProcessError):
        if old is not None:
            save_atomic(PLIST, old)
            subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], capture_output=True)
        else:
            PLIST.unlink(missing_ok=True)
        raise
    result["backup"] = str(backup) if old is not None else None
    result["installed"] = True
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index-source", type=Path,
                        default=Path.home() / "Documents" / "ChatGPT" / "jee" / "module_index.sqlite3")
    parser.add_argument("--apply", action="store_true", help="Replace the running workflow launchd job")
    args = parser.parse_args()
    repo, python = Path(__file__).resolve().parent, Path(sys.executable)
    report = install(args.index_source, repo, python) if args.apply else validate(args.index_source, repo, python)
    report["mode"] = "apply" if args.apply else "dry_run"
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
