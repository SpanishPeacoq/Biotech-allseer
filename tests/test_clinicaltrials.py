from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

from allseer.connectors.clinicaltrials import (
    build_intervention_query,
    fetch_json,
    fetch_studies_for_query,
    ingest_clinical_trials,
    parse_study,
)
from allseer.registry import build_registry


def sample_study(
    nct_id: str,
    title: str = "Phase 3 Study",
    phases: list[str] | None = None,
    primary_completion: str = "2027-06-30",
) -> dict[str, Any]:
    return {
        "protocolSection": {
            "identificationModule": {
                "nctId": nct_id,
                "briefTitle": title,
                "officialTitle": f"Official {title}",
            },
            "statusModule": {
                "overallStatus": "RECRUITING",
                "startDateStruct": {"date": "2025-01-15", "type": "ACTUAL"},
                "primaryCompletionDateStruct": {
                    "date": primary_completion,
                    "type": "ESTIMATED",
                },
                "completionDateStruct": {"date": "2028-01-31", "type": "ESTIMATED"},
                "lastUpdatePostDateStruct": {"date": "2026-11-01", "type": "ACTUAL"},
            },
            "sponsorCollaboratorsModule": {
                "leadSponsor": {"name": "Eli Lilly and Company", "class": "INDUSTRY"}
            },
            "conditionsModule": {"conditions": ["Obesity", "Type 2 Diabetes"]},
            "designModule": {
                "studyType": "INTERVENTIONAL",
                "phases": phases if phases is not None else ["PHASE3"],
                "enrollmentInfo": {"count": 600, "type": "ESTIMATED"},
            },
            "outcomesModule": {
                "primaryOutcomes": [
                    {"measure": "Percent Change in Body Weight from Baseline"}
                ]
            },
        }
    }


class ClinicalTrialsConnectorTests(unittest.TestCase):
    def test_build_intervention_query_formats_aliases(self) -> None:
        self.assertEqual(build_intervention_query(["retatrutide"]), '"retatrutide"')
        self.assertEqual(
            build_intervention_query(["retatrutide", "LY3437943"]),
            '("retatrutide" OR "LY3437943")',
        )
        with self.assertRaises(ValueError):
            build_intervention_query(["", "   "])

    def test_fetch_json_rejects_non_https_url(self) -> None:
        with self.assertRaises(ValueError):
            fetch_json("http://clinicaltrials.gov/api/v2/studies")

    def test_parse_study_keeps_completion_dates_separate_from_readout_date(self) -> None:
        row = parse_study(
            sample_study("NCT09990001", primary_completion="2027-06-30"),
            raw_snapshot_ref="mol_retatrutide_raw.json",
            fetched_at_utc="2026-12-03T20:00:00+00:00",
        )
        assert row is not None
        self.assertEqual(row["nct_id"], "NCT09990001")
        self.assertEqual(row["primary_completion_date"], "2027-06-30")
        self.assertEqual(row["primary_completion_date_type"], "ESTIMATED")
        self.assertEqual(row["completion_date"], "2028-01-31")
        self.assertIsNone(row["announced_readout_date"])
        self.assertEqual(row["source_url"], "https://clinicaltrials.gov/study/NCT09990001")

    def test_pagination_follows_next_page_token_and_honors_max_pages(self) -> None:
        calls: list[str] = []

        def fake_fetch(url: str) -> dict[str, Any]:
            calls.append(url)
            if "pageToken=tok2" in url:
                return {"studies": [sample_study("NCT00000002")]}
            return {
                "studies": [sample_study("NCT00000001")],
                "nextPageToken": "tok2",
            }

        all_studies, urls, all_truncated = fetch_studies_for_query(
            '"retatrutide"', fetcher=fake_fetch
        )
        self.assertEqual(len(all_studies), 2)
        self.assertEqual(len(urls), 2)
        self.assertFalse(all_truncated)

        capped, capped_urls, capped_truncated = fetch_studies_for_query(
            '"retatrutide"', max_pages=1, fetcher=fake_fetch
        )
        self.assertEqual(len(capped), 1)
        self.assertEqual(len(capped_urls), 1)
        self.assertTrue(capped_truncated)

    def test_ingest_deduplicates_head_to_head_trials_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw"
            build_registry(db_path=db_path)

            shared = sample_study("NCT05550001", title="Semaglutide vs Tirzepatide")
            reta_only = sample_study("NCT05550002", title="Retatrutide Phase 3")

            def fake_fetch(url: str) -> dict[str, Any]:
                if "semaglutide" in url or "tirzepatide" in url:
                    return {"studies": [shared]}
                if "retatrutide" in url:
                    return {"studies": [reta_only]}
                return {"studies": []}

            first = ingest_clinical_trials(
                db_path=db_path, raw_dir=raw_dir, fetcher=fake_fetch
            )
            second = ingest_clinical_trials(
                db_path=db_path, raw_dir=raw_dir, fetcher=fake_fetch
            )
            self.assertEqual(first, second)
            self.assertEqual(first.molecules_queried, 8)
            self.assertEqual(first.trials_loaded, 2)
            # shared trial linked to both semaglutide and tirzepatide + 1 retatrutide link
            self.assertEqual(first.links_loaded, 3)

            snapshots = sorted(raw_dir.glob("mol_retatrutide_*.json"))
            self.assertEqual(len(snapshots), 2)
            snap_data = json.loads(snapshots[-1].read_text(encoding="utf-8"))
            self.assertEqual(snap_data["study_count"], 1)

            with duckdb.connect(str(db_path)) as con:
                trial_count = con.execute(
                    "SELECT COUNT(*) FROM fact_clinical_trial"
                ).fetchone()[0]
                link_count = con.execute(
                    "SELECT COUNT(*) FROM bridge_trial_molecule"
                ).fetchone()[0]
                self.assertEqual(trial_count, 2)
                self.assertEqual(link_count, 3)

                ts = con.execute(
                    "SELECT fetched_at_utc FROM fact_clinical_trial LIMIT 1"
                ).fetchone()[0]
                parsed_ts = datetime.fromisoformat(ts)
                self.assertIsNotNone(parsed_ts.tzinfo)
                self.assertEqual(parsed_ts.utcoffset().total_seconds(), 0)

            # Partial refresh of one molecule must not wipe other molecules' links
            partial = ingest_clinical_trials(
                db_path=db_path,
                raw_dir=raw_dir,
                molecule_id="mol_retatrutide",
                fetcher=lambda _url: {"studies": [reta_only]},
            )
            self.assertEqual(partial.molecules_queried, 1)
            with duckdb.connect(str(db_path)) as con:
                remaining_links = con.execute(
                    "SELECT COUNT(*) FROM bridge_trial_molecule"
                ).fetchone()[0]
                self.assertEqual(remaining_links, 3)

    def test_failed_mid_run_refresh_preserves_committed_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw"
            build_registry(db_path=db_path)

            orig = sample_study("NCT01110001", title="Original CagriSema Trial")
            ingest_clinical_trials(
                db_path=db_path,
                raw_dir=raw_dir,
                fetcher=lambda url: {"studies": [orig]} if "CagriSema" in url else {"studies": []},
            )
            with duckdb.connect(str(db_path)) as con:
                committed_ref = con.execute(
                    "SELECT raw_snapshot_ref FROM fact_clinical_trial WHERE nct_id = 'NCT01110001'"
                ).fetchone()[0]
            committed_text = (raw_dir / committed_ref).read_text(encoding="utf-8")

            def failing_fetch(url: str) -> dict[str, Any]:
                if "CagriSema" in url:
                    return {"studies": [sample_study("NCT09999999", title="Replacement")]}
                raise OSError("Simulated mid-run network failure")

            with self.assertRaises(OSError):
                ingest_clinical_trials(
                    db_path=db_path, raw_dir=raw_dir, fetcher=failing_fetch
                )

            # Committed snapshot file and DB row remain intact
            self.assertEqual(
                (raw_dir / committed_ref).read_text(encoding="utf-8"), committed_text
            )
            with duckdb.connect(str(db_path)) as con:
                ncts = {
                    row[0]
                    for row in con.execute("SELECT nct_id FROM fact_clinical_trial").fetchall()
                }
                self.assertEqual(ncts, {"NCT01110001"})

    def test_single_molecule_refresh_prunes_orphans_but_keeps_shared_trials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw"
            build_registry(db_path=db_path)

            shared = sample_study("NCT07770001", title="Shared Semaglutide+Tirzepatide")
            sema_only = sample_study("NCT07770002", title="Semaglutide Only")

            def initial_fetch(url: str) -> dict[str, Any]:
                if "semaglutide" in url:
                    return {"studies": [shared, sema_only]}
                if "tirzepatide" in url:
                    return {"studies": [shared]}
                return {"studies": []}

            ingest_clinical_trials(db_path=db_path, raw_dir=raw_dir, fetcher=initial_fetch)

            # Refresh only semaglutide with empty results:
            # - sema_only has no remaining links -> must be pruned from fact_clinical_trial
            # - shared is still linked to tirzepatide -> must be preserved (lookalike test)
            ingest_clinical_trials(
                db_path=db_path,
                raw_dir=raw_dir,
                molecule_id="mol_semaglutide",
                fetcher=lambda _url: {"studies": []},
            )
            with duckdb.connect(str(db_path)) as con:
                ncts = {
                    row[0]
                    for row in con.execute("SELECT nct_id FROM fact_clinical_trial").fetchall()
                }
                self.assertEqual(ncts, {"NCT07770001"})

    def test_truncated_refresh_is_non_destructive_while_complete_refresh_prunes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "allseer.duckdb"
            raw_dir = tmp_path / "raw"
            build_registry(db_path=db_path)

            def two_page_fetch(url: str) -> dict[str, Any]:
                if "retatrutide" not in url:
                    return {"studies": []}
                if "pageToken=p2" in url:
                    return {"studies": [sample_study("NCT08880002", title="Page 2 Trial")]}
                return {
                    "studies": [sample_study("NCT08880001", title="Page 1 Trial")],
                    "nextPageToken": "p2",
                }

            # Initial complete 2-page load
            ingest_clinical_trials(
                db_path=db_path,
                raw_dir=raw_dir,
                molecule_id="mol_retatrutide",
                fetcher=two_page_fetch,
            )

            # Truncated run (max_pages=1) must NOT wipe Page 2 Trial
            ingest_clinical_trials(
                db_path=db_path,
                raw_dir=raw_dir,
                molecule_id="mol_retatrutide",
                max_pages=1,
                fetcher=two_page_fetch,
            )
            with duckdb.connect(str(db_path)) as con:
                ncts = {
                    row[0]
                    for row in con.execute("SELECT nct_id FROM fact_clinical_trial").fetchall()
                }
                self.assertEqual(ncts, {"NCT08880001", "NCT08880002"})

            latest_snap = sorted(raw_dir.glob("mol_retatrutide_*.json"))[-1]
            self.assertTrue(json.loads(latest_snap.read_text(encoding="utf-8"))["truncated"])

            # Lookalike: complete run (no nextPageToken) that drops NCT08880002 MUST prune it
            ingest_clinical_trials(
                db_path=db_path,
                raw_dir=raw_dir,
                molecule_id="mol_retatrutide",
                max_pages=1,
                fetcher=lambda _url: {"studies": [sample_study("NCT08880001")]},
            )
            with duckdb.connect(str(db_path)) as con:
                ncts = {
                    row[0]
                    for row in con.execute("SELECT nct_id FROM fact_clinical_trial").fetchall()
                }
                self.assertEqual(ncts, {"NCT08880001"})

    def test_ingest_raises_clear_error_without_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with self.assertRaises(RuntimeError):
                ingest_clinical_trials(
                    db_path=tmp_path / "empty.duckdb",
                    raw_dir=tmp_path / "raw",
                    fetcher=lambda _url: {"studies": []},
                )


if __name__ == "__main__":
    unittest.main()
