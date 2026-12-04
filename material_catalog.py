"""Index the student's local BT modules without copying them or their answers."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pymupdf

IST = ZoneInfo("Asia/Kolkata")
DOWNLOADS = Path.home() / "Study" / "JEE Prep" / "Modules"
CATALOG = Path.home() / "Library" / "Application Support" / "JEEStudyAgent" / "material_catalog.json"
SUBJECT = {"physics": "Physics", "chemistry": "Chemistry", "math": "Mathematics", "maths": "Mathematics"}
KEY_WORDS = re.compile(r"\b(answer|solution|soln|key|hint)\b", re.I)


def subject_for(name: str) -> str | None:
    text = name.lower()
    return next((subject for word, subject in SUBJECT.items() if word in text), None)


def chapter_lines(text: str) -> list[str]:
    lines = []
    for line in text.splitlines():
        line = re.sub(r"\s+", " ", line).strip(" .:-")
        if 3 <= len(line) <= 80 and not re.search(r"bakliwal|module|results|tutorial", line, re.I):
            if re.search(r"[A-Za-z]", line) and line not in lines:
                lines.append(line)
    return lines[:16]


def index_modules(downloads: Path = DOWNLOADS) -> dict:
    """Read cover pages only; no source materials are moved or modified."""
    modules = []
    for path in sorted(downloads.rglob("*.pdf")):
        if "module" not in path.name.lower() or KEY_WORDS.search(path.name):
            continue
        subject = subject_for(path.name)
        if not subject:
            continue
        try:
            with pymupdf.open(path) as document:
                pages = document.page_count
                cover = "\n".join(page.get_text() for page in document[:2])
        except (OSError, RuntimeError, ValueError, pymupdf.FileDataError):
            continue
        modules.append({"subject": subject, "path": str(path), "name": path.name,
                        "pages": pages, "chapters": chapter_lines(cover)})
    result = {"generated_at": datetime.now(IST).isoformat(), "root": str(downloads), "modules": modules}
    # The catalog is a disposable cache. A restricted/test environment must not
    # make the primary packet scheduler fail merely because this private cache
    # cannot be refreshed.
    try:
        CATALOG.parent.mkdir(parents=True, exist_ok=True)
        temporary = CATALOG.with_suffix(".tmp")
        temporary.write_text(json.dumps(result, indent=2, ensure_ascii=False))
        temporary.replace(CATALOG)
    except OSError as exc:
        result["catalog_cache_error"] = f"{type(exc).__name__}: {exc}"
    return result


def load_catalog() -> dict:
    return json.loads(CATALOG.read_text()) if CATALOG.is_file() else {"modules": [], "generated_at": None}


if __name__ == "__main__":
    print(json.dumps(index_modules(), indent=2, ensure_ascii=False))
