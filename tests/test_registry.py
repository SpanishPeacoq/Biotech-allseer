from __future__ import annotations

import copy
import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import duckdb

from allseer.registry import (
    build_registry,
    default_db_path,
    load_seed_data,
    main,
    validate_seed_data,
)


class RegistryTests(unittest.TestCase):
    def test_seed_data_loads_expected_glp1_universe(self) -> None:
        data = load_seed_data()
        mol_ids = {m["molecule_id"] for m in data["molecules"]}
        self.assertEqual(len(mol_ids), 8)
        self.assertIn("mol_semaglutide", mol_ids)
        self.assertIn("mol_tirzepatide", mol_ids)
        self.assertIn("mol_dulaglutide", mol_ids)
        self.assertIn("mol_maridebart_cafraglutide", mol_ids)

    def test_build_registry_is_idempotent_and_preserves_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            export_dir = tmp_path / "parquet"

            first = build_registry(None, db_path, export_dir)
            second = build_registry(None, db_path, export_dir)
            self.assertEqual(first, second)
            self.assertEqual(first.molecules, 8)
            self.assertEqual(first.products, 12)
            self.assertGreater(first.aliases, 30)

            with duckdb.connect(str(db_path)) as con:
                mol_count = con.execute("SELECT COUNT(*) FROM dim_molecule").fetchone()[0]
                prod_count = con.execute("SELECT COUNT(*) FROM dim_product").fetchone()[0]
                alias_count = con.execute("SELECT COUNT(*) FROM dim_alias").fetchone()[0]
                self.assertEqual(mol_count, first.molecules)
                self.assertEqual(prod_count, first.products)
                self.assertEqual(alias_count, first.aliases)

                # Provenance & UTC timestamp check (PRD-NFR-001, PRD-NFR-004)
                null_prov = con.execute(
                    """
                    SELECT COUNT(*) FROM dim_molecule
                    WHERE source_name IS NULL OR source_ref IS NULL OR loaded_at_utc IS NULL
                    """
                ).fetchone()[0]
                self.assertEqual(null_prov, 0)

                sample_ts = con.execute(
                    "SELECT loaded_at_utc FROM dim_molecule LIMIT 1"
                ).fetchone()[0]
                parsed = datetime.fromisoformat(sample_ts)
                self.assertIsNotNone(parsed.tzinfo)
                self.assertEqual(parsed.utcoffset().total_seconds(), 0)

                # Verify multi-brand molecule mapping (semaglutide -> 3 brands)
                sema_brands = {
                    row[0]
                    for row in con.execute(
                        "SELECT brand_name FROM dim_product WHERE molecule_id = 'mol_semaglutide'"
                    ).fetchall()
                }
                self.assertEqual(sema_brands, {"Ozempic", "Rybelsus", "Wegovy"})

            # Parquet exports exist and are readable by DuckDB
            for table in ("dim_molecule", "dim_product", "dim_alias"):
                pq = export_dir / f"{table}.parquet"
                self.assertTrue(pq.exists())
                with duckdb.connect() as con:
                    count = con.execute(
                        "SELECT COUNT(*) FROM read_parquet(?)", [pq.as_posix()]
                    ).fetchone()[0]
                    self.assertGreater(count, 0)

    def test_cli_works_from_arbitrary_working_directory_with_packaged_seed(self) -> None:
        orig_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            try:
                os.chdir(tmp_path)
                self.assertEqual(
                    default_db_path(),
                    tmp_path / "data" / "warehouse" / "allseer.duckdb",
                )
                rc = main([])
                self.assertEqual(rc, 0)
                self.assertTrue(default_db_path().exists())
            finally:
                os.chdir(orig_cwd)

    def test_explicit_external_seed_path_overrides_packaged_default(self) -> None:
        custom = copy.deepcopy(load_seed_data())
        custom["molecules"] = custom["molecules"][:1]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            seed_file = tmp_path / "custom_seed.json"
            seed_file.write_text(json.dumps(custom), encoding="utf-8")
            db_path = tmp_path / "custom.duckdb"
            counts = build_registry(seed_file, db_path)
            self.assertEqual(counts.molecules, 1)
            with duckdb.connect(str(db_path)) as con:
                ref = con.execute("SELECT source_ref FROM dim_molecule LIMIT 1").fetchone()[0]
                self.assertEqual(ref, "custom_seed.json")

    def test_validate_rejects_duplicate_molecule_id(self) -> None:
        data = copy.deepcopy(load_seed_data())
        data["molecules"].append(copy.deepcopy(data["molecules"][0]))
        with self.assertRaises(ValueError):
            validate_seed_data(data)

    def test_validate_rejects_invalid_pathway(self) -> None:
        data = copy.deepcopy(load_seed_data())
        data["molecules"][0]["regulatory_pathway"] = "INVALID"
        with self.assertRaises(ValueError):
            validate_seed_data(data)


if __name__ == "__main__":
    unittest.main()
