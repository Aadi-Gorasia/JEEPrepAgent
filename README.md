# JEEPrepAgent

> **Archived project.** JEEPrepAgent is the earlier local packet workflow. I retired it when I moved the study workflow into [JEE Study Hub](https://github.com/Aadi-Gorasia/JEEStudyHub). The hub brings source indexing, verification, submission tracking, reporting and the local assistant into one workspace. This repository remains available as a record of the earlier implementation.

A local Mac workflow for collecting Telegram coursework, preparing daily JEE
practice PDFs, serving them to an iPad over Tailscale, and reviewing submitted
work. Source files, Telegram credentials, generated packets and reports stay
outside this repository.

## Daily packet path

The scheduled job runs `planner_runner.py`, which starts `nightly_service.py`
with an eight minute limit. The service takes a local lock, reads the timetable
and test notices, and calls the packet builder. `daily_planner.py` selects
source backed questions independently for Physics, Chemistry and Mathematics:
upcoming test chapters, explicitly linked homework, then recent chapter
practice. It checks the question ledger before selecting a source page and
number. It prefers matching practice sheets where readable or previously
reviewed; when those are scarce it uses fresh module questions and records the
shortfall. If chapter matching fails, it can use clearly labeled general module
revision. Unmapped homework remains in the packet notes for review.

The renderer produces a cover and four question cards per page with working
space. A separate manifest records source hashes, page regions, question IDs
and the study schedule. Publication checks require at least 20 questions per
subject unless a subject only focus was approved. Source files and existing
student submissions are preserved. The daily path does not call Ollama.
The old linking and vision functions remain available for review and recovery.

## Schedule and recovery

The workflow LaunchAgent runs every 15 minutes and starts the next day's
packet after 20:00 IST. A missing current day packet is also eligible for
recovery during the day. If a scheduled build stalls, the runner terminates
its process group and launchd can retry on the next interval. Dashboard
requests share the planner lock. The collector and review jobs are separate
LaunchAgents. Review can use local Ollama and may remain pending if the model
or handwriting cannot be verified.

The Mac must be powered, awake and connected for the jobs to run and for the
iPad dashboard to respond. Connect Tailscale on both devices. The dashboard
address is printed by the local setup and is bound to the Mac's Tailscale IP.
The dashboard's packet action and the scheduled job use the same local files.

## Local data

* `~/Study/JEE Prep/BT Telegram Import`: imported files and SQLite manifest.
* `~/Study/JEE Prep/Modules`: module PDFs.
* `~/Study/JEE Prep/Workflow`: daily packets, working and completed copies,
  plans and reports.
* `~/Study/JEE Prep/Workflow State`: module index, original packet baselines,
  locks and service status.
* `~/Library/Application Support/JEEStudyAgent`: private Telegram session.

Do not commit study files, sessions, credentials or answer keys. Logs are in
`~/Library/Logs/JEEPrepAgent`.

## Setup on the Mac

Create the virtual environment and install `requirements.txt`. Authenticate
Telegram with `telegram_access.py auth`, bind the desired chats with
`telegram_access.py bind`, and check access with `telegram_access.py probe`.
Import and index the local modules before installing the LaunchAgents.
`install_mac.py` validates the existing index by default; `--apply` backs up
and replaces the collector, planner and review jobs. Use the dashboard
LaunchAgent in `launchd/` for iPad access.

## Limits

Daily delivery still depends on power, available source files, storage and
successful indexing. A chapter match based on PDF text can be wrong; scanned
sheets without a reviewed map may remain pending. Matching DPP coverage is not
guaranteed when the available fresh questions are exhausted. General revision
is labeled when the chapter cannot be established. The question ledger identifies
source hash, page and number; equivalent questions in different PDFs can still
escape detection. Handwriting grading, weekly reports and adaptation from
actual submissions require a complete real submission cycle to establish
reliability. A successful packet today does not prove unattended delivery on
future days. Check the dashboard's status and packet notes for current issues.
