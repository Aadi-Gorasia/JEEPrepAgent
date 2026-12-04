import sqlite3
import tempfile
import unittest
from pathlib import Path

import pymupdf

from textbook_index import build_index, lookup


class TextbookIndexTests(unittest.TestCase):
    def test_incremental_index_and_candidate_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Downloads"; root.mkdir()
            path = root / "CO24 MATH MODULE 1.pdf"
            doc = pymupdf.open()
            doc.new_page().insert_text((40, 60), "Basic Mathematics and Straight Lines")
            doc.new_page().insert_text((40, 60), "Straight Lines Exercise 2\n3. Find the equation of a line")
            path.write_bytes(doc.tobytes()); doc.close()
            index = Path(tmp) / "textbooks.sqlite3"
            result = build_index(root, index)
            self.assertEqual(result["indexed"], [path.name])
            self.assertEqual(len(result["missing"]), 17)
            candidates = lookup(index, "Mathematics", "straight lines", "exercise 2", [3])
            self.assertEqual(candidates[0]["pdf_page_number"], 2)
            self.assertEqual(candidates[0]["status"], "candidate_unverified")
            self.assertEqual(candidates[0]["question_number_hints"], [3])
            self.assertEqual(len(candidates[0]["source_sha256"]), 64)
            self.assertEqual(build_index(root, index)["unchanged"], [path.name])
            with sqlite3.connect(index) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM pages").fetchone()[0], 2)

    def test_rejects_unsafe_or_unspecified_lookup(self):
        with self.assertRaises(ValueError):
            lookup(Path("unneeded"), "History", "")
        with self.assertRaises(ValueError):
            lookup(Path("unneeded"), "Mathematics", "")


if __name__ == "__main__":
    unittest.main()
