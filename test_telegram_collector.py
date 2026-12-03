import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from telegram_collector import (
    CollectorBusy, categorize, checkpoint, collector_lock, configured_chats, database, date_bucket, record, safe_name,
    status_summary, text_homework_path, write_text_homework,
)


class CollectorTests(unittest.TestCase):
    def test_cutoff_is_india_local_time(self):
        self.assertEqual(date_bucket(datetime(2026, 12, 3, 18, 29, tzinfo=timezone.utc)), "Backlog")
        self.assertEqual(date_bucket(datetime(2026, 12, 3, 18, 30, tzinfo=timezone.utc)), "Current")

    def test_solutions_are_kept_separate(self):
        self.assertEqual(categorize("Physics DPP Answer Key.pdf"), ("Physics", "Solutions and Keys"))
        self.assertEqual(categorize("Physics DPP 5.pdf"), ("Physics", "Homework and DPP"))

    def test_uncertain_files_are_retained_for_review(self):
        self.assertEqual(categorize("scan_004.pdf"), ("Unsorted", "Review"))
        self.assertEqual(safe_name("../one/two.pdf"), "two.pdf")

    def test_checkpoint_survives_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.sqlite3"
            db = database(path)
            msg = SimpleNamespace(id=31, date=datetime.now(timezone.utc), message="Homework today")
            record(db, 12, msg, "active", "text")
            db.close()
            reopened = database(path)
            self.assertEqual(checkpoint(reopened, 12), 31)
            reopened.close()

    def test_text_homework_has_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            message = SimpleNamespace(
                id=44,
                date=datetime(2026, 12, 3, 12, tzinfo=timezone.utc),
                message="Complete DPP 4 before tomorrow.",
            )
            path = text_homework_path(Path(directory), message, "active", "Physics")
            write_text_homework(path, message, "active")
            self.assertIn("Telegram message ID: `44`", path.read_text(encoding="utf-8"))
            self.assertIn("Backlog/Physics/Homework and DPP", str(path))

    def test_status_summary_includes_failed_records(self):
        with tempfile.TemporaryDirectory() as directory:
            db = database(Path(directory) / "state.sqlite3")
            message = SimpleNamespace(id=9, date=datetime.now(timezone.utc), message="")
            record(db, 2, message, "active", "protected")
            self.assertEqual(status_summary(db), {"protected": 1})
            db.close()

    def test_expanded_collector_chat_config_is_preferred(self):
        config = {
            "groups": {"old": {"id": 1}},
            "import_chats": {"active": {"id": 2}, "active_chat": {"id": 3}},
        }
        self.assertEqual(set(configured_chats(config)), {"active", "active_chat"})

    def test_collector_chat_config_rejects_duplicate_ids(self):
        with self.assertRaises(SystemExit):
            configured_chats({"import_chats": {"a": {"id": 1}, "b": {"id": 1}}})

    def test_collector_lock_rejects_an_overlapping_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with collector_lock(root):
                with self.assertRaises(CollectorBusy):
                    with collector_lock(root):
                        pass


if __name__ == "__main__":
    unittest.main()
