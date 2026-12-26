from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta


def save_report(store, report, now: datetime):
    identifier = f"{report['period']}:{report['end']}"
    proposal = report.get("proposal")
    if proposal:
        proposal = {**proposal, "day": report["end"], "period": report["period"]}
    record = {"id": identifier, "period": report["period"], "start": report["start"],
              "end": report["end"], "generated_at": now.isoformat(), "text": report["text"],
              "summary": report["caption"][:650], "proposal": proposal}
    if report.get("agent_outcome") is not None:
        record["agent_outcome"] = deepcopy(report["agent_outcome"])
    record["snapshot"] = deepcopy({"version": 1, "source": "sqlite",
                                   **{key: report[key] for key in ("days", "history", "profile", "metrics", "analysis", "activity", "weight_trend", "adaptive_tdee", "agent_context")
                                      if key in report}})
    with store.transaction():
        archive = store.get_state("report_archive:v1", [])
        prior = next((row for row in archive if row.get("id") == identifier), None)
        record["revisions"] = []
        if prior:
            previous = deepcopy(prior)
            record["revisions"] = previous.pop("revisions", [])
            if {key: value for key, value in previous.items() if key != "generated_at"} != {key: value for key, value in record.items() if key not in {"generated_at", "revisions"}}:
                record["revisions"].append(previous)
        archive = [row for row in archive if row.get("id") != identifier]
        archive.append(record)
        store.set_state("report_archive:v1", archive)
    return record


def due_reports(store, now: datetime):
    from foodbot.app_settings import get_app_settings

    settings = get_app_settings(store)
    schedule, flags = settings["schedule"], settings["notifications"]
    candidates = []
    weekly_day = now.date() - timedelta(days=(now.weekday() - schedule["weekly_weekday"]) % 7)
    hour, minute = map(int, schedule["weekly_time"].split(":"))
    weekly_due = now.replace(year=weekly_day.year, month=weekly_day.month, day=weekly_day.day,
                             hour=hour, minute=minute, second=0, microsecond=0)
    if weekly_due > now:
        weekly_due -= timedelta(days=7)
    if flags["weekly_enabled"] and now - weekly_due < timedelta(days=2):
        candidates.append(("week", weekly_due.date()))
    hour, minute = map(int, schedule["monthly_time"].split(":"))
    monthly_due = now.replace(day=1, hour=hour, minute=minute, second=0, microsecond=0)
    if monthly_due > now:
        previous_month = monthly_due.date() - timedelta(days=1)
        monthly_due = monthly_due.replace(year=previous_month.year, month=previous_month.month, day=1)
    if flags["monthly_enabled"] and now - monthly_due < timedelta(days=2):
        candidates.append(("month", monthly_due.date() - timedelta(days=1)))
    return candidates
