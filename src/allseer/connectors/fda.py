"""FDA Drugs@FDA, openFDA labels, Orange Book, and Purple Book connector (PRD-003)."""

from __future__ import annotations

import argparse
import csv
import io
import json
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import duckdb

from allseer.registry import default_db_path

OPENFDA_DRUGSFDA_URL = "https://api.fda.gov/drug/drugsfda.json"
OPENFDA_LABEL_URL = "https://api.fda.gov/drug/label.json"
ORANGE_BOOK_ZIP_URL = "https://www.fda.gov/media/76860/download"
USER_AGENT = "Biotech-allseer/0.1 (public-data-research)"


def default_raw_dir() -> Path:
    return Path.cwd() / "data" / "raw" / "fda"


@dataclass(frozen=True)
class FdaIngestCounts:
    approvals_loaded: int
    exclusivity_rows_loaded: int


JsonFetchFn = Callable[[str], dict[str, Any] | None]
BytesFetchFn = Callable[[str], bytes]


def _validate_https(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"Only HTTPS URLs are permitted, got: {parsed.scheme!r}")


def fetch_json_optional(url: str, timeout: int = 30) -> dict[str, Any] | None:
    """Fetch JSON over HTTPS; return None on HTTP 404 (openFDA no-match response)."""
    _validate_https(url)
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def fetch_bytes(url: str, timeout: int = 60) -> bytes:
    _validate_https(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def parse_fda_date(raw: str | None) -> str | None:
    """Normalize YYYYMMDD or 'Mon D, YYYY' FDA dates to ISO YYYY-MM-DD."""
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%b %d, %Y", "%B %d, %Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return text


def _strip_app_prefix(app_no: str) -> tuple[str, str]:
    upper = app_no.strip().upper()
    for prefix in ("NDA", "BLA", "ANDA"):
        if upper.startswith(prefix):
            return prefix, upper[len(prefix) :].zfill(6)
    return "NDA", upper.zfill(6)


def parse_drugsfda_record(
    *,
    product_id: str,
    molecule_id: str,
    brand_name: str,
    fda_application_no: str,
    drugsfda_payload: dict[str, Any] | None,
    label_payload: dict[str, Any] | None,
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> dict[str, Any]:
    app_type, _ = _strip_app_prefix(fda_application_no)
    results = (drugsfda_payload or {}).get("results") or []
    rec = results[0] if results else {}
    submissions = rec.get("submissions") or []

    orig_dates = [
        parse_fda_date(s.get("submission_status_date"))
        for s in submissions
        if s.get("submission_type") == "ORIG" and s.get("submission_status") == "AP"
    ]
    orig_dates = [d for d in orig_dates if d]
    all_dates = [
        parse_fda_date(s.get("submission_status_date")) for s in submissions
    ]
    all_dates = [d for d in all_dates if d]
    supplements = sum(1 for s in submissions if s.get("submission_type") == "SUPPL")

    label_results = (label_payload or {}).get("results") or []
    label_rec = label_results[0] if label_results else {}
    indications_list = label_rec.get("indications_and_usage") or []
    indications_text = (
        str(indications_list[0]).strip()[:1000] if indications_list else None
    )
    label_effective = parse_fda_date(label_rec.get("effective_time"))

    return {
        "fda_application_no": fda_application_no,
        "product_id": product_id,
        "molecule_id": molecule_id,
        "brand_name": brand_name,
        "application_type": app_type,
        "sponsor_name": rec.get("sponsor_name"),
        "orig_approval_date": min(orig_dates) if orig_dates else None,
        "latest_submission_date": max(all_dates) if all_dates else None,
        "supplement_count": supplements,
        "labeled_indications_excerpt": indications_text,
        "label_effective_date": label_effective,
        "source_name": "openfda_drugsfda",
        "source_url": f"{OPENFDA_DRUGSFDA_URL}?search=application_number:{fda_application_no}",
        "raw_snapshot_ref": raw_snapshot_ref,
        "fetched_at_utc": fetched_at_utc,
    }


def _read_tilde_table(zip_file: zipfile.ZipFile, member: str) -> list[dict[str, str]]:
    text = zip_file.read(member).decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text), delimiter="~")
    return [dict(row) for row in reader]


def parse_orange_book_zip(
    zip_bytes: bytes,
    *,
    nda_map: dict[str, tuple[str, str, str]],
    inn_to_molecule: dict[str, str],
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> list[dict[str, Any]]:
    """Extract patents, exclusivities, and generic ANDAs for tracked NDA/INN drugs."""
    rows: list[dict[str, Any]] = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        patents = _read_tilde_table(zf, "patent.txt")
        exclusivities = _read_tilde_table(zf, "exclusivity.txt")
        products = _read_tilde_table(zf, "products.txt")

    for row in patents:
        if (row.get("Appl_Type") or "").strip().upper() != "N":
            continue
        app_num = (row.get("Appl_No") or "").strip().zfill(6)
        if app_num not in nda_map:
            continue
        fda_app_no, prod_id, mol_id = nda_map[app_num]
        patent_no = (row.get("Patent_No") or "").strip()
        if not patent_no:
            continue
        rows.append(
            {
                "fda_application_no": fda_app_no,
                "product_id": prod_id,
                "molecule_id": mol_id,
                "record_type": "orange_book_patent",
                "code_or_patent_no": patent_no,
                "product_no": (row.get("Product_No") or "").strip() or "000",
                "expiration_date": parse_fda_date(row.get("Patent_Expire_Date_Text")),
                "drug_substance_flag": (row.get("Drug_Substance_Flag") or "").strip() or None,
                "drug_product_flag": (row.get("Drug_Product_Flag") or "").strip() or None,
                "detail": (row.get("Patent_Use_Code") or "").strip(),
                "source_name": "fda_orange_book",
                "source_url": ORANGE_BOOK_ZIP_URL,
                "raw_snapshot_ref": raw_snapshot_ref,
                "fetched_at_utc": fetched_at_utc,
            }
        )

    for row in exclusivities:
        if (row.get("Appl_Type") or "").strip().upper() != "N":
            continue
        app_num = (row.get("Appl_No") or "").strip().zfill(6)
        if app_num not in nda_map:
            continue
        fda_app_no, prod_id, mol_id = nda_map[app_num]
        code = (row.get("Exclusivity_Code") or "").strip()
        if not code:
            continue
        rows.append(
            {
                "fda_application_no": fda_app_no,
                "product_id": prod_id,
                "molecule_id": mol_id,
                "record_type": "orange_book_exclusivity",
                "code_or_patent_no": code,
                "product_no": (row.get("Product_No") or "").strip() or "000",
                "expiration_date": parse_fda_date(row.get("Exclusivity_Date")),
                "drug_substance_flag": None,
                "drug_product_flag": None,
                "detail": "",
                "source_name": "fda_orange_book",
                "source_url": ORANGE_BOOK_ZIP_URL,
                "raw_snapshot_ref": raw_snapshot_ref,
                "fetched_at_utc": fetched_at_utc,
            }
        )

    # Capture approved generic ANDAs matching tracked molecule INNs (e.g., liraglutide).
    for row in products:
        if (row.get("Appl_Type") or "").strip().upper() != "A":
            continue
        ingredient = (row.get("Ingredient") or "").strip().lower()
        mol_id = inn_to_molecule.get(ingredient)
        if not mol_id:
            continue
        anda_no = f"ANDA{(row.get('Appl_No') or '').strip().zfill(6)}"
        rows.append(
            {
                "fda_application_no": anda_no,
                "product_id": None,
                "molecule_id": mol_id,
                "record_type": "orange_book_generic_anda",
                "code_or_patent_no": anda_no,
                "product_no": (row.get("Product_No") or "").strip() or "000",
                "expiration_date": parse_fda_date(row.get("Approval_Date")),
                "drug_substance_flag": None,
                "drug_product_flag": None,
                "detail": (row.get("Applicant_Full_Name") or row.get("Applicant") or "").strip(),
                "source_name": "fda_orange_book",
                "source_url": ORANGE_BOOK_ZIP_URL,
                "raw_snapshot_ref": raw_snapshot_ref,
                "fetched_at_utc": fetched_at_utc,
            }
        )
    return rows


def parse_purple_book_csv(
    csv_bytes: bytes,
    *,
    bla_map: dict[str, tuple[str, str, str]],
    raw_snapshot_ref: str,
    fetched_at_utc: str,
) -> list[dict[str, Any]]:
    """Parse a user-supplied local FDA Purple Book CSV snapshot for tracked BLAs."""
    rows: list[dict[str, Any]] = []
    text = csv_bytes.decode("utf-8", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    for row in reader:
        raw_bla = (row.get("BLA Number") or row.get("bla_number") or "").strip()
        if not raw_bla:
            continue
        digits = "".join(ch for ch in raw_bla if ch.isdigit()).zfill(6)
        if digits not in bla_map:
            continue
        fda_app_no, prod_id, mol_id = bla_map[digits]
        excl_date = parse_fda_date(
            row.get("Exclusivity Expiration Date") or row.get("exclusivity_expiration_date")
        )
        detail = (
            row.get("Ref. Product Proper Name")
            or row.get("Proper Name")
            or row.get("BLA Type")
            or ""
        ).strip()
        rows.append(
            {
                "fda_application_no": fda_app_no,
                "product_id": prod_id,
                "molecule_id": mol_id,
                "record_type": "purple_book_biologic",
                "code_or_patent_no": fda_app_no,
                "product_no": "000",
                "expiration_date": excl_date,
                "drug_substance_flag": None,
                "drug_product_flag": None,
                "detail": detail,
                "source_name": "fda_purple_book",
                "source_url": "https://purplebooksearch.fda.gov/",
                "raw_snapshot_ref": raw_snapshot_ref,
                "fetched_at_utc": fetched_at_utc,
            }
        )
    return rows


def _ensure_tables(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_fda_approval (
            fda_application_no VARCHAR PRIMARY KEY,
            product_id VARCHAR NOT NULL,
            molecule_id VARCHAR NOT NULL,
            brand_name VARCHAR NOT NULL,
            application_type VARCHAR NOT NULL,
            sponsor_name VARCHAR,
            orig_approval_date VARCHAR,
            latest_submission_date VARCHAR,
            supplement_count INTEGER NOT NULL,
            labeled_indications_excerpt VARCHAR,
            label_effective_date VARCHAR,
            source_name VARCHAR NOT NULL,
            source_url VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS fact_fda_exclusivity (
            fda_application_no VARCHAR NOT NULL,
            product_id VARCHAR,
            molecule_id VARCHAR NOT NULL,
            record_type VARCHAR NOT NULL,
            code_or_patent_no VARCHAR NOT NULL,
            product_no VARCHAR NOT NULL,
            expiration_date VARCHAR,
            drug_substance_flag VARCHAR,
            drug_product_flag VARCHAR,
            detail VARCHAR NOT NULL,
            source_name VARCHAR NOT NULL,
            source_url VARCHAR NOT NULL,
            raw_snapshot_ref VARCHAR NOT NULL,
            fetched_at_utc VARCHAR NOT NULL,
            PRIMARY KEY (fda_application_no, record_type, code_or_patent_no, product_no, detail)
        )
        """
    )


def ingest_fda_regulatory(
    *,
    db_path: Path | None = None,
    raw_dir: Path | None = None,
    purple_book_csv: Path | None = None,
    json_fetcher: JsonFetchFn = fetch_json_optional,
    bytes_fetcher: BytesFetchFn = fetch_bytes,
) -> FdaIngestCounts:
    resolved_db = db_path if db_path is not None else default_db_path()
    resolved_raw = raw_dir if raw_dir is not None else default_raw_dir()
    resolved_raw.mkdir(parents=True, exist_ok=True)
    fetched_dt = datetime.now(timezone.utc)
    fetched_at_utc = fetched_dt.isoformat()
    run_stamp = fetched_dt.strftime("%Y%m%dT%H%M%S%fZ")

    with duckdb.connect(str(resolved_db)) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "dim_product" not in tables or "dim_molecule" not in tables:
            raise RuntimeError(
                "Canonical registry tables not found; run 'allseer.registry' first."
            )
        products = con.execute(
            """
            SELECT product_id, molecule_id, brand_name, fda_application_no
            FROM dim_product
            WHERE fda_application_no IS NOT NULL
            ORDER BY fda_application_no
            """
        ).fetchall()
        inn_to_molecule = {
            inn.strip().lower(): mol_id
            for mol_id, inn in con.execute(
                "SELECT molecule_id, inn_name FROM dim_molecule"
            ).fetchall()
        }
        _ensure_tables(con)

        nda_map: dict[str, tuple[str, str, str]] = {}
        bla_map: dict[str, tuple[str, str, str]] = {}
        approvals: list[dict[str, Any]] = []
        pending_files: list[tuple[Path, bytes]] = []

        for prod_id, mol_id, brand_name, fda_app_no in products:
            app_type, digits = _strip_app_prefix(fda_app_no)
            if app_type == "NDA":
                nda_map[digits] = (fda_app_no, prod_id, mol_id)
            elif app_type == "BLA":
                bla_map[digits] = (fda_app_no, prod_id, mol_id)

            drugsfda_url = (
                f"{OPENFDA_DRUGSFDA_URL}?search=application_number:{fda_app_no}&limit=1"
            )
            label_url = (
                f"{OPENFDA_LABEL_URL}?search=openfda.application_number:{fda_app_no}"
                "&sort=effective_time:desc&limit=1"
            )
            drugsfda_payload = json_fetcher(drugsfda_url)
            label_payload = json_fetcher(label_url)
            snap_path = resolved_raw / f"openfda_{fda_app_no}_{run_stamp}.json"
            pending_files.append(
                (
                    snap_path,
                    json.dumps(
                        {
                            "fda_application_no": fda_app_no,
                            "fetched_at_utc": fetched_at_utc,
                            "drugsfda": drugsfda_payload,
                            "label": label_payload,
                        },
                        indent=2,
                    ).encode("utf-8"),
                )
            )
            approvals.append(
                parse_drugsfda_record(
                    product_id=prod_id,
                    molecule_id=mol_id,
                    brand_name=brand_name,
                    fda_application_no=fda_app_no,
                    drugsfda_payload=drugsfda_payload,
                    label_payload=label_payload,
                    raw_snapshot_ref=snap_path.name,
                    fetched_at_utc=fetched_at_utc,
                )
            )

        ob_zip_bytes = bytes_fetcher(ORANGE_BOOK_ZIP_URL)
        ob_snap_path = resolved_raw / f"orange_book_{run_stamp}.zip"
        pending_files.append((ob_snap_path, ob_zip_bytes))
        excl_rows = parse_orange_book_zip(
            ob_zip_bytes,
            nda_map=nda_map,
            inn_to_molecule=inn_to_molecule,
            raw_snapshot_ref=ob_snap_path.name,
            fetched_at_utc=fetched_at_utc,
        )
        if purple_book_csv is not None:
            pb_bytes = purple_book_csv.read_bytes()
            pb_snap_path = resolved_raw / f"purple_book_{run_stamp}.csv"
            pending_files.append((pb_snap_path, pb_bytes))
            excl_rows.extend(
                parse_purple_book_csv(
                    pb_bytes,
                    bla_map=bla_map,
                    raw_snapshot_ref=pb_snap_path.name,
                    fetched_at_utc=fetched_at_utc,
                )
            )

        # Deduplicate exclusivity rows by full primary key (preserving distinct use codes).
        dedup_excl: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
        for row in excl_rows:
            pk = (
                row["fda_application_no"],
                row["record_type"],
                row["code_or_patent_no"],
                row["product_no"],
                row["detail"],
            )
            dedup_excl[pk] = row
        final_excl = list(dedup_excl.values())

        # Write immutable raw snapshots only after all fetches and parses succeed.
        for path, content in pending_files:
            path.write_bytes(content)

        con.execute("BEGIN TRANSACTION")
        con.execute("DELETE FROM fact_fda_approval")
        con.execute("DELETE FROM fact_fda_exclusivity")
        if approvals:
            cols = list(approvals[0].keys())
            placeholders = ", ".join("?" for _ in cols)
            con.executemany(
                f"INSERT INTO fact_fda_approval ({', '.join(cols)}) VALUES ({placeholders})",
                [tuple(r[c] for c in cols) for r in approvals],
            )
        if final_excl:
            cols = list(final_excl[0].keys())
            placeholders = ", ".join("?" for _ in cols)
            con.executemany(
                f"INSERT INTO fact_fda_exclusivity ({', '.join(cols)}) VALUES ({placeholders})",
                [tuple(r[c] for c in cols) for r in final_excl],
            )
        con.execute("COMMIT")

    return FdaIngestCounts(
        approvals_loaded=len(approvals),
        exclusivity_rows_loaded=len(final_excl),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ingest FDA Drugs@FDA, labels, Orange Book, and optional Purple Book data."
    )
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--raw-dir", type=Path, default=None)
    parser.add_argument("--purple-book-csv", type=Path, default=None)
    args = parser.parse_args(argv)

    counts = ingest_fda_regulatory(
        db_path=args.db,
        raw_dir=args.raw_dir,
        purple_book_csv=args.purple_book_csv,
    )
    print(
        f"Loaded {counts.approvals_loaded} FDA approvals and "
        f"{counts.exclusivity_rows_loaded} patent/exclusivity/generic rows."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
