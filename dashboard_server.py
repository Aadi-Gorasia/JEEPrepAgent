"""Private localhost dashboard for the JEEPrepAgent automation."""

import argparse
import json
import os
import re
import subprocess
import threading
import time as time_module
import urllib.request
import uuid
import pymupdf
from datetime import date, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

from study_workflow import (DEFAULT_ROOT, WORKFLOW_ROOT, baseline_reconciliation,
                            managed_packet_for_day, model_available, sample_paths, save_atomic,
                            workflow_location)
from material_catalog import load_catalog
from local_ollama import OllamaClient
from local_schedule import planning_context, study_overrides, validate_study_override

IST = ZoneInfo("Asia/Kolkata")
ASSISTANT_MODEL = "qwen2.5:3b"
ROOT = Path(__file__).resolve().parent
PAGE = ROOT / "dashboard" / "index.html"
PHONE_PAGE = ROOT / "phone" / "index.html"
ASSET_ROOT = ROOT / "dashboard" / "assets"
ASSET_NAMES = {"elbrus.jpg", "aconcagua.jpg", "everest.jpg", "kilimanjaro.jpg"}
AGENTS = ("com.aadigorasia.jeeprepagent.collector", "com.aadigorasia.jeeprepagent.workflow",
          "com.aadigorasia.jeeprepagent.review")
WORKFLOW_AGENT = AGENTS[1]
STATE_ROOT = DEFAULT_ROOT.parent / "Workflow State"
ACTION_STATE = STATE_ROOT / "dashboard_action.json"
REMOTE_CONFIG = STATE_ROOT / "dashboard_remote.json"
ACTION_LOCK = threading.Lock()


def mac_power_status() -> dict:
    """Report whether the local Mac can keep its overnight automation awake."""
    try:
        result = subprocess.run(["pmset", "-g", "batt"], text=True,
                                capture_output=True, timeout=2, check=False)
        text = result.stdout
        source = "AC" if "AC Power" in text else "battery" if "Battery Power" in text else "unknown"
        match = re.search(r"(\d{1,3})%", text)
        percent = int(match.group(1)) if match else None
        return {"source": source, "percent": percent,
                "charging": "charging" in text.lower(),
                "overnight_ready": source == "AC"}
    except (OSError, subprocess.TimeoutExpired):
        return {"source": "unknown", "percent": None, "charging": False,
                "overnight_ready": False}


def dashboard_allowed_origins() -> set[str]:
    """Return exact browser origins allowed to read the Mac dashboard over Tailscale."""
    try:
        data = json.loads(REMOTE_CONFIG.read_text())
        return {origin.rstrip("/") for origin in data.get("allowed_origins", [])
                if isinstance(origin, str) and origin.startswith("https://")}
    except (OSError, ValueError, TypeError):
        return set()


def local_doubt(question: str, workflow: Path, import_root: Path = DEFAULT_ROOT) -> str:
    """Ask local Ollama using current homework, backlog, tests, timetable and packet state."""
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        raise ValueError("Enter a study question of up to 2,000 characters.")
    context = assistant_context(workflow, import_root)
    query_lower = question.lower()
    exact = exact_workload_answer(query_lower, context)
    if exact:
        return exact
    subject_match = next((name for name, pattern in (
        ("Physics", r"\bphysics\b|\bphy\b"), ("Chemistry", r"\bchemistry\b|\bchem\b"),
        ("Mathematics", r"\bmaths?\b|\bmathematics\b|\bmath\b"))
        if re.search(pattern, query_lower)), None)
    backlog = context["backlog_examples"]
    context["backlog_examples"] = ([row for row in backlog if row["subject"] == subject_match][:8]
                                    if subject_match else backlog[:12])
    context["current_assignments"] = context["current_assignments"][:8]
    prompt = ("You are the student's private JEE workload assistant. Answer questions about current "
              "homework, the backlog, tests, timetable, packets and approved schedule requests using "
              "only the supplied local records. Distinguish assigned homework from test practice and "
              "from unmapped or unverified records. Never invent a deadline, chapter, completion state, "
              "or question count. If the records are incomplete, say exactly what is missing. You may "
              "explain how to submit a subject-focus request, but never claim a change was approved.\n\n"
              f"LOCAL STUDY RECORDS:\n{json.dumps(context, ensure_ascii=False)}\n\n"
              f"STUDENT QUESTION:\n{question.strip()}")
    result = OllamaClient().ask(model=ASSISTANT_MODEL, prompt=prompt,
                                schema={"type": "object", "properties": {"answer": {"type": "string"}},
                                        "required": ["answer"]}, timeout_s=75, max_predict=400)
    return result["answer"].strip()


def exact_workload_answer(question: str, context: dict) -> str | None:
    """Answer count and list questions directly from the indexed records."""
    question = question.lower()
    asks_test_date = (re.search(r"\b(test|exam|assessment|btest)\b", question)
                      and re.search(r"\b(do\s+i|will\s+i|when|next|upcoming|have\s+i|in\s+"
                                    r"(?:jan|january|feb|february|mar|march|apr|april|may|jun|june|"
                                    r"jul|july|aug|august|sep|september|oct|october|nov|november|dec|december))\b",
                                    question))
    if asks_test_date:
        months = {"jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3,
                  "march": 3, "apr": 4, "april": 4, "may": 5, "jun": 6,
                  "june": 6, "jul": 7, "july": 7, "aug": 8, "august": 8,
                  "sep": 9, "september": 9, "oct": 10, "october": 10,
                  "nov": 11, "november": 11, "dec": 12, "december": 12}
        wanted_month = next((n for label, n in months.items()
                             if re.search(rf"\b{re.escape(label)}\b", question)), None)
        dated = []
        for test in context.get("known_tests", []):
            try:
                test_day = date.fromisoformat(test["date"])
            except (KeyError, TypeError, ValueError):
                continue
            if wanted_month is None or test_day.month == wanted_month:
                dated.append((test_day, test))
        dated.sort(key=lambda item: item[0])
        if dated:
            rows, seen_dates = [], set()
            for test_day, test in dated:
                if test_day in seen_dates:
                    continue
                seen_dates.add(test_day)
                rows.append(f"{test.get('title') or 'Test'} on {test_day.strftime('%A')}, "
                            f"{test_day.day} {test_day.strftime('%B %Y')} "
                            f"(source: {test.get('source') or 'local timetable'})")
            return "Yes. Your indexed records show " + "; ".join(rows[:4]) + "."
        if wanted_month is not None:
            month = date(2000, wanted_month, 1).strftime("%B")
            return f"I found no dated test record for {month} in the indexed Telegram notices or personal timetable."
    subject = next((name for name, pattern in (
        ("Physics", r"\bphysics\b|\bphy\b"), ("Chemistry", r"\bchemistry\b|\bchem\b"),
        ("Mathematics", r"\bmaths?\b|\bmathematics\b|\bmath\b"))
        if re.search(pattern, question)), None)
    if re.search(r"\b(backlog|outstanding)\b", question) and not re.search(
            r"\b(should|clear|finish|plan|prioriti[sz]|schedule|reduce)\b", question):
        counts = context["backlog_by_subject"]
        total = context["backlog_count"]
        if subject:
            result = f"Your indexed {subject} backlog is {counts[subject]} assignment(s)."
            entries = [row for row in context["backlog_examples"] if row["subject"] == subject]
            if entries:
                result += " Recent indexed items: " + "; ".join(
                    f"{row['assigned']}: {row['assignment'][:150]} ({row['mapping']})" for row in entries[:5])
            return result
        return (f"Your indexed backlog is {total} assignment(s): "
                + ", ".join(f"{name} {counts[name]}" for name in ("Physics", "Chemistry", "Mathematics"))
                + f". These counts are from the Telegram plan dated {context.get('plan_as_of') or 'unknown'}.")
    asks_for_list = (re.search(r"\b(what|which|list|show)\b.*\b(homework|assignments?|packet)\b", question)
                     or re.search(r"\b(homework|assignments?)\b.*\b(what|have|list|show|current)\b", question))
    if asks_for_list and not re.search(r"\b(should|study|prioriti[sz]|recommend|priorities)\b", question):
        current = [row for row in context["current_assignments"]
                   if not subject or row["subject"] == subject]
        packets = [row for row in context["next_packets"]
                   if row.get("tasks") and (not subject or any(t.get("subject") == subject for t in row["tasks"]))]
        lines = []
        for row in current[:8]:
            lines.append(f"{row['assigned']} {row['subject']}: {row['assignment'][:220]} (mapping: {row['mapping']})")
        for packet in packets:
            tasks = [t for t in packet["tasks"] if not subject or t.get("subject") == subject]
            lines.append(f"{packet['date']} packet: " + "; ".join(
                f"{t.get('subject')}: {t.get('chapter') or t.get('assignment','')[:110]}" for t in tasks))
        return "Indexed current homework/packet records: " + (" | ".join(lines) if lines else
            "No current assignment is recorded for that filter. The Telegram index may still be syncing.")
    return None


def assistant_context(workflow: Path, import_root: Path) -> dict:
    """Bound and label the real local records available to the dashboard assistant."""
    planning = workflow / "Planning"
    try:
        plan = json.loads((planning / "Current Plan.json").read_text())
    except (OSError, ValueError):
        plan = {"date": None, "current": [], "backlog": [], "summary": {}}
    today = datetime.now(IST).date()
    packet_days = []
    for day in (today, today + timedelta(days=1)):
        packet = managed_packet_for_day(workflow, day)
        sidecar = packet.with_suffix(".json")
        try:
            manifest = json.loads(sidecar.read_text())
            packet_days.append({"date": day.isoformat(), "file": packet.name,
                                "tasks": [{"subject": t.get("subject"), "chapter": t.get("chapter"),
                                           "assignment": t.get("text", "")[:260]}
                                          for t in manifest.get("tasks", [])[:12]],
                                "questions": len(manifest.get("questions", [])),
                                "warnings": manifest.get("warnings", [])})
        except (OSError, ValueError, TypeError):
            packet_days.append({"date": day.isoformat(), "packet": "not published"})
    try:
        timetable = json.loads((import_root / "Planning" / "timetable_index.json").read_text())
        latest = timetable.get("latest_personal_timetable") or {}
        timetable_info = {"file": latest.get("filename"), "events": [
            event for event in latest.get("events", [])
            if today - timedelta(days=6) <= date.fromisoformat(event.get("date", "1900-01-01")) <=
            today + timedelta(days=120 if event.get("kind") == "test" else 14)
        ]}
    except (OSError, ValueError, TypeError):
        timetable_info = {"file": None, "events": []}
    try:
        telegram_tests = planning_context(import_root, today).get("telegram_test_notices", [])
    except (OSError, ValueError, TypeError):
        telegram_tests = []
    known_tests = [{"date": event.get("date"), "title": event.get("activity"),
                    "source": timetable_info.get("file"), "evidence": event.get("evidence")}
                   for event in timetable_info["events"] if event.get("kind") == "test"]
    known_tests.extend({"date": notice.get("deadline"), "title": notice.get("title"),
                        "source": "Telegram test notice", "evidence": notice.get("evidence")}
                       for notice in telegram_tests)
    known_tests = list({(row.get("date"), (row.get("title") or "").lower()): row
                        for row in known_tests if row.get("date")}.values())
    def describe(entries: list[dict], limit: int) -> list[dict]:
        return [{"assigned": entry.get("assigned"), "subject": entry.get("subject"),
                 "assignment": entry.get("text", "")[:320], "file": entry.get("source"),
                 "mapping": entry.get("mapping_state"), "module_matches": [
                     item.get("module") for item in entry.get("module_matches", [])[:2]],
                 "source_mix": {key: entry.get("balanced", {}).get(key) for key in
                                ("module_questions", "dpp_questions", "total_questions", "ready", "reason")}}
                for entry in entries[:limit]]
    try:
        approved = json.loads((planning / "Approved Schedule.json").read_text()).get(
            (today + timedelta(days=1)).isoformat(), {})
    except (OSError, ValueError, TypeError):
        approved = {}
    try:
        focus_request = json.loads((planning / "Focus Request.json").read_text())
    except (OSError, ValueError):
        focus_request = None
    return {"plan_as_of": plan.get("date"), "homework_counts": plan.get("summary", {}),
            "current_assignments": describe(plan.get("current", []), 10),
            "backlog_count": len(plan.get("backlog", [])),
            "backlog_by_subject": {subject: sum(row.get("subject") == subject for row in plan.get("backlog", []))
                                   for subject in ("Physics", "Chemistry", "Mathematics")},
            "backlog_examples": describe(plan.get("backlog", []), 18),
            "next_packets": packet_days, "week_timetable": timetable_info,
            "telegram_test_notices": telegram_tests, "known_tests": known_tests,
            "tomorrow_approved_schedule": approved, "subject_focus_request": focus_request}


def _ensure_unpublished(workflow: Path, day: date) -> None:
    folder = workflow / "Today’s Work" / day.isoformat()
    if any(path.suffix.lower() == ".pdf" for path in folder.glob("*.pdf")):
        raise ValueError("A packet already exists for this date; focus can only be set before planning.")


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def question_history_page(workflow: Path, *, search: str = "", subject: str = "",
                          offset: int = 0, limit: int = 60) -> dict:
    """Return a searchable, bounded page from the assigned-question ledger."""
    if offset < 0 or not 1 <= limit <= 100:
        raise ValueError("Question-history page must use a non-negative offset and 1–100 rows.")
    try:
        data = json.loads((workflow / "Planning" / "Asked Questions.json").read_text())
        rows = data.get("questions", []) if isinstance(data, dict) else []
    except (OSError, ValueError, TypeError):
        rows = []
    search = search.strip().casefold()
    filtered = [row for row in rows if isinstance(row, dict)
                and (not subject or row.get("subject") == subject)
                and (not search or search in " ".join(str(row.get(key, "")) for key in
                    ("first_assigned_day", "subject", "chapter", "source_file",
                     "source_page", "question_number")).casefold())]
    filtered.sort(key=lambda row: (str(row.get("first_assigned_day") or ""),
                                   str(row.get("subject") or ""),
                                   str(row.get("source_file") or ""),
                                   int(row.get("source_page") or 0),
                                   int(row.get("question_number") or 0)), reverse=True)
    return {"total": len(filtered), "offset": offset, "limit": limit,
            "rows": filtered[offset:offset+limit], "has_more": offset+limit < len(filtered)}


def chat_model_available(model: str = ASSISTANT_MODEL) -> tuple[bool, str]:
    """Check text-generation capability without requiring image/vision support."""
    try:
        request = urllib.request.Request("http://127.0.0.1:11434/api/show",
            data=json.dumps({"model": model}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=8) as response:
            capabilities = json.load(response).get("capabilities", [])
        if "completion" not in capabilities:
            return False, f"{model} does not report text-generation capability"
        return True, "ready"
    except (OSError, ValueError, KeyError, urllib.error.HTTPError) as exc:
        return False, f"Local assistant unavailable: {type(exc).__name__}: {exc}"


def request_focus(day: str, subject: str, mode: str, workflow: Path) -> dict:
    scheduled_day = date.fromisoformat(day)
    if scheduled_day < datetime.now(IST).date():
        raise ValueError("Choose today or a future date.")
    if subject not in {"Physics", "Chemistry", "Mathematics"}:
        raise ValueError("Choose Physics, Chemistry, or Mathematics.")
    if mode not in {"only", "prioritize"}:
        raise ValueError("Choose single-subject focus or balanced priority.")
    _ensure_unpublished(workflow, scheduled_day)
    request = {"requested_at": datetime.now(IST).isoformat(), "day": scheduled_day.isoformat(),
               "subject": subject, "mode": mode, "state": "pending_approval"}
    save_atomic(workflow / "Planning" / "Focus Request.json",
                json.dumps(request, indent=2, ensure_ascii=False).encode())
    return request


def approve_focus(day: str, workflow: Path) -> dict:
    scheduled_day = date.fromisoformat(day)
    if scheduled_day < datetime.now(IST).date():
        raise ValueError("Choose today or a future date.")
    _ensure_unpublished(workflow, scheduled_day)
    path = workflow / "Planning" / "Focus Request.json"
    request = json.loads(path.read_text()) if path.is_file() else {}
    if request.get("state") != "pending_approval" or request.get("day") != scheduled_day.isoformat():
        raise ValueError("Submit a subject-focus request for this date before approving it.")
    calendar_path = workflow / "Planning" / "Approved Schedule.json"
    calendar = json.loads(calendar_path.read_text()) if calendar_path.is_file() else {}
    settings = calendar.get(scheduled_day.isoformat(), {})
    settings.update({"focus_subjects": [request["subject"]], "focus_mode": request["mode"]})
    calendar[scheduled_day.isoformat()] = settings
    save_atomic(calendar_path, json.dumps(calendar, indent=2, ensure_ascii=False).encode())
    request.update(state="approved")
    save_atomic(path, json.dumps(request, indent=2, ensure_ascii=False).encode())
    return request


def save_adjustment_request(text: str, workflow: Path) -> dict:
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise ValueError("Enter an adjustment request of up to 2,000 characters.")
    request = {"requested_at": datetime.now(IST).isoformat(), "request": text.strip(), "state": "pending_approval"}
    path = workflow / "Planning" / "Adjustment Request.json"
    save_atomic(path, json.dumps(request, indent=2, ensure_ascii=False).encode())
    return request


def approve_adjustment(day: str, values: dict, workflow: Path) -> dict:
    scheduled_day = date.fromisoformat(day)
    if scheduled_day < datetime.now(IST).date():
        raise ValueError("Choose today or a future date.")
    _ensure_unpublished(workflow, scheduled_day)
    settings = validate_study_override(values)
    pending = workflow / "Planning" / "Adjustment Request.json"
    request = json.loads(pending.read_text()) if pending.exists() else {}
    if request.get("state") != "pending_approval":
        raise ValueError("Submit a schedule request before approving the confirmed times.")
    settings["approved_instruction"] = request["request"]
    path = workflow / "Planning" / "Approved Schedule.json"
    calendar = json.loads(path.read_text()) if path.exists() else {}
    previous = calendar.get(scheduled_day.isoformat(), {})
    for key in ("focus_subjects", "focus_mode"):
        if key in previous:
            settings[key] = previous[key]
    calendar[scheduled_day.isoformat()] = settings
    save_atomic(path, json.dumps(calendar, indent=2).encode())
    request.update(state="approved", day=scheduled_day.isoformat(), settings=settings)
    save_atomic(pending, json.dumps(request, indent=2, ensure_ascii=False).encode())
    return request


def run_workflow_now() -> dict:
    """Ask launchd to run one normal, guarded service pass immediately."""
    if manual_action_state().get("state") == "running":
        raise ValueError("A manual check or report is already running. Let it finish first.")
    if not launchd_state(WORKFLOW_AGENT).get("loaded"):
        raise ValueError("The workflow automation is not loaded. Reinstall it from the JEE Prep folder first.")
    domain = f"gui/{os.getuid()}/{WORKFLOW_AGENT}"
    result = subprocess.run(["launchctl", "kickstart", domain], capture_output=True,
                            text=True, timeout=5)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout or "launchd rejected the run request").strip())
    return {"state": "started", "agent": WORKFLOW_AGENT}


def manual_action_state() -> dict:
    state = _read_json(ACTION_STATE) or {"state": "idle"}
    if state.get("state") == "running":
        try:
            age = (datetime.now(IST) - datetime.fromisoformat(state["updated_at"])).total_seconds()
        except (KeyError, ValueError, TypeError):
            age = 999999
        if age > 30 * 60:
            state = {**state, "state": "failed", "stage": "Stopped unexpectedly",
                     "message": "The background action stopped responding. You can start it again."}
    return state


def _save_action(action_id: str, **updates) -> dict:
    state = _read_json(ACTION_STATE) or {}
    if state.get("id") != action_id:
        return state
    state.update(updates, updated_at=datetime.now(IST).isoformat())
    save_atomic(ACTION_STATE, json.dumps(state, indent=2, ensure_ascii=False).encode())
    return state


def start_manual_action(action: str, target_day: str | None = None) -> dict:
    if action not in {"check", "weekly_report", "generate_packet"}:
        raise ValueError("Choose a work check or weekly report.")
    requested_day = None
    if action == "generate_packet":
        try:
            requested_day = date.fromisoformat(target_day or "")
        except ValueError as exc:
            raise ValueError("Choose a valid date for the new packet.") from exc
        today = datetime.now(IST).date()
        if requested_day < today or requested_day > today + timedelta(days=60):
            raise ValueError("Choose today or a date within the next 60 days.")
    if launchd_state(WORKFLOW_AGENT).get("state") == "running":
        raise ValueError("The scheduled workflow is already using the local reviewer. Try again when it finishes.")
    if not ACTION_LOCK.acquire(blocking=False):
        raise ValueError("A dashboard check or report is already running.")
    prior = manual_action_state()
    if prior.get("state") == "running":
        ACTION_LOCK.release()
        raise ValueError("A dashboard check or report is already running.")
    action_id = uuid.uuid4().hex
    now = datetime.now(IST)
    state = {"id": action_id, "action": action, "day": requested_day.isoformat() if requested_day else None,
             "state": "running",
             "stage": "Starting", "message": "Preparing local study records…",
             "started_at": now.isoformat(), "updated_at": now.isoformat(), "progress": {}}
    save_atomic(ACTION_STATE, json.dumps(state, indent=2, ensure_ascii=False).encode())
    threading.Thread(target=_manual_action_worker, args=(action_id, action, requested_day),
                     name=f"jeeprep-dashboard-{action}", daemon=True).start()
    return state


def _manual_action_worker(action_id: str, action: str, requested_day: date | None = None) -> None:
    try:
        workflow = workflow_location()
        if action == "generate_packet":
            from local_pipeline import OllamaRoles, build_daily_packet
            from textbook_index import MODULES, build_index

            day = requested_day
            index_path = STATE_ROOT / "textbook_index.sqlite3"
            index_complete = STATE_ROOT / "index_complete.json"
            _save_action(action_id, stage="Checking the module index",
                         message=f"Preparing the {day.isoformat()} plan from your local records…")
            if not index_path.is_file() or not index_complete.is_file():
                _save_action(action_id, stage="Indexing modules",
                             message="Building the local module question index before planning…")
                indexed = build_index(DEFAULT_ROOT.parent / "Modules", index_path)
                expected = sum(map(len, MODULES.values()))
                if indexed.get("errors") or indexed.get("missing") or \
                        len(indexed.get("indexed", [])) + len(indexed.get("unchanged", [])) != expected:
                    raise ValueError("The module index is incomplete. Open Packet details → Local services for the missing files, then request this date again.")
                save_atomic(index_complete, json.dumps(indexed, indent=2).encode())
            _save_action(action_id, stage="Mapping homework and building packet",
                         message="Matching recent homework, DPPs, timetable and test revision…")
            result = build_daily_packet(
                DEFAULT_ROOT, day, workflow, index_path,
                OllamaRoles(), archive_root=STATE_ROOT)
            packet_path = result.get("packet")
            packet_exists = bool(packet_path and Path(packet_path).is_file())
            good_states = {"created", "existing", "recovered", "done"}
            success = result.get("state") in good_states and packet_exists
            if success:
                count = result.get("verified_question_count") or result.get("questions")
                if count is None:
                    sidecar = Path(result.get("sidecar", ""))
                    try:
                        count = len(json.loads(sidecar.read_text()).get("questions", []))
                    except (OSError, ValueError, TypeError):
                        count = None
                count_text = f" · {count} verified questions" if count is not None else ""
                state = "complete"
                message = f"{day.isoformat()} packet is ready{count_text}."
                if result.get("state") == "existing":
                    message = f"A packet for {day.isoformat()} already exists; it was preserved."
            else:
                state = "failed"
                issues = result.get("quality_issues", [])
                message = result.get("reason") or "; ".join(issues) or \
                    f"Packet generation stopped ({result.get('state', 'unknown state')})."
                if issues and result.get("reason"):
                    message += " Checks: " + " · ".join(str(issue) for issue in issues)
            _save_action(action_id, state=state, stage="Finished" if success else "Needs attention",
                         message=message, result=result, packet_day=day.isoformat(),
                         packet_url=f"/api/packet?day={day.isoformat()}" if success else None,
                         progress={})
        elif action == "check":
            _save_action(action_id, stage="Checking local image model",
                         message="Confirming the on-device reviewer is ready…")
            from local_ollama import OllamaClient
            from local_watcher import watch_day
            from nightly_service import _vision_ready
            from study_workflow import managed_packet_for_day

            now = datetime.now(IST)
            day = now.date()
            packet = managed_packet_for_day(workflow, day)
            if not packet.is_file():
                raise ValueError("There is no packet for today to check yet.")
            vision, reason = _vision_ready(STATE_ROOT, now, OllamaClient())
            if not vision:
                raise ValueError(f"The local image reviewer is not ready: {reason}")

            def progress(update: dict) -> None:
                if update.get("stage") == "reviewing":
                    _save_action(action_id, stage="Reviewing answers locally",
                                 message=f"Question {update['current_question']} of {update['total_questions']} · "
                                         f"{update.get('subject','')} · Q{update.get('number','')}",
                                 progress=update)

            result = {"state": "starting", "day": day.isoformat()}
            for attempt in range(3):
                _save_action(action_id, stage="Checking submitted work",
                             message="Verifying the saved packet and its question map…")
                result = watch_day(workflow, day, STATE_ROOT, datetime.now(IST),
                                   vision_ready=True, min_stable_seconds=0,
                                   force=True, progress_callback=progress)
                if result.get("state") != "waiting_for_stable_file":
                    break
                _save_action(action_id, stage="Waiting for iCloud sync",
                             message=f"Confirming the PDF is stable · check {attempt + 1} of 3")
                time_module.sleep(5)
            report = result.get("report")
            if not report:
                existing_report = workflow / "Report Card" / "Daily" / f"{day.isoformat()}.pdf"
                report = str(existing_report) if existing_report.is_file() else None
            summary = result.get("state", "Check finished").replace("_", " ")
            if report:
                summary += " · daily report saved"
            _save_action(action_id, state="complete", stage="Finished", message=summary,
                         result=result, report=report, progress={})
        else:
            from local_pipeline import OllamaRoles
            from local_weekly import weekly_report

            today = datetime.now(IST).date()
            sunday = today - timedelta(days=(today.weekday() + 1) % 7)
            _save_action(action_id, stage="Reading daily review records",
                         message=f"Collecting the seven-day record through {sunday.isoformat()}…")
            report = weekly_report(workflow, sunday, OllamaRoles())
            report_path = workflow / "Report Card" / "Weekly" / f"{sunday.isoformat()}.pdf"
            _save_action(action_id, state="complete", stage="Finished",
                         message=f"Weekly report generated · {report['days_with_reports']}/7 daily reports found",
                         result={"week_end": sunday.isoformat(),
                                 "days_with_reports": report["days_with_reports"],
                                 "questions_reviewed": report["total_reviewed_questions"]},
                         report=str(report_path), progress={})
    except Exception as exc:
        _save_action(action_id, state="failed", stage="Needs attention",
                     message=f"{type(exc).__name__}: {exc}", progress={})
    finally:
        ACTION_LOCK.release()


def launchd_state(label: str) -> dict:
    """Return a small, display-safe summary without changing launchd state."""
    domain = f"gui/{os.getuid()}/{label}"
    try:
        result = subprocess.run(["launchctl", "print", domain], text=True,
                                capture_output=True, timeout=1.5)
    except subprocess.TimeoutExpired:
        # A slow launchd query must not turn the entire dashboard status call
        # into a dropped HTTP response on the student's iPad.
        return {"label": label, "loaded": None, "state": "unknown",
                "detail": "system status check timed out"}
    except OSError as exc:
        return {"label": label, "loaded": None, "state": "unknown",
                "detail": f"system status check failed: {type(exc).__name__}"}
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
    packet = managed_packet_for_day(workflow, date.fromisoformat(day))
    working = workflow / "Working" / day / packet.name
    done = packet.parent / "Done" / packet.name
    report = workflow / "Report Card" / "Daily" / f"{day}.json"
    manifest = packet.with_suffix(".json")
    tasks = 0
    if manifest.is_file():
        try:
            tasks = len(json.loads(manifest.read_text())["tasks"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    return {"day": day, "packet": packet.is_file(), "done": done.is_file(),
            "working": working.is_file(), "reviewed": report.is_file(), "tasks": tasks,
            "filename": packet.name}


def receive_completed_packet(day_text: str, body: bytes, workflow: Path | None = None) -> dict:
    """Save an iPad-annotated PDF directly onto the Mac for nightly review."""
    try:
        day = date.fromisoformat(day_text)
    except (TypeError, ValueError) as exc:
        raise ValueError("Choose a valid packet date.") from exc
    if not body or len(body) > 50 * 1024 * 1024 or not body.startswith(b"%PDF-"):
        raise ValueError("Choose a PDF under 50 MB.")
    root = workflow_location(workflow)
    original = managed_packet_for_day(root, day)
    if not original.is_file():
        raise ValueError(f"There is no packet for {day.isoformat()} on this Mac yet.")
    try:
        with pymupdf.open(stream=body, filetype="pdf") as submitted, pymupdf.open(original) as source:
            if submitted.page_count != source.page_count:
                raise ValueError(f"The marked PDF has {submitted.page_count} pages; the packet has {source.page_count}.")
            pages = submitted.page_count
    except (pymupdf.FileDataError, RuntimeError) as exc:
        raise ValueError("The selected PDF could not be opened.") from exc
    destination = original.parent / "Done" / original.name
    destination.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if destination.exists():
        stamp = datetime.now(IST).strftime("%Y%m%d-%H%M%S")
        backup = destination.with_name(f"{destination.stem}.previous-{stamp}{destination.suffix}")
        destination.replace(backup)
    try:
        save_atomic(destination, body)
    except OSError:
        if backup and backup.exists():
            backup.replace(destination)
        raise
    return {"state": "received", "day": day.isoformat(), "pages": pages,
            "path": str(destination), "message": "Marked packet saved on the Mac for the nightly review."}


def week_timetable(import_root: Path, today: date) -> dict:
    """Return every dated row for the whole Monday–Sunday week, including past days."""
    start = today - timedelta(days=today.weekday())
    end = start + timedelta(days=6)
    try:
        index = json.loads((import_root / "Planning" / "timetable_index.json").read_text())
        timetable = index.get("latest_personal_timetable") or {}
    except (OSError, ValueError, TypeError):
        timetable = {}
    grouped = { (start + timedelta(days=i)).isoformat(): [] for i in range(7) }
    for event in timetable.get("events", []):
        try:
            event_day = date.fromisoformat(event["date"])
        except (KeyError, TypeError, ValueError):
            continue
        if start <= event_day <= end:
            grouped[event_day.isoformat()].append({**event, "source": timetable.get("filename")})
    try:
        context = planning_context(import_root, today)
        for test in context.get("telegram_test_notices", []):
            due = test.get("deadline")
            if due in grouped:
                grouped[due].append({"date": due, "kind": "test", "activity": test["title"],
                                     "start": None, "end": None,
                                     "topics": test.get("subjects", []), "source": "Telegram test notice"})
    except (OSError, ValueError, TypeError):
        pass
    days = []
    for day_text, events in grouped.items():
        events.sort(key=lambda event: (event.get("start") or "99:99", event.get("kind", "")))
        days.append({"date": day_text, "weekday": date.fromisoformat(day_text).strftime("%A"),
                     "today": day_text == today.isoformat(), "events": events})
    return {"start": start.isoformat(), "end": end.isoformat(),
            "source": timetable.get("filename"), "days": days}


def dashboard_status(import_root: Path = DEFAULT_ROOT, workflow_root: Path | None = None) -> dict:
    """Build the JSON document read by the browser; all inputs are read-only."""
    workflow = workflow_location(workflow_root)
    today = datetime.now(IST).date().isoformat()
    days = sorted((path.name for path in (workflow / "Today’s Work").glob("20??-??-??") if path.is_dir()), reverse=True)[:14]
    working = sorted((path.name for path in (workflow / "Working").glob("20??-??-??") if path.is_dir()), reverse=True)
    working_packets = []
    for day in working:
        try:
            packet = managed_packet_for_day(workflow, date.fromisoformat(day))
        except ValueError:
            continue
        path = workflow / "Working" / day / packet.name
        if path.is_file():
            working_packets.append({"day": day, "path": str(path), "filename": path.name})
    active_today = managed_packet_for_day(workflow, date.fromisoformat(today))
    today_working = workflow / "Working" / today / active_today.name
    today_done = active_today.parent / "Done" / active_today.name
    displayed_packet = next((path for path in (today_working, today_done, active_today) if path.is_file()),
                            active_today)
    packet_folder = ("Working" if displayed_packet == today_working else
                     "Done" if displayed_packet == today_done else "Today’s Work")
    sample_pdf, sample_json, sample_status = sample_paths(workflow)
    model_ok, model_detail = model_available("http://127.0.0.1:11434", "gemma4:12b-mlx")
    assistant_ok, assistant_detail = chat_model_available(ASSISTANT_MODEL)
    catalog = load_catalog()
    schedule = planning_context(import_root, datetime.now(IST).date())
    schedule["approved_schedule"] = study_overrides(workflow, datetime.now(IST).date())
    plan_file = workflow / "Planning" / "Current Plan.json"
    try:
        plan = json.loads(plan_file.read_text())
    except (OSError, ValueError):
        plan = {"current": [], "backlog": [], "summary": {}}
    # The on-disk backlog planner is a separate queue from the published
    # assignment. Report today's actual task count from the active packet so
    # the dashboard cannot claim "Current: 0" while a packet is ready.
    today_manifest = active_today.with_suffix(".json")
    packet_data = {}
    try:
        packet_data = json.loads(today_manifest.read_text())
        today_tasks = len(packet_data.get("tasks", []))
    except (OSError, ValueError, TypeError):
        today_tasks = 0
    question_counts = {}
    for question in packet_data.get("questions", []):
        task_id = question.get("task_id")
        if task_id:
            question_counts[task_id] = question_counts.get(task_id, 0) + 1
    packet_tasks = [{"id": task.get("id"), "subject": task.get("subject"),
                     "chapter": task.get("chapter"), "text": task.get("text"),
                     "status": task.get("status"), "questions": question_counts.get(task.get("id"), 0),
                     "unresolved": task.get("unresolved", []), "fallback": task.get("fallback")}
                    for task in packet_data.get("tasks", [])]
    packet_by_subject = {}
    for task in packet_tasks:
        subject = task.get("subject") or "Unclassified"
        if task.get("questions", 0):
            packet_by_subject[subject] = packet_by_subject.get(subject, 0) + task["questions"]
    backlog_items = sorted(plan.get("backlog", []),
                           key=lambda row: str(row.get("assigned") or ""), reverse=True)[:12]
    trace_file = workflow / "Planning" / "Packet Trace.json"
    try:
        packet_trace = json.loads(trace_file.read_text())
    except (OSError, ValueError):
        packet_trace = None
    try:
        asked_questions = json.loads((workflow / "Planning" / "Asked Questions.json").read_text())
        asked_rows = asked_questions.get("questions", []) if isinstance(asked_questions, dict) else []
    except (OSError, ValueError, TypeError):
        asked_rows = []
    asked_counts = {}
    for row in asked_rows:
        if not isinstance(row, dict):
            continue
        subject = row.get("subject") or "Unclassified"
        asked_counts[subject] = asked_counts.get(subject, 0) + 1
    # Each worker has its own status file. Prefer the planner's status so a
    # review tick cannot overwrite or hide a packet build that is still running.
    try:
        latest_run = json.loads((STATE_ROOT / "planner_status.json").read_text())
    except (OSError, ValueError):
        try:
            latest_run = json.loads((STATE_ROOT / "service_status.json").read_text())
        except (OSError, ValueError):
            latest_run = None
    try:
        vision = json.loads((STATE_ROOT / "vision_status.json").read_text())
        checked_at = datetime.fromisoformat(vision["checked_at"])
        vision_fresh = (datetime.now(IST) - checked_at).total_seconds() < 7 * 86400
        vision_ready = vision.get("model") == "gemma4:12b-mlx" and vision.get("ready") is True and vision_fresh
        vision_detail = ("real image-reading check passed" if vision_ready else
                         "image-reading check is missing, failed, or older than seven days")
    except (OSError, ValueError, KeyError, TypeError):
        vision_ready, vision_detail = False, "real image-reading check has not passed"
    return {
        "updated_at": datetime.now(IST).isoformat(),
        "today": today,
        "power": mac_power_status(),
        "baseline": baseline_reconciliation(import_root),
        "agents": [launchd_state(label) for label in AGENTS],
        "local_model": {"ready": model_ok, "detail": model_detail},
        "assistant_model": {"ready": assistant_ok, "model": ASSISTANT_MODEL,
                            "detail": assistant_detail},
        "vision_review": {"ready": vision_ready, "detail": vision_detail},
        "sample": {"packet": sample_pdf.is_file(), "provenance": sample_json.is_file(), "status": sample_status.is_file()},
        "catalog": {"modules": len(catalog.get("modules", [])), "generated_at": catalog.get("generated_at")},
        "planning": {"current": today_tasks, "backlog": len(plan["backlog"]),
                     "by_subject": plan["summary"], "as_of": plan.get("date"),
                     "backlog_items": backlog_items,
                     "updated": str(plan_file) if plan_file.is_file() else None},
        "packet_summary": {"exists": active_today.is_file(), "day": today,
                           "questions": len(packet_data.get("questions", [])),
                           "pages": packet_data.get("packet_pages"),
                           "tasks": packet_tasks, "questions_by_subject": packet_by_subject,
                           "warnings": packet_data.get("warnings", [])},
        "schedule": schedule,
        "week_timetable": week_timetable(import_root, datetime.now(IST).date()),
        "focus_request": _read_json(workflow / "Planning" / "Focus Request.json"),
        "packet_trace": packet_trace,
        "question_history": {"count": len(asked_rows), "by_subject": asked_counts,
                             "recent": list(reversed(asked_rows[-30:]))},
        "latest_run": latest_run,
        "manual_action": manual_action_state(),
        "days": [day_state(workflow, day) for day in days],
        "working_days": working,
        "working_packets": working_packets,
        "paths": {"workflow": str(workflow),
                  "today_packet": str(displayed_packet),
                  "packet_filename": active_today.name, "packet_folder": packet_folder},
    }


class DashboardHandler(BaseHTTPRequestHandler):
    def _cors_headers(self) -> None:
        origin = self.headers.get("Origin", "").rstrip("/")
        if origin and origin in dashboard_allowed_origins():
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._reply(PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path in ("/phone", "/phone/", "/phone/index.html"):
            self._reply(PHONE_PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path.startswith("/assets/"):
            asset_name = path.removeprefix("/assets/")
            if asset_name not in ASSET_NAMES:
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            asset = ASSET_ROOT / asset_name
            if not asset.is_file():
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._reply(asset.read_bytes(), "image/jpeg")
        elif path == "/health":
            self._reply(json.dumps({"ok": True, "service": "JEEPrepAgent dashboard"}).encode(),
                        "application/json; charset=utf-8")
        elif path == "/api/status":
            try:
                payload = json.dumps(dashboard_status(), ensure_ascii=False).encode()
                self._reply(payload, "application/json; charset=utf-8")
            except Exception as exc:
                # Keep status-service errors as an explicit HTTP response; a
                # handler traceback otherwise looks exactly like a dead server
                # to Safari on the iPad.
                payload = json.dumps({"error": "Dashboard status is temporarily unavailable",
                                      "detail": f"{type(exc).__name__}: {exc}"}).encode()
                self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self._cors_headers()
                self.end_headers()
                self.wfile.write(payload)
        elif path == "/api/question-history":
            query = parse_qs(urlparse(self.path).query)
            try:
                result = question_history_page(
                    workflow_location(), search=query.get("search", [""])[0],
                    subject=query.get("subject", [""])[0],
                    offset=int(query.get("offset", ["0"])[0]),
                    limit=int(query.get("limit", ["60"])[0]))
            except ValueError as exc:
                self.send_error(HTTPStatus.BAD_REQUEST, str(exc)); return
            self._reply(json.dumps(result, ensure_ascii=False).encode(), "application/json; charset=utf-8")
        elif path == "/api/packet":
            query = parse_qs(urlparse(self.path).query)
            try:
                day_text = date.fromisoformat(query.get("day", [""])[0]).isoformat()
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid packet date"); return
            packet = managed_packet_for_day(workflow_location(), date.fromisoformat(day_text))
            if not packet.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "The packet PDF is not available on this Mac"); return
            body = packet.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'inline; filename="{packet.name}"')
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self._cors_headers()
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/report":
            query = parse_qs(urlparse(self.path).query)
            kind, day_text = query.get("kind", [""])[0], query.get("day", [""])[0]
            if kind not in {"daily", "weekly"}:
                self.send_error(HTTPStatus.BAD_REQUEST, "Unknown report type"); return
            try:
                day_text = date.fromisoformat(day_text).isoformat()
            except ValueError:
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid report date"); return
            report = workflow_location() / "Report Card" / ("Daily" if kind == "daily" else "Weekly") / f"{day_text}.pdf"
            if not report.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Report PDF is not available"); return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", f'inline; filename="{report.name}"')
            self.send_header("Cache-Control", "no-store")
            self._cors_headers()
            body = report.read_bytes()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        try:
            length = int(self.headers.get("Content-Length", "0"))
            workflow = workflow_location()
            if urlparse(self.path).path == "/api/completed-packet":
                if length <= 0 or length > 50 * 1024 * 1024:
                    raise ValueError("Choose a PDF under 50 MB.")
                query = parse_qs(urlparse(self.path).query)
                payload = receive_completed_packet(query.get("day", [""])[0],
                                                   self.rfile.read(length), workflow)
                self._reply(json.dumps(payload, ensure_ascii=False).encode(),
                            "application/json; charset=utf-8")
                return
            data = json.loads(self.rfile.read(length))
            if self.path == "/api/doubt":
                payload = {"answer": local_doubt(data.get("question", ""), workflow, DEFAULT_ROOT)}
            elif self.path == "/api/adjustment":
                payload = save_adjustment_request(data.get("request", ""), workflow)
            elif self.path == "/api/adjustment/approve":
                payload = approve_adjustment(data.get("day", ""), data.get("settings"), workflow)
            elif self.path == "/api/focus/request":
                payload = request_focus(data.get("day", ""), data.get("subject", ""),
                                        data.get("mode", ""), workflow)
            elif self.path == "/api/focus/approve":
                payload = approve_focus(data.get("day", ""), workflow)
            elif self.path == "/api/run-now":
                payload = run_workflow_now()
            elif self.path == "/api/manual/check":
                payload = start_manual_action("check")
            elif self.path == "/api/manual/weekly-report":
                payload = start_manual_action("weekly_report")
            elif self.path == "/api/manual/generate-packet":
                payload = start_manual_action("generate_packet", data.get("day"))
            else:
                self.send_error(HTTPStatus.NOT_FOUND); return
            self._reply(json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")
        except (ValueError, OSError, KeyError, json.JSONDecodeError, urllib.error.URLError) as exc:
            self.send_response(HTTPStatus.BAD_REQUEST)
            self._cors_headers()
            self.end_headers(); self.wfile.write(json.dumps({"error": str(exc)}).encode())

    def do_OPTIONS(self) -> None:  # noqa: N802
        origin = self.headers.get("Origin", "").rstrip("/")
        if origin not in dashboard_allowed_origins():
            self.send_error(HTTPStatus.FORBIDDEN, "Dashboard origin is not allowed")
            return
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors_headers()
        self.send_header("Access-Control-Max-Age", "600")
        self.end_headers()

    def _reply(self, body: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self._cors_headers()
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
