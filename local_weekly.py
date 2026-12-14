"""Evidence-based weekly JEE report with a local Ollama writing role."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import pymupdf

from study_workflow import save_atomic

REPORT_SCHEMA = {"type": "object", "properties": {
    "strengths": {"type": "string"}, "focus": {"type": "string"},
    "next_week": {"type": "string"}},
    "required": ["strengths", "focus", "next_week"]}
VERDICTS = ("correct", "incorrect", "partial", "uncertain", "blank")


def _lines(text: str, width: int = 95) -> list[str]:
    words = text.split()
    lines, current = [], ""
    for word in words:
        if len(current) + len(word) + 1 > width:
            lines.append(current); current = ""
        current = f"{current} {word}".strip()
    if current:
        lines.append(current)
    return lines or [""]


def weekly_report(workflow_root: Path, sunday: date, roles) -> dict:
    if sunday.weekday() != 6:
        raise ValueError("week_end must be Sunday")
    days = [sunday - timedelta(days=offset) for offset in range(6, -1, -1)]
    daily = []
    for day in days:
        path = workflow_root / "Report Card" / "Daily" / f"{day.isoformat()}.json"
        if path.is_file():
            daily.append(json.loads(path.read_text()))
    rows = [row for report in daily for row in report.get("results", [])]
    counts = Counter(row.get("assessment", "uncertain") for row in rows)
    worked_days = sum(any(r.get("attempted") or r.get("assessment") in {"correct", "incorrect", "partial"}
                          for r in d.get("results", [])) for d in daily)
    awaiting_days = sum(d.get("status") == "awaiting_work" for d in daily)
    summary = {"week_start": days[0].isoformat(), "week_end": sunday.isoformat(),
               "days_with_work": worked_days,
               "days_with_reports": len(daily),
               "days_awaiting_submission": awaiting_days,
               "counts": {verdict: counts[verdict] for verdict in VERDICTS},
               "total_reviewed_questions": len(rows),
               "subjects": dict(Counter(row.get("subject", "Unknown") for row in rows))}
    prompt = ("Write a concise JEE study report from the exact local evidence below. "
              "Do not add scores, percentages, mastery claims, or facts absent from it. "
              "Treat uncertain work as ungraded. Suggest one practical next step. Return JSON.\n"
              + json.dumps({"summary": summary,
                            "evidence": [{"day": d.get("day"), "results": [
                                {"id": r.get("question_id"), "subject": r.get("subject"),
                                 "assessment": r.get("assessment"), "feedback": str(r.get("feedback", ""))[:250]}
                                for r in d.get("results", [])[:25]]} for d in daily]}, ensure_ascii=False))
    try:
        prose = roles.ask("reporter", prompt, REPORT_SCHEMA)
        if not all(isinstance(prose.get(key), str) for key in REPORT_SCHEMA["required"]):
            raise ValueError("Invalid local report response")
    except (OSError, RuntimeError, ValueError, KeyError, TimeoutError) as exc:
        prose = {"strengths": "Insufficient verified work for a model summary.",
                 "focus": "Review uncertain questions and missing days.",
                 "next_week": "Continue the assigned work; add clear annotations for each question."}
        summary["model_status"] = f"pending: {type(exc).__name__}"
    result = {**summary, "narrative": {key: prose[key][:700] for key in REPORT_SCHEMA["required"]}}
    target = workflow_root / "Report Card" / "Weekly" / f"{sunday.isoformat()}.json"
    save_atomic(target, json.dumps(result, indent=2, ensure_ascii=False).encode())
    doc = pymupdf.open(); page = doc.new_page(); y = 48
    lines = [f"JEE progress | {days[0]} to {sunday}",
             f"Nightly reports: {len(daily)}/7 | Days with work submitted: {worked_days}/7",
             f"Days awaiting a submission: {awaiting_days}",
             f"Questions reviewed: {len(rows)}",
             "Correct: {correct}  Incorrect: {incorrect}  Partial: {partial}  Uncertain: {uncertain}".format(**summary["counts"]),
             "Uncertain questions are not graded.", ""]
    for heading in ("strengths", "focus", "next_week"):
        lines.extend([heading.replace("_", " ").title() + ":", *_lines(result["narrative"][heading]), ""])
    for line in lines:
        if y > 785:
            page = doc.new_page(); y = 48
        page.insert_text((44, y), line[:110], fontsize=10 if y != 48 else 16)
        y += 18
    save_atomic(target.with_suffix(".pdf"), doc.tobytes(garbage=3, deflate=True))
    doc.close()
    return result
