import unittest
from datetime import datetime

from academic_planner import module_matches
from study_workflow import Item


class PlannerTests(unittest.TestCase):
    def test_matches_subject_and_explicit_chapter(self):
        item = Item(1, 2, datetime.fromisoformat("2026-12-04T10:00:00+05:30"), "Chemistry homework Ionic Equilibrium", "", None, "text_homework")
        catalog = {"modules": [{"subject": "Chemistry", "name": "Module 2", "path": "/m2.pdf", "chapters": ["Chemical Equilibrium", "Ionic Equilibrium"]}]}
        match = module_matches(item, catalog)
        self.assertEqual(match[0]["module"], "Module 2")
        self.assertIn("equilibrium", match[0]["topics"])


if __name__ == "__main__":
    unittest.main()
