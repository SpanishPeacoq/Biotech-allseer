from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from allseer.connectors.cms_medicaid import (
    MEDICAID_METASTORE_URL,
    fetch_dkan_all_rows,
    http_get_json,
    http_post_json,
    ingest_cms_medicaid,
    resolve_medicaid_dataset_id,
)
from allseer.registry import build_registry


FAKE_METASTORE = [
    {"title": "State Drug Utilization Data 2025", "identifier": "sdud-2025-id"},
    {
        "title": "NADAC (National Average Drug Acquisition Cost) 2026",
        "identifier": "nadac-2026-id",
    },
]


def fake_getter(url: str) -> Any:
    if url == MEDICAID_METASTORE_URL:
        return FAKE_METASTORE
    if "Ozempic" in url:
        return [
            {
                "Brnd_Name": "Ozempic",
                "Mftr_Name": "Overall",
                "Tot_Spndng_2023": "9100000000.50",
                "Tot_Clms_2023": "6500000",
                "Tot_Benes_2023": "1800000",
                "Tot_Dsg_Unts_2023": "20000000.5",
                "Avg_Spnd_Per_Clm_2023": "1400.00",
                "Tot_Spndng_2024": "12500000000.00",
                "Tot_Clms_2024": "8500000",
                "Tot_Benes_2024": "2300000",
                "Tot_Dsg_Unts_2024": "26000000.0",
                "Avg_Spnd_Per_Clm_2024": "1470.59",
            },
            {
                "Brnd_Name": "Ozempic",
                "Mftr_Name": "Novo Nordisk",
                "Tot_Spndng_2024": "12500000000.00",
            },
        ]
    return []


def fake_poster(url: str, payload: dict[str, Any]) -> dict[str, Any]:
    cond = payload["conditions"][0]["value"]
    offset = payload.get("offset", 0)
    if "sdud-2025-id" in url and cond == "OZEMPIC%":
        if offset == 0:
            return {
                "count": 4,
                "results": [
                    {
                        "state": "XX",
                        "year": "2025",
                        "quarter": "1",
                        "suppression_used": "false",
                        "total_amount_reimbursed": "1500.75",
                        "number_of_prescriptions": "15",
                        "units_reimbursed": "45.0",
                    },
                    {
                        "state": "AK",
                        "year": "2025",
                        "quarter": "1",
                        "suppression_used": "false",
                        "total_amount_reimbursed": "1000.50",
                        "number_of_prescriptions": "10",
                        "units_reimbursed": "30.0",
                    },
                    {
                        "state": "WY",
                        "year": "2025",
                        "quarter": "1",
                        "suppression_used": "true",
                        "total_amount_reimbursed": "",
                        "number_of_prescriptions": "",
                        "units_reimbursed": "",
                    },
                    {
                        "state": "MI",
                        "year": "2025",
                        "quarter": "1",
                        "suppression_used": "false",
                        "total_amount_reimbursed": "500.25",
                        "number_of_prescriptions": "5",
                        "units_reimbursed": "15.0",
                    },
                ],
            }
        return {"count": 3, "results": []}
    if "nadac-2026-id" in url and cond == "OZEMPIC%":
        return {
            "count": 1,
            "results": [
                {
                    "ndc": "00169418103",
                    "ndc_description": "OZEMPIC 0.25-0.5 MG/DOSE PEN",
                    "nadac_per_unit": "332.02296",
                    "effective_date": "2026-01-01",
                    "pricing_unit": "ML",
                    "classification_for_rate_setting": "B",
                    "as_of_date": "2026-01-07",
                }
            ],
        }
    return {"count": 0, "results": []}


class CmsMedicaidTests(unittest.TestCase):
    def test_https_enforced(self) -> None:
        with self.assertRaises(ValueError):
            http_get_json("http://data.cms.gov/test")
        with self.assertRaises(ValueError):
            http_post_json("http://data.medicaid.gov/test", {})

    def test_resolve_medicaid_dataset_id(self) -> None:
        self.assertEqual(
            resolve_medicaid_dataset_id(
                FAKE_METASTORE, "State Drug Utilization Data", 2025
            ),
            "sdud-2025-id",
        )
        with self.assertRaises(ValueError):
            resolve_medicaid_dataset_id(FAKE_METASTORE, "State Drug Utilization Data", 1900)

    def test_dkan_pagination_fetches_all_pages(self) -> None:
        def paged_post(_url: str, payload: dict[str, Any]) -> dict[str, Any]:
            if payload["offset"] == 0:
                return {"count": 3, "results": [{"id": 1}, {"id": 2}]}
            return {"count": 3, "results": [{"id": 3}]}

        rows = fetch_dkan_all_rows(
            "ds1", property_name="product_name", like_value="OZEMPIC%", page_size=2, poster=paged_post
        )
        self.assertEqual(len(rows), 3)

    def test_ingest_separates_measures_tracks_suppression_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw_cms"
            build_registry(db_path=db_path)

            first = ingest_cms_medicaid(
                db_path=db_path,
                raw_dir=raw_dir,
                sdud_year=2025,
                nadac_year=2026,
                getter=fake_getter,
                poster=fake_poster,
            )
            second = ingest_cms_medicaid(
                db_path=db_path,
                raw_dir=raw_dir,
                sdud_year=2025,
                nadac_year=2026,
                getter=fake_getter,
                poster=fake_poster,
            )
            self.assertEqual(first, second)
            # 2 Part D years (Overall only, not double-counted Novo Nordisk row) + 1 SDUD quarter
            self.assertEqual(first.spending_rows_loaded, 3)
            self.assertEqual(first.nadac_rows_loaded, 1)

            with duckdb.connect(str(db_path)) as con:
                measures = {
                    (r[0], r[1])
                    for r in con.execute(
                        "SELECT program, measure_type FROM fact_public_spending"
                    ).fetchall()
                }
                self.assertEqual(
                    measures,
                    {
                        ("medicare_part_d", "gross_public_spending"),
                        ("medicaid_sdud", "gross_public_reimbursement"),
                    },
                )

                sdud = con.execute(
                    """
                    SELECT period_start, period_end, total_amount_usd, total_claims, suppressed_row_count, fetched_at_utc
                    FROM fact_public_spending
                    WHERE program = 'medicaid_sdud'
                    """
                ).fetchone()
                self.assertEqual(sdud[0], "2025-01-01")
                self.assertEqual(sdud[1], "2025-03-31")
                self.assertAlmostEqual(sdud[2], 1500.75)
                self.assertEqual(sdud[3], 15)
                self.assertEqual(sdud[4], 1)
                ts = datetime.fromisoformat(sdud[5])
                self.assertIsNotNone(ts.tzinfo)
                self.assertEqual(ts.utcoffset().total_seconds(), 0)

                nadac = con.execute(
                    "SELECT measure_type, nadac_per_unit_usd FROM fact_nadac_price"
                ).fetchone()
                self.assertEqual(nadac[0], "retail_pharmacy_acquisition_cost")
                self.assertAlmostEqual(nadac[1], 332.02296)

    def test_mid_run_failure_preserves_existing_snapshots_and_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw_cms"
            build_registry(db_path=db_path)

            ingest_cms_medicaid(
                db_path=db_path, raw_dir=raw_dir, getter=fake_getter, poster=fake_poster
            )
            before = sorted(p.name for p in raw_dir.iterdir())

            def failing_post(_url: str, _payload: dict[str, Any]) -> dict[str, Any]:
                raise OSError("Simulated Medicaid API outage")

            with self.assertRaises(OSError):
                ingest_cms_medicaid(
                    db_path=db_path, raw_dir=raw_dir, getter=fake_getter, poster=failing_post
                )
            self.assertEqual(sorted(p.name for p in raw_dir.iterdir()), before)
            with duckdb.connect(str(db_path)) as con:
                self.assertEqual(
                    con.execute("SELECT COUNT(*) FROM fact_public_spending").fetchone()[0], 3
                )

    def test_fully_suppressed_quarter_keeps_null_totals_and_multi_year_ingest_preserves_prior_years(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw_cms"
            build_registry(db_path=db_path)

            metastore = FAKE_METASTORE + [
                {"title": "State Drug Utilization Data 2024", "identifier": "sdud-2024-id"},
                {
                    "title": "NADAC (National Average Drug Acquisition Cost) 2025",
                    "identifier": "nadac-2025-id",
                },
            ]

            def multi_getter(url: str) -> Any:
                return metastore if url == MEDICAID_METASTORE_URL else fake_getter(url)

            def multi_poster(url: str, payload: dict[str, Any]) -> dict[str, Any]:
                cond = payload["conditions"][0]["value"]
                if "sdud-2024-id" in url and cond == "OZEMPIC%":
                    return {
                        "count": 1,
                        "results": [
                            {
                                "state": "WY",
                                "year": "2024",
                                "quarter": "4",
                                "suppression_used": "true",
                                "total_amount_reimbursed": "",
                                "number_of_prescriptions": "",
                                "units_reimbursed": "",
                            }
                        ],
                    }
                if "nadac-2025-id" in url and cond == "OZEMPIC%":
                    return {
                        "count": 1,
                        "results": [
                            {
                                "ndc": "00169418103",
                                "ndc_description": "OZEMPIC PEN",
                                "nadac_per_unit": "320.00",
                                "effective_date": "2025-01-01",
                                "pricing_unit": "ML",
                                "classification_for_rate_setting": "B",
                                "as_of_date": "2025-01-08",
                            }
                        ],
                    }
                return fake_poster(url, payload)

            # Ingest 2025 SDUD + 2026 NADAC first, then 2024 SDUD + 2025 NADAC
            ingest_cms_medicaid(
                db_path=db_path,
                raw_dir=raw_dir,
                sdud_year=2025,
                nadac_year=2026,
                getter=multi_getter,
                poster=multi_poster,
            )
            ingest_cms_medicaid(
                db_path=db_path,
                raw_dir=raw_dir,
                sdud_year=2024,
                nadac_year=2025,
                getter=multi_getter,
                poster=multi_poster,
            )
            with duckdb.connect(str(db_path)) as con:
                sdud_years = {
                    r[0][:4]
                    for r in con.execute(
                        "SELECT period_start FROM fact_public_spending WHERE program = 'medicaid_sdud'"
                    ).fetchall()
                }
                self.assertEqual(sdud_years, {"2024", "2025"})

                suppressed_row = con.execute(
                    """
                    SELECT total_amount_usd, total_claims, total_units, suppressed_row_count
                    FROM fact_public_spending
                    WHERE program = 'medicaid_sdud' AND period_start = '2024-10-01'
                    """
                ).fetchone()
                self.assertIsNone(suppressed_row[0])
                self.assertIsNone(suppressed_row[1])
                self.assertIsNone(suppressed_row[2])
                self.assertEqual(suppressed_row[3], 1)

                nadac_years = {
                    r[0][:4]
                    for r in con.execute("SELECT effective_date FROM fact_nadac_price").fetchall()
                }
                self.assertEqual(nadac_years, {"2025", "2026"})

    def test_sdud_selects_xx_or_state_per_ndc_independently(self) -> None:
        from allseer.connectors.cms_medicaid import aggregate_sdud_rows

        rows = aggregate_sdud_rows(
            [
                # NDC1 has usable XX total ($100) + state row ($100) -> use XX ($100)
                {"ndc": "NDC1", "utilization_type": "FFSU", "state": "XX", "year": "2025", "quarter": "1", "suppression_used": "false", "total_amount_reimbursed": "100.00", "number_of_prescriptions": "1", "units_reimbursed": "3"},
                {"ndc": "NDC1", "utilization_type": "FFSU", "state": "MI", "year": "2025", "quarter": "1", "suppression_used": "false", "total_amount_reimbursed": "100.00", "number_of_prescriptions": "1", "units_reimbursed": "3"},
                # NDC2 has suppressed XX row + usable state row ($50) -> fall back to state ($50)
                {"ndc": "NDC2", "utilization_type": "FFSU", "state": "XX", "year": "2025", "quarter": "1", "suppression_used": "true", "total_amount_reimbursed": "", "number_of_prescriptions": "", "units_reimbursed": ""},
                {"ndc": "NDC2", "utilization_type": "FFSU", "state": "MI", "year": "2025", "quarter": "1", "suppression_used": "false", "total_amount_reimbursed": "50.00", "number_of_prescriptions": "1", "units_reimbursed": "2"},
            ],
            product_id="prod_ozempic",
            molecule_id="mol_semaglutide",
            brand_name="Ozempic",
            source_url="https://data.medicaid.gov/test",
            raw_snapshot_ref="snap.json",
            fetched_at_utc="2026-12-03T00:00:00+00:00",
        )
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["total_amount_usd"], 150.0)
        self.assertEqual(rows[0]["total_claims"], 2)


if __name__ == "__main__":
    unittest.main()
