"""Build and validate the canonical GLP-1 seed registry in DuckDB (PRD-001)."""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any

import duckdb

DEFAULT_SEED_RESOURCE = "glp1_assets.json"


def default_db_path() -> Path:
    return Path.cwd() / "data" / "warehouse" / "allseer.duckdb"


REQUIRED_MOLECULE_FIELDS = (
    "molecule_id",
    "inn_name",
    "mechanism_class",
    "sponsor",
    "sponsor_ticker",
    "sponsor_sec_cik",
    "sec_filing_type",
    "reporting_currency",
    "regulatory_pathway",
    "marketing_status",
    "ctgov_aliases",
    "products",
)
REQUIRED_PRODUCT_FIELDS = (
    "product_id",
    "brand_name",
    "route",
    "primary_indications",
    "sec_revenue_labels",
)
VALID_PATHWAYS = {"NDA", "BLA"}


@dataclass(frozen=True)
class RegistryCounts:
    molecules: int
    products: int
    aliases: int


def load_seed_data(seed_path: Path | None = None) -> dict[str, Any]:
    if seed_path is None:
        text = (
            resources.files("allseer")
            .joinpath("seed", DEFAULT_SEED_RESOURCE)
            .read_text(encoding="utf-8")
        )
    else:
        text = seed_path.read_text(encoding="utf-8")
    raw = json.loads(text)
    if not isinstance(raw, dict) or not isinstance(raw.get("molecules"), list):
        raise ValueError("Seed file must contain a top-level 'molecules' list.")
    validate_seed_data(raw)
    return raw


def validate_seed_data(data: dict[str, Any]) -> None:
    seen_molecules: set[str] = set()
    seen_products: set[str] = set()
    seen_fda_apps: set[str] = set()

    for mol in data["molecules"]:
        for field in REQUIRED_MOLECULE_FIELDS:
            if field not in mol or mol[field] is None or mol[field] == "":
                raise ValueError(f"Molecule missing required field {field!r}: {mol}")
        mol_id = str(mol["molecule_id"])
        if mol_id in seen_molecules:
            raise ValueError(f"Duplicate molecule_id: {mol_id}")
        seen_molecules.add(mol_id)

        if mol["regulatory_pathway"] not in VALID_PATHWAYS:
            raise ValueError(
                f"Invalid regulatory_pathway {mol['regulatory_pathway']!r} for {mol_id}"
            )
        if not mol["products"]:
            raise ValueError(f"Molecule {mol_id} must define at least one product.")

        for prod in mol["products"]:
            for field in REQUIRED_PRODUCT_FIELDS:
                if field not in prod or prod[field] is None:
                    raise ValueError(f"Product missing required field {field!r}: {prod}")
            prod_id = str(prod["product_id"])
            if prod_id in seen_products:
                raise ValueError(f"Duplicate product_id: {prod_id}")
            seen_products.add(prod_id)

            fda_app = prod.get("fda_application_no")
            if fda_app:
                if fda_app in seen_fda_apps:
                    raise ValueError(f"Duplicate fda_application_no: {fda_app}")
                seen_fda_apps.add(fda_app)


def build_registry(
    seed_path: Path | None = None,
    db_path: Path | None = None,
    export_dir: Path | None = None,
) -> RegistryCounts:
    data = load_seed_data(seed_path)
    resolved_db_path = db_path if db_path is not None else default_db_path()
    loaded_at_utc = datetime.now(timezone.utc).isoformat()
    source_name = "seed_registry"
    source_ref = (
        seed_path.name if seed_path is not None else f"allseer/seed/{DEFAULT_SEED_RESOURCE}"
    )

    molecule_rows: list[tuple[Any, ...]] = []
    product_rows: list[tuple[Any, ...]] = []
    alias_rows: list[tuple[Any, ...]] = []
    seen_aliases: set[tuple[str, str, str, str]] = set()

    def add_alias(mol_id: str, prod_id: str | None, alias_type: str, value: str) -> None:
        cleaned = value.strip()
        if not cleaned:
            return
        key = (mol_id, prod_id or "", alias_type, cleaned.lower())
        if key in seen_aliases:
            return
        seen_aliases.add(key)
        alias_rows.append(
            (mol_id, prod_id, alias_type, cleaned, source_name, source_ref, loaded_at_utc)
        )

    for mol in data["molecules"]:
        mol_id = mol["molecule_id"]
        molecule_rows.append(
            (
                mol_id,
                mol["inn_name"],
                mol["mechanism_class"],
                mol["sponsor"],
                mol["sponsor_ticker"],
                mol["sponsor_sec_cik"],
                mol["sec_filing_type"],
                mol["reporting_currency"],
                mol["regulatory_pathway"],
                mol["marketing_status"],
                source_name,
                source_ref,
                loaded_at_utc,
            )
        )
        add_alias(mol_id, None, "inn_name", mol["inn_name"])
        for alias in mol["ctgov_aliases"]:
            add_alias(mol_id, None, "ctgov_intervention", alias)

        for prod in mol["products"]:
            prod_id = prod["product_id"]
            fda_app = prod.get("fda_application_no")
            product_rows.append(
                (
                    prod_id,
                    mol_id,
                    prod["brand_name"],
                    prod["route"],
                    fda_app,
                    "|".join(prod["primary_indications"]),
                    source_name,
                    source_ref,
                    loaded_at_utc,
                )
            )
            add_alias(mol_id, prod_id, "brand_name", prod["brand_name"])
            if fda_app:
                add_alias(mol_id, prod_id, "fda_application_no", fda_app)
            for label in prod["sec_revenue_labels"]:
                add_alias(mol_id, prod_id, "sec_revenue_label", label)

    resolved_db_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(resolved_db_path)) as con:
        con.execute("BEGIN TRANSACTION")
        con.execute(
            """
            CREATE OR REPLACE TABLE dim_molecule (
                molecule_id VARCHAR PRIMARY KEY,
                inn_name VARCHAR NOT NULL,
                mechanism_class VARCHAR NOT NULL,
                sponsor VARCHAR NOT NULL,
                sponsor_ticker VARCHAR NOT NULL,
                sponsor_sec_cik VARCHAR NOT NULL,
                sec_filing_type VARCHAR NOT NULL,
                reporting_currency VARCHAR NOT NULL,
                regulatory_pathway VARCHAR NOT NULL,
                marketing_status VARCHAR NOT NULL,
                source_name VARCHAR NOT NULL,
                source_ref VARCHAR NOT NULL,
                loaded_at_utc VARCHAR NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE OR REPLACE TABLE dim_product (
                product_id VARCHAR PRIMARY KEY,
                molecule_id VARCHAR NOT NULL,
                brand_name VARCHAR NOT NULL,
                route VARCHAR NOT NULL,
                fda_application_no VARCHAR,
                primary_indications VARCHAR NOT NULL,
                source_name VARCHAR NOT NULL,
                source_ref VARCHAR NOT NULL,
                loaded_at_utc VARCHAR NOT NULL
            )
            """
        )
        con.execute(
            """
            CREATE OR REPLACE TABLE dim_alias (
                molecule_id VARCHAR NOT NULL,
                product_id VARCHAR,
                alias_type VARCHAR NOT NULL,
                alias_value VARCHAR NOT NULL,
                source_name VARCHAR NOT NULL,
                source_ref VARCHAR NOT NULL,
                loaded_at_utc VARCHAR NOT NULL
            )
            """
        )
        con.executemany(
            "INSERT INTO dim_molecule VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            molecule_rows,
        )
        con.executemany(
            "INSERT INTO dim_product VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            product_rows,
        )
        con.executemany(
            "INSERT INTO dim_alias VALUES (?, ?, ?, ?, ?, ?, ?)",
            alias_rows,
        )
        con.execute("COMMIT")

        if export_dir is not None:
            export_dir.mkdir(parents=True, exist_ok=True)
            for table in ("dim_molecule", "dim_product", "dim_alias"):
                target = (export_dir / f"{table}.parquet").as_posix()
                con.execute(f"COPY {table} TO ? (FORMAT PARQUET)", [target])

    return RegistryCounts(
        molecules=len(molecule_rows),
        products=len(product_rows),
        aliases=len(alias_rows),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build canonical GLP-1 seed registry tables in DuckDB."
    )
    parser.add_argument("--seed", type=Path, default=None)
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--export-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    target_db = args.db if args.db is not None else default_db_path()
    counts = build_registry(args.seed, target_db, args.export_dir)
    print(
        f"Loaded {counts.molecules} molecules, {counts.products} products, "
        f"and {counts.aliases} aliases into {target_db}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
