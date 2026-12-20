"""Apify Actor entrypoint with Pay-Per-Event charging + local CLI fallback."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ats_engine import AtsOptions, analyze_companies_batch, analyze_company, parse_company_target

PPE_EVENT_NAME = "record-extracted"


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

        seen: set[str] = set()
        unique_targets: list[str] = []
        for raw in raw_companies:
            parsed = parse_company_target(str(raw))
            key = f"{parsed['preferred_ats'] or 'auto'}:{parsed['slug']}"
            if parsed["slug"] and key not in seen:
                seen.add(key)
                unique_targets.append(str(raw))

        Actor.log.info(
            f"Extracting ATS hiring data for {len(unique_targets)} unique company target(s) "
            f"(mode={output_mode}, concurrency={max_concurrency})."
        )

        sem = asyncio.Semaphore(max_concurrency)
        stop_due_to_budget = asyncio.Event()
        total_records = 0

        async def process_one(target: str) -> None:
            nonlocal total_records
            if stop_due_to_budget.is_set():
                return
            async with sem:
                if stop_due_to_budget.is_set():
                    return
                rows = await asyncio.to_thread(analyze_company, target, opts)
                for row in rows:
                    if stop_due_to_budget.is_set():
                        break
                    await Actor.push_data(row)
                    total_records += 1

                    # Fair billing: never charge for Not Found / errored company summaries
                    should_charge = (
                        output_mode == "job_postings"
                        or (row.get("ats_provider") not in (None, "", "Not Found") and not row.get("error"))
                    )
                    if should_charge:
                        try:
                            charge_res = await Actor.charge(event_name=PPE_EVENT_NAME, count=1)
                            if getattr(charge_res, "event_charge_limit_reached", False):
                                Actor.log.info("User maxTotalChargeUsd budget reached; stopping cleanly.")
                                stop_due_to_budget.set()
                                break
                        except Exception as exc:
                            Actor.log.debug(f"PPE charge skipped/not active: {exc}")

        await asyncio.gather(*(process_one(t) for t in unique_targets))
        Actor.log.info(f"Finished run. Pushed {total_records} record(s).")


def run_local_cli(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Extract B2B ATS hiring signals & open jobs locally.")
    parser.add_argument("companies", nargs="*", help="Company slugs, domains, or ATS URLs")
    parser.add_argument("--mode", choices=["company_summary", "job_postings"], default="company_summary")
    parser.add_argument("--keyword", default="", help="Optional role/department keyword filter")
    parser.add_argument("--remote-only", action="store_true", help="Remote roles only")
    parser.add_argument("--max-jobs", type=int, default=250, help="Max jobs per company")
    args = parser.parse_args(argv)

    companies = args.companies or ["stripe", "figma", "linear", "anthropic"]
    opts = AtsOptions(
        output_mode=args.mode,
        keyword_filter=args.keyword,
        remote_only=args.remote_only,
        max_jobs_per_company=args.max_jobs,
    )
    results = analyze_companies_batch(companies, opts=opts, max_concurrency=8)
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
