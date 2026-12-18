"""Bound the scheduled planner process so launchd can retry after a stall."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import json
import os
import signal
import subprocess
import sys

from study_workflow import DEFAULT_ROOT, IST, save_atomic

STATE = DEFAULT_ROOT.parent / "Workflow State"
MAX_SECONDS = 480


def stop(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    try:
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=8)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()
    except ProcessLookupError:
        child.wait()


def run() -> int:
    script = Path(__file__).resolve().with_name("nightly_service.py")
    child = subprocess.Popen([sys.executable, str(script)], start_new_session=True)
    def terminate(signum, frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    try:
        return child.wait(timeout=MAX_SECONDS)
    except subprocess.TimeoutExpired:
        stop(child)
        status = {"at": datetime.now(IST).isoformat(), "job": "planner",
                  "state": "attention", "actions": [{"plan_pending":
                  "Build exceeded eight minutes. The next scheduled run will retry."}]}
        STATE.mkdir(parents=True, exist_ok=True)
        save_atomic(STATE / "service_status.json", json.dumps(status, indent=2).encode())
        print("Planner timed out; next retry remains scheduled.", flush=True)
        return 1
    finally:
        stop(child)


if __name__ == "__main__":
    raise SystemExit(run())
