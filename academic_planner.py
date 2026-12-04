"""Evidence-based bridge from Telegram homework to local BT modules."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

from material_catalog import load_catalog
from study_workflow import Item, SUBJECTS, is_task, items_from_manifest, subject_of, tokens

MINIMUM_QUESTIONS = 20


def explicit_question_count(text: str) -> int:
    """Count explicit Telegram question ranges; never infer from exercise labels."""
    total, seen = 0, set()
    for start, end in re.findall(r"(?:q(?:ue)?\.?\s*)?(\d{1,3})\s*(?:to|-)\s*(\d{1,3})", text, re.I):
        a, b = sorted((int(start), int(end)))
        seen.update(range(a, b + 1))
    for group in re.findall(r"[({]([^)}]+)[)}]", text):
        for number in re.findall(r"\b\d{1,3}\b", group):
            seen.add(int(number))
    return len(seen)


def is_dpp(item: Item) -> bool:
    return bool(re.search(r"\bdpp\b", item.text + " " + item.source_name, re.I))


def balanced_sources(task: Item, all_items: list[Item]) -> dict:
    """Return auditable module/DPP homework evidence or a visible shortfall."""
    subject = subject_of(task)
    task_terms=tokens(task.text + " " + task.source_name)
    nearby = [x for x in all_items if x.chat_id == task.chat_id and x.path and x.path.suffix.lower() == ".pdf" and x.path.is_file()
              and subject_of(x) in (subject, None) and (is_dpp(x))
              and (abs((x.sent - task.sent).total_seconds()) <= 3 * 3600 or task_terms & tokens(x.source_name + " " + x.text))]
    dpps = list({str(x.path): x for x in nearby}.values())
    dpps.sort(key=lambda x: (abs((x.sent - task.sent).total_seconds()), x.key))
    dpps = dpps[:1]
    module_questions = explicit_question_count(task.text) if re.search(r"module|intext|exercise", task.text, re.I) else 0
    dpp_questions = 10 if dpps and re.search(r"all questions|complete", task.text, re.I) else 0
    # Ten from each side is the default balance; a teacher's explicit list can exceed it.
    module_target = min(12, module_questions) if module_questions >= 10 else 0
    dpp_target = min(12, dpp_questions) if dpp_questions >= 10 else 0
    total = module_target + dpp_target
    return {"module_questions": module_target, "dpp_questions": dpp_target,
            "total_questions": total, "dpp_sources": [{"id": x.key, "path": str(x.path), "name": x.source_name} for x in dpps],
            "ready": bool(module_target and dpp_target and total >= MINIMUM_QUESTIONS),
            "reason": "ready" if module_target and dpp_target and total >= MINIMUM_QUESTIONS else "Need explicit module and DPP homework evidence before publishing."}


def module_matches(item: Item, catalog: dict | None = None) -> list[dict]:
    """Rank only modules with explicit subject/topic evidence; never guess a key."""
    catalog = catalog or load_catalog()
    subject = subject_of(item)
    if subject not in SUBJECTS:
        return []
    query = tokens(item.text + " " + item.source_name)
    matches = []
    for module in catalog.get("modules", []):
        if module.get("subject") != subject:
            continue
        chapters = " ".join(module.get("chapters", []))
        overlap = sorted(query & tokens(chapters))
        if overlap:
            matches.append({"module": module["name"], "path": module["path"], "topics": overlap,
                            "confidence": min(1.0, len(overlap) / max(1, min(3, len(query))))})
    return sorted(matches, key=lambda entry: (-entry["confidence"], entry["module"]))


def outstanding_plan(import_root: Path, today: date, catalog: dict | None = None) -> dict:
    """Expose current homework and bounded backlog with a transparent mapping status."""
    catalog = catalog or load_catalog()
    entries = []
    for item in reversed([entry for entry in items_from_manifest(import_root) if is_task(entry)]):
        subject = subject_of(item)
        if subject not in SUBJECTS:
            continue
        matches = module_matches(item, catalog)
        balanced = balanced_sources(item, items_from_manifest(import_root))
        entries.append({"id": item.key, "subject": subject, "assigned": item.sent.date().isoformat(),
                        "text": item.text, "source": item.source_name, "module_matches": matches,
                        "mapping_state": "matched" if matches else "needs_review", "balanced": balanced})
    current = [entry for entry in entries if entry["assigned"] >= today.isoformat()]
    backlog = [entry for entry in entries if entry["assigned"] < today.isoformat()]
    return {"date": today.isoformat(), "current": current, "backlog": backlog,
            "summary": {subject: sum(entry["subject"] == subject for entry in entries) for subject in SUBJECTS}}


def write_plan(import_root: Path, today: date, output: Path) -> dict:
    plan = outstanding_plan(import_root, today)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(".tmp")
    temp.write_text(json.dumps(plan, indent=2, ensure_ascii=False))
    temp.replace(output)
    return plan
