"""Zero-dependency JSON-RPC 2.0 MCP Server for Modern ATS Hiring Signals."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.ats_engine import AtsOptions, analyze_companies_batch

SERVER_INFO = {"name": "ats-hiring-signals-mcp", "version": "1.0.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "get_company_hiring_signals",
        "description": (
            "Auto-detect Greenhouse, Lever, or Ashby job boards for one or more companies and return "
            "B2B buying-intent hiring signals (open role counts by Engineering/AI/Sales/Exec, 7d velocity, remote ratio, and 0-100 signal score)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "companies": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Company names, domains, or ATS board URLs (max 30).",
                },
                "keyword_filter": {"type": "string", "default": ""},
                "remote_only": {"type": "boolean", "default": False},
            },
            "required": ["companies"],
        },
    },
    {
        "name": "get_company_open_jobs",
        "description": "Fetch individual structured open job postings (title, department, location, remote status, salary if disclosed, apply URL) from Greenhouse, Lever, or Ashby.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "company": {"type": "string", "description": "Company slug, domain, or ATS URL."},
                "keyword_filter": {"type": "string", "default": ""},
                "remote_only": {"type": "boolean", "default": False},
                "max_jobs": {"type": "integer", "default": 50},
            },
            "required": ["company"],
        },
    },
]


def handle_mcp_request(msg: dict[str, Any]) -> dict[str, Any] | None:
    req_id = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO},
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "get_company_hiring_signals":
                companies = [str(c) for c in (args.get("companies") or [])[:30]]
                if not companies:
                    raise ValueError("Missing non-empty 'companies' array")
                opts = AtsOptions(
                    output_mode="company_summary",
                    keyword_filter=str(args.get("keyword_filter") or ""),
                    remote_only=bool(args.get("remote_only", False)),
                )
                data = analyze_companies_batch(companies, opts=opts, max_concurrency=8)
            elif name == "get_company_open_jobs":
                company = str(args.get("company") or "").strip()
                if not company:
                    raise ValueError("Missing required 'company'")
                opts = AtsOptions(
                    output_mode="job_postings",
                    keyword_filter=str(args.get("keyword_filter") or ""),
                    remote_only=bool(args.get("remote_only", False)),
                    max_jobs_per_company=max(1, min(200, int(args.get("max_jobs", 50)))),
                )
                data = analyze_companies_batch([company], opts=opts, max_concurrency=1)
            else:
                return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(data, indent=2, ensure_ascii=False)}],
                    "structuredContent": {"results": data},
                    "isError": False,
                },
            }
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        resp = handle_mcp_request(json.loads(line))
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
