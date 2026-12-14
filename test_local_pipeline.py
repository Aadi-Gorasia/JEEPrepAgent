import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pymupdf

from local_pipeline import (OllamaRoles, assessment_review_tasks, build_daily_packet,
                            assigned_exercise_groups, digest, indexed_text_question_crops,
                            is_answer_key_page, module_exercise_range,
                            nearby_candidates, packet_quality, render_day,
                            question_history_key, previously_asked_questions,
                            archive_practice_pages,
                            select_work, _text_question_crops, _whole_sheet_crops,
                            _trim_question_bbox, generate_day)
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
    def test_approved_single_subject_focus_filters_the_packet_task_list(self):
        day = date(2026, 12, 6)
        items = [
            Item(1, 2, datetime(2026, 12, 5, 10), "Physics homework: Fluids", "", None, "text_homework"),
            Item(1, 3, datetime(2026, 12, 5, 11), "Chemistry homework: S Block", "", None, "text_homework"),
        ]
        selected, note = select_work(items, day, set(), FakeRoles(), schedule={
            "approved_schedule": {"focus_subjects": ["Physics"], "focus_mode": "only"}})
        self.assertEqual([item.key for item in selected], ["1:2"])
        self.assertEqual(note["subject_focus"], {"subjects": ["Physics"], "mode": "only"})

    def test_approved_subject_priority_reorders_without_removing_other_subjects(self):
        day = date(2026, 12, 6)
        items = [
            Item(1, 2, datetime(2026, 12, 5, 10), "Chemistry homework: S Block", "", None, "text_homework"),
            Item(1, 3, datetime(2026, 12, 5, 11), "Physics homework: Fluids", "", None, "text_homework"),
        ]
        selected, _ = select_work(items, day, set(), FakeRoles(), schedule={
            "approved_schedule": {"focus_subjects": ["Physics"], "focus_mode": "prioritize"}})
        self.assertEqual({item.key for item in selected}, {"1:2", "1:3"})
        self.assertEqual(selected[0].key, "1:3")

    def test_adopted_exam_packet_writes_dashboard_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "import"; root.mkdir()
            workflow = Path(tmp) / "workflow"
            day = date(2026, 12, 5)
            folder = workflow / "Today’s Work" / day.isoformat()
            folder.mkdir(parents=True)
            doc = pymupdf.open(); doc.new_page(); pdf = doc.tobytes(); doc.close()
            legacy = folder / "Homework Packet.pdf"; legacy.write_bytes(pdf)
            exam = folder / "Exam-Focused Homework Modification.pdf"; exam.write_bytes(pdf)
            baseline = Path(tmp) / "Original.pdf"; baseline.write_bytes(pdf)
            manifest = {
                "day": day.isoformat(), "planner": {"model_reason": "Upcoming test"},
                "tasks": [{"id": "test-1", "subject": "Physics", "text": "Fluids"}],
                "sources": [{"kind": "telegram", "path": "Fluid DPP.pdf"}],
                "questions": [{"subject": "Physics", "source_category": "dpp"}],
                "packet_pages": 1, "warnings": [], "baseline_path": str(baseline),
                "baseline_sha256": digest(baseline),
            }
            exam.with_suffix(".json").write_text(json.dumps(manifest))
            result = generate_day(root, day, workflow, root / "unused.sqlite3", FakeRoles())
            self.assertEqual(result["state"], "existing")
            self.assertTrue(legacy.is_file())
            trace = json.loads((workflow / "Planning" / "Packet Trace.json").read_text())
            self.assertEqual(trace["state"], "existing_adopted")
            self.assertTrue(trace["adopted_existing_packet"])
            self.assertEqual(trace["verified_question_count"], 1)
            self.assertEqual(trace["planner_reason"], "Upcoming test")

    def test_render_crop_stops_before_the_next_question_stem(self):
        document = pymupdf.open()
        page = document.new_page(width=400, height=500)
        page.insert_text((50, 90), "1. A first question with enough text to be a full question?")
        page.insert_text((65, 125), "(a) Option A")
        page.insert_text((65, 150), "(b) Option B")
        page.insert_text((50, 230), "2. A second question must not leak into question one")
        safe = _trim_question_bbox(page, [.08, .12, .92, .53], 1)
        rect = pymupdf.Rect(safe[0]*400, safe[1]*500, safe[2]*400, safe[3]*500)
        visible = page.get_text(clip=rect)
        self.assertIn("Option B", visible)
        self.assertNotIn("second question", visible)
        document.close()

    def test_text_crop_respects_the_two_column_gutter(self):
        document = pymupdf.open()
        page = document.new_page(width=570, height=797)
        page.insert_text((34, 100), "1. Left column question asks how many choices?")
        page.insert_text((52, 135), "(a) 12")
        page.insert_text((52, 160), "(b) 24")
        page.insert_text((294, 125), "51. Right column starts near the page midpoint?")
        page.insert_text((312, 150), "(a) 10")
        page.insert_text((34, 260), "2. Next left question asks how many ways?")
        found = {row["number"]: row for row in _text_question_crops(page, limit=20)}
        self.assertIn(1, found)
        y1 = found[1]["bbox"][3] * page.rect.height
        self.assertGreater(y1, 220)
        self.assertLess(y1, 260)
        document.close()

    def test_overlapping_option_and_next_stem_are_not_mislabelled_as_a_question(self):
        document = pymupdf.open()
        page = document.new_page(width=570, height=797)
        page.insert_text((34, 100), "1. First question asks for the correct value?")
        page.insert_text((52, 150), "(a) 12")
        page.insert_text((52, 180), "(b) 24")
        page.insert_text((52, 210), "(c) 36")
        page.insert_text((52, 250), "(d) 48")
        page.insert_text((34, 252), "2. Second question begins over the prior option?")
        page.insert_text((34, 400), "3. Third question asks how many choices?")
        page.insert_text((34, 450), "(a) 5")
        page.insert_text((34, 480), "(b) 8")
        found = {row["number"] for row in _text_question_crops(page, limit=20)}
        self.assertNotIn(2, found)
        document.close()

    def test_existing_reviewable_exam_packet_prevents_legacy_repair_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "archive"; root.mkdir()
            workflow = Path(tmp) / "workflow"
            day = date(2026, 12, 5)
            folder = workflow / "Today’s Work" / day.isoformat()
            folder.mkdir(parents=True)
            standard = folder / "Homework Packet.pdf"
            exam = folder / "Exam-Focused Homework Modification.pdf"
            doc = pymupdf.open(); doc.new_page()
            standard.write_bytes(doc.tobytes()); exam.write_bytes(doc.tobytes()); doc.close()
            standard.with_suffix(".json").write_text(json.dumps({"day": day.isoformat()}))
            baseline = Path(tmp) / "baseline.pdf"
            doc = pymupdf.open(); doc.new_page(); baseline.write_bytes(doc.tobytes()); doc.close()
            import hashlib
            exam.with_suffix(".json").write_text(json.dumps({
                "day": day.isoformat(), "tasks": [{"id": "test", "unresolved": []}],
                "questions": [{"id": "test:1"}], "warnings": [],
                "baseline_path": str(baseline),
                "baseline_sha256": hashlib.sha256(baseline.read_bytes()).hexdigest()}))
            result = build_daily_packet(root, day, workflow, Path(tmp) / "missing.sqlite", FakeRoles())
            self.assertEqual(result["state"], "existing")
            self.assertEqual(Path(result["packet"]), exam.resolve())
            self.assertTrue(standard.is_file())

    def test_test_schedule_notice_generates_three_subject_tasks_for_revision_week(self):
        notice = Item(1, 571, datetime(2026, 12, 3, 10, tzinfo=IST),
                      "Weekly Test-27\nTest shall be open from 7 am 4 Dec 2026 to 11:00 pm of 6 Dec 2026.\n"
                      "→ Physics: Fluids - viscosity\n→ Chemistry: Complete S Block\n"
                      "→ Maths: Permutation and Combination",
                      "", None, "skipped_nonstudy_media")
        duplicate = Item(2, 700, notice.sent, notice.text, "", None, "skipped_nonstudy_media")
        self.assertEqual(len(assessment_review_tasks([notice, duplicate], date(2026, 12, 1))), 3)
        tasks = assessment_review_tasks([notice, duplicate], date(2026, 12, 5))
        self.assertEqual({x.chat_role for x in tasks}, {"assessment"})
        self.assertEqual(len({x.key for x in tasks}), 3)
        self.assertEqual({"Physics", "Chemistry", "Mathematics"},
                         {"Physics" if "Physics:" in x.text else "Chemistry" if "Chemistry:" in x.text else "Mathematics" for x in tasks})
        class NoopPlanner:
            def ask(self, *_):
                return {"order": [], "backlog_id": "", "reason": "tests are urgent"}
        selected, _ = select_work([notice], date(2026, 12, 5), set(), NoopPlanner())
        self.assertEqual(len(selected), 3)
        self.assertTrue(all(item.status == "test_review" for item in selected))
        self.assertEqual(assessment_review_tasks([notice], date(2026, 12, 7)), [])

    def test_explicit_homework_parser_keeps_every_exercise_and_question_range(self):
        text=("Ionic Equilibrium Module\nIntext Ex-4 (34,40)\n"
              "Exercise-1 {22,24,26,27,(32 to 38)}\n"
              "Exercise-2 {15,(19 to 26)}\nExercise-3 (12)\n"
              "Exercise-4 (1,3,4,9,21,22,23,24,25,30)")
        self.assertEqual(assigned_exercise_groups(text),[
            ("Intext Exercise-4",[34,40]),
            ("Exercise-1",[22,24,26,27,32,33,34,35,36,37,38]),
            ("Exercise-2",[15,19,20,21,22,23,24,25,26]),
            ("Exercise-3",[12]),
            ("Exercise-4",[1,3,4,9,21,22,23,24,25,30])])

    def test_exercise_mapping_stays_with_chapter_and_skips_key_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"module.pdf"
            pdf=pymupdf.open()
            pdf.new_page().insert_text((40,60),"Chapter 1 Ionic Equilibrium\nExercise 1")
            pdf.new_page().insert_text((40,60),"1. Which acid is strongest?\n(a) X\n(b) Y")
            pdf.new_page().insert_text((40,60),"Exercise 2\n1. Calculate the value?")
            pdf.new_page().insert_text((40,60),"Answer Key\nExercise 3\n1. (a) 2. (b) 3. (c)")
            pdf.save(path); pdf.close()
            self.assertEqual(module_exercise_range(path,"Exercise-1","Ionic Equilibrium"),(0,1))
            self.assertIsNone(module_exercise_range(path,"Exercise-3","Ionic Equilibrium"))
            self.assertTrue(is_answer_key_page("Exercise 2\n1. (c) 2. (a) 3. (b) 4. (d) 5. (c) 6. (a) 7. (d) 8. (c) 9. (a) 10. (b)"))

    def test_test_prep_dpp_matches_are_chapter_scoped_and_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            notice = Item(1, 571, datetime(2026, 12, 3, 10, tzinfo=IST),
                          "Weekly Test-27\nTest to 11:00 pm of 6 Dec 2026\n→ Physics: Fluids - viscosity", "", None,
                          "skipped_nonstudy_media")
            task = assessment_review_tasks([notice], date(2026, 12, 5))[0]
            dpp = Path(tmp) / "Fluid DPP 02.pdf"
            dpp.touch()
            entries = [Item(2, 37, datetime(2026, 12, 2, 9, tzinfo=IST), "", dpp.name, dpp, "downloaded"),
                       Item(3, 41, datetime(2026, 12, 2, 8, tzinfo=IST), "", dpp.name, dpp, "duplicate"),
                       Item(4, 50, datetime(2026, 12, 2, 7, tzinfo=IST), "", "Ionic DPP.pdf", dpp, "downloaded")]
            matches = nearby_candidates(task, entries)
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0].source_name, "Fluid DPP 02.pdf")

    def test_whole_sheet_locator_keeps_only_verified_numbered_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Fluids DPP.pdf"
            doc = pymupdf.open(); doc.new_page().insert_text((40, 70), "Q1: pressure? Q2: buoyancy?")
            path.write_bytes(doc.tobytes()); doc.close()
            class Locator:
                def ask(self, *_args):
                    return {"matched": True, "visible_question_numbers": [1, 2],
                            "question_boxes": [{"number": 1, "bbox": [.1, .1, .8, .3]},
                                               {"number": 2, "bbox": [.1, .4, .8, .6]}],
                            "confidence": .95, "evidence": "Two question stems are visible"}
            entry = {"kind": "telegram", "id": "1:2", "path": str(path),
                     "source_pages": [1], "sha256": digest(path)}
            crops, issues = _whole_sheet_crops(entry, "Fluids", Locator(), limit=2)
            self.assertEqual(issues, [])
            self.assertEqual([box["number"] for box in crops[0]["question_boxes"]], [1, 2])

    def test_whole_sheet_skips_previously_asked_questions_and_uses_fresh_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "Fluids DPP.pdf"
            doc = pymupdf.open(); page = doc.new_page()
            for number, y in enumerate((90, 250, 410, 570), 1):
                page.insert_text((42, y), f"{number}.")
                page.insert_text((60, y), "Calculate the pressure for the fluid column shown here?")
                page.insert_text((60, y+30), "(a) 12 units             (b) 24 units")
            doc.save(path); doc.close()
            entry = {"kind": "telegram", "id": "1:2", "path": str(path),
                     "source_pages": [1], "sha256": digest(path)}
            history = set()
            first, issues = _whole_sheet_crops(entry, "Fluids", FakeRoles(), limit=2,
                                               already_asked=history)
            self.assertEqual(issues, [])
            first_numbers = [box["number"] for row in first for box in row["question_boxes"]]
            self.assertEqual(first_numbers, [1, 2])
            second, issues = _whole_sheet_crops(entry, "Fluids", FakeRoles(), limit=2,
                                                already_asked=history)
            second_numbers = [box["number"] for row in second for box in row["question_boxes"]]
            self.assertEqual(second_numbers, [3, 4])

    def test_legacy_packet_questions_are_loaded_into_persistent_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            workflow = Path(tmp)
            packet = workflow / "Today’s Work" / "2026-12-10"
            packet.mkdir(parents=True)
            source = {"id": "Fluid DPP.pdf:p1", "path": "/tmp/Fluid DPP.pdf",
                      "sha256": "a"*64, "source_pages": [1],
                      "question_boxes": [{"number": 7, "bbox": [.1,.1,.8,.2]}]}
            (packet / "Homework Packet.json").write_text(json.dumps({
                "day": "2026-12-10", "sources": [source], "questions": [{
                    "source_id": source["id"], "source_page": 1, "source_question": 7,
                    "source_category": "dpp"}]}))
            history = previously_asked_questions(workflow)
            self.assertIn(question_history_key(source, 1, 7), history)

    def test_scanned_topic_archive_can_supply_labeled_nonrepeated_fallback_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); path = root / "Mathematics" / "Review" / "PnC review.pdf"
            path.parent.mkdir(parents=True)
            doc = pymupdf.open(); doc.new_page(); doc.save(path); doc.close()
            item = Item(1, 2, datetime(2026, 12, 1), "", path.name, path, "downloaded")
            class Locator:
                def ask(self, *_args):
                    return {"matched": True, "visible_question_numbers": list(range(1, 9)),
                            "question_boxes": [{"number": n, "bbox": [.1, .05*n, .8, .05*n+.04]}
                                               for n in range(1, 9)],
                            "confidence": .95, "evidence": "Topic-titled PnC question sheet"}
            history = set()
            first = archive_practice_pages([item], "Mathematics", "Divison And Distribution(Distinct And Identical Object)",
                                           limit=5, already_asked=history, roles=Locator())
            self.assertEqual(sum(len(row["question_boxes"]) for row in first), 5)
            self.assertTrue(all(row["kind"] == "archive" for row in first))
            second = archive_practice_pages([item], "Mathematics", "Divison And Distribution(Distinct And Identical Object)",
                                            limit=5, already_asked=history, roles=Locator())
            second_numbers = {box["number"] for row in second for box in row["question_boxes"]}
            self.assertTrue(second_numbers.isdisjoint({box["number"] for row in first
                                                       for box in row["question_boxes"]}))

    def test_embedded_pdf_text_extracts_nonoverlapping_question_regions(self):
        doc = pymupdf.open(); page = doc.new_page()
        for n, y in ((1, 100), (2, 220), (3, 100), (4, 220)):
            x = 45 if n < 3 else 320
            page.insert_text((x, y), f"{n}. Find the value of x and show your calculation.")
        boxes = _text_question_crops(page, limit=4)
        doc.close()
        self.assertEqual([box["number"] for box in boxes], [1, 2, 3, 4])
        self.assertLessEqual(boxes[0]["bbox"][2], boxes[2]["bbox"][0])
        self.assertLess(boxes[0]["bbox"][3], boxes[1]["bbox"][3])

    def test_text_crop_rejects_ambiguous_overlapping_option_and_next_header(self):
        doc = pymupdf.open(); page = doc.new_page(width=595, height=842)
        page.insert_text((40, 100), "1. Calculate the force on the piston?")
        page.insert_text((50, 145), "(a) 10 N                 (b) 20 N")
        page.insert_text((50, 175), "(c) 30 N                 (d) 40 N")
        page.insert_text((40, 180), "2. Find the pressure in the vessel?")
        page.insert_text((50, 250), "(a) 1 Pa                 (b) 2 Pa")
        boxes = _text_question_crops(page, limit=4)
        self.assertNotIn(1, {box["number"] for box in boxes})
        self.assertNotIn(2, {box["number"] for box in boxes})
        doc.close()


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

    def test_incomplete_sources_do_not_publish_unverified_packet(self):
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
            self.assertEqual(result["state"], "pending_quality")
            self.assertIn("No individually verified questions", " ".join(result["quality_issues"]))
            self.assertFalse(Path(result.get("packet", workflow / "missing.pdf")).exists())
            self.assertEqual(roles.calls, ["planner", "linker", "linker", "linker"])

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
            self.assertEqual(result["state"], "pending_quality")
            self.assertFalse((Path(tmp) / "cloud" / "Today’s Work" / "2026-12-05" / "Homework Packet.pdf").exists())

    def test_quality_gate_allows_60_verified_questions_in_compact_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            sources = []
            plans = []
            for subject, prefix, chat_id in (("Physics", "phy", 1), ("Chemistry", "chem", 2),
                                             ("Mathematics", "math", 3)):
                task = Item(chat_id, 1, datetime(2026, 12, 4, 10, tzinfo=IST),
                            f"{subject} homework: Module exercise and DPP", "", None, "text_homework")
                sources_for_plan = []
                for category, count in (("module", 10), ("dpp", 10)):
                    name = f"{prefix} {category.title()}" + (" DPP" if category == "dpp" else " Module") + ".pdf"
                    path = Path(tmp) / name
                    source = pymupdf.open(); page = source.new_page()
                    page.insert_text((45, 80), "Question text and answer options")
                    path.write_bytes(source.tobytes()); source.close()
                    boxes = [{"number": i, "bbox": [.04, .05, .92, .22]} for i in range(1, count+1)]
                    sources_for_plan.append({"kind": "telegram", "id": f"{chat_id}:{category}",
                                             "path": str(path), "source_pages": [1],
                                             "sha256": digest(path), "question_boxes": boxes})
                plans.append({"task": task, "subject": subject, "chapter": "Sample", "exercise": "1",
                              "question_numbers": list(range(1, 21)), "unresolved": [],
                              "sources": sources_for_plan})
            for offset in range(7):
                day = date(2026, 12, 5) + timedelta(days=offset)
                payload, manifest = render_day(plans, day, {"backlog_id": None})
                self.assertEqual(manifest["day"], day.isoformat())
                self.assertEqual(len(manifest["questions"]), 60)
                self.assertEqual(manifest["packet_pages"], 16)
                self.assertEqual(packet_quality(manifest, 24), [])
                with pymupdf.open(stream=payload, filetype="pdf") as packet:
                    self.assertEqual(packet.page_count, 16)
                    self.assertIn("Physics | Q1", packet[1].get_text())
                imbalanced = {**manifest, "questions": [dict(q) for q in manifest["questions"]]}
                shifted = 0
                for question in imbalanced["questions"]:
                    if question["subject"] == "Physics" and question["source_category"] == "dpp" and shifted < 4:
                        question["source_category"] = "module"; shifted += 1
                self.assertTrue(any("not balanced" in issue for issue in packet_quality(imbalanced, 24)))

    def test_quality_gate_rejects_answer_keys_and_oversize(self):
        manifest = {"packet_pages": 95, "sources": [{"id": "k", "path": "/archive/Answer Keys/quiz.pdf",
                    "packet_pages": [2, 4]}], "questions": []}
        issues = packet_quality(manifest, 24)
        self.assertTrue(any("limit is 24" in issue for issue in issues))
        self.assertTrue(any("Answer/solution source rejected" in issue for issue in issues))
        incomplete={"packet_pages":1,"tasks":[{"subject":"Chemistry",
                    "unresolved":["Exercise-4 question 30 missing"]}],"sources":[],"questions":[]}
        self.assertTrue(any("assignment is incomplete" in issue for issue in packet_quality(incomplete,24)))

    def test_quality_gate_allows_explicitly_labeled_archive_fallback_for_missing_dpp(self):
        questions=[]
        tasks=[]
        for subject in ("Physics", "Chemistry", "Mathematics"):
            for category in ("module", "dpp"):
                actual = "archive" if subject == "Chemistry" and category == "dpp" else category
                for number in range(10):
                    questions.append({"id": f"{subject}:{actual}:{number}", "subject": subject,
                                      "source_id": f"{subject}:{actual}", "source_category": actual})
            tasks.append({"subject": subject,
                          "fallback": "No S-Block DPP found; using labeled Race #50 questions" if subject == "Chemistry" else None})
        manifest={"packet_pages":16,"tasks":tasks,"sources":[],"questions":questions}
        self.assertEqual(packet_quality(manifest,24),[])
        manifest["tasks"][1]["fallback"]=None
        self.assertTrue(any("Chemistry: only 0 verified DPP questions" in issue
                            for issue in packet_quality(manifest,24)))

    def test_module_only_homework_does_not_unbalance_full_test_review_mix(self):
        tasks=[]; questions=[]
        for subject in ("Physics", "Chemistry", "Mathematics"):
            review_id=f"{subject}:review"
            tasks.append({"id":review_id,"subject":subject,"status":"test_review",
                          "fallback":"Use labeled archive questions" if subject=="Chemistry" else None})
            for category in ("module", "dpp"):
                actual="archive" if subject=="Chemistry" and category=="dpp" else category
                for number in range(10):
                    questions.append({"id":f"{review_id}:{actual}:{number}","task_id":review_id,
                                      "subject":subject,"source_id":f"{review_id}:{actual}",
                                      "source_category":actual})
            if subject=="Chemistry":
                tasks.append({"id":"Chemistry:current","subject":subject,"status":"text_homework",
                              "text":"Chemistry Homework Ionic Equilibrium Module"})
                for number in range(31):
                    questions.append({"id":f"Chemistry:current:{number}","task_id":"Chemistry:current",
                                      "subject":subject,"source_id":"Chemistry:current:module",
                                      "source_category":"module"})
        manifest={"packet_pages":18,"tasks":tasks,"sources":[],"questions":questions}
        self.assertEqual(packet_quality(manifest,24),[])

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
            # A correctly cropped single question is still too small to be
            # published as a complete daily packet for all three subjects.
            self.assertEqual(result["state"], "pending_quality")
            trace = json.loads(Path(result["trace"]).read_text())
            self.assertEqual(trace["verified_question_count"], 1)
            self.assertEqual(trace["sources"][0]["question_boxes"][0]["number"], 7)
            self.assertIn("minimum is 20", " ".join(result["quality_issues"]))


if __name__ == "__main__":
    unittest.main()
