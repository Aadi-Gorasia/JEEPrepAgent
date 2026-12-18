"""Deterministic packet planning from local evidence. No model calls in the daily path."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3

import pymupdf

from study_workflow import Item, IST, is_task, subject_of, related_pdfs
from local_pipeline import (
    SUBJECTS, _fresh_boxes, _text_question_crops, _whole_sheet_crops,
    answer_source, archive_practice_pages, assessment_topic, digest,
    explicit_iupac_module_plan, indexed_text_question_crops, assigned_exercise_groups,
    question_history_key, reviewed_test_chapter_plan, source_category,
    topic_page_candidates, daily_topic_seeds, assessment_review_tasks, _chapter_hint,
    is_answer_key_page,
)


def canonical_topic(topic: str) -> str:
    # The official notice often lists subtopics after the chapter title.
    topic = topic.split(",")[0].strip()
    if re.search(r"surface\s+tension", topic, re.I):
        return "Surface Tension"
    return topic


def count(plan: dict) -> int:
    return sum(len(s.get("question_boxes", [])) for s in plan["sources"])


def remember(plan: dict, seen: set[str]) -> None:
    for source in plan["sources"]:
        for box in source.get("question_boxes", []):
            seen.add(question_history_key(source, source["source_pages"][0], box["number"]))


def topic_plan(task: Item, subject: str, chapter: str, items: list[Item], index: Path,
               seen: set[str], target: int = 20) -> dict | None:
    """Select fresh, source linked practice. Scanned sheets require a reviewed map."""
    chapter = canonical_topic(chapter)
    if not chapter:
        return None
    trial = set(seen)
    practice = archive_practice_pages(items, subject, chapter, limit=min(10, target),
                                      already_asked=trial, roles=None)
    for source in practice:
        source["chapter"] = chapter
    practice_count = sum(len(s["question_boxes"]) for s in practice)
    needed = max(10 if target >= 20 else 0, target - practice_count)
    module, total, hashes = [], 0, {}
    for row in topic_page_candidates(index, subject, chapter, limit=100):
        if total >= needed:
            break
        path, page = Path(row["source_path"]), row["pdf_page_number"]
        if not path.is_file():
            continue
        if path not in hashes:
            hashes[path] = digest(path)
        if hashes[path] != row["source_sha256"]:
            continue
        try:
            with pymupdf.open(path) as pdf:
                boxes = _text_question_crops(pdf[page - 1], limit=100)
        except (OSError, RuntimeError, ValueError, IndexError):
            continue
        entry = {"kind": "textbook", "id": f"{path.name}:p{page}:daily",
                 "path": str(path), "source_pages": [page], "sha256": hashes[path],
                 "chapter": chapter, "exercise": "Chapter practice",
                 "link_evidence": "Chapter-matched indexed module page; question boundaries extracted from PDF text."}
        boxes = _fresh_boxes(entry, boxes, trial, page, needed - total)
        if boxes:
            module.append({**entry, "question_boxes": boxes})
            total += len(boxes)
    if total + practice_count < target or (target >= 20 and total < 10):
        return None
    return {"task": task, "subject": subject, "chapter": chapter, "exercise": "Chapter practice",
            "sources": module + practice, "unresolved": [],
            "question_numbers": [b["number"] for s in module + practice for b in s["question_boxes"]],
            "minutes_per_question": 3,
            "fallback": (f"Only {practice_count} fresh matching practice questions were found; "
                         "remaining questions are from the module.") if practice_count < 8 else None}


def general_revision(task: Item, subject: str, index: Path, seen: set[str],
                     hints: list[str], target: int) -> dict | None:
    """Last resort: readable unsolved module questions, labeled as general revision.

    Never claim a chapter match when retrieval could not establish one. The
    source digest and exact page/number still identify every selected question.
    """
    words = {word for hint in hints for word in re.findall(r"[a-z]{4,}", hint.lower())}
    words.difference_update({"chapter", "practice", "review", "theorem", "with", "from"})
    with sqlite3.connect(f"file:{index}?mode=ro", uri=True) as db:
        rows = db.execute("""SELECT m.path,m.sha256,p.page_index,p.text FROM pages p
                             JOIN modules m ON m.path=p.path WHERE m.subject=?
                             AND length(p.text)>150""", (subject,)).fetchall()
    ranked = []
    for path, sha, page, text in rows:
        if is_answer_key_page(text) or re.search(
                r"\b(answer\s*key|solutions?|hints)\b", " ".join(text.splitlines()[:5]), re.I):
            continue
        if not re.search(r"(?m)^\s*\d{1,3}[.)]\s+\S", text):
            continue
        terms = set(re.findall(r"[a-z]{4,}", text.lower()))
        ranked.append((len(words & terms), path, sha, page + 1))
    ranked.sort(key=lambda row: (-row[0], row[1], row[3]))
    sources, trial, hashes, total = [], set(seen), {}, 0
    for _, filename, sha, page in ranked:
        if total >= target:
            break
        path = Path(filename)
        if not path.is_file():
            continue
        if path not in hashes:
            hashes[path] = digest(path)
        if hashes[path] != sha:
            continue
        try:
            with pymupdf.open(path) as pdf:
                boxes = _text_question_crops(pdf[page - 1], limit=100)
        except (OSError, RuntimeError, ValueError, IndexError):
            continue
        entry = {"kind": "textbook", "id": f"{path.name}:p{page}:general",
                 "path": str(path), "source_pages": [page], "sha256": sha,
                 "chapter": "General module revision",
                 "link_evidence": "Readable question regions from the indexed module; chapter match unconfirmed."}
        boxes = _fresh_boxes(entry, boxes, trial, page, target - total)
        if boxes:
            sources.append({**entry, "question_boxes": boxes})
            total += len(boxes)
    if total < target:
        return None
    return {"task": task, "subject": subject, "chapter": "General module revision",
            "exercise": "General revision", "sources": sources, "unresolved": [],
            "question_numbers": [b["number"] for s in sources for b in s["question_boxes"]],
            "minutes_per_question": 3,
            "fallback": "No fresh chapter match was verified. General module revision is included; check pending homework mapping."}


def assigned_plan(task: Item, items: list[Item], index: Path, seen: set[str]) -> dict | None:
    """Accept explicit numbered module work or directly linked readable whole sheets."""
    subject = subject_of(task)
    if subject not in SUBJECTS:
        return None
    special = explicit_iupac_module_plan(task, index, already_asked=set(seen))
    if special and count(special):
        return special
    if (task.path and task.path.is_file() and task.path.suffix.lower() == ".pdf"
            and not answer_source(task) and not assigned_exercise_groups(task.text)
            and not re.search(r"\b(?:q(?:uestions?)?|qns?)\s*[-#:]?\s*\d", task.text, re.I)):
        with pymupdf.open(task.path) as pdf:
            entry = {"kind": "telegram", "id": task.key, "path": str(task.path),
                     "source_pages": list(range(1, pdf.page_count + 1)),
                     "sha256": digest(task.path)}
        crops, _ = _whole_sheet_crops(entry, "Assigned sheet", None, limit=20,
                                       already_asked=set(seen))
        if crops:
            chapter = _chapter_hint(task, subject) or task.source_name
            return {"task": task, "subject": subject, "chapter": chapter,
                    "exercise": "Telegram assignment", "sources": crops, "unresolved": [],
                    "question_numbers": [b["number"] for s in crops for b in s["question_boxes"]]}
    chapter = _chapter_hint(task, subject)
    if not chapter:
        for item in related_pdfs(task, items):
            chapter = _chapter_hint(item, subject)
            if chapter:
                break
    sources, trial = [], set(seen)
    if chapter:
        for exercise, numbers in assigned_exercise_groups(task.text):
            crops, _ = indexed_text_question_crops(index, subject, chapter, exercise,
                                                   numbers[:20], trial)
            sources.extend(crops)
    if re.search(r"\b(all|complete|entire)\b", task.text, re.I):
        for item in related_pdfs(task, items):
            if not item.path or not item.path.is_file() or answer_source(item):
                continue
            if subject_of(item) not in (None, subject):
                continue
            try:
                with pymupdf.open(item.path) as pdf:
                    pages = list(range(1, pdf.page_count + 1))
                entry = {"kind": "telegram", "id": item.key, "path": str(item.path),
                         "source_pages": pages, "sha256": digest(item.path),
                         "chapter": chapter or item.source_name}
                crops, _ = _whole_sheet_crops(entry, "Assigned sheet", None, limit=20,
                                               already_asked=trial)
                sources.extend(crops)
            except (OSError, RuntimeError, ValueError):
                continue
    if not sources:
        return None
    return {"task": task, "subject": subject, "chapter": chapter or "Assigned worksheet",
            "exercise": "Telegram homework", "sources": sources, "unresolved": [],
            "question_numbers": [b["number"] for s in sources for b in s["question_boxes"]],
            "minutes_per_question": 3}


def limit_plan(plan: dict, limit: int) -> dict:
    """Keep module and practice sources when a daily time allocation trims a set."""
    if count(plan) <= limit:
        return plan
    groups = {"module": [], "practice": [], "other": []}
    for source in plan["sources"]:
        category = source_category(source)
        groups["module" if category == "module" else
               "practice" if category in {"dpp", "archive"} else "other"].append(source)
    chosen, remaining = [], limit
    # A test set needs ten module questions when it has twelve or more.
    order = [("module", min(10, remaining)), ("practice", remaining),
             ("module", remaining), ("other", remaining)]
    used = set()
    for category, cap in order:
        allowance = min(cap, remaining)
        for source in groups[category]:
            key = (source["id"], tuple(source["source_pages"]))
            prior = used.intersection({(key, b["number"]) for b in source["question_boxes"]})
            boxes = [b for b in source["question_boxes"] if (key, b["number"]) not in prior][:allowance]
            if not boxes:
                continue
            chosen.append({**source, "question_boxes": boxes})
            used.update((key, b["number"]) for b in boxes)
            allowance -= len(boxes)
            remaining -= len(boxes)
            if not allowance or not remaining:
                break
        if not remaining:
            break
    return {**plan, "sources": chosen,
            "question_numbers": [b["number"] for s in chosen for b in s["question_boxes"]]}


def add_matching_practice(plan: dict, items: list[Item], seen: set[str]) -> dict:
    """Replace excess module questions with verified matching DPPs when available."""
    practice_count = sum(len(s.get("question_boxes", [])) for s in plan["sources"]
                         if source_category(s) in {"dpp", "archive"})
    if practice_count >= 10:
        return plan
    trial = set(seen)
    remember(plan, trial)
    try:
        extra = archive_practice_pages(items, plan["subject"], canonical_topic(plan["chapter"]),
                                       limit=10 - practice_count, already_asked=trial, roles=None)
    except (OSError, RuntimeError, ValueError, sqlite3.Error):
        extra = []
    if not extra:
        return plan
    merged = {**plan, "sources": plan["sources"] + [
        {**s, "chapter": plan["chapter"]} for s in extra]}
    # Keep at least ten module questions and favor the matching practice.
    return limit_plan(merged, 20)


def plan_daily(items: list[Item], day, workflow: Path, index: Path, schedule: dict,
               history: set[str], selected: list[Item]) -> tuple[list[dict], dict]:
    """Build each subject independently; an unmapped task cannot poison other subjects."""
    seen, plans, pending = set(history), [], []
    focus = schedule.get("approved_schedule", {})
    subjects = [s for s in ("Physics", "Chemistry", "Mathematics")
                if focus.get("focus_mode") != "only" or s in focus.get("focus_subjects", [])]
    if not subjects:
        subjects = ["Physics", "Chemistry", "Mathematics"]
    tests = assessment_review_tasks(items, day)
    # The selected list may contain the same assessment tasks.
    ordered = list({t.key: t for t in [*tests, *selected]}.values())
    for subject in subjects:
        subject_plans = []
        candidates = [t for t in ordered if subject_of(t) == subject]
        test_tasks = [t for t in candidates if t.status == "test_review"]
        homework = sorted((t for t in candidates if t.status != "test_review"),
                          key=lambda t: t.sent, reverse=True)
        homework_budget = 8 if test_tasks else 20
        homework_count = 0
        for task in homework:
            if homework_count >= homework_budget:
                break
            if task.status != "text_homework" and not (task.path and is_task(task)):
                continue
            try:
                plan = assigned_plan(task, items, index, seen)
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                pending.append({"id": task.key, "subject": subject, "issues": [str(exc)]})
                continue
            if not plan:
                pending.append({"id": task.key, "subject": subject,
                                "issues": ["No fresh verified source mapping available."]})
                continue
            plan = limit_plan(plan, homework_budget - homework_count)
            remember(plan, seen)
            subject_plans.append(plan)
            homework_count += count(plan)
        for task in test_tasks:
            remaining = 20 - sum(count(p) for p in subject_plans)
            if remaining <= 0:
                break
            try:
                plan = reviewed_test_chapter_plan(task, items, index, None, seen)
                if not plan:
                    plan = topic_plan(task, subject, assessment_topic(task), items, index, seen)
            except (OSError, ValueError, RuntimeError, KeyError) as exc:
                pending.append({"id": task.key, "subject": subject, "issues": [str(exc)]})
                continue
            if not plan:
                pending.append({"id": task.key, "subject": subject,
                                "issues": ["No fresh verified test chapter mapping available."]})
                continue
            plan = add_matching_practice(plan, items, seen)
            plan = limit_plan(plan, remaining)
            remember(plan, seen)
            subject_plans.append(plan)
        if sum(count(p) for p in subject_plans) < 20:
            seeds = daily_topic_seeds(items, workflow, day, subject)
            for n, chapter in enumerate(seeds):
                remaining = 20 - sum(count(p) for p in subject_plans)
                if remaining <= 0:
                    break
                task = Item(0, -(day.toordinal()*1000 + subjects.index(subject)*100 + n + 1),
                            datetime.combine(day, datetime.min.time(), IST),
                            f"Chapter practice | {subject}: {chapter}", "Chapter practice", None, "supplemental")
                plan = topic_plan(task, subject, chapter, items, index, seen, target=remaining)
                if plan:
                    remember(plan, seen)
                    subject_plans.append(plan)
        remaining = 20 - sum(count(p) for p in subject_plans)
        if remaining > 0:
            task = Item(0, -(day.toordinal()*1000 + subjects.index(subject)*100 + 99),
                        datetime.combine(day, datetime.min.time(), IST),
                        f"General module revision | {subject}", "General module revision",
                        None, "supplemental")
            plan = general_revision(task, subject, index, seen,
                                    [assessment_topic(t) for t in tests if subject_of(t) == subject]
                                    + daily_topic_seeds(items, workflow, day, subject), remaining)
            if plan:
                remember(plan, seen)
                subject_plans.append(plan)
        plans.extend(subject_plans)
    note = {"model_reason": "Local evidence planner: upcoming tests, explicit homework, then recent chapter practice.",
            "planning_context": schedule, "unresolved_tasks": pending,
            "question_layout": "4 questions per page with working space"}
    return plans, note
