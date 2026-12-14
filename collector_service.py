"""Launchd entry point for resumable Telegram catch-up without overlap."""

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from telegram_collector import DEFAULT_ROOT, collect
from local_schedule import index_timetables


def tick(import_root: Path) -> dict:
    """Catch up Telegram, then index timetable files on every collector pass."""
    # Process a bounded slice; each completed message is committed immediately.
    # This prevents a multi-year archive or unstable Telegram session from
    # holding the session lock all night. The 15-minute launch interval resumes
    # the next slice from its checkpoint.
    try:
        result = asyncio.run(asyncio.wait_for(
            collect(SimpleNamespace(output=import_root, limit=500, discover=False)),
            timeout=12 * 60,
        ))
    except TimeoutError:
        result = {"status": "timed_out", "retryable": True,
                  "reason": "Telegram catch-up exceeded its 12-minute run budget; next pass resumes from checkpoint"}
    # Even a busy Telegram pass should leave the last known schedule intact;
    # only rescan after a successful catch-up or a no-op pass.
    if result.get("status") != "busy":
        result["timetable_scan"] = index_timetables(import_root)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--import-root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()
    print(json.dumps(tick(args.import_root), indent=2))
