import unittest
from datetime import datetime

from academic_planner import explicit_question_count, module_matches
from study_workflow import Item


class PlannerTests(unittest.TestCase):
    def test_counts_explicit_question_lists_and_ranges(self):
        self.assertEqual(explicit_question_count("Exercise 1 Q 17-20 and (24, 26)"), 6)
    def test_matches_subject_and_explicit_chapter(self):
        item = Item(1, 2, datetime.fromisoformat("2026-12-04T10:00:00+05:30"), "Chemistry homework Ionic Equilibrium", "", None, "text_homework")
        catalog = {"modules": [{"subject": "Chemistry", "name": "Module 2", "path": "/m2.pdf", "chapters": ["Chemical Equilibrium", "Ionic Equilibrium"]}]}
        match = module_matches(item, catalog)
        self.assertEqual(match[0]["module"], "Module 2")
        self.assertIn("equilibrium", match[0]["topics"])


if __name__ == "__main__":
    unittest.main()
