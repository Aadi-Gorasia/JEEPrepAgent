import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from nightly_service import tick


class NightlyServiceTests(unittest.TestCase):
    def test_after_two_plans_once_without_touching_user_packet(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"; state.mkdir()
            (state / "index_complete.json").write_text("{}")
            (state / "textbook_index.sqlite3").write_bytes(b"index")
            workflow = root / "workflow"
            with patch("nightly_service.build_daily_packet", return_value={"state": "existing"}) as plan:
                result = tick(datetime.fromisoformat("2026-12-05T02:15:00+05:30"),
                              import_root=root, state_root=state, workflow_root=workflow,
                              roles=object(), client=object())
            self.assertEqual(result["actions"][0]["plan"]["state"], "existing")
            self.assertEqual(plan.call_count, 1)

    def test_night_watcher_fails_closed_without_vision(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"; state.mkdir()
            (state / "index_complete.json").write_text("{}")
            (state / "textbook_index.sqlite3").write_bytes(b"index")
            work = root / "workflow" / "Today’s Work" / "2026-12-04"
            work.mkdir(parents=True)
            (work / "Homework Packet.pdf").write_bytes(b"existing user file")
            with patch("nightly_service.tiny_vision_test", side_effect=RuntimeError("model offline")), \
                 patch("nightly_service.watch_day", return_value={"state": "pending_vision"}) as watch, \
                 patch("nightly_service.build_daily_packet", return_value={"state": "existing"}):
                result = tick(datetime.fromisoformat("2026-12-05T02:15:00+05:30"),
                              import_root=root, state_root=state, workflow_root=root / "workflow",
                              roles=object(), client=object())
            self.assertEqual(watch.call_args.kwargs["vision_ready"], False)
            self.assertIn("pending_vision", json.dumps(result))
            self.assertEqual((work / "Homework Packet.pdf").read_bytes(), b"existing user file")


if __name__ == "__main__":
    unittest.main()
