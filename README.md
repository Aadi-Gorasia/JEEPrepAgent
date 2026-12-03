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

## Collection and workflow

`telegram_collector.py` reads configured stable chat IDs, resumes from
per-chat SQLite checkpoints, records provenance, and stores the complete local
import in `/Users/aadigorasia/Study/JEE Prep/BT Telegram Import`. It keeps
duplicates, protected media, skipped media, and failures explicit in its
manifest; it never sends Telegram messages.

`study_workflow.py` builds idempotent daily homework packets at 02:00 IST,
keeps a bounded pre-2026-12-04 backlog, and makes report cards only when there
is explicit answer-key evidence. The local originals and manifest stay in the
archive. Only these workflow-facing artifacts use iCloud Drive so they can be
opened on an iPad:

- `~/Library/Mobile Documents/com~apple~CloudDocs/JEE Prep Workflow/Today’s Work`
- `~/Library/Mobile Documents/com~apple~CloudDocs/JEE Prep Workflow/Report Card`

The collector, configuration, Telegram session, source PDFs, and bulk archive
must never be copied into iCloud or Git. `vision-self-test` performs a
controlled local image-input check before handwriting review is enabled; model
feedback remains provisional and cannot label work correct without a linked,
matching answer-key page.

On an iPad, annotate the daily `Homework Packet.pdf` in `Today’s Work/<date>`
and save the completed copy exactly as `Done/Homework Packet.pdf` beside it.
The original packet is preserved unchanged.

## Local scheduler

The user LaunchAgent `com.aadigorasia.jeeprepagent.workflow` runs
`agent_service.py` every 15 minutes. It is armed to prepare the first packet at
02:00 Asia/Kolkata on 2026-12-04 and records normal output in
`~/Library/Logs/JEEPrepAgent/agent-service.log`. If a completed packet is
present but the local model is unavailable, the tick records `check_pending`
and retries on the next interval; it does not report a completed review.

`com.aadigorasia.jeeprepagent.collector` is a separate 15-minute incremental
collector job, with an additional 01:45 IST trigger before packet planning.
It runs before new work is planned and catches up after wake. The collector
uses a non-blocking import lock and handles a locked Telethon session by
logging a JSON `status: busy` result, then retrying at the next interval. It
never overlaps the full import or opens a second Telegram session.

## Ollama readiness

The official Homebrew `ollama` user service provides the local runtime and
must listen only on `127.0.0.1:11434`. Its readiness checks are metadata-only:

```sh
brew services start ollama
curl http://127.0.0.1:11434/api/show -d '{"model":"gemma4:12b-mlx"}'
```

`gemma4:12b-mlx` currently reports the `vision` capability through that API.
This establishes runtime availability, not handwriting accuracy. Run
`study_workflow.py vision-self-test` only when collection is idle; even then,
handwriting feedback remains provisional and requires explicit answer-key
evidence before it can receive a correctness label.

For grading, `answer_keys.json` must map every packet source page to the exact
key page; a source-ID-to-PDF-path mapping is rejected. For example:

```json
{
  "-100123:45": {
    "pages": {
      "1": {"key_path": "/local/keys.pdf", "key_page": 7},
      "2": {"key_path": "/local/keys.pdf", "key_page": 3,
             "source_question_id": "Q12", "key_question_id": "Q12"}
    }
  }
}
```

Without an explicit page mapping (or matching verified question identifiers),
the page is recorded as `uncertain` and cannot receive a correctness label.
When the local model is available, it may still transcribe the newly added
handwriting and describe legibility/what appears attempted; this keyless
observation is kept separate from grading in the daily JSON and PDF report.
