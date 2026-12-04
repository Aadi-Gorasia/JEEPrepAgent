"""Evidence-based bridge from Telegram homework to local BT modules."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from material_catalog import load_catalog
from study_workflow import Item, SUBJECTS, is_task, items_from_manifest, subject_of, tokens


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
        entries.append({"id": item.key, "subject": subject, "assigned": item.sent.date().isoformat(),
                        "text": item.text, "source": item.source_name, "module_matches": matches,
                        "mapping_state": "matched" if matches else "needs_review"})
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
