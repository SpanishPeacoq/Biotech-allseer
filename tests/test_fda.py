from __future__ import annotations

import io
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from allseer.connectors.fda import (
    fetch_bytes,
    fetch_json_optional,
    ingest_fda_regulatory,
    parse_fda_date,
)
from allseer.registry import build_registry


def make_orange_book_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "patent.txt",
            "Appl_Type~Appl_No~Product_No~Patent_No~Patent_Expire_Date_Text~"
            "Drug_Substance_Flag~Drug_Product_Flag~Patent_Use_Code~Delist_Flag~Submission_Date\n"
            "N~215256~001~8129343~Dec 5, 2031~Y~Y~U-3170~~\n"
            "N~215256~001~8129343~Dec 5, 2031~Y~Y~U-3880~~\n"
            "N~999999~001~1111111~Jan 1, 2030~Y~Y~~~\n",
        )
        zf.writestr(
            "exclusivity.txt",
            "Appl_Type~Appl_No~Product_No~Exclusivity_Code~Exclusivity_Date\n"
            "N~215256~001~I-930~Mar 8, 2027\n",
        )
        zf.writestr(
            "products.txt",
            "Ingredient~DF;Route~Trade_Name~Applicant~Strength~Appl_Type~Appl_No~"
            "Product_No~TE_Code~Approval_Date~RLD~RS~Type~Applicant_Full_Name\n"
            "LIRAGLUTIDE~SOLUTION;SUBCUTANEOUS~LIRAGLUTIDE~TEVA~18MG/3ML~A~212582~"
            "001~AB~Dec 23, 2024~No~No~RX~TEVA PHARMACEUTICALS USA INC\n"
            "ASPIRIN~TABLET;ORAL~ASPIRIN~OTHER~81MG~A~012345~001~AB~Jan 1, 1990~No~No~RX~OTHER\n",
        )
    return buf.getvalue()


def fake_openfda_fetch(url: str) -> dict[str, Any] | None:
    if "drugsfda.json" in url:
        if "NDA215256" in url:
            return {
                "results": [
                    {
                        "application_number": "NDA215256",
                        "sponsor_name": "NOVO NORDISK",
                        "submissions": [
                            {
                                "submission_type": "ORIG",
                                "submission_status": "AP",
                                "submission_status_date": "20210604",
                            },
                            {
                                "submission_type": "SUPPL",
                                "submission_status": "AP",
                                "submission_status_date": "20240308",
                            },
                        ],
                    }
                ]
            }
        if "BLA125469" in url:
            return {
                "results": [
                    {
                        "application_number": "BLA125469",
                        "sponsor_name": "ELI LILLY AND CO",
                        "submissions": [
                            {
                                "submission_type": "ORIG",
                                "submission_status": "AP",
                                "submission_status_date": "20140918",
                            }
                        ],
                    }
                ]
            }
        return None
    if "label.json" in url and "NDA215256" in url:
        return {
            "results": [
                {
                    "effective_time": "20240423",
                    "indications_and_usage": ["WEGOVY is indicated for chronic weight management."],
                }
            ]
        }
    return None


class FdaConnectorTests(unittest.TestCase):
    def test_parse_fda_date_normalizes_formats(self) -> None:
        self.assertEqual(parse_fda_date("20210604"), "2021-06-04")
        self.assertEqual(parse_fda_date("Dec 5, 2031"), "2031-12-05")
        self.assertEqual(parse_fda_date("03/08/2027"), "2027-03-08")
        self.assertIsNone(parse_fda_date(""))

    def test_https_enforced_for_fetchers(self) -> None:
        with self.assertRaises(ValueError):
            fetch_json_optional("http://api.fda.gov/drug/drugsfda.json")
        with self.assertRaises(ValueError):
            fetch_bytes("http://www.fda.gov/media/76860/download")

    def test_ingest_loads_approvals_orange_book_generics_and_purple_book(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw_fda"
            purple_csv = tmp_path / "external_purple_book.csv"
            purple_csv.write_text(
                "BLA Number,Proper Name,Exclusivity Expiration Date\n"
                "125469,dulaglutide,09/18/2026\n"
                "999999,other_biologic,01/01/2030\n",
                encoding="utf-8",
            )
            build_registry(db_path=db_path)
            ob_bytes = make_orange_book_zip()
            seen_label_urls: list[str] = []

            def tracking_fetch(url: str) -> dict[str, Any] | None:
                if "label.json" in url:
                    seen_label_urls.append(url)
                return fake_openfda_fetch(url)

            first = ingest_fda_regulatory(
                db_path=db_path,
                raw_dir=raw_dir,
                purple_book_csv=purple_csv,
                json_fetcher=tracking_fetch,
                bytes_fetcher=lambda _url: ob_bytes,
            )
            second = ingest_fda_regulatory(
                db_path=db_path,
                raw_dir=raw_dir,
                purple_book_csv=purple_csv,
                json_fetcher=tracking_fetch,
                bytes_fetcher=lambda _url: ob_bytes,
            )
            self.assertEqual(first, second)
            self.assertEqual(first.approvals_loaded, 8)
            # 2 distinct patent use codes (Wegovy) + 1 exclusivity + 1 generic ANDA + 1 Purple Book
            self.assertEqual(first.exclusivity_rows_loaded, 5)
            self.assertTrue(
                all("sort=effective_time:desc" in u for u in seen_label_urls)
            )

            # Deleting original external CSV must not break staged Purple Book provenance
            purple_csv.unlink()

            with duckdb.connect(str(db_path)) as con:
                wegovy = con.execute(
                    """
                    SELECT orig_approval_date, supplement_count, label_effective_date, fetched_at_utc
                    FROM fact_fda_approval
                    WHERE fda_application_no = 'NDA215256'
                    """
                ).fetchone()
                self.assertEqual(wegovy[0], "2021-06-04")
                self.assertEqual(wegovy[1], 1)
                self.assertEqual(wegovy[2], "2024-04-23")
                ts = datetime.fromisoformat(wegovy[3])
                self.assertIsNotNone(ts.tzinfo)
                self.assertEqual(ts.utcoffset().total_seconds(), 0)

                use_codes = {
                    row[0]
                    for row in con.execute(
                        """
                        SELECT detail FROM fact_fda_exclusivity
                        WHERE fda_application_no = 'NDA215256'
                          AND record_type = 'orange_book_patent'
                        """
                    ).fetchall()
                }
                self.assertEqual(use_codes, {"U-3170", "U-3880"})

                pb_ref = con.execute(
                    """
                    SELECT raw_snapshot_ref FROM fact_fda_exclusivity
                    WHERE record_type = 'purple_book_biologic'
                    """
                ).fetchone()[0]
                self.assertTrue((raw_dir / pb_ref).exists())

                record_types = {
                    row[0]
                    for row in con.execute(
                        "SELECT record_type FROM fact_fda_exclusivity"
                    ).fetchall()
                }
                self.assertEqual(
                    record_types,
                    {
                        "orange_book_patent",
                        "orange_book_exclusivity",
                        "orange_book_generic_anda",
                        "purple_book_biologic",
                    },
                )

    def test_mid_run_failure_preserves_existing_snapshots_and_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw_fda"
            build_registry(db_path=db_path)
            ob_bytes = make_orange_book_zip()

            ingest_fda_regulatory(
                db_path=db_path,
                raw_dir=raw_dir,
                json_fetcher=fake_openfda_fetch,
                bytes_fetcher=lambda _url: ob_bytes,
            )
            before_files = sorted(p.name for p in raw_dir.iterdir())

            def fail_ob(_url: str) -> bytes:
                raise OSError("Simulated Orange Book download error")

            with self.assertRaises(OSError):
                ingest_fda_regulatory(
                    db_path=db_path,
                    raw_dir=raw_dir,
                    json_fetcher=fake_openfda_fetch,
                    bytes_fetcher=fail_ob,
                )

            self.assertEqual(sorted(p.name for p in raw_dir.iterdir()), before_files)
            with duckdb.connect(str(db_path)) as con:
                self.assertEqual(
                    con.execute("SELECT COUNT(*) FROM fact_fda_approval").fetchone()[0], 8
                )

    def test_ingest_raises_without_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with self.assertRaises(RuntimeError):
                ingest_fda_regulatory(
                    db_path=tmp_path / "empty.duckdb",
                    raw_dir=tmp_path / "raw",
                    json_fetcher=lambda _url: None,
                    bytes_fetcher=lambda _url: make_orange_book_zip(),
                )


if __name__ == "__main__":
    unittest.main()
