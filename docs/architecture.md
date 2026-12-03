# Architecture

This document describes the current system shape for `Biotech-allseer`. Keep it factual and short enough that future contributors will actually read it.

## Purpose

`Biotech-allseer` builds a transparent, reproducible US biotech competitive intelligence dossier from public databases and public company disclosures, starting with a GLP-1 seed set.

## Current System

The system is a local-first Python data pipeline backed by **DuckDB** and **Parquet**, paired with a lightweight local web dashboard. Raw public snapshots are kept separate from normalized analytical tables so every figure in a dossier can be traced back to its source and rebuilt cleanly.

> Note: As of the initial PRD & architecture slice, only the repository scaffold and PR scope checker exist in code. The components below define the planned v1 shape to be built in incremental slices (`PRD-001` through `PRD-006`).

## Components

| Component | Responsibility | Notes |
| --- | --- | --- |
| `src/allseer/seed/` | Versioned canonical registry of GLP-1 seed molecules, brands, sponsors, and cross-source aliases (`PRD-001`) | Packaged resource checked into git; human-auditable JSON |
| `data/raw/` | Unmodified downloaded API JSON, bulk CSV/ZIP files, and Firecrawl Markdown/JSON snapshots | Gitignored local lake; timestamped for provenance |
| `data/warehouse/` | Local DuckDB database (`allseer.duckdb`) and exported Parquet tables | Gitignored; rebuilt idempotently from `src/allseer/seed/` + `data/raw/` |
| `src/allseer/connectors/` | Source-specific fetchers: direct HTTP clients for structured APIs/bulk files, plus a Firecrawl client for unstructured web/PDF pages | One connector module per source |
| `src/allseer/normalize/` | Entity resolution, schema validation, unit/currency/period normalization, and DuckDB loading | Enforces `PRD-NFR-001` provenance and measure separation |
| `src/allseer/dashboard/` | Lightweight local web UI and CSV/Parquet export commands (`PRD-006`) | Reads directly from DuckDB / Parquet |
| `scripts/check_pr_scope.py` | Enforces PR scope contract and `PRD-*` traceability | Runs locally and in GitHub Actions |

## Data Flow

```text
Structured US Public APIs / Bulk Files          Unstructured Web / PDF Disclosures
(ClinicalTrials.gov, openFDA, Orange/           (IR earnings releases, state PDLs,
 Purple Book, CMS, Medicaid, NADAC, SEC)         HHS OIG, ICER via Firecrawl)
                  \                                       /
                   v                                     v
                data/raw/  (raw snapshots + fetch metadata in UTC)
                                      |
                                      v
      src/allseer/normalize/ + src/allseer/seed/ (canonical entity resolution)
                                      |
                                      v
           data/warehouse/allseer.duckdb  +  Parquet / CSV exports
                                      |
                                      v
           Local Web Dashboard (Drug Dossier & Indication Landscape)
```

## Boundaries

- **External services:**
  - Public government APIs/downloads (ClinicalTrials.gov v2, openFDA, FDA Orange/Purple Book, CMS Data API, Medicaid SDUD/NADAC, SEC EDGAR).
  - Firecrawl API for unstructured public web/PDF extraction (`FIRECRAWL_API_KEY` from environment).
- **Databases:** Local DuckDB file (`data/warehouse/allseer.duckdb`) plus Parquet files. No external database server required in v1.
- **File system:** Local `data/raw/` and `data/warehouse/` directories (excluded from git via `.gitignore`).
- **Network calls:** Outbound HTTPS only, encapsulated inside `src/allseer/connectors/`. Must respect public API rate limits (including SEC EDGAR custom `User-Agent` header).
- **User input:** Local CLI arguments and dashboard filter controls; validated at boundaries.

## Runtime And Deployment

- **Local runtime:** Python 3.12+ virtual environment running ingestion commands and the local dashboard on the user's machine.
- **Deployment:** None in v1 (local-first tool). Because analytical tables are stored in standard DuckDB/Parquet, future migration to cloud object storage (S3/R2), MotherDuck, or hosted Postgres remains straightforward.

## Operations

`Biotech-allseer` is a local-only tool in v1 and does not deploy to production yet. Fill in staging/production details before any hosted deployment.

- **Environments:** Local only (staging and production do not exist in v1).
- **Deploy:** N/A in v1; releases are tagged commits on `main`.
- **Rollback:** `git revert` on `main` and rebuild local DuckDB from `data/raw/` snapshots.
- **Health signals:** Automated unit/integration tests pass; seed dossier renders with non-empty provenance across active connectors.
- **Alerts:** None in v1.
- **Logs and evidence:** Local stdout/logs only; never log API keys or private data.

## Important Decisions

Record durable decisions in `docs/adr/`. Link the most relevant ADRs here.

- `docs/adr/0001-record-project-baseline.md`
- `docs/adr/0002-adopt-agent-operating-model.md`
- `docs/adr/0003-local-duckdb-and-hybrid-ingestion.md`

## Known Risks

- **Entity resolution drift:** The same drug appears under different names, salt forms, dosage forms, and codes across ClinicalTrials.gov, FDA, CMS, Medicaid, and SEC filings. Mitigated by starting with a small, human-auditable GLP-1 seed registry (`PRD-001`).
- **Measure conflation:** CMS Part D and Medicaid spending are gross public payments before confidential rebates, whereas SEC filings report net manufacturer revenue (often global or regional, and sometimes in non-USD currencies). Mitigated by strict `measure_type`, `geography`, and `currency` columns (`PRD-NFR-001`).
- **Source schema or URL changes:** Government bulk downloads and IR pages occasionally change layout or URLs. Mitigated by saving raw snapshots and isolating one connector per source.

## Update Rule

Update this file when the system shape, major boundaries, or deployment model changes.
