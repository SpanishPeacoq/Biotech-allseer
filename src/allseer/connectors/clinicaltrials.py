"""ClinicalTrials.gov v2 API connector and DuckDB loader (PRD-002)."""

from __future__ import annotations

import argparse
import json
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import duckdb

from allseer.registry import default_db_path

CTGOV_API_BASE = "https://clinicaltrials.gov/api/v2/studies"
SOURCE_NAME = "clinicaltrials_gov_v2"
USER_AGENT = "Biotech-allseer/0.1 (public-data-research)"


def default_raw_dir() -> Path:
    return Path.cwd() / "data" / "raw" / "clinicaltrials"


@dataclass(frozen=True)
class IngestCounts:
    molecules_queried: int
    trials_loaded: int
    links_loaded: int


FetchFn = Callable[[str], dict[str, Any]]


def build_intervention_query(aliases: list[str]) -> str:
    cleaned = [a.strip() for a in aliases if a and a.strip()]
    if not cleaned:
        raise ValueError("At least one intervention alias is required.")
    if len(cleaned) == 1:
        return f'"{cleaned[0]}"'
    return "(" + " OR ".join(f'"{term}"' for term in cleaned) + ")"


def fetch_json(url: str, timeout: int = 30) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS URLs are permitted, got: {parsed.scheme!r}")
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_studies_for_query(
    query_intr: str,
    *,
    page_size: int = 100,
    max_pages: int | None = None,
    fetcher: FetchFn = fetch_json,
) -> tuple[list[dict[str, Any]], list[str], bool]:
    if not (1 <= page_size <= 1000):
        raise ValueError("page_size must be between 1 and 1000.")
    if max_pages is not None and max_pages < 1:
        raise ValueError("max_pages must be >= 1 when provided.")

    studies: list[dict[str, Any]] = []
    urls: list[str] = []
    page_token: str | None = None
    pages_fetched = 0

    while True:
        params: dict[str, str] = {
            "query.intr": query_intr,
            "pageSize": str(page_size),
        }
        if page_token:
            params["pageToken"] = page_token
        url = f"{CTGOV_API_BASE}?{urllib.parse.urlencode(params)}"
        urls.append(url)
        payload = fetcher(url)
        batch = payload.get("studies") or []
        studies.extend(batch)
        pages_fetched += 1

        page_token = payload.get("nextPageToken")
        if not page_token or (max_pages is not None and pages_fetched >= max_pages):
            break

    truncated = bool(page_token)
    return studies, urls, truncated


def parse_study(
    study: dict[str, Any],
    *,
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> dict[str, Any] | None:
    protocol = study.get("protocolSection") or {}
    ident = protocol.get("identificationModule") or {}
    nct_id = (ident.get("nctId") or "").strip()
    if not nct_id:
        return None

    status = protocol.get("statusModule") or {}
    sponsor = (protocol.get("sponsorCollaboratorsModule") or {}).get("leadSponsor") or {}
    conditions = (protocol.get("conditionsModule") or {}).get("conditions") or []
    design = protocol.get("designModule") or {}
    enrollment = design.get("enrollmentInfo") or {}
    primary_outcomes = (protocol.get("outcomesModule") or {}).get("primaryOutcomes") or []

    def date_parts(key: str) -> tuple[str | None, str | None]:
        struct = status.get(key) or {}
        return struct.get("date"), struct.get("type")

    start_date, start_date_type = date_parts("startDateStruct")
    primary_comp_date, primary_comp_type = date_parts("primaryCompletionDateStruct")
    comp_date, comp_type = date_parts("completionDateStruct")
    results_post_date, _ = date_parts("resultsFirstPostDateStruct")
    last_update_date, _ = date_parts("lastUpdatePostDateStruct")

    phases = sorted({str(p) for p in (design.get("phases") or []) if p})
    outcome_measures = [
        str(o.get("measure")).strip()
        for o in primary_outcomes
        if isinstance(o, dict) and o.get("measure")
    ]

    return {
        "nct_id": nct_id,
        "brief_title": ident.get("briefTitle"),
        "official_title": ident.get("officialTitle"),
        "study_type": design.get("studyType"),
        "overall_status": status.get("overallStatus"),
        "phases": "|".join(phases) if phases else None,
        "lead_sponsor": sponsor.get("name"),
        "lead_sponsor_class": sponsor.get("class"),
        "conditions": "|".join(str(c) for c in conditions if c) if conditions else None,
        "enrollment_count": enrollment.get("count"),
        "enrollment_type": enrollment.get("type"),
        "primary_outcomes": " | ".join(outcome_measures[:3]) if outcome_measures else None,
        "start_date": start_date,
        "start_date_type": start_date_type,
        "primary_completion_date": primary_comp_date,
        "primary_completion_date_type": primary_comp_type,
        "completion_date": comp_date,
        "completion_date_type": comp_type,
        "results_first_post_date": results_post_date,
        "last_update_post_date": last_update_date,
        # Strictly reserved for company-announced readout dates from IR/SEC disclosures;
        # never populated from ClinicalTrials.gov completion dates (PRD-002).
        "announced_readout_date": None,
        "source_name": SOURCE_NAME,
        "source_url": f"https://clinicaltrials.gov/study/{nct_id}",
        "raw_snapshot_ref": raw_snapshot_ref,
        "fetched_at_utc": fetched_at_utc,
    }


def _ensure_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_clinical_trial (
            nct_id VARCHAR PRIMARY KEY,
            brief_title VARCHAR,
            official_title VARCHAR,
            study_type VARCHAR,
            overall_status VARCHAR,
            phases VARCHAR,
            lead_sponsor VARCHAR,
            lead_sponsor_class VARCHAR,
            conditions VARCHAR,
            enrollment_count INTEGER,
            enrollment_type VARCHAR,
            primary_outcomes VARCHAR,
            start_date VARCHAR,
            start_date_type VARCHAR,
            primary_completion_date VARCHAR,
            primary_completion_date_type VARCHAR,
            completion_date VARCHAR,
            completion_date_type VARCHAR,
            results_first_post_date VARCHAR,
            last_update_post_date VARCHAR,
            announced_readout_date VARCHAR,
            source_name VARCHAR NOT NULL,
            source_url VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS bridge_trial_molecule (
            nct_id VARCHAR NOT NULL,
            molecule_id VARCHAR NOT NULL,
            matched_query VARCHAR NOT NULL,
            source_name VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL,
            PRIMARY KEY (nct_id, molecule_id)
        )
        """
    )


def load_molecule_queries(
    con: duckdb.DuckDBPyConnection,
    molecule_id: str | None = None,
) -> dict[str, list[str]]:
    tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
    if "dim_alias" not in tables or "dim_molecule" not in tables:
        raise RuntimeError(
            "Canonical registry tables not found; run 'allseer.registry' first."
        )
    sql = """
        SELECT molecule_id, alias_value
        FROM dim_alias
        WHERE alias_type = 'ctgov_intervention'
    """
    params: list[Any] = []
    if molecule_id is not None:
        sql += " AND molecule_id = ?"
        params.append(molecule_id)
    sql += " ORDER BY molecule_id, alias_value"

    grouped: dict[str, list[str]] = {}
    for mol_id, alias in con.execute(sql, params).fetchall():
        grouped.setdefault(mol_id, []).append(alias)
    if molecule_id is not None and molecule_id not in grouped:
        raise ValueError(f"Unknown molecule_id or no ClinicalTrials aliases: {molecule_id}")
    return grouped


def ingest_clinical_trials(
    *,
    db_path: Path | None = None,
    raw_dir: Path | None = None,
    molecule_id: str | None = None,
    page_size: int = 100,
    max_pages: int | None = None,
    fetcher: FetchFn = fetch_json,
) -> IngestCounts:
    resolved_db = db_path if db_path is not None else default_db_path()
    resolved_raw = raw_dir if raw_dir is not None else default_raw_dir()
    resolved_raw.mkdir(parents=True, exist_ok=True)
    fetched_dt = datetime.now(timezone.utc)
    fetched_at_utc = fetched_dt.isoformat()
    run_stamp = fetched_dt.strftime("%Y%m%dT%H%M%S%fZ")

    with duckdb.connect(str(resolved_db)) as con:
        mol_aliases = load_molecule_queries(con, molecule_id)
        _ensure_tables(con)

        trials_by_nct: dict[str, dict[str, Any]] = {}
        links: list[tuple[str, str, str, str, str]] = []
        pending_snapshots: list[tuple[Path, dict[str, Any]]] = []
        complete_molecules: list[str] = []

        for mol_id, aliases in mol_aliases.items():
            query_intr = build_intervention_query(aliases)
            studies, urls, truncated = fetch_studies_for_query(
                query_intr,
                page_size=page_size,
                max_pages=max_pages,
                fetcher=fetcher,
            )
            if not truncated:
                complete_molecules.append(mol_id)

            snapshot_file = resolved_raw / f"{mol_id}_{run_stamp}.json"
            snapshot_payload = {
                "molecule_id": mol_id,
                "query_intr": query_intr,
                "request_urls": urls,
                "fetched_at_utc": fetched_at_utc,
                "truncated": truncated,
                "study_count": len(studies),
                "studies": studies,
            }
            pending_snapshots.append((snapshot_file, snapshot_payload))

            seen_nct_for_mol: set[str] = set()
            for study in studies:
                parsed = parse_study(
                    study,
                    raw_snapshot_ref=snapshot_file.name,
                    fetched_at_utc=fetched_at_utc,
                )
                if parsed is None:
                    continue
                nct_id = parsed["nct_id"]
                trials_by_nct[nct_id] = parsed
                if nct_id not in seen_nct_for_mol:
                    seen_nct_for_mol.add(nct_id)
                    links.append((nct_id, mol_id, query_intr, SOURCE_NAME, fetched_at_utc))

        # Write immutable per-run snapshots only after all fetches succeed.
        for snapshot_file, snapshot_payload in pending_snapshots:
            snapshot_file.write_text(
                json.dumps(snapshot_payload, indent=2), encoding="utf-8"
            )

        con.execute("BEGIN TRANSACTION")
        # Only replace existing links for molecules whose pagination completed without
        # truncation; truncated runs (--max-pages) perform non-destructive upserts.
        for mol_id in complete_molecules:
            con.execute(
                "DELETE FROM bridge_trial_molecule WHERE molecule_id = ?",
                [mol_id],
            )

        if trials_by_nct:
            cols = list(next(iter(trials_by_nct.values())).keys())
            placeholders = ", ".join("?" for _ in cols)
            con.executemany(
                f"INSERT OR REPLACE INTO fact_clinical_trial ({', '.join(cols)}) "
                f"VALUES ({placeholders})",
                [tuple(row[c] for c in cols) for row in trials_by_nct.values()],
            )
        if links:
            con.executemany(
                "INSERT OR REPLACE INTO bridge_trial_molecule VALUES (?, ?, ?, ?, ?)",
                links,
            )
        if complete_molecules:
            con.execute(
                """
                DELETE FROM fact_clinical_trial
                WHERE nct_id NOT IN (SELECT DISTINCT nct_id FROM bridge_trial_molecule)
                """
            )
        con.execute("COMMIT")

    return IngestCounts(
        molecules_queried=len(mol_aliases),
        trials_loaded=len(trials_by_nct),
        links_loaded=len(links),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest ClinicalTrials.gov v2 studies for canonical GLP-1 molecules."
    )
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--molecule", type=str, default=None)
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--max-pages", type=int, default=None)
    args = parser.parse_args(argv)

    counts = ingest_clinical_trials(
        db_path=args.db,
        raw_dir=args.raw_dir,
        molecule_id=args.molecule,
        page_size=args.page_size,
        max_pages=args.max_pages,
    )
    print(
        f"Queried {counts.molecules_queried} molecules; loaded {counts.trials_loaded} "
        f"unique trials and {counts.links_loaded} trial-molecule links."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
