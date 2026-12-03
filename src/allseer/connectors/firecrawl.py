"""Firecrawl unstructured public disclosure connector (PRD-005, PRD-NFR-002)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import duckdb

from allseer.registry import default_db_path

FIRECRAWL_SCRAPE_URL = "https://api.firecrawl.dev/v1/scrape"
VALID_CATEGORIES = {"ir_earnings", "state_pdl", "oig_report", "icer_report", "other"}

PostFirecrawlFn = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]


def default_raw_dir() -> Path:
    return Path.cwd() / "data" / "raw" / "firecrawl"


def require_firecrawl_api_key(api_key: str | None = None) -> str:
    """Read FIRECRAWL_API_KEY from argument or env; fail closed if missing (PRD-NFR-002)."""
    val = (api_key if api_key is not None else os.environ.get("FIRECRAWL_API_KEY", "")).strip()
    if not val:
        raise ValueError(
            "FIRECRAWL_API_KEY environment variable is required to scrape unstructured "
            "disclosures via Firecrawl."
        )
    return val


def post_firecrawl_scrape(
    url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int = 60
) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS URLs are permitted, got: {parsed.scheme!r}")
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _ensure_table(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_disclosure_document (
            doc_id VARCHAR PRIMARY KEY,
            source_category VARCHAR NOT NULL,
            source_url VARCHAR NOT NULL,
            title VARCHAR,
            publish_date VARCHAR,
            markdown_excerpt VARCHAR NOT NULL,
            source_name VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS bridge_disclosure_asset (
            doc_id VARCHAR NOT NULL,
            molecule_id VARCHAR NOT NULL,
            product_id VARCHAR NOT NULL,
            linked_at_utc VARCHAR NOT NULL,
            PRIMARY KEY (doc_id, molecule_id, product_id)
        )
        """
    )


def ingest_disclosure_url(
    source_url: str,
    *,
    source_category: str = "ir_earnings",
    molecule_id: str | None = None,
    product_id: str | None = None,
    publish_date: str | None = None,
    db_path: Path | None = None,
    raw_dir: Path | None = None,
    api_key: str | None = None,
    poster: PostFirecrawlFn = post_firecrawl_scrape,
) -> str:
    parsed_src = urllib.parse.urlparse(source_url)
    if parsed_src.scheme != "https":
        raise ValueError(f"Only HTTPS disclosure URLs are permitted, got: {parsed_src.scheme!r}")
    if source_category not in VALID_CATEGORIES:
        raise ValueError(
            f"Invalid source_category {source_category!r}; expected one of {sorted(VALID_CATEGORIES)}"
        )

    key = require_firecrawl_api_key(api_key)
    resolved_db = db_path if db_path is not None else default_db_path()
    resolved_raw = raw_dir if raw_dir is not None else default_raw_dir()
    resolved_raw.mkdir(parents=True, exist_ok=True)

    fetched_dt = datetime.now(timezone.utc)
    fetched_at_utc = fetched_dt.isoformat()
    run_stamp = fetched_dt.strftime("%Y%m%dT%H%M%S%fZ")
    doc_id = hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:16]

    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    resp = poster(
        FIRECRAWL_SCRAPE_URL,
        {"url": source_url, "formats": ["markdown"]},
        headers,
    )
    data = resp.get("data") or {}
    markdown = str(data.get("markdown") or "").strip()
    if not markdown:
        raise ValueError(f"Firecrawl returned empty markdown for {source_url}")
    metadata = data.get("metadata") or {}
    title = (metadata.get("title") or "").strip() or None

    # Store raw snapshot without ever persisting credentials or headers.
    snap_path = resolved_raw / f"doc_{doc_id}_{run_stamp}.json"
    snap_path.write_text(
        json.dumps(
            {
                "doc_id": doc_id,
                "source_url": source_url,
                "source_category": source_category,
                "fetched_at_utc": fetched_at_utc,
                "response": resp,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    resolved_db.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(resolved_db)) as con:
        _ensure_table(con)
        con.execute("BEGIN TRANSACTION")
        con.execute(
            """
            INSERT INTO fact_disclosure_document
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (doc_id) DO UPDATE SET
                source_category = excluded.source_category,
                source_url = excluded.source_url,
                title = COALESCE(excluded.title, fact_disclosure_document.title),
                publish_date = COALESCE(excluded.publish_date, fact_disclosure_document.publish_date),
                markdown_excerpt = excluded.markdown_excerpt,
                source_name = excluded.source_name,
                raw_snapshot_ref = excluded.raw_snapshot_ref,
                fetched_at_utc = excluded.fetched_at_utc
            """,
            (
                doc_id,
                source_category,
                source_url,
                title,
                publish_date,
                markdown[:2000],
                "firecrawl_scrape",
                snap_path.name,
                fetched_at_utc,
            ),
        )
        if molecule_id or product_id:
            con.execute(
                """
                INSERT OR REPLACE INTO bridge_disclosure_asset
                VALUES (?, ?, ?, ?)
                """,
                (doc_id, molecule_id or "", product_id or "", fetched_at_utc),
            )
        con.execute("COMMIT")
    return doc_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scrape a public unstructured disclosure URL via Firecrawl into DuckDB."
    )
    parser.add_argument("url", help="HTTPS URL of public IR release, state PDL, OIG, or ICER page")
    parser.add_argument("--category", default="ir_earnings", choices=sorted(VALID_CATEGORIES))
    parser.add_argument("--molecule-id", default=None)
    parser.add_argument("--product-id", default=None)
    parser.add_argument("--publish-date", default=None)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--raw-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    doc_id = ingest_disclosure_url(
        args.url,
        source_category=args.category,
        molecule_id=args.molecule_id,
        product_id=args.product_id,
        publish_date=args.publish_date,
        db_path=args.db,
        raw_dir=args.raw_dir,
    )
    print(f"Loaded disclosure document {doc_id} from {args.url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
