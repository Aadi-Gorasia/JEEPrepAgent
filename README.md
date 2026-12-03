# JEE study agent — Telegram bootstrap

This is the first local component of the study agent. It authenticates a Telegram
user session, binds the three BT groups by their stable chat IDs, and checks
read access. It does not yet import messages, download files, or schedule work.

The source folder contains no Telegram credentials. The API hash and reusable
session are stored only in `~/Library/Application Support/JEEStudyAgent/` with
private file permissions. Do not put that folder in iCloud, Git, or a chat.

## Setup on this Mac

Create your application at https://my.telegram.org/apps using your own Telegram
account. Keep the resulting API ID and API hash on your screen. Then run:

```sh
cd '/Users/aadigorasia/Projects/Code/JEEPrepAgent'
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python telegram_access.py auth
.venv/bin/python telegram_access.py bind
.venv/bin/python telegram_access.py probe
```

Enter the API ID/hash, login code, and optional two-step password only into the
local prompts. If a title has changed or is duplicated, `bind` asks you to pick
the group and confirms all three IDs before saving. The program only reads
Telegram; it does not send messages or modify groups.

## Bound groups

- Active: C28 Aundh Afternoon Wizards (3:30 pm to 7 pm) (New Small bldg, Shambhu Vihar Room 3)
- Older: C28 Aundh Afternoon Wizards (New Small bldg, Shambhu Vihar Room 3)
- Older: C28 Aundh Afternoon Wizards (3:30 pm to 7 pm)(Till 23rd Aug)

The older groups' material dated before 2026-12-04 will enter the backlog
when the collection and planning components are added. The existing 7 GB
`/Users/aadigorasia/Study/JEE Prep` archive is a separate optional practice
source, not a folder to reorganize or automatically assign in full.
