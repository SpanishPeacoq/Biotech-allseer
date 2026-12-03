# Biotech-allseer

Open-source US biotech competitive intelligence tool built on public databases and public company disclosures. Version 1 (`v1`) builds a source-linked US Drug & Indication Dossier for a GLP-1 seed set using local DuckDB + Parquet storage and hybrid direct-API + Firecrawl ingestion.

## Quick Start

```bash
# install dependencies
python3 -m venv .venv && .venv/bin/pip install -e .

# build the canonical GLP-1 seed registry in local DuckDB + Parquet
.venv/bin/python -m allseer.registry --export-dir data/warehouse/parquet

# ingest ClinicalTrials.gov v2 studies for the GLP-1 seed set
.venv/bin/python -m allseer.connectors.clinicaltrials

# ingest FDA Drugs@FDA approvals, labels, and Orange Book patents/exclusivities
.venv/bin/python -m allseer.connectors.fda

# ingest CMS Medicare Part D spending, Medicaid SDUD, and NADAC pricing
.venv/bin/python -m allseer.connectors.cms_medicaid

# ingest SEC EDGAR filings and XBRL company revenue (requires SEC_USER_AGENT env var)
.venv/bin/python -m allseer.connectors.sec_edgar

# scrape an unstructured public disclosure via Firecrawl (requires FIRECRAWL_API_KEY env var)
.venv/bin/python -m allseer.connectors.firecrawl https://example.com --category ir_earnings

# render / serve the local GLP-1 Drug & Indication Dossier and export CSV/Parquet
.venv/bin/python -m allseer.dashboard --export-dir data/warehouse/exports --output-html data/warehouse/dossier.html

# run tests
.venv/bin/python -m unittest discover -s tests -v
```

## Common Commands

| Task | Command |
| --- | --- |
| Install | `python3 -m venv .venv && .venv/bin/pip install -e .` |
| Build Registry | `.venv/bin/python -m allseer.registry --export-dir data/warehouse/parquet` |
| Ingest Trials | `.venv/bin/python -m allseer.connectors.clinicaltrials` |
| Ingest FDA | `.venv/bin/python -m allseer.connectors.fda` |
| Ingest CMS/Medicaid | `.venv/bin/python -m allseer.connectors.cms_medicaid` |
| Ingest SEC EDGAR | `.venv/bin/python -m allseer.connectors.sec_edgar` |
| Scrape Disclosure | `.venv/bin/python -m allseer.connectors.firecrawl <https-url>` |
| Dossier & Export | `.venv/bin/python -m allseer.dashboard --export-dir data/warehouse/exports --serve` |
| Test | `.venv/bin/python -m unittest discover -s tests -v` |
| Lint | `TODO` |
| Format | `TODO` |

## Project Structure

```text
.
├── README.md
├── AGENTS.md
├── CLAUDE.md
├── CONTRIBUTING.md
├── SECURITY.md
├── .env.example
├── .gitignore
├── scripts/
│   └── check_pr_scope.py
├── tests/
│   └── test_check_pr_scope.py
├── docs/
│   ├── product-requirements.md
│   ├── architecture.md
│   ├── operating-model.md
│   ├── lessons-learned.md
│   └── adr/
│       ├── 0001-record-project-baseline.md
│       ├── 0002-adopt-agent-operating-model.md
│       └── 0003-local-duckdb-and-hybrid-ingestion.md
└── .github/
    ├── pull_request_template.md
    ├── pr-scope.json
    └── workflows/
        └── pr-scope.yml
```

## Configuration

Copy `.env.example` to `.env` (gitignored) or export variables in your shell. Never commit real credentials:

- `SEC_USER_AGENT` — required by SEC EDGAR fair-access policy (e.g., `Biotech-allseer/0.1 (contact@example.com)`).
- `FIRECRAWL_BASE_URL` — defaults to local self-hosted Firecrawl (`http://127.0.0.1:3002`, `$0` cloud credits, no API key required).
- `FIRECRAWL_ALLOW_CLOUD` & `FIRECRAWL_API_KEY` — remote cloud Firecrawl calls are blocked by default to prevent accidental credit burn; set `FIRECRAWL_ALLOW_CLOUD=1` (or pass `--allow-cloud`) and provide `FIRECRAWL_API_KEY` only if you intentionally want to use the cloud API.

## Documentation

- `docs/product-requirements.md` is the authoritative statement of user needs, scope, and acceptance criteria.
- `docs/architecture.md` explains the current system shape.
- `docs/adr/` records important decisions and tradeoffs.
- `docs/operating-model.md` defines roles, handoffs, and approvals between the owner and agents.
- `docs/lessons-learned.md` lists rules this project learned the hard way.
- `AGENTS.md` tells coding agents how to work in this repo. It is the single source of truth for every agent.
- `CLAUDE.md` only imports `AGENTS.md`, so Claude follows the same rules.
- `CONTRIBUTING.md` describes how changes enter the repo safely.
- `SECURITY.md` captures security expectations.
- `scripts/check_pr_scope.py` enforces the review-size and scope contract.

## Pull Request Protection

After the first push, enable branch protection for `main` and make the
`pr-scope` GitHub Actions check required. Complete the rest of the setup
checklist in `docs/operating-model.md`. Customize the warning and hard limits
in `.github/pr-scope.json` when the project has evidence that different limits
are more appropriate.

## Status

Current status: early project scaffold.
