"""Nightly local completion and question review for a single iPad packet.

The editable PDF is the only work file in Today’s Work. The immutable original
is stored outside iCloud by local_pipeline. An uncertain assignment stays put.
"""

from __future__ import annotations

import hashlib
import json
from time import monotonic
from datetime import date, datetime, time
from pathlib import Path
from typing import Callable

import pymupdf

from local_review import completion_decision, review_question
from study_workflow import (IST, managed_packet_for_day, render_report_pdf, save_atomic,
                            workflow_location)


def _signature(path: Path) -> dict:
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _coverage(plan: dict) -> tuple[bool, str]:
    questions = plan.get("questions")
    tasks = plan.get("tasks")
    if not isinstance(questions, list) or not questions or not isinstance(tasks, list) or not tasks:
        return False, "Exact assigned question regions are unavailable"
    if plan.get("warnings") or any(task.get("unresolved") for task in tasks):
        return False, "Unresolved source or question mapping requires review"
    seen = set()
    for task in tasks:
        expected = task.get("question_numbers")
        if not isinstance(expected, list) or not expected or any(not isinstance(n, int) for n in expected):
            return False, "Question numbers are not fully enumerated"
        mapped = {int(q["id"].rsplit(":", 1)[-1]) for q in questions
                  if isinstance(q, dict) and q.get("id", "").startswith(task.get("id", "") + ":")
                  and str(q.get("id", "").rsplit(":", 1)[-1]).isdigit()}
        if mapped != set(expected):
            return False, "Some assigned questions lack verified crop boundaries"
    for q in questions:
        if not isinstance(q, dict) or q.get("id") in seen:
            return False, "Duplicate or invalid question region"
        seen.add(q["id"])
        box = q.get("bbox")
        if q.get("bbox_units") != "normalized" or not isinstance(box, list) or len(box) != 4 or not all(
                isinstance(n, (int, float)) and not isinstance(n, bool) for n in box):
            return False, "Question bounding box has no validated units"
        x0, y0, x1, y1 = box
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1) or not isinstance(q.get("packet_page"), int):
            return False, "Invalid question bounding box or packet page"
    return True, "Every assigned question has an exact source region"


def _crop(page: pymupdf.Page, box: list[float]) -> bytes:
    area = page.rect
    x0, y0, x1, y1 = box
    rect = pymupdf.Rect(area.x0 + x0*area.width, area.y0 + y0*area.height,
                        area.x0 + x1*area.width, area.y0 + y1*area.height)
    return page.get_pixmap(matrix=pymupdf.Matrix(1.7, 1.7), clip=rect, alpha=False).tobytes("png")


def publish_feedback(report: dict, target: Path, root: Path) -> None:
    """Publish question feedback and a separate, explicitly model-checked key."""
    day = report["day"]
    render_report_pdf(report, target.with_suffix(".pdf"), f"Daily feedback | {day}")
    save_atomic(target, json.dumps(report, indent=2, ensure_ascii=False).encode())
    entries = []
    for row in report["results"]:
        if row.get("assessment") in {"correct", "incorrect", "partial"} and row.get("solver_answer"):
            entries.extend([f"{row['subject']} | Page {row['page']} | Q{row.get('number', '?')}",
                            str(row["solver_answer"]), str(row.get("solver_solution", ""))])
    # Legacy answer keys may contain official solutions. Write to a distinct
    # name and identify the coverage and evidence on every model-checked key.
    key = root / "Answer Keys" / day / "Model-checked Answers.pdf"
    if entries or key.exists():
        render_report_pdf({"lines": ["Local solver and verifier agreement | Unofficial",
                                    "Only independently agreed answers are listed.", "", *entries]},
                          key, f"Model-checked answers | {day}")


def watch_day(workflow_root: Path, day: date, archive_root: Path, now: datetime, *,
              reviewer=review_question, vision_ready: bool = False,
              min_stable_seconds: int = 120, max_review_seconds: int = 600,
              force: bool = False,
              progress_callback: Callable[[dict], None] | None = None) -> dict:
    """Inspect only at night; move to Done only after complete, stable evidence.

    The first tick records the PDF signature. The second must see identical
    size and mtime after the stability interval. It never bootstraps a baseline
    from an edited iCloud file.
    """
    now = now.astimezone(IST)
    if not force and time(5) <= now.time() < time(23):
        return {"state": "daytime", "day": day.isoformat()}
    root = workflow_location(workflow_root)
    packet = managed_packet_for_day(root, day)
    sidecar = packet.with_suffix(".json")
    done = packet.parent / "Done" / packet.name
    working = root / "Working" / day.isoformat() / packet.name
    state_path = Path(archive_root) / "Watch" / f"{day.isoformat()}.json"
    report_path = root / "Report Card" / "Daily" / f"{day.isoformat()}.json"
    prior = json.loads(state_path.read_text()) if state_path.is_file() else {}
    done_is_reviewed = (done.is_file() and prior.get("state") == "reviewed"
                        and isinstance(prior.get("report"), dict)
                        and prior["report"].get("completed_sha256") == _sha(done))
    if done_is_reviewed:
        if not report_path.is_file() or not report_path.with_suffix(".pdf").is_file():
            try:
                checkpoint = json.loads(state_path.read_text())
                report = checkpoint["report"]
                if checkpoint.get("state") != "reviewed" or report["completed_sha256"] != _sha(done):
                    raise ValueError("Reviewed checkpoint does not match Done PDF")
                report["input"] = str(done)
                publish_feedback(report, report_path, root)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                return {"state": "needs_review", "reason": f"Done report recovery pending: {type(exc).__name__}: {exc}"}
        return {"state": "done", "packet": str(done)}
    # Accept the documented iPad save-to-Done flow. If work was previously
    # partial, keep reviewing that Working copy until it is complete.
    candidate = working if working.is_file() else done if done.is_file() else packet
    if not candidate.is_file() or not sidecar.is_file():
        return {"state": "missing_packet", "day": day.isoformat()}
    try:
        plan = json.loads(sidecar.read_text())
        if not plan.get("baseline_path"):
            return {"state": "needs_review", "reason": "Legacy packet has no verified immutable baseline"}
        baseline = Path(plan["baseline_path"])
        if not baseline.is_file() or _sha(baseline) != plan.get("baseline_sha256"):
            return {"state": "pending_baseline", "reason": "Immutable baseline missing or changed"}
        covered, reason = _coverage(plan)
        if not covered:
            return {"state": "needs_review", "reason": reason}
        signature = _signature(candidate)
        input_hash = _sha(candidate)
        if input_hash == plan["baseline_sha256"]:
            awaiting = {"day": day.isoformat(), "status": "awaiting_work",
                        "source_sha256": plan["baseline_sha256"], "completed_sha256": input_hash,
                        "input": str(candidate), "results": [
                            {"question_id": q["id"], "subject": q["subject"],
                             "chapter": q.get("chapter", ""), "page": q["packet_page"],
                             "number": q["id"].rsplit(":", 1)[-1], "attempted": False,
                             "assessment": "blank", "feedback": "No annotated submission was received by the nightly check."}
                            for q in plan["questions"]],
                        "note": "Nightly check completed. No submission was available; this is not a grade."}
            if not report_path.is_file() or json.loads(report_path.read_text()).get("status") != "awaiting_work":
                publish_feedback(awaiting, report_path, root)
            return {"state": "awaiting_work", "day": day.isoformat(), "report": str(report_path)}
        seen_at = datetime.fromisoformat(prior["first_seen_at"]) if prior.get("first_seen_at") else None
        if (prior.get("signature") != signature or prior.get("input_path") != str(candidate)
                or prior.get("input_sha256") != input_hash or seen_at is None):
            save_atomic(state_path, json.dumps({"signature": signature, "input_path": str(candidate),
                "input_sha256": input_hash, "first_seen_at": now.isoformat()}, indent=2).encode())
            return {"state": "waiting_for_stable_file", "day": day.isoformat()}
        if (now-seen_at).total_seconds() < min_stable_seconds:
            return {"state": "waiting_for_stable_file", "day": day.isoformat()}
        if not vision_ready:
            return {"state": "pending_vision", "reason": "Local image model has not passed a real vision test"}
        questions = plan["questions"]
        if prior.get("state") == "needs_review" and prior.get("input_sha256") == input_hash:
            return {"state": "needs_review", "missing": prior["missing"], "report": str(report_path)}
        deadline = monotonic() + max_review_seconds
        reviews = []
        progress = prior.get("progress", {}) if prior.get("input_sha256") == input_hash else {}
        chapters = {task["id"]: task.get("chapter", "") for task in plan["tasks"]}

        def chapter_for(question: dict) -> str:
            task_id = question.get("task_id")
            if task_id is None:
                task_id = next((key for key in chapters if question["id"].startswith(key + ":")), None)
            return question.get("chapter") or chapters.get(task_id, "")
        with pymupdf.open(baseline) as original, pymupdf.open(candidate) as work:
            if original.page_count != work.page_count:
                return {"state": "needs_review", "reason": "Edited PDF page count changed"}
            for question_index, question in enumerate(questions, 1):
                number = question["id"].rsplit(":", 1)[-1]
                if progress_callback:
                    progress_callback({"stage": "reviewing", "current_question": question_index,
                                       "total_questions": len(questions),
                                       "subject": question.get("subject"), "number": number})
                page_index = question["packet_page"] - 1
                if not 0 <= page_index < original.page_count:
                    return {"state": "needs_review", "reason": "Question page is outside packet"}
                source_image = _crop(original[page_index], question["bbox"])
                work_image = _crop(work[page_index], question["bbox"])
                if hashlib.sha256(source_image).digest() == hashlib.sha256(work_image).digest():
                    reviews.append({"question_id": question["id"], "subject": question["subject"],
                                    "page": question["packet_page"], "number": number, "attempted": False,
                                    "chapter": chapter_for(question),
                                    "assessment": "blank", "feedback": "No visible change in this question region."})
                    continue
                if question["id"] in progress:
                    reviews.append(progress[question["id"]])
                    continue
                if monotonic() >= deadline:
                    return {"state": "review_in_progress", "questions_reviewed": len(reviews)}
                result = reviewer(source_image, work_image, subject=question["subject"],
                                  question_id=question["id"])
                result.update(page=question["packet_page"], number=number,
                              chapter=chapter_for(question))
                reviews.append(result)
                if not result.get("feedback", "").startswith("Local review pending:"):
                    progress[question["id"]] = result
                    save_atomic(state_path, json.dumps({"signature": signature, "input_path": str(candidate),
                        "first_seen_at": seen_at.isoformat(), "input_sha256": input_hash,
                        "progress": progress}, ensure_ascii=False).encode())
        if _signature(candidate) != signature or _sha(candidate) != input_hash:
            return {"state": "waiting_for_stable_file", "reason": "PDF changed during review"}
        completion = completion_decision(reviews, [q["id"] for q in questions], file_stable=True)
        report = {"day": day.isoformat(), "status": "done" if completion["complete"] else "working",
                  "source_sha256": plan["baseline_sha256"],
                  "completed_sha256": input_hash, "input": str(packet), "results": reviews,
                  "complete": completion["complete"],
                  "note": "Question verdicts require independent local solver and verifier agreement; uncertain work needs review."}
        if not completion["complete"]:
            publish_feedback(report, report_path, root)
            # A visible partial attempt moves to Working and can be resumed
            # there on a later night. A blank PDF stays where it was.
            if any(row.get("attempted") is True for row in reviews):
                working.parent.mkdir(parents=True, exist_ok=True)
                if working.exists() and candidate != working:
                    return {"state": "needs_review", "reason": "Working packet already exists; refusing to overwrite"}
                if candidate != working:
                    candidate.replace(working)
                if candidate == packet and not packet.exists():
                    save_atomic(packet, baseline.read_bytes())
                report["input"] = str(working)
                publish_feedback(report, report_path, root)
                save_atomic(state_path, json.dumps({"signature": _signature(working),
                    "input_path": str(working), "first_seen_at": seen_at.isoformat(),
                    "input_sha256": _sha(working), "state": "working",
                    "missing": completion["missing_question_ids"],
                    "progress": progress}, ensure_ascii=False).encode())
                return {"state": "working", "packet": str(working),
                        "missing": completion["missing_question_ids"], "report": str(report_path)}
            # Transient model failures are retried against the same edit.
            if not any(row.get("feedback", "").startswith("Local review pending:") for row in reviews):
                save_atomic(state_path, json.dumps({"signature": signature, "input_path": str(candidate),
                    "first_seen_at": seen_at.isoformat(), "input_sha256": input_hash,
                    "state": "needs_review", "missing": completion["missing_question_ids"]}, indent=2).encode())
            return {"state": "needs_review", "missing": completion["missing_question_ids"],
                    "report": str(report_path)}
        done.parent.mkdir(parents=True, exist_ok=True)
        if done.exists() and candidate != done:
            return {"state": "needs_review", "reason": "Done packet exists; refusing to overwrite"}
        save_atomic(state_path, json.dumps({"state": "reviewed", "report": report},
                                           indent=2, ensure_ascii=False).encode())
        if candidate != done:
            candidate.replace(done)
        report["input"] = str(done)
        publish_feedback(report, report_path, root)
        return {"state": "done", "packet": str(done), "report": str(report_path),
                "questions": len(reviews)}
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, pymupdf.FileDataError) as exc:
        return {"state": "needs_review", "reason": f"Local review paused: {type(exc).__name__}: {exc}"}
