"""Resumable, read-only BT Telegram material collector.

Run from the authenticated JEEPrepAgent repository. This never changes the
existing JEE Prep archive outside its own "BT Telegram Import" directory.
"""

import argparse
import asyncio
import fcntl
import hashlib
import json
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram_access import SESSION_PATH, load_config, normalized

DEFAULT_ROOT = Path.home() / "Study" / "JEE Prep" / "BT Telegram Import"
CUTOFF = datetime(2026, 12, 4, tzinfo=ZoneInfo("Asia/Kolkata"))


class CollectorBusy(RuntimeError):
    """Another collector owns either the import or the Telegram session."""

SUBJECTS = {
    "Physics": re.compile(r"\b(physics|phy|mechanics|kinematics|electrostatics|optics|thermodynamics|gravitation|current electricity)\b", re.I),
    "Chemistry": re.compile(r"\b(chemistry|chem|organic|inorganic|physical chemistry|mole concept|equilibrium|isomerism|hydrocarbon)\b", re.I),
    "Mathematics": re.compile(r"\b(maths?|mathematics|algebra|calculus|trigonometry|coordinate geometry|quadratic|integration|differentiation)\b", re.I),
}
KINDS = {
    "Solutions and Keys": re.compile(r"\b(solutions?|answer\s*keys?|ans\s*key|soln|solns)\b", re.I),
    "Homework and DPP": re.compile(r"\b(home\s*work|hw|assignments?|dpps?|practice\s*(?:sheet|set|questions?)|exercise|sheet|race)\b", re.I),
    "Lecture Notes": re.compile(r"\b(lecture|class\s*notes?|handouts?|notes?|theory|formula\s*sheet|revision\s*notes?)\b", re.I),
    "Tests and PYQs": re.compile(r"\b(mock|test|quiz|pyqs?|previous\s*year|paper)\b", re.I),
}
ADMIN = re.compile(r"\b(timetable|holiday|fee\s*payment|attendance|venue|room\s*change|promotion|advertis(?:e|ing)|admission\s*open)\b", re.I)
ALLOWED_SUFFIXES = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".docx"}


def categorize(title: str, caption: str = "", extracted: str = ""):
    metadata = " ".join((title or "", caption or ""))
    text = " ".join((metadata, extracted[:8000] or ""))
    subject_hits = [name for name, pattern in SUBJECTS.items() if pattern.search(text)]
    subject = subject_hits[0] if len(subject_hits) == 1 else "Unsorted"
    # Worked examples may say "solution" inside lecture notes; prefer the
    # sender's filename/caption when distinguishing answers from questions.
    kind = next((name for name, pattern in KINDS.items() if pattern.search(metadata)), None)
    if kind is None:
        kind = next((name for name, pattern in KINDS.items() if pattern.search(extracted[:8000])), None)
    if kind is None:
        kind = "Review"
    # Never discard an academic file just because a caption also has a notice.
    if kind == "Review" and ADMIN.search(text) and not subject_hits:
        kind = "Administrative Review"
    return subject, kind


def safe_name(name: str):
    name = Path(name or "attachment").name
    name = re.sub(r"[\\/\x00-\x1f:]+", "_", name).strip(" .")
    return name[:180] or "attachment"


def date_bucket(utc_date):
    return "Backlog" if utc_date.astimezone(CUTOFF.tzinfo) < CUTOFF else "Current"


def database(path):
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS messages (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            chat_role TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            text TEXT NOT NULL,
            status TEXT NOT NULL,
            source_name TEXT,
            destination TEXT,
            sha256 TEXT,
            error TEXT,
            PRIMARY KEY (chat_id, message_id)
        );
        CREATE TABLE IF NOT EXISTS checkpoints (
            chat_id INTEGER PRIMARY KEY,
            last_message_id INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS message_status ON messages(status);
        CREATE INDEX IF NOT EXISTS file_hash ON messages(sha256);
    """)
    return db


def checkpoint(db, chat_id):
    row = db.execute("SELECT last_message_id FROM checkpoints WHERE chat_id=?", (chat_id,)).fetchone()
    return row[0] if row else 0


def record(db, chat_id, message, role, status, source_name=None, destination=None, sha256=None, error=None):
    db.execute(
        """INSERT OR REPLACE INTO messages
           (chat_id,message_id,chat_role,sent_at,text,status,source_name,destination,sha256,error)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (chat_id, message.id, role, message.date.isoformat(), message.message or "",
         status, source_name, destination, sha256, error),
    )
    db.execute(
        """INSERT INTO checkpoints(chat_id,last_message_id) VALUES (?,?)
           ON CONFLICT(chat_id) DO UPDATE SET last_message_id=max(last_message_id,excluded.last_message_id)""",
        (chat_id, message.id),
    )
    db.commit()


def pdf_sample(path):
    if path.suffix.lower() != ".pdf":
        return ""
    try:
        import pymupdf
        with pymupdf.open(path) as document:
            return "\n".join(document[index].get_text() for index in range(min(3, len(document))))[:8000]
    except Exception:
        # Scanned PDFs and malformed documents stay in Review when uncertain.
        return ""


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def original_name(message):
    if message.file and message.file.name:
        return message.file.name
    extension = message.file.ext if message.file and message.file.ext else ""
    return f"telegram-{message.id}{extension}"


def text_homework_path(root, message, role, subject):
    bucket = date_bucket(message.date)
    directory = root / bucket / subject / "Homework and DPP"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{role}-{message.id}-homework.md"


def write_text_homework(path, message, role):
    """Keep text-only assignments visible alongside downloaded material."""
    path.write_text(
        "\n".join((
            f"# Telegram homework ({role})",
            "",
            f"- Source chat role: `{role}`",
            f"- Telegram message ID: `{message.id}`",
            f"- Sent at: `{message.date.isoformat()}`",
            "",
            message.message or "",
            "",
        )),
        encoding="utf-8",
    )


def status_summary(db):
    return dict(db.execute(
        "SELECT status, COUNT(*) FROM messages GROUP BY status ORDER BY status"
    ).fetchall())


class collector_lock:
    """Non-blocking process lock held for an entire import pass."""

    def __init__(self, root: Path):
        self.path = root / ".collector.lock"
        self.handle = None

    def __enter__(self):
        self.handle = self.path.open("a+")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self.handle.close()
            raise CollectorBusy("another collector already owns the import lock") from exc
        return self

    def __exit__(self, exc_type, exc, traceback):
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        self.handle.close()


def configured_chats(config):
    """Prefer the collector's expanded stable-ID list over interactive bindings."""
    chats = config.get("import_chats") or config.get("groups", {})
    if not chats:
        raise SystemExit("Bind at least one Telegram chat before collecting.")
    ids = [entry.get("id") for entry in chats.values()]
    if any(not isinstance(chat_id, int) for chat_id in ids) or len(ids) != len(set(ids)):
        raise SystemExit("Collector chat IDs must be present and distinct.")
    return chats


def is_pdf(message):
    if not message.file:
        return False
    name = message.file.name or ""
    extension = message.file.ext or ""
    return name.lower().endswith(".pdf") or extension.lower() == ".pdf"


async def discover(args):
    """Report every accessible C28 BT chat before changing any local bindings."""
    from telethon import TelegramClient

    config = load_config()
    client = TelegramClient(str(SESSION_PATH), config["api_id"], config["api_hash"],
                            timeout=15, request_retries=1, connection_retries=1,
                            retry_delay=1, auto_reconnect=False)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise SystemExit("Telegram session expired. Run telegram_access.py auth again.")
    try:
        candidates = []
        async for dialog in client.iter_dialogs():
            if not (dialog.is_group or dialog.is_channel):
                continue
            if "c28 aundh afternoon wizards" not in normalized(dialog.name):
                continue
            total = pdfs = 0
            oldest = latest = None
            async for message in client.iter_messages(dialog.entity, reverse=True):
                total += 1
                pdfs += int(is_pdf(message))
                oldest = oldest or message.date
                latest = message.date
            candidates.append({
                "id": dialog.id,
                "title": dialog.name,
                "kind": "channel" if dialog.is_channel else "group",
                "accessible_messages": total,
                "pdfs": pdfs,
                "oldest": oldest.isoformat() if oldest else None,
                "latest": latest.isoformat() if latest else None,
            })
        bindings = []
        for role, entry in config.get("groups", {}).items():
            entity = await client.get_entity(entry["id"])
            bindings.append({
                "role": role,
                "id": entry["id"],
                "title_at_binding": entry.get("title_at_binding"),
                "current_title": getattr(entity, "title", None),
            })
        return {"candidates": candidates, "current_bindings": bindings}
    finally:
        await client.disconnect()


async def collect(args):
    root = args.output.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        with collector_lock(root):
            return await _collect(args)
    except CollectorBusy as exc:
        return {"status": "busy", "reason": str(exc)}
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower():
            return {"status": "busy", "reason": "Telegram session database is locked by another collector"}
        raise


async def _collect(args):
    try:
        from telethon import TelegramClient, errors
    except ImportError as exc:
        raise SystemExit("Install requirements in the repository virtual environment first.") from exc

    config = load_config()
    groups = configured_chats(config)
    root = args.output.expanduser().resolve()
    db = database(root / "manifest.sqlite3")
    # Fail fast during network outages. The import is checkpointed message by
    # message, so a later scheduled pass can safely resume from the last item.
    client = TelegramClient(str(SESSION_PATH), config["api_id"], config["api_hash"],
                            timeout=15, request_retries=1, connection_retries=1,
                            retry_delay=1, auto_reconnect=False,
                            flood_sleep_threshold=0)
    try:
        await client.connect()
    except sqlite3.OperationalError:
        db.close()
        raise
    if not await client.is_user_authorized():
        await client.disconnect()
        raise SystemExit("Telegram session expired. Run telegram_access.py auth again.")
    counts = {}
    try:
        for role, entry in groups.items():
            chat_id = entry["id"]
            entity = await client.get_entity(chat_id)
            last = checkpoint(db, chat_id)
            processed = 0
            counts[role] = {
                "downloaded": 0, "duplicate": 0, "text": 0,
                "text_homework": 0, "skipped": 0, "protected": 0,
            }
            async for message in client.iter_messages(entity, min_id=last, reverse=True):
                if args.limit and processed >= args.limit:
                    break
                processed += 1
                if processed % 100 == 0:
                    print(f"{role}: {processed} messages checked; checkpoint {checkpoint(db, chat_id)}", flush=True)
                name = safe_name(original_name(message)) if message.media else None
                caption = message.message or ""
                if not message.media:
                    subject, kind = categorize("", caption)
                    if kind == "Homework and DPP":
                        destination = text_homework_path(root, message, role, subject)
                        write_text_homework(destination, message, role)
                        record(
                            db, chat_id, message, role, "text_homework",
                            destination=str(destination),
                        )
                        counts[role]["text_homework"] += 1
                    else:
                        record(db, chat_id, message, role, "text")
                    counts[role]["text"] += 1
                    continue
                if not message.file or Path(name).suffix.lower() not in ALLOWED_SUFFIXES:
                    record(db, chat_id, message, role, "skipped_nonstudy_media", name)
                    counts[role]["skipped"] += 1
                    continue
                if getattr(message, "noforwards", False):
                    record(db, chat_id, message, role, "protected", name)
                    counts[role]["protected"] += 1
                    continue
                try:
                    # Keep incomplete downloads outside the final categorized folders.
                    with tempfile.TemporaryDirectory(dir=root) as temporary:
                        temporary_path = Path(temporary) / name
                        downloaded = await message.download_media(file=str(temporary_path))
                        if not downloaded:
                            raise RuntimeError("Telegram did not return a downloaded file")
                        temporary_path = Path(downloaded)
                        sha = digest(temporary_path)
                        existing = db.execute(
                            "SELECT destination FROM messages WHERE sha256=? AND destination IS NOT NULL LIMIT 1",
                            (sha,),
                        ).fetchone()
                        if existing and Path(existing[0]).exists():
                            record(db, chat_id, message, role, "duplicate", name, existing[0], sha)
                            counts[role]["duplicate"] += 1
                            continue
                        subject, kind = categorize(name, caption, pdf_sample(temporary_path))
                        bucket = date_bucket(message.date)
                        destination_dir = root / bucket / subject / kind
                        destination_dir.mkdir(parents=True, exist_ok=True)
                        destination = destination_dir / f"{role}-{message.id}-{name}"
                        temporary_path.replace(destination)
                        record(db, chat_id, message, role, "downloaded", name, str(destination), sha)
                        counts[role]["downloaded"] += 1
                except errors.FloodWaitError as exc:
                    print(f"Telegram asks to wait {exc.seconds}s; stopping safely. Rerun later.")
                    return counts
                except Exception as exc:
                    # Do not advance the checkpoint past a failed download.
                    db.execute(
                        """INSERT OR REPLACE INTO messages
                           (chat_id,message_id,chat_role,sent_at,text,status,source_name,error)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (chat_id, message.id, role, message.date.isoformat(), caption,
                         "failed", name, f"{type(exc).__name__}: {exc}"),
                    )
                    db.commit()
                    print(f"Stopped at {role} message {message.id}: {type(exc).__name__}: {exc}")
                    return counts
    finally:
        counts["records_by_status"] = status_summary(db)
        await client.disconnect()
        db.close()
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--limit", type=int, default=0, help="Messages per chat for a bounded first run; 0 means all.")
    parser.add_argument("--discover", action="store_true", help="Report accessible C28 BT dialogs without downloading.")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit must be nonnegative")
    operation = discover(args) if args.discover else collect(args)
    print(json.dumps(asyncio.run(operation), indent=2))


if __name__ == "__main__":
    main()
