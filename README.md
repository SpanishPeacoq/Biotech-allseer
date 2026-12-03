# Biotech-allseer

Open-source US biotech competitive intelligence tool built on public databases and public company disclosures. Version 1 (`v1`) builds a source-linked US Drug & Indication Dossier for a GLP-1 seed set using local DuckDB + Parquet storage and hybrid direct-API + Firecrawl ingestion.

## Quick Start

```bash
# install dependencies
# TODO

# run locally
# TODO

# run tests
python3 tests/test_check_pr_scope.py
```

## Common Commands

| Task | Command |
| --- | --- |
| Install | `TODO` |
| Run | `TODO` |
| Test | `python3 tests/test_check_pr_scope.py` |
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

Document required environment variables here. If the project needs local
configuration, add a safe `.env.example`; never commit real credentials.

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
