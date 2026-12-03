from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import duckdb

from allseer.dashboard import (
    export_warehouse_tables,
    load_dossier_data,
    render_dossier_html,
)
from allseer.registry import build_registry


class DashboardTests(unittest.TestCase):
    def test_load_and_render_works_with_registry_only_and_escapes_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "allseer.duckdb"
            build_registry(db_path=db_path)

            data = load_dossier_data(db_path)
            self.assertEqual(len(data["dossiers"]), 8)

            # Inject a mock script payload to confirm HTML escaping
            data["dossiers"][0]["molecule"]["sponsor"] = "<script>alert(1)</script>"
            html_doc = render_dossier_html(data)
            self.assertIn("Biotech-allseer", html_doc)
            self.assertIn("Measure Separation &amp; Known Public-Data Gaps", html_doc)
            self.assertNotIn("<script>alert(1)</script>", html_doc)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_doc)

    def test_export_warehouse_tables_writes_valid_csv_and_parquet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            export_dir = tmp_path / "exports"
            build_registry(db_path=db_path)

            exported = export_warehouse_tables(export_dir, db_path=db_path)
            self.assertEqual(exported["dim_molecule"], 8)
            self.assertEqual(exported["dim_product"], 12)

            csv_file = export_dir / "csv" / "dim_molecule.csv"
            pq_file = export_dir / "parquet" / "dim_molecule.parquet"
            self.assertTrue(csv_file.exists())
            self.assertTrue(pq_file.exists())
            with duckdb.connect() as con:
                pq_count = con.execute(
                    "SELECT COUNT(*) FROM read_parquet(?)", [pq_file.as_posix()]
                ).fetchone()[0]
                self.assertEqual(pq_count, 8)

    def test_patent_counts_deduplicate_use_codes_and_render_exclusivity_section(self) -> None:
        from test_fda import fake_openfda_fetch, make_orange_book_zip
        from allseer.connectors.fda import ingest_fda_regulatory

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            build_registry(db_path=db_path)
            ob_bytes = make_orange_book_zip()
            ingest_fda_regulatory(
                db_path=db_path,
                raw_dir=tmp_path / "raw_fda",
                json_fetcher=fake_openfda_fetch,
                bytes_fetcher=lambda _u: ob_bytes,
            )
            data = load_dossier_data(db_path)
            sema = next(d for d in data["dossiers"] if d["molecule"]["molecule_id"] == "mol_semaglutide")
            # Patent 8129343 appears twice with U-3170 and U-3880 -> must count as 1 distinct patent
            self.assertEqual(sema["patent_count"], 1)
            html_doc = render_dossier_html(data)
            self.assertIn("FDA Patents, Exclusivities & Generic ANDAs", html_doc)
            self.assertIn("8129343", html_doc)
            self.assertIn("U-3170", html_doc)
            self.assertIn("U-3880", html_doc)
            self.assertIn("I-930", html_doc)

    def test_load_dossier_raises_without_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "empty.duckdb"
            duckdb.connect(str(db_path)).close()
            with self.assertRaises(RuntimeError):
                load_dossier_data(db_path)


if __name__ == "__main__":
    unittest.main()
