"""SEC EDGAR filings and XBRL company revenue connector (PRD-005)."""

from __future__ import annotations

import argparse
import json
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import duckdb

from allseer.registry import default_db_path

SEC_SUBMISSIONS_BASE = "https://data.sec.gov/submissions"
SEC_COMPANYFACTS_BASE = "https://data.sec.gov/api/xbrl/companyfacts"
SEC_ARCHIVES_BASE = "https://www.sec.gov/Archives/edgar/data"
TARGET_FORMS = {"10-K", "10-Q", "20-F", "6-K"}
REVENUE_TAGS = (
    ("us-gaap", "RevenueFromContractWithCustomerExcludingAssessedTax"),
    ("us-gaap", "Revenues"),
    ("ifrs-full", "Revenue"),
)

GetJsonWithHeadersFn = Callable[[str, dict[str, str]], dict[str, Any]]


def default_raw_dir() -> Path:
    return Path.cwd() / "data" / "raw" / "sec_edgar"


@dataclass(frozen=True)
class SecIngestCounts:
    filings_loaded: int
    revenue_rows_loaded: int


def require_sec_user_agent(user_agent: str | None = None) -> str:
    """Return SEC_USER_AGENT from argument or env; fail safely if missing (PRD-NFR-002)."""
    val = (user_agent if user_agent is not None else os.environ.get("SEC_USER_AGENT", "")).strip()
    if not val:
        raise ValueError(
            "SEC_USER_AGENT environment variable is required by SEC EDGAR policy "
            "(e.g., 'Biotech-allseer/0.1 (contact@example.com)')."
        )
    return val


def fetch_sec_json(url: str, headers: dict[str, str], timeout: int = 30) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS URLs are permitted, got: {parsed.scheme!r}")
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_submissions(
    payload: dict[str, Any],
    *,
    sponsor: str,
    sponsor_ticker: str,
    sponsor_sec_cik: str,
    reporting_currency: str,
    raw_snapshot_ref: str,
    fetched_at_utc: str,
    max_filings: int = 12,
) -> list[dict[str, Any]]:
    recent = (payload.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    filing_dates = recent.get("filingDate") or []
    report_dates = recent.get("reportDate") or []
    accessions = recent.get("accessionNumber") or []
    docs = recent.get("primaryDocument") or []

    cik_int = str(int(sponsor_sec_cik))
    rows: list[dict[str, Any]] = []
    for i in range(min(len(forms), len(filing_dates), len(accessions), len(docs))):
        form = str(forms[i]).strip()
        if form not in TARGET_FORMS:
            continue
        acc = str(accessions[i]).strip()
        acc_nodash = acc.replace("-", "")
        doc = str(docs[i]).strip()
        rows.append(
            {
                "accession_number": acc,
                "sponsor": sponsor,
                "sponsor_ticker": sponsor_ticker,
                "sponsor_sec_cik": sponsor_sec_cik,
                "form_type": form,
                "filing_date": str(filing_dates[i]).strip(),
                "report_date": (str(report_dates[i]).strip() if i < len(report_dates) else "") or None,
                "reporting_currency": reporting_currency,
                "filing_url": f"{SEC_ARCHIVES_BASE}/{cik_int}/{acc_nodash}/{doc}",
                "source_name": "sec_edgar",
                "raw_snapshot_ref": raw_snapshot_ref,
                "fetched_at_utc": fetched_at_utc,
            }
        )
        if len(rows) >= max_filings:
            break
    return rows


def classify_revenue_period(start: str, end: str) -> str:
    """Classify an XBRL fact duration into fiscal_quarter, fiscal_ytd, fiscal_year, or other_period."""
    try:
        days = (
            datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")
        ).days + 1
    except ValueError:
        return "other_period"
    if 330 <= days <= 385:
        return "fiscal_year"
    if 75 <= days <= 105:
        return "fiscal_quarter"
    if 160 <= days <= 290:
        return "fiscal_ytd"
    return "other_period"


def parse_company_revenue(
    payload: dict[str, Any],
    *,
    sponsor: str,
    sponsor_ticker: str,
    sponsor_sec_cik: str,
    source_url: str,
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> list[dict[str, Any]]:
    facts = payload.get("facts") or {}
    # Keyed by (cik, period_type, start, end, currency) -> (tag_rank, filing_date, row)
    best: dict[tuple[str, str, str, str, str], tuple[int, str, dict[str, Any]]] = {}
    for tag_rank, (taxonomy, tag) in enumerate(REVENUE_TAGS):
        tag_obj = (facts.get(taxonomy) or {}).get(tag)
        if not tag_obj:
            continue
        for currency, entries in (tag_obj.get("units") or {}).items():
            for item in entries:
                form = str(item.get("form") or "").strip()
                if form not in {"10-K", "10-Q", "20-F"}:
                    continue
                start = (item.get("start") or "").strip()
                end = (item.get("end") or "").strip()
                val = item.get("val")
                filed = (item.get("filed") or "").strip()
                if not start or not end or val is None:
                    continue
                period_type = classify_revenue_period(start, end)
                pk = (sponsor_sec_cik, period_type, start, end, currency)
                existing = best.get(pk)
                if existing is not None:
                    prev_rank, prev_filed, _ = existing
                    # Prefer higher-precedence tag (lower rank); break ties by newer filing_date.
                    if tag_rank > prev_rank or (tag_rank == prev_rank and filed <= prev_filed):
                        continue
                best[pk] = (
                    tag_rank,
                    filed,
                    {
                        "sponsor_sec_cik": sponsor_sec_cik,
                        "sponsor": sponsor,
                        "sponsor_ticker": sponsor_ticker,
                        "measure_type": "reported_company_net_revenue",
                        "period_type": period_type,
                        "period_start": start,
                        "period_end": end,
                        "currency": currency,
                        "amount": float(val),
                        "form_type": form,
                        "filing_date": filed,
                        "xbrl_tag": f"{taxonomy}:{tag}",
                        "source_name": "sec_edgar_xbrl",
                        "source_url": source_url,
                        "raw_snapshot_ref": raw_snapshot_ref,
                        "fetched_at_utc": fetched_at_utc,
                    },
                )
    return [entry[2] for entry in best.values()]


def _ensure_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_sec_filing (
            accession_number VARCHAR PRIMARY KEY,
            sponsor VARCHAR NOT NULL,
            sponsor_ticker VARCHAR NOT NULL,
            sponsor_sec_cik VARCHAR NOT NULL,
            form_type VARCHAR NOT NULL,
            filing_date VARCHAR NOT NULL,
            report_date VARCHAR,
            reporting_currency VARCHAR NOT NULL,
            filing_url VARCHAR NOT NULL,
            source_name VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_company_revenue (
            sponsor_sec_cik VARCHAR NOT NULL,
            sponsor VARCHAR NOT NULL,
            sponsor_ticker VARCHAR NOT NULL,
            measure_type VARCHAR NOT NULL,
            period_type VARCHAR NOT NULL,
            period_start VARCHAR NOT NULL,
            period_end VARCHAR NOT NULL,
            currency VARCHAR NOT NULL,
            amount DOUBLE NOT NULL,
            form_type VARCHAR NOT NULL,
            filing_date VARCHAR NOT NULL,
            xbrl_tag VARCHAR NOT NULL,
            source_name VARCHAR NOT NULL,
            source_url VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL,
            PRIMARY KEY (sponsor_sec_cik, period_type, period_start, period_end, currency)
        )
        """
    )


def ingest_sec_edgar(
    *,
    db_path: Path | None = None,
    raw_dir: Path | None = None,
    user_agent: str | None = None,
    max_filings_per_sponsor: int = 12,
    fetcher: GetJsonWithHeadersFn = fetch_sec_json,
) -> SecIngestCounts:
    ua = require_sec_user_agent(user_agent)
    headers = {"Accept": "application/json", "User-Agent": ua}
    resolved_db = db_path if db_path is not None else default_db_path()
    resolved_raw = raw_dir if raw_dir is not None else default_raw_dir()
    resolved_raw.mkdir(parents=True, exist_ok=True)
    fetched_dt = datetime.now(timezone.utc)
    fetched_at_utc = fetched_dt.isoformat()
    run_stamp = fetched_dt.strftime("%Y%m%dT%H%M%S%fZ")

    with duckdb.connect(str(resolved_db)) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "dim_molecule" not in tables:
            raise RuntimeError(
                "Canonical registry tables not found; run 'allseer.registry' first."
            )
        sponsors = con.execute(
            """
            SELECT DISTINCT sponsor, sponsor_ticker, sponsor_sec_cik, reporting_currency
            FROM dim_molecule
            ORDER BY sponsor_sec_cik
            """
        ).fetchall()
        _ensure_tables(con)

        filings: list[dict[str, Any]] = []
        revenues: list[dict[str, Any]] = []
        pending_files: list[tuple[Path, bytes]] = []

        for sponsor, ticker, cik, currency in sponsors:
            padded_cik = str(cik).zfill(10)
            sub_url = f"{SEC_SUBMISSIONS_BASE}/CIK{padded_cik}.json"
            sub_payload = fetcher(sub_url, headers)
            sub_snap = resolved_raw / f"submissions_{padded_cik}_{run_stamp}.json"
            pending_files.append((sub_snap, json.dumps(sub_payload).encode("utf-8")))
            filings.extend(
                parse_submissions(
                    sub_payload,
                    sponsor=sponsor,
                    sponsor_ticker=ticker,
                    sponsor_sec_cik=padded_cik,
                    reporting_currency=currency,
                    raw_snapshot_ref=sub_snap.name,
                    fetched_at_utc=fetched_at_utc,
                    max_filings=max_filings_per_sponsor,
                )
            )

            facts_url = f"{SEC_COMPANYFACTS_BASE}/CIK{padded_cik}.json"
            facts_payload = fetcher(facts_url, headers)
            facts_snap = resolved_raw / f"companyfacts_{padded_cik}_{run_stamp}.json"
            pending_files.append((facts_snap, json.dumps(facts_payload).encode("utf-8")))
            revenues.extend(
                parse_company_revenue(
                    facts_payload,
                    sponsor=sponsor,
                    sponsor_ticker=ticker,
                    sponsor_sec_cik=padded_cik,
                    source_url=facts_url,
                    raw_snapshot_ref=facts_snap.name,
                    fetched_at_utc=fetched_at_utc,
                )
            )

        for path, content in pending_files:
            path.write_bytes(content)

        con.execute("BEGIN TRANSACTION")
        con.execute("DELETE FROM fact_sec_filing")
        con.execute("DELETE FROM fact_company_revenue")
        if filings:
            cols = list(filings[0].keys())
            ph = ", ".join("?" for _ in cols)
            con.executemany(
                f"INSERT OR REPLACE INTO fact_sec_filing ({', '.join(cols)}) VALUES ({ph})",
                [tuple(r[c] for c in cols) for r in filings],
            )
        if revenues:
            cols = list(revenues[0].keys())
            ph = ", ".join("?" for _ in cols)
            con.executemany(
                f"INSERT OR REPLACE INTO fact_company_revenue ({', '.join(cols)}) VALUES ({ph})",
                [tuple(r[c] for c in cols) for r in revenues],
            )
        con.execute("COMMIT")

    return SecIngestCounts(filings_loaded=len(filings), revenue_rows_loaded=len(revenues))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest SEC EDGAR filings and XBRL revenue.")
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--max-filings", type=int, default=12)
    args = parser.parse_args(argv)
    counts = ingest_sec_edgar(
        db_path=args.db, raw_dir=args.raw_dir, max_filings_per_sponsor=args.max_filings
    )
    print(
        f"Loaded {counts.filings_loaded} SEC filings and "
        f"{counts.revenue_rows_loaded} XBRL company revenue rows."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
