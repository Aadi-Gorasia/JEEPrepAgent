"""Idempotent local scheduler entry point for launchd (run every 15 minutes)."""

import argparse
import json
import shutil
from datetime import date, datetime, timedelta, time
from pathlib import Path
from zoneinfo import ZoneInfo

from study_workflow import (DEFAULT_ROOT, ICLOUD_WORKFLOW_ROOT, checked_day, make_day,
                            sample_math_packet, sunday_report, workflow_location)
from material_catalog import index_modules
from academic_planner import write_plan

IST=ZoneInfo("Asia/Kolkata")
STUDY_POLICY={"mandatory_window":{"start":"03:00","end":"06:00","days":"daily"},
              "optional_evening_minutes":60,"plan_changes":"approval_required",
              "ollama_scope":"local JEE files only; no network or shell access"}


def partial_submission(report: dict) -> bool:
    """Only a genuinely incomplete annotated packet enters Working."""
    results=report.get("results", [])
    changed=sum(entry.get("assessment") != "blank" for entry in results)
    return bool(changed and changed < len(results))


def tick(import_root: Path, now: datetime, model: str="gemma4:12b-mlx", workflow_root: Path | None=None,
         not_before: date | None=None) -> dict:
    now=now.astimezone(IST)
    workflow=workflow_location(workflow_root)
    actions=[]
    catalog = index_modules()
    study_plan = write_plan(import_root, now.date(), workflow / "Planning" / "Current Plan.json")
    policy_path=workflow / "Planning" / "Study Policy.json"
    policy_path.parent.mkdir(parents=True,exist_ok=True)
    policy_path.write_text(json.dumps(STUDY_POLICY,indent=2))
    # This is independent from daily planning: it reads the collector's WAL
    # manifest and waits for a full four-chat reconciliation before creating a
    # one-time sample. It never starts or interrupts the collector.
    sample = sample_math_packet(import_root, workflow)
    if sample["state"] in ("created", "pending_match", "pending_repair"):
        actions.append({"sample": sample["state"]})
    if (not_before is None or now.date() >= not_before) and now.time()>=time(2):
        plan=make_day(import_root,now.date(),workflow_root=workflow)
        actions.append({"plan":now.date().isoformat(),"tasks":len(plan["tasks"])})
    yesterday=now.date()-timedelta(days=1)
    # At 23:00 IST, review today's submitted packet. Earlier ticks keep the
    # missed-work carry-forward and retry path for the previous day.
    review_day=now.date() if now.time() >= time(23) else yesterday
    day_root=workflow / "Today’s Work" / yesterday.isoformat()
    packet=day_root / "Homework Packet.pdf"
    completed=day_root / "Done" / "Homework Packet.pdf"
    review_root=workflow / "Today’s Work" / review_day.isoformat()
    review_completed=review_root / "Done" / "Homework Packet.pdf"
    report=workflow / "Report Card" / "Daily" / f"{review_day.isoformat()}.json"
    if packet.is_file() and not completed.is_file():
        carry=workflow / "Working" / yesterday.isoformat() / "Homework Packet.pdf"
        if not carry.exists():
            carry.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(packet,carry)
            actions.append({"carried_forward":str(carry)})
    if review_completed.is_file() and (not report.exists() or review_completed.stat().st_mtime>report.stat().st_mtime):
        try:
            reviewed=checked_day(import_root,review_day,model,"http://127.0.0.1:11434",workflow)
            actions.append({"checked":review_day.isoformat(),"pages":len(reviewed["results"]),"at":"23:00 IST" if now.time() >= time(23) else "retry"})
            if partial_submission(reviewed):
                carry=workflow / "Working" / review_day.isoformat() / "Homework Packet.pdf"
                if not carry.exists():
                    carry.parent.mkdir(parents=True,exist_ok=True)
                    shutil.copy2(review_completed,carry)
                    actions.append({"partial_to_working":str(carry)})
        except (RuntimeError,OSError,ValueError) as exc:
            actions.append({"check_pending":str(exc)})
    # Monday after midnight: all of Sunday is now available for weekly summary.
    if now.weekday()==0:
        target=workflow / "Report Card" / "Weekly" / f"{yesterday.isoformat()}.json"
        daily=workflow / "Report Card" / "Daily"
        fresh=max((p.stat().st_mtime for p in daily.glob("*.json") if p.stem>=str(yesterday-timedelta(days=6)) and p.stem<=str(yesterday)),default=0)
        if not target.exists() or target.stat().st_mtime<fresh:
            summary=sunday_report(import_root,yesterday,workflow)
            actions.append({"weekly":yesterday.isoformat(),"days":summary["days_with_reports"]})
    return {"at":now.isoformat(),"actions":actions,"sample":sample,
            "catalog_modules": len(catalog["modules"]),
            "planning": study_plan["summary"]}


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--import-root",type=Path,default=DEFAULT_ROOT)
    p.add_argument("--workflow-root",type=Path,default=ICLOUD_WORKFLOW_ROOT)
    p.add_argument("--not-before-date",type=date.fromisoformat,default=None,
                   help="Do not generate a packet before this IST date.")
    p.add_argument("--model",default="gemma4:12b-mlx")
    args=p.parse_args()
    print(json.dumps(tick(args.import_root,datetime.now(IST),args.model,args.workflow_root,args.not_before_date),indent=2))
