"""Lightweight B2B Hiring Intent & Job Board Extractor for Greenhouse, Lever, and Ashby.

Uses official public JSON job board APIs (zero browser, zero proxy overhead)
with automatic ATS discovery from company slugs, domains, or direct board URLs.
Includes strict host/scheme SSRF validation and flat Clay/n8n-ready output.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import html as html_lib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; ATSHiringSignalsBot/1.0; +https://apify.com)"

ALLOWED_API_HOSTS = frozenset(
    {
        "boards-api.greenhouse.io",
        "api.lever.co",
        "api.ashbyhq.com",
    }
)

# Role classification regexes for B2B buying-intent segmentation
ROLE_PATTERNS: dict[str, re.Pattern[str]] = {
    "engineering": re.compile(
        r"\b(engineer|developer|software|backend|frontend|full[\s\-]?stack|devops|sre|infrastructure|platform|mobile|ios|android|qa|security|architect)\b",
        re.I,
    ),
    "ai_ml": re.compile(
        r"\b(ai|artificial intelligence|machine learning|ml|llm|deep learning|data scientist|nlp|computer vision|research scientist|applied scientist|mlops)\b",
        re.I,
    ),
    "sales_gtm": re.compile(
        r"\b(sales|account executive|ae\b|sdr|bdr|business development|revenue|revops|gtm|go-to-market|partnerships|customer success|solutions engineer|marketing|growth)\b",
        re.I,
    ),
    "product_design": re.compile(
        r"\b(product manager|product design|ux|ui|designer|brand design|researcher)\b",
        re.I,
    ),
    "executive": re.compile(
        r"\b(chief|ceo|cto|cfo|coo|cro|cmo|ciso|vp|vice president|head of|director)\b",
        re.I,
    ),
}

REMOTE_RE = re.compile(r"\b(remote|distributed|anywhere|work from home|wfh)\b", re.I)
HYBRID_RE = re.compile(r"\b(hybrid)\b", re.I)
SLUG_CLEAN_RE = re.compile(r"[^a-z0-9\-_]+")
TAG_STRIP_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class AtsOptions:
    output_mode: str = "company_summary"  # "company_summary" | "job_postings"
    keyword_filter: str = ""
    remote_only: bool = False
    max_jobs_per_company: int = 250
    timeout_seconds: float = 8.0
    api_base_override: str | None = None  # For deterministic local mock tests only


def parse_company_target(raw: str) -> dict[str, str | None]:
    """Parse raw company slug, domain, or direct Greenhouse/Lever/Ashby board URL.

    Returns dict with keys: `raw`, `slug`, `preferred_ats` ('greenhouse'|'lever'|'ashby'|None).
    """
    text = (raw or "").strip()
    if not text:
        return {"raw": text, "slug": "", "preferred_ats": None}

    lower = text.lower()
    preferred_ats: str | None = None
    slug = ""

    # Direct ATS board URLs
    m_gh = re.search(r"(?:boards|job-boards)\.greenhouse\.io/([a-z0-9\-_]+)", lower)
    m_lv = re.search(r"jobs\.lever\.co/([a-z0-9\-_]+)", lower)
    m_as = re.search(r"jobs\.ashbyhq\.com/([a-z0-9\-_]+)", lower)

    if m_gh:
        preferred_ats = "greenhouse"
        slug = m_gh.group(1)
    elif m_lv:
        preferred_ats = "lever"
        slug = m_lv.group(1)
    elif m_as:
        preferred_ats = "ashby"
        slug = m_as.group(1)
    else:
        # Domain or plain company name/slug (e.g. "https://www.stripe.com/careers" -> "stripe")
        candidate = lower
        if "://" in candidate or "." in candidate:
            url_str = candidate if "://" in candidate else f"https://{candidate}"
            parsed = urllib.parse.urlparse(url_str)
            host = (parsed.hostname or "").strip(".")
            if host.startswith("www."):
                host = host[4:]
            # Take primary label before TLD (e.g. stripe.com -> stripe, linear.app -> linear)
            slug = host.split(".")[0] if host else ""
        else:
            slug = candidate

    slug = SLUG_CLEAN_RE.sub("", slug).strip("-_")
    return {"raw": text, "slug": slug, "preferred_ats": preferred_ats}


def _fetch_json(url: str, timeout: float = 8.0, allow_loopback: bool = False) -> tuple[int | None, Any, str | None]:
    """Fetch JSON strictly from allowlisted ATS API hosts (or loopback in tests)."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        return None, None, f"Blocked scheme: {parsed.scheme}"
    if not allow_loopback and host not in ALLOWED_API_HOSTS:
        return None, None, f"Blocked non-ATS host: {host}"

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        if allow_loopback and host in ("127.0.0.1", "localhost", "::1"):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            resp_ctx = opener.open(req, timeout=timeout)
        else:
            resp_ctx = urllib.request.urlopen(req, timeout=timeout)
        with resp_ctx as resp:
            raw_bytes = resp.read(6_000_000)
            return resp.status, json.loads(raw_bytes.decode("utf-8", errors="replace")), None
    except urllib.error.HTTPError as err:
        return err.code, None, f"HTTP {err.code}"
    except Exception as exc:
        return None, None, str(exc)[:140]


def _classify_workplace(location: str, workplace_type: str = "") -> str:
    combined = f"{location} {workplace_type}".strip()
    if REMOTE_RE.search(combined):
        return "Remote"
    if HYBRID_RE.search(combined):
        return "Hybrid"
    return "Onsite / Unspecified"


def _classify_departments(title: str, department: str) -> list[str]:
    text = f"{title} {department}"
    matched = [cat for cat, pat in ROLE_PATTERNS.items() if pat.search(text)]
    return matched or ["other"]


def _parse_iso_days_ago(iso_str: str | None) -> int | None:
    if not iso_str:
        return None
    try:
        cleaned = iso_str.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        delta = dt.datetime.now(dt.timezone.utc) - parsed
        return max(0, int(delta.total_seconds() // 86400))
    except Exception:
        return None


def _epoch_ms_to_iso(ms: Any) -> str | None:
    if not isinstance(ms, (int, float)) or ms <= 0:
        return None
    try:
        val = dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.timezone.utc)
        return val.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except Exception:
        return None


def normalize_greenhouse_jobs(slug: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    jobs_raw = payload.get("jobs") or []
    out: list[dict[str, Any]] = []
    for j in jobs_raw:
        title = str(j.get("title") or "").strip()
        loc_obj = j.get("location") or {}
        location = str(loc_obj.get("name") or "").strip() if isinstance(loc_obj, dict) else ""
        depts = [str(d.get("name", "")).strip() for d in (j.get("departments") or []) if isinstance(d, dict) and d.get("name")]
        dept_str = ", ".join(depts)
        posted = j.get("first_published") or j.get("updated_at")
        workplace = _classify_workplace(location)
        cats = _classify_departments(title, dept_str)
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Greenhouse",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept_str,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "location": location,
                "workplace_type": workplace,
                "is_remote": workplace == "Remote",
                "employment_type": "",
                "compensation": "",
                "posted_at": str(posted) if posted else None,
                "days_since_posted": _parse_iso_days_ago(str(posted) if posted else None),
                "apply_url": str(j.get("absolute_url") or ""),
            }
        )
    return out


def normalize_lever_jobs(slug: str, payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        return []
    out: list[dict[str, Any]] = []
    for j in payload:
        if not isinstance(j, dict):
            continue
        title = str(j.get("text") or "").strip()
        cat_obj = j.get("categories") or {}
        location = str(cat_obj.get("location") or "").strip()
        dept = str(cat_obj.get("department") or cat_obj.get("team") or "").strip()
        commitment = str(cat_obj.get("commitment") or "").strip()
        wp_raw = str(j.get("workplaceType") or "")
        workplace = _classify_workplace(location, wp_raw)
        cats = _classify_departments(title, dept)
        posted_iso = _epoch_ms_to_iso(j.get("createdAt"))
        salary = j.get("salaryRange")
        comp = ""
        if isinstance(salary, dict) and salary.get("min") and salary.get("max"):
            cur = salary.get("currency", "USD")
            comp = f"{cur} {salary['min']:,}-{salary['max']:,}"
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Lever",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "location": location,
                "workplace_type": workplace,
                "is_remote": workplace == "Remote",
                "employment_type": commitment,
                "compensation": comp,
                "posted_at": posted_iso,
                "days_since_posted": _parse_iso_days_ago(posted_iso),
                "apply_url": str(j.get("hostedUrl") or j.get("applyUrl") or ""),
            }
        )
    return out


def normalize_ashby_jobs(slug: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    jobs_raw = payload.get("jobs") or []
    out: list[dict[str, Any]] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        title = str(j.get("title") or "").strip()
        location = str(j.get("location") or "").strip()
        dept = str(j.get("department") or j.get("team") or "").strip()
        wp_raw = "Remote" if j.get("isRemote") else str(j.get("workplaceType") or "")
        workplace = _classify_workplace(location, wp_raw)
        cats = _classify_departments(title, dept)
        posted = j.get("publishedAt")
        comp_obj = j.get("compensation") or {}
        comp_summary = ""
        if isinstance(comp_obj, dict):
            comp_summary = str(comp_obj.get("compensationTierSummary") or "").strip()
            if comp_summary:
                comp_summary = re.sub(r"\s+", " ", html_lib.unescape(TAG_STRIP_RE.sub(" ", comp_summary))).strip()
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Ashby",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "location": location,
                "workplace_type": workplace,
                "is_remote": workplace == "Remote",
                "employment_type": str(j.get("employmentType") or ""),
                "compensation": comp_summary[:120],
                "posted_at": str(posted) if posted else None,
                "days_since_posted": _parse_iso_days_ago(str(posted) if posted else None),
                "apply_url": str(j.get("jobUrl") or j.get("applyUrl") or ""),
            }
        )
    return out


def fetch_company_ats(slug: str, preferred_ats: str | None, opts: AtsOptions) -> tuple[str | None, list[dict[str, Any]], str | None]:
    """Probe Greenhouse, Lever, and Ashby public APIs to fetch a company's open jobs."""
    allow_loopback = bool(opts.api_base_override)
    base = opts.api_base_override.rstrip("/") if opts.api_base_override else None

    endpoints: dict[str, str] = {
        "greenhouse": f"{base}/greenhouse/{slug}" if base else f"https://boards-api.greenhouse.io/v1/boards/{urllib.parse.quote(slug)}/jobs",
        "lever": f"{base}/lever/{slug}" if base else f"https://api.lever.co/v0/postings/{urllib.parse.quote(slug)}?mode=json",
        "ashby": f"{base}/ashby/{slug}" if base else f"https://api.ashbyhq.com/posting-api/job-board/{urllib.parse.quote(slug)}?includeCompensation=true",
    }
    normalizers = {
        "greenhouse": ("Greenhouse", normalize_greenhouse_jobs),
        "lever": ("Lever", normalize_lever_jobs),
        "ashby": ("Ashby", normalize_ashby_jobs),
    }

    order = [preferred_ats] if preferred_ats in endpoints else ["greenhouse", "ashby", "lever"]

    def _try_one(ats_key: str) -> tuple[str, int | None, list[dict[str, Any]], str | None]:
        status, data, err = _fetch_json(endpoints[ats_key], timeout=opts.timeout_seconds, allow_loopback=allow_loopback)
        if status == 200 and data is not None:
            provider_label, norm_fn = normalizers[ats_key]
            # Greenhouse returns {"jobs": [...]}, Ashby returns {"jobs": [...]}, Lever returns [...]
            if ats_key == "lever" and isinstance(data, list) and len(data) == 0:
                return provider_label, status, [], None
            jobs = norm_fn(slug, data)
            if jobs or preferred_ats == ats_key:
                return provider_label, status, jobs, None
        return normalizers[ats_key][0], status, [], err

    if len(order) == 1:
        label, status, jobs, err = _try_one(order[0])
        if status == 200:
            return label, jobs, None
        return None, [], err or f"{label} board not found for '{slug}'"

    # Probe all 3 ATS providers concurrently for fast discovery
    best_empty: str | None = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = {pool.submit(_try_one, k): k for k in order}
        for fut in concurrent.futures.as_completed(futs):
            label, status, jobs, _ = fut.result()
            if status == 200 and jobs:
                return label, jobs, None
            if status == 200 and best_empty is None:
                best_empty = label

    if best_empty:
        return best_empty, [], None
    return None, [], f"No public Greenhouse, Ashby, or Lever board found for '{slug}'"


def compute_buying_signal_score(
    total_jobs: int,
    eng_count: int,
    ai_count: int,
    sales_count: int,
    exec_count: int,
    new_7d_count: int,
) -> int:
    """Compute transparent 0-100 B2B Hiring / Buying-Intent Signal Score."""
    if total_jobs <= 0:
        return 0
    score = 0
    # Hiring volume (up to 35 pts)
    if total_jobs >= 50:
        score += 35
    elif total_jobs >= 20:
        score += 28
    elif total_jobs >= 10:
        score += 20
    elif total_jobs >= 3:
        score += 12
    else:
        score += 6
    # Engineering & AI growth investment (up to 30 pts)
    score += min(18, eng_count * 3)
    score += min(12, ai_count * 6)
    # GTM / Sales expansion & Leadership hires (up to 20 pts)
    score += min(12, sales_count * 3)
    score += min(8, exec_count * 4)
    # Recent hiring velocity (up to 15 pts)
    score += min(15, new_7d_count * 3)
    return min(100, score)


def summarize_company_signals(
    raw_input: str,
    slug: str,
    ats_provider: str | None,
    jobs: list[dict[str, Any]],
    error: str | None,
    elapsed_ms: float,
) -> dict[str, Any]:
    """Build a flat, Clay/n8n-ready B2B buying-intent summary row for one company."""
    checked_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    total = len(jobs)
    eng = sum(1 for j in jobs if "engineering" in j["role_categories"])
    ai_ml = sum(1 for j in jobs if "ai_ml" in j["role_categories"])
    sales = sum(1 for j in jobs if "sales_gtm" in j["role_categories"])
    prod = sum(1 for j in jobs if "product_design" in j["role_categories"])
    execs = sum(1 for j in jobs if "executive" in j["role_categories"])
    remote_cnt = sum(1 for j in jobs if j["is_remote"])
    new_7d = sum(1 for j in jobs if isinstance(j.get("days_since_posted"), int) and j["days_since_posted"] <= 7)
    new_30d = sum(1 for j in jobs if isinstance(j.get("days_since_posted"), int) and j["days_since_posted"] <= 30)
    with_comp = sum(1 for j in jobs if j.get("compensation"))

    remote_pct = round((remote_cnt / total) * 100.0, 1) if total else 0.0
    score = compute_buying_signal_score(total, eng, ai_ml, sales, execs, new_7d)

    dept_counts: dict[str, int] = {}
    for j in jobs:
        d = j["department"]
        if d:
            dept_counts[d] = dept_counts.get(d, 0) + 1
        else:
            for c in j["role_categories"]:
                label = {
                    "engineering": "Engineering",
                    "ai_ml": "AI/ML",
                    "sales_gtm": "Sales/GTM",
                    "product_design": "Product/Design",
                    "executive": "Executive",
                    "other": "Other",
                }.get(c, c)
                dept_counts[label] = dept_counts.get(label, 0) + 1
    top_depts = [f"{k} ({v})" for k, v in sorted(dept_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]]
    unique_titles: list[str] = []
    for j in jobs:
        t = j["title"]
        if t and t not in unique_titles:
            unique_titles.append(t)
        if len(unique_titles) >= 6:
            break
    sample_titles = unique_titles

    return {
        "input": raw_input,
        "company_slug": slug,
        "ats_provider": ats_provider or "Not Found",
        "is_actively_hiring": total > 0,
        "buying_signal_score": score,
        "total_open_roles": total,
        "engineering_roles": eng,
        "ai_ml_roles": ai_ml,
        "sales_gtm_roles": sales,
        "product_design_roles": prod,
        "executive_roles": execs,
        "new_roles_last_7d": new_7d,
        "new_roles_last_30d": new_30d,
        "remote_roles": remote_cnt,
        "remote_ratio_pct": remote_pct,
        "roles_with_salary_disclosed": with_comp,
        "top_departments_summary": ", ".join(top_depts),
        "sample_open_titles": " | ".join(sample_titles),
        "checked_at_utc": checked_at,
        "elapsed_ms": round(elapsed_ms, 1),
        "error": error,
    }


def filter_jobs(jobs: list[dict[str, Any]], opts: AtsOptions, apply_limit: bool = True) -> list[dict[str, Any]]:
    filtered = jobs
    if opts.remote_only:
        filtered = [j for j in filtered if j["is_remote"]]
    if opts.keyword_filter.strip():
        kw = opts.keyword_filter.strip().lower()
        filtered = [
            j
            for j in filtered
            if kw in j["title"].lower()
            or kw in j["department"].lower()
            or kw in j["location"].lower()
            or kw in j["role_categories_summary"].lower()
        ]
    if apply_limit:
        return filtered[: max(1, opts.max_jobs_per_company)]
    return filtered


def analyze_company(raw_target: str, opts: AtsOptions | None = None) -> list[dict[str, Any]]:
    """Analyze one company and return either a 1-row summary or N filtered job posting rows."""
    cfg = opts or AtsOptions()
    parsed = parse_company_target(raw_target)
    slug = parsed["slug"] or ""
    start = time.perf_counter()

    if not slug:
        elapsed = (time.perf_counter() - start) * 1000.0
        if cfg.output_mode == "company_summary":
            return [summarize_company_signals(raw_target, "", None, [], "Invalid company/board target", elapsed)]
        return []

    ats_provider, all_jobs, err = fetch_company_ats(slug, parsed["preferred_ats"], cfg)
    apply_limit = cfg.output_mode == "job_postings"
    filtered = filter_jobs(all_jobs, cfg, apply_limit=apply_limit)
    elapsed = (time.perf_counter() - start) * 1000.0

    if cfg.output_mode == "job_postings":
        return filtered

    return [summarize_company_signals(raw_target, slug, ats_provider, filtered, err, elapsed)]


def analyze_companies_batch(
    raw_targets: list[str],
    opts: AtsOptions | None = None,
    max_concurrency: int = 8,
) -> list[dict[str, Any]]:
    """Deduplicate targets and extract hiring signals or job postings concurrently."""
    cfg = opts or AtsOptions()
    seen: set[str] = set()
    unique_targets: list[str] = []
    for raw in raw_targets:
        parsed = parse_company_target(str(raw))
        key = f"{parsed['preferred_ats'] or 'auto'}:{parsed['slug']}"
        if parsed["slug"] and key not in seen:
            seen.add(key)
            unique_targets.append(str(raw))

    if not unique_targets:
        return []

    workers = max(1, min(15, int(max_concurrency), len(unique_targets)))
    results_map: dict[int, list[dict[str, Any]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {pool.submit(analyze_company, t, cfg): idx for idx, t in enumerate(unique_targets)}
        for fut in concurrent.futures.as_completed(futs):
            results_map[futs[fut]] = fut.result()

    flattened: list[dict[str, Any]] = []
    for idx in range(len(unique_targets)):
        flattened.extend(results_map.get(idx, []))
    return flattened
