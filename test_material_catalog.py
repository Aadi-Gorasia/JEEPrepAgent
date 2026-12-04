import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf

from material_catalog import CATALOG, index_modules


class CatalogTests(unittest.TestCase):
    def test_indexes_modules_and_excludes_solutions(self):
        with tempfile.TemporaryDirectory() as tmp, patch("material_catalog.CATALOG", Path(tmp) / "catalog.json"):
            root = Path(tmp) / "downloads"; root.mkdir()
            for name in ("Physics Module 1.pdf", "Maths Module Solution.pdf"):
                doc = pymupdf.open(); page = doc.new_page(); page.insert_text((30, 50), "Physics\nKinematics\nLaws of Motion")
                (root / name).write_bytes(doc.tobytes()); doc.close()
            result = index_modules(root)
            self.assertEqual(len(result["modules"]), 1)
            self.assertEqual(result["modules"][0]["subject"], "Physics")
            self.assertIn("Kinematics", result["modules"][0]["chapters"])


if __name__ == "__main__":
    unittest.main()
