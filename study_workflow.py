"""Local, conservative daily JEE homework packets and evidence-based reports.

This module reads the Telegram collector manifest without changing it. Packets,
user work, and reports live beside the import, so the original files survive.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pymupdf

from telegram_collector import DEFAULT_ROOT

IST = ZoneInfo("Asia/Kolkata")
WORKFLOW_ROOT = Path.home() / "Study" / "JEE Prep" / "Workflow"
SUBJECTS = ("Physics", "Chemistry", "Mathematics")
HW = re.compile(r"\b(hw|home\s*work|dpp|assignment|exercise|intext|questions?\s*(?:to\s*be\s*)?solved)\b", re.I)
KEY = re.compile(r"\b(solution|answer\s*key|soln|solns)\b", re.I)
STOP = {"homework", "dpp", "module", "pdf", "from", "complete", "lecture", "notes", "exercise", "intext", "questions", "question", "all", "the", "and", "for", "with", "chapter", "subjective", "objective", "physics", "chemistry", "maths", "mathematics"}
ROOT_NAME = "Study Workflow"
BASELINE_CHAT_COUNTS = {"active": 109, "active_chat": 659, "older_1": 492, "older_2": 561}
SAMPLE_NAME = "Sample Math Homework"


@dataclass(frozen=True)
class Item:
    chat_id: int
    message_id: int
    sent: datetime
    text: str
    source_name: str
    path: Path | None
    status: str
    chat_role: str = ""

    @property
    def key(self) -> str:
        return f"{self.chat_id}:{self.message_id}"


def items_from_manifest(import_root: Path) -> list[Item]:
    db = sqlite3.connect(f"file:{import_root / 'manifest.sqlite3'}?mode=ro", uri=True)
    try:
        role = "chat_role" if any(column[1] == "chat_role" for column in db.execute("PRAGMA table_info(messages)")) else "'' AS chat_role"
        # Test/timetable notices are often classified as announcement media by
        # the collector. Keep them available to the planner; is_task remains
        # narrow so unrelated announcements never become homework.
        # Retain announcement text as well as attachments. The timetable indexer
        # pairs a caption with files sent immediately afterwards, and the planner
        # needs Telegram test notices to build the seven-day revision window.
        rows = db.execute(f"SELECT chat_id,message_id,sent_at,text,source_name,destination,status,{role} FROM messages WHERE status IN ('downloaded','duplicate','text_homework','text','skipped_nonstudy_media') ORDER BY sent_at,message_id").fetchall()
    finally:
        db.close()
    return [Item(int(a), int(b), datetime.fromisoformat(c).astimezone(IST), d or "", e or "", Path(f) if f else None, g, h or "") for a,b,c,d,e,f,g,h in rows]


def baseline_reconciliation(import_root: Path) -> dict:
    """Safely determine whether the full four-chat baseline is reconciled.

    The collector uses WAL mode. A short read-only transaction sees either a
    consistent prior snapshot or a completed newer snapshot; a lock/error is a
    retry condition, never evidence that collection is complete.
    """
    manifest = import_root / "manifest.sqlite3"
    expected = dict(BASELINE_CHAT_COUNTS)
    result = {"ready": False, "expected": expected, "counts": {}, "failed": None}
    if not manifest.is_file():
        result["reason"] = "manifest is not available yet"
        return result
    try:
        db = sqlite3.connect(f"file:{manifest}?mode=ro", uri=True, timeout=2)
        try:
            db.execute("PRAGMA busy_timeout=2000")
            rows = db.execute("SELECT chat_role, COUNT(*) FROM messages GROUP BY chat_role").fetchall()
            result["counts"] = {role: int(count) for role, count in rows}
            result["failed"] = int(db.execute("SELECT COUNT(*) FROM messages WHERE status='failed'").fetchone()[0])
        finally:
            db.close()
    except sqlite3.Error as exc:
        result["reason"] = f"manifest read will retry: {type(exc).__name__}: {exc}"
        return result
    missing = {role: minimum for role, minimum in expected.items() if result["counts"].get(role, 0) < minimum}
    if result["failed"]:
        result["reason"] = f"{result['failed']} failed message(s) remain"
    elif missing:
        result["reason"] = "baseline chat counts not yet reconciled"
        result["missing"] = missing
    else:
        result["ready"] = True
        result["reason"] = "all baseline chat counts reconciled with no failed messages"
    return result


def workflow_location(workflow_root: Path | None = None) -> Path:
    """Keep workflow files on the Mac; the Tailscale dashboard serves them to iPad."""
    return (workflow_root or WORKFLOW_ROOT).expanduser().resolve()


def _reviewable_packet_sidecar(packet: Path, day: date) -> bool:
    """Only adopt an existing alternate PDF when its immutable review map is intact."""
    sidecar = packet.with_suffix(".json")
    try:
        plan = json.loads(sidecar.read_text())
        baseline = Path(plan["baseline_path"])
        workflow = packet.parents[2]
        copies = [packet, packet.parent / "Done" / packet.name,
                  workflow / "Working" / day.isoformat() / packet.name]
        if (plan.get("day") != day.isoformat()
                or not isinstance(plan.get("tasks"), list) or not plan["tasks"]
                or not isinstance(plan.get("questions"), list) or not plan["questions"]
                or plan.get("warnings") or not baseline.is_file()
                or not any(copy.is_file() for copy in copies)):
            return False
        if any(task.get("unresolved") for task in plan["tasks"]):
            return False
        return hashlib.sha256(baseline.read_bytes()).hexdigest() == plan.get("baseline_sha256")
    except (OSError, ValueError, KeyError, TypeError):
        return False


def managed_packet_for_day(workflow_root: Path | None, day: date) -> Path:
    """Choose the day's reviewable packet without replacing legacy/user files."""
    day_root = workflow_location(workflow_root) / "Today’s Work" / day.isoformat()
    standard = day_root / "Homework Packet.pdf"
    candidates = [standard, *(path.with_suffix(".pdf") for path in sorted(day_root.glob("*.json"))
                              if path.name != standard.with_suffix(".json").name)]
    for packet in candidates:
        if _reviewable_packet_sidecar(packet, day):
            return packet
    return standard


def subject_of(item: Item) -> str | None:
    blob = (item.text + " " + item.source_name + " " + (str(item.path) if item.path else "")).lower()
    hits = [name for name, forms in {"Physics": ("physics", "phy", "fluid", "elasticity", "viscosity"), "Chemistry": ("chemistry", "chem", "iupac", "equilibrium", "nitrogen", "pnictogen")}.items() if any(re.search(r"\b" + re.escape(f) + r"\b", blob) for f in forms)]
    hits += [name for name, forms in {"Mathematics": ("maths", "mathematics", "pnc", "quadratic", "sequence")}.items() if any(re.search(r"\b" + re.escape(f) + r"\b", blob) for f in forms)]
    return hits[0] if len(hits) == 1 else None


def is_task(item: Item) -> bool:
    if item.status == "text_homework":
        return True
    if not item.path or item.path.suffix.lower() != ".pdf":
        return False
    # A lecture note can contain many "exercise" references. It is revision
    # material, not an assignment unless the Telegram caption itself assigns it.
    if re.search(r"lecture|notes?|handout|theory", item.source_name, re.I):
        return bool(HW.search(item.text)) and not KEY.search(item.source_name)
    return bool(HW.search(item.text + " " + item.source_name)) and not KEY.search(item.source_name)


def tokens(value: str) -> set[str]:
    return {x for x in re.findall(r"[a-z]{3,}", value.lower()) if x not in STOP}


_RELATED_PDF_ITEMS: list[Item] | None = None
_RELATED_PDF_ROWS: list[tuple[Item, set[str], str, str | None]] = []
_RELATED_PDF_RESULTS: dict[str, list[Item]] = {}


def related_pdfs(task: Item, available: list[Item]) -> list[Item]:
    """Only attach a nearby PDF with a distinctive name/topic or direct reply.

    Filename guesses are deliberately conservative; unresolved references stay
    visible in the packet so the student does not get the wrong chapter.
    """
    global _RELATED_PDF_ITEMS, _RELATED_PDF_ROWS, _RELATED_PDF_RESULTS
    if _RELATED_PDF_ITEMS is not available:
        rows = []
        for candidate in available:
            if not candidate.path or candidate.path.suffix.lower() != ".pdf":
                continue
            location = " ".join(candidate.path.parts).lower()
            candidate_name = candidate.source_name.lower()
            if (not candidate.path.is_file() or KEY.search(candidate.source_name)
                    or re.search(r"lecture\s*notes|solutions?\s*(?:and|&)\s*keys|tests?\s*and\s*pyqs", location)
                    or re.search(r"\b(lecture|notes|solution|answer\s*key|soln)\b", candidate.source_name, re.I)):
                continue
            rows.append((candidate, tokens(candidate.source_name + " " + candidate.text),
                         candidate_name, subject_of(candidate)))
        _RELATED_PDF_ITEMS = available
        _RELATED_PDF_ROWS = rows
        _RELATED_PDF_RESULTS = {}
    if task.key in _RELATED_PDF_RESULTS:
        return _RELATED_PDF_RESULTS[task.key]

    topic = tokens(task.text)
    same_subject = subject_of(task)
    explicit_kind = ("dpp" if re.search(r"\bfrom\s+dpp\b|\bdpp\s*[-#]?\s*\d+", task.text, re.I)
                     else "module" if re.search(r"\bfrom\s+module\b", task.text, re.I)
                     else "")
    found = []
    for candidate, candidate_terms, candidate_name, candidate_subject in _RELATED_PDF_ROWS:
        if candidate.key == task.key:
            continue
        # Never use lecture notes, answer/solution folders, or review material
        # as a proxy for an assigned worksheet. These files were previously
        # selected just because their OCR happened to mention the same chapter.
        if same_subject and candidate_subject not in (same_subject, None):
            continue
        if explicit_kind == "module" and re.search(r"\bdpp\b", candidate_name):
            continue
        if explicit_kind == "dpp" and "dpp" not in candidate_name:
            continue
        delta = abs((candidate.sent - task.sent).total_seconds())
        shared = topic & candidate_terms
        # Homework captions are frequently terse (“Maths HW from DPP”) while
        # the chapter exists only in the PDF sent seconds later. In the same
        # subject, a PDF within five minutes is a direct attachment candidate
        # even when the caption and filename share no chapter token.
        if delta <= 3600 and (len(shared) >= 1 or (same_subject and delta <= 300)):
            found.append(candidate)
    result = sorted(found, key=lambda x: (abs((x.sent-task.sent).total_seconds()), x.key))[:3]
    _RELATED_PDF_RESULTS[task.key] = result
    return result


def resolved_tasks(items: list[Item], day: date, backlog_limit: int = 1) -> tuple[list[Item], list[Item], dict[str,list[Item]]]:
    """Select new homework plus one older task on a light day.

    The Dec 4 cutoff is based on the *assigned* date, never PDF file mtime.
    A daily plan at 02:00 includes the prior calendar day's messages.
    """
    tasks = [x for x in items if is_task(x)]
    today = [x for x in tasks if x.sent.date() == day - timedelta(days=1) and x.sent.date() >= date(2026,12,4)]
    backlog = [x for x in tasks if x.sent.date() < date(2026,12,4)]
    # Prefer the most recent backlog, which is likelier to match current topics.
    selected_backlog = list(reversed(backlog))[:backlog_limit if len(today) < 4 else 0]
    selected = today + selected_backlog
    attached: dict[str,list[Item]] = {}
    for task in selected:
        attached[task.key] = [task] if task.path and task.path.suffix.lower() == ".pdf" and task.path.is_file() else related_pdfs(task, items)
    return today, selected_backlog, attached


def previously_planned(workflow_root: Path) -> set[str]:
    used = set()
    for file in (workflow_root / "Today’s Work").glob("*/Homework Packet.json"):
        try:
            used.update(entry["id"] for entry in json.loads(file.read_text())["tasks"])
        except (OSError,ValueError,KeyError):
            continue
    return used


def save_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Different launchd jobs publish planner and review status at the same
    # time. A shared fixed .tmp name lets one writer remove another's file.
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def save_new_atomic(path: Path, data: bytes) -> bool:
    """Atomically create a file without replacing an existing user artifact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def sample_paths(workflow_root: Path) -> tuple[Path, Path, Path]:
    directory = workflow_root / "Sample Packets" / "Mathematics"
    return (directory / f"{SAMPLE_NAME}.pdf", directory / f"{SAMPLE_NAME}.json",
            directory / f"{SAMPLE_NAME}.status.json")


def readable_math_homework(item: Item) -> dict | None:
    """Return evidence for a direct, unambiguous Mathematics assignment PDF.

    Samples intentionally do not use a nearby file as a proxy for a text-only
    assignment: that could attach a lecture, solution, or unrelated textbook.
    """
    if (item.status not in ("downloaded", "duplicate") or subject_of(item) != "Mathematics" or
            not item.path or item.path.suffix.lower() != ".pdf" or not item.path.is_file() or
            not item.text.strip() or not HW.search(item.text) or KEY.search(item.text + " " + item.source_name)):
        return None
    # The assignment text and its own PDF must both clearly identify Mathematics
    # or a well-known maths topic. This rejects ambiguous module/book references.
    math_signal = re.compile(r"\b(maths?|mathematics|algebra|calculus|trigonometry|coordinate|quadratic|integration|differentiation|sequence|permutation|combination)\b", re.I)
    if not math_signal.search(item.text) or not math_signal.search(item.source_name + " " + item.text):
        return None
    try:
        with pymupdf.open(item.path) as source:
            if not source.is_pdf or source.needs_pass or not 1 <= source.page_count <= 20:
                return None
            extracted = "\n".join(source[index].get_text().strip() for index in range(source.page_count))
            if len(re.sub(r"\s+", "", extracted)) < 40:
                return None
            return {"item": item, "source_pages": source.page_count,
                    "sha256": hashlib.sha256(item.path.read_bytes()).hexdigest()}
    except (OSError, RuntimeError, ValueError, pymupdf.FileDataError):
        return None


def select_sample_math_homework(import_root: Path) -> tuple[list[dict], str]:
    """Pick a small, explicitly assigned set of PDFs with traceable message IDs."""
    items = items_from_manifest(import_root)
    by_chat = {}
    for item in items:
        by_chat.setdefault(item.chat_id, {})[item.message_id] = item
    # A teacher's "above two sheets" instruction is a direct link to the two
    # immediately preceding posts in the same chat. Accept only the complete
    # pair, with consistent AM-GM sheet names and readable PDF page images.
    for assignment in reversed(items):
        if (assignment.status != "text_homework" or subject_of(assignment) != "Mathematics"
                or not re.search(r"\babove two sheets\b", assignment.text, re.I)):
            continue
        prior = [by_chat[assignment.chat_id].get(assignment.message_id - offset) for offset in (2, 1)]
        if any(source is None for source in prior):
            continue
        names = [source.source_name.lower() for source in prior]
        if not all("am gm" in name and "level" in name and not KEY.search(name) for name in names):
            continue
        selected = []
        total = 0
        for source in prior:
            if (source.status not in ("downloaded", "duplicate") or not source.path or
                    source.path.suffix.lower() != ".pdf" or not source.path.is_file() or
                    not 0 <= (assignment.sent - source.sent).total_seconds() <= 3600):
                break
            try:
                with pymupdf.open(source.path) as pdf:
                    if not pdf.is_pdf or pdf.needs_pass or not 1 <= pdf.page_count <= 20 or not all(
                            page.get_text().strip() or page.get_images() or page.get_drawings() for page in pdf):
                        break
                    count = pdf.page_count
                total += count
                if total > 20:
                    break
                selected.append({"item": source, "assignment": assignment, "source_pages": count,
                                 "sha256": hashlib.sha256(source.path.read_bytes()).hexdigest()})
            except (OSError, RuntimeError, ValueError, pymupdf.FileDataError):
                break
        if len(selected) == 2:
            return selected, "explicit same-chat two-sheet assignment"
    # A single DPP may be posted, followed by its solution, then an explicit
    # homework instruction. The solution is rejected and the one adjacent,
    # clearly named Maths DPP is retained with the instruction as provenance.
    for assignment in reversed(items):
        if (assignment.status != "text_homework" or subject_of(assignment) != "Mathematics" or
                not re.search(r"\bdpp\b", assignment.text, re.I)):
            continue
        prior = [by_chat[assignment.chat_id].get(assignment.message_id - offset) for offset in (1, 2, 3)]
        sources = [source for source in prior if source and "dpp" in source.source_name.lower() and
                   subject_of(source) == "Mathematics" and not KEY.search(source.source_name + " " + source.text)]
        if len(sources) != 1:
            continue
        source = sources[0]
        if (source.status not in ("downloaded", "duplicate") or not source.path or
                source.path.suffix.lower() != ".pdf" or not source.path.is_file() or
                not 0 <= (assignment.sent - source.sent).total_seconds() <= 3600):
            continue
        try:
            with pymupdf.open(source.path) as pdf:
                if (not pdf.is_pdf or pdf.needs_pass or not 1 <= pdf.page_count <= 20 or
                        not all(page.get_text().strip() or page.get_images() or page.get_drawings() for page in pdf)):
                    continue
                count = pdf.page_count
            return [{"item": source, "assignment": assignment, "source_pages": count,
                     "sha256": hashlib.sha256(source.path.read_bytes()).hexdigest()}], "explicit same-chat DPP assignment"
        except (OSError, RuntimeError, ValueError, pymupdf.FileDataError):
            continue
    candidates = [entry for item in items_from_manifest(import_root)
                  if (entry := readable_math_homework(item)) is not None]
    # Prefer the smallest direct packet, then the most recent assignment.
    candidates.sort(key=lambda entry: (entry["source_pages"], -entry["item"].sent.timestamp(), entry["item"].key))
    selected: list[dict] = []
    pages = 0
    for entry in candidates:
        if len(selected) == 2 or pages + entry["source_pages"] > 20:
            continue
        selected.append(entry)
        pages += entry["source_pages"]
        # One direct assignment is enough for the intentionally small sample.
        break
    if not selected:
        return [], "No direct, readable Mathematics homework PDF with explicit assignment text is available yet."
    return selected, "ready"


def render_sample_math_packet(selected: list[dict], output: Path) -> dict:
    """Render a clearly labelled backlog sample without changing source PDFs."""
    document = pymupdf.open()
    cover = document.new_page()
    y = 52
    lines = ["SAMPLE — Mathematics Homework (Backlog)",
             "Not part of the daily plan. Do not treat this as assigned today.",
             "Original Telegram assignment and source pages follow."]
    for entry in selected:
        item = entry["item"]
        assignment = entry.get("assignment", item)
        lines += ["", f"Assigned: {assignment.sent:%d %b %Y, %H:%M} IST | {assignment.key}",
                  f"Chat role: {assignment.chat_role} | Source: {item.source_name} ({item.key})",
                  "Assigned message:"]
        lines += [part for line in assignment.text.splitlines() for part in ([line[i:i+96] for i in range(0, len(line), 96)] or [""])][:12]
    for line in lines:
        if y > 790:
            cover = document.new_page(); y = 50
        cover.insert_text((45, y), line, fontsize=10 if not line.startswith("SAMPLE") else 16)
        y += 17 if not line.startswith("SAMPLE") else 28
    sources = []
    for entry in selected:
        item = entry["item"]
        start = document.page_count + 1
        with pymupdf.open(item.path) as source:
            document.insert_pdf(source)
        sources.append({
            "id": item.key,
            "assignment_id": entry.get("assignment", item).key,
            "assignment_sent_at": entry.get("assignment", item).sent.isoformat(),
            "chat_id": item.chat_id,
            "message_id": item.message_id,
            "sent_at": item.sent.isoformat(),
            "chat_role": item.chat_role,
            "assigned_message_text": entry.get("assignment", item).text,
            "source_name": item.source_name,
            "original_path": str(item.path),
            "sha256": entry["sha256"],
            "source_pdf_pages": [1, entry["source_pages"]],
            "sample_packet_pages": [start, document.page_count],
        })
    if not document.is_pdf or document.page_count < 2:
        document.close()
        raise ValueError("Sample packet did not contain a readable source PDF")
    payload = document.tobytes(garbage=3, deflate=True)
    document.close()
    # Verify the bytes that will be published, rather than only the source.
    with pymupdf.open(stream=payload, filetype="pdf") as verify:
        if verify.page_count < 2:
            raise ValueError("Sample packet verification failed")
    return {"sample": True, "kind": "backlog", "subject": "Mathematics",
            "title": "SAMPLE — Mathematics Homework (Backlog)",
            "source_page_total": sum(entry["source_pages"] for entry in selected),
            "sources": sources, "packet_pages": 1 + sum(entry["source_pages"] for entry in selected),
            "pdf_bytes": payload}


def sample_math_packet(import_root: Path, workflow_root: Path | None = None) -> dict:
    """Create the one-time sample only after the immutable baseline gate passes."""
    workflow = workflow_location(workflow_root)
    output, sidecar, status_path = sample_paths(workflow)
    gate = baseline_reconciliation(import_root)
    if output.exists():
        # Never replace an existing packet: it may contain student annotations.
        return {"state": "already_created", "packet": str(output), "sidecar": str(sidecar), "gate": gate}
    if not gate["ready"]:
        return {"state": "waiting_for_import", "gate": gate}
    try:
        selected, reason = select_sample_math_homework(import_root)
    except sqlite3.Error as exc:
        return {"state": "waiting_for_manifest_read", "reason": f"manifest read will retry: {type(exc).__name__}: {exc}", "gate": gate}
    if not selected:
        pending = {"state": "pending_match", "sample": True, "subject": "Mathematics", "kind": "backlog",
                   "reason": reason, "gate": gate}
        save_atomic(status_path, json.dumps(pending, indent=2, ensure_ascii=False).encode())
        return pending
    if sidecar.exists():
        return {"state": "pending_repair", "reason": "Sample sidecar exists without a packet; preserving it without overwrite.", "gate": gate}
    rendered = render_sample_math_packet(selected, output)
    payload = rendered.pop("pdf_bytes")
    rendered.update({"state": "created", "packet": str(output), "sidecar": str(sidecar), "gate": gate})
    # Neither write replaces an existing file. A collision is treated as a
    # preserved artifact, not permission to overwrite a student's annotation.
    if not save_new_atomic(output, payload):
        return {"state": "already_created", "packet": str(output), "sidecar": str(sidecar), "gate": gate}
    if not save_new_atomic(sidecar, json.dumps(rendered, indent=2, ensure_ascii=False).encode()):
        return {"state": "pending_repair", "reason": "Packet was created but sidecar already exists; neither file was overwritten.", "packet": str(output), "gate": gate}
    # Validate paths and page ranges after publication.
    with pymupdf.open(output) as verify:
        if verify.page_count != rendered["packet_pages"] or any(not Path(entry["original_path"]).is_file() for entry in rendered["sources"]):
            raise ValueError("Published sample failed source/path verification")
    save_atomic(status_path, json.dumps({"state": "created", "packet": str(output), "sidecar": str(sidecar), "gate": gate}, indent=2).encode())
    return rendered


def render_packet(items: list[Item], attached: dict[str,list[Item]], day: date, output: Path) -> dict:
    source_ids: set[str] = set()
    source_files: list[dict] = []
    warnings: list[str] = []
    packet = pymupdf.open()
    page = packet.new_page()
    title = f"JEE Homework | {day.isoformat()}"
    y = 50
    page.insert_text((48,y),title,fontsize=17)
    y += 33
    for number, item in enumerate(items, 1):
        lines = [f"{number}. {subject_of(item) or 'Subject unclear'} | {item.sent:%d %b %H:%M} IST | {item.key}"]
        lines += [line[:110] for line in (item.text or item.source_name).splitlines() if line.strip()][:9]
        if not attached[item.key]:
            lines.append("SOURCE NOT FOUND: use the original module/book; verify pages manually.")
            warnings.append(item.key)
        for line in lines:
            for wrapped in [line[i:i+103] for i in range(0,len(line),103)] or [""]:
                if y > 780:
                    page = packet.new_page(); y = 45
                page.insert_text((48,y),wrapped,fontsize=9)
                y += 13
        y += 11
    if not items:
        page.insert_text((48,100),"No new assignments found; check Telegram for late posts.",fontsize=11)
    for task in items:
        for source in attached[task.key]:
            if source.key in source_ids:
                continue
            location = " ".join(source.path.parts).lower() if source.path else ""
            if (not source.path or re.search(r"lecture\s*notes|solutions?\s*(?:and|&)\s*keys|tests?\s*and\s*pyqs", location)
                    or re.search(r"\b(lecture|notes|solution|answer\s*key|soln)\b", source.source_name, re.I)):
                warnings.append(f"{source.key}: excluded non-homework source")
                continue
            source_ids.add(source.key)
            try:
                with pymupdf.open(source.path) as original:
                    if not original.is_pdf or original.needs_pass:
                        raise ValueError("Not a readable PDF")
                    start = packet.page_count
                    packet.insert_pdf(original)
                    source_files.append({"id":source.key,"path":str(source.path),"pages":[start+1,packet.page_count]})
            except Exception as exc:
                warnings.append(f"{source.key}: {type(exc).__name__}: {exc}")
    manifest = {"day":day.isoformat(),"tasks":[{"id":t.key,"sent_at":t.sent.isoformat(),"text":t.text,"source_name":t.source_name,"original":str(t.path) if t.path else None,"attached":[s.key for s in attached[t.key]]} for t in items],"sources":source_files,"warnings":warnings,"packet_pages":packet.page_count}
    save_atomic(output, packet.tobytes(garbage=3,deflate=True))
    packet.close()
    save_atomic(output.with_suffix(".json"), json.dumps(manifest,indent=2,ensure_ascii=False).encode())
    return manifest


def make_day(import_root: Path, day: date, backlog_limit: int = 1, workflow_root: Path | None = None) -> dict:
    workflow_root = workflow_location(workflow_root)
    work = workflow_root / "Today’s Work" / day.isoformat()
    output = work / "Homework Packet.pdf"
    # The empty destination makes the iPad handoff explicit without touching
    # the original packet or implying that handwriting has been checked.
    (work / "Done").mkdir(parents=True, exist_ok=True)
    if output.exists() and output.with_suffix(".json").exists():
        return json.loads(output.with_suffix(".json").read_text())
    all_items = items_from_manifest(import_root)
    current, backlog, attached = resolved_tasks(all_items,day,backlog_limit)
    used = previously_planned(workflow_root)
    backlog = [entry for entry in reversed([x for x in all_items if is_task(x) and x.sent.date()<date(2026,12,4)]) if entry.key not in used][:backlog_limit if len(current)<4 else 0]
    attached = {entry.key: ([entry] if entry.path and entry.path.suffix.lower()==".pdf" and entry.path.is_file() else related_pdfs(entry,all_items)) for entry in current+backlog}
    result = render_packet(current+backlog,attached,day,output)
    result["packet"] = str(output)
    return result


def model_available(base: str, model: str) -> tuple[bool,str]:
    try:
        with urllib.request.urlopen(base.rstrip("/")+"/api/show",data=json.dumps({"model":model}).encode(),timeout=8) as response:
            info = json.load(response)
        capabilities = info.get("capabilities",[])
        if "vision" not in capabilities:
            return False, f"{model} does not report vision capability: {capabilities}"
        return True,"ready"
    except (OSError,ValueError,urllib.error.HTTPError) as exc:
        return False,f"Local model unavailable: {type(exc).__name__}: {exc}"


def vision_self_test(base: str, model: str) -> tuple[bool, str]:
    """Verify image input with a deterministic local sample, not model metadata."""
    ready, reason = model_available(base, model)
    if not ready:
        return False, reason
    document = pymupdf.open()
    page = document.new_page(width=400, height=120)
    page.insert_text((40, 70), "VISION-CHECK 314", fontsize=28)
    image = page_png(page)
    document.close()
    payload = {
        "model": model,
        "stream": False,
        "format": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "messages": [{"role": "user", "content": "Read the exact text in this image. Return JSON.", "images": [base64.b64encode(image).decode()]}],
        "options": {"temperature": 0},
    }
    try:
        request = urllib.request.Request(base.rstrip("/")+"/api/chat", data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=300) as response:
            result = json.load(response)
        text = json.loads(result["message"]["content"]).get("text", "")
        return ("VISION-CHECK 314" in text.upper(), f"controlled sample returned: {text!r}")
    except (OSError, ValueError, KeyError, urllib.error.HTTPError) as exc:
        return False, f"Vision self-test failed: {type(exc).__name__}: {exc}"


def ollama_page(base: str, model: str, original: bytes, completed: bytes, key: bytes | None) -> dict:
    schema={"type":"object","properties":{
        "handwriting_legible":{"type":"boolean"},"answer_present":{"type":"boolean"},
        "transcription":{"type":"string"},"assessment":{"type":"string","enum":["correct","incorrect","partial","uncertain"]},
        "feedback":{"type":"string"},"evidence":{"type":"string"}},
        "required":["handwriting_legible","answer_present","transcription","assessment","feedback","evidence"]}
    prompt=("Images are in order: original homework page, completed page, then optional official answer key. "
            "Read only handwriting ADDED to the completed page. Compare the exact question and the key when present. "
            "If no third key image is present, only transcribe and describe the attempted handwriting; assessment MUST be uncertain. "
            "If the answer is illegible, the page lacks a matching key, or the correspondence is unclear, assessment MUST be uncertain. "
            "Do not invent a solution, a question number, or an answer. Give concise evidence and uncertainty. Return JSON.")
    images=[base64.b64encode(x).decode() for x in [original,completed]+([key] if key else [])]
    payload={"model":model,"stream":False,"format":schema,"options":{"temperature":0},
             "messages":[{"role":"user","content":prompt,"images":images}]}
    request=urllib.request.Request(base.rstrip("/")+"/api/chat",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json"})
    with urllib.request.urlopen(request,timeout=300) as response:
        result=json.load(response)
    return json.loads(result["message"]["content"])


def page_png(page: pymupdf.Page) -> bytes:
    # Approximately 150 dpi, enough for many annotations without huge requests.
    return page.get_pixmap(matrix=pymupdf.Matrix(2,2),alpha=False).tobytes("png")


def page_changed(first: pymupdf.Page, second: pymupdf.Page) -> bool:
    return hashlib.sha256(page_png(first)).digest()!=hashlib.sha256(page_png(second)).digest()


def explicit_key_reference(answer_keys: dict, source_id: str, source_page: int) -> dict | None:
    """Return only an explicit source-page-to-key-page association.

    A path to an answer-key PDF cannot establish that corresponding pages
    contain the same question: keys are commonly reordered or incomplete.
    """
    source = answer_keys.get(source_id)
    if not isinstance(source, dict):  # Reject legacy {source_id: "/key.pdf"}.
        return None
    pages = source.get("pages")
    entry = pages.get(str(source_page)) if isinstance(pages, dict) else None
    if not isinstance(entry, dict):
        return None
    key_path, key_page = entry.get("key_path"), entry.get("key_page")
    if not isinstance(key_path, str) or not isinstance(key_page, int) or key_page < 1:
        return None
    source_question = entry.get("source_question_id")
    key_question = entry.get("key_question_id")
    if ((source_question is not None or key_question is not None) and
            (not isinstance(source_question, str) or source_question != key_question)):
        return None
    return {
        "key_path": Path(key_path),
        "key_page": key_page,
        "source_question_id": source_question,
        "key_question_id": key_question,
    }


def checked_day(import_root: Path, day: date, model: str, base: str, workflow_root: Path | None = None) -> dict:
    day_root=workflow_location(workflow_root) / "Today’s Work" / day.isoformat()
    original_path=day_root / "Homework Packet.pdf"
    completed_path=day_root / "Done" / "Homework Packet.pdf"
    if not original_path.exists():
        raise FileNotFoundError(f"Missing packet: {original_path}")
    if not completed_path.exists():
        raise FileNotFoundError(f"Place the annotated packet in: {completed_path}")
    ready,reason=model_available(base,model)
    if not ready:
        raise RuntimeError(reason)
    plan=json.loads(original_path.with_suffix(".json").read_text())
    key_config=day_root / "answer_keys.json"
    # A key must identify the exact source and key pages. Never infer offsets.
    answer_keys=json.loads(key_config.read_text()) if key_config.exists() else {}
    results=[]
    with pymupdf.open(original_path) as source, pymupdf.open(completed_path) as work:
        if source.page_count!=work.page_count:
            raise ValueError("Completed packet has a different page count; alignment cannot be trusted")
        for i in range(source.page_count):
            if not page_changed(source[i],work[i]):
                results.append({"page":i+1,"assessment":"blank","feedback":"No visible change on this page."})
                continue
            mapping=next((x for x in plan["sources"] if x["pages"][0]<=i+1<=x["pages"][1]),None)
            # `pages[0]` is the one-based packet page where this source begins.
            if mapping:
                packet_offset = i + 1 - mapping["pages"][0]
                exact_pages = mapping.get("source_pages")
                source_page = (exact_pages[packet_offset]
                               if isinstance(exact_pages, list) and 0 <= packet_offset < len(exact_pages)
                               else i + 2 - mapping["pages"][0])
            else:
                source_page = None
            key_reference = (explicit_key_reference(answer_keys, mapping["id"], source_page)
                             if mapping and source_page is not None else None)
            original_img=page_png(source[i]); work_img=page_png(work[i])
            if not key_reference:
                try:
                    observed=ollama_page(base,model,original_img,work_img,None)
                    results.append({
                        "page": i + 1,
                        "assessment": "uncertain",
                        "transcription": observed.get("transcription", ""),
                        "feedback": observed.get("feedback", ""),
                        "evidence": observed.get("evidence", ""),
                        "handwriting_legible": bool(observed.get("handwriting_legible")),
                        "key": None,
                        "note": "No explicit source-page to exact key-page mapping; handwriting observed but not graded.",
                    })
                except (OSError,ValueError,KeyError,TimeoutError) as exc:
                    results.append({"page":i+1,"assessment":"uncertain",
                                    "feedback":f"Keyless local observation failed: {type(exc).__name__}: {exc}",
                                    "note":"No explicit key mapping; correctness was not assessed."})
                continue
            key_path=key_reference["key_path"]
            key_image=None
            if key_path and key_path.is_file():
                with pymupdf.open(key_path) as key_doc:
                    key_index=key_reference["key_page"] - 1
                    if key_index<key_doc.page_count:
                        key_image=page_png(key_doc[key_index])
            try:
                first=ollama_page(base,model,original_img,work_img,key_image)
                second=ollama_page(base,model,original_img,work_img,key_image)
                verdict=first.get("assessment","uncertain")
                if (not key_image or not first.get("handwriting_legible") or
                        not first.get("answer_present") or not first.get("evidence") or
                        (first != second and first.get("assessment") != second.get("assessment"))):
                    verdict="uncertain"
                if verdict not in ("correct","incorrect","partial","uncertain"):
                    verdict="uncertain"
                results.append({"page":i+1,"assessment":verdict,"transcription":first.get("transcription",""),
                                "feedback":first.get("feedback",""),"evidence":first.get("evidence",""),
                                "key":str(key_path) if key_image else None,"key_page":key_reference["key_page"],
                                "second_pass_agreed":first.get("assessment")==second.get("assessment")})
            except (OSError,ValueError,KeyError,TimeoutError) as exc:
                results.append({"page":i+1,"assessment":"uncertain","feedback":f"Local checking failed: {type(exc).__name__}: {exc}"})
    report={"day":day.isoformat(),"model":model,"input":str(completed_path),"source_sha256":hashlib.sha256(original_path.read_bytes()).hexdigest(),
            "completed_sha256":hashlib.sha256(completed_path.read_bytes()).hexdigest(),"results":results,
            "note":"A model's feedback is provisional. Only pages with an explicit source-page-to-key-page mapping, a readable key, and agreeing passes receive a correctness label."}
    report_path=workflow_location(workflow_root) / "Report Card" / "Daily" / f"{day.isoformat()}.json"
    save_atomic(report_path,json.dumps(report,indent=2,ensure_ascii=False).encode())
    render_report_pdf(report,report_path.with_suffix(".pdf"),f"Daily feedback | {day.isoformat()}")
    return report


def render_report_pdf(report: dict, output: Path, title: str) -> None:
    doc=pymupdf.open(); page=doc.new_page(); y=55
    page.insert_text((48,y),title,fontsize=17); y+=35
    lines=[]
    if "results" in report:
        for result in report["results"]:
            lines.extend([f"Page {result['page']} | Q{result.get('number', '?')} | {result['assessment']}",result.get("feedback","")])
    else:
        lines=report["lines"]
    for line in lines:
        for part in [line[i:i+100] for i in range(0,len(line),100)] or [""]:
            if y>790:
                page=doc.new_page(); y=50
            page.insert_text((48,y),part,fontsize=10); y+=15
        y+=7
    save_atomic(output,doc.tobytes(garbage=3,deflate=True)); doc.close()


def sunday_report(import_root: Path, sunday: date, workflow_root: Path | None = None) -> dict:
    if sunday.weekday()!=6:
        raise ValueError("Weekly report date must be Sunday")
    root=workflow_location(workflow_root) / "Report Card"
    days=[sunday-timedelta(days=n) for n in range(6,-1,-1)]
    daily=[]
    for day in days:
        path=root / "Daily" / f"{day.isoformat()}.json"
        if path.exists():
            daily.append(json.loads(path.read_text()))
    counts={s:sum(r.get("assessment")==s for d in daily for r in d["results"]) for s in ("correct","incorrect","partial","uncertain","blank")}
    lines=[f"Week {days[0]} to {sunday}",f"Days with completed work: {len(daily)}/7",
           "Verified model assessments require a linked key; review uncertain pages."]
    lines += [f"{name}: {value} pages" for name,value in counts.items()]
    lines += [f"{d.get('day', 'unknown')}: "+", ".join(f"p{r.get('page', '?')} {r.get('assessment', 'uncertain')}" for r in d.get("results", []) if r.get("assessment")!="blank") for d in daily]
    result={"week_end":sunday.isoformat(),"days_with_reports":len(daily),"counts":counts,"lines":lines}
    target=root / "Weekly" / f"{sunday.isoformat()}.json"
    save_atomic(target,json.dumps(result,indent=2).encode())
    render_report_pdf(result,target.with_suffix(".pdf"),f"JEE weekly report | {sunday.isoformat()}")
    return result


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command",choices=["plan","check","weekly","model-status","vision-self-test"])
    p.add_argument("--date",type=date.fromisoformat,default=datetime.now(IST).date())
    p.add_argument("--import-root",type=Path,default=DEFAULT_ROOT)
    p.add_argument("--workflow-root",type=Path,default=WORKFLOW_ROOT)
    p.add_argument("--backlog-limit",type=int,default=1)
    p.add_argument("--model",default="gemma4:12b-mlx")
    p.add_argument("--ollama-url",default="http://127.0.0.1:11434")
    args=p.parse_args()
    if args.command=="plan":
        if args.backlog_limit<0 or args.backlog_limit>3:
            p.error("backlog limit must be between 0 and 3")
        print(json.dumps(make_day(args.import_root,args.date,args.backlog_limit,args.workflow_root),indent=2,ensure_ascii=False))
    elif args.command=="check":
        print(json.dumps(checked_day(args.import_root,args.date,args.model,args.ollama_url,args.workflow_root),indent=2,ensure_ascii=False))
    elif args.command=="weekly":
        print(json.dumps(sunday_report(args.import_root,args.date,args.workflow_root),indent=2))
    elif args.command=="model-status":
        ok,reason=model_available(args.ollama_url,args.model)
        print(json.dumps({"ready":ok,"reason":reason}))
    else:
        ok,reason=vision_self_test(args.ollama_url,args.model)
        print(json.dumps({"ready":ok,"reason":reason}))


if __name__=="__main__":
    main()
