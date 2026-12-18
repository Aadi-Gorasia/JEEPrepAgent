"""Independent local planner and review entry points for launchd."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path

from local_ollama import OllamaClient, tiny_vision_test
from local_pipeline import OllamaRoles, build_daily_packet
from local_watcher import watch_day
from local_weekly import weekly_report
from study_workflow import (DEFAULT_ROOT, WORKFLOW_ROOT, IST, managed_packet_for_day,
                            save_atomic)
from textbook_index import MODULES, build_index

DOWNLOADS = DEFAULT_ROOT.parent / "Modules"
STATE_ROOT = DEFAULT_ROOT.parent / "Workflow State"
INDEX = STATE_ROOT / "textbook_index.sqlite3"


def _vision_ready(state_root: Path, now: datetime, client: OllamaClient) -> tuple[bool, str]:
    path = state_root / "vision_status.json"
    if path.is_file():
        try:
            prior = json.loads(path.read_text())
            if prior.get("model") == "gemma4:12b-mlx" and prior.get("ready") is True and \
                    (now - datetime.fromisoformat(prior["checked_at"])).total_seconds() < 7 * 86400:
                return True, "cached real image test"
        except (OSError, ValueError, KeyError, TypeError):
            pass
    try:
        result = tiny_vision_test(client)
        ready, reason = bool(result["ready"]), str(result)
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        ready, reason = False, f"{type(exc).__name__}: {exc}"
    save_atomic(path, json.dumps({"checked_at": now.isoformat(), "model": "gemma4:12b-mlx",
                                  "ready": ready, "reason": reason}, indent=2).encode())
    return ready, reason


def _status(state_root: Path, now: datetime, actions: list[dict], job: str, *,
            state: str | None = None, stage: str | None = None,
            day: str | None = None) -> dict:
    if state is None:
        pending = any(any(key.endswith("_pending") for key in action) or
                      (isinstance(action.get("plan"), dict) and
                       str(action["plan"].get("state", "")).startswith("pending"))
                      for action in actions)
        state = "attention" if pending else "complete"
    status = {"at": now.isoformat(), "job": job, "state": state, "actions": actions}
    if stage:
        status["stage"] = stage
    if day:
        status["day"] = day
    save_atomic(state_root / f"{job}_status.json", json.dumps(status, indent=2, ensure_ascii=False).encode())
    # Publish the active stage immediately so the dashboard does not appear idle
    # while local model inference and PDF verification are still running.
    save_atomic(state_root / "service_status.json", json.dumps(status, indent=2, ensure_ascii=False).encode())
    return status


def tick(now: datetime, *, import_root: Path = DEFAULT_ROOT,
         workflow_root: Path = WORKFLOW_ROOT,
         state_root: Path = STATE_ROOT, downloads_root: Path = DOWNLOADS,
         roles=None, client=None) -> dict:
    """Run one planner tick without racing another launchd/dashboard trigger."""
    state_root.mkdir(parents=True, exist_ok=True)
    lock_path = state_root / "planner_run.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"job": "planner", "state": "already_running",
                    "reason": "Another planner run owns the local build lock."}
        return _tick_unlocked(now, import_root=import_root,
                              workflow_root=workflow_root, state_root=state_root,
                              downloads_root=downloads_root, roles=roles, client=client)
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def requested_packet(day: date, *, workflow_root: Path = WORKFLOW_ROOT,
                     state_root: Path = STATE_ROOT, import_root: Path = DEFAULT_ROOT) -> dict:
    """Serialize dashboard requests with the scheduled planner."""
    state_root.mkdir(parents=True, exist_ok=True)
    fd = os.open(state_root / "planner_run.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "pending_busy", "reason": "A packet build is already running. Try again after it finishes."}
        return build_daily_packet(import_root, day, workflow_root,
                                  state_root / "textbook_index.sqlite3", OllamaRoles(),
                                  archive_root=state_root)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _tick_unlocked(now: datetime, *, import_root: Path = DEFAULT_ROOT,
         workflow_root: Path = WORKFLOW_ROOT,
         state_root: Path = STATE_ROOT, downloads_root: Path = DOWNLOADS,
         roles=None, client=None) -> dict:
    """Index and plan only. Never wait on review or report generation."""
    now = now.astimezone(IST)
    actions = []
    state_root.mkdir(parents=True, exist_ok=True)
    _status(state_root, now, actions, "planner", state="running", stage="Starting the local planner")
    index_path = state_root / "textbook_index.sqlite3"
    if not index_path.is_file() or not (state_root / "index_complete.json").is_file():
        _status(state_root, now, actions, "planner", state="running", stage="Indexing module PDFs")
        result = build_index(downloads_root, index_path)
        expected = sum(map(len, MODULES.values()))
        if not result["errors"] and not result["missing"] and \
                len(result["indexed"]) + len(result["unchanged"]) == expected:
            save_atomic(state_root / "index_complete.json", json.dumps(result, indent=2).encode())
        actions.append({"textbook_index": {"ready": (state_root / "index_complete.json").is_file(),
                                           "missing": result["missing"], "errors": result["errors"]}})
    if not (state_root / "index_complete.json").is_file():
        return _status(state_root, now, actions + [{"plan_pending": "Module index is incomplete"}], "planner")

    # Build tomorrow in the evening. If a scheduled build failed or the Mac
    # slept through it, also recover today's missing packet on the next tick.
    # The former overnight-only window left a missed packet unavailable all day.
    current = workflow_root / "Today’s Work" / now.date().isoformat()
    current_available = any((folder / "Homework Packet.pdf").is_file()
                            for folder in (current, current / "Done",
                                           workflow_root / "Working" / now.date().isoformat()))
    in_build_window = (now.time() >= time(20) or now.time() < time(6)
                       or not current_available)
    if in_build_window:
        # Recover a missing current packet first, even during the evening.
        # The following tick will then prepare tomorrow's packet.
        planning_day = (now.date() + timedelta(days=1)
                        if current_available and now.time() >= time(20) else now.date())
        _status(state_root, now, actions, "planner", state="running",
                stage="Matching homework, verifying questions, and assembling the PDF",
                day=planning_day.isoformat())
        try:
            planned = build_daily_packet(import_root, planning_day, workflow_root,
                                         index_path, roles or OllamaRoles(), archive_root=state_root)
            actions.append({"plan": planned, "day": planning_day.isoformat()})
        except (OSError, RuntimeError, ValueError, KeyError, TimeoutError) as exc:
            day_root = workflow_root / "Today’s Work" / planning_day.isoformat()
            day_root.mkdir(parents=True, exist_ok=True)
            status_file = day_root / "Read Me - Packet Status.txt"
            save_atomic(status_file, (
                f"{planning_day.isoformat()} packet could not be generated.\n\n"
                f"The local workflow stopped at {type(exc).__name__}: {exc}\n\n"
                "Use Dashboard → Check now to retry after the local service is available.\n"
            ).encode())
            actions.append({"plan_pending": f"{type(exc).__name__}: {exc}", "day": planning_day.isoformat()})
        except Exception as exc:
            # An unexpected PDF/parser error must still be visible and must not
            # stop launchd's next 15-minute retry from attempting the packet.
            day_root = workflow_root / "Today’s Work" / planning_day.isoformat()
            day_root.mkdir(parents=True, exist_ok=True)
            status_file = day_root / "Read Me - Packet Status.txt"
            save_atomic(status_file, (
                f"{planning_day.isoformat()} packet could not be generated.\n\n"
                f"The local workflow stopped at {type(exc).__name__}: {exc}\n\n"
                "The local service will retry automatically. Open Dashboard → Check now only if you want to retry immediately.\n"
            ).encode())
            actions.append({"plan_pending": f"Unexpected {type(exc).__name__}: {exc}",
                            "day": planning_day.isoformat()})
    else:
        # A completed tick outside the build window must never mask a missing
        # packet for the current study day.
        expected = workflow_root / "Today’s Work" / now.date().isoformat()
        packet = expected / "Homework Packet.pdf"
        if not packet.is_file() and not (expected / "Done" / packet.name).is_file():
            actions.append({"plan_pending": "Today's packet is missing; waiting for the evening build window.",
                            "day": now.date().isoformat()})
    return _status(state_root, now, actions, "planner")


def review_tick(now: datetime, *, workflow_root: Path = WORKFLOW_ROOT,
                state_root: Path = STATE_ROOT, roles=None, client=None,
                day_to_review: date | None = None) -> dict:
    """Review one packet only; report generation cannot block the planner."""
    now = now.astimezone(IST)
    roles = roles or OllamaRoles()
    client = client or OllamaClient()
    state_root.mkdir(parents=True, exist_ok=True)
    actions = []
    if day_to_review is not None:
        review_day = day_to_review
    elif now.time() >= time(23):
        review_day = now.date()
    elif now.time() < time(5):
        # The 00:00–04:45 retries belong to the packet checked at 23:00,
        # which is yesterday once the date rolls over.
        review_day = now.date() - timedelta(days=1)
    else:
        review_day = None
    if review_day is None:
        actions.append({"watch": {"state": "outside_nightly_review_window"}})
    else:
        packet = managed_packet_for_day(workflow_root, review_day)
        if packet.is_file() or (packet.parent / "Done" / packet.name).is_file():
            vision, reason = _vision_ready(state_root, now, client)
            try:
                watched = watch_day(workflow_root, review_day, state_root, now, vision_ready=vision)
                actions.append({"watch": review_day.isoformat(), "result": watched, "vision": reason})
            except (OSError, RuntimeError, ValueError, KeyError, TimeoutError) as exc:
                actions.append({"watch_pending": f"{type(exc).__name__}: {exc}", "day": review_day.isoformat()})
        else:
            actions.append({"watch": review_day.isoformat(), "result": {"state": "missing_packet"}})

    # launchd starts this worker at 05:00 each Monday. Its report scope is
    # deliberately independent from packet review and always ends Sunday.
    if now.weekday() == 0 and now.hour == 5:
        sunday = now.date() - timedelta(days=1)
        target = workflow_root / "Report Card" / "Weekly" / f"{sunday.isoformat()}.json"
        daily = workflow_root / "Report Card" / "Daily"
        newest = max((p.stat().st_mtime for p in daily.glob("*.json")
                      if sunday - timedelta(days=6) <= date.fromisoformat(p.stem) <= sunday), default=0)
        if not target.exists() or not target.with_suffix(".pdf").exists() or target.stat().st_mtime < newest:
            try:
                report = weekly_report(workflow_root, sunday, roles)
                actions.append({"weekly": report["week_end"]})
            except (OSError, RuntimeError, ValueError, KeyError, TimeoutError) as exc:
                actions.append({"weekly_pending": f"{type(exc).__name__}: {exc}"})
    return _status(state_root, now, actions, "review")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--import-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--workflow-root", type=Path, default=WORKFLOW_ROOT)
    parser.add_argument("--state-root", type=Path, default=STATE_ROOT)
    parser.add_argument("--downloads-root", type=Path, default=DOWNLOADS)
    parser.add_argument("--review-only", action="store_true")
    parser.add_argument("--day", type=date.fromisoformat, help="Review this ISO date")
    args = parser.parse_args()
    if args.review_only:
        result = review_tick(datetime.now(IST), workflow_root=args.workflow_root,
                             state_root=args.state_root, day_to_review=args.day)
    else:
        result = tick(datetime.now(IST), import_root=args.import_root,
                      workflow_root=args.workflow_root, state_root=args.state_root,
                      downloads_root=args.downloads_root)
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
