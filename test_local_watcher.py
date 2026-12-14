import hashlib
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

import pymupdf

from local_watcher import watch_day
from local_pipeline import revision_due
from local_weekly import weekly_report


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.workflow = self.root / "iCloud"
        self.archive = self.root / "Archive"
        self.day = date(2026, 12, 4)
        self.folder = self.workflow / "Today’s Work" / self.day.isoformat()
        self.folder.mkdir(parents=True)
        self.packet = self.folder / "Homework Packet.pdf"
        self.baseline = self.archive / "Original Packets" / self.day.isoformat() / self.packet.name
        self.baseline.parent.mkdir(parents=True)
        doc = pymupdf.open()
        page = doc.new_page(width=500, height=500)
        page.insert_text((60, 100), "Q1: x + 1 = 3")
        self.baseline.write_bytes(doc.tobytes())
        page.insert_text((80, 170), "x = 2")
        self.packet.write_bytes(doc.tobytes())
        doc.close()
        self.plan = {"day": self.day.isoformat(), "baseline_path": str(self.baseline),
                     "baseline_sha256": hashlib.sha256(self.baseline.read_bytes()).hexdigest(),
                     "tasks": [{"id": "chat:7", "question_numbers": [1], "unresolved": []}],
                     "warnings": [], "questions": [{"id": "chat:7:algebra:1", "subject": "Mathematics",
                                                   "packet_page": 1, "bbox": [0.05, 0.1, 0.9, 0.55],
                                                   "bbox_units": "normalized"}]}
        self.sidecar = self.packet.with_suffix(".json")
        self.sidecar.write_text(json.dumps(self.plan))
        self.now = datetime.fromisoformat("2026-12-04T23:55:00+05:30")

    def test_two_stable_ticks_and_complete_question_moves_to_done(self):
        calls = []
        def reviewer(question, work, *, subject, question_id):
            calls.append(question_id)
            return {"question_id": question_id, "subject": subject, "attempted": True,
                    "handwriting_legible": True, "observation_evidence": "Added x=2 below Q1",
                    "assessment": "correct", "feedback": "Correct."}
        first = watch_day(self.workflow, self.day, self.archive, self.now, reviewer=reviewer, vision_ready=True)
        self.assertEqual(first["state"], "waiting_for_stable_file")
        result = watch_day(self.workflow, self.day, self.archive, self.now + timedelta(minutes=3),
                           reviewer=reviewer, vision_ready=True)
        self.assertEqual(result["state"], "done")
        self.assertEqual(calls, ["chat:7:algebra:1"])
        self.assertFalse(self.packet.exists())
        self.assertTrue((self.folder / "Done" / self.packet.name).is_file())
        self.assertEqual(json.loads(Path(result["report"]).read_text())["results"][0]["assessment"], "correct")
        self.assertEqual(watch_day(self.workflow, self.day, self.archive,
                         self.now + timedelta(minutes=4), reviewer=reviewer, vision_ready=True)["state"], "done")

    def test_feedback_key_weekly_report_and_revision_from_an_annotated_packet(self):
        self.plan["tasks"][0]["chapter"] = "Linear equations"
        self.sidecar.write_text(json.dumps(self.plan))
        with pymupdf.open(self.baseline) as pdf:
            annotation = pdf[0].add_ink_annot([[(75, 175), (86, 175), (90, 167)]])
            annotation.update()
            pdf.save(self.packet)

        def reviewer(original, annotated, *, subject, question_id):
            self.assertNotEqual(original, annotated)
            return {"question_id": question_id, "subject": subject, "attempted": True,
                    "handwriting_legible": True, "observation_evidence": "An ink answer is visible.",
                    "assessment": "incorrect", "feedback": "Subtract 1 from both sides.",
                    "solver_answer": "2", "solver_solution": "x = 3 - 1 = 2"}

        class Reporter:
            def ask(self, role, prompt, schema):
                self_prompt = json.loads(prompt.splitlines()[-1])
                assert self_prompt["summary"]["counts"]["incorrect"] == 1
                return {key: "Practise linear equations." for key in schema["required"]}

        watch_day(self.workflow, self.day, self.archive, self.now, reviewer=reviewer, vision_ready=True)
        result = watch_day(self.workflow, self.day, self.archive, self.now + timedelta(minutes=3),
                           reviewer=reviewer, vision_ready=True)
        self.assertEqual(result["state"], "done")
        daily = Path(result["report"])
        self.assertTrue(daily.with_suffix(".pdf").is_file())
        key = self.workflow / "Answer Keys" / self.day.isoformat() / "Model-checked Answers.pdf"
        with pymupdf.open(key) as pdf:
            self.assertIn("x = 3 - 1 = 2", pdf[0].get_text())
        self.assertEqual(revision_due(self.workflow, self.day + timedelta(days=1))[0]["chapter"],
                         "Linear equations")
        sunday = self.day + timedelta(days=2)
        self.assertEqual(weekly_report(self.workflow, sunday, Reporter())["counts"]["incorrect"], 1)
        self.assertTrue((self.workflow / "Report Card" / "Weekly" / f"{sunday}.pdf").is_file())

    def test_unresolved_or_missing_question_never_moves(self):
        self.plan["tasks"][0]["unresolved"] = ["Question 2 not located"]
        self.sidecar.write_text(json.dumps(self.plan))
        result = watch_day(self.workflow, self.day, self.archive, self.now, vision_ready=True)
        self.assertEqual(result["state"], "needs_review")
        self.assertTrue(self.packet.is_file())
        self.plan["tasks"][0]["unresolved"] = []
        self.plan["tasks"][0]["question_numbers"] = [1, 2]
        self.sidecar.write_text(json.dumps(self.plan))
        self.assertEqual(watch_day(self.workflow, self.day, self.archive, self.now,
                         vision_ready=True)["state"], "needs_review")

    def test_model_unavailable_then_partial_attempt_moves_to_working(self):
        self.assertEqual(watch_day(self.workflow, self.day, self.archive, self.now,
                         vision_ready=True)["state"], "waiting_for_stable_file")
        later = self.now + timedelta(minutes=3)
        self.assertEqual(watch_day(self.workflow, self.day, self.archive, later,
                         vision_ready=False)["state"], "pending_vision")
        def unreadable(*args, **kwargs):
            return {"question_id": kwargs["question_id"], "attempted": True,
                    "handwriting_legible": False, "observation_evidence": "ink", "assessment": "uncertain"}
        result = watch_day(self.workflow, self.day, self.archive, later,
                           reviewer=unreadable, vision_ready=True)
        self.assertEqual(result["state"], "working")
        self.assertTrue(Path(result["report"]).with_suffix(".pdf").is_file())
        self.assertTrue(Path(result["packet"]).is_file())
        self.assertTrue(self.packet.is_file())  # blank original is restored for a clean re-open

    def test_nightly_check_publishes_a_no_submission_report(self):
        self.packet.write_bytes(self.baseline.read_bytes())
        result = watch_day(self.workflow, self.day, self.archive, self.now, vision_ready=True)
        self.assertEqual(result["state"], "awaiting_work")
        report = json.loads(Path(result["report"]).read_text())
        self.assertEqual(report["status"], "awaiting_work")
        self.assertEqual(report["results"][0]["assessment"], "blank")
        self.assertTrue(Path(result["report"]).with_suffix(".pdf").is_file())
        class Reporter:
            def ask(self, role, prompt, schema):
                return {key: "No verified performance evidence." for key in schema["required"]}
        summary = weekly_report(self.workflow, self.day + timedelta(days=2), Reporter())
        self.assertEqual(summary["days_awaiting_submission"], 1)
        self.assertEqual(summary["days_with_work"], 0)

    def test_ipad_done_save_is_reviewed_and_partial_is_routed_to_working(self):
        self.packet.write_bytes(self.baseline.read_bytes())
        done = self.folder / "Done" / self.packet.name
        done.parent.mkdir()
        with pymupdf.open(self.baseline) as pdf:
            pdf[0].insert_text((80, 170), "partial answer")
            pdf.save(done)

        def partial(question, work, *, subject, question_id):
            return {"question_id": question_id, "subject": subject, "attempted": True,
                    "handwriting_legible": False, "observation_evidence": "A partial attempt is visible.",
                    "assessment": "uncertain", "feedback": "Continue the attempt."}

        watch_day(self.workflow, self.day, self.archive, self.now,
                  reviewer=partial, vision_ready=True)
        result = watch_day(self.workflow, self.day, self.archive, self.now + timedelta(minutes=3),
                           reviewer=partial, vision_ready=True)
        self.assertEqual(result["state"], "working")
        self.assertTrue(Path(result["packet"]).is_file())
        self.assertFalse(done.exists())

        working = Path(result["packet"])
        with pymupdf.open(working) as pdf:
            pdf[0].insert_text((80, 190), "completed solution x = 2")
            pdf.save(working.with_suffix(".next.pdf"))
        working.with_suffix(".next.pdf").replace(working)

        def complete(question, work, *, subject, question_id):
            return {"question_id": question_id, "subject": subject, "attempted": True,
                    "handwriting_legible": True, "observation_evidence": "Complete solution visible.",
                    "assessment": "correct", "feedback": "Reviewed."}

        wait = watch_day(self.workflow, self.day, self.archive, self.now + timedelta(minutes=4),
                         reviewer=complete, vision_ready=True)
        self.assertEqual(wait["state"], "waiting_for_stable_file")
        result = watch_day(self.workflow, self.day, self.archive, self.now + timedelta(minutes=7),
                           reviewer=complete, vision_ready=True)
        self.assertEqual(result["state"], "done")
        self.assertTrue(done.is_file())
        self.assertFalse(working.exists())
        self.assertTrue(self.packet.exists())

    def test_daytime_and_baseline_integrity_gate(self):
        noon = datetime.fromisoformat("2026-12-04T12:00:00+05:30")
        self.assertEqual(watch_day(self.workflow, self.day, self.archive, noon)["state"], "daytime")
        self.baseline.write_bytes(b"changed")
        self.assertEqual(watch_day(self.workflow, self.day, self.archive,
                         self.now, vision_ready=True)["state"], "pending_baseline")


if __name__ == "__main__":
    unittest.main()
