# 0003 Adopt Local DuckDB Storage And Hybrid Ingestion

Status: Accepted

Date: 2026-12-03

Extends: `0001-record-project-baseline.md`

## Context

`Biotech-allseer` needs to join large tabular US public datasets (ClinicalTrials.gov, FDA Orange/Purple Book, CMS Part D spending, Medicaid SDUD, NADAC, SEC EDGAR) with unstructured public disclosures (investor-relations earnings releases, state Medicaid preferred drug lists, and HHS OIG / ICER reports).

Hosted cloud databases (such as Supabase or managed Postgres) add account, schema-migration, and free-tier storage overhead before the core product thesis—how far public data can go toward an Evaluate-style dossier—is proven. At the same time, scraping structured government APIs through a browser crawler is brittle and unnecessary, whereas parsing messy IR pages and state PDFs by hand is slow.

## Decision

1. **Local-first analytical storage with DuckDB + Parquet:** Store raw source snapshots in a local gitignored `data/raw/` directory and normalized analytical tables in a single local DuckDB database (`data/warehouse/allseer.duckdb`) with Parquet/CSV export support.
2. **Hybrid ingestion strategy:**
   - Use **direct HTTP APIs and bulk downloads** for structured public sources (ClinicalTrials.gov v2, openFDA / Drugs@FDA, Orange Book, Purple Book, CMS Data API / CSVs, Medicaid SDUD, NADAC, SEC EDGAR).
   - Use **Firecrawl** for unstructured web and PDF disclosures (company investor-relations pages, earnings releases, state Medicaid PDLs, HHS OIG and ICER reports), with `FIRECRAWL_API_KEY` supplied via environment variables outside the repo.
3. **Focused seed-set proving ground:** Build and validate entity resolution and the unified dossier on a focused **US GLP-1 seed set** before ingesting full national bulk datasets.

## Consequences

- **Zero mandatory hosting cost and minimal setup:** Contributors can run the full pipeline locally in Python with no database server or cloud credentials required for structured sources.
- **Fast analytical joins:** DuckDB handles multi-million-row CMS and Medicaid tables directly on disk and exports cleanly to Parquet/CSV.
- **Clean upgrade path:** Because DuckDB reads and writes standard SQL and Parquet, migrating later to cloud object storage (S3/R2), MotherDuck, or hosted Postgres does not require redesigning the data model.
- **Tradeoff:** Data lives locally until a cloud sync or hosted layer is explicitly added in a later ADR; Firecrawl usage requires an API key and careful rate/cost discipline.
