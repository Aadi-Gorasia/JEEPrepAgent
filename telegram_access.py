"""Local, read-only Telegram bootstrap for the JEE study agent.

Credentials and the Telegram session live in ~/Library/Application Support,
never inside this source directory or iCloud Drive.
"""

import argparse
import asyncio
import getpass
import json
import os
import re
from pathlib import Path


APP_DIR = Path.home() / "Library" / "Application Support" / "JEEStudyAgent"
CONFIG_PATH = APP_DIR / "telegram.json"
SESSION_PATH = APP_DIR / "telegram"

TARGETS = {
    "active": "C28 Aundh Afternoon Wizards (3:30 pm to 7 pm) (New Small bldg, Shambhu Vihar Room 3)",
    "older_1": "C28 Aundh Afternoon Wizards (New Small bldg, Shambhu Vihar Room 3)",
    "older_2": "C28 Aundh Afternoon Wizards (3:30 pm to 7 pm)(Till 23rd Aug)",
}


def normalized(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip().casefold()


def exact_candidates(dialogs, title: str):
    return [d for d in dialogs if normalized(d.name) == normalized(title)]


def private_dir():
    APP_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(APP_DIR, 0o700)


def save_config(config):
    private_dir()
    temporary = CONFIG_PATH.with_suffix(".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, CONFIG_PATH)
        os.chmod(CONFIG_PATH, 0o600)
    finally:
        temporary.unlink(missing_ok=True)


def load_config():
    if not CONFIG_PATH.exists():
        raise SystemExit("No local Telegram configuration. Run: python telegram_access.py auth")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def credentials():
    if CONFIG_PATH.exists():
        return load_config()
    api_id = int(input("Telegram API ID (from my.telegram.org/apps): ").strip())
    api_hash = getpass.getpass("Telegram API hash (hidden input): ").strip()
    if not api_hash:
        raise SystemExit("API hash is required")
    config = {"api_id": api_id, "api_hash": api_hash, "groups": {}}
    save_config(config)
    return config


async def run(command):
    try:
        from telethon import TelegramClient
    except ImportError as error:
        raise SystemExit("Install dependencies in a virtual environment: pip install -r requirements.txt") from error

    config = credentials() if command == "auth" else load_config()
    private_dir()
    client = TelegramClient(str(SESSION_PATH), config["api_id"], config["api_hash"])
    await client.connect()
    try:
        if not await client.is_user_authorized():
            if command != "auth":
                raise SystemExit("Telegram session expired. Run: python telegram_access.py auth")
            await client.start(
                phone=lambda: input("Your Telegram phone number (local input): ").strip(),
                code_callback=lambda: getpass.getpass("Telegram login code (hidden input): "),
                password=lambda: getpass.getpass("Telegram two-step password, if enabled: "),
            )
        session_file = SESSION_PATH.with_suffix(".session")
        if session_file.exists():
            os.chmod(session_file, 0o600)
        if command == "auth":
            me = await client.get_me()
            print(f"Signed in locally as Telegram account ID {me.id}. Next: bind")
            return
        if command == "bind":
            # Some class spaces are broadcast-style channels rather than groups.
            # Both kinds have stable IDs and can be read by the same client APIs.
            dialogs = [
                d async for d in client.iter_dialogs()
                if d.is_group or d.is_channel
            ]
            if not dialogs:
                raise SystemExit("No group dialogs visible to this account.")
            chosen = {}
            for label, wanted in TARGETS.items():
                matches = exact_candidates(dialogs, wanted)
                if len(matches) == 1:
                    picked = matches[0]
                    print(f"{label}: exact match: {picked.name} [ID {picked.id}]")
                else:
                    print(f"\n{label}: expected {wanted!r}; exact matches: {len(matches)}")
                    options = matches if matches else [d for d in dialogs if "aundh afternoon wizards" in normalized(d.name)]
                    for n, d in enumerate(options, 1):
                        print(f"  {n}. {d.name} [ID {d.id}]")
                    if not options:
                        raise SystemExit("No matching group is visible. Check account membership and group names.")
                    number = int(input("Select the correct group number (0 to stop): "))
                    if number < 1 or number > len(options):
                        raise SystemExit("Stopped without saving bindings.")
                    picked = options[number - 1]
                chosen[label] = {"id": picked.id, "title_at_binding": picked.name}
            ids = [entry["id"] for entry in chosen.values()]
            if len(ids) != len(set(ids)):
                raise SystemExit("Two labels selected the same group. Bindings were not saved.")
            print("\nBound groups:")
            for label, entry in chosen.items():
                print(f"  {label}: {entry['title_at_binding']} [ID {entry['id']}]")
            if input("Save these group bindings? [y/N] ").strip().lower() != "y":
                raise SystemExit("Stopped without saving bindings.")
            config["groups"] = chosen
            save_config(config)
            print("Bindings saved locally. Next: probe")
            return
        if command == "probe":
            groups = config.get("groups", {})
            if set(groups) != set(TARGETS):
                raise SystemExit("Bind all three groups first: python telegram_access.py bind")
            for label, entry in groups.items():
                entity = await client.get_entity(entry["id"])
                latest = [m async for m in client.iter_messages(entity, limit=1)]
                print(f"{label}: {getattr(entity, 'title', '?')} | accessible | latest: {latest[0].date if latest else 'empty'}")
    finally:
        await client.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("auth", "bind", "probe"))
    args = parser.parse_args()
    asyncio.run(run(args.command))


if __name__ == "__main__":
    main()
