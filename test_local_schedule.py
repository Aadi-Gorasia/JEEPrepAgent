import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pymupdf

from local_pipeline import assessment_review_tasks, select_work
from local_schedule import _events_from_text, index_timetables, planning_context
from study_workflow import Item, IST


def _manifest(root: Path, schedule_pdf: Path) -> None:
    db = sqlite3.connect(root / "manifest.sqlite3")
    db.execute("""CREATE TABLE messages (
        chat_id INTEGER, message_id INTEGER, chat_role TEXT, sent_at TEXT, text TEXT,
        status TEXT, source_name TEXT, destination TEXT, sha256 TEXT, error TEXT,
        PRIMARY KEY (chat_id,message_id))""")
    db.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?)", [
        (77, 10, "active", "2026-11-14T13:19:36+00:00",
         "Timetable from 16 November to 6 December. Please find attached.",
         "text", "", None, None, None),
        (77, 11, "active", "2026-11-14T13:19:42+00:00", "",
         "downloaded", schedule_pdf.name, str(schedule_pdf), "sha", None),
        (77, 12, "active", "2026-12-03T05:10:50+00:00",
         "Comp 2028 - Weekly Test-27\nTest shall be open from 7 am 4 Dec 2026 to 11:00 pm of 6 Dec 2026\n"
         "→ Physics : Fluids - viscosity\n→ Chemistry : Complete S Block\n→ Maths : Permutation and Combination",
         "skipped_nonstudy_media", "telegram-12", None, None, None),
    ])
    db.commit()
    db.close()


class TimetableIndexTests(unittest.TestCase):
    def test_btest_january_date_is_read_from_test_sentence_and_timetable_row(self):
        events = _events_from_text("3 January 2027\nBTest (03:00 - 06:00 pm)",
                                   batch_title="Personal timetable", sent_at=datetime(2026, 12, 5, tzinfo=IST))
        self.assertEqual((events[0]["kind"], events[0]["start"], events[0]["end"]),
                         ("test", "15:00", "18:00"))
        notice = Item(77, 124, datetime(2026, 12, 5, tzinfo=IST),
                      "The next BTest is scheduled for 3rd January 2027.", "notice", None,
                      "skipped_nonstudy_media")
        context = planning_context(Path("/missing"), date(2026, 12, 12), items=[notice])
        self.assertEqual(context["telegram_test_notices"][0]["deadline"], "2027-01-03")

    def test_indexes_batch_timetable_and_test_notice(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pdf_path = root / "C28_Aundh_Afternoon_Wizards_3_30_pm_to_7_pm.pdf"
            pdf = pymupdf.open()
            page = pdf.new_page()
            page.insert_text((40, 50), "Bakliwal Tutorials\nTime Table from 16 Nov 2026 to 06 Dec 2026\n"
                                       "C28 Aundh Afternoon Wizards (3:30 pm to 7 pm)\n"
                                       "Date\nDay\nLecture(s)\n5 December 2026\nSat\nP6\n"
                                       "6 December 2026\nSun\nB.TEST (3 pm - 6 pm)")
            pdf.save(pdf_path)
            pdf.close()
            _manifest(root, pdf_path)

            scan = index_timetables(root)
            context = planning_context(root, date(2026, 12, 5))

            self.assertEqual(scan["timetable_files_found"], 1)
            self.assertEqual(context["timetable_status"], "loaded")
            self.assertEqual(context["study_availability"]["daily_core"], [{"start": "03:00", "end": "06:00"}])
            self.assertEqual(context["study_availability"]["outside_windows"], "blocked")
            self.assertTrue(any(e["date"] == "2026-12-06" and e["kind"] == "test"
                                and e["start"] == "15:00" and e["end"] == "18:00"
                                for e in context["upcoming_timetable_events"]))
            self.assertEqual(context["telegram_test_notices"][0]["deadline"], "2026-12-06")
            self.assertEqual(len(assessment_review_tasks(
                __import__("study_workflow").items_from_manifest(root), date(2026, 12, 5))), 3)

    def test_imminent_test_suppresses_unrelated_backlog_slot(self):
        day = date(2026, 12, 5)
        notice = Item(77, 12, datetime(2026, 12, 3, tzinfo=IST),
                      "Weekly Test-27\nTest window to 11:00 pm of 6 Dec 2026\n"
                      "→ Physics : Fluids - viscosity\n→ Chemistry : Complete S Block\n"
                      "→ Maths : Permutation and Combination", "notice", None,
                      "skipped_nonstudy_media")
        backlog = Item(77, 9, datetime(2026, 12, 1, tzinfo=IST),
                       "", "DPP Nitrogen Oxygen.pdf", Path("/tmp/DPP Nitrogen Oxygen.pdf"), "downloaded")
        roles = Mock()
        roles.ask.return_value = {"order": [], "backlog_id": backlog.key, "reason": ""}

        selected, note = select_work([notice, backlog], day, set(), roles,
                                     schedule={"telegram_test_notices": [{"deadline": "2026-12-06"}]})

        self.assertTrue(note["backlog_suppressed_for_test"])
        self.assertIsNone(note["backlog_id"])
        self.assertFalse(any(item.key == backlog.key for item in selected))
        self.assertEqual(sum(item.status == "test_review" for item in selected), 3)

    def test_collector_indexes_timetables_after_each_nonbusy_sync(self):
        import collector_service
        def complete(coroutine):
            coroutine.close()
            return {"status": "ok"}
        with patch.object(collector_service.asyncio, "run", side_effect=complete), \
             patch.object(collector_service, "index_timetables", return_value={"latest_personal": "batch.pdf"}) as scan:
            result = collector_service.tick(Path("/tmp/import"))
        scan.assert_called_once_with(Path("/tmp/import"))
        self.assertEqual(result["timetable_scan"]["latest_personal"], "batch.pdf")


class StudyBudgetTests(unittest.TestCase):
    def test_approved_evening_and_class_block(self):
        from types import SimpleNamespace
        from local_schedule import budget_questions, validate_study_override

        schedule = {"approved_schedule": validate_study_override(
                        {"core_start": "03:00", "core_end": "03:09", "evening_start": "20:00"}),
                    "day": "2026-12-05",
                    "upcoming_timetable_events": [{"date": "2026-12-05", "kind": "class",
                                                    "start": "03:03", "end": "03:09"}]}
        assignment = {"task": SimpleNamespace(key="homework", status="text_homework"),
                      "sources": [{"question_boxes": [{}] * 4}]}
        result = budget_questions([assignment], schedule)
        self.assertEqual([slot["start"] for slot in result["slots"]],
                         ["03:00", "20:00", "20:03", "20:06"])
        self.assertEqual(result["assigned_minutes"], 12)
        self.assertEqual(result["overflow_minutes"], 0)
