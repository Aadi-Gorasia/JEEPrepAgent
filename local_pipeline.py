"""Nightly, local-model homework planning with evidence-bound PDF assembly.

Ollama proposes a plan and identifies sources. The program validates message
IDs, local file paths, page indices, size budgets, and source hashes before
publishing the one iPad-facing PDF. Unresolved textbook questions are shown
explicitly rather than guessed.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from functools import lru_cache
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pymupdf

from study_workflow import (WORKFLOW_ROOT, Item, IST, items_from_manifest,
                            is_task, previously_planned, related_pdfs, save_atomic, save_new_atomic,
                            subject_of, tokens, workflow_location, managed_packet_for_day)
from textbook_index import lookup
from local_ollama import OllamaClient
from local_schedule import budget_questions, study_overrides, index_timetables, planning_context as make_planning_context

KEY = re.compile(r"\b(solution|solns?|answer\s*key|hints?)\b", re.I)
SUBJECTS = {"Physics", "Chemistry", "Mathematics"}
DEFAULT_PACKET_PAGE_BUDGET: int | None = None
MIN_QUESTIONS_PER_SUBJECT = 20
REVIEWED_MODULE_HASH = "9682853d0e69ce65207ed8a46615c0ed36aad1d6420ec4371b964ae8d411023b"
VISCOSITY_DPP_SHA256 = "d76af083b117d53ae0352d460cda28d13c899cc35e157ab7aa62c53fd01194b7"
PLAN_SCHEMA = {"type": "object", "properties": {
    "order": {"type": "array", "items": {"type": "string"}},
    "backlog_id": {"type": "string"},
    "reason": {"type": "string"},
}, "required": ["order", "backlog_id", "reason"]}
LINK_SCHEMA = {"type": "object", "properties": {
    "subject": {"type": "string"}, "source_ids": {"type": "array", "items": {"type": "string"}},
    "chapter": {"type": "string"}, "exercise": {"type": "string"},
    "question_numbers": {"type": "array", "items": {"type": "integer"}},
    "reason": {"type": "string"},
}, "required": ["subject", "source_ids", "chapter", "exercise", "question_numbers", "reason"]}
VERIFY_SCHEMA = {"type": "object", "properties": {
    "matched": {"type": "boolean"}, "visible_question_numbers": {"type": "array", "items": {"type": "integer"}},
    "question_boxes": {"type": "array", "items": {"type": "object", "properties": {
        "number": {"type": "integer"}, "bbox": {"type": "array", "items": {"type": "number"}}}}},
    "evidence": {"type": "string"}, "confidence": {"type": "number"},
}, "required": ["matched", "visible_question_numbers", "question_boxes", "evidence", "confidence"]}


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def question_history_key(source: dict, page: int, number: int) -> str:
    """Stable ID for one printed question, independent of homework/task name."""
    source_hash = str(source.get("sha256") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", source_hash):
        path = Path(source.get("path", ""))
        source_hash = digest(path) if path.is_file() else str(path.resolve())
    return f"{source_hash}:p{int(page)}:q{int(number)}"


def previously_asked_questions(workflow: Path) -> set[str]:
    """Read the durable question ledger and packet manifests, including legacy packets."""
    keys: set[str] = set()
    ledger = workflow / "Planning" / "Asked Questions.json"
    try:
        data = json.loads(ledger.read_text())
        keys.update(row["history_key"] for row in data.get("questions", [])
                    if isinstance(row.get("history_key"), str))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    for sidecar in (workflow / "Today’s Work").glob("*/Homework Packet.json"):
        try:
            manifest = json.loads(sidecar.read_text())
        except (OSError, ValueError, TypeError):
            continue
        keys.update(row["history_key"] for row in manifest.get("questions", [])
                    if isinstance(row.get("history_key"), str))
        sources = {row.get("id"): row for row in manifest.get("sources", [])}
        for question in manifest.get("questions", []):
            source = sources.get(question.get("source_id"), {})
            page = question.get("source_page")
            number = question.get("source_question")
            if isinstance(page, int) and isinstance(number, int) and source:
                keys.add(question_history_key(source, page, number))
        # Old manifests may have source crops but no question-level records.
        for source in sources.values():
            page = (source.get("source_pages") or [None])[0]
            if not isinstance(page, int):
                continue
            for box in source.get("question_boxes", []):
                number = box.get("number")
                if isinstance(number, int):
                    keys.add(question_history_key(source, page, number))
    return keys


def register_asked_questions(workflow: Path, manifest: dict) -> None:
    """Keep a human-readable, append-only record of every published question."""
    path = workflow / "Planning" / "Asked Questions.json"
    try:
        prior = json.loads(path.read_text()) if path.is_file() else {"questions": []}
    except (OSError, ValueError, TypeError):
        prior = {"questions": []}
    rows = {row.get("history_key"): row for row in prior.get("questions", [])
            if isinstance(row, dict) and row.get("history_key")}
    sources = {row.get("id"): row for row in manifest.get("sources", [])}
    questions = list(manifest.get("questions", []))
    # Older packet manifests predate the explicit history_key field. Rebuild
    # stable IDs from their stored source hash/page/printed question number.
    for question in questions:
        source = sources.get(question.get("source_id"), {})
        page, number = question.get("source_page"), question.get("source_question")
        key = question.get("history_key")
        if not key and isinstance(page, int) and isinstance(number, int) and source:
            key = question_history_key(source, page, number)
        if not key:
            continue
        source = sources.get(question.get("source_id"), {})
        rows.setdefault(key, {
            "history_key": key, "first_assigned_day": manifest.get("day"),
            "subject": question.get("subject"), "chapter": question.get("chapter"),
            "source_category": question.get("source_category"),
            "source_file": Path(source.get("path", "")).name,
            "source_page": page, "question_number": number, "status": "assigned",
        })
    # Some early manifests kept the crop boxes but not the question-level
    # list. Include those too so the first ledger records existing packets.
    question_rows = {question.get("history_key") for question in questions}
    for source in manifest.get("sources", []):
        page = (source.get("source_pages") or [None])[0]
        for box in source.get("question_boxes", []):
            number = box.get("number")
            if not isinstance(page, int) or not isinstance(number, int):
                continue
            key = question_history_key(source, page, number)
            if key in rows or key in question_rows:
                continue
            rows[key] = {"history_key": key, "first_assigned_day": manifest.get("day"),
                         "subject": source.get("subject"), "chapter": source.get("chapter"),
                         "source_category": source.get("kind"),
                         "source_file": Path(source.get("path", "")).name,
                         "source_page": page, "question_number": number,
                         "status": "assigned"}
    ordered_rows = sorted(rows.values(), key=lambda row: (
        str(row.get("first_assigned_day") or ""), str(row.get("subject") or ""),
        str(row.get("source_file") or ""), int(row.get("source_page") or 0),
        int(row.get("question_number") or 0)))
    save_atomic(path, json.dumps({"version": 1, "questions": ordered_rows},
                                 indent=2, ensure_ascii=False).encode())


def rebuild_asked_question_ledger(workflow: Path) -> int:
    """Reconcile the visible ledger from all existing packet manifests."""
    packet_root = workflow / "Today’s Work"
    for sidecar in sorted(packet_root.glob("*/Homework Packet.json")):
        try:
            register_asked_questions(workflow, json.loads(sidecar.read_text()))
        except (OSError, ValueError, TypeError):
            continue
    ledger = workflow / "Planning" / "Asked Questions.json"
    try:
        return len(json.loads(ledger.read_text()).get("questions", []))
    except (OSError, ValueError, TypeError):
        return 0


def _fresh_boxes(source: dict, boxes: list[dict], already_asked: set[str],
                 page: int | None = None, limit: int | None = None) -> list[dict]:
    page = page or (source.get("source_pages") or [0])[0]
    fresh = []
    for box in boxes:
        if limit is not None and len(fresh) >= limit:
            break
        number = box.get("number")
        if not isinstance(number, int):
            continue
        key = question_history_key(source, page, number)
        if key in already_asked:
            continue
        already_asked.add(key)
        fresh.append(box)
    return fresh


def remove_packet_repeats(plans: list[dict], history: set[str]) -> int:
    """Last safety net: a source question appears at most once in this packet."""
    seen = set(history)
    removed = 0
    for plan in plans:
        sources = []
        question_numbers = set()
        for source in plan.get("sources", []):
            boxes = source.get("question_boxes")
            if boxes is None:
                sources.append(source)
                continue
            page = (source.get("source_pages") or [0])[0]
            fresh = []
            for box in boxes:
                key = question_history_key(source, page, box.get("number", 0))
                if key in seen:
                    removed += 1
                    continue
                seen.add(key)
                fresh.append(box)
                question_numbers.add(box["number"])
            if fresh:
                sources.append({**source, "question_boxes": fresh,
                                "question_numbers": [box["number"] for box in fresh]})
        plan["sources"] = sources
        plan["question_numbers"] = sorted(question_numbers)
    return removed


def answer_source(item: Item) -> bool:
    """Reject keys by filename and directory; archived keys can have neutral names."""
    location = " ".join((str(item.path or ""), item.source_name, item.text)).lower()
    return bool(KEY.search(location) or re.search(
        r"(?:^|[\\/ ])(?:answer\s*keys?|solutions?|solns?)(?:[\\/ ]|$)", location))


def packet_quality(manifest: dict, max_packet_pages: int | None = None, *,
                   minimum_subjects: set[str] | None = None) -> list[str]:
    """Hard checks that catch oversized packets and answer-key leaks."""
    issues = []
    pages = manifest.get("packet_pages")
    if not isinstance(pages, int) or (max_packet_pages is not None and pages > max_packet_pages):
        issues.append(f"Packet is {pages} pages; limit is {max_packet_pages}")
    for task in manifest.get("tasks", []):
        if task.get("unresolved"):
            issues.append(f"{task.get('subject') or 'Task'} assignment is incomplete: "
                          + "; ".join(str(x) for x in task["unresolved"]))
    for source in manifest.get("sources", []):
        path = Path(source.get("path", ""))
        # A Telegram directory can be misclassified even when a neutral-named
        # file contains a verified question sheet. Archive fallbacks are safe
        # only when every included page has individually verified question crops.
        archive_questions = (source.get("kind") == "archive"
                             and bool(source.get("question_crops"))
                             and bool(source.get("link_evidence"))
                             and not answer_source(Item(0, 0, datetime.now(IST),
                                                        path.name, path.name, path, "downloaded")))
        if (not archive_questions
                and answer_source(Item(0, 0, datetime.now(IST), "", path.name, path, "downloaded"))):
            issues.append(f"Answer/solution source rejected: {path}")
        span = source.get("packet_pages", [])
        if len(span) != 2 or span[1] < span[0]:
            issues.append(f"Invalid source page range: {source.get('id')}")
    seen_questions = set()
    seen_history_keys = set()
    for question in manifest.get("questions", []):
        if question.get("subject") not in SUBJECTS or not question.get("source_id"):
            issues.append(f"Question lacks subject/source provenance: {question.get('id')}")
        question_id = question.get("id")
        if not isinstance(question_id, str) or question_id in seen_questions:
            issues.append(f"Question ID is missing or duplicated: {question_id}")
        seen_questions.add(question_id)
        if "question_history" in manifest:
            history_key = question.get("history_key")
            if not isinstance(history_key, str) or history_key in seen_history_keys:
                issues.append(f"Question was repeated or lacks a stable history mark: {history_key}")
            seen_history_keys.add(history_key)
    for subject in sorted(SUBJECTS if minimum_subjects is None else minimum_subjects):
        selected = [question for question in manifest.get("questions", []) if question.get("subject") == subject]
        count = len(selected)
        if count < MIN_QUESTIONS_PER_SUBJECT:
            issues.append(f"{subject}: only {count} individually verified questions; minimum is {MIN_QUESTIONS_PER_SUBJECT}")
        subject_modules = sum(q.get("source_category") == "module" for q in selected)
        subject_practice = sum(q.get("source_category") in {"dpp", "archive"} for q in selected)
        if count >= MIN_QUESTIONS_PER_SUBJECT:
            if subject_modules < 10:
                issues.append(f"{subject}: only {subject_modules} verified MODULE questions; minimum is 10")
        by_task = {task.get("id"): task for task in manifest.get("tasks", [])}
        task_groups = {}
        for question in selected:
            if question.get("task_id"):
                task_groups.setdefault(question["task_id"], []).append(question)
        if task_groups:
            # Judge material against its own assigned chapter/task. A short
            # current-homework subset must not distort a balanced test packet.
            for task_id, task_questions in task_groups.items():
                task = by_task.get(task_id, {})
                module_count = sum(q.get("source_category") == "module" for q in task_questions)
                dpp_count = sum(q.get("source_category") == "dpp" for q in task_questions)
                archive_count = sum(q.get("source_category") == "archive" for q in task_questions)
                practice_count = dpp_count + archive_count
                task_text = str(task.get("text", "")).lower()
                needs_full_mix = (task.get("status") == "text_homework"
                                  and len(task_questions) >= MIN_QUESTIONS_PER_SUBJECT
                                  and "module" in task_text and "dpp" in task_text)
                if task.get("status") == "test_review" or needs_full_mix:
                    if module_count < 10:
                        issues.append(f"{subject} task {task_id}: only {module_count} verified MODULE questions; minimum is 10")
                    # Enforce the mixed-source requirement when the assigned
                    # task explicitly asks for both module and DPP work. Test
                    # review can still use fresh module questions after finite
                    # DPP sheets are exhausted by the no-repeat ledger.
                    if needs_full_mix and practice_count < 8:
                        issues.append(f"{subject} task {task_id}: only {dpp_count} verified DPP and {archive_count} archive-practice questions; at least 8 fresh practice questions are required")
                    if needs_full_mix and abs(module_count-practice_count) > max(2, int(len(task_questions)*.15)):
                        issues.append(f"{subject} task {task_id}: module/practice split is not balanced ({module_count}/{practice_count})")
        else:
            # Backward compatibility for manifests made before task IDs were
            # recorded; retain the original whole-subject safety check.
            module_count = sum(question.get("source_category") == "module" for question in selected)
            dpp_count = sum(question.get("source_category") == "dpp" for question in selected)
            archive_count = sum(question.get("source_category") == "archive" for question in selected)
            fallback_available = any(task.get("subject") == subject and task.get("fallback")
                                     for task in manifest.get("tasks", []))
            if module_count < 10:
                issues.append(f"{subject}: only {module_count} verified MODULE questions; minimum is 10")
    return issues


class OllamaRoles:
    """Sequential local roles. No source image or homework text leaves loopback."""

    def __init__(self, *, base: str = "http://127.0.0.1:11434",
                 planner: str = "qwen2.5:3b", linker: str = "qwen2.5:3b",
                 locator: str = "gemma4:12b-mlx", reporter: str = "qwen2.5:3b",
                 timeout: int = 240):
        parsed = urlparse(base)
        if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("Ollama endpoint must be loopback HTTP")
        self.base = base.rstrip("/")
        self.models = {"planner": planner, "linker": linker, "locator": locator,
                       "reporter": reporter}
        self.timeout = timeout
        self.client = OllamaClient(self.base)

    def ask(self, role: str, prompt: str, schema: dict, images: list[bytes] | None = None) -> dict:
        # Source linking is a convenience: evidence-based local rules can still
        # produce a transparent packet if the model is cold or busy. Keep these
        # text calls short. Vision gets a little more time because image context
        # is heavier, while remaining bounded by the same streamed deadline.
        timeout_s = min(max(self.timeout, 30), 45) if role == "locator" else min(self.timeout, 20)
        return self.client.ask(model=self.models[role], prompt=prompt, schema=schema,
                               images=images or [], timeout_s=timeout_s)


def select_work(items: list[Item], day: date, used: set[str], roles, *, backlog_limit: int = 1,
                schedule: dict | None = None) -> tuple[list[Item], dict]:
    """Never let a model omit fresh homework or exceed the backlog allowance."""
    schedule = schedule or {}
    tasks = [item for item in items if is_task(item)]
    # A worksheet PDF sent beside a text homework caption belongs to that
    # assignment. Do not create a second task from the attachment itself.
    attached_homework_ids = {attachment.key for task in tasks
                             if task.status == "text_homework"
                             for attachment in related_pdfs(task, items)}
    tasks = [item for item in tasks
             if item.status == "text_homework" or item.key not in attached_homework_ids]
    fresh = [item for item in tasks if date(2026, 12, 4) <= item.sent.date() < day and item.key not in used]
    assessments = assessment_review_tasks(items, day)
    fresh.extend(assessments)
    backlog = [item for item in tasks if item.sent.date() < date(2026, 12, 4)
               and item.key not in used]
    focus = schedule.get("approved_schedule", {})
    focus_subjects = {subject for subject in focus.get("focus_subjects", [])
                      if subject in SUBJECTS}
    focus_mode = focus.get("focus_mode")
    if focus_mode == "only" and focus_subjects:
        fresh = [item for item in fresh if subject_of(item) in focus_subjects]
        backlog = [item for item in backlog if subject_of(item) in focus_subjects]
    # During the seven-day test-prep block, spend the optional backlog slot on
    # the exam chapters instead of adding unrelated work to an already full plan.
    imminent_test = any(
        (date.fromisoformat(test["deadline"]) - day).days in range(0, 8)
        for test in schedule.get("telegram_test_notices", [])
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(test.get("deadline", ""))))
    imminent_test = imminent_test or any(
        event.get("kind") == "test" and
        (date.fromisoformat(event["date"]) - day).days in range(0, 8)
        for event in schedule.get("upcoming_timetable_events", [])
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(event.get("date", ""))))
    # Only offer a small, recent window to the planner; model context remains bounded.
    offered = list(reversed(backlog))[:12] if len(fresh) < 4 and not imminent_test else []
    prompt = ("Plan today's JEE work using the student's saved availability, class timetable, "
              "and the nearest test dates. Respect blocked times. Prioritise test-chapter "
              "revision during the seven days before each test, then current homework. "
              "Only add a manageable backlog task when fresh work is light and no test "
              "is within seven days. Apply any approved user instruction in the planning context. "
              "Use due revision and class topics to prioritize matching work. Order every "
              "fresh task and return IDs only. Never invent task IDs or dates.\n"
              + json.dumps({"day": day.isoformat(),
                            "fresh": [{"id": x.key, "text": x.text[:650], "name": x.source_name} for x in fresh],
                            "backlog": [{"id": x.key, "text": x.text[:650], "name": x.source_name} for x in offered],
                            "schedule_and_tests": schedule},
                           ensure_ascii=False))
    if imminent_test:
        # Official Telegram test notices supply the topics, subjects, and deadline.
        ordered = sorted(fresh, key=lambda item: (item.status != "test_review",
                                                   item.sent, item.message_id))
        proposed = {"order": [item.key for item in ordered], "backlog_id": "",
                    "reason": "Official test notice prioritized deterministically within the seven-day revision window."}
    else:
        # Keep packet creation independent of an open-ended model response.
        ordered = sorted(fresh, key=lambda item: (
            item.status != "test_review", item.sent, item.message_id))
        proposed = {"order": [item.key for item in ordered], "backlog_id": "",
                    "reason": "Evidence-based local priority: test-window work first, then current Telegram homework."}
    fresh_ids = {item.key for item in fresh}
    backlog_by_id = {item.key: item for item in offered}
    chosen_backlog = proposed.get("backlog_id", "")
    if chosen_backlog not in backlog_by_id or backlog_limit < 1:
        chosen_backlog = ""
    # A light day still gets one relevant backlog task when one is available.
    if not chosen_backlog and offered and backlog_limit > 0:
        fresh_terms = set().union(*(tokens(item.text + " " + item.source_name) for item in fresh)) if fresh else set()
        related = [(len(fresh_terms & tokens(item.text + " " + item.source_name)), item.sent, item)
                   for item in offered]
        related = [row for row in related if row[0] > 0]
        chosen_backlog = (max(related, key=lambda row: (row[0], row[1]))[2].key
                          if related else offered[0].key)
    # All fresh IDs are retained even if the model drops one.
    accepted = {item.key: item for item in fresh}
    if chosen_backlog:
        accepted[chosen_backlog] = backlog_by_id[chosen_backlog]
    ordered_ids = [key for key in proposed.get("order", []) if isinstance(key, str) and key in accepted]
    ordered_ids += [key for key in accepted if key not in ordered_ids]
    ordered = [accepted[key] for key in dict.fromkeys(ordered_ids)]
    if focus_mode == "prioritize" and focus_subjects:
        ordered.sort(key=lambda item: subject_of(item) not in focus_subjects)
    return ordered, {
        "model_reason": str(proposed.get("reason", ""))[:500], "fresh_count": len(fresh),
        "backlog_id": chosen_backlog or None, "planning_context": schedule,
        "backlog_suppressed_for_test": imminent_test,
        "question_layout": "4 questions per page with individual working areas",
        "subject_focus": {"subjects": sorted(focus_subjects), "mode": focus_mode}
        if focus_subjects else None,
    }


def revision_due(workflow: Path, day: date) -> list[dict]:
    """Schedule weak topics next day and successful attempts after three days."""
    latest = {}
    for path in sorted((workflow / "Report Card" / "Daily").glob("????-??-??.json")):
        try:
            reviewed_day = date.fromisoformat(path.stem)
            if reviewed_day >= day:
                continue
            results = json.loads(path.read_text())["results"]
        except (OSError, ValueError, KeyError):
            continue
        for row in results:
            chapter = row.get("chapter", "").strip()
            subject = row.get("subject")
            verdict = row.get("assessment")
            if not chapter or subject not in SUBJECTS or verdict not in {"correct", "incorrect", "partial"}:
                continue
            key = (subject, chapter)
            score = {"correct": 0, "partial": 1, "incorrect": 2}[verdict]
            existing = latest.get(key)
            if existing is None or (reviewed_day, score) > existing:
                latest[key] = (reviewed_day, score)
    return [{"subject": subject, "chapter": chapter, "priority": score,
             "due": (reviewed + timedelta(days=1 if score else 3)).isoformat()}
            for (subject, chapter), (reviewed, score) in sorted(latest.items(), key=lambda item: -item[1][1])
            if reviewed + timedelta(days=1 if score else 3) <= day][:12]


def supplemental_practice(index_path: Path, day: date, entries: list[dict],
                          plans: list[dict],
                          already_asked: set[str] | None = None) -> list[dict]:
    """Select small, source-matched sets for due revision and today's classes."""
    already_asked = already_asked if already_asked is not None else set()
    result, seen = [], set()
    for entry in entries:
        subject, chapter = entry["subject"], entry["chapter"]
        if (subject, chapter) in seen:
            continue
        seen.add((subject, chapter))
        sources = []
        remaining = 4
        for row in topic_page_candidates(index_path, subject, chapter, limit=4):
            source = Path(row["source_path"])
            if not source.is_file() or digest(source) != row["source_sha256"]:
                continue
            page = row["pdf_page_number"]
            with pymupdf.open(source) as pdf:
                boxes = _text_question_crops(pdf[page - 1], limit=100)
                boxes = _fresh_boxes({"sha256": row["source_sha256"], "path": str(source),
                                      "source_pages": [page]}, boxes, already_asked,
                                     page, remaining)
            if not boxes:
                continue
            sources.append({"kind": "textbook", "id": f"{source.name}:p{page}:practice",
                            "chapter": chapter, "path": str(source), "source_pages": [page],
                            "sha256": row["source_sha256"], "question_boxes": boxes,
                            "link_evidence": "Topic matched to a verified module exercise page."})
            remaining -= len(boxes)
            if not remaining:
                break
        if sources:
            kind = entry.get("kind", "Spaced revision")
            task = Item(0, -(day.toordinal() * 100 + len(result) + 1),
                        datetime.combine(day, datetime.min.time(), IST),
                        f"{kind} | {subject}: {chapter}", kind, None, "supplemental")
            result.append({"task": task, "subject": subject, "chapter": chapter, "exercise": "",
                           "sources": sources, "unresolved": [],
                           "question_numbers": sorted({b["number"] for s in sources for b in s["question_boxes"]})})
    return result


def weekly_worksheet(workflow: Path, day: date, topics: list[dict],
                     folder: Path = Path.home() / "Documents" / "JEE Prep",
                     already_asked: set[str] | None = None) -> dict | None:
    """Offer one short, topic-matched set when the weekly workload permits."""
    for offset in range(1, day.weekday() + 1):
        prior = workflow / "Today’s Work" / (day - timedelta(days=offset)).isoformat() / "Homework Packet.json"
        if prior.is_file() and any(t.get("status") == "weekly_practice"
                                   for t in json.loads(prior.read_text()).get("tasks", [])):
            return None
    for topic in topics:
        subject, chapter = topic["subject"], topic["chapter"]
        location = folder / ("Math" if subject == "Mathematics" else subject)
        files = sorted(location.rglob("*.pdf")) if location.is_dir() else []
        worksheets = [Item(0, n, datetime.combine(day, datetime.min.time(), IST),
                           subject, path.name, path, "downloaded")
                      for n, path in enumerate(files, 1) if not KEY.search(str(path.relative_to(location)))]
        sources = archive_practice_pages(worksheets, subject, chapter, limit=4,
                                         already_asked=already_asked)
        if not sources:
            continue
        for source in sources:
            source["link_evidence"] = "Topic and exact question regions matched in the local worksheet collection."
        task = Item(0, -day.toordinal(), datetime.combine(day, datetime.min.time(), IST),
                    f"Weekly worksheet practice | {subject}: {chapter}", "Local worksheet", None, "weekly_practice")
        return {"task": task, "subject": subject, "chapter": chapter, "exercise": "",
                "sources": sources, "unresolved": [],
                "question_numbers": sorted({b["number"] for source in sources for b in source["question_boxes"]})}
    return None


def recent_test_carryover_plans(workflow: Path, day: date,
                               existing_subjects: set[str],
                               already_asked: set[str] | None = None) -> list[dict]:
    """Reuse verified, unsubmitted subject sets from a very recent test packet."""
    already_asked = already_asked if already_asked is not None else set()
    for offset in range(1, 4):
        prior_day = day - timedelta(days=offset)
        sidecar = workflow / "Today’s Work" / prior_day.isoformat() / "Homework Packet.json"
        done = workflow / "Today’s Work" / prior_day.isoformat() / "Done" / "Homework Packet.pdf"
        if not sidecar.is_file() or done.is_file():
            continue
        try:
            manifest = json.loads(sidecar.read_text())
        except (OSError, ValueError):
            continue
        if manifest.get("day") != prior_day.isoformat() or not manifest.get("questions"):
            continue
        carried = []
        for index, old_task in enumerate(manifest.get("tasks", []), 1):
            subject = old_task.get("subject")
            if (old_task.get("status") != "test_review" or subject not in SUBJECTS
                    or subject in existing_subjects):
                continue
            entries = []
            count = 0
            for source in manifest.get("sources", []):
                if source.get("task_id") != old_task.get("id"):
                    continue
                boxes = source.get("question_boxes", [])
                if not boxes:
                    continue
                entry = {key: value for key, value in source.items()
                         if key not in {"packet_pages", "task_id", "question_crops"}}
                remaining = 20-count
                page = (entry.get("source_pages") or [None])[0]
                entry["question_boxes"] = _fresh_boxes(entry, boxes, already_asked,
                                                       page, remaining)
                if not entry["question_boxes"]:
                    continue
                entries.append(entry)
                count += len(entry["question_boxes"])
                if count >= 20:
                    break
            if count < 20:
                continue
            task = Item(0, -(day.toordinal()*10+index),
                        datetime.combine(day-timedelta(days=1), datetime.min.time(), IST),
                        f"Recent test consolidation | {subject}: {old_task.get('chapter', '')} | Verified questions carried forward from {prior_day.isoformat()}.",
                        "Unsubmitted recent test practice", None, "supplemental")
            carried.append({"task": task, "subject": subject,
                            "chapter": old_task.get("chapter", ""),
                            "exercise": "Recent test consolidation", "sources": entries,
                            "unresolved": [],
                            "question_numbers": [box["number"] for entry in entries
                                                 for box in entry["question_boxes"]],
                            "minutes_per_question": 3})
        if carried:
            return carried
    return []


def assessment_review_tasks(items: list[Item], day: date) -> list[Item]:
    """Create subject-specific test practice tasks from explicit Telegram schedules."""
    tasks, seen = [], set()
    for notice in items:
        if notice.status != "skipped_nonstudy_media" or not re.search(r"\bweekly\s+test\s*[-#]?\s*\d+", notice.text, re.I):
            continue
        end = re.search(r"\bto\s+(?:\d{1,2}:\d{2}\s*(?:am|pm)\s+(?:of\s+)?)?(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})", notice.text, re.I)
        if not end:
            continue
        try:
            deadline = datetime.strptime(end.group(1), "%d %B %Y").date() if len(end.group(1).split()[1]) > 3 else datetime.strptime(end.group(1), "%d %b %Y").date()
        except ValueError:
            continue
        if not deadline - timedelta(days=7) <= day <= deadline:
            continue
        test_name = re.search(r"weekly\s+test\s*[-#]?\s*\d+", notice.text, re.I).group(0)
        for number, line in enumerate(notice.text.splitlines()):
            match = re.search(r"(?:→|[-•])\s*(Physics|Chemistry|Maths|Mathematics)\s*:\s*([^\n]+)", line, re.I)
            if not match:
                continue
            subject = {"maths": "Mathematics"}.get(match.group(1).lower(), match.group(1).title())
            chapter = re.sub(r"\s+", " ", match.group(2)).strip(" .\t")
            key = (notice.key, subject, chapter, deadline)
            if key in seen:
                continue
            seen.add(key)
            tasks.append(Item(notice.chat_id, -(notice.message_id*10+number+1),
                              datetime.combine(day-timedelta(days=1), datetime.min.time(), IST),
                              f"{test_name} review | {subject}: {chapter} | Practice questions from module and DPP. Test deadline {deadline.isoformat()}. Telegram notice {notice.key}.",
                              f"{test_name} {subject} assessment review", None, "test_review", "assessment"))
    # Duplicated test notices appear in multiple Telegram chats; retain one task
    # per subject/topic/deadline, with stable synthetic IDs.
    unique = {}
    for item in tasks:
        content = re.sub(r"\s+Telegram notice -?\d+:\d+\.$", "", item.text)
        unique.setdefault((subject_of(item), content), item)
    return [Item(item.chat_id, item.message_id, item.sent, item.text,
                 item.source_name, item.path, item.status, item.chat_role)
            for item in unique.values()]


def nearby_candidates(task: Item, items: list[Item]) -> list[Item]:
    """Constrain source proposals to real nearby PDF posts in the same chat."""
    out = []
    if task.status == "test_review":
        match = re.search(r"\|\s*(?:Physics|Chemistry|Maths|Mathematics)\s*:\s*(.*?)\s*\|\s*Practice", task.text, re.I)
        topic = match.group(1).lower().replace(" ", "").replace("-", "") if match else ""
        subject = subject_of(task)
        for item in items:
            if (not item.path or item.path.suffix.lower() != ".pdf" or not item.path.is_file()
                    or "dpp" not in item.source_name.lower() or answer_source(item)
                    or subject_of(item) != subject):
                continue
            name = item.source_name.lower().replace(" ", "").replace("-", "")
            matched = (("fluid" in topic and "fluid" in name)
                       or ("sblock" in topic and "sblock" in name)
                       or ("elastic" in topic and "elastic" in name)
                       or (("nitrogen" in topic or "group15" in topic or "pnictogen" in topic)
                           and ("nitrogen" in name or "group15" in name or "pnictogen" in name))
                       or (("permutation" in topic and "combination" in topic
                            or "division" in topic or "distribution" in topic or "identical" in topic)
                           and ("pnc" in name or ("permutation" in name and "combination" in name))))
            if matched:
                out.append(item)
        ranked = sorted(out, key=lambda item: (item.sent, item.key), reverse=True)
        unique = {}
        for item in ranked:
            unique.setdefault(str(item.path), item)
        return list(unique.values())[:6]
    return related_pdfs(task, items)


def explicit_dpp_pages(task: Item, items: list[Item]) -> tuple[Item, list[int]] | None:
    """Find a numbered DPP in an older same-topic worksheet only when its PDF heading agrees."""
    match = re.search(r"\bDPP\s*[-#]?\s*0*(\d+)\b", task.text, re.I)
    topic = "iupac" if re.search(r"\biupac\b", task.text, re.I) else ""
    if not match or not topic:
        return None
    number = int(match.group(1))
    matches = []
    for item in items:
        if (item.chat_id != task.chat_id or not item.path or not item.path.is_file()
                or item.path.suffix.lower() != ".pdf" or answer_source(item)):
            continue
        name = item.source_name.lower()
        if topic not in name or "dpp" not in name:
            continue
        try:
            with pymupdf.open(item.path) as pdf:
                headings = []
                for page_number, page in enumerate(pdf, 1):
                    text = page.get_text()
                    heading = " ".join(text.splitlines()[:4])
                    if re.search(r"\banswer\s*[- ]?key\b|\bsolutions?\b", heading, re.I):
                        continue
                    dpp_heading = re.search(r"\bDPP\s*#?\s*0*(\d+)\b", heading, re.I)
                    if dpp_heading:
                        headings.append((page_number, int(dpp_heading.group(1))))
                selected_start = next((page for page, dpp in headings if dpp == number), None)
                if selected_start:
                    next_start = next((page for page, dpp in headings if page > selected_start), pdf.page_count+1)
                    pages = list(range(selected_start, next_start))
                    matches.append((item, pages))
        except (OSError, RuntimeError, ValueError):
            continue
    if not matches:
        return None
    matches.sort(key=lambda pair: (abs((pair[0].sent-task.sent).total_seconds()), pair[0].key))
    return matches[0]


def assessment_topic(task: Item) -> str:
    match = re.search(r"\|\s*(?:Physics|Chemistry|Maths|Mathematics)\s*:\s*(.*?)\s*\|\s*Practice", task.text, re.I)
    return match.group(1).strip() if match else ""


def topic_page_candidates(index_path: Path, subject: str, chapter: str, limit: int = 2) -> list[dict]:
    """Prefer readable exercise pages over theory or a neighboring block chapter."""
    chapter_key = re.sub(r"[^a-z]", "", chapter.lower())
    elasticity = subject == "Physics" and any(x in chapter_key for x in ("elasticity", "mechanicalpropertiesofsolids"))
    nitrogen = subject == "Chemistry" and any(x in chapter_key for x in ("nitrogen", "group15", "pnictogen"))
    division_distribution = subject == "Mathematics" and any(x in chapter_key for x in ("division", "distribution", "identicalobject", "permutation"))
    ranked = []
    try:
        db = sqlite3.connect(f"file:{Path(index_path).expanduser()}?mode=ro", uri=True)
        try:
            candidates = db.execute("""SELECT m.path,m.name,m.sha256,p.page_index,p.text
                                      FROM pages p JOIN modules m ON p.path=m.path
                                      WHERE m.subject=?""", (subject,)).fetchall()
            for path, module, source_hash, page_index, text in candidates:
                page_heading = " ".join(text.splitlines()[:8])
                if re.search(r"answer\s*key|\bsolutions?\b|\bhints?\b", page_heading, re.I):
                    continue
                normalized_heading = re.sub(r"[^a-z]", "", page_heading.lower())
                normalized = re.sub(r"[^a-z]", "", text[:1800].lower())
                page_number = page_index + 1
                # Avoid e.g. a P-block hit for an S-block test sharing "block".
                if "sblock" in chapter_key and "sblockelements" not in normalized_heading:
                    continue
                if "permutation" in chapter_key and not (
                        "permutation" in normalized_heading and "combin" in normalized_heading):
                    continue
                if "fluid" in chapter_key and "fluid" not in normalized:
                    continue
                if elasticity:
                    # This chapter's indexed OCR has several misspellings in
                    # its running header. The source file and page span are
                    # verified from the actual module: Elasticity questions
                    # precede the liquids/surface-tension section.
                    if not re.search(r"physics.*module.*3", module.lower()) or page_number not in {75, 78, 79, 83, 84}:
                        continue
                    if not any(term in normalized for term in ("elastic", "young", "bulkmodulus", "shearmodulus", "wire", "rod", "stress", "strain", "modulus")):
                        continue
                elif nitrogen:
                    # Exercise 1 continues across these pages: Q1–17, Q18–36,
                    # and Q37–54. The next page starts Group 16, so stop before
                    # its unrelated oxygen/sulfur questions.
                    if not re.search(r"chemistry.*module.*6", module.lower()) or not 85 <= page_number <= 87:
                        continue
                    if page_number == 85 and "groupelements" not in normalized:
                        continue
                elif division_distribution:
                    if "math" not in module.lower() or "module 2" not in module.lower() or not 114 <= page_number <= 128:
                        continue
                    if "permut" not in normalized_heading or "combin" not in normalized_heading:
                        continue
                    if not any(term in normalized for term in ("group", "distribut", "divid", "identic", "distinct")):
                        continue
                elif not any(term in chapter_key for term in ("fluid", "sblock", "permutation")):
                    topic_words = [word for word in re.findall(r"[a-z]+", chapter.lower())
                                   if len(word) > 2 and word not in {"and", "the", "complete"}]
                    if not topic_words or not all(word in normalized_heading for word in topic_words):
                        continue
                questions = set(re.findall(r"(?m)^\s*(\d{1,3})[.)]\s+\S", text))
                if len(questions) < 4:
                    # Text extraction can flatten two-column worksheet stems
                    # onto one line. This is a ranking hint, never crop evidence.
                    questions |= set(re.findall(r"(?<![\w.])(\d{1,3})[.)]\s+"
                                                r"(?:which|what|find|calculate|select|how|the|a|an)\b",
                                                text, re.I))
                if len(questions) < (1 if elasticity or nitrogen else 2):
                    continue
                candidate = {"source_path": path, "module": module,
                             "source_sha256": source_hash, "pdf_page_index": page_index,
                             "pdf_page_number": page_index+1,
                             "question_count_hint": len(questions), "snippet": page_heading[:320]}
                exercise_bonus = 100 if re.search(r"\bexercise\s*[-*]?\s*1\b", page_heading, re.I) else 0
                ranked.append((exercise_bonus+len(questions), candidate))
        finally:
            db.close()
    except sqlite3.Error:
        return []
    ranked.sort(key=lambda row: (-row[0], row[1]["module"], row[1]["pdf_page_index"]))
    return [row[1] for row in ranked[:limit]]


def archive_practice_pages(items: list[Item], subject: str, chapter: str,
                           *, limit: int = 10,
                           already_asked: set[str] | None = None,
                           roles=None) -> list[dict]:
    """Use chapter-titled archive pages, including scanned ones, as labeled DPP fallback."""
    chapter_key = re.sub(r"[^a-z]", "", chapter.lower())
    already_asked = already_asked if already_asked is not None else set()
    candidates, seen_pdf_pages, seen_pdf_content = [], set(), set()
    # Telegram often sends a homework caption and its PDF as separate messages.
    # The attachment has no subject label of its own, so bind it back to the
    # nearby explicit homework message before filtering by subject.
    contextual_ids = set()
    for task in items:
        if subject_of(task) == subject and is_task(task):
            contextual_ids.update(row.key for row in related_pdfs(task, items))
    examined_pdfs = 0
    for item in sorted(items, key=lambda row: (row.sent, row.message_id), reverse=True):
        if (not item.path or not item.path.is_file() or item.path.suffix.lower() != ".pdf"
                or (subject_of(item) != subject and item.key not in contextual_ids)
                or answer_source(item)):
            continue
        filename = re.sub(r"[^a-z]", "", item.source_name.lower())
        # Archive practice must come from a worksheet, DPP, homework, or
        # assignment PDF. A theory/lecture note with one numbered example is
        # not silently promoted into the daily practice set.
        if not any(token in filename for token in (
                "dpp", "practice", "homework", "worksheet", "assignment",
                "subjective", "objective", "question", "questions")):
            continue
        if (("sblock" in chapter_key and "sblock" not in filename)
                or ("fluid" in chapter_key and "fluid" not in filename)
                or (any(term in chapter_key for term in ("permutation", "division", "distribution", "distinct", "identicalobject"))
                    and not any(term in filename for term in ("pnc", "permutation", "division", "distribution")))
                or ("elastic" in chapter_key and not any(term in filename for term in ("elastic", "mechanicalproperties")))
                or (any(term in chapter_key for term in ("nitrogen", "group15", "pnictogen"))
                    and not any(term in filename for term in ("nitrogen", "group15", "pnictogen")))):
            continue
        if "iupac" in chapter_key and "iupac" not in filename:
            continue
        if not any(term in chapter_key for term in (
                "sblock", "fluid", "elastic", "nitrogen", "group15", "pnictogen",
                "permutation", "division", "distribution", "distinct", "identicalobject")):
            words = (["iupac"] if "iupac" in chapter_key else
                     [word for word in re.findall(r"[a-z]+", chapter.lower())
                     if len(word) > 2 and word not in {"the", "and", "complete"}]
                     )
            if not words or not all(word in filename for word in words):
                continue
        # Bound vision work: inspect the newest eight chapter-matched practice
        # PDFs only. The previous unsorted walk could spend the entire nightly
        # build OCRing a multi-megabyte worksheet from months ago.
        examined_pdfs += 1
        if examined_pdfs > 8:
            break
        try:
            file_sha = digest(item.path)
            with pymupdf.open(item.path) as pdf:
                # Telegram can store the same worksheet more than once with
                # different PDF metadata and therefore different byte hashes.
                # Collapse exact text-content copies before choosing question
                # crops, otherwise a copied DPP could repeat questions under a
                # different archive ID.
                normalized_pdf_text = " ".join(
                    re.sub(r"\s+", " ", page.get_text()).strip().lower()
                    for page in pdf if page.get_text().strip())
                if normalized_pdf_text:
                    content_key = hashlib.sha256(normalized_pdf_text.encode()).hexdigest()
                else:
                    content_key = file_sha
                if content_key in seen_pdf_content:
                    continue
                seen_pdf_content.add(content_key)
                # Text-readable worksheets are cheap to inspect and may place
                # separate DPPs on later pages of the same collected PDF.
                # Scanned pages invoke local vision, so keep that path tightly
                # bounded to the first four pages per source.
                has_searchable_text = any(page.get_text().strip() for page in pdf)
                relevant_pages = list(enumerate(pdf, 1)) if has_searchable_text else list(enumerate(pdf, 1))[:4]
                for page_number, page in relevant_pages:
                    page_key = (str(item.path.resolve()), page_number)
                    if page_key in seen_pdf_pages:
                        continue
                    seen_pdf_pages.add(page_key)
                    text = page.get_text()
                    heading = " ".join(text.splitlines()[:5])
                    if re.search(r"answer\s*key|\bsolutions?\b|\bhints?\b", heading, re.I):
                        continue
                    # Mixed PDFs often have scanned chemistry-structure pages
                    # beside readable DPP pages. Do not invoke a slow vision
                    # pass for those image-only pages when readable questions
                    # in the same source can satisfy the practice quota.
                    if (has_searchable_text and len(text.strip()) < 150
                            and file_sha not in {
                                "857de89452ab8437196f11429d5fb16e51fcbda4049362c0efe30739204a9b16",
                                "cae19072ae78b74f9491cfc65864ffd28f11ef472436b8c34d3d6be9dea0c5f5",
                                "d14d7b7bde6f45383627df4823d324054383213961d8cb8bfcb22dec14558d61",
                                "2dae3a6f132e25660cfa4c045c17b797775db26009908aa62721265515c32941",
                                "8aedfb12d1fab546f88e6a36cb181d928d2b9593b88a64ff4718325c9fb39127"}):
                        continue
                    entry = {"kind": "archive", "id": f"{item.key}:p{page_number}",
                             "path": str(item.path), "source_pages": [page_number],
                             "sha256": file_sha}
                    if len(text) >= 150:
                        boxes = _text_question_crops(page, limit=1000)
                        boxes = [box for box in boxes if question_history_key(
                            entry, page_number, box["number"]) not in already_asked]
                    elif roles is not None or file_sha in {
                            "daffc52a7c9686ee69193f340acfa25b940796c1b38ced75586b70af7e1f92a4",
                            "cae19072ae78b74f9491cfc65864ffd28f11ef472436b8c34d3d6be9dea0c5f5",
                            "d14d7b7bde6f45383627df4823d324054383213961d8cb8bfcb22dec14558d61",
                            "2dae3a6f132e25660cfa4c045c17b797775db26009908aa62721265515c32941",
                            "8aedfb12d1fab546f88e6a36cb181d928d2b9593b88a64ff4718325c9fb39127"}:
                        trial_history = set(already_asked)
                        try:
                            crops, _problems = _whole_sheet_crops(
                                entry, chapter, roles, limit=limit,
                                already_asked=trial_history)
                        except (TimeoutError, RuntimeError, OSError, ValueError):
                            # A slow/unavailable local vision call must not
                            # abort the whole daily packet attempt. Try the next
                            # recent source; QA still blocks unverified output.
                            continue
                        candidates.extend({**crop, "link_evidence": crop.get("link_evidence") or
                                           "Topic-matched scanned archive page; question boundaries verified locally."}
                                          for crop in crops if crop.get("question_boxes"))
                        continue
                    else:
                        continue
                    # A short tail page can be the only remaining fresh part
                    # of a DPP. Topic naming plus verified question bounds are
                    # sufficient provenance; do not discard it for having
                    # fewer than five questions.
                    if len(text) >= 150 and boxes:
                        candidates.append({**entry, "question_boxes": boxes,
                                           "link_evidence": entry.get("link_evidence") or
                                           "Chapter-titled Telegram archive page with individually numbered question text."})
                if sum(len(row["question_boxes"]) for row in candidates) >= limit:
                    break
        except (OSError, RuntimeError, ValueError, pymupdf.FileDataError):
            continue
    candidates.sort(key=lambda entry: (-len(entry["question_boxes"]), entry["id"]))
    selected, count = [], 0
    for entry in candidates:
        remaining = limit-count
        if remaining <= 0:
            break
        chosen = {**entry, "question_boxes": entry["question_boxes"][:remaining]}
        selected.append(chosen)
        for box in chosen["question_boxes"]:
            already_asked.add(question_history_key(chosen, chosen["source_pages"][0], box["number"]))
        count += len(chosen["question_boxes"])
    return selected


def _chapter_hint(item: Item, subject: str) -> str | None:
    """Return a chapter name only when the local homework/file text supports it."""
    blob = (item.text + " " + item.source_name).lower()
    choices = {
        "Physics": [
            (r"viscosity", "Viscosity"), (r"surface\s*tension", "Surface Tension"),
            (r"elasticity|mechanical\s+properties", "Elasticity"),
            (r"\bfluids?\b", "Fluids"),
        ],
        "Chemistry": [
            (r"iupac|dpp\s*[-#]?\s*8", "IUPAC Nomenclature"),
            (r"ionic\s+equilibrium", "Ionic Equilibrium"),
            (r"nitrogen|group\s*15|pnictogen", "Nitrogen Family"),
            (r"s\s*[- ]?block", "S-Block"),
        ],
        "Mathematics": [
            (r"binomial", "Binomial Theorem"),
            (r"division|distribution|identical\s+object", "Division And Distribution(Distinct And Identical Object)"),
            (r"permutation|\bp\s*&?\s*c\b|\bpnc\b", "Permutation and Combination"),
            (r"sequence", "Sequences and Series"),
        ],
    }
    return next((chapter for pattern, chapter in choices.get(subject, [])
                 if re.search(pattern, blob, re.I)), None)


def daily_topic_seeds(items: list[Item], workflow: Path, day: date,
                      subject: str) -> list[str]:
    """Use named recent homework chapters when a day has no fresh subject task."""
    seeds, seen = [], set()
    for item in sorted(items, key=lambda row: (row.sent, row.message_id), reverse=True):
        if item.sent.date() >= day or subject_of(item) != subject or not is_task(item):
            continue
        # Chapter names are often only in the attachment title (e.g. a
        # Telegram message says “Maths HW from DPP” and the following PDF is
        # “Binomial theorem DPP.pdf”). Use the collector's time/topic link to
        # recover that evidence instead of dropping the current assignment.
        linked = [item, *related_pdfs(item, items)]
        for evidence in linked:
            chapter = _chapter_hint(evidence, subject)
            if chapter and chapter.lower() not in seen:
                seeds.append(chapter)
                seen.add(chapter.lower())
    for packet in sorted((workflow / "Today’s Work").glob("*/Homework Packet.json"), reverse=True):
        try:
            manifest = json.loads(packet.read_text())
        except (OSError, ValueError):
            continue
        try:
            if date.fromisoformat(manifest.get("day", "")) >= day:
                continue
        except ValueError:
            continue
        for task in manifest.get("tasks", []):
            chapter = str(task.get("chapter") or "").strip()
            if task.get("subject") == subject and chapter and chapter.lower() not in seen:
                seeds.append(chapter)
                seen.add(chapter.lower())
    return seeds


def daily_subject_fill(items: list[Item], index_path: Path, day: date,
                       workflow: Path, plans: list[dict],
                       already_asked: set[str], roles) -> list[dict]:
    """Fill light subjects from verified, fresh module and Telegram practice questions."""
    additions = []
    for subject_index, subject in enumerate(SUBJECTS):
        usable = [plan for plan in plans + additions
                  if plan.get("subject") == subject and not plan.get("unresolved")]
        module_have = sum(len(source.get("question_boxes", []))
                          for plan in usable for source in plan.get("sources", [])
                          if source_category(source) == "module")
        practice_have = sum(len(source.get("question_boxes", []))
                            for plan in usable for source in plan.get("sources", [])
                            if source_category(source) in {"dpp", "archive"})
        total_have = module_have + practice_have
        if total_have >= MIN_QUESTIONS_PER_SUBJECT and \
                module_have >= 10 and practice_have >= 8 and \
                abs(module_have-practice_have) <= max(2, int(total_have*.15)):
            continue

        # Aim for an even module/practice mix, but never make today's whole
        # packet disappear when the finite DPP pool has no fresh questions.
        # Explicit current DPP homework is still selected above; this fills the
        # remaining daily minimum with unused module questions when needed.
        total_target = max(0, MIN_QUESTIONS_PER_SUBJECT-total_have)
        practice_target = min(10, max(8-practice_have, total_target//2))
        module_target = max(10-module_have, total_target-practice_target)
        seeds = []
        for plan in usable:
            chapter = str(plan.get("chapter") or "").strip()
            if chapter:
                seeds.append(chapter)
        seeds.extend(daily_topic_seeds(items, workflow, day, subject))
        seeds = list(dict.fromkeys(chapter for chapter in seeds if chapter))
        selected_plan = None
        for chapter in seeds:
            trial_history = set(already_asked)
            module_sources, module_count = [], 0
            practice_sources = archive_practice_pages(
                items, subject, chapter, limit=practice_target,
                already_asked=trial_history, roles=roles)
            practice_count = sum(len(source.get("question_boxes", []))
                                 for source in practice_sources)
            # If fewer unused archive/DPP questions exist, compensate with
            # verified module practice while preserving at least 20 questions.
            required_module = max(module_target,
                                  MIN_QUESTIONS_PER_SUBJECT-total_have-practice_count)
            for row in topic_page_candidates(index_path, subject, chapter, limit=30):
                if module_count >= required_module:
                    break
                path = Path(row["source_path"])
                if not path.is_file() or digest(path) != row["source_sha256"]:
                    continue
                page_number = int(row["pdf_page_number"])
                try:
                    with pymupdf.open(path) as pdf:
                        if not 1 <= page_number <= pdf.page_count:
                            continue
                        boxes = _text_question_crops(pdf[page_number-1], limit=100)
                except (OSError, RuntimeError, ValueError):
                    continue
                entry = {"kind": "textbook", "id": f"{path.name}:p{page_number}:daily",
                         "path": str(path), "source_pages": [page_number],
                         "sha256": row["source_sha256"], "chapter": chapter,
                         "exercise": "Chapter practice"}
                boxes = _fresh_boxes(entry, boxes, trial_history, page_number,
                                     required_module-module_count)
                if boxes:
                    module_sources.append({**entry, "question_boxes": boxes,
                                           "link_evidence": "Chapter-ranked module page with readable question boundaries."})
                    module_count += len(boxes)
            if module_count < max(0, 10-module_have) or \
                    total_have+module_count+practice_count < MIN_QUESTIONS_PER_SUBJECT:
                continue
            final_module, final_practice = module_have+module_count, practice_have+practice_count
            final_total = final_module+final_practice
            if final_total < MIN_QUESTIONS_PER_SUBJECT or final_module < 10:
                continue
            already_asked.update(trial_history)
            task = Item(0, -(day.toordinal()*100+subject_index+50),
                        datetime.combine(day, datetime.min.time(), IST),
                        f"Daily chapter practice | {subject}: {chapter} | Fresh questions from module and DPP/archive for regular revision.",
                        "Daily chapter practice", None, "supplemental")
            all_sources = module_sources + [dict(source, chapter=chapter)
                                            for source in practice_sources]
            selected_plan = {"task": task, "subject": subject, "chapter": chapter,
                             "exercise": "Daily balanced chapter practice",
                             "sources": all_sources, "unresolved": [],
                             "question_numbers": [box["number"] for source in all_sources
                                                  for box in source.get("question_boxes", [])],
                             "minutes_per_question": 3}
            if final_practice < 8:
                selected_plan["fallback"] = (
                    f"Only {final_practice} fresh DPP/archive questions matched this chapter; "
                    "the rest of the 20-question minimum uses unasked module practice.")
            break
        if selected_plan:
            additions.append(selected_plan)
        else:
            task = Item(0, -(day.toordinal()*100+subject_index+50),
                        datetime.combine(day, datetime.min.time(), IST),
                        f"Daily chapter practice | {subject}: fresh module and DPP/archive questions required.",
                        "Daily chapter practice", None, "supplemental")
            additions.append({"task": task, "subject": subject, "chapter": "",
                              "exercise": "Daily balanced chapter practice", "sources": [],
                              "unresolved": ["No recent chapter had enough fresh, verified module and DPP/archive questions to complete the subject minimum."],
                              "question_numbers": []})
    return additions


def _boxes(result: dict, wanted: set[int]) -> list[dict]:
    if result.get("matched") is not True or float(result.get("confidence", 0)) < .8 or not result.get("evidence"):
        return []
    visible = {n for n in result.get("visible_question_numbers", []) if isinstance(n, int)}
    boxes = []
    for proposal in result.get("question_boxes", []):
        if not isinstance(proposal, dict) or proposal.get("number") not in wanted & visible:
            continue
        bbox = proposal.get("bbox")
        if not isinstance(bbox, list) or len(bbox) != 4 or any(
                not isinstance(v, (int, float)) for v in bbox):
            continue
        x0, y0, x1, y1 = bbox
        if 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 and .005 <= (x1-x0)*(y1-y0) <= .6:
            boxes.append({"number": proposal["number"], "bbox": bbox})
    return boxes


def _direct_question_crops(entry: dict, wanted: set[int], exercise: str, roles,
                           already_asked: set[str] | None = None) -> tuple[list[dict], set[int]]:
    """Inspect a bounded sheet page by page; never attach full pages for subsets."""
    path = Path(entry["path"])
    selected = []
    found = set()
    already_asked = already_asked if already_asked is not None else set()
    with pymupdf.open(path) as pdf:
        for page_num in entry["source_pages"][:12]:
            if found == wanted:
                break
            page = pdf[page_num-1]
            # First use embedded question text or a digest-bound, manually
            # verified page map. A known question page must not wait on vision
            # to rediscover boundaries that are already locally verified.
            page_text = page.get_text()
            page_boxes = (_text_question_crops(page, limit=1000)
                          if len(page_text.strip()) >= 150 else [])
            if not page_boxes:
                reviewed, _problems = _whole_sheet_crops(
                    {**entry, "source_pages": [page_num]}, exercise, None,
                    limit=1000, already_asked=set(already_asked))
                page_boxes = [box for source in reviewed
                              for box in source.get("question_boxes", [])]
            selected_boxes = _fresh_boxes(
                {**entry, "source_pages": [page_num]},
                [box for box in page_boxes if box["number"] in wanted-found],
                already_asked, page_num)
            if selected_boxes:
                selected.append({**entry, "source_pages": [page_num],
                                 "question_boxes": selected_boxes,
                                 "link_evidence": "Assigned IDs matched against readable text or a digest-bound reviewed page map."})
                found.update(box["number"] for box in selected_boxes)
                continue
            # Searchable pages with no matching assigned IDs do not need a
            # vision call; keep looking on the next page.
            if page_boxes or len(page_text.strip()) >= 150:
                continue
            image = page.get_pixmap(matrix=pymupdf.Matrix(.75, .75),
                                     alpha=False).tobytes("png")
            prompt = ("Read this homework sheet page. Locate only the assigned question IDs "
                      "in the named exercise. For each visible assigned question include the "
                      "complete question-and-options rectangle normalized [x0,y0,x1,y1]. "
                      "If a boundary or number is ambiguous, omit it.\n"
                      + json.dumps({"exercise": exercise, "assigned_numbers": sorted(wanted-found)}))
            verified = roles.ask("locator", prompt, VERIFY_SCHEMA, [image])
            boxes = _boxes(verified, wanted-found)
            boxes = _fresh_boxes(entry, boxes, already_asked, page_num)
            if boxes:
                selected.append({**entry, "source_pages": [page_num], "question_boxes": boxes,
                                 "link_evidence": str(verified["evidence"])[:500]})
                found.update(box["number"] for box in boxes)
    return selected, found


def _text_question_crops(page: pymupdf.Page, *, limit: int,
                         require_question_cue: bool = True) -> list[dict]:
    """Build exact question regions from embedded PDF text when question labels are readable."""
    width, height = page.rect.width, page.rect.height
    page_text = page.get_text()
    if is_answer_key_page(page_text):
        return []
    # Some module answer tables omit an "Answer Key" title and consist of
    # consecutive number/choice pairs. Never interpret those pairs as stems.
    if re.search(r"(?m)^\s*(?:\d{1,3}\.\s*\([a-d]\)\s*){3,}", page_text, re.I):
        return []
    starts = []
    text_lines = []
    for block in page.get_text("dict", sort=True).get("blocks", []):
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", []))
            text_lines.append({"text": text, "bbox": line["bbox"]})
            match = re.match(r"\s*(?:Q(?:uestion)?\s*)?(\d{1,3})\s*[.)]\s+\S", text, re.I)
            if not match:
                match = re.fullmatch(r"\s*(?:Q(?:uestion)?\s*)?(\d{1,3})[.)]?\s*", text, re.I)
            if match:
                starts.append({"number": int(match.group(1)), "bbox": line["bbox"]})
    if len(starts) < 2:
        return []
    # The scanned module's right column begins just right of page center;
    # a .52 split incorrectly classifies its first questions as left-column.
    left_starts = [item for item in starts if item["bbox"][0] < width*.5]
    right_starts = [item for item in starts if item["bbox"][0] >= width*.5]
    groups = [(left_starts, 0, width*.5), (right_starts, width*.5, width)] if right_starts else [(starts, 0, width)]
    boxes = []
    kept_numbers = set()
    for group, x0, x1 in groups:
        ordered = sorted(group, key=lambda item: (item["bbox"][1], item["bbox"][0]))
        for index, item in enumerate(ordered):
            y0 = max(0, item["bbox"][1]-3)
            next_start = ordered[index+1]["bbox"][1] if index+1 < len(ordered) else height-9
            y1 = min(height, next_start-3)
            preceding_option_overlap = any(
                x0 <= row["bbox"][0] < x1 and row["bbox"][1] < item["bbox"][1]
                and row["bbox"][3] > item["bbox"][1]
                and re.match(r"\s*[\[(]?[a-d][\]).]\s*\S", row["text"], re.I)
                for row in text_lines)
            # Reject a question if its options cross the next stem's boundary.
            # Extending the rectangle would show part of a different question.
            option_rows_crossing_next = [
                row for row in text_lines
                if x0 <= row["bbox"][0] < x1 and y0 <= row["bbox"][1] < next_start
                and row["bbox"][3] > y1
                and re.match(r"\s*[\[(]?[a-d][\]).]\s*\S", row["text"], re.I)
            ]
            overlapping_options = any(
                row["bbox"][3] >= next_start - .2 for row in option_rows_crossing_next)
            if preceding_option_overlap or overlapping_options:
                continue
            if option_rows_crossing_next:
                y1 = min(next_start - 1, max(y1, max(row["bbox"][3] for row in option_rows_crossing_next) + .2))
            if y1-y0 < 24:
                continue
            clip = pymupdf.Rect(x0, y0, x1, y1)
            stem_text = " ".join(page.get_text(clip=clip).split())
            # Module pages also number headings and examples. Accept a crop as
            # a question only when its own text has question language, options,
            # or an explicit question mark; avoid counting section headings.
            question_cue = ("?" in stem_text
                            or re.search(r"\([a-d]\)", stem_text, re.I)
                            or re.search(r"\b(which|what|when|where|why|how|find|calculate|determine|evaluate|obtain|compute|select|identify|choose|give|report)\b",
                                          stem_text, re.I))
            minimum_text = 24 if require_question_cue else 4
            if len(stem_text) < minimum_text or (require_question_cue and not question_cue) or item["number"] in kept_numbers:
                continue
            boxes.append({"number": item["number"],
                          "bbox": [x0/width, y0/height, x1/width, y1/height]})
            kept_numbers.add(item["number"])
    boxes.sort(key=lambda item: item["number"])
    return boxes[:limit]


def assigned_exercise_groups(text: str) -> list[tuple[str, list[int]]]:
    """Parse explicitly numbered exercise assignments without model guessing."""
    groups = []
    pattern = re.compile(r"(?i)^\s*(intext\s+)?(?:ex(?:ercise)?\s*)?[- ]?\s*(\d+|[ivx]+)\s*[:.]?\s*(.*)$")
    for line in text.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        label = ("Intext Exercise-" if match.group(1) else "Exercise-") + match.group(2)
        numbers = set()
        body = match.group(3)
        exclusion = re.search(r"\bexcept\b(.*?)(?=\}|$)", body, re.I)
        excluded = set()
        if exclusion:
            excluded.update(int(n) for n in re.findall(r"(?<!\d)\d{1,3}(?!\d)", exclusion.group(1)))
            body = body[:exclusion.start()] + body[exclusion.end():]
        for first, last in re.findall(r"(?<!\d)(\d{1,3})\s*(?:to|[-–])\s*(\d{1,3})(?!\d)", body, re.I):
            low, high = int(first), int(last)
            if high >= low and high-low <= 100:
                numbers.update(range(low, high+1))
        without_ranges = re.sub(r"(?<!\d)\d{1,3}\s*(?:to|[-–])\s*\d{1,3}(?!\d)", " ", body, flags=re.I)
        numbers.update(int(n) for n in re.findall(r"(?<!\d)\d{1,3}(?!\d)", without_ranges))
        numbers.difference_update(excluded)
        if numbers:
            groups.append((label, sorted(numbers)))
    return groups


def is_answer_key_page(text: str) -> bool:
    if re.search(r"\banswer\s*key\b|\bsolutions?\s+to\s+(?:exercise|questions?)\b|\bsolution\s+manual\b", text, re.I):
        return True
    pairs = re.findall(r"\b\d{1,3}\.\s*\([a-d]\)", text, re.I)
    question_words = re.findall(r"\b(which|what|calculate|find|determine|following|select|correct|why|how)\b", text, re.I)
    return len(pairs) >= 10 and len(question_words) < 8


@lru_cache(maxsize=32)
def _module_exercise_anchors(path_text: str) -> tuple[tuple[tuple[int, bool, str], ...], tuple[tuple[int, str], ...]]:
    try:
        with pymupdf.open(path_text) as pdf:
            anchors, chapter_pages = [], []
            for i, page in enumerate(pdf):
                text = page.get_text().lower().replace("lonic", "ionic").replace("chnprrn", "chapter")
                if is_answer_key_page(text):
                    continue
                chapter_pages.append((i, text))
                normalized = re.sub(r"[^a-z0-9]+", " ", text)
                normalized = re.sub(r"\bexerc\s+se\b", "exercise", normalized)
                for heading in re.finditer(r"\b(intext\s+)?exercise\s+(\d+|[ivx]+)\b", normalized):
                    anchors.append((i, bool(heading.group(1)), heading.group(2)))
            return tuple(anchors), tuple(chapter_pages)
    except (OSError, RuntimeError, ValueError):
        return (), ()


def module_page_matches_exercise(path: Path, page_index: int, exercise: str,
                                 chapter: str = "") -> bool:
    """Require a nearby explicit section heading; number overlap alone is unsafe."""
    match = re.search(r"(\d+|[ivx]+)$", exercise.strip(), re.I)
    if not match:
        return False
    wanted = match.group(1).lower()
    is_intext = exercise.lower().startswith("intext")
    exercises, pages = _module_exercise_anchors(str(path))
    words = {word for word in re.findall(r"[a-z]+", chapter.lower().replace("lonic", "ionic"))
             if word not in {"and", "the", "chapter", "module"}}
    relevant_pages = [i for i, text in pages if i <= page_index
                      and re.search(r"\bchapter\s+\d+\b", text.replace("chnprrn", "chapter"))
                      and (not words or words.issubset(set(re.findall(r"[a-z]+", text))))]
    chapter_start = max(relevant_pages, default=-1)
    prior = [(i, intext, number) for i, intext, number in exercises
             if chapter_start <= i <= page_index and intext == is_intext]
    return bool(prior and prior[-1][2] == wanted and page_index-prior[-1][0] <= 30)


def module_exercise_range(path: Path, exercise: str, chapter: str) -> tuple[int, int] | None:
    match = re.search(r"(\d+|[ivx]+)$", exercise.strip(), re.I)
    if not match:
        return None
    wanted, is_intext = match.group(1).lower(), exercise.lower().startswith("intext")
    anchors, pages = _module_exercise_anchors(str(path))
    words = {word for word in re.findall(r"[a-z]+", chapter.lower().replace("lonic", "ionic"))
             if word not in {"and", "the", "chapter", "module"}}
    chapter_starts = [i for i, text in pages if re.search(r"\bchapter\s+\d+\b", text.replace("chnprrn", "chapter"))
                      and (not words or words.issubset(set(re.findall(r"[a-z]+", text))))]
    section_end = None
    if chapter_starts:
        chapter_start = chapter_starts[-1]
    else:
        # Some coaching modules use a named chapter heading rather than
        # “Chapter N”. Anchor IUPAC to its explicit section title and stop at
        # the next named chapter so later isomerism exercises cannot match.
        if "iupac" not in words:
            return None
        named_starts = [i for i, text in pages if i > 5
                        if "upac" in text[:180].lower() and "nomencl" in text[:180].lower()]
        if not named_starts:
            return None
        chapter_start = named_starts[0]
        section_end = next((i for i, text in pages if i > chapter_start
                            and re.search(r"isomer\w*", text[:100], re.I)), None)
    scoped = [(i, inline, number) for i, inline, number in anchors
              if i >= chapter_start and i-chapter_start <= 120
              and (section_end is None or i < section_end)]
    wanted_anchor = next((i for i, inline, number in scoped if inline == is_intext and number == wanted), None)
    if wanted_anchor is None:
        return None
    next_anchor = next((i for i, _, _ in scoped if i > wanted_anchor), wanted_anchor+31)
    range_end = min(next_anchor-1, wanted_anchor+30)
    if section_end is not None:
        range_end = min(range_end, section_end-1)
    return wanted_anchor, range_end


def indexed_text_question_crops(index_path: Path, subject: str, chapter: str,
                                exercise: str, numbers: list[int],
                                already_asked: set[str] | None = None) -> tuple[list[dict], set[int]]:
    """Retrieve assigned stems from searchable, chapter-matched module pages."""
    try:
        candidates = lookup(index_path, subject, chapter, exercise, numbers, limit=100)
    except (OSError, ValueError):
        return [], set()
    ranked_paths = list(dict.fromkeys(candidate["source_path"] for candidate in candidates))
    try:
        db = sqlite3.connect(f"file:{Path(index_path).expanduser()}?mode=ro", uri=True)
        try:
            module_rows = db.execute("SELECT path,cover_text FROM modules WHERE subject=? ORDER BY name", (subject,)).fetchall()
            paths = [row[0] for row in module_rows]
            if re.search(r"\biupac\b", chapter, re.I):
                named_paths = [path for path, cover in module_rows if "iupac" in cover.lower()]
                if named_paths:
                    ranked_paths = [path for path in ranked_paths if path in named_paths]
                    paths = named_paths
        finally:
            db.close()
    except sqlite3.Error:
        paths = ranked_paths
    ordered_paths = ranked_paths + [path for path in paths if path not in ranked_paths]
    selected, found = [], set()
    already_asked = already_asked if already_asked is not None else set()
    for path_text in ordered_paths:
        if found >= set(numbers):
            break
        path = Path(path_text)
        if not path.is_file():
            continue
        page_range = module_exercise_range(path, exercise, chapter)
        if not page_range:
            continue
        expected_hash = next((c["source_sha256"] for c in candidates if c["source_path"] == path_text), None)
        file_hash = digest(path)
        if expected_hash and expected_hash != file_hash:
            continue
        try:
            with pymupdf.open(path) as pdf:
                start, end = page_range
                for index in range(max(0, start), min(pdf.page_count, end+1)):
                    missing = set(numbers)-found
                    exact = [box for box in _text_question_crops(pdf[index], limit=100)
                             if box["number"] in missing]
                    page_number = index+1
                    if file_hash == REVIEWED_MODULE_HASH and page_number == 147 and 37 in missing:
                        exact.append({"number": 37, "bbox": [18/595, 708/842, 300/595, 790/842]})
                    reviewed_module_boxes = {
                        151: {15: [300/595, 148/842, 590/595, 229/842]},
                        157: {4: [16/595, 333/842, 290/595, 432/842],
                              9: [300/595, 174/842, 590/595, 271/842]},
                        158: {22: [300/595, 207/842, 590/595, 347/842]},
                    }
                    if file_hash == REVIEWED_MODULE_HASH:
                        for number, bbox in reviewed_module_boxes.get(page_number, {}).items():
                            if number in missing and number not in {box["number"] for box in exact}:
                                exact.append({"number": number, "bbox": bbox})
                    exact = _fresh_boxes({"sha256": file_hash, "path": str(path),
                                          "source_pages": [page_number]}, exact,
                                         already_asked, page_number)
                    if not exact:
                        continue
                    found.update(box["number"] for box in exact)
                    selected.append({"kind": "textbook", "id": f"{path.name}:p{page_number}:text",
                                     "path": str(path), "source_pages": [page_number],
                                     "sha256": file_hash, "chapter": chapter,
                                     "exercise": exercise,
                                     "question_numbers": [box["number"] for box in exact],
                                     "question_boxes": exact,
                                     "link_evidence": "Question IDs matched inside the chapter's explicitly headed module exercise."})
                    if found >= set(numbers):
                        break
        except (OSError, RuntimeError, ValueError):
            continue
    return selected, found


def explicit_iupac_module_plan(task: Item, index_path: Path, *, target: int = 20,
                               already_asked: set[str] | None = None) -> dict | None:
    """Build a small verified module set from the student's explicit IUPAC homework."""
    if not re.search(r"IUPAC\s+Module", task.text, re.I):
        return None
    assignments = dict(assigned_exercise_groups(task.text))
    selected, count = [], 0
    already_asked = already_asked if already_asked is not None else set()
    for exercise in ("Exercise-1", "Exercise-2", "Exercise-3", "Exercise-4"):
        numbers = assignments.get(exercise, [])
        if not numbers or count >= target:
            continue
        crops, _found = indexed_text_question_crops(
            index_path, "Chemistry", "IUPAC Nomenclature", exercise,
            numbers[:target-count], already_asked)
        for source in crops:
            remaining = target-count
            boxes = source.get("question_boxes", [])[:remaining]
            if not boxes:
                continue
            selected.append({**source, "question_boxes": boxes,
                             "link_evidence": "Exact assigned module question numbers matched the IUPAC chapter and exercise headings."})
            count += len(boxes)
            if count >= target:
                break
    if not selected:
        return None
    question_numbers = sorted({box["number"] for source in selected for box in source["question_boxes"]})
    module_task = Item(task.chat_id, task.message_id, task.sent,
                       "IUPAC Module assigned questions from the Telegram homework message; remaining numbered module work is tracked as backlog.",
                       task.source_name, task.path, task.status, task.chat_role)
    return {"task": module_task, "subject": "Chemistry", "chapter": "IUPAC Nomenclature",
            "exercise": "Telegram assigned module exercises", "sources": selected,
            "unresolved": [], "question_numbers": question_numbers,
            "minutes_per_question": 3}


def _whole_sheet_crops(entry: dict, exercise: str, roles, *, limit: int = 30,
                       already_asked: set[str] | None = None) -> tuple[list[dict], list[str]]:
    """Find every clearly numbered question on an explicitly assigned whole sheet."""
    path = Path(entry["path"])
    selected, problems = [], []
    remaining = limit
    already_asked = already_asked if already_asked is not None else set()
    # These two scanned sheets were manually inspected because they are
    # official material for the Dec 6 test, but contain no OCR text. Bind the
    # page map to the exact reviewed file digest so a replacement file cannot
    # inherit these question boundaries.
    reviewed_pages = {
        "857de89452ab8437196f11429d5fb16e51fcbda4049362c0efe30739204a9b16": {
            1: [(n, y0, y1) for n, y0, y1 in zip(
                range(1, 11),
                (76, 135, 193, 252, 307, 363, 420, 476, 532, 592),
                (132, 190, 249, 304, 360, 417, 473, 529, 589, 674))]},
        "daffc52a7c9686ee69193f340acfa25b940796c1b38ced75586b70af7e1f92a4": {
            12: [(n, y0, y1) for n, y0, y1 in zip(
                range(1, 9), (238, 300, 363, 411, 475, 540, 602, 657),
                (297, 360, 408, 472, 537, 599, 654, 782))],
            13: [(n, y0, y1) for n, y0, y1 in zip(
                range(9, 16), (32, 98, 160, 287, 390, 500, 610),
                (94, 156, 287, 390, 500, 620, 820))],
            14: [(n, y0, y1) for n, y0, y1 in zip(
                range(16, 21), (16, 142, 374, 548, 690),
                (138, 370, 544, 686, 820))]},
        # Visually checked against the exact Telegram PDF digests. These maps
        # let the daily planner crop the stable scanned sheets without waiting
        # for the 12B vision model to rediscover the same numbered regions.
        "d14d7b7bde6f45383627df4823d324054383213961d8cb8bfcb22dec14558d61": {
            1: [(1, 244, 410), (2, 414, 752)],
            2: [(3, 45, 232), (4, 236, 372), (5, 374, 584), (6, 588, 783)],
            3: [(7, 48, 252), (8, 256, 410), (9, 412, 598)],
            4: [(11, 45, 186), (12, 200, 438), (13, 440, 562), (14, 565, 802)],
            5: [(15, 35, 170), (16, 174, 386), (17, 390, 516), (18, 520, 800)],
            # Q20 shares its page with a printed answer table immediately
            # below the choices; stop the crop above that heading.
            6: [(19, 30, 155), (20, 158, 260)]},
        "cae19072ae78b74f9491cfc65864ffd28f11ef472436b8c34d3d6be9dea0c5f5": {
            1: [(1, 244, 293), (2, 294, 365), (3, 367, 407), (4, 408, 473),
                (5, 474, 551), (6, 552, 625), (7, 626, 695), (8, 696, 790)],
            2: [(9, 8, 111), (10, 112, 205)],
            # DPP 36 continuation pages; these questions were not assigned in
            # the earlier DPP 35 packet.
            5: [(1, 207, 257), (2, 260, 343), (3, 346, 501), (4, 504, 560),
                (5, 563, 629), (6, 632, 760)],
            6: [(7, 42, 132), (8, 136, 240), (9, 244, 306), (10, 310, 376),
                (11, 380, 510)]},
        # Dec 9 Viscosity DPP, visually checked. Page 2 also has a printed key
        # below the question area; the bounds stop before it.
        VISCOSITY_DPP_SHA256: {
            1: [(1, 90, 181), (2, 183, 278), (3, 280, 353), (4, 355, 470),
                (5, 472, 580), (6, 582, 663), (7, 665, 725), (8, 727, 778),
                (9, 780, 814), (10, 815, 842)],
            2: [(11, 48, 185), (12, 186, 274), (13, 275, 355), (14, 356, 443),
                (15, 444, 536), (16, 537, 624), (17, 625, 720)]},
        # Binomial DPP attached to the Dec 11 Telegram homework. The scanned
        # pages were visually checked: PDF pages 2–5 contain DPP-1 Q1–30.
        "2dae3a6f132e25660cfa4c045c17b797775db26009908aa62721265515c32941": {
            2: [(1, 250, 330), (2, 331, 389), (3, 390, 456),
                (4, 470, 584), (5, 590, 672), (6, 678, 770)],
            3: [(7, 35, 112), (8, 113, 176), (9, 177, 235),
                (10, 236, 300), (11, 301, 365), (12, 366, 450),
                (13, 451, 520), (14, 521, 600), (15, 601, 690),
                (16, 691, 805)],
            4: [(17, 42, 112), (18, 113, 178), (19, 179, 250),
                (20, 251, 325), (21, 326, 400), (22, 401, 475),
                (23, 476, 550), (24, 551, 625), (25, 626, 710)],
            5: [(26, 45, 150), (27, 151, 260), (28, 261, 365),
                (29, 366, 475), (30, 476, 590)]},
        # Fluid DPP Basic sheet. This is a two-column page with printed answers
        # below several problems; bounds stop before each answer and preserve
        # the column so the packet cannot expose an answer line.
        "8aedfb12d1fab546f88e6a36cb181d928d2b9593b88a64ff4718325c9fb39127": {
            1: [(1, 8, 155, 296, 235), (2, 8, 252, 296, 300),
                (3, 8, 300, 296, 370), (4, 8, 382, 296, 430),
                (5, 8, 446, 296, 480), (6, 8, 501, 296, 580),
                (7, 295, 130, 585, 200), (8, 295, 210, 585, 262),
                (9, 295, 278, 585, 365), (10, 295, 382, 585, 435),
                (12, 295, 447, 585, 490)]},
    }
    reviewed = reviewed_pages.get(digest(path))
    if reviewed:
        with pymupdf.open(path) as pdf:
            for page_number, ranges in reviewed.items():
                if page_number not in set(entry.get("source_pages") or reviewed):
                    continue
                if remaining <= 0:
                    break
                boxes = []
                for row in ranges:
                    if len(row) == 3:
                        number, y0, y1 = row
                        x0, x1 = 22, 550
                    else:
                        number, x0, y0, x1, y1 = row
                    boxes.append({"number": number,
                                  "bbox": [x0/595, y0/842, x1/595, y1/842]})
                boxes = _fresh_boxes({**entry, "source_pages": [page_number]}, boxes,
                                     already_asked, page_number, remaining)
                if not boxes:
                    continue
                remaining -= len(boxes)
                selected.append({**entry, "source_pages": [page_number],
                                 "question_boxes": boxes,
                                 "link_evidence": "Question page and boundaries manually checked against the exact local PDF digest."})
        return selected, problems
    with pymupdf.open(path) as pdf:
        # Stop once the requested number of verified questions has been found.
        for page_num in entry["source_pages"]:
            page_text = pdf[page_num-1].get_text()
            # A whole assigned sheet can use diagrams or chemical structures
            # instead of searchable sentence text. Its explicit sheet heading
            # and standalone question numbers are sufficient to bound regions.
            text_boxes = (_text_question_crops(pdf[page_num-1], limit=1000,
                                               require_question_cue=False)
                          if len(page_text.strip()) >= 150 else [])
            had_readable_questions = bool(text_boxes)
            text_boxes = _fresh_boxes({**entry, "source_pages": [page_num]}, text_boxes,
                                      already_asked, page_num, remaining)
            if text_boxes:
                selected.append({**entry, "source_pages": [page_num],
                                 "question_boxes": text_boxes,
                                 "link_evidence": "Question numbering and regions extracted from embedded PDF text."})
                remaining -= len(text_boxes)
                if remaining <= 0:
                    break
                continue
            # Do not ask vision to rediscover question regions that are already
            # readable in PDF text but exhausted by the no-repeat ledger.
            if had_readable_questions:
                continue
            if roles is None:
                continue
            heading = " ".join(pdf[page_num-1].get_text().splitlines()[:5])
            if re.search(r"answer\s*key|\bsolutions?\b|\bhints?\b", heading, re.I):
                continue
            image = pdf[page_num-1].get_pixmap(matrix=pymupdf.Matrix(.75, .75),
                                                alpha=False).tobytes("png")
            prompt = ("This is an explicitly assigned complete JEE homework sheet. List every "
                      "clearly visible question number on this page and draw the complete question "
                      "and options only. Exclude solutions, answer keys, examples, and notes. "
                      "If the page contains solutions or boundaries are unclear, report no match.\n"
                      + json.dumps({"exercise": exercise, "page": page_num}))
            try:
                result = roles.ask("locator", prompt, VERIFY_SCHEMA, [image])
            except TimeoutError:
                problems.append(f"Local vision could not inspect {path.name} page {page_num}")
                break
            except (OSError, ValueError, KeyError, RuntimeError):
                problems.append(f"Local vision could not inspect {path.name} page {page_num}")
                continue
            visible = {n for n in result.get("visible_question_numbers", [])
                       if isinstance(n, int) and 0 < n < 1000}
            boxes = _boxes(result, visible)
            boxes = _fresh_boxes({**entry, "source_pages": [page_num]}, boxes,
                                 already_asked, page_num, remaining)
            page_questions = {box["number"] for box in boxes}
            if not page_questions:
                continue
            boxes = sorted(boxes, key=lambda box: box["number"])[:remaining]
            if not boxes:
                break
            selected.append({**entry, "source_pages": [page_num], "question_boxes": boxes,
                             "link_evidence": str(result.get("evidence", ""))[:500]})
            remaining -= len(boxes)
            if remaining <= 0:
                break
    return selected, problems


def reviewed_test_chapter_plan(task: Item, items: list[Item], index_path: Path,
                               roles, already_asked: set[str]) -> dict | None:
    """Use verified module chapter spans when OCR headings fail retrieval.

    Spans are bound to the exact source digest. Physics shares a larger chapter,
    so only questions with surface tension evidence are eligible.
    """
    topic = assessment_topic(task)
    subject = subject_of(task)
    scopes = {
        "Chemistry": (r"\bionic\s+equilibrium\b", "9682853d0e69ce65207ed8a46615c0ed36aad1d6420ec4371b964ae8d411023b", 145, 167),
        "Mathematics": (r"\bbinomial\s+theorem\b", "05d56e5db18a06e39166271d31f8abb2ca140bc6c61e199a0085a48e5c1424ae", 151, 167),
        "Physics": (r"\bsurface\s+tension\b", "54f3548c4befb3baad3614b69ba6e02a500e3c34d85b909a6e3f61109d7c41a2", 74, 94),
    }
    if subject not in scopes:
        return None
    pattern, sha, first, last = scopes[subject]
    if not re.search(pattern, topic, re.I):
        return None
    try:
        with sqlite3.connect(f"file:{Path(index_path).expanduser()}?mode=ro", uri=True) as db:
            row = db.execute("SELECT path FROM modules WHERE subject=? AND sha256=?", (subject, sha)).fetchone()
        if not row or not Path(row[0]).is_file() or digest(Path(row[0])) != sha:
            return None
        path = Path(row[0])
        seen = set(already_asked)
        module = []
        with pymupdf.open(path) as pdf:
            for number in range(first, min(last, pdf.page_count) + 1):
                page = pdf[number - 1]
                boxes = [b for b in _text_question_crops(page, limit=100) if 0 < b["number"] < 100]
                if subject == "Physics":
                    def relevant(box):
                        x0, y0, x1, y1 = box["bbox"]
                        rect = pymupdf.Rect(x0*page.rect.width, y0*page.rect.height,
                                            x1*page.rect.width, y1*page.rect.height)
                        text = page.get_text(clip=rect)
                        return (bool(re.search(r"surface\s*(tension|energy|area)|capillar|soap\s*(bubble|film)|liquid\s*(drop|film)|angle of contact|droplet|rain\s*drop", text, re.I))
                                and not re.search(r"longitudinal stress|young.s modulus|shear modulus", text, re.I))
                    boxes = [box for box in boxes if relevant(box)]
                boxes = _fresh_boxes({"sha256": sha}, boxes, seen, number)
                if boxes:
                    module.append({"kind": "textbook", "id": f"{path.name}:p{number}:test",
                                   "path": str(path), "source_pages": [number], "sha256": sha,
                                   "chapter": topic, "question_boxes": boxes,
                                   "link_evidence": "Digest checked against reviewed chapter span; question regions extracted from source text."})
        practice = []
        if subject == "Mathematics":
            dpp_sha = "2dae3a6f132e25660cfa4c045c17b797775db26009908aa62721265515c32941"
            for item in items:
                if item.path and item.path.is_file() and "binomial" in item.source_name.lower() and "dpp" in item.source_name.lower() and digest(item.path) == dpp_sha:
                    practice, _ = _whole_sheet_crops({"kind": "telegram", "id": item.key, "path": str(item.path),
                        "source_pages": [2, 3, 4, 5], "sha256": dpp_sha, "chapter": topic},
                        "Binomial DPP", roles, limit=10, already_asked=seen)
                    break
        practice_count = sum(len(s["question_boxes"]) for s in practice)
        remaining = max(10, 20 - practice_count)
        chosen = []
        for source in module:
            if remaining <= 0:
                break
            boxes = source["question_boxes"][:remaining]
            chosen.append({**source, "question_boxes": boxes})
            remaining -= len(boxes)
        if remaining > 0:
            return None
        fallback = None if practice_count >= 8 else (
            "No sufficiently large fresh matching DPP was verified; additional chapter-matched module questions are used.")
        return {"task": task, "subject": subject, "chapter": topic, "exercise": "Test revision",
                "sources": chosen + practice, "unresolved": [], "fallback": fallback,
                "question_numbers": [], "minutes_per_question": 3}
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        return None


def source_plan(task: Item, items: list[Item], index_path: Path, roles,
                *, max_source_pages: int = 25,
                already_asked: set[str] | None = None) -> dict:
    already_asked = already_asked if already_asked is not None else set()
    if task.status == "test_review":
        reviewed = reviewed_test_chapter_plan(task, items, index_path, roles, already_asked)
        if reviewed:
            return reviewed
    historical_dpp = explicit_dpp_pages(task, items)
    if historical_dpp:
        item, pages = historical_dpp
        expected_dpp8 = {question_history_key(
            {"path": str(item.path), "sha256": digest(item.path)}, page, number)
            for page in pages for number in range(1, 31)}
        if re.search(r"\bDPP\s*[-#]?\s*0*8\b", task.text, re.I) and \
                len(expected_dpp8 & already_asked) >= 20:
            return {"task": task, "subject": "Chemistry", "chapter": "IUPAC Nomenclature",
                    "exercise": "DPP 8", "sources": [],
                    "unresolved": ["DPP 8 questions are already recorded in earlier packets; skipped to prevent repeats."],
                    "question_numbers": [], "minutes_per_question": 2}
        entry = {"kind": "telegram", "id": item.key, "path": str(item.path),
                 "source_pages": pages, "sha256": digest(item.path),
                 "chapter": "IUPAC Nomenclature", "exercise": "DPP 8",
                 "link_evidence": "Telegram names IUPAC DPP-8 and the original worksheet contains the matching DPP-8 heading."}
        sources, problems = _whole_sheet_crops(entry, "DPP 8", roles, limit=1000,
                                               already_asked=already_asked)
        numbers = sorted({box["number"] for source in sources for box in source["question_boxes"]})
        unresolved = list(problems)
        if not sources or len(numbers) < 20:
            unresolved.append(f"Only {len(numbers)} DPP-8 question regions were verified; at least 20 are required")
        return {"task": task, "subject": "Chemistry", "chapter": "IUPAC Nomenclature",
                "exercise": "DPP 8", "sources": sources, "unresolved": unresolved,
                "question_numbers": numbers, "minutes_per_question": 2}
    preverified_standalone_dpp = bool(
        task.status == "downloaded" and not task.text.strip() and task.path
        and task.path.is_file() and "dpp" in task.source_name.lower()
        and digest(task.path) == VISCOSITY_DPP_SHA256)
    candidates = [task] if preverified_standalone_dpp else nearby_candidates(task, items)
    if task.path and task.path.suffix.lower() == ".pdf" and task.path.is_file() and not answer_source(task):
        candidates.insert(0, task)
    candidates = list({item.key: item for item in candidates}.values())
    subject = subject_of(task)
    prompt = ("Link the exact JEE homework message to source PDFs. The candidate IDs are real "
              "same-chat nearby posts; choose only directly assigned sheets. If this refers to "
              "a textbook module, provide the chapter, exercise and explicitly assigned question "
              "numbers. A DPP number is a sheet number, NOT a question number: for 'DPP 6 all' "
              "return an empty question_numbers list. Do not choose answer keys or fabricate a "
              "chapter. Empty lists are valid.\n"
              + json.dumps({"task": {"id": task.key, "text": task.text, "name": task.source_name},
                            "candidates": [{"id": x.key, "name": x.source_name,
                                            "caption": x.text[:350], "minutes_apart":
                                            round(abs((x.sent-task.sent).total_seconds())/60, 1)}
                                           for x in candidates]}, ensure_ascii=False))
    assigned_dpp = []
    if re.search(r"\bfrom\s+module\b", task.text, re.I) and subject in SUBJECTS:
        chapter_hint = None
        for companion in items:
            if (companion.chat_id != task.chat_id or companion.key == task.key
                    or companion.sent.date() != task.sent.date()
                    or subject_of(companion) != subject
                    or not re.search(r"\bfrom\s+dpp\b", companion.text, re.I)):
                continue
            for attachment in nearby_candidates(companion, items):
                chapter_hint = _chapter_hint(attachment, subject)
                if chapter_hint:
                    break
            if chapter_hint:
                break
        if chapter_hint:
            proposal = {"subject": subject, "source_ids": [],
                        "chapter": chapter_hint, "exercise": "Telegram module assignment",
                        "question_numbers": [],
                        "reason": "Same-day, same-subject DPP attachment identifies the module homework chapter."}
        elif not candidates:
            proposal = {"subject": subject, "source_ids": [], "chapter": "",
                        "exercise": "", "question_numbers": [],
                        "reason": "No same-day chapter evidence or direct source; leave this backlog item pending."}
        else:
            proposal = roles.ask("linker", prompt, LINK_SCHEMA)
    elif re.search(r"\bfrom\s+dpp\b", task.text, re.I) and subject in SUBJECTS:
        attachments = [item for item in candidates if "dpp" in item.source_name.lower()]
        chapter_hint = next((_chapter_hint(item, subject) for item in attachments
                             if _chapter_hint(item, subject)), None)
        if len(attachments) == 1 and chapter_hint:
            dpp_line = next((line for line in reversed(task.text.splitlines())
                             if re.search(r"\bdpp\b", line, re.I)
                             and re.search(r"\d", line)), "")
            body = re.sub(r"(?i)^.*?\bdpp\s*[-#]?\s*\d*\s*(?:que(?:stions?)?|q(?:s)?)?\s*", "", dpp_line)
            assigned = set()
            for first, last in re.findall(r"(?<!\d)(\d{1,3})\s*(?:to|[-–])\s*(\d{1,3})(?!\d)", body, re.I):
                lo, hi = int(first), int(last)
                if hi >= lo and hi-lo <= 100:
                    assigned.update(range(lo, hi+1))
            remaining = re.sub(r"(?<!\d)\d{1,3}\s*(?:to|[-–])\s*\d{1,3}(?!\d)", " ", body, flags=re.I)
            assigned.update(int(value) for value in re.findall(r"(?<!\d)\d{1,3}(?!\d)", remaining))
            assigned_dpp = sorted(assigned)
            proposal = {"subject": subject, "source_ids": [attachments[0].key],
                        "chapter": chapter_hint, "exercise": dpp_line.strip()[:100],
                        "question_numbers": assigned_dpp,
                        "reason": "Explicit Telegram DPP assignment linked to its adjacent named PDF."}
        elif candidates:
            proposal = roles.ask("linker", prompt, LINK_SCHEMA)
        else:
            proposal = {"subject": subject, "source_ids": [], "chapter": chapter_hint or "",
                        "exercise": "", "question_numbers": [],
                        "reason": "No directly linked DPP PDF was found; leave the assignment pending."}
    elif task.status == "test_review":
        # This task comes from a parsed official test schedule. The exact
        # chapter is already known and topic-matched DPP files were selected
        # by filename/content aliases above; the linker adds latency without
        # adding evidence for this case.
        proposal = {"subject": subject_of(task), "source_ids": [item.key for item in candidates],
                    "chapter": assessment_topic(task), "exercise": "", "question_numbers": [],
                    "reason": "Explicit assessment notice and topic-matched local sources."}
    elif preverified_standalone_dpp:
        proposal = {"subject": "Physics", "source_ids": [task.key],
                    "chapter": "Viscosity", "exercise": "Viscosity DPP",
                    "question_numbers": [],
                    "reason": "The Telegram DPP is an exact, visually mapped standalone Viscosity sheet."}
    elif task.status == "text_homework" and not candidates:
        proposal = {"subject": subject, "source_ids": [], "chapter": "",
                    "exercise": "", "question_numbers": [],
                    "reason": "No directly linked local source was found; leave this backlog item pending."}
    else:
        proposal = roles.ask("linker", prompt, LINK_SCHEMA)
    subject = subject or proposal.get("subject")
    if subject not in SUBJECTS:
        subject = None
    allowed = {item.key: item for item in candidates}
    ids = [key for key in proposal.get("source_ids", []) if isinstance(key, str) and key in allowed]
    if historical_dpp:
        ids.insert(0, historical_dpp[0].key)
    if task.status == "test_review":
        # Keep topic-matched archived DPPs in the evidence set even if the
        # planner focuses its prose on the module source.
        ids.extend(item.key for item in candidates if item.source_name.lower().find("dpp") >= 0)
    if task.key in allowed and is_task(task):
        ids.insert(0, task.key)
    linked = []
    total = 0
    for key in dict.fromkeys(ids):
        item = allowed[key]
        try:
            with pymupdf.open(item.path) as source:
                if not source.is_pdf or source.needs_pass or source.page_count < 1:
                    continue
                reviewed_pages = {
                    "857de89452ab8437196f11429d5fb16e51fcbda4049362c0efe30739204a9b16": [1],
                    "daffc52a7c9686ee69193f340acfa25b940796c1b38ced75586b70af7e1f92a4": [12, 13],
                    "2dae3a6f132e25660cfa4c045c17b797775db26009908aa62721265515c32941": [2, 3, 4, 5],
                }.get(digest(item.path))
                source_pages = (historical_dpp[1] if historical_dpp and item.key == historical_dpp[0].key
                                else reviewed_pages or list(range(1, source.page_count+1)))
                count = len(source_pages)
            if total + count > max_source_pages:
                continue
            # A partial DPP assignment cannot safely receive the whole sheet.
            # It will need per-question crop verification, handled below.
            linked.append({"kind": "telegram", "id": item.key, "path": str(item.path),
                           "source_pages": source_pages, "sha256": digest(item.path),
                           "link_evidence": proposal.get("reason", "")[:500]})
            total += count
        except (OSError, RuntimeError, ValueError):
            continue
    chapter = (assessment_topic(task) if task.status == "test_review" else
               str(proposal.get("chapter", "")).strip())[:120]
    exercise = str(proposal.get("exercise", "")).strip()[:100]
    numbers = sorted({x for x in proposal.get("question_numbers", []) if isinstance(x, int) and 0 < x < 1000})
    unresolved = []
    direct_found: set[int] = set()
    fallback = None
    whole_sheet = (task.status == "test_review" or preverified_standalone_dpp
                   or (not numbers and bool(re.search(r"\b(all|complete|entire)\b", task.text, re.I))))
    if task.status == "test_review" and chapter and subject in SUBJECTS and index_path.is_file():
        textbook_candidates = topic_page_candidates(index_path, subject, chapter, limit=24)
        if not textbook_candidates:
            unresolved.append("Textbook index could not find a question page for this chapter")
        existing = {(entry["path"], page) for entry in linked for page in entry["source_pages"]}
        for candidate in textbook_candidates:
            path = Path(candidate["source_path"])
            page_number = int(candidate["pdf_page_index"])+1
            if (not path.is_file() or answer_source(Item(0, 0, task.sent, "", path.name, path, "downloaded"))
                    or (str(path), page_number) in existing):
                continue
            if total >= max_source_pages:
                break
            linked.append({"kind": "textbook", "id": f"{path.name}:p{page_number}",
                           "path": str(path), "source_pages": [page_number],
                           "sha256": candidate["source_sha256"], "chapter": chapter,
                           "exercise": exercise, "question_numbers": [],
                           "link_evidence": "Local module page ranked for the official test chapter; question locations still require vision verification."})
            total += 1
            existing.add((str(path), page_number))
    if (re.search(r"\b(?:que(?:stion)?s?|qns?)\s*\d", task.text, re.I)
            and not numbers and not assigned_exercise_groups(task.text)):
        linked = []
        unresolved.append("Numbered subset in assignment was not extracted; full sheet omitted")
    if numbers and linked:
        if len(numbers) > 30:
            unresolved.append("Assigned more than 30 numbered questions; sheet crop budget exceeded")
            linked = []
        else:
            cropped, found = [], set()
            for entry in linked:
                try:
                    selected, discovered = _direct_question_crops(
                        entry, set(numbers)-found, exercise, roles, already_asked)
                    cropped.extend(selected)
                    found |= discovered
                except (OSError, ValueError, RuntimeError, TimeoutError):
                    unresolved.append("Local vision could not verify sheet question boundaries")
                    break
            linked = cropped
            total = len(linked)
            direct_found = found
            if found != set(numbers):
                unresolved.append(f"Sheet question crops not verified: {sorted(set(numbers)-found)}")
    elif whole_sheet and linked and task.status != "test_review":
        cropped = []
        for entry in linked:
            selected, problems = _whole_sheet_crops(entry, exercise, roles, limit=1000,
                                                    already_asked=already_asked)
            unresolved.extend(problems)
            if not selected:
                unresolved.append(f"No verified questions found in {Path(entry['path']).name}")
            cropped.extend(selected)
        linked = cropped
        direct_found = {box["number"] for entry in linked for box in entry["question_boxes"]}
        numbers = sorted(direct_found)
    elif whole_sheet and linked:
        cropped, problems = [], []
        categories = {
            "module": [entry for entry in linked if entry.get("kind") == "textbook" or re.search(r"module|exercise", entry.get("path", ""), re.I)],
            "dpp": [entry for entry in linked if re.search(r"\bdpp\b", entry.get("path", ""), re.I)],
            "archive": [],
        }
        for category in ("module", "dpp"):
            category_count = 0
            # Eleven module questions leave room for a source with only nine
            # fresh DPP questions while keeping the total at 20 and the mix
            # within two questions of even.
            category_target = 11 if category == "module" else 10
            for entry in categories[category]:
                if category_count >= category_target:
                    break
                try:
                    selected, issues = _whole_sheet_crops(entry, exercise, roles,
                                                          limit=category_target-category_count,
                                                          already_asked=already_asked)
                    cropped.extend(selected)
                    count = sum(len(part.get("question_boxes", [])) for part in selected)
                    category_count += count
                    problems.extend(issues)
                except (OSError, ValueError, RuntimeError, TimeoutError):
                    problems.append(f"Local vision could not verify {category.upper()} question boundaries")
            if category_count < category_target:
                if category == "dpp":
                    needed = 10-category_count
                    archive = archive_practice_pages(items, subject, chapter,
                                                     limit=needed, already_asked=already_asked,
                                                     roles=roles)
                    archive_count = sum(len(entry["question_boxes"]) for entry in archive)
                    if archive_count >= min(needed, 8):
                        categories["archive"] = archive
                        fallback = (f"Only {category_count} matching DPP questions were found. "
                                    f"Added {archive_count} verified questions from {Path(archive[0]['path']).name} "
                                    "as a labeled archive-practice substitute.")
                        cropped.extend(archive)
                    elif category_count >= 8:
                        fallback = (f"Using {category_count} fresh matching DPP questions; "
                                    "the source has no further unused chapter-matched questions. "
                                    "The module selection is expanded to keep the assignment at 20 or more and balanced.")
                    else:
                        unresolved.append(f"Only {category_count} DPP questions and {archive_count} archive substitutes were verified; at least 8 fresh practice questions are required")
                else:
                    unresolved.append(f"Only {category_count} {category.upper()} questions were verified for the test chapter; 10 are required")
        linked = cropped
        total = len(linked)
        direct_found = {box["number"] for entry in linked for box in entry.get("question_boxes", [])}
        numbers = sorted(direct_found)
        unresolved.extend(problems)
    if chapter and numbers and set(numbers) != direct_found and subject in SUBJECTS and index_path.is_file():
        try:
            matches = lookup(index_path, subject, chapter, exercise, numbers, limit=30)
        except (OSError, ValueError):
            matches = []
        matched_numbers = set(direct_found)
        checked_hashes = {}
        chapter_terms = {word for word in re.findall(r"[a-z]+", chapter.lower())
                         if word not in {"and", "the", "chapter", "module"}}
        for candidate in matches:
            if len(linked) >= 8 or total >= max_source_pages:
                break
            path = Path(candidate["source_path"])
            indexed_chapter_terms = set(candidate.get("chapter_terms_found", []))
            snippet = candidate.get("snippet", "").lower().replace("lonic", "ionic")
            chapter_evidence = indexed_chapter_terms | set(re.findall(r"[a-z]+", snippet))
            if chapter_terms and not chapter_terms.issubset(chapter_evidence):
                continue
            if not path.is_file() or answer_source(Item(0, 0, task.sent, "", path.name, path, "downloaded")):
                continue
            if path not in checked_hashes:
                checked_hashes[path] = digest(path)
            if checked_hashes[path] != candidate["source_sha256"]:
                continue
            with pymupdf.open(path) as source:
                index = candidate["pdf_page_index"]
                if not 0 <= index < source.page_count:
                    continue
                if not module_page_matches_exercise(path, index, exercise):
                    continue
                page = source[index]
                # Searchable pages already contain exact question boundaries.
                # Use those instead of waiting on image vision, but only when
                # the assigned IDs appear as actual question stems.
                embedded = _text_question_crops(page, limit=100)
                exact = [box for box in embedded
                         if box["number"] in set(numbers)-matched_numbers]
                if exact:
                    page_num = index + 1
                    linked.append({"kind": "textbook", "id": f"{path.name}:p{page_num}:text",
                                   "path": str(path), "source_pages": [page_num],
                                   "sha256": candidate["source_sha256"], "chapter": chapter,
                                   "exercise": exercise, "question_numbers": [b["number"] for b in exact],
                                   "question_boxes": exact,
                                   "link_evidence": "Assigned question numbers and boundaries read from embedded source-page text."})
                    matched_numbers.update(box["number"] for box in exact)
                    total += 1
                    if matched_numbers == set(numbers):
                        break
                    continue
                # Searchable text with no assigned IDs is evidence that this
                # page is the wrong exercise; skip it without an expensive
                # image-model call and continue to the exact indexed page.
                if page.get_text().strip():
                    continue
                image = source[index].get_pixmap(matrix=pymupdf.Matrix(.75, .75),
                                                 alpha=False).tobytes("png")
            question = ("Verify this *rendered page* is from the named chapter/exercise and "
                        "contains assigned question numbers. Report only numbers you can read "
                        "on the image. For each visible assigned question return its entire "
                        "question-and-options rectangle as normalized [x0,y0,x1,y1] in "
                        "question_boxes. Do not include solutions. If uncertain, matched=false.\n"
                        + json.dumps({"chapter": chapter, "exercise": exercise,
                                      "assigned_numbers": numbers, "candidate": candidate["snippet"]}))
            try:
                verified = roles.ask("locator", question, VERIFY_SCHEMA, [image])
            except (OSError, ValueError, KeyError, RuntimeError, TimeoutError):
                unresolved.append("Local vision verification unavailable for textbook pages")
                break
            boxes = _boxes(verified, set(numbers)-matched_numbers)
            if not boxes:
                continue
            page_num = index + 1
            if any(x["path"] == str(path) and page_num in x["source_pages"] for x in linked):
                continue
            linked.append({"kind": "textbook", "id": f"{path.name}:p{page_num}",
                           "path": str(path), "source_pages": [page_num],
                           "sha256": candidate["source_sha256"], "chapter": chapter,
                           "exercise": exercise, "question_numbers": sorted(box["number"] for box in boxes),
                           "question_boxes": boxes,
                           "link_evidence": str(verified["evidence"])[:500]})
            total += 1
            matched_numbers |= {box["number"] for box in boxes}
        if numbers and matched_numbers != set(numbers):
            unresolved.append(f"Textbook question crops not verified: {sorted(set(numbers)-matched_numbers)}")
    elif chapter and numbers and set(numbers) != direct_found:
        unresolved.append("Textbook questions or index are unresolved; source pages were not guessed")
    if chapter and subject in SUBJECTS and task.status != "test_review" and index_path.is_file():
        partial_module_gaps = []
        for assigned_exercise, assigned_numbers in assigned_exercise_groups(task.text):
            normalized_label = re.sub(r"[^a-z0-9]", "", assigned_exercise.lower())
            already = set()
            for entry in linked:
                label = re.sub(r"[^a-z0-9]", "", str(entry.get("exercise", "")).lower())
                if label == normalized_label:
                    already.update(entry.get("question_numbers", []))
            missing = sorted(set(assigned_numbers)-already)
            if not missing:
                continue
            extra, found = indexed_text_question_crops(index_path, subject, chapter,
                                                       assigned_exercise, missing,
                                                       already_asked)
            linked.extend(extra)
            if found != set(missing):
                gap = f"{assigned_exercise} questions not verified in any chapter-matched module page: {sorted(set(missing)-found)}"
                partial_module_gaps.append(gap)
            numbers = sorted(set(numbers) | set(found))
        if partial_module_gaps:
            if linked:
                fallback = (fallback + " | " if fallback else "") + \
                    "Partial module assignment: " + "; ".join(partial_module_gaps) + \
                    "; packet contains only source-verified assigned questions."
            else:
                unresolved.extend(partial_module_gaps)
    if not linked:
        unresolved.append("No source PDF could be linked with confidence")
    elif any(not entry.get("question_boxes") for entry in linked):
        unresolved.append("One or more source pages lack exact question boundaries")
    if linked and not any(entry.get("question_boxes") for entry in linked):
        unresolved.append("Exact question boundaries are unverified; automatic completion will abstain")
    return {"task": task, "subject": subject, "sources": linked,
            "chapter": chapter, "exercise": exercise, "question_numbers": numbers,
            "unresolved": unresolved, "fallback": fallback}


def source_category(source: dict) -> str:
    path = str(source.get("path", ""))
    if re.search(r"\bdpp\b", Path(path).name, re.I):
        return "dpp"
    if source.get("kind") == "textbook" or re.search(r"module|exercise", path, re.I):
        return "module"
    if source.get("kind") == "archive":
        return "archive"
    return "other"


def _cover(document: pymupdf.Document, day: date, plans: list[dict], note: dict) -> None:
    page = document.new_page()
    question_count = sum(len(source.get("question_boxes", []))
                         for plan in plans for source in plan.get("sources", []))
    context = note.get("planning_context", {})
    availability = context.get("study_availability", {})
    core = availability.get("daily_core", [])
    approved = context.get("approved_schedule", {})
    if approved.get("core_start") and approved.get("core_end"):
        core = [{"start": approved["core_start"], "end": approved["core_end"]}]
    navy, teal, ink = (0.07, 0.14, 0.23), (0.12, 0.62, 0.55), (0.13, 0.19, 0.26)
    muted, paper, line = (0.37, 0.43, 0.50), (0.96, 0.97, 0.98), (0.84, 0.87, 0.90)
    page.draw_rect(page.rect, color=paper, fill=paper)
    page.draw_rect(pymupdf.Rect(24, 24, 571, 818), color=line, width=1)
    page.draw_rect(pymupdf.Rect(25, 25, 570, 171), color=navy, fill=navy)
    page.draw_rect(pymupdf.Rect(25, 25, 32, 171), color=teal, fill=teal)
    page.insert_text((49, 53), "JEE PREP  /  DAILY STUDY BRIEF", fontsize=9,
                     fontname="hebo", color=(0.64, 0.89, 0.83))
    page.insert_text((49, 94), "Your work, clearly planned.", fontsize=24,
                     fontname="hebo", color=(1, 1, 1))
    page.insert_text((49, 131), day.strftime("%A  |  %d %B %Y"), fontsize=17,
                     fontname="helv", color=(0.91, 0.94, 0.97))
    tests = context.get("telegram_test_notices", [])
    nearest = min((test for test in tests if str(test.get("deadline", "")) >= day.isoformat()),
                  key=lambda test: test["deadline"], default=None)
    badge = f"TEST PREP  ·  {nearest['title']}  ·  {nearest['deadline']}" if nearest else "DAILY PRACTICE"
    page.draw_rect(pymupdf.Rect(360, 145, 550, 163), color=teal, fill=teal)
    page.insert_text((369, 158), badge[:31], fontsize=7.5, fontname="hebo", color=(1, 1, 1))

    budget = note.get("study_budget", {})
    stats = [(f"{question_count:02d}", "verified questions"),
             (f"{len(plans):02d}", "priority assignments"),
             (f"{budget.get('assigned_minutes', 0)}m", "estimated study time")]
    for i, (value, label) in enumerate(stats):
        x = 42 + i*174
        card = pymupdf.Rect(x, 190, x+158, 260)
        page.draw_rect(card, color=line, fill=(1, 1, 1), width=.8)
        page.insert_text((x+14, 225), value, fontsize=22, fontname="hebo", color=teal)
        page.insert_text((x+14, 246), label, fontsize=9, fontname="helv", color=muted)

    page.insert_text((43, 292), "TODAY'S WINDOW", fontsize=9, fontname="hebo", color=teal)
    window = "  |  ".join(f"{slot['start']} - {slot['end']} IST" for slot in core) or "No confirmed study window"
    page.insert_text((43, 313), window, fontsize=12, fontname="hebo", color=ink)
    approved_notes = []
    if approved.get("evening_start"):
        approved_notes.append(f"Optional evening  ·  {approved['evening_start']} IST  ·  60 min")
    if approved.get("focus_subjects"):
        mode = "only" if approved.get("focus_mode") == "only" else "priority"
        approved_notes.append(f"Approved focus  ·  {', '.join(approved['focus_subjects'])}  ·  {mode}")
    if approved_notes:
        page.insert_text((43, 331), "  |  ".join(approved_notes)[:100], fontsize=8.5, color=muted)
    event = next((e for e in context.get("upcoming_timetable_events", [])
                  if e.get("date") == day.isoformat()), None)
    if event:
        page.insert_text((43, 352), f"CLASS  |  {event.get('activity', 'Scheduled class')}  |  "
                         f"{event.get('start') or 'time not listed'}–{event.get('end') or ''}",
                         fontsize=9, color=ink)
    if nearest:
        topics = ", ".join(f"{t.get('subject')}: {t.get('topic')}" for t in nearest.get("subjects", []))
        page.insert_textbox(pymupdf.Rect(43, 362, 550, 393),
                            f"NEXT TEST  |  {nearest['title']} by {nearest['deadline']}  |  {topics}",
                            fontsize=8.5, fontname="helv", color=muted)

    section_y = 410
    page.insert_text((43, section_y), "PRIORITY ASSIGNMENTS", fontsize=9, fontname="hebo", color=teal)
    cards_start, bottom = 422, 786
    card_h = max(43, min(94, (bottom-cards_start)/max(1, len(plans))))
    for i, plan in enumerate(plans):
        top = cards_start + i*card_h
        card = pymupdf.Rect(42, top, 552, top+card_h-7)
        page.draw_rect(card, color=line, fill=(1, 1, 1), width=.7)
        title = f"{i+1:02d}  {plan['subject'] or 'Subject to confirm'}  /  {plan.get('chapter') or 'Chapter to confirm'}"
        page.insert_textbox(pymupdf.Rect(54, top+12, 539, top+31), title[:86],
                            fontsize=11, fontname="hebo", color=ink)
        counts = Counter()
        for source in plan.get("sources", []):
            category = source_category(source)
            counts[category] += len(source.get("question_boxes", []))
        source_line = "  |  ".join(f"{label.title()} {counts[label]}" for label in ("module", "dpp", "archive")
                                   if counts[label])
        descriptor = ("Test-chapter revision" if plan["task"].status == "test_review"
                      else "Recent test consolidation" if plan["task"].status == "supplemental"
                      and plan["task"].source_name == "Unsubmitted recent test practice"
                      else "Class homework")
        page.insert_textbox(pymupdf.Rect(54, top+34, 539, top+card_h-12),
                            f"{descriptor}  |  {sum(counts.values())} questions  |  {source_line}",
                            fontsize=8.5, fontname="helv", color=muted)

    page.draw_line((43, 798), (552, 798), color=line, width=.8)
    page.insert_text((43, 811), "4 questions per page  |  Working space  |  Earlier module/DPP questions are checked",
                     fontsize=7.5, fontname="helv", color=muted)


def _trim_question_bbox(page: pymupdf.Page, bbox: list[float], number: int) -> list[float]:
    """Prevent a loose locator box from including the next numbered stem."""
    rect = page.rect
    x0, y0, x1, y1 = (rect.x0 + bbox[0]*rect.width, rect.y0 + bbox[1]*rect.height,
                      rect.x0 + bbox[2]*rect.width, rect.y0 + bbox[3]*rect.height)
    stems = []
    for block in page.get_text("dict", sort=True).get("blocks", []):
        for line in block.get("lines", []):
            text = "".join(span.get("text", "") for span in line.get("spans", []))
            match = re.match(r"\s*(?:Q(?:uestion)?\s*)?(\d{1,3})\s*[.):]\s+\S", text, re.I)
            if match:
                stems.append((int(match.group(1)), line["bbox"]))
    own = [box for n, box in stems if n == number and y0 - 8 <= box[1] <= y0 + 45
           and x0 <= box[0] <= x1]
    column_x = min(own, key=lambda box: abs(box[1]-y0))[0] if own else (x0+x1)/2
    midpoint = rect.width * .5
    following = [box for n, box in stems if n != number and box[1] > y0 + 18
                 and box[1] < y1 and ((box[0] < midpoint) == (column_x < midpoint))
                 and box[0] < x1 and box[2] > x0]
    if following:
        y1 = min(y1, min(box[1] for box in following) - 3)
    if y1 <= y0:
        raise ValueError(f"Question {number} has no safe crop after the next-question boundary")
    return [(x0-rect.x0)/rect.width, (y0-rect.y0)/rect.height,
            (x1-rect.x0)/rect.width, (y1-rect.y0)/rect.height]


def _crop_page_pixmap(page_pixmap: pymupdf.Pixmap, clip: pymupdf.Rect,
                      matrix: pymupdf.Matrix) -> pymupdf.Pixmap:
    """Crop a cached rendered page without decoding embedded scans again."""
    device = clip * matrix
    x0 = max(0, math.floor(device.x0) - page_pixmap.x)
    y0 = max(0, math.floor(device.y0) - page_pixmap.y)
    x1 = min(page_pixmap.width, math.ceil(device.x1) - page_pixmap.x)
    y1 = min(page_pixmap.height, math.ceil(device.y1) - page_pixmap.y)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("Question crop is outside its rendered source page")
    n = page_pixmap.n
    stride = page_pixmap.stride
    samples = page_pixmap.samples_mv
    row_bytes = (x1-x0)*n
    cropped = b"".join(samples[y*stride+x0*n:y*stride+x0*n+row_bytes]
                        for y in range(y0, y1))
    return pymupdf.Pixmap(page_pixmap.colorspace, x1-x0, y1-y0,
                          cropped, page_pixmap.alpha)


def render_day(plans: list[dict], day: date, note: dict) -> tuple[bytes, dict]:
    document = pymupdf.open()
    _cover(document, day, plans, note)
    sources = []
    questions = []
    question_page = None
    rendered_question_count = 0
    raster_page_key = None
    raster_page = None
    raster_matrix = pymupdf.Matrix(2.5, 2.5)
    slots = iter(note.get("study_budget", {}).get("slots", []))
    for plan in plans:
        for entry in plan["sources"]:
            path = Path(entry["path"])
            if digest(path) != entry["sha256"]:
                raise ValueError("Source PDF changed since model verification")
            with pymupdf.open(path) as original:
                start = document.page_count + 1
                crops = []
                if entry.get("question_boxes"):
                    page_number = entry["source_pages"][0]
                    if not 1 <= page_number <= original.page_count:
                        raise ValueError("Source page outside PDF")
                    source_page = original[page_number-1]
                    for box in entry["question_boxes"]:
                        safe_bbox = _trim_question_bbox(source_page, box["bbox"], box["number"])
                        x0, y0, x1, y1 = safe_bbox
                        source_rect = source_page.rect
                        clip = pymupdf.Rect(source_rect.x0 + x0*source_rect.width,
                                            source_rect.y0 + y0*source_rect.height,
                                            source_rect.x0 + x1*source_rect.width,
                                            source_rect.y0 + y1*source_rect.height)
                        if clip.is_empty or clip.width < 10 or clip.height < 10:
                            raise ValueError("Question crop is invalid")
                        slot = rendered_question_count % 4
                        if slot == 0:
                            question_page = document.new_page(width=595, height=842)
                            question_page.insert_text((22, 18), "JEE | Continue solving in the boxes", fontsize=8)
                        col, row = slot % 2, slot // 2
                        left, top = 18 + col*279, 28 + row*399
                        card = pymupdf.Rect(left, top, left+270, top+385)
                        question_page.draw_rect(card, color=(0.77, 0.79, 0.82), width=0.8)
                        question_page.insert_text((left+8, top+15),
                                                  f"{plan['subject'] or 'JEE'} | Q{box['number']}", fontsize=9)
                        slot_time = next(slots, None)
                        if slot_time:
                            question_page.insert_text((left+185, top+15),
                                                      "Optional evening" if slot_time.get("optional")
                                                      else f"{slot_time['start']}-{slot_time['end']}", fontsize=8)
                        height = min(280, clip.height * 256 / clip.width)
                        source_key = (str(path.resolve()), page_number)
                        if raster_page_key != source_key:
                            raster_page = source_page.get_pixmap(
                                matrix=raster_matrix, annots=False, alpha=False)
                            raster_page_key = source_key
                        image = _crop_page_pixmap(raster_page, clip, raster_matrix)
                        question_page.insert_image(pymupdf.Rect(left+7, top+23, left+263, top+23+height),
                                                   pixmap=image)
                        question_page.insert_text((left+8, top+39+height), "Solution / working:", fontsize=8)
                        crops.append({"number": box["number"], "source_bbox": safe_bbox,
                                      "packet_page": document.page_count,
                                      "bbox": [left/595, top/842, (left+270)/595, (top+385)/842]})
                        rendered_question_count += 1
                else:
                    for page_number in entry["source_pages"]:
                        if not 1 <= page_number <= original.page_count:
                            raise ValueError("Source page outside PDF")
                        document.insert_pdf(original, from_page=page_number-1, to_page=page_number-1)
                    rendered_question_count = 0
            # Crops may share a 2x2 worksheet page with the preceding source.
            # Keep that page in this source's provenance; omit only entries
            # that rendered neither a crop nor a whole source page.
            if crops:
                start = crops[0]["packet_page"]
            elif document.page_count < start:
                continue
            sources.append({**entry, "packet_pages": [start, document.page_count],
                            "task_id": plan["task"].key, "question_crops": crops})
            for crop in crops:
                questions.append({"id": f"{plan['task'].key}:{entry['id']}:{entry.get('chapter','')}:{entry.get('exercise','')}:p{entry['source_pages'][0]}:{crop['number']}",
                                  "task_id": plan["task"].key,
                                  "subject": plan["subject"], "chapter": plan["chapter"], "packet_page": crop["packet_page"],
                                  "bbox": crop["bbox"], "bbox_units": "normalized",
                                  "source_id": entry["id"],
                                  "history_key": question_history_key(
                                      entry, entry["source_pages"][0], crop["number"]),
                                  "previously_assigned": False,
                                  "source_category": source_category(entry),
                                  "source_question": crop["number"], "source_page": entry["source_pages"][0],
                                  "source_bbox": crop["source_bbox"]})
    payload = document.tobytes(garbage=3, deflate=True)
    count = document.page_count
    document.close()
    with pymupdf.open(stream=payload, filetype="pdf") as check:
        if check.page_count != count:
            raise ValueError("Packet PDF verification failed")
        manifest = {"day": day.isoformat(), "pipeline": "local-evidence-v2",
                "planner": note, "question_history": note.get("question_history", {}),
                "tasks": [{"id": p["task"].key, "subject": p["subject"],
                            "text": p["task"].text, "status": p["task"].status,
                            "sent_at": p["task"].sent.isoformat(),
                            "chapter": p["chapter"], "exercise": p["exercise"],
                            "question_numbers": p["question_numbers"],
                            "unresolved": p["unresolved"], "fallback": p.get("fallback"),
                            "minutes_per_question": p.get("minutes_per_question", 3)} for p in plans],
                "sources": sources, "questions": questions, "packet_pages": count,
                "warnings": ([w for p in plans for w in p["unresolved"]]
                             + [str(p["fallback"]) for p in plans if p.get("fallback")]
                             + [f"{row.get('subject') or 'Homework'} source mapping remains pending: "
                                + "; ".join(row.get("issues", []))
                                for row in note.get("unresolved_tasks", [])])}
    return payload, manifest


def _write_plan_trace(workflow: Path, manifest: dict, state: str,
                      quality_issues: list[str] | None = None) -> Path:
    """Persist an inspectable explanation even when packet safety blocks output."""
    counts = {}
    for question in manifest.get("questions", []):
        key = (question.get("subject") or "Unresolved", question.get("source_category") or "other")
        label = " / ".join(key)
        counts[label] = counts.get(label, 0) + 1
    trace = {
        "day": manifest.get("day"), "state": state,
        "created_at": datetime.now(IST).isoformat(),
        "steps": [
            "Read Telegram homework, timetable attachments, and test notices.",
            "Apply saved study windows and assessment dates with deterministic local priority rules.",
            "Link each selected assignment to its source module, DPP, or archive sheet.",
            "Verify question numbers and page regions locally; exclude answer-key sources.",
            "Arrange verified questions four per page with a marked work area.",
            "Skip module and DPP question IDs already recorded in earlier packets.",
            "Run question-count, provenance, source-integrity, and PDF checks before publishing.",
        ],
        "schedule": manifest.get("planner", {}).get("planning_context", {}),
        "planner_reason": manifest.get("planner", {}).get("model_reason", ""),
        "question_history": manifest.get("question_history", {}),
        "study_budget": manifest.get("planner", {}).get("study_budget", {}),
        "unresolved_tasks": manifest.get("planner", {}).get("unresolved_tasks", []),
        "tasks": manifest.get("tasks", []), "sources": manifest.get("sources", []),
        "verified_questions_by_subject_and_source": counts,
        "verified_question_count": len(manifest.get("questions", [])),
        "packet_pages": manifest.get("packet_pages"),
        "quality_issues": quality_issues or [],
    }
    destination = workflow / "Planning" / "Packet Trace.json"
    save_atomic(destination, json.dumps(trace, indent=2, ensure_ascii=False).encode())
    return destination


def generate_day(import_root: Path, day: date, workflow_root: Path | None, index_path: Path,
                 roles, *, archive_root: Path | None = None,
                 max_packet_pages: int | None = None) -> dict:
    """Publish one immutable baseline and one iPad PDF; never replace user work."""
    workflow = workflow_location(workflow_root or WORKFLOW_ROOT)
    target = workflow / "Today’s Work" / day.isoformat() / "Homework Packet.pdf"
    target.parent.mkdir(parents=True, exist_ok=True)
    sidecar = target.with_suffix(".json")
    status_file = target.parent / "Read Me - Packet Status.txt"
    archive = archive_root or (import_root.parent / "Workflow State")
    baseline = archive / "Original Packets" / day.isoformat() / "Homework Packet.pdf"
    done = target.parent / "Done" / target.name
    if done.is_file():
        return {"state": "done", "packet": str(done), "sidecar": str(sidecar)}
    if target.exists():
        managed = managed_packet_for_day(workflow, day)
        if managed != target:
            managed_manifest = json.loads(managed.with_suffix(".json").read_text())
            trace_path = workflow / "Planning" / "Packet Trace.json"
            trace_day = None
            try:
                trace_day = json.loads(trace_path.read_text()).get("day")
            except (OSError, ValueError, TypeError):
                pass
            if trace_day != day.isoformat():
                trace_path = _write_plan_trace(
                    workflow, managed_manifest, "existing_adopted",
                    managed_manifest.get("warnings", []))
                trace = json.loads(trace_path.read_text())
                trace["adopted_existing_packet"] = True
                trace["adoption_note"] = (
                    "Using the validated exam-focused packet already present for this date. "
                    "The legacy Homework Packet.pdf was preserved unchanged.")
                trace["packet"] = str(managed)
                save_atomic(trace_path, json.dumps(trace, indent=2, ensure_ascii=False).encode())
            return {"state": "existing", "packet": str(managed),
                    "sidecar": str(managed.with_suffix(".json")),
                    "preserved_legacy_packet": str(target)}
        if not sidecar.is_file() or not baseline.is_file():
            return {"state": "pending_repair",
                    "reason": "Existing packet lacks its plan or immutable baseline; kept in place"}
        return {"state": "existing", "packet": str(target), "sidecar": str(sidecar)}
    if sidecar.is_file():
        try:
            saved = json.loads(sidecar.read_text())
            if Path(saved["baseline_path"]) != baseline or digest(baseline) != saved["baseline_sha256"]:
                raise ValueError("Saved plan does not match immutable baseline")
            if save_new_atomic(target, baseline.read_bytes()):
                return {"state": "recovered", "packet": str(target), "sidecar": str(sidecar)}
            return {"state": "existing", "packet": str(target), "sidecar": str(sidecar)}
        except (OSError, ValueError, KeyError) as exc:
            return {"state": "pending_repair", "reason": f"Saved plan recovery failed: {exc}"}
    items = items_from_manifest(import_root)
    timetable_scan = index_timetables(import_root)
    schedule = make_planning_context(import_root, day, items)
    schedule.update(timetable_scan=timetable_scan, day=day.isoformat(),
                    approved_schedule=study_overrides(workflow, day))
    schedule["revision_due"] = revision_due(workflow, day)
    rebuild_asked_question_ledger(workflow)
    prior_question_history = previously_asked_questions(workflow)
    used_question_history = set(prior_question_history)
    # Daily publication is deterministic and independent of model startup. The
    # legacy linker remains available for interactive investigation only.
    from daily_planner import plan_daily
    selected, selection_note = select_work(items, day, previously_planned(workflow), None,
                                           schedule=schedule)
    plans, note = plan_daily(items, day, workflow, index_path, schedule,
                             prior_question_history, selected)
    note.update({k: v for k, v in selection_note.items() if k != "planning_context"})
    budget = budget_questions(plans, schedule)
    note["study_budget"] = budget
    plans = [plan for plan in plans if plan["task"].key not in budget["deferred_task_ids"]]
    removed_packet_repeats = remove_packet_repeats(plans, prior_question_history)
    note["question_history"] = {
        "previously_assigned_question_ids_checked": len(prior_question_history),
        "duplicate_questions_removed_from_this_packet": removed_packet_repeats,
        "policy": "Source hash, page and question number are checked against prior packets.",
    }
    payload, manifest = render_day(plans, day, note)
    required_test_subjects = {plan["subject"] for plan in plans
                              if plan["task"].status == "test_review" and plan["subject"] in SUBJECTS}
    approved = schedule.get("approved_schedule", {})
    # A daily packet covers every subject unless the student explicitly
    # approved a subject-only focus. This prevents a four-question single-
    # subject booklet from being published as a complete day.
    minimum_subjects = set(SUBJECTS)
    if approved.get("focus_mode") == "only" and approved.get("focus_subjects"):
        minimum_subjects = set(approved["focus_subjects"])
    issues = packet_quality(manifest, max_packet_pages, minimum_subjects=minimum_subjects)
    if not manifest["questions"]:
        issues.append("No individually verified questions matched today's assignments or revision.")
    if budget["overflow_minutes"]:
        issues.append(f"Required test work exceeds study capacity by {budget['overflow_minutes']} estimated minutes")
    trace_path = _write_plan_trace(workflow, manifest,
                                   "pending_quality" if issues else "ready_to_publish", issues)
    if issues:
        report = [f"{day.isoformat()} packet was not published.", "",
                  "The workflow kept the student packet empty because question-count or source checks did not pass.", "",
                  "What needs attention:", *(f"• {issue}" for issue in issues), "",
                  "Questions verified: " + str(len(manifest.get("questions", []))),
                  "Packet trace: " + str(trace_path)]
        save_atomic(status_file, ("\n".join(report) + "\n").encode())
        return {"state": "pending_quality", "reason": "Daily packet failed its safety and size checks; no PDF published",
                "pages": manifest["packet_pages"], "quality_issues": issues,
                "trace": str(trace_path)}
    if baseline.exists() and digest(baseline) != hashlib.sha256(payload).hexdigest():
        working_copy = workflow / "Working" / day.isoformat() / target.name
        published_copies = (target, done, working_copy)
        if sidecar.exists() or any(path.exists() for path in published_copies):
            return {"state": "pending_conflict", "reason": "Immutable baseline differs from an existing packet"}
        # An earlier interrupted publisher can leave an immutable baseline
        # without a manifest or student-facing PDF. Preserve that orphan and
        # let the next validated build publish instead of retrying forever.
        orphan_dir = archive / "Orphaned Packets" / day.isoformat()
        orphan_dir.mkdir(parents=True, exist_ok=True)
        orphan = orphan_dir / f"Homework Packet {digest(baseline)[:12]}.pdf"
        if not orphan.exists():
            baseline.replace(orphan)
        else:
            baseline.unlink()
    if not baseline.exists():
        save_new_atomic(baseline, payload)
    manifest["baseline_path"] = str(baseline)
    manifest["baseline_sha256"] = hashlib.sha256(payload).hexdigest()
    manifest["plan_trace"] = str(trace_path)
    if not save_new_atomic(sidecar, json.dumps(manifest, indent=2, ensure_ascii=False).encode()):
        return {"state": "pending_conflict", "reason": "Another plan already exists"}
    if not save_new_atomic(target, payload):
        return {"state": "existing", "packet": str(target), "sidecar": str(sidecar)}
    trace = json.loads(trace_path.read_text())
    trace["state"] = "created"
    save_atomic(trace_path, json.dumps(trace, indent=2, ensure_ascii=False).encode())
    if manifest["warnings"]:
        save_atomic(status_file, (
            f"{day.isoformat()} packet was generated and passed the 20-question subject minimum.\n\n"
            "Planning notes:\n" + "\n".join(f"- {warning}" for warning in manifest["warnings"])
            + "\n\nThe packet contains only source-verified, previously unasked questions.\n"
        ).encode())
    else:
        status_file.unlink(missing_ok=True)
    try:
        register_asked_questions(workflow, manifest)
    except OSError as exc:
        # The packet manifest remains the fallback history source, so a ledger
        # write issue cannot make a published packet lose its provenance.
        result_warning = f"Asked-question ledger update failed: {type(exc).__name__}: {exc}"
    else:
        result_warning = None
    return {"state": "created", "packet": str(target), "sidecar": str(sidecar),
            "pages": manifest["packet_pages"], "tasks": len(plans),
            "warnings": manifest["warnings"], "question_history": manifest["question_history"],
            "history_warning": result_warning,
            "orphaned_baseline": str(orphan) if 'orphan' in locals() else None}


build_daily_packet = generate_day
