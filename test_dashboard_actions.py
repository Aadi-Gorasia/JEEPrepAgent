import tempfile
import unittest
from pathlib import Path

from dashboard_server import save_adjustment_request


class DashboardActionTests(unittest.TestCase):
    def test_schedule_request_is_stored_pending_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = save_adjustment_request("Move chemistry to tomorrow.", Path(tmp))
            self.assertEqual(result["state"], "pending_approval")
            self.assertTrue((Path(tmp) / "Planning" / "Adjustment Request.json").is_file())


if __name__ == "__main__":
    unittest.main()
