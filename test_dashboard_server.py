import json
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pymupdf

from dashboard_server import (dashboard_status, day_state, exact_workload_answer,
                              receive_completed_packet,
                              question_history_page, week_timetable, launchd_state)
from study_workflow import IST


class DashboardTests(unittest.TestCase):
    def test_launchd_timeout_degrades_agent_status_instead_of_raising(self):
        with patch("dashboard_server.subprocess.run",
                   side_effect=subprocess.TimeoutExpired(["launchctl", "print"], 1.5)):
            result = launchd_state("com.aadigorasia.jeeprepagent.workflow")
        self.assertEqual(result["state"], "unknown")
        self.assertIsNone(result["loaded"])
        self.assertIn("timed out", result["detail"])

    def test_completed_packet_upload_saves_to_done_and_checks_page_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp)
            day = workflow / "Today’s Work" / "2026-12-12"
            day.mkdir(parents=True)
            source = pymupdf.open()
            source.new_page(); source.new_page()
            original = day / "Homework Packet.pdf"
            source.save(original)
            marked = pymupdf.open()
            marked.new_page(); marked.new_page()
            body = marked.tobytes()
            marked.close(); source.close()
            result = receive_completed_packet("2026-12-12", body, workflow)
            self.assertEqual(result["state"], "received")
            self.assertTrue((day / "Done" / "Homework Packet.pdf").is_file())
            with self.assertRaisesRegex(ValueError, "pages"):
                one_page = pymupdf.open(); one_page.new_page()
                try:
                    receive_completed_packet("2026-12-12", one_page.tobytes(), workflow)
                finally:
                    one_page.close()

    def test_january_test_question_is_answered_from_indexed_evidence(self):
        answer = exact_workload_answer("do i have a test in jan", {
            "known_tests": [{"date": "2027-01-03", "title": "BTest",
                             "source": "Personal timetable.pdf"}]})
        self.assertIn("3 January 2027", answer)
        self.assertIn("Personal timetable.pdf", answer)

    def test_week_timetable_returns_all_seven_days_and_past_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            today = datetime.now(IST).date()
            monday = today - timedelta(days=today.weekday())
            (root / "Planning").mkdir()
            (root / "Planning" / "timetable_index.json").write_text(json.dumps({
                "latest_personal_timetable": {"filename": "Personal timetable.pdf", "events": [
                    {"date": monday.isoformat(), "kind": "class", "activity": "P1",
                     "start": "15:00", "end": "16:00", "evidence": "class row"}]}}))
            week = week_timetable(root, today)
            self.assertEqual(len(week["days"]), 7)
            self.assertEqual(week["days"][0]["weekday"], "Monday")
            self.assertEqual(week["days"][0]["events"][0]["activity"], "P1")

    def test_day_state_reports_packet_done_and_review_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp)
            day = workflow / "Today’s Work" / "2026-12-04"
            (day / "Done").mkdir(parents=True)
            (workflow / "Report Card" / "Daily").mkdir(parents=True)
            (day / "Homework Packet.pdf").write_bytes(b"source")
            (day / "Done" / "Homework Packet.pdf").write_bytes(b"annotated")
            (workflow / "Report Card" / "Daily" / "2026-12-04.json").write_text("{}")
            state = day_state(workflow, "2026-12-04")
            self.assertTrue(state["packet"])
            self.assertTrue(state["done"])
            self.assertTrue(state["reviewed"])

    def test_dashboard_status_is_read_only_and_lists_working_days(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "import"; root.mkdir()
            workflow = Path(tmp) / "workflow"
            (workflow / "Working" / "2026-12-03").mkdir(parents=True)
            with patch("dashboard_server.launchd_state", side_effect=lambda label: {"label": label, "loaded": True}), \
                 patch("dashboard_server.model_available", return_value=(True, "ready")), \
                 patch("dashboard_server.chat_model_available", return_value=(True, "ready")):
                state = dashboard_status(root, workflow)
            self.assertEqual(state["working_days"], ["2026-12-03"])
            self.assertIn("baseline", state)
            self.assertIn("com.aadigorasia.jeeprepagent.review",
                          [agent["label"] for agent in state["agents"]])

    def test_dashboard_exposes_persisted_question_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "import"; root.mkdir()
            workflow = Path(tmp) / "workflow"
            planning = workflow / "Planning"; planning.mkdir(parents=True)
            planning.joinpath("Asked Questions.json").write_text(json.dumps({"questions": [
                {"history_key": "abc:p2:q4", "first_assigned_day": "2026-12-10",
                 "subject": "Physics", "chapter": "Elasticity", "source_file": "Module.pdf",
                 "source_page": 2, "question_number": 4}]}))
            with patch("dashboard_server.launchd_state", return_value={"loaded": True}), \
                 patch("dashboard_server.model_available", return_value=(True, "ready")), \
                 patch("dashboard_server.chat_model_available", return_value=(True, "ready")):
                state = dashboard_status(root, workflow)
            self.assertEqual(state["question_history"]["count"], 1)
            self.assertEqual(state["question_history"]["by_subject"], {"Physics": 1})
            self.assertEqual(state["question_history"]["recent"][0]["question_number"], 4)

    def test_question_history_can_be_searched_and_paginated(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp); planning = workflow / "Planning"; planning.mkdir()
            planning.joinpath("Asked Questions.json").write_text(json.dumps({"questions": [
                {"first_assigned_day": "2026-12-09", "subject": "Physics", "chapter": "Fluids",
                 "source_file": "Fluid DPP.pdf", "source_page": 1, "question_number": 2},
                {"first_assigned_day": "2026-12-10", "subject": "Chemistry", "chapter": "Nitrogen Family",
                 "source_file": "Nitrogen DPP.pdf", "source_page": 2, "question_number": 6}]}))
            result = question_history_page(workflow, search="nitrogen", limit=1)
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["rows"][0]["question_number"], 6)
            self.assertFalse(result["has_more"])

    def test_dashboard_current_count_comes_from_active_packet(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "import"; root.mkdir()
            workflow = Path(tmp) / "workflow"
            state_root = Path(tmp) / "state"; state_root.mkdir()
            (state_root / "vision_status.json").write_text(json.dumps({
                "model": "gemma4:12b-mlx", "ready": True,
                "checked_at": datetime.now(IST).isoformat()}))
            today = datetime.now(IST).date().isoformat()
            packet = workflow / "Today’s Work" / today / "Exam Packet.pdf"
            packet.parent.mkdir(parents=True); packet.write_bytes(b"pdf")
            packet.with_suffix(".json").write_text(json.dumps({
                "packet_pages": 5, "warnings": [],
                "tasks": [{"id": "t1", "subject": "Physics", "chapter": "Fluids"}, {}, {}],
                "questions": [{"task_id": "t1", "subject": "Physics"}, {"task_id": "t1", "subject": "Physics"}]}))
            with patch("dashboard_server.managed_packet_for_day", return_value=packet), \
                 patch("dashboard_server.launchd_state", return_value={"loaded": True}), \
                 patch("dashboard_server.model_available", return_value=(True, "ready")), \
                 patch("dashboard_server.chat_model_available", return_value=(True, "ready")), \
                 patch("dashboard_server.STATE_ROOT", state_root):
                state = dashboard_status(root, workflow)
            self.assertEqual(state["planning"]["current"], 3)
            self.assertEqual(state["packet_summary"]["questions"], 2)
            self.assertEqual(state["packet_summary"]["tasks"][0]["questions"], 2)
            self.assertEqual(state["packet_summary"]["questions_by_subject"], {"Physics": 2})
            self.assertTrue(state["vision_review"]["ready"])


if __name__ == "__main__":
    unittest.main()
