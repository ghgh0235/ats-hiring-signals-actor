"""Persistent Per-Entity Hiring Change Tracking (Diff) Engine for ATS Signals (v4.0).

Built for Apify Named Key-Value Stores (and local JSON state files in CLI mode):
- Always diffs against the UNFILTERED full job list (keywordFilter changes never cause ghost diffs)
- Repost-proof normalized `(title, location)` fingerprinting prevents fake "new job" alerts when ATS IDs rotate
- 2-consecutive-run hysteresis on closed jobs prevents transient API glitches from firing fake layoff alerts
- Degraded-run protection: transient Not Found / error runs NEVER wipe a healthy baseline
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

STATE_SCHEMA_VERSION = 1
DEFAULT_STATE_STORE = "ats-hiring-state"
ENTERPRISE_ATS_TIER = {"Greenhouse", "Ashby", "Lever"}
SMB_ATS_TIER = {"Workable", "Recruitee", "BreezyHR"}
WS_RE = re.compile(r"[^a-z0-9]+")


def sanitize_store_name(raw: str | None, default: str = DEFAULT_STATE_STORE) -> str:
    cleaned = re.sub(r"[^a-z0-9-]+", "-", (raw or "").strip().lower()).strip("-")[:63]
    return cleaned or default


def make_entity_key(canonical_id: str) -> str:
    digest = hashlib.sha256(canonical_id.strip().lower().encode("utf-8")).hexdigest()[:24]
    return f"v1_{digest}"


def _job_fingerprint(job: dict[str, Any]) -> str:
    """Normalized repost-proof fingerprint combining title + location."""
    t = WS_RE.sub(" ", str(job.get("title") or "").lower()).strip()
    loc = WS_RE.sub(" ", str(job.get("location") or "").lower()).strip()
    return hashlib.sha256(f"{t}|{loc}".encode("utf-8")).hexdigest()[:16]


def build_ats_snapshot(
    summary: dict[str, Any],
    all_jobs: list[dict[str, Any]],
    *,
    missing_fp_streaks: dict[str, int] | None = None,
    consecutive_failures: int = 0,
) -> dict[str, Any]:
    fp_map: dict[str, str] = {}
    for j in all_jobs[:2000]:
        fp = _job_fingerprint(j)
        if fp not in fp_map:
            fp_map[fp] = str(j.get("title") or "")[:90]

    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "company_slug": summary.get("company_slug") or "",
        "ats_provider": summary.get("ats_provider") or "Not Found",
        "checked_at_utc": summary.get("checked_at_utc"),
        "total_unfiltered_roles": len(all_jobs),
        "executive_roles": int(summary.get("executive_roles") or 0),
        "ai_ml_roles": int(summary.get("ai_ml_roles") or 0),
        "sales_gtm_roles": int(summary.get("sales_gtm_roles") or 0),
        "hired_tech_stack": sorted(set(summary.get("hired_tech_stack") or [])),
        "job_fingerprints": fp_map,
        "missing_fp_streaks": dict(missing_fp_streaks or {}),
        "consecutive_failures": consecutive_failures,
    }


def apply_ats_diff(
    summary: dict[str, Any],
    all_jobs: list[dict[str, Any]],
    previous: dict[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Compare current unfiltered ATS snapshot against prior KV baseline."""
    empty_diff: dict[str, Any] = {
        "change_status": "baseline_initialized",
        "has_changes": False,
        "new_jobs_count": 0,
        "closed_jobs_count": 0,
        "net_roles_delta": 0,
        "open_roles_change_pct": 0.0,
        "new_executive_roles": [],
        "newly_mentioned_tech_stack": [],
        "new_job_titles_sample": [],
        "hiring_signal_alerts": [],
        "diff_summary": "",
    }

    is_degraded = summary.get("ats_provider") in (None, "", "Not Found") or bool(summary.get("error"))

    # Case 1: First tracked run
    if not previous or previous.get("schema_version") != STATE_SCHEMA_VERSION:
        if is_degraded:
            empty_diff["change_status"] = "degraded_skipped"
            empty_diff["diff_summary"] = "Skipped baseline save because no active ATS board was found."
            return empty_diff, None
        empty_diff["change_status"] = "baseline_initialized"
        empty_diff["diff_summary"] = "Baseline hiring snapshot saved; future runs will detect new roles and tech."
        return empty_diff, build_ats_snapshot(summary, all_jobs)

    # Case 2: Transient Not Found / error protecting healthy baseline
    if is_degraded:
        fails = int(previous.get("consecutive_failures") or 0) + 1
        preserved = dict(previous)
        preserved["consecutive_failures"] = fails
        if fails >= 2:
            empty_diff["change_status"] = "changed"
            empty_diff["has_changes"] = True
            empty_diff["hiring_signal_alerts"] = ["BOARD_UNREACHABLE_OR_REMOVED"]
            empty_diff["diff_summary"] = f"ATS board unreachable for {fails} consecutive runs."
        else:
            empty_diff["change_status"] = "degraded_skipped"
            empty_diff["diff_summary"] = "Transient ATS lookup miss skipped to protect healthy baseline."
        return empty_diff, preserved

    # Case 3: Healthy diff using repost-proof normalized (title, location) fingerprints
    prev_fps: dict[str, str] = dict(previous.get("job_fingerprints") or {})
    prev_streaks: dict[str, int] = dict(previous.get("missing_fp_streaks") or {})

    curr_fp_to_job: dict[str, dict[str, Any]] = {}
    for j in all_jobs[:2000]:
        fp = _job_fingerprint(j)
        if fp not in curr_fp_to_job:
            curr_fp_to_job[fp] = j

    new_fps = [fp for fp in curr_fp_to_job if fp not in prev_fps]
    new_jobs = [curr_fp_to_job[fp] for fp in new_fps]

    # 2-consecutive-run hysteresis for closed jobs
    confirmed_closed: list[str] = []
    next_streaks: dict[str, int] = {}
    retained_fps: dict[str, str] = {fp: str(j.get("title") or "")[:90] for fp, j in curr_fp_to_job.items()}
    for fp, old_title in prev_fps.items():
        if fp not in curr_fp_to_job:
            streak = int(prev_streaks.get(fp, 0)) + 1
            if streak >= 2:
                confirmed_closed.append(old_title)
            else:
                retained_fps[fp] = old_title
                next_streaks[fp] = streak

    prev_total = int(previous.get("total_unfiltered_roles") or 0)
    curr_total = len(all_jobs)
    net_delta = curr_total - prev_total
    change_pct = round(((curr_total - prev_total) / prev_total) * 100.0, 1) if prev_total > 0 else (100.0 if curr_total > 0 else 0.0)

    new_exec_roles = [
        f"{j['title']} ({j['apply_url']})" if j.get("apply_url") else j["title"]
        for j in new_jobs
        if "executive" in (j.get("role_categories") or [])
    ][:5]
    new_titles = [j["title"] for j in new_jobs if j.get("title")][:8]

    prev_tech = set(previous.get("hired_tech_stack") or [])
    curr_tech = set(summary.get("hired_tech_stack") or [])
    newly_mentioned_tech = sorted(curr_tech - prev_tech)

    alerts: list[str] = []
    notes: list[str] = []
    if new_exec_roles:
        alerts.append("FIRST_EXEC_HIRE" if int(previous.get("executive_roles") or 0) == 0 else "NEW_EXEC_HIRE")
        notes.append(f"+{len(new_exec_roles)} exec role(s)")
    if len(new_jobs) >= 3 and sum(1 for j in new_jobs if "sales_gtm" in (j.get("role_categories") or [])) >= 2:
        alerts.append("GTM_HIRING_SURGE")
        notes.append("GTM hiring surge")
    if sum(1 for j in new_jobs if "ai_ml" in (j.get("role_categories") or [])) >= 2:
        alerts.append("AI_TEAM_EXPANSION")
        notes.append("AI/ML team expansion")
    if prev_total >= 5 and change_pct <= -40.0 and len(confirmed_closed) >= 2:
        alerts.append("HIRING_FREEZE_DROP")
        notes.append(f"Open roles dropped {change_pct}%")
    prev_ats = str(previous.get("ats_provider") or "")
    curr_ats = str(summary.get("ats_provider") or "")
    if prev_ats in SMB_ATS_TIER and curr_ats in ENTERPRISE_ATS_TIER:
        alerts.append("ATS_UPGRADED")
        notes.append(f"ATS upgraded: {prev_ats} -> {curr_ats}")
    if newly_mentioned_tech:
        notes.append(f"+JD Tech: {', '.join(newly_mentioned_tech[:4])}")
    if new_jobs:
        notes.insert(0, f"+{len(new_jobs)} new role(s)")
    if confirmed_closed:
        notes.append(f"-{len(confirmed_closed)} closed role(s)")

    has_changes = bool(new_jobs or confirmed_closed or newly_mentioned_tech or alerts)
    diff_out = {
        "change_status": "changed" if has_changes else "unchanged",
        "has_changes": has_changes,
        "new_jobs_count": len(new_jobs),
        "closed_jobs_count": len(confirmed_closed),
        "net_roles_delta": net_delta,
        "open_roles_change_pct": change_pct,
        "new_executive_roles": new_exec_roles,
        "newly_mentioned_tech_stack": newly_mentioned_tech,
        "new_job_titles_sample": new_titles,
        "hiring_signal_alerts": alerts,
        "diff_summary": "; ".join(notes) if notes else "No material hiring changes since last check.",
    }

    next_snap = build_ats_snapshot(
        summary,
        all_jobs,
        missing_fp_streaks=next_streaks,
        consecutive_failures=0,
    )
    next_snap["job_fingerprints"] = retained_fps
    return diff_out, next_snap
