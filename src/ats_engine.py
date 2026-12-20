"""Lightweight B2B Hiring Intent, Internal Tech Stack & Job Board Extractor for 7 Modern ATS Platforms (v3.0).

Supports official public JSON APIs with zero browsers and zero proxies:
  1. Greenhouse       (boards-api.greenhouse.io)
  2. Ashby            (api.ashbyhq.com)
  3. Lever            (api.lever.co)
  4. Workable         (apply.workable.com)
  5. SmartRecruiters  (api.smartrecruiters.com)
  6. Recruitee        ({slug}.recruitee.com/api/offers/)
  7. BreezyHR         ({slug}.breezy.hr/json)

Includes automatic `/careers` & `/jobs` website ATS link discovery when slug probing misses,
internal backend/cloud/data/AI/GTM tech stack extraction directly from Job Descriptions (JDs),
and strict SSRF host/IP and redirect validation.
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import gzip
import html as html_lib
import ipaddress
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = "4.0"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ALLOWED_API_HOSTS = frozenset(
    {
        "boards-api.greenhouse.io",
        "api.lever.co",
        "api.eu.lever.co",
        "api.ashbyhq.com",
        "apply.workable.com",
        "api.smartrecruiters.com",
    }
)
ALLOWED_PORTS = frozenset({None, 80, 443})
MAX_REDIRECTS = 5
HIRING_SUBDOMAINS = ("www.", "careers.", "jobs.", "apply.", "work.", "join.", "app.")
ALLOWED_SUBDOMAIN_ATS_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,61}[a-z0-9]?\.(?:recruitee\.com|breezy\.hr)$", re.I)
BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home.arpa")

ATS_URL_EXTRACTORS: list[tuple[str, re.Pattern[str]]] = [
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([a-z0-9\-_]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([a-z0-9\-_.]+)", re.I)),
    ("lever", re.compile(r"jobs(?:\.eu)?\.lever\.co/([a-z0-9\-_]+)", re.I)),
    ("workable", re.compile(r"apply\.workable\.com/([a-z0-9\-_]+)", re.I)),
    ("smartrecruiters", re.compile(r"careers\.smartrecruiters\.com/([a-z0-9\-_]+)", re.I)),
    ("recruitee", re.compile(r"https?://([a-z0-9\-]+)\.recruitee\.com", re.I)),
    ("breezy", re.compile(r"https?://([a-z0-9\-]+)\.breezy\.hr", re.I)),
]
IGNORED_ATS_SLUGS = frozenset({"embed", "api", "v1", "v0", "jobs", "careers", "assets", "static", "www", "app", "login"})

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

# Curated, precision-tuned internal tech stack signatures extracted from Job Descriptions (JDs).
# Uncovers backend, cloud, data warehouse, AI/LLM, and GTM tools invisible on public marketing websites.
JD_TECH_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    # Languages
    ("Python", re.compile(r"\bpython\b", re.I)),
    ("TypeScript", re.compile(r"\btypescript\b", re.I)),
    ("JavaScript", re.compile(r"\bjavascript\b", re.I)),
    ("Go", re.compile(r"\bgolang\b|\bgo\s+(?:engineer|developer|services|microservices|backend)\b|(?:python|rust|java|typescript|c\+\+)[,/]\s*go\b|\bgo[,/]\s*(?:python|rust|java|typescript|c\+\+)\b", re.I)),
    ("Rust", re.compile(r"\brustlang\b|\brust\b(?=\s*[,/)]|\s+(?:and|or|engineer|developer|systems|programming|codebase|services))", re.I)),
    ("Java", re.compile(r"\bjava\b(?!script)", re.I)),
    ("Kotlin", re.compile(r"\bkotlin\b", re.I)),
    ("Swift", re.compile(r"\bswiftui\b|\bswift\b(?=\s*[,/)]|\s+(?:and|or|ios|macos|objective-c|xcode|developer|engineer))|\b(?:ios|xcode|objective-c)\b[^.\n]{0,40}\bswift\b", re.I)),
    ("C++", re.compile(r"(?<![a-z0-9])c\+\+(?![a-z0-9])", re.I)),
    ("C# / .NET", re.compile(r"(?<![a-z0-9])c#(?![a-z0-9])|\b\.net\b", re.I)),
    ("Ruby", re.compile(r"\bruby(?:\s+on\s+rails)?\b|\bruby/rails\b", re.I)),
    ("PHP", re.compile(r"\bphp\b", re.I)),
    ("Scala", re.compile(r"\bscala\b", re.I)),
    ("SQL", re.compile(r"\bsql\b", re.I)),
    # Cloud & DevOps
    ("AWS", re.compile(r"\baws\b|\bamazon web services\b", re.I)),
    ("GCP", re.compile(r"\bgcp\b|\bgoogle cloud(?:\s+platform)?\b", re.I)),
    ("Azure", re.compile(r"\b(?:microsoft\s+)?azure\b", re.I)),
    ("Kubernetes", re.compile(r"\bkubernetes\b|\bk8s\b", re.I)),
    ("Docker", re.compile(r"\bdocker\b", re.I)),
    ("Terraform", re.compile(r"\bterraform\b", re.I)),
    ("Kafka", re.compile(r"\bkafka\b", re.I)),
    ("Redis", re.compile(r"\bredis\b", re.I)),
    ("Elasticsearch", re.compile(r"\belasticsearch\b|\bopensearch\b", re.I)),
    ("Datadog", re.compile(r"\bdatadog\b", re.I)),
    ("Prometheus / Grafana", re.compile(r"\bprometheus\b|\bgrafana\b", re.I)),
    ("Cloudflare", re.compile(r"\bcloudflare\b", re.I)),
    ("Vercel", re.compile(r"\bvercel\b", re.I)),
    ("GitHub Actions", re.compile(r"\bgithub actions\b", re.I)),
    ("gRPC", re.compile(r"\bgrpc\b", re.I)),
    ("GraphQL", re.compile(r"\bgraphql\b", re.I)),
    ("Temporal", re.compile(r"\btemporal\.io\b|\btemporal\s+workflow", re.I)),
    # Databases & Modern Data Stack
    ("PostgreSQL", re.compile(r"\bpostgres(?:ql)?\b", re.I)),
    ("MySQL", re.compile(r"\bmysql\b", re.I)),
    ("MongoDB", re.compile(r"\bmongodb\b", re.I)),
    ("DynamoDB", re.compile(r"\bdynamodb\b", re.I)),
    ("Snowflake", re.compile(r"\bsnowflake\b", re.I)),
    ("Databricks", re.compile(r"\bdatabricks\b", re.I)),
    ("BigQuery", re.compile(r"\bbigquery\b", re.I)),
    ("ClickHouse", re.compile(r"\bclickhouse\b", re.I)),
    ("Redshift", re.compile(r"\bredshift\b", re.I)),
    ("dbt", re.compile(r"\bdbt\b", re.I)),
    ("Airflow", re.compile(r"\bairflow\b", re.I)),
    ("Apache Spark", re.compile(r"\bapache\s+spark\b|\bpyspark\b|\bspark\s+(?:sql|streaming|ml|cluster|jobs?)\b|(?:hadoop|kafka|databricks|airflow|flink)[,/]\s*spark\b|\bspark[,/]\s*(?:hadoop|kafka|databricks|airflow|flink)\b", re.I)),
    ("Apache Flink", re.compile(r"\b(?:apache\s+)?flink\b", re.I)),
    ("Looker", re.compile(r"\blooker\b", re.I)),
    ("Tableau", re.compile(r"\btableau\b", re.I)),
    ("Power BI", re.compile(r"\bpower\s*bi\b", re.I)),
    # AI / ML / LLM
    ("PyTorch", re.compile(r"\bpytorch\b", re.I)),
    ("TensorFlow", re.compile(r"\btensorflow\b", re.I)),
    ("JAX", re.compile(r"\bjax\b(?=\s*[,/)]|\s+(?:and|or|flax|pytorch|tensorflow))", re.I)),
    ("CUDA / GPU", re.compile(r"\bcuda\b|\btensorrt\b|\btriton\s+inference", re.I)),
    ("Hugging Face", re.compile(r"\bhugging\s*face\b", re.I)),
    ("LangChain / LangGraph", re.compile(r"\blangchain\b|\blanggraph\b", re.I)),
    ("OpenAI", re.compile(r"\bopenai\b", re.I)),
    ("Anthropic / Claude", re.compile(r"\banthropic\b|\bclaude\b", re.I)),
    ("vLLM / SGLang", re.compile(r"\bvllm\b|\bsglang\b", re.I)),
    ("LLM / GenAI", re.compile(r"\bllms?\b|\blarge language models?\b|\bgenerative ai\b|\bgenai\b", re.I)),
    ("Vector DB / RAG", re.compile(r"\bpinecone\b|\bweaviate\b|\bqdrant\b|\bpgvector\b|\bmilvus\b|\bvector\s+database|\brag\s+(?:pipeline|system|architecture)", re.I)),
    ("MLflow / W&B", re.compile(r"\bmlflow\b|\bweights\s*&\s*biases\b|\bwandb\b", re.I)),
    # Frontend & Mobile
    ("React", re.compile(r"\breact(?:\.js|js)\b|\breact\s+native\b|\breact\b(?=\s*[,/)]|\s+(?:and|or|hooks|redux|typescript|next|components|frontend|ui))|\b(?:typescript|next\.js|redux|vue|angular|frontend)\b[^.\n]{0,40}\breact\b", re.I)),
    ("Next.js", re.compile(r"\bnext\.?js\b", re.I)),
    ("Vue.js", re.compile(r"\bvue(?:\.js|js)\b", re.I)),
    ("Angular", re.compile(r"\bangular(?:js)?\b", re.I)),
    ("React Native", re.compile(r"\breact\s+native\b", re.I)),
    ("Node.js", re.compile(r"\bnode\.?js\b", re.I)),
    ("Tailwind CSS", re.compile(r"\btailwind(?:\s*css)?\b", re.I)),
    ("Figma", re.compile(r"\bfigma\b", re.I)),
    # GTM / Sales / Finance / RevOps
    ("Salesforce", re.compile(r"\bsalesforce\b|\bsfdc\b", re.I)),
    ("HubSpot", re.compile(r"\bhubspot\b", re.I)),
    ("Clay", re.compile(r"\bclay\.com\b|\b(?:apollo|hubspot|salesforce|outreach|gong|enrich\w*)[^.\n]{0,40}\bclay\b|\bclay\b[^.\n]{0,40}\b(?:apollo|hubspot|salesforce|outreach|gong|enrich)", re.I)),
    ("Gong", re.compile(r"\bgong(?:\.io)?\b", re.I)),
    ("Outreach / Salesloft", re.compile(r"\boutreach\.io\b|\bsalesloft\b", re.I)),
    ("ZoomInfo / 6sense", re.compile(r"\bzoominfo\b|\bapollo\.io\b|\b6sense\b", re.I)),
    ("Marketo", re.compile(r"\bmarketo\b", re.I)),
    ("Zendesk", re.compile(r"\bzendesk\b", re.I)),
    ("Intercom", re.compile(r"\bintercom\b", re.I)),
    ("NetSuite", re.compile(r"\bnetsuite\b", re.I)),
    ("Workday", re.compile(r"\bWorkday\b(?!\s+(?:starts|ends|begins|hours|schedule))")),
    ("Stripe", re.compile(r"\bstripe\b", re.I)),
    ("Jira", re.compile(r"\bjira\b", re.I)),
]


CUSTOMER_BOILERPLATE_RE = re.compile(
    r"\b(?:customers?|clients?|companies|teams?|brands?|used by|trusted by)\b[^.\n]{0,45}\b(?:including|such as|like)\b[^.\n]{0,60}$",
    re.I,
)
BRAND_PRONE_TECH = frozenset(
    {"OpenAI", "Anthropic / Claude", "Stripe", "Figma", "Cloudflare", "Vercel", "Snowflake", "Databricks", "Datadog", "Clay"}
)


def extract_jd_tech_with_evidence(raw_text: str) -> tuple[list[str], dict[str, str]]:
    """Extract internal tech stack and verifiable verbatim JD excerpt for each matched technology."""
    if not raw_text:
        return [], {}
    plain = html_lib.unescape(raw_text)
    if "<" in plain:
        plain = html_lib.unescape(TAG_STRIP_RE.sub(" ", plain))
    plain_clean = re.sub(r"\s+", " ", plain).strip()
    found: list[str] = []
    evidence: dict[str, str] = {}
    for name, pat in JD_TECH_PATTERNS:
        matched_obj = None
        for m in pat.finditer(plain_clean):
            if name in BRAND_PRONE_TECH:
                prefix = plain_clean[max(0, m.start() - 90) : m.start()]
                if CUSTOMER_BOILERPLATE_RE.search(prefix):
                    continue
            matched_obj = m
            break
        if matched_obj is not None:
            found.append(name)
            start = max(0, matched_obj.start() - 35)
            end = min(len(plain_clean), matched_obj.end() + 45)
            snippet = plain_clean[start:end].strip()
            evidence[name] = f"...{snippet}..." if (start > 0 or end < len(plain_clean)) else snippet
    return found, evidence


def extract_jd_tech_stack(raw_text: str) -> list[str]:
    """Extract internal backend, cloud, data, AI, and GTM technologies mentioned in a job description."""
    found, _ = extract_jd_tech_with_evidence(raw_text)
    return found


@dataclass(frozen=True)
class AtsOptions:
    output_mode: str = "company_summary"  # "company_summary" | "job_postings"
    keyword_filter: str = ""
    remote_only: bool = False
    discover_from_website: bool = True
    max_jobs_per_company: int = 250
    timeout_seconds: float = 12.0
    api_base_override: str | None = None  # For deterministic local mock tests only


def _is_non_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.strip("[]"))
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return not ip.is_global


def validate_public_host(host: str, port: int | None = None) -> tuple[bool, str | None]:
    h = (host or "").strip().lower().strip(".")
    if not h:
        return False, "Empty host"
    if port not in ALLOWED_PORTS:
        return False, f"Blocked non-standard port: {port}"
    if h == "localhost" or any(h.endswith(sfx) for sfx in BLOCKED_HOST_SUFFIXES):
        return False, f"Blocked local/internal host: {h}"
    clean_ip = h.strip("[]")
    try:
        ipaddress.ip_address(clean_ip)
        if _is_non_public_ip(clean_ip):
            return False, f"Blocked non-public IP: {clean_ip}"
        return True, None
    except ValueError:
        pass
    try:
        for info in socket.getaddrinfo(h, None, proto=socket.IPPROTO_TCP):
            if _is_non_public_ip(info[4][0]):
                return False, f"Blocked host resolving to non-public IP: {info[4][0]}"
    except socket.gaierror:
        pass
    except Exception as exc:
        return False, f"Host validation error: {str(exc)[:80]}"
    return True, None


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        parsed = urllib.parse.urlparse(newurl)
        if parsed.scheme not in ("http", "https"):
            raise urllib.error.URLError(f"Blocked unsafe redirect scheme: {parsed.scheme}")
        ok, reason = validate_public_host(parsed.hostname or "", parsed.port)
        if not ok:
            raise urllib.error.URLError(f"SSRF redirect blocked: {reason}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _is_allowed_ats_host(host: str) -> bool:
    h = host.lower().strip(".")
    return h in ALLOWED_API_HOSTS or bool(ALLOWED_SUBDOMAIN_ATS_RE.match(h))


def parse_company_target(raw: str) -> dict[str, str | None]:
    """Parse raw company slug, domain, or direct ATS board URL (7 platforms)."""
    text = (raw or "").strip()
    if not text:
        return {"raw": text, "slug": "", "preferred_ats": None}

    lower = text.lower()
    preferred_ats: str | None = None
    slug = ""

    for ats_key, pat in ATS_URL_EXTRACTORS:
        m = pat.search(lower)
        if m and m.group(1) not in IGNORED_ATS_SLUGS:
            preferred_ats = ats_key
            slug = m.group(1)
            break

    if not preferred_ats:
        candidate = lower
        if "://" in candidate or "." in candidate:
            url_str = candidate if "://" in candidate else f"https://{candidate}"
            parsed = urllib.parse.urlparse(url_str)
            host = (parsed.hostname or "").strip(".")
            for sub in HIRING_SUBDOMAINS:
                if host.startswith(sub) and host.count(".") >= 2:
                    host = host[len(sub) :]
            slug = host.split(".")[0] if host else ""
        else:
            slug = candidate

    slug = SLUG_CLEAN_RE.sub("", slug).strip("-_")
    if slug in IGNORED_ATS_SLUGS and not preferred_ats:
        slug = ""
    return {"raw": text, "slug": slug, "preferred_ats": preferred_ats}


def _extract_domain_hint(raw: str) -> str | None:
    """Return clean domain (e.g. 'vercel.com') when user passed a domain or URL."""
    text = (raw or "").strip().lower()
    if not text or "." not in text:
        return None
    url_str = text if "://" in text else f"https://{text}"
    parsed = urllib.parse.urlparse(url_str)
    host = (parsed.hostname or "").strip(".")
    if host.startswith("www.") and host.count(".") >= 2:
        host = host[4:]
    if not host or "." not in host:
        return None
    # Skip if already an ATS board host
    if _is_allowed_ats_host(host) or any(
        s in host for s in ("greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "smartrecruiters.com")
    ):
        return None
    return host


def _fetch_json(url: str, timeout: float = 12.0, allow_loopback: bool = False) -> tuple[int | None, Any, str | None]:
    """Fetch JSON (with transparent gzip support) strictly from allowlisted ATS API hosts."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https"):
        return None, None, f"Blocked scheme: {parsed.scheme}"
    if not allow_loopback:
        if parsed.port not in ALLOWED_PORTS:
            return None, None, f"Blocked non-standard port: {parsed.port}"
        if not _is_allowed_ats_host(host):
            return None, None, f"Blocked non-ATS host: {host}"

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip, identity",
        },
        method="GET",
    )
    try:
        if allow_loopback and host in ("127.0.0.1", "localhost", "::1"):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        else:
            opener = urllib.request.build_opener(_SafeRedirectHandler())
        with opener.open(req, timeout=timeout) as resp:
            raw_bytes = resp.read(20_000_000)
            enc = (resp.headers.get("Content-Encoding") or "").lower()
            if "gzip" in enc and raw_bytes[:2] == b"\x1f\x8b":
                raw_bytes = gzip.decompress(raw_bytes)
            return resp.status, json.loads(raw_bytes.decode("utf-8", errors="replace")), None
    except urllib.error.HTTPError as err:
        return err.code, None, f"HTTP {err.code}"
    except Exception as exc:
        return None, None, str(exc)[:140]


def discover_ats_from_website(domain: str, timeout: float = 5.0) -> tuple[str, str] | None:
    """Safely inspect /careers, /jobs, and homepage HTML/redirects to discover real ATS board links."""
    ok, _ = validate_public_host(domain)
    if not ok:
        return None

    candidate_urls = (f"https://{domain}/careers", f"https://{domain}/jobs", f"https://{domain}")
    opener = urllib.request.build_opener(_SafeRedirectHandler())

    for url in candidate_urls:
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Encoding": "gzip, identity",
            },
            method="GET",
        )
        try:
            with opener.open(req, timeout=timeout) as resp:
                final_url = resp.geturl()
                raw_bytes = resp.read(300_000)
                if "gzip" in (resp.headers.get("Content-Encoding") or "").lower() and raw_bytes[:2] == b"\x1f\x8b":
                    raw_bytes = gzip.decompress(raw_bytes)
                body = raw_bytes.decode("utf-8", errors="replace")
                search_space = f"{final_url}\n{body}"
                for ats_key, pat in ATS_URL_EXTRACTORS:
                    for m in pat.finditer(search_space):
                        found_slug = SLUG_CLEAN_RE.sub("", m.group(1).lower()).strip("-_")
                        if found_slug and found_slug not in IGNORED_ATS_SLUGS:
                            return ats_key, found_slug
        except Exception:
            continue
    return None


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
        if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
            cleaned += "T00:00:00+00:00"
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
        jd_tech, jd_ev = extract_jd_tech_with_evidence(f"{title}\n{dept_str}\n{j.get('content') or ''}")
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Greenhouse",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept_str,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "mentioned_tech_stack": jd_tech,
                "mentioned_tech_stack_summary": ", ".join(jd_tech),
                "_tech_evidence": jd_ev,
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
        lists_text = " ".join(
            f"{item.get('text', '')} {item.get('content', '')}"
            for item in (j.get("lists") or [])
            if isinstance(item, dict)
        )
        jd_blob = f"{title}\n{dept}\n{j.get('descriptionPlain') or j.get('description') or ''}\n{lists_text}\n{j.get('additionalPlain') or ''}"
        jd_tech, jd_ev = extract_jd_tech_with_evidence(jd_blob)
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Lever",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "mentioned_tech_stack": jd_tech,
                "mentioned_tech_stack_summary": ", ".join(jd_tech),
                "_tech_evidence": jd_ev,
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
        jd_blob = f"{title}\n{dept}\n{j.get('descriptionPlain') or j.get('descriptionHtml') or ''}"
        jd_tech, jd_ev = extract_jd_tech_with_evidence(jd_blob)
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Ashby",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "mentioned_tech_stack": jd_tech,
                "mentioned_tech_stack_summary": ", ".join(jd_tech),
                "_tech_evidence": jd_ev,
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


def normalize_workable_jobs(slug: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    jobs_raw = payload.get("jobs") or []
    out: list[dict[str, Any]] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        title = str(j.get("title") or "").strip()
        dept = str(j.get("department") or "").strip()
        loc_parts = [str(j.get(k) or "").strip() for k in ("city", "state", "country") if j.get(k)]
        location = ", ".join(loc_parts)
        wp_raw = "Remote" if j.get("telecommuting") else ""
        workplace = _classify_workplace(location, wp_raw)
        cats = _classify_departments(title, dept)
        posted = j.get("published_on") or j.get("created_at")
        jd_tech, jd_ev = extract_jd_tech_with_evidence(f"{title}\n{dept}\n{j.get('description') or ''}")
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Workable",
                "job_id": str(j.get("shortcode") or ""),
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "mentioned_tech_stack": jd_tech,
                "mentioned_tech_stack_summary": ", ".join(jd_tech),
                "_tech_evidence": jd_ev,
                "location": location,
                "workplace_type": workplace,
                "is_remote": workplace == "Remote",
                "employment_type": str(j.get("employment_type") or ""),
                "compensation": "",
                "posted_at": str(posted) if posted else None,
                "days_since_posted": _parse_iso_days_ago(str(posted) if posted else None),
                "apply_url": str(j.get("url") or j.get("shortlink") or ""),
            }
        )
    return out


def normalize_smartrecruiters_jobs(slug: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    jobs_raw = payload.get("content") or []
    out: list[dict[str, Any]] = []
    for j in jobs_raw:
        if not isinstance(j, dict):
            continue
        title = str(j.get("name") or "").strip()
        dept_obj = j.get("department") or {}
        dept = str(dept_obj.get("label") or "").strip() if isinstance(dept_obj, dict) else ""
        loc_obj = j.get("location") or {}
        location = ""
        is_remote_flag = False
        if isinstance(loc_obj, dict):
            parts = [str(loc_obj.get(k) or "").strip() for k in ("city", "region", "country") if loc_obj.get(k)]
            location = ", ".join(parts)
            is_remote_flag = bool(loc_obj.get("remote"))
        workplace = _classify_workplace(location, "Remote" if is_remote_flag else "")
        cats = _classify_departments(title, dept)
        posted = j.get("releasedDate")
        job_id = str(j.get("id") or "")
        jd_tech = extract_jd_tech_stack(f"{title}\n{dept}")
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "SmartRecruiters",
                "job_id": job_id,
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "mentioned_tech_stack": jd_tech,
                "mentioned_tech_stack_summary": ", ".join(jd_tech),
                "location": location,
                "workplace_type": workplace,
                "is_remote": workplace == "Remote",
                "employment_type": str((j.get("typeOfEmployment") or {}).get("label") or ""),
                "compensation": "",
                "posted_at": str(posted) if posted else None,
                "days_since_posted": _parse_iso_days_ago(str(posted) if posted else None),
                "apply_url": f"https://jobs.smartrecruiters.com/{slug}/{job_id}" if job_id else "",
            }
        )
    return out


def normalize_recruitee_jobs(slug: str, payload: dict[str, Any]) -> list[dict[str, Any]]:
    offers = payload.get("offers") or []
    out: list[dict[str, Any]] = []
    for j in offers:
        if not isinstance(j, dict):
            continue
        title = str(j.get("title") or "").strip()
        dept = str(j.get("department") or "").strip()
        location = str(j.get("location") or j.get("city") or "").strip()
        wp_raw = "Remote" if j.get("remote") else ("Hybrid" if j.get("hybrid") else "")
        workplace = _classify_workplace(location, wp_raw)
        cats = _classify_departments(title, dept)
        posted = j.get("published_at") or j.get("created_at")
        jd_tech, jd_ev = extract_jd_tech_with_evidence(f"{title}\n{dept}\n{j.get('description') or ''}\n{j.get('requirements') or ''}")
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "Recruitee",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "mentioned_tech_stack": jd_tech,
                "mentioned_tech_stack_summary": ", ".join(jd_tech),
                "_tech_evidence": jd_ev,
                "location": location,
                "workplace_type": workplace,
                "is_remote": workplace == "Remote",
                "employment_type": str(j.get("employment_type_code") or ""),
                "compensation": "",
                "posted_at": str(posted) if posted else None,
                "days_since_posted": _parse_iso_days_ago(str(posted) if posted else None),
                "apply_url": str(j.get("careers_url") or ""),
            }
        )
    return out


def normalize_breezy_jobs(slug: str, payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, list):
        return []
    out: list[dict[str, Any]] = []
    for j in payload:
        if not isinstance(j, dict):
            continue
        title = str(j.get("name") or "").strip()
        dept = str(j.get("department") or "").strip()
        loc_obj = j.get("location") or {}
        location = str(loc_obj.get("name") or "").strip() if isinstance(loc_obj, dict) else ""
        wp_raw = "Remote" if isinstance(loc_obj, dict) and loc_obj.get("is_remote") else ""
        workplace = _classify_workplace(location, wp_raw)
        cats = _classify_departments(title, dept)
        posted = j.get("published_date") or j.get("creation_date")
        jd_tech = extract_jd_tech_stack(f"{title}\n{dept}\n{j.get('description') or ''}")
        out.append(
            {
                "company_slug": slug,
                "ats_provider": "BreezyHR",
                "job_id": str(j.get("id") or ""),
                "title": title,
                "department": dept,
                "role_categories": cats,
                "role_categories_summary": ", ".join(cats),
                "mentioned_tech_stack": jd_tech,
                "mentioned_tech_stack_summary": ", ".join(jd_tech),
                "location": location,
                "workplace_type": workplace,
                "is_remote": workplace == "Remote",
                "employment_type": str((j.get("type") or {}).get("name") or ""),
                "compensation": str(j.get("salary") or "").strip()[:100],
                "posted_at": str(posted) if posted else None,
                "days_since_posted": _parse_iso_days_ago(str(posted) if posted else None),
                "apply_url": str(j.get("url") or ""),
            }
        )
    return out


def fetch_company_ats(
    slug: str,
    preferred_ats: str | None,
    opts: AtsOptions,
    *,
    is_eu_lever: bool = False,
) -> tuple[str | None, list[dict[str, Any]], str | None]:
    """Probe up to 7 ATS public JSON APIs concurrently with gzip, pagination, and Greenhouse fallback."""
    allow_loopback = bool(opts.api_base_override)
    base = opts.api_base_override.rstrip("/") if opts.api_base_override else None
    qslug = urllib.parse.quote(slug)

    lever_host = "api.eu.lever.co" if is_eu_lever else "api.lever.co"
    endpoints: dict[str, str] = {
        "greenhouse": f"{base}/greenhouse/{qslug}" if base else f"https://boards-api.greenhouse.io/v1/boards/{qslug}/jobs?content=true",
        "ashby": f"{base}/ashby/{qslug}" if base else f"https://api.ashbyhq.com/posting-api/job-board/{qslug}?includeCompensation=true",
        "lever": f"{base}/lever/{qslug}" if base else f"https://{lever_host}/v0/postings/{qslug}?mode=json",
        "workable": f"{base}/workable/{qslug}" if base else f"https://apply.workable.com/api/v1/widget/accounts/{qslug}?details=true",
        "smartrecruiters": f"{base}/smartrecruiters/{qslug}" if base else f"https://api.smartrecruiters.com/v1/companies/{qslug}/postings?limit=100",
        "recruitee": f"{base}/recruitee/{qslug}" if base else f"https://{slug}.recruitee.com/api/offers/",
        "breezy": f"{base}/breezy/{qslug}" if base else f"https://{slug}.breezy.hr/json",
    }
    normalizers = {
        "greenhouse": ("Greenhouse", normalize_greenhouse_jobs),
        "ashby": ("Ashby", normalize_ashby_jobs),
        "lever": ("Lever", normalize_lever_jobs),
        "workable": ("Workable", normalize_workable_jobs),
        "smartrecruiters": ("SmartRecruiters", normalize_smartrecruiters_jobs),
        "recruitee": ("Recruitee", normalize_recruitee_jobs),
        "breezy": ("BreezyHR", normalize_breezy_jobs),
    }

    order = (
        [preferred_ats]
        if preferred_ats in endpoints
        else ["greenhouse", "ashby", "lever", "workable", "smartrecruiters", "recruitee", "breezy"]
    )

    def _try_one(ats_key: str) -> tuple[str, int | None, list[dict[str, Any]], str | None]:
        status, data, err = _fetch_json(endpoints[ats_key], timeout=opts.timeout_seconds, allow_loopback=allow_loopback)

        # Fallback 1: Greenhouse giant board ?content=true timeout/truncation -> retry lightweight ?content=false
        if ats_key == "greenhouse" and not base and (status != 200 or data is None) and status != 404:
            status, data, err = _fetch_json(
                f"https://boards-api.greenhouse.io/v1/boards/{qslug}/jobs",
                timeout=opts.timeout_seconds,
                allow_loopback=False,
            )

        # Fallback 2: Lever EU fallback if US Lever returned 404
        if ats_key == "lever" and not base and not is_eu_lever and status == 404:
            status, data, err = _fetch_json(
                f"https://api.eu.lever.co/v0/postings/{qslug}?mode=json",
                timeout=opts.timeout_seconds,
                allow_loopback=False,
            )

        if status == 200 and data is not None:
            provider_label, norm_fn = normalizers[ats_key]
            jobs = norm_fn(slug, data)

            # SmartRecruiters pagination (fetch up to 300 roles if totalFound > 100)
            if ats_key == "smartrecruiters" and not base and isinstance(data, dict):
                total_found = int(data.get("totalFound") or len(jobs))
                for offset in (100, 200):
                    if len(jobs) >= total_found or offset >= total_found:
                        break
                    st2, d2, _ = _fetch_json(
                        f"https://api.smartrecruiters.com/v1/companies/{qslug}/postings?limit=100&offset={offset}",
                        timeout=opts.timeout_seconds,
                        allow_loopback=False,
                    )
                    if st2 == 200 and d2:
                        more = norm_fn(slug, d2)
                        if not more:
                            break
                        jobs.extend(more)
                    else:
                        break

            if jobs or preferred_ats == ats_key:
                return provider_label, status, jobs, None
            return provider_label, status, [], None
        return normalizers[ats_key][0], status, [], err

    if len(order) == 1:
        label, status, jobs, err = _try_one(order[0])
        if status == 200:
            return label, jobs, None
        return None, [], err or f"{label} board not found for '{slug}'"

    # Wait for all 7 ATS probes and pick the primary board with the most active jobs
    # (prevents abandoned legacy boards or empty 200 responses from masking the real ATS)
    non_empty_hits: list[tuple[str, list[dict[str, Any]]]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(order)) as pool:
        futs = {pool.submit(_try_one, k): k for k in order}
        for fut in concurrent.futures.as_completed(futs):
            label, status, jobs, _ = fut.result()
            if status == 200 and jobs:
                non_empty_hits.append((label, jobs))

    if non_empty_hits:
        best_label, best_jobs = max(non_empty_hits, key=lambda pair: len(pair[1]))
        return best_label, best_jobs, None
    return None, [], f"No active public ATS board found across 7 platforms for '{slug}'"


def compute_buying_signal_score(
    total_jobs: int,
    eng_count: int,
    ai_count: int,
    sales_count: int,
    exec_count: int,
    new_7d_count: int,
) -> int:
    if total_jobs <= 0:
        return 0
    score = 0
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
    score += min(18, eng_count * 3)
    score += min(12, ai_count * 6)
    score += min(12, sales_count * 3)
    score += min(8, exec_count * 4)
    score += min(15, new_7d_count * 3)
    return min(100, score)


def summarize_company_signals(
    raw_input: str,
    slug: str,
    ats_provider: str | None,
    jobs: list[dict[str, Any]],
    error: str | None,
    elapsed_ms: float,
    discovery_source: str = "slug_probe",
    total_unfiltered_roles: int | None = None,
) -> dict[str, Any]:
    checked_at = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    total = len(jobs)
    unfiltered_total = total_unfiltered_roles if total_unfiltered_roles is not None else total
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
    exec_links: list[str] = []
    for j in jobs:
        t = j["title"]
        if t and t not in unique_titles and len(unique_titles) < 6:
            unique_titles.append(t)
        if "executive" in (j.get("role_categories") or []) and len(exec_links) < 4:
            url = j.get("apply_url") or ""
            exec_links.append(f"{t} ({url})" if url else t)

    self_tokens = {re.sub(r"[^a-z0-9]+", "", slug.lower())}
    dom_hint = _extract_domain_hint(raw_input)
    if dom_hint:
        self_tokens.add(re.sub(r"[^a-z0-9]+", "", dom_hint.split(".")[0].lower()))
    self_tokens.discard("")

    tech_counts: dict[str, int] = {}
    tech_evidence: dict[str, str] = {}
    for j in jobs:
        ev_map = j.get("_tech_evidence") or {}
        for tech in j.get("mentioned_tech_stack") or []:
            tech_tokens = [re.sub(r"[^a-z0-9]+", "", part.lower()) for part in tech.split("/")]
            if any(st in tech_tokens for st in self_tokens):
                continue
            tech_counts[tech] = tech_counts.get(tech, 0) + 1
            if tech not in tech_evidence and tech in ev_map:
                tech_evidence[tech] = f"{ev_map[tech]} [{j.get('title', '')[:45]}]"
    sorted_tech = sorted(tech_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    hired_tech_stack = [k for k, _ in sorted_tech[:15]]
    hired_tech_stack_summary = ", ".join(f"{k} ({v})" for k, v in sorted_tech[:10])
    evidence_items = [f"{k}: {tech_evidence[k]}" for k in hired_tech_stack[:5] if k in tech_evidence]

    return {
        "schema_version": SCHEMA_VERSION,
        "input": raw_input,
        "company_slug": slug,
        "ats_provider": ats_provider or "Not Found",
        "discovery_source": discovery_source,
        "is_actively_hiring": unfiltered_total > 0,
        "buying_signal_score": score,
        "total_open_roles": total,
        "total_unfiltered_roles": unfiltered_total,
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
        "hired_tech_stack": hired_tech_stack,
        "hired_tech_stack_summary": hired_tech_stack_summary,
        "jd_tech_evidence": evidence_items,
        "evidence_summary": " | ".join(evidence_items[:4]),
        "executive_role_links": exec_links,
        "top_departments_summary": ", ".join(top_depts),
        "sample_open_titles": " | ".join(unique_titles),
        "checked_at_utc": checked_at,
        "elapsed_ms": round(elapsed_ms, 1),
        "error": error,
    }


def _strip_internal_fields(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for j in jobs:
        row = {k: v for k, v in j.items() if not k.startswith("_")}
        row["schema_version"] = SCHEMA_VERSION
        cleaned.append(row)
    return cleaned


def compact_ats_record(record: dict[str, Any]) -> dict[str, Any]:
    """Compact LLM/MCP-friendly projection (~60% fewer tokens while retaining key signals & evidence)."""
    keys = (
        "schema_version",
        "company_slug",
        "ats_provider",
        "discovery_source",
        "is_actively_hiring",
        "buying_signal_score",
        "total_open_roles",
        "engineering_roles",
        "ai_ml_roles",
        "sales_gtm_roles",
        "executive_roles",
        "new_roles_last_7d",
        "hired_tech_stack_summary",
        "evidence_summary",
        "executive_role_links",
        "change_status",
        "has_changes",
        "hiring_signal_alerts",
        "diff_summary",
        "title",
        "department",
        "location",
        "compensation",
        "mentioned_tech_stack_summary",
        "apply_url",
        "error",
    )
    return {k: record[k] for k in keys if k in record}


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
            or kw in j.get("mentioned_tech_stack_summary", "").lower()
        ]
    if apply_limit:
        return filtered[: max(1, opts.max_jobs_per_company)]
    return filtered


def analyze_company_with_raw(
    raw_target: str,
    opts: AtsOptions | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Analyze one company across 7 ATS APIs with Domain-First /careers discovery.

    Returns (output_rows, unfiltered_all_jobs) so Diff tracking always runs on unfiltered jobs.
    """
    cfg = opts or AtsOptions()
    parsed = parse_company_target(raw_target)
    slug = parsed["slug"] or ""
    preferred_ats = parsed["preferred_ats"]
    is_eu_lever = "jobs.eu.lever.co" in (raw_target or "").lower()
    start = time.perf_counter()

    domain_hint = _extract_domain_hint(raw_target) if not preferred_ats else None
    if not slug and not domain_hint:
        elapsed = (time.perf_counter() - start) * 1000.0
        if cfg.output_mode == "company_summary":
            return [summarize_company_signals(raw_target, "", None, [], "Invalid company/board target", elapsed, "invalid")], []
        return [], []

    ats_provider: str | None = None
    all_jobs: list[dict[str, Any]] = []
    err: str | None = None
    discovery_source = "direct_url" if preferred_ats else "slug_probe"

    # Domain-first discovery: when user supplies a company domain (e.g. clay.com), check /careers FIRST
    # to avoid colliding with an unrelated company's slug on another ATS!
    if domain_hint and cfg.discover_from_website and not cfg.api_base_override:
        discovered = discover_ats_from_website(domain_hint, timeout=min(5.0, cfg.timeout_seconds))
        if discovered:
            found_ats, found_slug = discovered
            found_provider, found_jobs, found_err = fetch_company_ats(found_slug, found_ats, cfg)
            if found_provider:
                ats_provider, all_jobs, err = found_provider, found_jobs, found_err
                slug = found_slug
                discovery_source = "website_careers_crawl"

    # Direct URL or fallback concurrent 7-ATS slug probe
    if ats_provider is None and slug:
        ats_provider, all_jobs, err = fetch_company_ats(slug, preferred_ats, cfg, is_eu_lever=is_eu_lever)

    apply_limit = cfg.output_mode == "job_postings"
    filtered = filter_jobs(all_jobs, cfg, apply_limit=apply_limit)
    elapsed = (time.perf_counter() - start) * 1000.0

    if cfg.output_mode == "job_postings":
        return _strip_internal_fields(filtered), all_jobs

    if not ats_provider:
        discovery_source = "not_found"
    summary = summarize_company_signals(
        raw_target,
        slug,
        ats_provider,
        filtered,
        err,
        elapsed,
        discovery_source,
        total_unfiltered_roles=len(all_jobs),
    )
    return [summary], all_jobs


def analyze_company(raw_target: str, opts: AtsOptions | None = None) -> list[dict[str, Any]]:
    """Analyze one company across 7 ATS APIs + domain-first /careers discovery."""
    rows, _ = analyze_company_with_raw(raw_target, opts)
    return rows


def analyze_companies_batch(
    raw_targets: list[str],
    opts: AtsOptions | None = None,
    max_concurrency: int = 8,
) -> list[dict[str, Any]]:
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
