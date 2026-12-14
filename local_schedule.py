"""Local timetable discovery and evidence-first schedule extraction."""

from __future__ import annotations

import json
import re
import sqlite3
import zipfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from xml.etree import ElementTree

import pymupdf

from study_workflow import Item, IST, items_from_manifest, save_atomic

NOTICE = re.compile(r"\b(time\s*table|timetable|class\s+schedule)\b", re.I)
TIMETABLE_NAME = re.compile(r"\b(timetable|time.?table|offline.?tt|doubt.?tt|wizards|batch.?tt)\b", re.I)
TABLE_EVENT_SCHEMA = {"type": "object", "properties": {"events": {"type": "array", "items": {
    "type": "object", "properties": {
        "date": {"type": "string"}, "kind": {"type": "string", "enum": ["class", "test", "no_class", "other"]},
        "activity": {"type": "string"}, "start": {"type": "string"},
        "end": {"type": "string"}, "evidence": {"type": "string"},
    }, "required": ["date", "kind", "activity", "start", "end", "evidence"]
}}}, "required": ["events"]}
DATE_PATTERN = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?[\s./-]+([A-Za-z]{3,9})[\s,./-]+(\d{2,4})\b"
    r"|\b(\d{1,2})[-/]([A-Za-z]{3})[-/](\d{2})\b", re.I)
TIME_PATTERN = re.compile(
    r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:-|to|–|—)\s*"
    r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", re.I)

STUDY_AVAILABILITY = {
    "timezone": "Asia/Kolkata",
    "daily_core": [{"start": "03:00", "end": "06:00"}],
    "optional_evening_minutes": 60,
    "optional_evening_start": None,
    "outside_windows": "blocked",
}


def _date_from_line(value: str) -> date | None:
    match = DATE_PATTERN.search(value)
    if not match:
        return None
    if match.group(1):
        day, month, year = int(match.group(1)), match.group(2), int(match.group(3))
    else:
        day, month, year = int(match.group(4)), match.group(5), int(match.group(6))
    if year < 100:
        year += 2000
    for fmt in ("%B", "%b"):
        try:
            parsed_month = datetime.strptime(month.title(), fmt).month
            return date(year, parsed_month, day)
        except ValueError:
            continue
    return None


def _time_range(value: str) -> tuple[str, str] | None:
    match = TIME_PATTERN.search(value)
    if not match:
        return None

    def normalize(hour: str, minute: str | None, meridiem: str) -> str:
        h = int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0)
        return f"{h:02d}:{int(minute or 0):02d}"

    return normalize(match.group(1), match.group(2), match.group(3) or match.group(6)), normalize(
        match.group(4), match.group(5), match.group(6)
    )


def _file_text(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        with pymupdf.open(path) as pdf:
            return "\n".join(page.get_text() for page in pdf)[:60000]
    if suffix == ".docx":
        with zipfile.ZipFile(path) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        return "\n".join(" ".join(node.itertext()) for node in root.findall(".//w:p", ns))[:60000]
    return ""


def _events_from_text(text: str, *, batch_title: str, sent_at: datetime) -> list[dict]:
    lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]
    heading = " ".join(lines[:12])
    default_times = _time_range(heading)
    events: list[dict] = []
    for index, line in enumerate(lines):
        event_day = _date_from_line(line)
        if not event_day:
            continue
        following = lines[index + 1:index + 4]
        # Timetable tables commonly place date, weekday, and lecture in three rows.
        while following and re.fullmatch(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)(?:day)?", following[0], re.I):
            following = following[1:]
        activity = following[0].strip(" -") if following else ""
        # Retain a wrapped label only when the next line is not another dated row.
        if len(activity) < 8 and len(following) > 1 and not _date_from_line(following[1]):
            activity = (activity + " " + following[1]).strip()
        # When a table has a blank activity cell, the next row's date can be
        # mistaken for a class label. Keep that date attached to its own row.
        if not activity or re.fullmatch(r"\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}", activity):
            continue
        is_test = bool(re.search(
            r"\b(test|exam|assessment|b\s*\.?\s*test)\b|\bbtest\b|\bgrand\s+btest\b",
            activity, re.I))
        times = _time_range(activity) or default_times
        if is_test:
            kind = "test"
        elif re.search(r"\b(no\s+class|holiday|off)\b", activity, re.I) or activity == "-":
            kind = "no_class"
        else:
            kind = "class"
        events.append({
            "date": event_day.isoformat(), "kind": kind, "activity": activity[:180],
            "start": times[0] if times else None, "end": times[1] if times else None,
            "evidence": line + " | " + activity[:180],
        })
    # Table PDFs can repeat a date in headers/footers; preserve one record per date and row.
    unique = {(entry["date"], entry["kind"], entry["activity"]): entry for entry in events}
    return sorted(unique.values(), key=lambda entry: (entry["date"], entry["kind"], entry["activity"]))


def _vision_events(path: Path, notice: str = "") -> list[dict]:
    """Read scanned timetable pages with the local vision model; never use a cloud API."""
    from local_ollama import OllamaClient

    client = OllamaClient()
    events = []
    with pymupdf.open(path) as document:
        for page_number, page in enumerate(list(document)[:8], 1):
            image = page.get_pixmap(matrix=pymupdf.Matrix(.85, .85), alpha=False).tobytes("png")
            prompt = (
                "Read this timetable image. Extract only rows whose date and activity are visible. "
                "Use ISO YYYY-MM-DD dates, 24-hour HH:MM times or empty strings if absent. "
                "Classify test/exam rows as test. Do not infer omitted rows, dates, or a student batch. "
                "Include a short exact visible evidence phrase for each event; omit ambiguous rows.\n"
                + json.dumps({"filename": path.name, "telegram_notice": notice[:500],
                              "page": page_number}, ensure_ascii=False))
            result = client.ask(model="gemma4:12b-mlx", prompt=prompt,
                               schema=TABLE_EVENT_SCHEMA, images=[image],
                               timeout_s=180, max_predict=1000)
            for row in result.get("events", []):
                try:
                    event_date = date.fromisoformat(row["date"])
                except (ValueError, TypeError):
                    continue
                start = row.get("start", "")
                end = row.get("end", "")
                if start and not re.fullmatch(r"\d{2}:\d{2}", start):
                    start = ""
                if end and not re.fullmatch(r"\d{2}:\d{2}", end):
                    end = ""
                evidence = re.sub(r"\s+", " ", row.get("evidence", "")).strip()[:240]
                if not evidence or not row.get("activity", "").strip():
                    continue
                events.append({"date": event_date.isoformat(), "kind": row["kind"],
                               "activity": row["activity"][:180], "start": start or None,
                               "end": end or None, "evidence": evidence,
                               "extraction": "local_vision"})
    return events


def _candidate_attachments(items: list[Item]) -> list[tuple[Item, str, str]]:
    notices = [item for item in items if NOTICE.search(item.text)]
    attached: list[tuple[Item, str, str]] = []
    seen_paths = set()
    for file_item in items:
        if (not file_item.path or not file_item.path.is_file()
                or file_item.path.suffix.lower() not in {".pdf", ".docx", ".png", ".jpg", ".jpeg", ".webp"}):
            continue
        resolved_path = str(file_item.path.resolve())
        if resolved_path in seen_paths:
            continue
        seen_paths.add(resolved_path)
        filename_hint = bool(TIMETABLE_NAME.search(file_item.source_name + " " + file_item.path.name))
        companions = [notice for notice in notices if notice.chat_id == file_item.chat_id
                      and abs((notice.sent - file_item.sent).total_seconds()) <= 20 * 60]
        if not filename_hint and not companions:
            continue
        try:
            text = _file_text(file_item.path)
        except (OSError, RuntimeError, ValueError, zipfile.BadZipFile):
            continue
        notice_text = max(companions, key=lambda item: item.sent).text if companions else ""
        if not (filename_hint or NOTICE.search(text[:5000]) or NOTICE.search(notice_text)):
            continue
        attached.append((file_item, text, notice_text))
    # Prefer personal cohort timetables; generic doubt-center grids are not the student's class plan.
    return attached


def index_timetables(import_root: Path, *, now: datetime | None = None) -> dict:
    """Inspect newly downloaded timetable PDFs and persist their dated events."""
    now = (now or datetime.now(IST)).astimezone(IST)
    items = items_from_manifest(import_root)
    candidates = _candidate_attachments(items)
    records = []
    old_index_path = import_root / "Planning" / "timetable_index.json"
    try:
        old_records = json.loads(old_index_path.read_text()).get("sources", [])
    except (OSError, ValueError):
        old_records = []
    old_by_hash = {entry.get("sha256"): entry for entry in old_records if entry.get("sha256")}
    for item, text, notice in candidates:
        file_hash = _sha256(item.path)
        prior = old_by_hash.get(file_hash)
        if prior:
            # Reparse text-backed timetables after parser changes so a cached
            # misclassification (for example BTest as a class) is corrected.
            reparsed_events = _events_from_text(text, batch_title="", sent_at=item.sent)
            if reparsed_events:
                records.append({**prior, "events": reparsed_events, "extraction": "text",
                                "last_attempt": now.isoformat(), "status": "indexed"})
                continue
            last_attempt = prior.get("last_attempt")
            retry_due = not last_attempt or now - datetime.fromisoformat(last_attempt) >= timedelta(hours=6)
            if not (str(prior.get("extraction", "")).startswith("vision_pending") and retry_due):
                records.append(prior)
                continue
        title = " ".join(text.splitlines()[:12])
        identity = " ".join((title, item.source_name, item.path.name, notice)).replace("_", " ")
        personalized = bool(re.search(r"\b(wizards|C28\s+Aundh\s+Afternoon)\b", identity, re.I)
                            and (_time_range(title) or _time_range(identity)))
        # “Offline Doubt TT” is a directory-wide availability grid, not personal classes.
        event_list = _events_from_text(text, batch_title=title, sent_at=item.sent)
        extraction_status = "text"
        if not event_list:
            try:
                event_list = _vision_events(item.path, notice)
                extraction_status = "local_vision" if event_list else "no_dated_rows"
            except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
                extraction_status = f"vision_pending:{type(exc).__name__}"
        if not personalized:
            event_list = [event for event in event_list if event["kind"] == "test"]
        records.append({
            "message_id": item.key, "sent_at": item.sent.isoformat(),
            "filename": item.source_name or item.path.name, "path": str(item.path),
            "sha256": file_hash, "notice": notice[:500],
            "batch": title[:250], "personalized": personalized,
            "events": event_list,
            "extraction": extraction_status,
            "last_attempt": now.isoformat(),
            "status": "indexed" if event_list else "needs_review_no_dated_rows",
        })
    records.sort(key=lambda record: (record["sent_at"], record["message_id"]), reverse=True)
    # Telegram archives often mirror the same announcement into several chats.
    # Keep one indexed copy per exact file content while preserving newer revisions.
    deduplicated = []
    seen_hashes = set()
    for record in records:
        if record["sha256"] in seen_hashes:
            continue
        seen_hashes.add(record["sha256"])
        deduplicated.append(record)
    records = deduplicated
    # Keep every discovered version for provenance; consumer selects the newest valid personal one.
    payload = {
        "updated_at": now.isoformat(), "timezone": "Asia/Kolkata",
        "study_availability": STUDY_AVAILABILITY,
        "sources": records,
        "latest_personal_timetable": next((record for record in records
                                           if record["personalized"] and record["events"]), None),
            "scan": {"files_considered": len(candidates), "timetable_files_found": len(records),
                     "new_files_parsed": sum(1 for record in records if record.get("sha256") not in old_by_hash)},
    }
    destination = import_root / "Planning" / "timetable_index.json"
    save_atomic(destination, json.dumps(payload, indent=2, ensure_ascii=False).encode())
    return {"index": str(destination), **payload["scan"],
            "latest_personal": payload["latest_personal_timetable"].get("filename")
            if payload["latest_personal_timetable"] else None}


def planning_context(import_root: Path, day: date, items: list[Item] | None = None) -> dict:
    """Build the small schedule/test payload used by Ollama's daily task ranking."""
    index_path = import_root / "Planning" / "timetable_index.json"
    try:
        index = json.loads(index_path.read_text())
    except (OSError, ValueError):
        # Status/dashboard reads stay read-only. The collector performs the scan;
        # nightly packet generation can explicitly refresh before asking us.
        index = {"sources": [], "study_availability": STUDY_AVAILABILITY,
                 "latest_personal_timetable": None}
    timetable = index.get("latest_personal_timetable")
    upcoming = []
    # Only class events from the latest personal batch timetable are actionable.
    # Other retained timetable PDFs may be old or center-wide doubt grids.
    timetable_sources = [timetable] if timetable else []
    for source in timetable_sources:
        for event in source.get("events", []):
            try:
                event_date = date.fromisoformat(event["date"])
            except (ValueError, KeyError, TypeError):
                continue
            horizon_days = 120 if event.get("kind") == "test" else 14
            if day <= event_date <= day + timedelta(days=horizon_days):
                activity = event.get("activity", "").strip()
                if re.fullmatch(r"\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}", activity):
                    continue
                match = re.fullmatch(r"([PCM])\d+[a-z]?", activity, re.I)
                named = re.search(r"\b(Physics|Chemistry|Mathematics|Maths)\b", activity, re.I)
                subject = ({"P": "Physics", "C": "Chemistry", "M": "Mathematics"}[match[1].upper()]
                           if match else named[1].title() if named else None)
                if subject == "Maths":
                    subject = "Mathematics"
                explicit = re.match(r"^(Physics|Chemistry|Mathematics|Maths)\s*:\s*(.+)$", activity, re.I)
                upcoming.append({**event, "subject": subject, "chapter": explicit[2] if explicit else None,
                                 "source": source.get("filename"),
                                 "personalized": source.get("personalized", False)})
    if items is not None:
        notices = items
    else:
        try:
            notices = items_from_manifest(import_root)
        except (OSError, sqlite3.Error):
            notices = []
    test_notices = []
    test_re = re.compile(r"\bweekly\s+test\s*[-#]?\s*\d+|\b(?:grand\s+)?b\s*\.?\s*test\b|\bbtest\b", re.I)
    for item in notices:
        match = test_re.search(item.text)
        if not match:
            continue
        # Bind the date to the test sentence. A timetable's overall coverage
        # range ("from Dec 7 to Jan 3") is not itself proof of a test date.
        escaped_test = re.escape(match.group(0))
        test_clause = re.search(
            escaped_test + r"[^.\n]{0,140}?(?:scheduled\s+for|will\s+be\s+held\s+on|is\s+on|on)\s+"
            r"(?:Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday)?\s*,?\s*"
            r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\s+\d{4})", item.text, re.I)
        date_match = (re.search(r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\s+\d{4})",
                                test_clause.group(1), re.I) if test_clause else None)
        if not date_match:
            # Weekly-test notices often state a window; its closing date is
            # the assessment deadline.
            date_match = re.search(
                r"\bto\s+(?:\d{1,2}:\d{2}\s*(?:am|pm)\s+(?:of\s+)?)?"
                r"(\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\s+\d{4})", item.text, re.I)
        if not date_match:
            continue
        try:
            date_value = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", date_match.group(1), flags=re.I)
            month_format = "%d %b %Y" if len(date_value.split()[1]) <= 3 else "%d %B %Y"
            deadline = datetime.strptime(date_value, month_format).date()
        except ValueError:
            continue
        if not day <= deadline <= day + timedelta(days=30):
            continue
        subjects = []
        for line in item.text.splitlines():
            topic = re.search(r"(?:→|[-•])\s*(Physics|Chemistry|Maths|Mathematics)\s*:\s*([^\n]+)", line, re.I)
            if topic:
                subjects.append({"subject": topic.group(1), "topic": topic.group(2).strip()})
        test_notices.append({"title": match.group(0), "deadline": deadline.isoformat(),
                             "subjects": subjects, "telegram_id": item.key,
                             "evidence": date_match.group(1)})
    # De-duplicate mirrored announcements from multiple Telegram chats.
    tests_by_key = {(entry["title"].lower(), entry["deadline"]): entry for entry in test_notices}
    return {
        "study_availability": index.get("study_availability", STUDY_AVAILABILITY),
        "timetable_source": (timetable or {}).get("filename"),
        "timetable_sent_at": (timetable or {}).get("sent_at"),
        "timetable_status": "loaded" if timetable else "missing_or_not_personalized",
        "upcoming_timetable_events": upcoming,
        "telegram_test_notices": list(tests_by_key.values()),
    }


def _sha256(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def study_overrides(workflow: Path, day: date) -> dict:
    """Load approved, date-scoped settings shared by the dashboard and planner."""
    path = workflow / "Planning" / "Approved Schedule.json"
    if not path.is_file():
        return {}
    settings = json.loads(path.read_text())
    return settings.get(day.isoformat(), {})


def validate_study_override(values: dict) -> dict:
    if not isinstance(values, dict):
        raise ValueError("Schedule settings must be an object.")
    result = {}
    for key in ("core_start", "core_end", "evening_start"):
        value = values.get(key, "")
        if value == "" and key == "evening_start":
            continue
        if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise ValueError(f"Enter a valid HH:MM time for {key}.")
        result[key] = value
    if result["core_end"] <= result["core_start"]:
        raise ValueError("The morning block must end after it starts.")
    if "evening_start" in result and not "17:00" <= result["evening_start"] <= "22:00":
        raise ValueError("Enter an evening start between 17:00 and 22:00.")
    if result.get("evening_start", "24:00") < result["core_end"]:
        raise ValueError("Study windows must not overlap.")
    return result


def budget_questions(plans: list[dict], schedule: dict) -> dict:
    """Allocate question estimates across core time and the optional evening hour."""
    def minute(clock: str) -> int:
        hour, minute = map(int, clock.split(":"))
        return 60 * hour + minute

    def clock(value: int) -> str:
        return f"{value // 60:02d}:{value % 60:02d}"

    settings = schedule.get("approved_schedule", {})
    core = schedule.get("study_availability", STUDY_AVAILABILITY)["daily_core"]
    windows = ([(minute(settings["core_start"]), minute(settings["core_end"]))]
               if settings.get("core_start") and settings.get("core_end") else
               [(minute(w["start"]), minute(w["end"])) for w in core])
    evening = settings.get("evening_start")
    optional_minutes = 0
    if evening:
        windows.append((minute(evening), minute(evening) + 60))
    for event in schedule.get("upcoming_timetable_events", []):
        if event.get("date") != schedule.get("day") or event.get("kind") not in {"class", "test"}:
            continue
        try:
            start, end = minute(event["start"]), minute(event["end"])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if start >= end:
            continue
        windows = [segment for left, right in windows
                   for segment in [(left, min(right, start)), (max(left, end), right)]
                   if segment[0] < segment[1]]
    core_minutes = sum(right-left for left, right in windows)
    if not evening:
        optional_minutes = int(schedule.get("study_availability", STUDY_AVAILABILITY)
                               .get("optional_evening_minutes", 0))
    available_minutes = core_minutes + optional_minutes
    timeline = [value for left, right in windows for value in range(left, right)]
    assignments, deferred = [], []
    core_cursor = 0
    optional_used = 0
    for plan in plans:
        count = sum(len(source.get("question_boxes", [])) for source in plan["sources"])
        rate = max(1, min(10, int(plan.get("minutes_per_question", 3))))
        projected = core_cursor + optional_used + count*rate
        if projected > available_minutes and plan["task"].status != "test_review":
            deferred.append(plan["task"].key)
            continue
        for number in range(count):
            while (core_cursor + rate <= len(timeline)
                   and timeline[core_cursor+rate-1] - timeline[core_cursor] != rate-1):
                core_cursor += 1
            if core_cursor + rate <= len(timeline):
                left = timeline[core_cursor]
                right = timeline[core_cursor+rate-1] + 1
                assignments.append({"task_id": plan["task"].key, "question": number + 1,
                                    "start": clock(left), "end": clock(right), "optional": False})
                core_cursor += rate
            elif optional_used + rate <= optional_minutes:
                assignments.append({"task_id": plan["task"].key, "question": number + 1,
                                    "start": "Optional", "end": "evening", "optional": True})
                optional_used += rate
            else:
                assignments.append({"task_id": plan["task"].key, "question": number + 1,
                                    "start": "Overflow", "end": "review", "optional": True})
                optional_used += rate
    assigned = core_cursor + optional_used
    return {"estimated_minutes_per_question": 3, "assigned_minutes": assigned,
            "core_minutes": core_minutes, "optional_minutes_assigned": min(optional_used, optional_minutes),
            "available_minutes": available_minutes,
            "overflow_minutes": max(0, assigned - available_minutes),
            "deferred_task_ids": deferred, "slots": assignments}
