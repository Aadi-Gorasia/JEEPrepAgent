import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pymupdf

from agent_service import tick
from study_workflow import Item, checked_day, explicit_key_reference, make_day, related_pdfs, resolved_tasks, sunday_report


class WorkflowTests(unittest.TestCase):
    def test_nearby_topic_pdf_only_and_preserves_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"Fluids DPP.pdf"; p.write_bytes(b"dummy")
            other=Path(tmp)/"IUPAC DPP.pdf"; other.write_bytes(b"dummy")
            at=datetime.fromisoformat("2026-12-02T16:00:00+05:30")
            hw=Item(1,1,at,"Physics homework Fluids DPP exercise 1", "",None,"text_homework")
            candidate=Item(1,2,at,"","Fluids DPP.pdf",p,"downloaded")
            wrong=Item(1,3,at,"","IUPAC DPP.pdf",other,"downloaded")
            self.assertEqual([x.key for x in related_pdfs(hw,[hw,candidate,wrong])],[candidate.key])
            self.assertEqual(p.read_bytes(),b"dummy")

    def test_backlog_is_bounded_and_new_work_has_priority(self):
        old=datetime.fromisoformat("2026-12-02T16:00:00+05:30")
        fresh=datetime.fromisoformat("2026-12-04T16:00:00+05:30")
        items=[Item(1,i,old,"Physics homework Fluids", "",None,"text_homework") for i in range(1,9)]
        items.append(Item(1,9,fresh,"Chemistry homework IUPAC", "",None,"text_homework"))
        current,backlog,_=resolved_tasks(items,date(2026,12,5))
        self.assertEqual([x.message_id for x in current],[9])
        self.assertEqual([x.message_id for x in backlog],[8])

    def test_packet_idempotence_and_next_backlog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"BT Telegram Import"; root.mkdir()
            db=sqlite3.connect(root/"manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            for i in (1,2):
                db.execute("INSERT INTO messages VALUES (1,?,?,?,NULL,NULL,'text_homework')",(i,"2026-12-02T15:00:00+00:00",f"Physics homework Fluids exercise {i}"))
            db.commit(); db.close()
            workflow=Path(tmp)/"Workflow"
            first=make_day(root,date(2026,12,4),workflow_root=workflow)
            packet=workflow/"Today’s Work"/"2026-12-04"/"Homework Packet.pdf"
            first_bytes=packet.read_bytes()
            self.assertEqual(len(first["tasks"]),1)
            self.assertTrue((packet.parent/"Done").is_dir())
            self.assertFalse((packet.parent/"Done"/"Homework Packet.pdf").exists())
            self.assertEqual(make_day(root,date(2026,12,4),workflow_root=workflow)["tasks"],first["tasks"])
            self.assertEqual(packet.read_bytes(),first_bytes)
            second=make_day(root,date(2026,12,5),workflow_root=workflow)
            self.assertNotEqual(first["tasks"][0]["id"],second["tasks"][0]["id"])
            with pymupdf.open(packet) as pdf:
                self.assertEqual(pdf.page_count,1)

    def test_sunday_report_exposes_missing_days_and_uncertain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"BT Telegram Import"; root.mkdir()
            workflow=Path(tmp)/"Workflow"
            daily=workflow/"Report Card"/"Daily"; daily.mkdir(parents=True)
            (daily/"2026-12-06.json").write_text(json.dumps({"day":"2026-12-06","results":[{"page":1,"assessment":"uncertain"}]}))
            result=sunday_report(root,date(2026,12,6),workflow)
            self.assertEqual(result["counts"]["uncertain"],1)
            self.assertEqual(result["days_with_reports"],1)
            self.assertTrue((workflow/"Report Card"/"Weekly"/"2026-12-06.pdf").exists())

    def test_orphaned_packet_is_regenerated(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"BT Telegram Import"; root.mkdir()
            db=sqlite3.connect(root/"manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            db.commit(); db.close()
            workflow=Path(tmp)/"Workflow"
            packet=workflow/"Today’s Work"/"2026-12-04"/"Homework Packet.pdf"
            packet.parent.mkdir(parents=True); packet.write_bytes(b"incomplete")
            result=make_day(root,date(2026,12,4),workflow_root=workflow)
            self.assertEqual(result["packet_pages"],1)
            self.assertTrue(packet.with_suffix(".json").exists())

    def test_2am_tick_plans_once_in_workflow_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"BT Telegram Import"; root.mkdir()
            db=sqlite3.connect(root/"manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            db.commit(); db.close()
            workflow=Path(tmp)/"Workflow"
            now=datetime.fromisoformat("2026-12-05T02:01:00+05:30")
            result=tick(root,now,workflow_root=workflow)
            self.assertEqual(result["actions"][0]["plan"],"2026-12-05")
            self.assertTrue((workflow/"Today’s Work"/"2026-12-05"/"Homework Packet.pdf").exists())

    def test_tick_is_armed_but_noops_before_first_packet_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"BT Telegram Import"; root.mkdir()
            db=sqlite3.connect(root/"manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            db.commit(); db.close()
            workflow=Path(tmp)/"Workflow"
            now=datetime.fromisoformat("2026-12-03T21:30:00+05:30")
            result=tick(root,now,workflow_root=workflow,not_before=date(2026,12,4))
            self.assertEqual(result["actions"],[])
            self.assertFalse((workflow/"Today’s Work").exists())

    def test_reordered_key_pdf_needs_explicit_page_mapping(self):
        keys={"chat:source": {"pages": {
            "1": {"key_path": "/keys/reordered.pdf", "key_page": 2},
            "2": {"key_path": "/keys/reordered.pdf", "key_page": 1},
        }}}
        self.assertEqual(explicit_key_reference(keys,"chat:source",1)["key_page"],2)
        self.assertEqual(explicit_key_reference(keys,"chat:source",2)["key_page"],1)
        self.assertIsNone(explicit_key_reference({"chat:source": "/keys/reordered.pdf"},"chat:source",1))

    def test_keyless_page_is_observed_but_never_graded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"BT Telegram Import"; root.mkdir()
            workflow=Path(tmp)/"Workflow"
            day=date(2026,12,4)
            day_root=workflow/"Today’s Work"/day.isoformat(); (day_root/"Done").mkdir(parents=True)
            original=day_root/"Homework Packet.pdf"
            completed=day_root/"Done"/"Homework Packet.pdf"
            for path, text in ((original,"Question 1"),(completed,"Question 1\nAttempt: 42")):
                document=pymupdf.open(); page=document.new_page(); page.insert_text((40,60),text)
                path.write_bytes(document.tobytes()); document.close()
            original.with_suffix(".json").write_text(json.dumps({"sources": []}))
            observation={"handwriting_legible":True,"answer_present":True,"transcription":"42",
                         "assessment":"correct","feedback":"Attempted 42","evidence":"Visible 42"}
            with patch("study_workflow.model_available",return_value=(True,"ready")), \
                 patch("study_workflow.ollama_page",return_value=observation) as mocked:
                report=checked_day(root,day,"mock-model","http://mock",workflow)
            self.assertEqual(mocked.call_count,1)
            result=report["results"][0]
            self.assertEqual(result["assessment"],"uncertain")
            self.assertEqual(result["transcription"],"42")
            self.assertIn("not graded",result["note"])


if __name__=="__main__":
    unittest.main()
