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
3. **Prepares daily work.** `nightly_service.py` uses local Ollama planner,
   source linker, and page locator roles. Work dated before 2026-12-04 is backlog,
   limited to one task on a light day; current homework has priority. It keeps
   a local immutable baseline and never alters sources.
   Each Telegram catch-up also checks new files and nearby captions for personal
   class timetables, records dated class/test events, and feeds them plus explicit
   Telegram test notices and the student's 03:00–06:00 IST study window to the
   planner. The optional 60-minute evening window is retained as optional; other
   times are blocked.
4. **Supports an iPad loop.** Packets, `Done` and `Working` copies, and reports
   live in `~/Study/JEE Prep/Workflow` on the Mac. The dashboard serves PDFs
   directly to the iPad over Tailscale, so new packets do not consume iCloud
   storage. Annotated copies are reviewed locally and routed to the right folder.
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
| `~/Study/JEE Prep/Workflow/` | Daily packet, `Done` and `Working` copies, report cards | Local Mac storage; PDFs are served to iPad over Tailscale |
| This repository | Source and tests | Code only; safe to push publicly |

`Study/JEE Prep` is a normal local directory, not an iCloud-synced archive.
The previous iCloud workflow copy is retained as a backup; new workflow files
are written only to the local folder.

### Sample Mathematics packet

After all four Telegram histories have reconciled and no message is marked failed, the 15-minute workflow job creates a one-time backlog example at `Workflow/Sample Packets/Mathematics/Sample Math Homework.pdf`. Its adjacent JSON records the assignment message, original source paths, hashes and page ranges. The sample is separate from dated homework and does not use up the daily backlog allowance. Existing sample PDFs are never overwritten. `Sample Math Homework.status.json` reports a pending match if no trustworthy assignment-to-PDF link is available.

## Components

- `telegram_access.py` — one-time local Telegram authentication, chat binding,
  and read-access probe.
- `telegram_collector.py` — full historical import, incremental catch-up,
  classification, provenance, and deduplication.
- `collector_service.py` — launchd-safe incremental collector entry point.
- `study_workflow.py` — packet generation, cautious review, and Sunday reports.
- `agent_service.py` — legacy workflow scheduler; it must not be the installed job.
- `textbook_index.py` — local page index of the 18 BT textbook modules; leaves
  source PDFs in `~/Study/JEE Prep/Modules`.
- `local_pipeline.py` — evidence-bound Ollama planner and one PDF packet.
- `local_review.py`, `local_watcher.py` — local question review, stable-file
  detection, and daily report creation.
- `local_weekly.py` — weekly counts and local model narrative.
- `nightly_service.py` — installed workflow scheduler and local-model packet pipeline.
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

The planner starts at 20:00 IST and retries every 15 minutes, writing the next day's packet to the Mac's local workflow folder:

```text
~/Study/JEE Prep/Workflow/
  Today’s Work/<YYYY-MM-DD>/
    Homework Packet.pdf       # original; preserved
    Done/                     # initially empty
```

On iPad, open the packet from the Tailscale dashboard. After annotating it, use **Send marked PDF back** to upload the PDF directly to the Mac.

The original `Homework Packet.pdf` remains in place while work is reviewed.
Completed questions with a legible, evidence-backed `correct` or `incorrect`
verdict are filed under `Done`. Partial and uncertain questions stay in
`Working/<date>/Homework Packet.pdf` so the work can be resumed there. A nightly
report is published at 23:00 IST, including a clear no-submission report when
no annotation was received. Weekly reports are prepared Monday morning from
the prior Monday-to-Sunday evidence. Uncertain handwriting is not graded.
Model calls use `127.0.0.1:11434`; coursework is not sent to a remote AI API.

At 20:00 IST the planner starts the next day's packet early. It retries failed
or incomplete packets on later checks and returns quickly once a valid packet
exists. A separate review agent checks the current packet at 23:00, retries
through the night for stable iPad edits, and writes the weekly report Monday at
05:00. Review/model work cannot hold the planner's launchd job or Ollama lock
for hours. The textbook index belongs in the local `Study/JEE Prep/Workflow
State` folder, never in Git or iCloud.
`install_mac.py` checks the import and 18-module index without changes by
default. Its `--apply` mode backs up the planner and review plists, copies the
index, installs both jobs, and restores the old jobs if bootstrap fails. The
separate Telegram collector job is left running.

### One-time Mathematics sample

After the complete four-chat Telegram baseline has reconciled, the workflow
creates one clearly marked backlog sample at:

```text
~/Study/JEE Prep/Workflow/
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

Three per-user launchd agents are installed on this Mac:

| Agent | Schedule | Responsibility |
| --- | --- | --- |
| `com.aadigorasia.jeeprepagent.collector` | Every 15 minutes, plus 01:45 IST | Incremental Telegram catch-up before daily planning and after wake/evening posts |
| `com.aadigorasia.jeeprepagent.workflow` | Every 15 minutes; prepares tomorrow from 20:00 IST | Indexing and packet generation/retries only |
| `com.aadigorasia.jeeprepagent.review` | Every 15 minutes; daily review window starts at 23:00 IST; weekly report Monday 05:00 | Stable iPad submission review and daily/weekly reports |

### Local status dashboard

The private dashboard is served from the Mac at [http://100.110.236.62:8765](http://100.110.236.62:8765) over Tailscale. On the iPad, Tailscale must be connected and the Mac must be awake; plug the Mac in for continuous access. Collector, planner, and review jobs inhibit idle sleep only while each job is running, so routine automation can finish without keeping the Mac awake on battery all day. The always-on helper prevents sleep while the Mac is on AC power. The dashboard shows the full Monday-to-Sunday timetable, collector and workflow state, Telegram reconciliation, local model readiness, packet history, reports, and carried-forward `Working` days. Its study assistant gets the current indexed homework, backlog, timetable, tests, and packet manifests. Exact backlog counts come from the local records; open-ended study questions go to the local Ollama model. The subject-focus controls can prioritize a subject while keeping normal coverage, or request a single-subject packet; both require approval and are applied by the planner only before packet generation. The dashboard listens only on the Mac's Tailscale address, not on the public internet.

### Daily packet generation: behavior and observed limits

The planner reads the local Telegram import manifest and homework text, the
module page index, prior packet manifests and asked-question ledger, timetable
events, test notices, and the student's available study windows. It ranks
current homework, backlog, upcoming tests, and revision candidates, then
selects source pages and renders question crops into a dated packet with a
cover, working space, and a separate answer-key location. Question IDs are
derived from source hash, page, and question label and compared with history
before selection. It aims for at least 20 questions in each subject; when a
chapter-matched DPP or archive sheet is scarce, the current code can fill the
subject minimum with unasked module questions and records a warning. This is a
known mismatch with the intended balanced module-plus-DPP policy: the real
2026-12-15 packet had 20 Physics module questions and no matched DPP/archive
questions, Chemistry had 14 module plus 6 DPP questions, and Mathematics had
11 module plus 9 DPP questions. A packet can currently be published despite
such a source-mix warning and despite some pending source-map checks. Therefore
the 20-per-subject count and duplicate ledger are useful checks, but they are
not proof that every question is correctly mapped, module/DPP work is balanced,
or every crop boundary is correct. The renderer targets four question cards
per page with room to work, but dense pages and image quality still need wider
review on actual iPad annotations. Answer keys are written separately, but
solution correctness has not been benchmarked broadly.

### Preventing repeated questions

The generator builds a stable question ID from the source PDF's SHA-256 hash,
printed page, and printed question number. Before selecting any module, DPP,
or archive question, it checks this ID against every prior packet manifest and
`Planning/Asked Questions.json`. Existing packets are reconciled into that
ledger automatically. The dashboard shows the latest assigned question IDs
with their day and source page. If all matching source questions have already
been assigned, the generator omits them and blocks publication when the
remaining fresh questions do not meet packet quality requirements; it does
not silently recycle old questions.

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

### What is still unresolved or unproven

This repository contains a working local pipeline, not a guarantee of
unattended daily delivery. On 2026-12-15 a real packet was generated and served
from the dashboard (60 questions, 20 per subject, 16 pages), the collector
completed a run, the dashboard and packet endpoints returned successfully over
Tailscale, and 23 targeted tests passed. The same packet exposed the source-mix
and source-mapping limitations above. One passing run and synthetic tests do
not establish that the entire workflow will finish every day. The collector
previously remained alive for more than 13 hours while Telegram connections
timed out and held its session/import lock. It has since been changed to use
bounded batches, shorter Telegram retry settings, resumable checkpoints, and
a 12-minute run budget; that change passed targeted tests and the next live
run exited cleanly, but a long outage/recovery cycle and repeated scheduled
catch-up have not yet been observed over several days. Packet generation,
nightly review, folder routing, answer-key generation, and weekly report
generation have not all been demonstrated as one complete cycle using real
submitted iPad work. Handwriting recognition and grading still need a
representative benchmark; uncertain work must not be treated as reliably
graded. Question matching can remain uncertain when assignment text is
ambiguous, a source PDF is scanned or low quality, or a page has multiple
questions; the current quality gate did not block every such case in the real
packet. The question-history scheme needs adversarial validation against
renamed or reordered PDFs, alternate page labels, and repeated questions
embedded in different sheets. Test-date and timetable parsing has found real
files, but correct interpretation of every timetable revision, class code,
changed test notice, and date conflict has not been proven. The planner's time
estimates, seven-day test-revision ramp, backlog rate, weak-topic adaptation,
and spaced-revision loop need comparison against actual solved work and
available study time. Dashboard actions and approval queues have unit coverage,
but their full effect on later packets has not been observed end to end.
LaunchAgents can run only while the Mac is powered and awake; collector,
planner, and review inhibit idle sleep during their own runs, while continuous
dashboard availability still depends on the Mac staying awake and networked.
Tailscale must be connected on both devices. Ollama is local and removes the
need for this chat, but model availability, response quality, memory pressure,
and long-running inference remain machine-dependent; failures should be shown
instead of implying that a packet was created. Before calling the service
dependable, it needs a multi-day unattended run with recorded job outcomes,
proof that published packets meet the intended source-mix and mapping rules,
and a complete real submission-to-review-to-report-to-next-plan cycle.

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

### Deploy the workflow update to the installed Mac checkout

Run this from Terminal when the installed checkout is outside the current
editor workspace. The update copies the runtime changes, reinstalls the
collector, planner, and review LaunchAgents, and reloads the dashboard. Study
folders are outside the copy targets.

```zsh
jee_source="$HOME/Documents/ChatGPT/jee/JEEPrepAgent"
jee_live="$HOME/Projects/Code/JEEPrepAgent"
(
  cd "$jee_source" &&
  cp dashboard_server.py install_mac.py local_ollama.py local_pipeline.py \
    local_schedule.py local_watcher.py local_weekly.py nightly_service.py \
    study_workflow.py "$jee_live/" &&
  cp dashboard/index.html "$jee_live/dashboard/index.html" &&
  "$jee_live/.venv/bin/python" "$jee_live/install_mac.py" --apply &&
  launchctl kickstart -k "gui/$(id -u)/com.aadigorasia.jeeprepagent.dashboard"
)
```

On a Mac set to India time, the planner checks every 15 minutes and begins
tomorrow's packet from 20:00. The independent review agent checks from 23:00
through 05:00 and creates the weekly report Monday at 05:00. Periodic checks
handle late iCloud edits and retry packet generation. The estimate starts at three minutes per question and excludes any
known class or test overlap. Confirm an optional evening start in the dashboard
to include that hour in the day's budget.

Work that has verified questions but only partial attempts receives feedback
under `Report Card/Daily` and moves to `Working`. A packet moves to `Done`
only after every assigned region has a legible, evidenced, resolved verdict;
explicitly unfinished notes override a model's accidental `correct` verdict.
The answer
sheet under `Answer Keys` includes the answers where the local solver and
verifier agreed during review. The resulting verdicts feed future practice.
Legacy packets without a verified, unedited baseline require manual review.
