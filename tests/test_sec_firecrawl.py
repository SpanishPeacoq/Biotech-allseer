from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

import duckdb

from allseer.connectors.firecrawl import (
    ingest_disclosure_url,
    require_firecrawl_api_key,
)
from allseer.connectors.sec_edgar import (
    fetch_sec_json,
    ingest_sec_edgar,
    require_sec_user_agent,
)
from allseer.registry import build_registry


def fake_sec_fetcher(url: str, headers: dict[str, str]) -> dict[str, Any]:
    assert "User-Agent" in headers and headers["User-Agent"]
    if "submissions/CIK0000059478" in url:
        return {
            "filings": {
                "recent": {
                    "form": ["10-Q", "8-K", "10-K"],
                    "filingDate": ["2026-10-29", "2026-10-15", "2026-02-12"],
                    "reportDate": ["2026-09-30", "2026-10-15", "2025-12-31"],
                    "accessionNumber": [
                        "0000059478-26-000108",
                        "0000059478-26-000099",
                        "0000059478-26-000013",
                    ],
                    "primaryDocument": ["lly-20260930.htm", "f8k.htm", "lly-20251231.htm"],
                }
            }
        }
    if "companyfacts/CIK0000059478" in url:
        return {
            "facts": {
                "us-gaap": {
                    "RevenueFromContractWithCustomerExcludingAssessedTax": {
                        "units": {
                            "USD": [
                                {
                                    "form": "10-K",
                                    "fp": "FY",
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "val": 45000000000,
                                    "filed": "2026-02-12",
                                }
                            ]
                        }
                    }
                }
            }
        }
    if "companyfacts/CIK0000353278" in url:
        return {
            "facts": {
                "ifrs-full": {
                    "Revenue": {
                        "units": {
                            "DKK": [
                                {
                                    "form": "20-F",
                                    "fp": "FY",
                                    "start": "2025-01-01",
                                    "end": "2025-12-31",
                                    "val": 290000000000,
                                    "filed": "2026-02-05",
                                }
                            ]
                        }
                    }
                }
            }
        }
    return {"filings": {"recent": {"form": [], "filingDate": [], "reportDate": [], "accessionNumber": [], "primaryDocument": []}}, "facts": {}}


class SecAndFirecrawlTests(unittest.TestCase):
    def test_missing_credentials_fail_safely_without_defaults(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                require_sec_user_agent()
            with self.assertRaises(ValueError):
                require_firecrawl_api_key()

    def test_https_enforced_for_sec_and_firecrawl(self) -> None:
        with self.assertRaises(ValueError):
            fetch_sec_json("http://data.sec.gov/submissions/CIK0000059478.json", {"User-Agent": "Test/1.0"})
        with self.assertRaises(ValueError):
            ingest_disclosure_url(
                "http://investor.lilly.com/release",
                api_key="test-key",
                poster=lambda _u, _p, _h: {"data": {"markdown": "ok"}},
            )

    def test_sec_edgar_loads_filings_and_usd_dkk_revenues_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw_sec"
            build_registry(db_path=db_path)

            first = ingest_sec_edgar(
                db_path=db_path,
                raw_dir=raw_dir,
                user_agent="Biotech-allseer/0.1 (test@example.com)",
                fetcher=fake_sec_fetcher,
            )
            second = ingest_sec_edgar(
                db_path=db_path,
                raw_dir=raw_dir,
                user_agent="Biotech-allseer/0.1 (test@example.com)",
                fetcher=fake_sec_fetcher,
            )
            self.assertEqual(first, second)
            self.assertEqual(first.filings_loaded, 2)  # 10-Q + 10-K (8-K excluded)
            self.assertEqual(first.revenue_rows_loaded, 2)  # LLY USD + NVO DKK

            with duckdb.connect(str(db_path)) as con:
                currencies = {
                    (r[0], r[1], r[2])
                    for r in con.execute(
                        "SELECT sponsor_ticker, currency, measure_type FROM fact_company_revenue"
                    ).fetchall()
                }
                self.assertEqual(
                    currencies,
                    {
                        ("LLY", "USD", "reported_company_net_revenue"),
                        ("NVO", "DKK", "reported_company_net_revenue"),
                    },
                )
                ts = con.execute(
                    "SELECT fetched_at_utc FROM fact_sec_filing LIMIT 1"
                ).fetchone()[0]
                parsed = datetime.fromisoformat(ts)
                self.assertIsNotNone(parsed.tzinfo)
                self.assertEqual(parsed.utcoffset().total_seconds(), 0)

    def test_firecrawl_ingests_disclosure_without_leaking_api_key(self) -> None:
        secret = "fc-super-secret-test-key-999"
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw_fc"

            def fake_post(url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
                self.assertEqual(headers["Authorization"], f"Bearer {secret}")
                self.assertEqual(payload["url"], "https://investor.lilly.com/q3-2026-release")
                return {
                    "success": True,
                    "data": {
                        "markdown": "# Q3 2026 Results\nMounjaro revenue reached $4.2B.",
                        "metadata": {"title": "Lilly Q3 2026 Earnings Release"},
                    },
                }

            doc_id = ingest_disclosure_url(
                "https://investor.lilly.com/q3-2026-release",
                source_category="ir_earnings",
                molecule_id="mol_tirzepatide",
                product_id="prod_mounjaro",
                publish_date="2026-10-29",
                db_path=db_path,
                raw_dir=raw_dir,
                api_key=secret,
                poster=fake_post,
            )
            with duckdb.connect(str(db_path)) as con:
                row = con.execute(
                    """
                    SELECT doc_id, title, source_category, raw_snapshot_ref
                    FROM fact_disclosure_document
                    """
                ).fetchone()
                self.assertEqual(row[0], doc_id)
                self.assertEqual(row[1], "Lilly Q3 2026 Earnings Release")
                self.assertEqual(row[2], "ir_earnings")
                snap_text = (raw_dir / row[3]).read_text(encoding="utf-8")
                self.assertNotIn(secret, snap_text)


if __name__ == "__main__":
    unittest.main()
