"""Apify Actor entrypoint with atomic Pay-Per-Event charging, Persistent Hiring Diff Tracking & CLI (v4.0)."""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import json
import os
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ats_engine import (
    AtsOptions,
    analyze_companies_batch,
    analyze_company_with_raw,
    compact_ats_record,
    parse_company_target,
)
from src.kv_diff import (
    DEFAULT_STATE_STORE,
    apply_ats_diff,
    make_entity_key,
    sanitize_store_name,
)

PPE_EVENT_NAME = "record-extracted"


async def _atomic_push(Actor: Any, payload: dict[str, Any], *, should_charge: bool) -> bool:
    if not should_charge:
        await Actor.push_data(payload)
        return False
    try:
        charge_res = await Actor.push_data(payload, charged_event_name=PPE_EVENT_NAME)
        return bool(getattr(charge_res, "event_charge_limit_reached", False))
    except TypeError:
        await Actor.push_data(payload)
        try:
            charge_res = await Actor.charge(event_name=PPE_EVENT_NAME, count=1)
            return bool(getattr(charge_res, "event_charge_limit_reached", False))
        except Exception as exc:
            Actor.log.debug(f"PPE charge skipped/not active: {exc}")
            return False
    except Exception as exc:
        Actor.log.debug(f"PPE atomic push fallback ({exc}); pushing uncharged.")
        await Actor.push_data(payload)
        return False


async def run_apify_actor() -> None:
    from apify import Actor

    async with Actor:
        actor_input: dict[str, Any] = await Actor.get_input() or {}
        raw_companies = actor_input.get("companies") or []
        if isinstance(raw_companies, str):
            raw_companies = [line.strip() for line in raw_companies.splitlines() if line.strip()]

        if not raw_companies:
            Actor.log.warning("No companies provided in input; exiting with empty dataset.")
            return

        output_mode = str(actor_input.get("outputMode") or "company_summary")
        if output_mode not in ("company_summary", "job_postings"):
            output_mode = "company_summary"

        opts = AtsOptions(
            output_mode=output_mode,
            keyword_filter=str(actor_input.get("keywordFilter") or ""),
            remote_only=bool(actor_input.get("remoteOnly", False)),
            discover_from_website=bool(actor_input.get("discoverFromWebsite", True)),
            max_jobs_per_company=max(1, min(2000, int(actor_input.get("maxJobsPerCompany", 250)))),
            timeout_seconds=12.0,
        )
        max_concurrency = max(1, min(15, int(actor_input.get("maxConcurrency", 8))))
        output_profile = str(actor_input.get("outputProfile") or "standard").lower()
        track_changes = bool(actor_input.get("trackChanges", False)) and output_mode == "company_summary"
        only_output_changes = bool(actor_input.get("onlyOutputChanges", False))
        emit_baseline = bool(actor_input.get("emitBaselineOnFirstRun", True))
        state_store_name = sanitize_store_name(actor_input.get("stateStoreName"), DEFAULT_STATE_STORE)

        state_store = None
        if track_changes:
            state_store = await Actor.open_key_value_store(name=state_store_name)
            Actor.log.info(f"Hiring Change Tracking enabled (Named KV Store: '{state_store_name}').")

        seen: set[str] = set()
        unique_targets: list[str] = []
        for raw in raw_companies:
            raw_s = str(raw).strip()
            parsed = parse_company_target(raw_s)
            key = f"{parsed['preferred_ats'] or 'auto'}:{parsed['slug'] or raw_s.lower()}"
            if raw_s and key not in seen:
                seen.add(key)
                unique_targets.append(raw_s)

        Actor.log.info(
            f"Extracting ATS hiring data for {len(unique_targets)} unique company target(s) "
            f"(mode={output_mode}, concurrency={max_concurrency}, trackChanges={track_changes})."
        )

        loop = asyncio.get_running_loop()
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_concurrency)
        sem = asyncio.Semaphore(max_concurrency)
        stop_due_to_budget = asyncio.Event()
        counters = {
            "checked": 0,
            "pushed": 0,
            "changed": 0,
            "baseline_initialized": 0,
            "unchanged": 0,
            "degraded_skipped": 0,
        }

        async def process_one(target: str) -> None:
            if stop_due_to_budget.is_set():
                return
            async with sem:
                if stop_due_to_budget.is_set():
                    return
                rows, all_unfiltered_jobs = await loop.run_in_executor(executor, analyze_company_with_raw, target, opts)
                counters["checked"] += 1

                for row in rows:
                    if stop_due_to_budget.is_set():
                        break

                    next_snap: dict[str, Any] | None = None
                    ent_key = make_entity_key(row.get("company_slug") or target)
                    emit_row = True

                    if track_changes and state_store is not None:
                        prev_state = await state_store.get_value(ent_key)
                        diff_fields, next_snap = apply_ats_diff(
                            row,
                            all_unfiltered_jobs,
                            prev_state if isinstance(prev_state, dict) else None,
                        )
                        row.update(diff_fields)
                        st = diff_fields["change_status"]
                        if st in counters:
                            counters[st] += 1
                        if only_output_changes:
                            if st == "changed":
                                emit_row = True
                            elif st == "baseline_initialized" and emit_baseline:
                                emit_row = True
                            else:
                                emit_row = False

                    should_charge = (
                        output_mode == "job_postings"
                        or (row.get("ats_provider") not in (None, "", "Not Found") and not row.get("error"))
                    )
                    if emit_row:
                        out_row = compact_ats_record(row) if output_profile == "compact" else row
                        budget_reached = await _atomic_push(Actor, out_row, should_charge=should_charge)
                        counters["pushed"] += 1
                        if budget_reached:
                            Actor.log.info("User maxTotalChargeUsd budget reached; stopping cleanly.")
                            stop_due_to_budget.set()
                            return

                    if track_changes and state_store is not None and next_snap is not None:
                        await state_store.set_value(ent_key, next_snap)

        try:
            await asyncio.gather(*(process_one(t) for t in unique_targets))
        finally:
            executor.shutdown(wait=False)

        if track_changes:
            await Actor.set_value("MONITORING_SUMMARY", {"state_store_name": state_store_name, **counters})

        Actor.log.info(
            f"Finished run: checked={counters['checked']}, pushed={counters['pushed']}, "
            f"changed={counters['changed']}."
        )


def run_local_cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Extract B2B ATS hiring signals, JD tech stack & diffs locally.")
    parser.add_argument("companies", nargs="*", help="Company slugs, domains, or ATS URLs")
    parser.add_argument("--mode", choices=["company_summary", "job_postings"], default="company_summary")
    parser.add_argument("--keyword", default="", help="Optional role/department/tech keyword filter")
    parser.add_argument("--remote-only", action="store_true", help="Remote roles only")
    parser.add_argument("--max-jobs", type=int, default=250, help="Max jobs per company")
    parser.add_argument("--profile", choices=["standard", "compact"], default="standard")
    parser.add_argument("--track-changes", action="store_true")
    parser.add_argument("--state-file", type=str, default=None)
    args = parser.parse_args(argv)

    companies = args.companies or ["stripe", "figma", "linear", "anthropic"]
    opts = AtsOptions(
        output_mode=args.mode,
        keyword_filter=args.keyword,
        remote_only=args.remote_only,
        max_jobs_per_company=args.max_jobs,
    )

    if (args.track_changes or args.state_file) and args.mode == "company_summary":
        state_path = Path(args.state_file or "ats_hiring_state.json")
        state_map: dict[str, Any] = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
        results: list[dict[str, Any]] = []
        for comp in companies:
            rows, raw_jobs = analyze_company_with_raw(comp, opts)
            for row in rows:
                ekey = make_entity_key(row.get("company_slug") or comp)
                diff_fields, next_snap = apply_ats_diff(row, raw_jobs, state_map.get(ekey))
                row.update(diff_fields)
                if next_snap is not None:
                    state_map[ekey] = next_snap
                results.append(row)
        state_path.write_text(json.dumps(state_map, indent=2, ensure_ascii=False), encoding="utf-8")
    else:
        results = analyze_companies_batch(companies, opts=opts, max_concurrency=8)

    if args.profile == "compact":
        results = [compact_ats_record(r) for r in results]
    print(json.dumps(results, indent=2, ensure_ascii=False))


def _has_apify_sdk() -> bool:
    try:
        import apify  # noqa: F401
        return True
    except ImportError:
        return False


def main() -> None:
    if os.environ.get("APIFY_IS_AT_HOME") == "1" or (len(sys.argv) == 1 and _has_apify_sdk()):
        asyncio.run(run_apify_actor())
    else:
        run_local_cli()


if __name__ == "__main__":
    main()
