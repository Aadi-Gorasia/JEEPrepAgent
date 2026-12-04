# JEEPrepAgent

JEEPrepAgent is a private, local-first JEE study workflow. It collects
coursework from the student's already-authorized BT Telegram chats, preserves
the original material and its provenance locally, and turns new homework into
a small daily iPad-ready packet. It does **not** send Telegram messages, share
study files, or upload the archive to a third party.

This repository contains automation code only. Telegram credentials, Telethon
sessions, imported coursework, generated packets, completed work, reports, and
answer keys are deliberately excluded from Git.

## What it does

1. **Imports coursework locally.** `telegram_collector.py` reads configured BT
   chats by stable IDs, downloads relevant material, retains captions and
   text-only homework, extracts PDF text where practical, classifies material
   as homework, lecture notes, solutions, tests, admin, or Review, and records
   message-level provenance in a resumable SQLite manifest.
2. **Keeps the source archive intact.** The archive lives at
   `/Users/aadigorasia/Study/JEE Prep/BT Telegram Import`. Checkpoints make
   historical import and later catch-up idempotent; hashes prevent repeated
   copies from being counted as unique PDFs. Protected, skipped, duplicate, and
   failed records remain visible in the manifest.
3. **Prepares daily work.** The installed workflow uses `study_workflow.py`.
   The new `nightly_service.py` pipeline uses local Ollama planner, source
   linker, and page locator roles. Work dated before 2026-12-04 is backlog,
   limited to one task on a light day; current homework has priority. It keeps
   a local immutable baseline and never alters sources.
4. **Supports an iPad loop.** Only the current packet, its empty `Done` folder,
   and report cards live in iCloud Drive. The student annotates the packet on
   iPad and saves the completed copy as `Done/Homework Packet.pdf`.
5. **Reviews cautiously.** The new pipeline uses a local vision observer,
   independent solver, and verifier. It marks the packet complete only when
   every assigned question has a verified crop and legible attempt. Unresolved
   assignments remain visible as needing review. Solver disagreements are
   reported as uncertain; model judgments are not guaranteed grades.

## Storage and privacy boundaries

| Location | Contents | Policy |
| --- | --- | --- |
| `/Users/aadigorasia/Study/JEE Prep/BT Telegram Import` | Full Telegram archive, manifest, checkpoints, provenance | Local-only; never iCloud or Git |
| `~/Library/Application Support/JEEStudyAgent/` | Telegram API configuration and session | Private permissions; never iCloud or Git |
| `~/Library/Mobile Documents/com~apple~CloudDocs/JEE Prep Workflow/` | Daily packet, empty `Done` folder, completed packet, report cards | iPad-facing workflow only; no source archive, secrets, or bulk downloads |
| This repository | Source and tests | Code only; safe to push publicly |

`Study/JEE Prep` is a normal local directory, not an iCloud-synced archive.
The workflow folder above is the intentionally limited iCloud surface.

### Sample Mathematics packet

After all four Telegram histories have reconciled and no message is marked failed, the 15-minute workflow job creates a one-time backlog example at `JEE Prep Workflow/Sample Packets/Mathematics/Sample Math Homework.pdf`. Its adjacent JSON records the assignment message, original source paths, hashes and page ranges. The sample is separate from dated homework and does not use up the daily backlog allowance. Existing sample PDFs are never overwritten. `Sample Math Homework.status.json` reports a pending match if no trustworthy assignment-to-PDF link is available.

## Components

- `telegram_access.py` — one-time local Telegram authentication, chat binding,
  and read-access probe.
- `telegram_collector.py` — full historical import, incremental catch-up,
  classification, provenance, and deduplication.
- `collector_service.py` — launchd-safe incremental collector entry point.
- `study_workflow.py` — packet generation, cautious review, and Sunday reports.
- `agent_service.py` — lightweight 15-minute workflow scheduler entry point.
- `textbook_index.py` — local page index of the 18 BT textbook modules; leaves
  source PDFs in Downloads.
- `local_pipeline.py` — evidence-bound Ollama planner and one PDF packet.
- `local_review.py`, `local_watcher.py` — local question review, stable-file
  detection, and daily report creation.
- `local_weekly.py` — weekly counts and local model narrative.
- `nightly_service.py` — candidate replacement for the installed workflow job.
- `test_*.py` — synthetic tests; no Telegram access or model inference needed.

## Telegram scope

The private configuration binds the four accessible C28 Aundh Afternoon
Wizards BT dialogs by stable numeric IDs, rather than by mutable titles. The
collector only reads those configured chats. It never posts, reacts, edits, or
otherwise changes Telegram content.

To bootstrap a new local session (do not put credentials in this repository):

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python telegram_access.py auth
.venv/bin/python telegram_access.py bind
.venv/bin/python telegram_access.py probe
```

The API ID, API hash, sign-in code, and optional two-step password are entered
only in local prompts.

## Daily workflow

At 02:00 IST, the scheduler prepares an idempotent packet in:

```text
~/Library/Mobile Documents/com~apple~CloudDocs/JEE Prep Workflow/
  Today’s Work/<YYYY-MM-DD>/
    Homework Packet.pdf       # original; preserved
    Done/                     # initially empty
```

On iPad, annotate the packet and save the result exactly as:

```text
Today’s Work/<YYYY-MM-DD>/Done/Homework Packet.pdf
```

The original `Homework Packet.pdf` must remain in place. Completed work is
reviewed on a later lightweight scheduler tick. Sunday summaries identify
completed, missing, pending, and uncertain work; they do not invent grades.

### New local pipeline status

The new modules are code and tests, not yet the installed launchd job. A real
Ollama pilot from the imported archive created a 15-page Chemistry DPP packet
with one backlog task. It could not verify exact question boundaries for that
DPP, so automatic completion and grading abstain. Handwriting accuracy needs
a benchmark against annotated work before automatic verdicts can be trusted.
Model calls use `127.0.0.1:11434`; coursework is not sent to a remote AI API.

Once installed, run `nightly_service.py` every 15 minutes. Planning starts at
02:00 IST; stable work is checked from 21:00 to 05:00, and Monday's run creates
Sunday's weekly report. The textbook index belongs in the local
`Study/JEE Prep/Workflow State` folder, never in Git or iCloud.
`install_mac.py` checks the import and 18-module index without changes by
default. Its `--apply` mode backs up the existing workflow plist, copies the
index, replaces only that launchd job, and restores the old job if bootstrap
fails. The separate Telegram collector job is left running.

### One-time Mathematics sample

After the complete four-chat Telegram baseline has reconciled, the workflow
creates one clearly marked backlog sample at:

```text
~/Library/Mobile Documents/com~apple~CloudDocs/JEE Prep Workflow/
  Sample Packets/Mathematics/
    Sample Math Homework.pdf
    Sample Math Homework.json
    Sample Math Homework.status.json
```

It is not a daily plan and is never counted as planned homework. The gate
requires at least `active=109`, `active_chat=659`, `older_1=492`, and
`older_2=561` manifest records, with zero `failed` records. The agent reads a
short SQLite/WAL snapshot on each 15-minute tick; a locked or incomplete
snapshot is a retry, not a completion signal.

The sample contains no inferred textbook references. It uses only a readable,
bounded (at most 20 source pages) Mathematics PDF with the original assignment
text and Telegram provenance. A narrowly scoped exception permits an explicit
same-chat adjacent instruction such as “solve above two sheets”: the linked
non-solution PDFs must be among the three immediately preceding message IDs,
readable, named consistently, and stay within the two-PDF/20-page bound. The sidecar records both assignment
and source message IDs, dates, page ranges, hashes, and original local paths.
If no trustworthy match exists, `Sample Math Homework.status.json` reports a
visible pending reason and the next tick retries. Existing sample files are
never overwritten, so annotations remain safe.

## Scheduling and reliability

Two per-user launchd agents are installed on this Mac:

| Agent | Schedule | Responsibility |
| --- | --- | --- |
| `com.aadigorasia.jeeprepagent.collector` | Every 15 minutes, plus 01:45 IST | Incremental Telegram catch-up before daily planning and after wake/evening posts |
| `com.aadigorasia.jeeprepagent.workflow` | Every 15 minutes; planning occurs at 02:00 IST | Packet creation, completed-packet detection, and Sunday reporting |

### Local status dashboard

The private dashboard runs only on this Mac at [http://127.0.0.1:8765](http://127.0.0.1:8765). It shows the collector and workflow agent state, last exit code, Telegram reconciliation, local model readiness, sample state, daily packets, `Done` copies, reports, and carried-forward `Working` days. It is bound to `127.0.0.1`, so it is not exposed on the local network or internet.

The collector has a non-blocking import lock. If a full import is running, or
the Telethon session database is already locked, it logs JSON with
`"status": "busy"`, exits successfully, and retries at the next interval. It
therefore does not overlap the long-running importer or open a second Telegram
session. Logs are readable at:

```text
~/Library/Logs/JEEPrepAgent/collector-service.log
~/Library/Logs/JEEPrepAgent/collector-service.error.log
~/Library/Logs/JEEPrepAgent/agent-service.log
~/Library/Logs/JEEPrepAgent/agent-service.error.log
```

## Local review runtime

The optional local runtime is the Homebrew Ollama service, bound only to
`127.0.0.1:11434`. `gemma4:12b-mlx` reports a vision capability through
`/api/show`, but that only confirms runtime metadata—not handwriting accuracy.
Heavy vision work is deferred while Telegram import is active. If the runtime
is unavailable, completed work is recorded as `check_pending` and retried
visibly; it is never represented as a completed review.

Run the controlled vision check only while collection is idle:

```sh
brew services start ollama
.venv/bin/python study_workflow.py vision-self-test
```

Even after that check, keyless pages receive observation only, not grading.

## Answer-key evidence

`answer_keys.json` must explicitly associate each source page with the exact
answer-key page. Path-only or whole-PDF mappings are rejected because a PDF can
be reordered or contain unrelated questions.

```json
{
  "-100123:45": {
    "pages": {
      "1": {"key_path": "/local/keys.pdf", "key_page": 7},
      "2": {
        "key_path": "/local/keys.pdf",
        "key_page": 3,
        "source_question_id": "Q12",
        "key_question_id": "Q12"
      }
    }
  }
}
```

Absent explicit evidence, the system may record a handwriting transcription
and legibility observation, but assessment remains `uncertain`.

## Development

```sh
.venv/bin/python -m unittest -v
```

Tests use synthetic data and do not download coursework, contact Telegram, or
load the local vision model.
