"""Firecrawl unstructured public disclosure connector — local-first (PRD-005, PRD-NFR-002)."""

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

DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:3002"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
VALID_CATEGORIES = {"ir_earnings", "state_pdl", "oig_report", "icer_report", "other"}

PostFirecrawlFn = Callable[[str, dict[str, Any], dict[str, str]], dict[str, Any]]


def default_raw_dir() -> Path:
    return Path.cwd() / "data" / "raw" / "firecrawl"


def is_loopback_url(url: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    return host in LOOPBACK_HOSTS


def resolve_firecrawl_scrape_url(
    base_url: str | None = None, *, allow_cloud: bool | None = None
) -> tuple[str, bool]:
    """Resolve Firecrawl /v1/scrape URL and whether it is local loopback.

    Defaults to local self-hosted Firecrawl (http://127.0.0.1:3002) so cloud
    credits are never spent accidentally. Remote hosts require HTTPS and an
    explicit allow_cloud opt-in (--allow-cloud or FIRECRAWL_ALLOW_CLOUD=1).
    """
    raw_base = (
        base_url
        if base_url is not None
        else os.environ.get("FIRECRAWL_BASE_URL", DEFAULT_LOCAL_BASE_URL)
    ).strip()
    if not raw_base:
        raw_base = DEFAULT_LOCAL_BASE_URL

    parsed = urllib.parse.urlparse(raw_base)
    local = is_loopback_url(raw_base)
    if local:
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"Unsupported local Firecrawl scheme: {parsed.scheme!r}")
    else:
        if parsed.scheme != "https":
            raise ValueError(
                f"Only HTTPS is permitted for remote Firecrawl hosts, got: {parsed.scheme!r}"
            )
        cloud_ok = (
            allow_cloud
            if allow_cloud is not None
            else os.environ.get("FIRECRAWL_ALLOW_CLOUD", "").strip().lower()
            in {"1", "true", "yes"}
        )
        if not cloud_ok:
            raise ValueError(
                "Refusing to call remote Firecrawl cloud without explicit opt-in "
                "(pass --allow-cloud or set FIRECRAWL_ALLOW_CLOUD=1) to prevent "
                "accidental credit burn. Use local self-hosted Firecrawl at "
                f"{DEFAULT_LOCAL_BASE_URL} by default."
            )

    normalized = raw_base.rstrip("/")
    scrape_url = normalized if normalized.endswith("/v1/scrape") else f"{normalized}/v1/scrape"
    return scrape_url, local


def require_firecrawl_api_key(api_key: str | None = None) -> str:
    """Read FIRECRAWL_API_KEY from argument or env; fail closed if missing (PRD-NFR-002)."""
    val = (api_key if api_key is not None else os.environ.get("FIRECRAWL_API_KEY", "")).strip()
    if not val:
        raise ValueError(
            "FIRECRAWL_API_KEY environment variable is required when using a remote "
            "Firecrawl host."
        )
    return val


def post_firecrawl_scrape(
    url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int = 60
) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    allowed_schemes = {"http", "https"} if is_loopback_url(url) else {"https"}
    if parsed.scheme not in allowed_schemes:
        raise ValueError(f"Disallowed scheme {parsed.scheme!r} for URL {url!r}")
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
    base_url: str | None = None,
    allow_cloud: bool | None = None,
    force: bool = False,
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

    scrape_url, is_local = resolve_firecrawl_scrape_url(base_url, allow_cloud=allow_cloud)
    resolved_db = db_path if db_path is not None else default_db_path()
    resolved_raw = raw_dir if raw_dir is not None else default_raw_dir()
    resolved_raw.mkdir(parents=True, exist_ok=True)

    fetched_dt = datetime.now(timezone.utc)
    fetched_at_utc = fetched_dt.isoformat()
    run_stamp = fetched_dt.strftime("%Y%m%dT%H%M%S%fZ")
    doc_id = hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:16]

    # Skip re-scraping an already-cached URL unless force=True (saves credits & time).
    resolved_db.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(resolved_db)) as con:
        _ensure_table(con)
        already_exists = (
            con.execute(
                "SELECT 1 FROM fact_disclosure_document WHERE doc_id = ?", [doc_id]
            ).fetchone()
            is not None
        )
        if already_exists and not force:
            con.execute("BEGIN TRANSACTION")
            if publish_date:
                con.execute(
                    """
                    UPDATE fact_disclosure_document
                    SET publish_date = COALESCE(?, publish_date)
                    WHERE doc_id = ?
                    """,
                    [publish_date, doc_id],
                )
            if molecule_id or product_id:
                con.execute(
                    "INSERT OR REPLACE INTO bridge_disclosure_asset VALUES (?, ?, ?, ?)",
                    (doc_id, molecule_id or "", product_id or "", fetched_at_utc),
                )
            con.execute("COMMIT")
            return doc_id

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if is_local:
        optional_key = (
            api_key if api_key is not None else os.environ.get("FIRECRAWL_API_KEY", "")
        ).strip()
        if optional_key:
            headers["Authorization"] = f"Bearer {optional_key}"
    else:
        headers["Authorization"] = f"Bearer {require_firecrawl_api_key(api_key)}"

    resp = poster(scrape_url, {"url": source_url, "formats": ["markdown"]}, headers)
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
                "firecrawl_mode": "local" if is_local else "cloud",
                "fetched_at_utc": fetched_at_utc,
                "response": resp,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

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
                "firecrawl_local" if is_local else "firecrawl_cloud",
                snap_path.name,
                fetched_at_utc,
            ),
        )
        if molecule_id or product_id:
            con.execute(
                "INSERT OR REPLACE INTO bridge_disclosure_asset VALUES (?, ?, ?, ?)",
                (doc_id, molecule_id or "", product_id or "", fetched_at_utc),
            )
        con.execute("COMMIT")
    return doc_id


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scrape a public unstructured disclosure URL via local (default) or cloud Firecrawl."
    )
    parser.add_argument("url", help="HTTPS URL of public IR release, state PDL, OIG, or ICER page")
    parser.add_argument("--category", default="ir_earnings", choices=sorted(VALID_CATEGORIES))
    parser.add_argument("--molecule-id", default=None)
    parser.add_argument("--product-id", default=None)
    parser.add_argument("--publish-date", default=None)
    parser.add_argument("--base-url", default=None, help="Firecrawl base URL (default: http://127.0.0.1:3002)")
    parser.add_argument("--allow-cloud", action="store_true", help="Explicitly allow remote Firecrawl cloud API calls")
    parser.add_argument("--force", action="store_true", help="Re-scrape even if URL is already cached in DuckDB")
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
        base_url=args.base_url,
        allow_cloud=args.allow_cloud or None,
        force=args.force,
    )
    print(f"Loaded disclosure document {doc_id} from {args.url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
