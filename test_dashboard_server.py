import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard_server import dashboard_status, day_state


class DashboardTests(unittest.TestCase):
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
            with patch("dashboard_server.launchd_state", return_value={"loaded": True}), \
                 patch("dashboard_server.model_available", return_value=(True, "ready")):
                state = dashboard_status(root, workflow)
            self.assertEqual(state["working_days"], ["2026-12-03"])
            self.assertIn("baseline", state)


if __name__ == "__main__":
    unittest.main()
