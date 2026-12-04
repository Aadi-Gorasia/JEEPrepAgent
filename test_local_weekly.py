import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import pymupdf

from local_weekly import weekly_report


class FakeRoles:
    def ask(self, role, prompt, schema):
        assert role == "reporter"
        assert "uncertain" in prompt
        return {"strengths": "Two correct attempts.", "focus": "Review the uncertain problem.",
                "next_week": "Try a similar problem."}


class WeeklyTests(unittest.TestCase):
    def test_factual_counts_and_report_pdf(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            daily = root / "Report Card" / "Daily"; daily.mkdir(parents=True)
            (daily / "2026-12-06.json").write_text(json.dumps({"day": "2026-12-06", "results": [
                {"question_id": "Q1", "subject": "Mathematics", "assessment": "correct"},
                {"question_id": "Q2", "subject": "Mathematics", "assessment": "uncertain"}]}))
            result = weekly_report(root, date(2026, 12, 6), FakeRoles())
            self.assertEqual(result["counts"]["correct"], 1)
            self.assertEqual(result["counts"]["uncertain"], 1)
            with pymupdf.open(root / "Report Card" / "Weekly" / "2026-12-06.pdf") as pdf:
                self.assertIn("Uncertain questions are not graded", pdf[0].get_text())


if __name__ == "__main__":
    unittest.main()
