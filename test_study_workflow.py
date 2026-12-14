import json
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import pymupdf

from agent_service import partial_submission, tick
from study_workflow import (Item, baseline_reconciliation, checked_day,
                            explicit_key_reference, make_day, related_pdfs,
                            managed_packet_for_day,
                            resolved_tasks, sample_math_packet,
                            select_sample_math_homework, sunday_report)


class WorkflowTests(unittest.TestCase):
    def test_active_packet_adopts_valid_exam_mod_without_replacing_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp) / "workflow"
            day = date(2026, 12, 5)
            folder = workflow / "Today’s Work" / day.isoformat()
            folder.mkdir(parents=True)
            legacy = folder / "Homework Packet.pdf"
            exam = folder / "Exam-Focused Homework Modification.pdf"
            doc = pymupdf.open(); doc.new_page()
            legacy.write_bytes(doc.tobytes()); exam.write_bytes(doc.tobytes()); doc.close()
            legacy.with_suffix(".json").write_text(json.dumps({"day": day.isoformat(), "tasks": []}))
            baseline = Path(tmp) / "Original.pdf"
            doc = pymupdf.open(); doc.new_page(); baseline.write_bytes(doc.tobytes()); doc.close()
            import hashlib
            exam.with_suffix(".json").write_text(json.dumps({
                "day": day.isoformat(), "tasks": [{"id": "test", "question_numbers": [1]}],
                "questions": [{"id": "test:1"}], "warnings": [],
                "baseline_path": str(baseline),
                "baseline_sha256": hashlib.sha256(baseline.read_bytes()).hexdigest()}))
            self.assertEqual(managed_packet_for_day(workflow, day), exam.resolve())
            self.assertTrue(legacy.is_file())  # adoption leaves the existing packet untouched
            working = workflow / "Working" / day.isoformat() / exam.name
            working.parent.mkdir(parents=True); exam.replace(working)
            self.assertEqual(managed_packet_for_day(workflow, day), exam.resolve())

    def test_full_day_simulation_creates_packet_routes_partial_and_weekly_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"import"; root.mkdir(); workflow=Path(tmp)/"workflow"
            source=root/"Fluid DPP.pdf"
            doc=pymupdf.open(); doc.new_page().insert_text((50,60),"1. Dummy fluid question\n2. Another question")
            source.write_bytes(doc.tobytes()); doc.close()
            db=sqlite3.connect(root/"manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,chat_role TEXT,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            db.execute("INSERT INTO messages VALUES (1,1,'active','2026-12-04T01:00:00+05:30','Physics homework Fluids DPP questions 1-20','',NULL,'text_homework')")
            db.execute("INSERT INTO messages VALUES (1,2,'active','2026-12-04T01:05:00+05:30','',?,?,'downloaded')", (source.name,str(source)))
            db.commit(); db.close()
            start=tick(root,datetime.fromisoformat("2026-12-05T02:00:00+05:30"),workflow_root=workflow)
            packet=workflow/"Today’s Work"/"2026-12-05"/"Homework Packet.pdf"
            self.assertTrue(packet.is_file()); self.assertTrue((workflow/"Planning"/"Current Plan.json").is_file())
            done=packet.parent/"Done"/packet.name; shutil.copy2(packet,done)
            with patch("agent_service.checked_day",return_value={"results":[{"assessment":"partial"},{"assessment":"blank"}]}):
                night=tick(root,datetime.fromisoformat("2026-12-05T23:00:00+05:30"),workflow_root=workflow)
            self.assertTrue((workflow/"Working"/"2026-12-05"/packet.name).is_file())
            self.assertTrue(any("partial_to_working" in action for action in night["actions"]))
            daily=workflow/"Report Card"/"Daily"; daily.mkdir(parents=True,exist_ok=True)
            (daily/"2026-12-06.json").write_text(json.dumps({"day":"2026-12-06","results":[{"assessment":"partial"}]}))
            monday=tick(root,datetime.fromisoformat("2026-12-07T02:00:00+05:30"),workflow_root=workflow)
            self.assertTrue((workflow/"Report Card"/"Weekly"/"2026-12-06.pdf").is_file())
            self.assertTrue(any("weekly" in action for action in monday["actions"]))

    def test_partial_submission_requires_some_but_not_all_pages_changed(self):
        self.assertTrue(partial_submission({"results":[{"assessment":"blank"},{"assessment":"uncertain"}]}))
        self.assertFalse(partial_submission({"results":[{"assessment":"blank"}]}))
        self.assertFalse(partial_submission({"results":[{"assessment":"partial"}]}))

    def test_11pm_checks_same_day_submission(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"BT Telegram Import"; root.mkdir()
            db=sqlite3.connect(root/"manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            db.commit(); db.close()
            workflow=Path(tmp)/"Workflow"; day=workflow/"Today’s Work"/"2026-12-05"/"Done"; day.mkdir(parents=True)
            (day/"Homework Packet.pdf").write_bytes(b"submitted")
            with patch("agent_service.checked_day", return_value={"results":[{"assessment":"correct"}]}) as checked:
                result=tick(root,datetime.fromisoformat("2026-12-05T23:00:00+05:30"),workflow_root=workflow)
            self.assertEqual(checked.call_args.args[1], date(2026,12,5))
            self.assertEqual(result["actions"][-1]["at"],"23:00 IST")
    def test_sample_waits_for_all_chats_then_links_explicit_two_sheets_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "BT Telegram Import"; root.mkdir()
            workflow = Path(tmp) / "Workflow"
            db = sqlite3.connect(root / "manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,chat_role TEXT,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            paths = []
            for number, name in ((17, "AM GM inequality level 1.pdf"), (18, "AM GM Level 1+ level 2.pdf")):
                source = root / name
                pdf = pymupdf.open(); pdf.new_page().insert_text((40, 60), "Find the minimum value of x + 1/x")
                source.write_bytes(pdf.tobytes()); pdf.close(); paths.append(source)
                db.execute("INSERT INTO messages VALUES (1,?,'older_1','2026-05-25T13:43:00+05:30','',?,?, 'downloaded')", (number, name, str(source)))
            db.execute("INSERT INTO messages VALUES (1,19,'older_1','2026-05-25T13:43:30+05:30',?,NULL,NULL,'text_homework')", ("Maths HW, solve above two sheets before next class, first solve level 1 and then level1+2",))
            db.commit()
            with patch("study_workflow.BASELINE_CHAT_COUNTS", {"older_1": 4}):
                self.assertFalse(baseline_reconciliation(root)["ready"])
                self.assertEqual(sample_math_packet(root, workflow)["state"], "waiting_for_import")
            with patch("study_workflow.BASELINE_CHAT_COUNTS", {"older_1": 3}):
                created = sample_math_packet(root, workflow)
                self.assertEqual(created["state"], "created")
                self.assertEqual([s["message_id"] for s in created["sources"]], [17, 18])
                self.assertTrue(all(s["assignment_id"] == "1:19" for s in created["sources"]))
                packet = Path(created["packet"])
                with pymupdf.open(packet) as pdf:
                    self.assertEqual(pdf.page_count, 3)
                    self.assertIn("Maths HW", pdf[0].get_text())
                original = packet.read_bytes()
                self.assertEqual(sample_math_packet(root, workflow)["state"], "already_created")
                self.assertEqual(packet.read_bytes(), original)
                self.assertTrue(all(p.is_file() for p in paths))
            db.close()

    def test_sample_rejects_failed_records_and_accepts_dpp_across_solution_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "BT Telegram Import"; root.mkdir()
            source = root / "PnC DPP.pdf"
            pdf=pymupdf.open(); pdf.new_page().insert_text((40,60),"PnC DPP: count the arrangements")
            source.write_bytes(pdf.tobytes()); pdf.close()
            db=sqlite3.connect(root/"manifest.sqlite3")
            db.execute("CREATE TABLE messages(chat_id INTEGER,message_id INTEGER,chat_role TEXT,sent_at TEXT,text TEXT,source_name TEXT,destination TEXT,status TEXT)")
            db.execute("INSERT INTO messages VALUES (2,680,'active_chat','2026-12-03T12:00:00+05:30','',?,?, 'downloaded')", (source.name,str(source)))
            db.execute("INSERT INTO messages VALUES (2,681,'active_chat','2026-12-03T12:01:00+05:30','','PnC DPP solution.pdf',NULL,'text')")
            db.execute("INSERT INTO messages VALUES (2,682,'active_chat','2026-12-03T12:02:00+05:30',?,'',NULL,'text_homework')", ("Maths HW Dpp 1, 2 all questions",))
            db.execute("INSERT INTO messages VALUES (3,1,'older_2','2026-12-03T12:00:00+05:30','','',NULL,'failed')")
            db.commit()
            with patch("study_workflow.BASELINE_CHAT_COUNTS", {"active_chat": 3, "older_2": 1}):
                gate=baseline_reconciliation(root)
                self.assertFalse(gate["ready"])
                self.assertEqual(gate["failed"],1)
            db.execute("UPDATE messages SET status='text' WHERE status='failed'")
            db.commit(); db.close()
            selected, reason=select_sample_math_homework(root)
            self.assertEqual(reason,"explicit same-chat DPP assignment")
            self.assertEqual([entry["item"].message_id for entry in selected],[680])
            self.assertEqual(selected[0]["assignment"].message_id,682)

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
