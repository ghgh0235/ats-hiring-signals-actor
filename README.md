# Modern ATS Hiring Signals, JD Internal Tech Stack & Change Monitor (7 ATS Platforms — v4.0)

Turn any list of target companies into **real-time B2B buying-intent hiring signals**, **70+ internal backend/cloud/data/AI/GTM technologies mined directly from Job Descriptions (with verbatim JD evidence snippets)**, and **repost-proof weekly hiring change alerts (`trackChanges: true`)** across **7 major modern ATS platforms — Greenhouse, Ashby, Lever (US & EU), Workable, SmartRecruiters, Recruitee, and BreezyHR** — with **domain-first `/careers` discovery** (eliminates slug collisions like `clay.com` -> `claylabs`) and **fair atomic billing (\$0 charged when `Not Found`)**.

> **Zero browsers, zero proxy overhead:** Queries official public JSON job board APIs directly. Auto-detects which ATS a company uses from just a name, domain, or board URL, and finishes in seconds at near-zero platform compute cost.

---

## Why outbound, recruiting & AI teams use this Actor

| Capability | General Job Board Scrapers (LinkedIn / Indeed) | This Actor (`ats-hiring-signals-jobs`) |
| :--- | :--- | :--- |
| **Proxy / Block Overhead** | High (residential proxies & browser retries) | **Zero** — official public JSON APIs |
| **Auto-Detect ATS** | Not applicable | **Automatic across 7 ATS platforms** (Greenhouse, Ashby, Lever, Workable, SmartRecruiters, Recruitee, BreezyHR) + `/careers` website fallback |
| **Internal Tech Stack (from JDs) + Proof** | Not extracted | **70+ backend, cloud, data, AI/LLM & GTM tools** (`Python`, `Kubernetes`, `Snowflake`, `PyTorch`, `Salesforce`, `Clay`) with **verbatim JD evidence snippets** (`evidence_summary`) |
| **Persistent Hiring Change Alerts (Diff)** | Snapshot only | **Built-in (`trackChanges: true`)** — repost-proof `(title, location)` fingerprinting detects new VP/C-level hires (`FIRST_EXEC_HIRE`), GTM/AI surges, ATS upgrades & newly added JD tech |
| **Domain-First Discovery** | Blind slug collisions | Checks company `/careers` first when given a domain so `clay.com` resolves cleanly to its real Ashby board (`claylabs`) |
| **AI Agent Compact Mode (`outputProfile`)** | Bloated JSON | **`compact` profile (~60% fewer tokens)** built specifically for Apify MCP / LLM agents |
| **Buying-Intent Signal Score** | Raw postings only | **0–100 `buying_signal_score`** (Eng, AI/ML, Sales/GTM, Exec, 7d velocity) |
| **Salary & Remote Detection** | Often missing or noisy | **Native** compensation ranges (Ashby/Lever) & remote ratio % |
| **Output Modes** | Single format | **2 modes:** 1-row-per-company summary (Clay) OR 1-row-per-job (Recruiting) |
| **Pricing Model** | Heavy compute + monthly rental | **Pay-Per-Event (`record-extracted`) — Free on `Not Found`**, automatic deduplication |

---

## Two output modes for two high-value workflows

1. **`company_summary` (Default — Best for Clay, Sales & VC/PE Sourcing):**
   Returns **1 flat row per company** with detected ATS, total open roles, role counts by Engineering / AI-ML / Sales-GTM / Product-Design / Executive, 7-day and 30-day hiring velocity, remote ratio %, salary disclosure count, top departments, and a transparent 0–100 `buying_signal_score`.
2. **`job_postings` (Best for Recruiting, Job Boards & Competitor Alerts):**
   Returns **1 structured row per open job** with title, department, role categories, location, remote/hybrid classification, disclosed compensation, posting date, days open, and direct apply URL.

---

## Example Input

```json
{
  "companies": [
    "stripe",
    "figma",
    "linear",
    "anthropic"
  ],
  "outputMode": "company_summary",
  "keywordFilter": "",
  "remoteOnly": false,
  "maxJobsPerCompany": 250,
  "maxConcurrency": 8
}
```

*Accepts plain slugs (`stripe`, `linear`), company domains (`https://figma.com/careers`), or direct board URLs (`https://jobs.ashbyhq.com/linear`, `https://boards.greenhouse.io/anthropic`).*

---

## Real Output Example (Live Run — `linear` on Ashby)

```json
{
  "input": "linear",
  "company_slug": "linear",
  "ats_provider": "Ashby",
  "is_actively_hiring": true,
  "buying_signal_score": 70,
  "total_open_roles": 32,
  "engineering_roles": 11,
  "ai_ml_roles": 1,
  "sales_gtm_roles": 20,
  "product_design_roles": 7,
  "executive_roles": 0,
  "new_roles_last_7d": 2,
  "new_roles_last_30d": 5,
  "remote_roles": 32,
  "remote_ratio_pct": 100.0,
  "roles_with_salary_disclosed": 9,
  "top_departments_summary": "GTM (19), Product (10), Operations (3)",
  "sample_open_titles": "Senior / Staff Fullstack Engineer | Senior / Staff Product Engineer | Product Engineer | Product Manager",
  "checked_at_utc": "2026-12-20T13:11:47Z",
  "error": null
}
```

---

## Key Output Fields (`company_summary` mode)

| Field | Type | Description |
| :--- | :--- | :--- |
| `company_slug` / `ats_provider` | string | Normalized slug and auto-detected ATS (`Greenhouse`, `Ashby`, `Lever`, `Workable`, `SmartRecruiters`, `Recruitee`, `BreezyHR`, or `Not Found`) |
| `buying_signal_score` | integer (0–100) | Composite score combining hiring volume, Engineering/AI investment, GTM/Exec hires, and 7d velocity |
| `hired_tech_stack` / `hired_tech_stack_summary` | array / string | Top internal backend, cloud, data warehouse, AI/LLM, and GTM technologies mined directly from active JDs with role counts |
| `jd_tech_evidence` / `evidence_summary` | array / string | Exact verbatim JD snippets proving why each internal technology was detected (zero black box) |
| `executive_role_links` | array | Direct apply links for open VP / Head / Director / C-suite roles |
| `change_status` / `hiring_signal_alerts` / `diff_summary` | string / array / string | When `trackChanges: true`: new/closed roles (repost-proof, 2-run hysteresis), `FIRST_EXEC_HIRE`, `GTM_HIRING_SURGE`, `AI_TEAM_EXPANSION`, `ATS_UPGRADED`, `newly_mentioned_tech_stack` |

---

## Transparent Monthly Monitoring Cost Guide (`$1.50 / 1,000` companies)

| Workflow | Frequency | Companies / Run | Est. Event Cost / Month |
| :--- | :--- | :--- | :--- |
| **One-off Clay account list enrichment** | 1× | 1,000 companies | **\$1.50** |
| **Weekly hiring & exec-hire Diff monitor** (`trackChanges: true`) | 4× / month | 500 accounts | **\$3.00 / mo** |
| **Weekly change-only Slack/n8n alerts** (`onlyOutputChanges: true`, ~15% change/wk) | 4× / month | 1,000 accounts | **\$1.50 baseline + ~\$0.90 / mo** |

*Companies returning `Not Found` or transient errors are always **\$0** and never overwrite healthy Diff baselines.*
| `total_open_roles` | integer | Total active open roles across the company's public job board |
| `engineering_roles` / `ai_ml_roles` | integer | Open roles matching Engineering and AI/ML/LLM/Data Science keywords |
| `sales_gtm_roles` / `executive_roles` | integer | Open roles in Sales/Marketing/GTM and VP/Head/Director/C-Suite leadership |
| `new_roles_last_7d` / `new_roles_last_30d` | integer | Hiring velocity—freshly published postings in the last 7 and 30 days |
| `remote_ratio_pct` | number | Percentage of open roles explicitly supporting Remote work |
| `roles_with_salary_disclosed` | integer | Count of open postings disclosing compensation ranges |
| `top_departments_summary` | string | Top hiring departments/functions with open headcount |

---

## Integrations (Clay, n8n, Make, API & MCP)

### Call via Apify API (`cURL`)

```bash
curl -X POST "https://api.apify.com/v2/acts/ghgh0235~ats-hiring-signals-actor/run-sync-get-dataset-items?token=YOUR_APIFY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"companies": ["stripe", "figma", "linear", "anthropic"], "outputMode": "company_summary"}'
```

### Use in Clay, n8n, or Make

* Add the **Apify** integration, pick `ghgh0235/ats-hiring-signals-actor`, and map your company domain/name column to `companies`.
* Trigger personalized outbound when `ai_ml_roles >= 3` or `new_roles_last_7d >= 5`.

### Use with AI Agents (MCP)

Connect through **Apify MCP Server** inside ChatGPT, Claude, or Cursor to research hiring momentum on target accounts in real time.

---

## FAQ

**How does pricing work?**
This Actor uses **Pay-Per-Event (`record-extracted`)** billing with **fair billing**: in `company_summary` mode you only pay for **verified companies where an active ATS board was found ($0 for `Not Found` or errors)**; in `job_postings` mode you pay per **extracted job posting** (capped by `maxJobsPerCompany`).

**Is it safe and compliant?**
Yes. It only reads official public job board JSON endpoints from allowlisted ATS hosts (Greenhouse, Ashby, Lever, Workable, SmartRecruiters, Recruitee, BreezyHR) with strict SSRF protections and zero private scraping.
