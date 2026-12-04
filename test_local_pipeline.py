import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pymupdf

from local_pipeline import OllamaRoles, build_daily_packet, digest, select_work
from study_workflow import Item, IST


class FakeRoles:
    def __init__(self):
        self.calls = []

    def ask(self, role, prompt, schema, images=None):
        self.calls.append(role)
        if role == "planner":
            # Deliberately omit a fresh item; deterministic validation restores it.
            return {"order": ["1:2"], "backlog_id": "1:1", "reason": "Light workload"}
        if role == "linker":
            task = json.loads(prompt.split("\n")[-1])["task"]
            return {"subject": "Mathematics", "source_ids": [task["id"], "invented:99"],
                    "chapter": "", "exercise": "", "question_numbers": [], "reason": "Own DPP"}
        raise AssertionError("No textbook vision needed for direct PDFs")


class LocalPipelineTests(unittest.TestCase):
    def test_light_day_keeps_one_backlog_when_planner_omits_it(self):
        backlog = Item(1, 9, datetime(2026, 12, 3, 18, tzinfo=IST),
                       "Maths homework", "", None, "text_homework")

        class EmptyPlanner:
            def ask(self, *_):
                return {"order": [], "backlog_id": "", "reason": "none"}

        tasks, note = select_work([backlog], date(2026, 12, 4), set(), EmptyPlanner())
        self.assertEqual([x.key for x in tasks], [backlog.key])
        self.assertEqual(note["backlog_id"], backlog.key)

    def test_local_endpoint_only(self):
        with self.assertRaises(ValueError):
            OllamaRoles(base="https://example.com")
        with self.assertRaises(ValueError):
            OllamaRoles(base="http://example.com:11434")

    def test_all_fresh_and_one_backlog_one_packet_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "BT Telegram Import"; root.mkdir()
            db = sqlite3.connect(root / "manifest.sqlite3")
            db.execute("""CREATE TABLE messages(
                chat_id INTEGER, message_id INTEGER, chat_role TEXT, sent_at TEXT,
                text TEXT, source_name TEXT, destination TEXT, status TEXT)""")
            for number, sent in ((1, "2026-12-03T10:00:00+05:30"),
                                 (2, "2026-12-04T10:00:00+05:30"),
                                 (3, "2026-12-04T11:00:00+05:30")):
                path = root / f"Maths DPP {number}.pdf"
                doc = pymupdf.open(); doc.new_page().insert_text((50, 60), f"Question {number}")
                path.write_bytes(doc.tobytes()); doc.close()
                db.execute("INSERT INTO messages VALUES (1,?,'active',?,'Maths homework',?,?, 'downloaded')",
                           (number, sent, path.name, str(path)))
            db.commit(); db.close()
            roles = FakeRoles()
            workflow = Path(tmp) / "iCloud"
            result = build_daily_packet(root, date(2026, 12, 5), workflow,
                                        Path(tmp) / "missing-index.sqlite", roles)
            self.assertEqual(result["state"], "created")
            sidecar = json.loads(Path(result["sidecar"]).read_text())
            self.assertEqual({x["id"] for x in sidecar["tasks"]}, {"1:1", "1:2", "1:3"})
            self.assertEqual(sidecar["questions"], [])
            self.assertEqual(len(sidecar["sources"]), 3)
            self.assertTrue(sidecar["warnings"])
            self.assertEqual(roles.calls, ["planner", "linker", "linker", "linker"])
            with pymupdf.open(result["packet"]) as packet:
                self.assertEqual(packet.page_count, 4)
            baseline = Path(sidecar["baseline_path"])
            self.assertEqual(baseline.read_bytes(), Path(result["packet"]).read_bytes())
            before = Path(result["packet"]).read_bytes()
            self.assertEqual(build_daily_packet(root, date(2026, 12, 5), workflow,
                                                Path(tmp) / "missing-index.sqlite", roles)["state"], "existing")
            self.assertEqual(Path(result["packet"]).read_bytes(), before)
            Path(result["packet"]).unlink()  # Simulate crash after sidecar, before PDF publish.
            recovered = build_daily_packet(root, date(2026, 12, 5), workflow,
                                           Path(tmp) / "missing-index.sqlite", roles)
            self.assertEqual(recovered["state"], "recovered")
            self.assertEqual(Path(result["packet"]).read_bytes(), before)

    def test_verified_textbook_question_is_cropped_and_mapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "BT Telegram Import"; root.mkdir()
            module = Path(tmp) / "module.pdf"
            doc = pymupdf.open(); page = doc.new_page()
            page.insert_text((55, 100), "Question 7: Find x")
            page.insert_text((55, 700), "Unassigned solution text")
            module.write_bytes(doc.tobytes()); doc.close()
            db = sqlite3.connect(root / "manifest.sqlite3")
            db.execute("""CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,chat_role TEXT,
                sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)""")
            db.execute("INSERT INTO messages VALUES (1,7,'active','2026-12-04T14:00:00+05:30',?,NULL,NULL,'text_homework')",
                       ("Maths module chapter quadratic exercise 1 question 7",))
            db.commit(); db.close()

            class VerifiedRoles:
                def ask(self, role, prompt, schema, images=None):
                    if role == "planner":
                        return {"order": ["1:7"], "backlog_id": "", "reason": "Required"}
                    if role == "linker":
                        return {"subject": "Mathematics", "source_ids": [],
                                "chapter": "quadratic", "exercise": "1",
                                "question_numbers": [7], "reason": "Module exercise 1"}
                    self_images = images or []
                    if role == "locator" and self_images:
                        return {"matched": True, "visible_question_numbers": [7],
                                "question_boxes": [{"number": 7, "bbox": [.04, .07, .8, .2]}],
                                "evidence": "Question 7 is visible near the top", "confidence": .93}
                    raise AssertionError(role)

            index = Path(tmp) / "index.sqlite"; index.touch()
            candidate = {"source_path": str(module), "source_sha256": digest(module),
                         "pdf_page_index": 0, "snippet": "Question 7"}
            with patch("local_pipeline.lookup", return_value=[candidate]):
                result = build_daily_packet(root, date(2026, 12, 5), Path(tmp) / "cloud",
                                            index, VerifiedRoles())
            sidecar = json.loads(Path(result["sidecar"]).read_text())
            self.assertEqual(result["state"], "created")
            self.assertEqual(sidecar["questions"][0]["packet_page"], 2)
            self.assertEqual(sidecar["questions"][0]["bbox_units"], "normalized")
            self.assertEqual(sidecar["questions"][0]["source_bbox"], [.04, .07, .8, .2])
            with pymupdf.open(result["packet"]) as packet:
                self.assertEqual(packet.page_count, 2)
                self.assertIn("Question 7", packet[1].get_text())
                self.assertNotIn("Unassigned solution text", packet[1].get_text())

    def test_partial_telegram_sheet_only_includes_verified_question_crop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "BT Telegram Import"; root.mkdir()
            sheet = root / "Maths DPP.pdf"
            pdf = pymupdf.open(); page = pdf.new_page()
            page.insert_text((50, 90), "Question 7: Find x")
            page.insert_text((50, 700), "Question 8: Not assigned")
            sheet.write_bytes(pdf.tobytes()); pdf.close()
            db = sqlite3.connect(root / "manifest.sqlite3")
            db.execute("""CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,chat_role TEXT,
                sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)""")
            db.execute("INSERT INTO messages VALUES (1,7,'active','2026-12-04T14:00:00+05:30',?,?,?, 'downloaded')",
                       ("Maths homework question 7", sheet.name, str(sheet)))
            db.commit(); db.close()

            class PartialRoles:
                def ask(self, role, prompt, schema, images=None):
                    if role == "planner":
                        return {"order": ["1:7"], "backlog_id": "", "reason": "Required"}
                    if role == "linker":
                        return {"subject": "Mathematics", "source_ids": ["1:7"],
                                "chapter": "", "exercise": "1", "question_numbers": [7],
                                "reason": "Own question sheet"}
                    return {"matched": True, "visible_question_numbers": [7],
                            "question_boxes": [{"number": 7, "bbox": [.04, .07, .8, .2]}],
                            "evidence": "Question 7 is at top", "confidence": .94}

            result = build_daily_packet(root, date(2026, 12, 5), Path(tmp) / "cloud",
                                        Path(tmp) / "missing-index.sqlite", PartialRoles())
            manifest = json.loads(Path(result["sidecar"]).read_text())
            self.assertEqual(manifest["warnings"], [])
            self.assertEqual(len(manifest["questions"]), 1)
            with pymupdf.open(result["packet"]) as packet:
                self.assertEqual(packet.page_count, 2)
                self.assertIn("Question 7", packet[1].get_text())
                self.assertNotIn("Question 8", packet[1].get_text())


if __name__ == "__main__":
    unittest.main()
