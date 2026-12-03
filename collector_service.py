"""Launchd entry point for resumable Telegram catch-up without overlap."""

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from telegram_collector import DEFAULT_ROOT, collect


def tick(import_root: Path) -> dict:
    """Run one catch-up pass, or visibly skip when another pass owns the lock."""
    return asyncio.run(collect(SimpleNamespace(output=import_root, limit=0, discover=False)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--import-root", type=Path, default=DEFAULT_ROOT)
    args = parser.parse_args()
    print(json.dumps(tick(args.import_root), indent=2))
