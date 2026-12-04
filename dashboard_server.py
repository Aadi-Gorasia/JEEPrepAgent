"""Private localhost dashboard for the JEEPrepAgent automation."""

import argparse
import json
import os
import subprocess
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from study_workflow import (DEFAULT_ROOT, ICLOUD_WORKFLOW_ROOT, baseline_reconciliation,
                            model_available, sample_paths, workflow_location)
from material_catalog import load_catalog

IST = ZoneInfo("Asia/Kolkata")
ROOT = Path(__file__).resolve().parent
PAGE = ROOT / "dashboard" / "index.html"
AGENTS = ("com.aadigorasia.jeeprepagent.collector", "com.aadigorasia.jeeprepagent.workflow")


def launchd_state(label: str) -> dict:
    """Return a small, display-safe summary without changing launchd state."""
    domain = f"gui/{os.getuid()}/{label}"
    result = subprocess.run(["launchctl", "print", domain], text=True, capture_output=True, timeout=3)
    if result.returncode:
        return {"label": label, "loaded": False, "detail": "not loaded"}
    text = result.stdout
    state = next((line.split("=", 1)[1].strip() for line in text.splitlines()
                  if line.strip().startswith("state =")), "unknown")
    exit_code = next((line.split("=", 1)[1].strip() for line in text.splitlines()
                      if line.strip().startswith("last exit code =")), None)
    runs = next((line.split("=", 1)[1].strip() for line in text.splitlines()
                 if line.strip().startswith("runs =")), None)
    return {"label": label, "loaded": True, "state": state, "last_exit_code": exit_code, "runs": runs}


def day_state(workflow: Path, day: str) -> dict:
    root = workflow / "Today’s Work" / day
    packet = root / "Homework Packet.pdf"
    done = root / "Done" / "Homework Packet.pdf"
    report = workflow / "Report Card" / "Daily" / f"{day}.json"
    manifest = packet.with_suffix(".json")
    tasks = 0
    if manifest.is_file():
        try:
            tasks = len(json.loads(manifest.read_text())["tasks"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return {"day": day, "packet": packet.is_file(), "done": done.is_file(), "reviewed": report.is_file(), "tasks": tasks}


def dashboard_status(import_root: Path = DEFAULT_ROOT, workflow_root: Path | None = None) -> dict:
    """Build the JSON document read by the browser; all inputs are read-only."""
    workflow = workflow_location(workflow_root)
    today = datetime.now(IST).date().isoformat()
    days = sorted((path.name for path in (workflow / "Today’s Work").glob("20??-??-??") if path.is_dir()), reverse=True)[:14]
    working = sorted((path.name for path in (workflow / "Working").glob("20??-??-??") if path.is_dir()), reverse=True)
    sample_pdf, sample_json, sample_status = sample_paths(workflow)
    model_ok, model_detail = model_available("http://127.0.0.1:11434", "gemma4:12b-mlx")
    catalog = load_catalog()
    plan_file = workflow / "Planning" / "Current Plan.json"
    try:
        plan = json.loads(plan_file.read_text())
    except (OSError, ValueError):
        plan = {"current": [], "backlog": [], "summary": {}}
    return {
        "updated_at": datetime.now(IST).isoformat(),
        "today": today,
        "baseline": baseline_reconciliation(import_root),
        "agents": [launchd_state(label) for label in AGENTS],
        "local_model": {"ready": model_ok, "detail": model_detail},
        "sample": {"packet": sample_pdf.is_file(), "provenance": sample_json.is_file(), "status": sample_status.is_file()},
        "catalog": {"modules": len(catalog.get("modules", [])), "generated_at": catalog.get("generated_at")},
        "planning": {"current": len(plan["current"]), "backlog": len(plan["backlog"]), "by_subject": plan["summary"], "updated": str(plan_file) if plan_file.is_file() else None},
        "days": [day_state(workflow, day) for day in days],
        "working_days": working,
        "paths": {"workflow": str(workflow), "today_packet": str(workflow / "Today’s Work" / today / "Homework Packet.pdf")},
    }


class DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._reply(PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/status":
            self._reply(json.dumps(dashboard_status(), ensure_ascii=False).encode(), "application/json; charset=utf-8")
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def _reply(self, body: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="Keep 127.0.0.1 to expose status only on this Mac.")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    print(f"JEEPrepAgent dashboard: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
