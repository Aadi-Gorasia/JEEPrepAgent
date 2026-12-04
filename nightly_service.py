"""Mac launchd entry point for the fully local nightly JEE workflow."""

from __future__ import annotations

import argparse
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

from local_ollama import OllamaClient, tiny_vision_test
from local_pipeline import OllamaRoles, build_daily_packet
from local_watcher import watch_day
from local_weekly import weekly_report
from study_workflow import DEFAULT_ROOT, ICLOUD_WORKFLOW_ROOT, IST, save_atomic
from textbook_index import MODULES, build_index

DOWNLOADS = Path.home() / "Downloads"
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


def tick(now: datetime, *, import_root: Path = DEFAULT_ROOT,
         workflow_root: Path = ICLOUD_WORKFLOW_ROOT,
         state_root: Path = STATE_ROOT, downloads_root: Path = DOWNLOADS,
         roles=None, client=None) -> dict:
    now = now.astimezone(IST)
    roles = roles or OllamaRoles()
    client = client or OllamaClient()
    actions = []
    # Finish an interrupted index incrementally. No module PDF is copied.
    index_path = state_root / "textbook_index.sqlite3"
    if not index_path.is_file() or not (state_root / "index_complete.json").is_file():
        result = build_index(downloads_root, index_path)
        expected = sum(map(len, MODULES.values()))
        if not result["errors"] and not result["missing"] and \
                len(result["indexed"]) + len(result["unchanged"]) == expected:
            save_atomic(state_root / "index_complete.json", json.dumps(result, indent=2).encode())
        actions.append({"textbook_index": {"ready": (state_root / "index_complete.json").is_file(),
                                           "missing": result["missing"], "errors": result["errors"]}})
    ready = (state_root / "index_complete.json").is_file()
    if ready and now.time() >= time(2):
        try:
            planned = build_daily_packet(import_root, now.date(), workflow_root,
                                         index_path, roles,
                                         archive_root=state_root)
            actions.append({"plan": planned})
        except (OSError, RuntimeError, ValueError, KeyError, TimeoutError) as exc:
            actions.append({"plan_pending": f"{type(exc).__name__}: {exc}"})
    # Heavy image work happens overnight. Existing unverified packets are never
    # silently considered complete.
    yesterday = now.date() - timedelta(days=1)
    if now.time() >= time(21) or now.time() < time(5):
        days_to_check = (now.date(), yesterday) if now.time() >= time(21) else (yesterday,)
        for day in days_to_check:
            packet = workflow_root / "Today’s Work" / day.isoformat() / "Homework Packet.pdf"
            if not packet.is_file():
                continue
            vision, reason = _vision_ready(state_root, now, client)
            watched = watch_day(workflow_root, day, state_root, now, vision_ready=vision)
            actions.append({"watch": day.isoformat(), "result": watched, "vision": reason})
            break
    if now.weekday() == 0:
        sunday = now.date() - timedelta(days=1)
        target = workflow_root / "Report Card" / "Weekly" / f"{sunday.isoformat()}.json"
        daily = workflow_root / "Report Card" / "Daily"
        newest = max((p.stat().st_mtime for p in daily.glob("*.json")
                      if sunday - timedelta(days=6) <= date.fromisoformat(p.stem) <= sunday), default=0)
        if not target.exists() or target.stat().st_mtime < newest:
            try:
                report = weekly_report(workflow_root, sunday, roles)
                actions.append({"weekly": report["week_end"]})
            except (OSError, RuntimeError, ValueError, KeyError, TimeoutError) as exc:
                actions.append({"weekly_pending": f"{type(exc).__name__}: {exc}"})
    status = {"at": now.isoformat(), "actions": actions}
    save_atomic(state_root / "service_status.json", json.dumps(status, indent=2, ensure_ascii=False).encode())
    return status


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--import-root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--workflow-root", type=Path, default=ICLOUD_WORKFLOW_ROOT)
    parser.add_argument("--state-root", type=Path, default=STATE_ROOT)
    parser.add_argument("--downloads-root", type=Path, default=DOWNLOADS)
    args = parser.parse_args()
    print(json.dumps(tick(datetime.now(IST), import_root=args.import_root,
                          workflow_root=args.workflow_root, state_root=args.state_root,
                          downloads_root=args.downloads_root), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
