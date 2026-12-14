import json
from datetime import datetime, timedelta
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard_server import (ACTION_LOCK, approve_adjustment, approve_focus, exact_workload_answer,
                              local_doubt, request_focus, start_manual_action,
                              save_adjustment_request, run_workflow_now)
from local_schedule import study_overrides
from study_workflow import IST


class DashboardActionTests(unittest.TestCase):
    def test_local_assistant_receives_real_homework_backlog_and_timetable_context(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): return None
            def read(self): return json.dumps({"message": {"content": "You have Chemistry backlog."}}).encode()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp); workflow = base / "workflow"; import_root = base / "import"
            plan_path = workflow / "Planning" / "Current Plan.json"; plan_path.parent.mkdir(parents=True)
            plan_path.write_text(json.dumps({"date": "2026-12-04", "current": [],
                "backlog": [{"assigned": "2026-12-01", "subject": "Chemistry",
                             "text": "S Block assignment", "mapping_state": "matched",
                             "module_matches": [], "balanced": {"ready": False}}],
                "summary": {"Chemistry": 1}}))
            timetable = import_root / "Planning" / "timetable_index.json"; timetable.parent.mkdir(parents=True)
            timetable.write_text(json.dumps({"latest_personal_timetable": {"filename": "Week.pdf",
                "events": [{"date": (datetime.now(IST).date()+timedelta(days=1)).isoformat(),
                            "activity": "C1", "kind": "class"}]}}))
            with patch("dashboard_server.OllamaClient") as client, \
                 patch("dashboard_server.planning_context", return_value={"telegram_test_notices": [
                     {"title": "Weekly Test 27", "deadline": "2026-12-06",
                      "subjects": [{"subject": "Mathematics", "topic": "Permutation and Combination"}]}]}):
                client.return_value.ask.return_value = {"answer": "You have Chemistry backlog."}
                answer = local_doubt("Should I combine S Block and Ionic Equilibrium study?", workflow, import_root)
                call = client.return_value.ask.call_args.kwargs
            self.assertEqual(answer, "You have Chemistry backlog.")
            self.assertEqual(call["model"], "qwen2.5:3b")
            prompt = call["prompt"]
            self.assertIn("S Block assignment", prompt)
            self.assertIn("Week.pdf", prompt)
            self.assertIn("Permutation and Combination", prompt)

    def test_backlog_count_questions_use_exact_indexed_counts(self):
        context = {"backlog_count": 155, "plan_as_of": "2026-12-05",
                   "backlog_by_subject": {"Physics": 21, "Chemistry": 70, "Mathematics": 64},
                   "backlog_examples": []}
        answer = exact_workload_answer("How much backlog do I have by subject?", context)
        self.assertEqual(answer, "Your indexed backlog is 155 assignment(s): Physics 21, Chemistry 70, Mathematics 64. These counts are from the Telegram plan dated 2026-12-05.")
        self.assertEqual(exact_workload_answer("How much Chemistry backlog?", context),
                         "Your indexed Chemistry backlog is 70 assignment(s).")
        self.assertIsNone(exact_workload_answer("How should I clear my backlog?", context))
        self.assertIsNone(exact_workload_answer(
            "What should I study tomorrow, considering homework and upcoming tests?", context))

    def test_schedule_request_is_stored_pending_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = save_adjustment_request("Move chemistry to tomorrow.", Path(tmp))
            self.assertEqual(result["state"], "pending_approval")
            self.assertTrue((Path(tmp) / "Planning" / "Adjustment Request.json").is_file())


    def test_approved_schedule_is_read_by_planner_for_one_date(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp)
            day = datetime.now(IST).date() + timedelta(days=1)
            save_adjustment_request("Start the evening at eight.", workflow)
            settings = {"core_start": "03:00", "core_end": "06:00", "evening_start": "20:00"}
            approved = approve_adjustment(day.isoformat(), settings, workflow)
            self.assertEqual(approved["state"], "approved")
            self.assertEqual(study_overrides(workflow, day),
                             {**settings, "approved_instruction": "Start the evening at eight."})
            self.assertEqual(study_overrides(workflow, day + timedelta(days=1)), {})

    def test_focus_request_requires_approval_and_is_read_by_planner(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp)
            day = datetime.now(IST).date() + timedelta(days=1)
            pending = request_focus(day.isoformat(), "Physics", "only", workflow)
            self.assertEqual(pending["state"], "pending_approval")
            self.assertEqual(study_overrides(workflow, day), {})
            approved = approve_focus(day.isoformat(), workflow)
            self.assertEqual(approved["state"], "approved")
            self.assertEqual(study_overrides(workflow, day),
                             {"focus_subjects": ["Physics"], "focus_mode": "only"})

    def test_focus_request_is_rejected_after_a_packet_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp)
            day = datetime.now(IST).date() + timedelta(days=1)
            folder = workflow / "Today’s Work" / day.isoformat(); folder.mkdir(parents=True)
            (folder / "Exam Packet.pdf").write_bytes(b"existing")
            with self.assertRaisesRegex(ValueError, "already exists"):
                request_focus(day.isoformat(), "Physics", "only", workflow)

    def test_dashboard_can_start_a_normal_workflow_pass(self):
        class Result:
            returncode = 0
            stdout = ""
            stderr = ""
        with patch("dashboard_server.launchd_state", return_value={"loaded": True}), \
             patch("dashboard_server.subprocess.run", return_value=Result()) as run:
            result = run_workflow_now()
        self.assertEqual(result["state"], "started")
        self.assertEqual(run.call_args.args[0][2].split("/")[-1],
                         "com.aadigorasia.jeeprepagent.workflow")

    def test_dashboard_can_queue_packet_generation_for_a_selected_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "dashboard_action.json"
            target_day = (datetime.now(IST).date() + timedelta(days=2)).isoformat()
            with patch("dashboard_server.ACTION_STATE", state_file), \
                 patch("dashboard_server.launchd_state", return_value={"state": "waiting"}), \
                 patch("dashboard_server.threading.Thread") as thread:
                try:
                    result = start_manual_action("generate_packet", target_day)
                finally:
                    ACTION_LOCK.release()
            self.assertEqual(result["action"], "generate_packet")
            self.assertEqual(result["day"], target_day)
            self.assertEqual(result["state"], "running")
            self.assertEqual(thread.call_args.kwargs["args"][1:],
                             ("generate_packet", datetime.fromisoformat(target_day).date()))

    def test_manual_packet_generation_rejects_dates_outside_supported_window(self):
        with self.assertRaisesRegex(ValueError, "within the next 60 days"):
            start_manual_action("generate_packet", "1900-01-01")
        with self.assertRaisesRegex(ValueError, "valid date"):
            start_manual_action("generate_packet", "not-a-date")

    def test_packet_quality_failure_is_explained_in_dashboard_action_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); state_file = root / "dashboard_action.json"
            state_file.write_text(json.dumps({"id": "packet-test", "state": "running"}))
            state_root = root / "state"; state_root.mkdir()
            (state_root / "textbook_index.sqlite3").write_bytes(b"test index")
            (state_root / "index_complete.json").write_text("{}")
            day = datetime.now(IST).date() + timedelta(days=1)
            with patch("dashboard_server.ACTION_STATE", state_file), \
                 patch("dashboard_server.STATE_ROOT", state_root), \
                 patch("dashboard_server.DEFAULT_ROOT", root / "downloads"), \
                 patch("dashboard_server.workflow_location", return_value=root / "workflow"), \
                 patch("local_pipeline.build_daily_packet", return_value={
                     "state": "pending_quality", "reason": "Packet failed quality checks",
                     "quality_issues": ["Chemistry needs 20 verified questions"]}):
                ACTION_LOCK.acquire()
                from dashboard_server import _manual_action_worker
                _manual_action_worker("packet-test", "generate_packet", day)
            result = json.loads(state_file.read_text())
            self.assertEqual(result["state"], "failed")
            self.assertIn("Chemistry needs 20 verified questions", result["message"])
            self.assertIsNone(result["packet_url"])


if __name__ == "__main__":
    unittest.main()
