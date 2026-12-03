# Product Requirements

This document is the authoritative statement of what `Biotech-allseer` should achieve for its users. Keep implementation design in `docs/architecture.md`, durable technical or product-shaping decisions in `docs/adr/`, and execution tasks in the issue tracker or project backlog.

## Document Control

- Status: Proposed (v1 Seed Scope)
- Product owner: SpanishPeacoq
- Last reviewed: 2026-12-03
- Applies to: v1 — US GLP-1 Drug & Indication Dossier

## Product Summary

`Biotech-allseer` is an open-source, public-data biotech competitive intelligence tool. Its goal is to test how close a transparent, reproducible pipeline built on US public databases and public company disclosures can come to commercial intelligence platforms (such as Evaluate Pharma) for drug dossiers, competitive landscapes, and commercial tracking.

Version 1 (`v1`) focuses on the **US market** and a **GLP-1 seed set** (marketed therapies and late-stage pipeline assets). It joins clinical trials, FDA approvals and exclusivity, US public-program spending and pricing, and SEC/investor-relations revenue disclosures into a unified Drug & Indication Dossier with full source provenance.

## Problem And Evidence

Commercial biopharma intelligence platforms are expensive and opaque, yet a large share of the underlying facts—clinical trials, FDA approvals, patent listings, Medicare/Medicaid utilization, retail acquisition prices, and public-company product sales—are published openly by US government agencies and public issuers.

The main barrier to using public data directly is fragmentation: each source uses different drug identifiers (generic names, brand names, NDCs, HCPCS codes, FDA application numbers, NCT IDs, and company revenue line items), different reporting periods, and a mix of structured APIs and unstructured web/PDF documents.

**Assumption requiring validation:** Combining structured US public datasets with targeted extraction from unstructured public disclosures (earnings releases, state preferred drug lists, oversight reports) can deliver an Evaluate-style asset dossier that is accurate enough for real competitive analysis on a focused therapeutic class.

## Users

- **Primary user (Biotech Strategy / CI Analyst & Project Owner):** Evaluates drug pipelines, launch trajectories, market access, and commercial performance in the US biopharma market. Needs auditable, source-linked numbers and clear separation between observed public facts and missing data.

## Desired Outcomes

- Produce a unified, source-linked US Drug & Indication Dossier for every asset in the GLP-1 seed set using only public data sources.
- Measure and document where public data closely matches commercial benchmarks and where material gaps remain (e.g., commercial net prices, confidential rebates, private-company sales, weekly all-payer scripts).
- Establish a repeatable ingestion and entity-resolution pattern that can expand to additional therapeutic areas and public sources in small, incremental slices.

## Scope

### In Scope (v1)

- US market focus (with global clinical trial records where registered on ClinicalTrials.gov).
- Seed therapeutic class: **GLP-1 / incretin therapies** (initial seed list covering marketed multi-brand molecules, generic/LOE examples, and active late-stage pipeline assets):
  - Marketed: semaglutide (Ozempic, Wegovy, Rybelsus), tirzepatide (Mounjaro, Zepbound), liraglutide (Victoza, Saxenda, plus generics), dulaglutide (Trulicity).
  - Late-stage pipeline: retatrutide, orforglipron, CagriSema, maridebart cafraglutide (MariTide).
- Structured public data ingestion: ClinicalTrials.gov v2 API, FDA Drugs@FDA / openFDA, FDA Orange Book and Purple Book, CMS Medicare Part D drug spending, Medicaid State Drug Utilization Data (SDUD), NADAC pricing, and SEC EDGAR filings.
- Targeted unstructured public web/PDF extraction via Firecrawl (company investor-relations earnings releases, selected state Medicaid Preferred Drug Lists, and public oversight/HTA reports).
- Local-first analytical storage (DuckDB + Parquet) and a lightweight local web dashboard plus CSV/Parquet exports.

### Non-Goals (v1)

- Buying or integrating proprietary/paid prescription, claims, or commercial payer datasets (e.g., IQVIA, Komodo, MMIT).
- Full national ingestion of all drugs before entity resolution is proven on the GLP-1 seed set.
- Unvalidated AI-generated "probability of success" percentages or black-box sales forecasts. (If predictive modeling is explored later, it must be a separate phase with historical snapshots and calibration.)
- Multi-user authentication, billing, or public cloud SaaS hosting in v1.
- Non-US commercial sales or HTA ingestion in v1 (EMA/NICE/G-BA/OpenPrescribing are deferred to later milestones).

## User Journeys

1. **Inspect a Drug Dossier:** The user selects a GLP-1 molecule or brand (e.g., semaglutide / Wegovy) in the local dashboard and views its canonical identity, active/completed trials, FDA approvals and Orange/Purple Book exclusivity, CMS Part D & Medicaid spending trends, NADAC price history, and reported SEC/IR product revenue—each with direct links to the source record.
2. **Compare the Indication Landscape:** The user views all seed GLP-1 assets side by side across T2D, obesity, and adjacent indications to compare development phase, approval dates, exclusivity windows, public-program utilization, and reported revenue.
3. **Refresh & Audit Data:** The user runs a local pipeline command to refresh one or more sources, inspect data-quality checks, and export clean tables to CSV/Parquet for deeper analysis.

## Functional Requirements

Use stable identifiers so requirements can be referenced from issues, tests, pull requests, and release notes.

| ID | Requirement | Acceptance criteria | Priority |
| --- | --- | --- | --- |
| `PRD-001` | Maintain a canonical drug, brand, and sponsor registry for the GLP-1 seed set that maps cross-source identifiers (INN/generic name, brand names, sponsor, NDA/BLA numbers, NDC prefixes/codes, ClinicalTrials.gov aliases, and SEC product revenue labels). | Running the registry build produces a normalized DuckDB table where all seed molecules, brands, and pipeline assets resolve cleanly without duplicate canonical IDs, verified by automated unit tests. | Must |
| `PRD-002` | Ingest clinical trial records for seed assets from ClinicalTrials.gov v2 API, storing NCT ID, phase, status, conditions, sponsor, enrollment, primary outcomes, and dates, while keeping trial completion dates distinct from announced readout dates. | Pipeline fetches and loads GLP-1 trials into DuckDB, links them to canonical asset IDs, and passes schema and date-separation tests. | Must |
| `PRD-003` | Ingest FDA regulatory approvals, labeled indications, and patent/exclusivity records from Drugs@FDA / openFDA, Orange Book, and Purple Book for seed assets. | Pipeline loads approval dates, NDA/BLA numbers, and patent/exclusivity expiration dates for marketed seed drugs and links them to canonical brand/molecule IDs, verified by tests. | Must |
| `PRD-004` | Ingest US public-program spending, utilization, and retail pricing benchmarks (CMS Medicare Part D spending, Medicaid SDUD, and NADAC) for seed assets, preserving program scope and reporting period. | Pipeline loads normalized time series per brand/NDC into DuckDB without mixing gross public spending and net revenue; unit tests verify aggregation and program labeling. | Must |
| `PRD-005` | Ingest reported product net revenue and key commercial disclosures from SEC EDGAR (10-K/10-Q and 20-F/6-K) and unstructured public disclosures (IR earnings releases, state PDLs, OIG/ICER reports) via Firecrawl. | Pipeline stores extracted revenue figures and disclosure snippets with source URL, filing/publish date, reporting period, currency, and geography; tests verify provenance fields are required. | Must |
| `PRD-006` | Provide a unified Drug & Indication Dossier view in a lightweight local web dashboard, plus CSV/Parquet export of normalized tables. | Launching the local dashboard renders a dossier page for each seed asset and a side-by-side GLP-1 comparison view, showing source links and explicit data-gap notes; export command outputs valid CSV/Parquet files. | Must |
| `PRD-007` | Support incremental addition of secondary US public sources (CMS Part D formularies, CMS Part B spending/ASP, VA FSS/National Formulary, state Medicaid PDLs, HHS OIG reports) into the same canonical schema. | Source connector interface and documentation allow adding a new source in an isolated PR without altering existing canonical IDs. | Should |

## Non-Functional Requirements

Document only requirements that materially constrain the product or implementation.

| ID | Requirement | Acceptance criteria | Priority |
| --- | --- | --- | --- |
| `PRD-NFR-001` | Every metric and extracted fact must preserve source provenance (source name, URL or file reference, fetch timestamp in UTC, and source reporting period) and keep incompatible measures separate (gross public spend vs. retail acquisition cost vs. manufacturer net revenue). | Schema and validation tests fail if provenance columns are null or if distinct financial measure types are combined without an explicit `measure_type` label. | Must |
| `PRD-NFR-002` | Secrets and API credentials (such as `FIRECRAWL_API_KEY` or `SEC_USER_AGENT`) must be read from environment variables outside the repository; missing required settings must fail safely with a clear error and never fall back to hardcoded defaults. | Automated tests verify missing-credential failure behavior, `.env` is gitignored, and `.env.example` documents required variables without real values. | Must |
| `PRD-NFR-003` | All pipelines must run locally on standard hardware with `$0` mandatory database hosting cost, store raw snapshots separately from normalized DuckDB/Parquet tables, and be idempotent on re-run. | Re-running an ingestion script produces identical normalized row counts without duplicating records, verified by tests. | Must |
| `PRD-NFR-004` | All timestamps must handle time zones explicitly (UTC for ingestion timestamps; explicit calendar/fiscal period labels for financial and CMS reporting windows). | Automated tests confirm UTC ISO-8601 ingestion timestamps and explicit period fields (`period_type`, `period_start`, `period_end`). | Must |

## Data And Integrations

- **Structured APIs & Bulk Downloads (Direct HTTP):**
  - ClinicalTrials.gov API v2 (with future path to AACT bulk snapshots)
  - openFDA / Drugs@FDA, FDA Orange Book, FDA Purple Book
  - CMS Medicare Part D drug spending, Medicaid SDUD, Medicaid NADAC
  - SEC EDGAR API (respecting SEC rate limits and custom `User-Agent` policy)
  - Future incremental slices: CMS Part D formulary files, CMS Part B spending/ASP, VA FSS / National Formulary, NPPES, Open Payments, PubMed
- **Unstructured Web & PDF Sources (Firecrawl):**
  - Public company investor-relations earnings releases and pipeline tables
  - State Medicaid Preferred Drug Lists (e.g., Michigan)
  - HHS OIG and ICER public reports
- **Ownership & Retention:** All ingested data is public-domain or publicly disclosed. No personal patient data (PHI) or private customer data is ingested or stored.

## Constraints And Assumptions

- **Constraint:** CMS and Medicaid spending datasets reflect gross public-program payments before confidential manufacturer rebates; they are utilization/spending proxies, not net manufacturer sales.
- **Constraint:** Foreign private issuers (e.g., Novo Nordisk) report in non-USD currencies (DKK) and file 20-F/6-K rather than 10-K/10-Q; currency and filing cadence must be tracked explicitly.
- **Assumption requiring validation:** The GLP-1 seed list (8 molecules / ~12 brands and pipeline assets) is large enough to expose the real entity-resolution challenges (multi-brand molecules, NDA vs. BLA, generic entry, US vs. foreign filings) while staying small enough to audit by hand.

## Decisions And Open Questions

- **Confirmed:** v1 targets a US GLP-1 Drug & Indication Dossier on a focused seed set (`docs/adr/0003-local-duckdb-and-hybrid-ingestion.md`).
- **Confirmed:** Local-first storage uses DuckDB + Parquet; ingestion combines direct APIs/bulk downloads with Firecrawl for unstructured web/PDF sources (`docs/adr/0003-local-duckdb-and-hybrid-ingestion.md`).
- **Open question:** Which lightweight local dashboard framework to adopt in `PRD-006` (e.g., Streamlit vs. FastAPI + static HTML/JS) — decide when starting the `PRD-006` slice.
- **Open question:** Whether to add any additional GLP-1 pipeline assets (e.g., survodutide, danuglipron/discontinued analogues) to the seed list once `PRD-001` is reviewed.

## Traceability

Link each implementation slice to the requirement it satisfies:

| Requirement | Issue or proposal | Pull request | Verification |
| --- | --- | --- | --- |
| `PRD-001` | ADR 0003 / Slice 1 | PR #2 | `tests/test_registry.py` + `allseer.registry` CLI |
| `PRD-002` | ADR 0003 / Slice 2 | PR #3 | `tests/test_clinicaltrials.py` + live ClinicalTrials.gov v2 run |
| `PRD-003` | ADR 0003 / Slice 3 | PR #4 | `tests/test_fda.py` + live openFDA / Orange Book run |
| `PRD-004` | ADR 0003 / Slice 4 | In progress | `tests/test_cms_medicaid.py` + live CMS/Medicaid run |
| `PRD-005` | TODO | TODO | TODO |
| `PRD-006` | TODO | TODO | TODO |
| `PRD-007` | TODO | TODO | TODO |

## Change Control

Change accepted requirements through a reviewed pull request. Explain the user-facing reason, update affected acceptance criteria and non-goals, link any required ADR, and record delivered behavior in `CHANGELOG.md` when the project uses one.
