import json
import plistlib
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

from nightly_service import review_tick, tick


class NightlyServiceTests(unittest.TestCase):
    def test_planner_never_runs_heavy_review(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"; state.mkdir()
            (state / "index_complete.json").write_text("{}")
            (state / "textbook_index.sqlite3").write_bytes(b"index")
            workflow = root / "workflow"
            with patch("nightly_service.build_daily_packet", return_value={"state": "existing"}) as plan, \
                 patch("nightly_service.watch_day") as watch:
                result = tick(datetime.fromisoformat("2026-12-05T02:15:00+05:30"),
                              import_root=root, state_root=state, workflow_root=workflow,
                              roles=object(), client=object())
            self.assertEqual(result["actions"][0]["plan"]["state"], "existing")
            self.assertEqual(plan.call_args.args[1], date(2026, 12, 5))
            watch.assert_not_called()

    def test_planner_prepares_next_day_at_23(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); root.mkdir(exist_ok=True)
            state = root / "state"; state.mkdir()
            (state / "index_complete.json").write_text("{}")
            (state / "textbook_index.sqlite3").write_bytes(b"index")
            with patch("nightly_service.build_daily_packet", return_value={"state": "created"}) as plan:
                tick(datetime.fromisoformat("2026-12-05T23:15:00+05:30"), import_root=root,
                     state_root=state, workflow_root=root / "workflow", roles=object())
            self.assertEqual(plan.call_args.args[1], date(2026, 12, 6))

    def test_review_at_23_and_after_midnight_targets_previous_packet(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); state = root / "state"; state.mkdir()
            workflow = root / "workflow"
            for day in ("2026-12-05", "2026-12-06"):
                packet = workflow / "Today’s Work" / day / "Homework Packet.pdf"
                packet.parent.mkdir(parents=True); packet.write_bytes(b"packet")
            with patch("nightly_service._vision_ready", return_value=(False, "offline")), \
                 patch("nightly_service.watch_day", return_value={"state": "pending_vision"}) as watch:
                review_tick(datetime.fromisoformat("2026-12-05T23:00:00+05:30"),
                            workflow_root=workflow, state_root=state, roles=object(), client=object())
                self.assertEqual(watch.call_args.args[1], date(2026, 12, 5))
                review_tick(datetime.fromisoformat("2026-12-06T00:15:00+05:30"),
                            workflow_root=workflow, state_root=state, roles=object(), client=object())
                self.assertEqual(watch.call_args.args[1], date(2026, 12, 5))

    def test_review_does_not_run_during_study_hours(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); state = root / "state"; state.mkdir()
            with patch("nightly_service.watch_day") as watch:
                result = review_tick(datetime.fromisoformat("2026-12-05T12:00:00+05:30"),
                                     workflow_root=root / "workflow", state_root=state,
                                     roles=object(), client=object())
            watch.assert_not_called()
            self.assertEqual(result["actions"][0]["watch"]["state"], "outside_nightly_review_window")

    def test_planner_and_reviewer_have_separate_launchd_jobs(self):
        from install_mac import planner_plist_data, review_plist_data, collector_plist_data
        planner = plistlib.loads(planner_plist_data(Path("/repo"), Path("/python")))
        review = plistlib.loads(review_plist_data(Path("/repo"), Path("/python")))
        collector = plistlib.loads(collector_plist_data(Path("/repo"), Path("/python")))
        self.assertEqual(planner["StartCalendarInterval"], {"Hour": 20, "Minute": 0})
        self.assertEqual(planner["StartInterval"], 900)
        self.assertEqual(planner["ProgramArguments"][:2], ["/usr/bin/caffeinate", "-i"])
        self.assertEqual(collector["ProgramArguments"][:2], ["/usr/bin/caffeinate", "-i"])
        self.assertEqual(collector["StartCalendarInterval"], {"Hour": 1, "Minute": 45})
        self.assertEqual(review["StartInterval"], 900)
        self.assertEqual(review["ProgramArguments"][:2], ["/usr/bin/caffeinate", "-i"])
        self.assertEqual(review["ProgramArguments"][-1], "--review-only")
        self.assertEqual(len(review["StartCalendarInterval"]), 2)
        daily, weekly = review["StartCalendarInterval"]
        self.assertEqual(daily["Hour"], 23)
        self.assertEqual(weekly["Weekday"], 1)
        self.assertEqual(weekly["Hour"], 5)


if __name__ == "__main__":
    unittest.main()
