"""Read-only source indexing for BT modules; every lookup remains a candidate.

The SQLite index contains extracted text and source hashes so a separate local
vision model can verify rendered question pages. Module originals stay in place.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

import pymupdf


MODULES = {
    "Mathematics": [f"CO24 MATH MODULE {n}.pdf" for n in range(1, 7)],
    "Chemistry": ["CHEMISTRY MODULE 1.pdf"] + [f"CHEMISTRY MODULE {n} (1).pdf" for n in range(2, 7)],
    "Physics": [f"Physics Module No.{n}.pdf" for n in (1, 2)]
               + [f"C27 Physics Module No. {n}.pdf" for n in range(3, 7)],
}

ALIASES = {
    "pnc": "permutations combinations", "p&c": "permutations combinations",
    "st line": "straight lines", "st lines": "straight lines",
    "trigo": "trigonometry", "seq series": "sequences series",
    "com": "centre mass", "iupac": "iupac nomenclature",
}
STOP = {"and", "the", "of", "in", "from", "chapter", "module", "questions", "question"}


def _terms(value: str) -> set[str]:
    value = value.lower().strip()
    for short, full in ALIASES.items():
        value = re.sub(r"\b" + re.escape(short) + r"\b", full, value)
    return {word for word in re.findall(r"[a-z]{3,}", value) if word not in STOP}


def _hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _schema(db: sqlite3.Connection) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS modules (
        path TEXT PRIMARY KEY, subject TEXT NOT NULL, name TEXT NOT NULL,
        size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, sha256 TEXT NOT NULL,
        page_count INTEGER NOT NULL, cover_text TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS pages (
        path TEXT NOT NULL REFERENCES modules(path) ON DELETE CASCADE,
        page_index INTEGER NOT NULL, text TEXT NOT NULL, has_images INTEGER NOT NULL,
        PRIMARY KEY(path, page_index)
    );
    CREATE INDEX IF NOT EXISTS modules_subject ON modules(subject);
    """)


def build_index(downloads_root: Path, index_path: Path, *, force: bool = False) -> dict:
    """Index only the 18 named modules, incrementally and without copying them."""
    downloads_root = Path(downloads_root).expanduser()
    index_path = Path(index_path).expanduser()
    index_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(index_path)
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        _schema(db)
        indexed, unchanged, missing, errors = [], [], [], []
        for subject, names in MODULES.items():
            for name in names:
                path = downloads_root / name
                if not path.is_file():
                    missing.append(name)
                    continue
                info = path.stat()
                prior = db.execute("SELECT size,mtime_ns FROM modules WHERE path=?", (str(path),)).fetchone()
                if not force and prior == (info.st_size, info.st_mtime_ns):
                    unchanged.append(name)
                    continue
                try:
                    digest = _hash(path)
                    with pymupdf.open(path) as source:
                        if not source.is_pdf or source.needs_pass:
                            raise ValueError("unreadable or encrypted PDF")
                        count = source.page_count
                        cover = " ".join(source[0].get_text().split())[:2500] if count else ""
                        page_rows = [(str(path), i, source[i].get_text(sort=True),
                                      int(bool(source[i].get_images()))) for i in range(count)]
                    with db:
                        db.execute("DELETE FROM pages WHERE path=?", (str(path),))
                        db.execute("INSERT INTO modules VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET subject=excluded.subject,name=excluded.name,size=excluded.size,mtime_ns=excluded.mtime_ns,sha256=excluded.sha256,page_count=excluded.page_count,cover_text=excluded.cover_text",
                                   (str(path), subject, name, info.st_size, info.st_mtime_ns, digest, count, cover))
                        db.executemany("INSERT INTO pages VALUES (?,?,?,?)", page_rows)
                    indexed.append(name)
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    errors.append({"name": name, "error": f"{type(exc).__name__}: {exc}"})
        return {"indexed": indexed, "unchanged": unchanged, "missing": missing,
                "errors": errors, "index_path": str(index_path)}
    finally:
        db.close()


def lookup(index_path: Path, subject: str, chapter: str, exercise: str | None = None,
           question_numbers: list[int] | None = None, limit: int = 12) -> list[dict]:
    """Rank likely pages; never claim a question or page is verified.

    Callers must render candidates and have the local vision model locate the
    assigned questions. Low OCR quality is exposed, not silently resolved.
    """
    if subject not in MODULES or not _terms(chapter) or not 1 <= limit <= 100:
        raise ValueError("Specify a known subject, chapter, and limit 1..100")
    query = _terms(chapter)
    exercise_terms = _terms(exercise or "")
    db = sqlite3.connect(f"file:{Path(index_path).expanduser()}?mode=ro", uri=True)
    try:
        rows = db.execute("""SELECT m.path,m.name,m.sha256,m.cover_text,p.page_index,p.text,p.has_images
                             FROM pages p JOIN modules m ON p.path=m.path WHERE m.subject=?""",
                          (subject,)).fetchall()
    finally:
        db.close()
    # A scanned two-page spread may OCR its chapter title only on alternating
    # pages. Nearby pages are retrieval candidates, never a chapter assertion.
    anchors: dict[str, list[int]] = {}
    for path, _name, _digest, _cover, number, text, _images in rows:
        if number > 5 and query <= _terms(" ".join(text.split())[:150]):
            anchors.setdefault(path, []).append(number)
    results = []
    for path, name, digest, cover, number, text, images in rows:
        cover_terms = _terms(cover)
        header = " ".join(text.split())[:500]
        header_terms, body_terms = _terms(header), _terms(text)
        matched = query & body_terms
        distance = min((abs(number - anchor) for anchor in anchors.get(path, [])), default=9999)
        if len(matched) < max(1, (len(query) + 1) // 2) and distance > 10:
            continue
        chapter_score = 4 * len(query & header_terms) + len(matched)
        cover_score = len(query & cover_terms)
        exercise_matches = exercise_terms & _terms(header)
        exercise_score = 3 * len(exercise_matches)
        digits = re.findall(r"\d+", exercise or "")
        if digits and re.search(r"\bexercis\w*\b", header, re.I) and any(
                re.search(r"(?<!\d)" + digit + r"(?!\d)", header) for digit in digits):
            exercise_score += 6
        # Printed question numbers are OCR hints only; they are not proof of
        # the corresponding question or of a safe extraction boundary.
        hints = [n for n in (question_numbers or []) if re.search(r"(?<!\d)" + str(n) + r"\s*[.)]", text)]
        score = chapter_score + cover_score + exercise_score + min(len(hints), 4)
        if distance <= 10:
            score += max(0, 6 - distance)
        if number < 5 or re.search(r"\bcontents\b", header, re.I):
            score -= 20
        if re.search(r"\banswer\s+key\b", header, re.I):
            score -= 10
        results.append({"subject": subject, "module": name, "source_path": path,
                        "source_sha256": digest, "pdf_page_index": number,
                        "pdf_page_number": number + 1, "score": score,
                        "chapter_terms_found": sorted(matched),
                        "exercise_terms_found": sorted(exercise_matches),
                        "question_number_hints": hints,
                        "chapter_anchor_distance": distance if distance <= 10 else None,
                        "ocr_text_present": bool(text.strip()), "has_images": bool(images),
                        "snippet": header[:320], "status": "candidate_unverified"})
    results.sort(key=lambda row: (-row["score"], row["module"], row["pdf_page_index"]))
    return results[:limit]
