"""Nightly, local-model homework planning with evidence-bound PDF assembly.

Ollama proposes a plan and identifies sources. The program validates message
IDs, local file paths, page indices, size budgets, and source hashes before
publishing the one iPad-facing PDF. Unresolved textbook questions are shown
explicitly rather than guessed.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pymupdf

from study_workflow import (ICLOUD_WORKFLOW_ROOT, Item, IST, items_from_manifest,
                            is_task, previously_planned, save_new_atomic,
                            subject_of, workflow_location)
from textbook_index import lookup
from local_ollama import OllamaClient

KEY = re.compile(r"\b(solution|solns?|answer\s*key|hints?)\b", re.I)
SUBJECTS = {"Physics", "Chemistry", "Mathematics"}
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
        return self.client.ask(model=self.models[role], prompt=prompt, schema=schema,
                               images=images or [], timeout_s=self.timeout)


def select_work(items: list[Item], day: date, used: set[str], roles, *, backlog_limit: int = 1) -> tuple[list[Item], dict]:
    """Never let a model omit fresh homework or exceed the backlog allowance."""
    tasks = [item for item in items if is_task(item)]
    fresh = [item for item in tasks if item.sent.date() == day - timedelta(days=1)
             and item.sent.date() >= date(2026, 12, 4)]
    backlog = [item for item in tasks if item.sent.date() < date(2026, 12, 4)
               and item.key not in used]
    # Only offer a small, recent window to the planner; model context remains bounded.
    offered = list(reversed(backlog))[:12] if len(fresh) < 4 else []
    prompt = ("Plan today's JEE work. Order every fresh task, then choose at most one "
              "manageable backlog task when fresh work is light. Return IDs only. "
              "Never invent task IDs. This is a plan, not a correctness judgment.\n"
              + json.dumps({"day": day.isoformat(),
                            "fresh": [{"id": x.key, "text": x.text[:650], "name": x.source_name} for x in fresh],
                            "backlog": [{"id": x.key, "text": x.text[:650], "name": x.source_name} for x in offered]},
                           ensure_ascii=False))
    proposed = roles.ask("planner", prompt, PLAN_SCHEMA)
    fresh_ids = {item.key for item in fresh}
    backlog_by_id = {item.key: item for item in offered}
    chosen_backlog = proposed.get("backlog_id", "")
    if chosen_backlog not in backlog_by_id or backlog_limit < 1:
        chosen_backlog = ""
    # The model ranks the offered work, but a malformed/empty choice must not
    # turn a light day into an empty packet. Keep the newest unused task.
    if not chosen_backlog and offered and backlog_limit > 0:
        chosen_backlog = offered[0].key
    # All fresh IDs are retained even if the model drops one.
    accepted = {item.key: item for item in fresh}
    if chosen_backlog:
        accepted[chosen_backlog] = backlog_by_id[chosen_backlog]
    ordered_ids = [key for key in proposed.get("order", []) if isinstance(key, str) and key in accepted]
    ordered_ids += [key for key in accepted if key not in ordered_ids]
    return [accepted[key] for key in dict.fromkeys(ordered_ids)], {
        "model_reason": str(proposed.get("reason", ""))[:500], "fresh_count": len(fresh),
        "backlog_id": chosen_backlog or None,
    }


def nearby_candidates(task: Item, items: list[Item]) -> list[Item]:
    """Constrain source proposals to real nearby PDF posts in the same chat."""
    out = []
    for item in items:
        if item.chat_id != task.chat_id or item.key == task.key or not item.path or not item.path.is_file():
            continue
        if item.path.suffix.lower() != ".pdf" or KEY.search(item.source_name + " " + item.text):
            continue
        if abs((item.sent - task.sent).total_seconds()) > 3600:
            continue
        out.append(item)
    return sorted(out, key=lambda item: (abs((item.sent-task.sent).total_seconds()), item.key))[:12]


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


def _direct_question_crops(entry: dict, wanted: set[int], exercise: str, roles) -> tuple[list[dict], set[int]]:
    """Inspect a bounded sheet page by page; never attach full pages for subsets."""
    path = Path(entry["path"])
    selected = []
    found = set()
    with pymupdf.open(path) as pdf:
        for page_num in entry["source_pages"][:12]:
            if found == wanted:
                break
            image = pdf[page_num-1].get_pixmap(matrix=pymupdf.Matrix(1.25, 1.25),
                                                 alpha=False).tobytes("png")
            prompt = ("Read this homework sheet page. Locate only the assigned question IDs "
                      "in the named exercise. For each visible assigned question include the "
                      "complete question-and-options rectangle normalized [x0,y0,x1,y1]. "
                      "If a boundary or number is ambiguous, omit it.\n"
                      + json.dumps({"exercise": exercise, "assigned_numbers": sorted(wanted-found)}))
            verified = roles.ask("locator", prompt, VERIFY_SCHEMA, [image])
            boxes = _boxes(verified, wanted-found)
            if boxes:
                selected.append({**entry, "source_pages": [page_num], "question_boxes": boxes,
                                 "link_evidence": str(verified["evidence"])[:500]})
                found.update(box["number"] for box in boxes)
    return selected, found


def source_plan(task: Item, items: list[Item], index_path: Path, roles,
                *, max_source_pages: int = 25) -> dict:
    candidates = nearby_candidates(task, items)
    if task.path and task.path.suffix.lower() == ".pdf" and task.path.is_file() and not KEY.search(task.source_name):
        candidates.insert(0, task)
    candidates = list({item.key: item for item in candidates}.values())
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
    proposal = roles.ask("linker", prompt, LINK_SCHEMA)
    subject = subject_of(task) or proposal.get("subject")
    if subject not in SUBJECTS:
        subject = None
    allowed = {item.key: item for item in candidates}
    ids = [key for key in proposal.get("source_ids", []) if isinstance(key, str) and key in allowed]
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
                count = source.page_count
            if total + count > max_source_pages:
                continue
            # A partial DPP assignment cannot safely receive the whole sheet.
            # It will need per-question crop verification, handled below.
            linked.append({"kind": "telegram", "id": item.key, "path": str(item.path),
                           "source_pages": list(range(1, count+1)), "sha256": digest(item.path),
                           "link_evidence": proposal.get("reason", "")[:500]})
            total += count
        except (OSError, RuntimeError, ValueError):
            continue
    chapter = str(proposal.get("chapter", "")).strip()[:120]
    exercise = str(proposal.get("exercise", "")).strip()[:100]
    numbers = sorted({x for x in proposal.get("question_numbers", []) if isinstance(x, int) and 0 < x < 1000})
    unresolved = []
    direct_found: set[int] = set()
    if re.search(r"\b(?:que(?:stion)?s?|qns?)\s*\d", task.text, re.I) and not numbers:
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
                    selected, discovered = _direct_question_crops(entry, set(numbers)-found, exercise, roles)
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
    if chapter and numbers and set(numbers) != direct_found and subject in SUBJECTS and index_path.is_file():
        try:
            matches = lookup(index_path, subject, chapter, exercise, numbers, limit=8)
        except (OSError, ValueError):
            matches = []
        matched_numbers = set(direct_found)
        checked_hashes = {}
        for candidate in matches:
            if len(linked) >= 8 or total >= max_source_pages:
                break
            path = Path(candidate["source_path"])
            if not path.is_file():
                continue
            if path not in checked_hashes:
                checked_hashes[path] = digest(path)
            if checked_hashes[path] != candidate["source_sha256"]:
                continue
            with pymupdf.open(path) as source:
                index = candidate["pdf_page_index"]
                if not 0 <= index < source.page_count:
                    continue
                image = source[index].get_pixmap(matrix=pymupdf.Matrix(1.25, 1.25),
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
    elif chapter and set(numbers) != direct_found:
        unresolved.append("Textbook questions or index are unresolved; source pages were not guessed")
    if not linked:
        unresolved.append("No source PDF could be linked with confidence")
    if linked and not any(entry.get("question_boxes") for entry in linked):
        unresolved.append("Exact question boundaries are unverified; automatic completion will abstain")
    return {"task": task, "subject": subject, "sources": linked,
            "chapter": chapter, "exercise": exercise, "question_numbers": numbers,
            "unresolved": unresolved}


def _cover(document: pymupdf.Document, day: date, plans: list[dict], note: dict) -> None:
    page = document.new_page()
    y = 46
    lines = [f"JEE Work | {day.isoformat()}", "Solve this one PDF. Source originals are preserved locally.",
             f"{len(plans)} task(s), including {1 if note['backlog_id'] else 0} backlog task."]
    for number, plan in enumerate(plans, 1):
        item = plan["task"]
        lines += ["", f"{number}. {plan['subject'] or 'Subject unresolved'} | Telegram {item.key}",
                  f"Assigned {item.sent:%d %b %Y %H:%M} IST",
                  *[x[:100] for x in (item.text or item.source_name).splitlines()[:12]]]
        lines += [f"Source {s['id']}: {s['source_pages']}" for s in plan["sources"]]
        lines += [f"CHECK SOURCE: {warning}" for warning in plan["unresolved"]]
    for line in lines:
        for chunk in [line[i:i+95] for i in range(0, len(line), 95)] or [""]:
            if y > 785:
                page = document.new_page(); y = 45
            page.insert_text((44, y), chunk, fontsize=9 if y != 46 else 16)
            y += 14


def render_day(plans: list[dict], day: date, note: dict) -> tuple[bytes, dict]:
    document = pymupdf.open()
    _cover(document, day, plans, note)
    sources = []
    questions = []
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
                        x0, y0, x1, y1 = box["bbox"]
                        source_rect = source_page.rect
                        clip = pymupdf.Rect(source_rect.x0 + x0*source_rect.width,
                                            source_rect.y0 + y0*source_rect.height,
                                            source_rect.x0 + x1*source_rect.width,
                                            source_rect.y0 + y1*source_rect.height)
                        if clip.is_empty or clip.width < 10 or clip.height < 10:
                            raise ValueError("Question crop is invalid")
                        target_page = document.new_page(width=max(clip.width+36, 300),
                                                        height=max(clip.height+100, 220))
                        target_page.insert_text((18, 28), f"Question {box['number']} | {plan['subject'] or ''}", fontsize=11)
                        target_page.show_pdf_page(pymupdf.Rect(18, 45, 18+clip.width, 45+clip.height),
                                                  original, page_number-1, clip=clip)
                        target_page.insert_text((18, target_page.rect.height-18), "Work below or annotate this page.", fontsize=8)
                        crops.append({"number": box["number"], "source_bbox": box["bbox"],
                                      "packet_page": document.page_count})
                else:
                    for page_number in entry["source_pages"]:
                        if not 1 <= page_number <= original.page_count:
                            raise ValueError("Source page outside PDF")
                        document.insert_pdf(original, from_page=page_number-1, to_page=page_number-1)
            sources.append({**entry, "packet_pages": [start, document.page_count],
                            "task_id": plan["task"].key, "question_crops": crops})
            for crop in crops:
                questions.append({"id": f"{plan['task'].key}:{entry.get('chapter','')}:{crop['number']}",
                                  "subject": plan["subject"], "packet_page": crop["packet_page"],
                                  "bbox": [0, 0, 1, 1], "bbox_units": "normalized",
                                  "source_id": entry["id"],
                                  "source_page": entry["source_pages"][0],
                                  "source_bbox": crop["source_bbox"]})
    payload = document.tobytes(garbage=3, deflate=True)
    count = document.page_count
    document.close()
    with pymupdf.open(stream=payload, filetype="pdf") as check:
        if check.page_count != count:
            raise ValueError("Packet PDF verification failed")
    manifest = {"day": day.isoformat(), "pipeline": "local-model-v1",
                "planner": note, "tasks": [{"id": p["task"].key, "subject": p["subject"],
                            "text": p["task"].text, "sent_at": p["task"].sent.isoformat(),
                            "chapter": p["chapter"], "exercise": p["exercise"],
                            "question_numbers": p["question_numbers"],
                            "unresolved": p["unresolved"]} for p in plans],
                "sources": sources, "questions": questions, "packet_pages": count,
                "warnings": [w for p in plans for w in p["unresolved"]]}
    return payload, manifest


def generate_day(import_root: Path, day: date, workflow_root: Path | None, index_path: Path,
                 roles, *, archive_root: Path | None = None, max_packet_pages: int = 45) -> dict:
    """Publish one immutable baseline and one iPad PDF; never replace user work."""
    workflow = workflow_location(workflow_root or ICLOUD_WORKFLOW_ROOT)
    target = workflow / "Today’s Work" / day.isoformat() / "Homework Packet.pdf"
    sidecar = target.with_suffix(".json")
    archive = archive_root or (import_root.parent / "Workflow State")
    baseline = archive / "Original Packets" / day.isoformat() / "Homework Packet.pdf"
    if target.exists():
        if not sidecar.is_file() or not baseline.is_file():
            return {"state": "pending_repair", "reason": "Existing packet lacks its plan or immutable baseline"}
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
    selected, note = select_work(items, day, previously_planned(workflow), roles)
    plans = [source_plan(task, items, index_path, roles) for task in selected]
    payload, manifest = render_day(plans, day, note)
    if manifest["packet_pages"] > max_packet_pages:
        return {"state": "pending_load", "reason": "Packet exceeds page budget; no PDF published",
                "pages": manifest["packet_pages"]}
    if baseline.exists() and digest(baseline) != hashlib.sha256(payload).hexdigest():
        return {"state": "pending_conflict", "reason": "Immutable baseline differs"}
    if not baseline.exists():
        save_new_atomic(baseline, payload)
    manifest["baseline_path"] = str(baseline)
    manifest["baseline_sha256"] = hashlib.sha256(payload).hexdigest()
    if not save_new_atomic(sidecar, json.dumps(manifest, indent=2, ensure_ascii=False).encode()):
        return {"state": "pending_conflict", "reason": "Another plan already exists"}
    if not save_new_atomic(target, payload):
        return {"state": "existing", "packet": str(target), "sidecar": str(sidecar)}
    return {"state": "created", "packet": str(target), "sidecar": str(sidecar),
            "pages": manifest["packet_pages"], "tasks": len(selected),
            "warnings": manifest["warnings"]}


build_daily_packet = generate_day
