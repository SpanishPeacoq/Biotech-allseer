"""CMS Medicare Part D spending, Medicaid SDUD, and Medicaid NADAC connector (PRD-004)."""

from __future__ import annotations

import argparse
import json
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import duckdb

from allseer.registry import default_db_path

CMS_PART_D_DATASET_ID = "7e0b4365-fd63-4a29-8f5e-e0ac9f66a81b"
CMS_PART_D_API_URL = f"https://data.cms.gov/data-api/v1/dataset/{CMS_PART_D_DATASET_ID}/data"
MEDICAID_METASTORE_URL = "https://data.medicaid.gov/api/1/metastore/schemas/dataset/items"
MEDICAID_DATASTORE_BASE = "https://data.medicaid.gov/api/1/datastore/query"
USER_AGENT = "Biotech-allseer/0.1 (public-data-research)"

YEAR_COL_RE = re.compile(r"^Tot_Spndng_(\d{4})$")
QUARTER_BOUNDS = {
    1: ("01-01", "03-31"),
    2: ("04-01", "06-30"),
    3: ("07-01", "09-30"),
    4: ("10-01", "12-31"),
}

GetJsonFn = Callable[[str], Any]
PostJsonFn = Callable[[str, dict[str, Any]], dict[str, Any]]


def default_raw_dir() -> Path:
    return Path.cwd() / "data" / "raw" / "cms_medicaid"


@dataclass(frozen=True)
class PublicSpendingCounts:
    spending_rows_loaded: int
    nadac_rows_loaded: int


def _validate_https(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS URLs are permitted, got: {parsed.scheme!r}")


def http_get_json(url: str, timeout: int = 30) -> Any:
    _validate_https(url)
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_json(url: str, payload: dict[str, Any], timeout: int = 30) -> dict[str, Any]:
    _validate_https(url)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_int(val: Any) -> int | None:
    num = _to_float(val)
    return int(round(num)) if num is not None else None


def resolve_medicaid_dataset_id(
    metastore_items: list[dict[str, Any]], title_prefix: str, year: int
) -> str:
    target = f"{title_prefix} {year}".lower()
    for item in metastore_items:
        if (item.get("title") or "").strip().lower() == target and item.get("identifier"):
            return str(item["identifier"])
    raise ValueError(f"Medicaid dataset not found in metastore: {title_prefix} {year}")


def fetch_dkan_all_rows(
    dataset_id: str,
    *,
    property_name: str,
    like_value: str,
    page_size: int = 500,
    poster: PostJsonFn = http_post_json,
) -> list[dict[str, Any]]:
    url = f"{MEDICAID_DATASTORE_BASE}/{dataset_id}/0"
    rows: list[dict[str, Any]] = []
    offset = 0
    while True:
        payload = {
            "conditions": [
                {"property": property_name, "value": like_value, "operator": "LIKE"}
            ],
            "limit": page_size,
            "offset": offset,
        }
        resp = poster(url, payload)
        batch = resp.get("results") or []
        rows.extend(batch)
        total = _to_int(resp.get("count"))
        offset += len(batch)
        if not batch or len(batch) < page_size or (total is not None and offset >= total):
            break
    return rows


def parse_cms_part_d_rows(
    records: list[dict[str, Any]],
    *,
    product_id: str,
    molecule_id: str,
    brand_name: str,
    source_url: str,
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> list[dict[str, Any]]:
    """Unpivot annual CMS Medicare Part D 'Overall' spending rows into normalized facts."""
    overall = [
        r for r in records if (r.get("Mftr_Name") or "").strip().lower() == "overall"
    ]
    if not overall:
        return []
    rec = overall[0]
    years = sorted(
        {m.group(1) for k in rec.keys() if (m := YEAR_COL_RE.match(k))}
    )
    out: list[dict[str, Any]] = []
    for yr in years:
        total_spend = _to_float(rec.get(f"Tot_Spndng_{yr}"))
        if total_spend is None:
            continue
        out.append(
            {
                "product_id": product_id,
                "molecule_id": molecule_id,
                "brand_name": brand_name,
                "program": "medicare_part_d",
                "measure_type": "gross_public_spending",
                "period_type": "calendar_year",
                "period_start": f"{yr}-01-01",
                "period_end": f"{yr}-12-31",
                "geography": "US",
                "currency": "USD",
                "total_amount_usd": total_spend,
                "total_claims": _to_int(rec.get(f"Tot_Clms_{yr}")),
                "total_beneficiaries": _to_int(rec.get(f"Tot_Benes_{yr}")),
                "total_units": _to_float(rec.get(f"Tot_Dsg_Unts_{yr}")),
                "avg_spend_per_claim_usd": _to_float(rec.get(f"Avg_Spnd_Per_Clm_{yr}")),
                "suppressed_row_count": 0,
                "source_name": "cms_medicare_part_d",
                "source_url": source_url,
                "raw_snapshot_ref": raw_snapshot_ref,
                "fetched_at_utc": fetched_at_utc,
            }
        )
    return out


def aggregate_sdud_rows(
    records: list[dict[str, Any]],
    *,
    product_id: str,
    molecule_id: str,
    brand_name: str,
    source_url: str,
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> list[dict[str, Any]]:
    """Aggregate Medicaid SDUD rows to national calendar-quarter totals per NDC/utilization_type."""
    # Group by (year, quarter, ndc, utilization_type) so XX vs state fallback is per-NDC.
    groups: dict[tuple[int, int, str, str], dict[str, Any]] = {}
    suppressed_by_qtr: dict[tuple[int, int], int] = {}
    quarters_seen: set[tuple[int, int]] = set()

    for rec in records:
        yr = _to_int(rec.get("year"))
        qtr = _to_int(rec.get("quarter"))
        if yr is None or qtr not in QUARTER_BOUNDS:
            continue
        quarters_seen.add((yr, qtr))
        ndc = (rec.get("ndc") or "").strip()
        util = (rec.get("utilization_type") or "").strip().upper()
        state = (rec.get("state") or "").strip().upper()
        is_suppressed = str(rec.get("suppression_used") or "").strip().lower() == "true"

        g = groups.setdefault(
            (yr, qtr, ndc, util),
            {
                "xx_spend": 0.0,
                "xx_claims": 0,
                "xx_units": 0.0,
                "has_xx": False,
                "state_spend": 0.0,
                "state_claims": 0,
                "state_units": 0.0,
                "has_state": False,
            },
        )
        if state == "XX":
            if is_suppressed:
                continue
            amt = _to_float(rec.get("total_amount_reimbursed"))
            if amt is not None:
                g["xx_spend"] += amt
                g["has_xx"] = True
            g["xx_claims"] += _to_int(rec.get("number_of_prescriptions")) or 0
            g["xx_units"] += _to_float(rec.get("units_reimbursed")) or 0.0
        else:
            if is_suppressed:
                suppressed_by_qtr[(yr, qtr)] = suppressed_by_qtr.get((yr, qtr), 0) + 1
                continue
            amt = _to_float(rec.get("total_amount_reimbursed"))
            if amt is not None:
                g["state_spend"] += amt
                g["has_state"] = True
            g["state_claims"] += _to_int(rec.get("number_of_prescriptions")) or 0
            g["state_units"] += _to_float(rec.get("units_reimbursed")) or 0.0

    qtr_totals: dict[tuple[int, int], dict[str, Any]] = {}
    for (yr, qtr, _ndc, _util), g in groups.items():
        qt = qtr_totals.setdefault(
            (yr, qtr), {"spend": 0.0, "claims": 0, "units": 0.0, "has_data": False}
        )
        if g["has_xx"]:
            qt["spend"] += g["xx_spend"]
            qt["claims"] += g["xx_claims"]
            qt["units"] += g["xx_units"]
            qt["has_data"] = True
        elif g["has_state"]:
            qt["spend"] += g["state_spend"]
            qt["claims"] += g["state_claims"]
            qt["units"] += g["state_units"]
            qt["has_data"] = True

    out: list[dict[str, Any]] = []
    for yr, qtr in sorted(quarters_seen):
        qt = qtr_totals.get((yr, qtr), {"has_data": False})
        suppressed = suppressed_by_qtr.get((yr, qtr), 0)
        if qt["has_data"]:
            spend: float | None = round(qt["spend"], 2)
            claims: int | None = qt["claims"]
            units: float | None = round(qt["units"], 3)
            avg_claim = round(qt["spend"] / qt["claims"], 2) if qt["claims"] > 0 else None
        elif suppressed > 0:
            spend = None
            claims = None
            units = None
            avg_claim = None
        else:
            continue
        start_md, end_md = QUARTER_BOUNDS[qtr]
        out.append(
            {
                "product_id": product_id,
                "molecule_id": molecule_id,
                "brand_name": brand_name,
                "program": "medicaid_sdud",
                "measure_type": "gross_public_reimbursement",
                "period_type": "calendar_quarter",
                "period_start": f"{yr}-{start_md}",
                "period_end": f"{yr}-{end_md}",
                "geography": "US",
                "currency": "USD",
                "total_amount_usd": spend,
                "total_claims": claims,
                "total_beneficiaries": None,
                "total_units": units,
                "avg_spend_per_claim_usd": avg_claim,
                "suppressed_row_count": suppressed,
                "source_name": "medicaid_sdud",
                "source_url": source_url,
                "raw_snapshot_ref": raw_snapshot_ref,
                "fetched_at_utc": fetched_at_utc,
            }
        )
    return out


def parse_nadac_rows(
    records: list[dict[str, Any]],
    *,
    product_id: str,
    molecule_id: str,
    brand_name: str,
    source_url: str,
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> list[dict[str, Any]]:
    dedup: dict[tuple[str, str], dict[str, Any]] = {}
    for rec in records:
        ndc = (rec.get("ndc") or "").strip()
        eff = (rec.get("effective_date") or "").strip()
        price = _to_float(rec.get("nadac_per_unit"))
        if not ndc or not eff or price is None:
            continue
        dedup[(ndc, eff)] = {
            "ndc": ndc,
            "effective_date": eff,
            "product_id": product_id,
            "molecule_id": molecule_id,
            "brand_name": brand_name,
            "ndc_description": (rec.get("ndc_description") or "").strip(),
            "measure_type": "retail_pharmacy_acquisition_cost",
            "nadac_per_unit_usd": price,
            "pricing_unit": (rec.get("pricing_unit") or "").strip(),
            "classification": (rec.get("classification_for_rate_setting") or "").strip(),
            "as_of_date": (rec.get("as_of_date") or "").strip() or None,
            "source_name": "medicaid_nadac",
            "source_url": source_url,
            "raw_snapshot_ref": raw_snapshot_ref,
            "fetched_at_utc": fetched_at_utc,
        }
    return list(dedup.values())


def _ensure_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_public_spending (
            product_id VARCHAR NOT NULL,
            molecule_id VARCHAR NOT NULL,
            brand_name VARCHAR NOT NULL,
            program VARCHAR NOT NULL,
            measure_type VARCHAR NOT NULL,
            period_type VARCHAR NOT NULL,
            period_start VARCHAR NOT NULL,
            period_end VARCHAR NOT NULL,
            geography VARCHAR NOT NULL,
            currency VARCHAR NOT NULL,
            total_amount_usd DOUBLE,
            total_claims BIGINT,
            total_beneficiaries BIGINT,
            total_units DOUBLE,
            avg_spend_per_claim_usd DOUBLE,
            suppressed_row_count INTEGER NOT NULL,
            source_name VARCHAR NOT NULL,
            source_url VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL,
            PRIMARY KEY (product_id, program, period_start, period_end)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_nadac_price (
            ndc VARCHAR NOT NULL,
            effective_date VARCHAR NOT NULL,
            product_id VARCHAR NOT NULL,
            molecule_id VARCHAR NOT NULL,
            brand_name VARCHAR NOT NULL,
            ndc_description VARCHAR NOT NULL,
            measure_type VARCHAR NOT NULL,
            nadac_per_unit_usd DOUBLE NOT NULL,
            pricing_unit VARCHAR NOT NULL,
            classification VARCHAR NOT NULL,
            as_of_date VARCHAR,
            source_name VARCHAR NOT NULL,
            source_url VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL,
            PRIMARY KEY (ndc, effective_date)
        )
        """
    )


def ingest_cms_medicaid(
    *,
    db_path: Path | None = None,
    raw_dir: Path | None = None,
    sdud_year: int = 2025,
    nadac_year: int = 2026,
    getter: GetJsonFn = http_get_json,
    poster: PostJsonFn = http_post_json,
) -> PublicSpendingCounts:
    resolved_db = db_path if db_path is not None else default_db_path()
    resolved_raw = raw_dir if raw_dir is not None else default_raw_dir()
    resolved_raw.mkdir(parents=True, exist_ok=True)
    fetched_dt = datetime.now(timezone.utc)
    fetched_at_utc = fetched_dt.isoformat()
    run_stamp = fetched_dt.strftime("%Y%m%dT%H%M%S%fZ")

    with duckdb.connect(str(resolved_db)) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "dim_product" not in tables:
            raise RuntimeError(
                "Canonical registry tables not found; run 'allseer.registry' first."
            )
        marketed = con.execute(
            """
            SELECT product_id, molecule_id, brand_name
            FROM dim_product
            WHERE fda_application_no IS NOT NULL
            ORDER BY brand_name
            """
        ).fetchall()
        _ensure_tables(con)

        metastore = getter(MEDICAID_METASTORE_URL)
        sdud_id = resolve_medicaid_dataset_id(
            metastore, "State Drug Utilization Data", sdud_year
        )
        nadac_id = resolve_medicaid_dataset_id(
            metastore, "NADAC (National Average Drug Acquisition Cost)", nadac_year
        )

        spending_rows: list[dict[str, Any]] = []
        nadac_by_pk: dict[tuple[str, str], dict[str, Any]] = {}
        pending_files: list[tuple[Path, bytes]] = []

        for prod_id, mol_id, brand_name in marketed:
            # 1. CMS Medicare Part D
            part_d_url = f"{CMS_PART_D_API_URL}?{urllib.parse.urlencode({'filter[Brnd_Name]': brand_name, 'size': 20})}"
            part_d_records = getter(part_d_url)
            part_d_snap = resolved_raw / f"cms_part_d_{prod_id}_{run_stamp}.json"
            pending_files.append(
                (
                    part_d_snap,
                    json.dumps(
                        {"url": part_d_url, "fetched_at_utc": fetched_at_utc, "records": part_d_records},
                        indent=2,
                    ).encode("utf-8"),
                )
            )
            spending_rows.extend(
                parse_cms_part_d_rows(
                    part_d_records,
                    product_id=prod_id,
                    molecule_id=mol_id,
                    brand_name=brand_name,
                    source_url=part_d_url,
                    raw_snapshot_ref=part_d_snap.name,
                    fetched_at_utc=fetched_at_utc,
                )
            )

            # 2. Medicaid SDUD
            sdud_url = f"{MEDICAID_DATASTORE_BASE}/{sdud_id}/0"
            sdud_records = fetch_dkan_all_rows(
                sdud_id,
                property_name="product_name",
                like_value=f"{brand_name.upper()}%",
                poster=poster,
            )
            sdud_snap = resolved_raw / f"medicaid_sdud_{sdud_year}_{prod_id}_{run_stamp}.json"
            pending_files.append(
                (
                    sdud_snap,
                    json.dumps(
                        {"url": sdud_url, "year": sdud_year, "fetched_at_utc": fetched_at_utc, "records": sdud_records},
                        indent=2,
                    ).encode("utf-8"),
                )
            )
            spending_rows.extend(
                aggregate_sdud_rows(
                    sdud_records,
                    product_id=prod_id,
                    molecule_id=mol_id,
                    brand_name=brand_name,
                    source_url=sdud_url,
                    raw_snapshot_ref=sdud_snap.name,
                    fetched_at_utc=fetched_at_utc,
                )
            )

            # 3. Medicaid NADAC
            nadac_url = f"{MEDICAID_DATASTORE_BASE}/{nadac_id}/0"
            nadac_records = fetch_dkan_all_rows(
                nadac_id,
                property_name="ndc_description",
                like_value=f"{brand_name.upper()}%",
                poster=poster,
            )
            nadac_snap = resolved_raw / f"medicaid_nadac_{nadac_year}_{prod_id}_{run_stamp}.json"
            pending_files.append(
                (
                    nadac_snap,
                    json.dumps(
                        {"url": nadac_url, "year": nadac_year, "fetched_at_utc": fetched_at_utc, "records": nadac_records},
                        indent=2,
                    ).encode("utf-8"),
                )
            )
            for row in parse_nadac_rows(
                nadac_records,
                product_id=prod_id,
                molecule_id=mol_id,
                brand_name=brand_name,
                source_url=nadac_url,
                raw_snapshot_ref=nadac_snap.name,
                fetched_at_utc=fetched_at_utc,
            ):
                nadac_by_pk[(row["ndc"], row["effective_date"])] = row

        final_nadac = list(nadac_by_pk.values())

        # Write immutable raw snapshots only after all fetches succeed.
        for path, content in pending_files:
            path.write_bytes(content)

        con.execute("BEGIN TRANSACTION")
        con.execute("DELETE FROM fact_public_spending WHERE program = 'medicare_part_d'")
        con.execute(
            "DELETE FROM fact_public_spending WHERE program = 'medicaid_sdud' AND period_start LIKE ?",
            [f"{sdud_year}-%"],
        )
        con.execute(
            "DELETE FROM fact_nadac_price WHERE effective_date LIKE ?",
            [f"{nadac_year}-%"],
        )
        if spending_rows:
            cols = list(spending_rows[0].keys())
            placeholders = ", ".join("?" for _ in cols)
            con.executemany(
                f"INSERT OR REPLACE INTO fact_public_spending ({', '.join(cols)}) VALUES ({placeholders})",
                [tuple(r[c] for c in cols) for r in spending_rows],
            )
        if final_nadac:
            cols = list(final_nadac[0].keys())
            placeholders = ", ".join("?" for _ in cols)
            con.executemany(
                f"INSERT OR REPLACE INTO fact_nadac_price ({', '.join(cols)}) VALUES ({placeholders})",
                [tuple(r[c] for c in cols) for r in final_nadac],
            )
        con.execute("COMMIT")

    return PublicSpendingCounts(
        spending_rows_loaded=len(spending_rows),
        nadac_rows_loaded=len(final_nadac),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest CMS Part D spending, Medicaid SDUD, and Medicaid NADAC data."
    )
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--sdud-year", type=int, default=2025)
    parser.add_argument("--nadac-year", type=int, default=2026)
    args = parser.parse_args(argv)

    counts = ingest_cms_medicaid(
        db_path=args.db,
        raw_dir=args.raw_dir,
        sdud_year=args.sdud_year,
        nadac_year=args.nadac_year,
    )
    print(
        f"Loaded {counts.spending_rows_loaded} CMS/Medicaid spending rows and "
        f"{counts.nadac_rows_loaded} NADAC price rows."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
