"""Unit and local mock HTTP tests for ats-hiring-signals-actor."""

from __future__ import annotations

import http.server
import json
import socketserver
import sys
import threading
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from src import ats_engine, mcp_server  # noqa: E402


class TestAtsParsingAndSecurity(unittest.TestCase):
    def test_parse_company_targets(self) -> None:
        self.assertEqual(
            ats_engine.parse_company_target("https://boards.greenhouse.io/stripe/jobs/123"),
            {"raw": "https://boards.greenhouse.io/stripe/jobs/123", "slug": "stripe", "preferred_ats": "greenhouse"},
        )
        self.assertEqual(
            ats_engine.parse_company_target("https://jobs.ashbyhq.com/linear"),
            {"raw": "https://jobs.ashbyhq.com/linear", "slug": "linear", "preferred_ats": "ashby"},
        )
        self.assertEqual(
            ats_engine.parse_company_target("https://jobs.lever.co/spotify"),
            {"raw": "https://jobs.lever.co/spotify", "slug": "spotify", "preferred_ats": "lever"},
        )
        self.assertEqual(
            ats_engine.parse_company_target("https://www.figma.com/careers"),
            {"raw": "https://www.figma.com/careers", "slug": "figma", "preferred_ats": None},
        )

    def test_host_allowlist_blocks_ssrf_targets(self) -> None:
        status, data, err = ats_engine._fetch_json("http://169.254.169.254/latest/meta-data/", allow_loopback=False)
        self.assertIsNone(status)
        self.assertIsNone(data)
        self.assertIn("Blocked non-ATS host", err or "")


class _MockAtsServer(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/greenhouse/acme":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "jobs": [
                            {
                                "id": 101,
                                "title": "Senior Machine Learning Engineer",
                                "location": {"name": "Remote - US"},
                                "departments": [{"name": "AI Engineering"}],
                                "first_published": "2026-12-19T10:00:00Z",
                                "absolute_url": "https://boards.greenhouse.io/acme/jobs/101",
                            },
                            {
                                "id": 102,
                                "title": "Enterprise Account Executive",
                                "location": {"name": "New York, NY"},
                                "departments": [{"name": "Sales"}],
                                "first_published": "2026-12-18T10:00:00Z",
                                "absolute_url": "https://boards.greenhouse.io/acme/jobs/102",
                            },
                        ]
                    }
                ).encode()
            )
        elif self.path == "/ashby/linear":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "jobs": [
                            {
                                "id": "a1",
                                "title": "Staff Product Engineer",
                                "location": "Remote",
                                "department": "Engineering",
                                "isRemote": True,
                                "employmentType": "FullTime",
                                "publishedAt": "2026-12-19T00:00:00Z",
                                "compensation": {"compensationTierSummary": "$200K - $260K"},
                                "jobUrl": "https://jobs.ashbyhq.com/linear/a1",
                            }
                        ]
                    }
                ).encode()
            )
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


class TestMockAtsEndToEndAndMcp(unittest.TestCase):
    def test_auto_discovery_summary_and_job_postings_modes(self) -> None:
        with socketserver.TCPServer(("127.0.0.1", 0), _MockAtsServer) as httpd:
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                summary_rows = ats_engine.analyze_companies_batch(
                    ["acme", "linear"],
                    opts=ats_engine.AtsOptions(output_mode="company_summary", api_base_override=base),
                )
                self.assertEqual(len(summary_rows), 2)
                acme = summary_rows[0]
                self.assertEqual(acme["ats_provider"], "Greenhouse")
                self.assertEqual(acme["total_open_roles"], 2)
                self.assertEqual(acme["engineering_roles"], 1)
                self.assertEqual(acme["ai_ml_roles"], 1)
                self.assertEqual(acme["sales_gtm_roles"], 1)
                self.assertGreater(acme["buying_signal_score"], 0)

                linear = summary_rows[1]
                self.assertEqual(linear["ats_provider"], "Ashby")
                self.assertEqual(linear["roles_with_salary_disclosed"], 1)

                jobs_rows = ats_engine.analyze_company(
                    "acme",
                    opts=ats_engine.AtsOptions(output_mode="job_postings", remote_only=True, api_base_override=base),
                )
                self.assertEqual(len(jobs_rows), 1)
                self.assertEqual(jobs_rows[0]["title"], "Senior Machine Learning Engineer")
            finally:
                httpd.shutdown()

    def test_mcp_protocol_tools_list(self) -> None:
        resp = mcp_server.handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert resp is not None
        names = [t["name"] for t in resp["result"]["tools"]]
        self.assertEqual(names, ["get_company_hiring_signals", "get_company_open_jobs"])


if __name__ == "__main__":
    unittest.main()
