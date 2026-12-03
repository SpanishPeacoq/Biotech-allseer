"""Unified GLP-1 Drug & Indication Dossier dashboard and CSV/Parquet exporter (PRD-006)."""

from __future__ import annotations

import argparse
import html
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import duckdb

from allseer.registry import default_db_path

EXPORTABLE_TABLES = (
    "dim_molecule",
    "dim_product",
    "dim_alias",
    "fact_clinical_trial",
    "bridge_trial_molecule",
    "fact_fda_approval",
    "fact_fda_exclusivity",
    "fact_public_spending",
    "fact_nadac_price",
    "fact_sec_filing",
    "fact_company_revenue",
    "fact_disclosure_document",
    "bridge_disclosure_asset",
)


def _safe_https_url(url: str | None) -> str:
    if not url:
        return ""
    cleaned = str(url).strip()
    return cleaned if cleaned.startswith("https://") else ""


def _fmt_usd(val: float | None) -> str:
    if val is None:
        return "—"
    if abs(val) >= 1e9:
        return f"${val / 1e9:,.2f}B"
    if abs(val) >= 1e6:
        return f"${val / 1e6:,.1f}M"
    return f"${val:,.2f}"


def _fmt_int(val: int | None) -> str:
    return "—" if val is None else f"{val:,}"


def _query_dicts(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None = None) -> list[dict[str, Any]]:
    cur = con.execute(sql, params or [])
    cols = [desc[0] for desc in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def load_dossier_data(db_path: Path | None = None) -> dict[str, Any]:
    """Load unified landscape and per-molecule dossier records from local DuckDB."""
    resolved_db = db_path if db_path is not None else default_db_path()
    with duckdb.connect(str(resolved_db), read_only=True) as con:
        tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        if "dim_molecule" not in tables or "dim_product" not in tables:
            raise RuntimeError(
                "Canonical registry tables not found; run 'allseer.registry' first."
            )

        molecules = _query_dicts(
            con, "SELECT * FROM dim_molecule ORDER BY marketing_status, inn_name"
        )
        products = _query_dicts(
            con, "SELECT * FROM dim_product ORDER BY molecule_id, brand_name"
        )

        trials_by_mol: dict[str, list[dict[str, Any]]] = {}
        if {"fact_clinical_trial", "bridge_trial_molecule"} <= tables:
            rows = _query_dicts(
                con,
                """
                SELECT b.molecule_id, t.nct_id, t.brief_title, t.phases, t.overall_status,
                       t.lead_sponsor, t.conditions, t.enrollment_count,
                       t.primary_completion_date, t.primary_completion_date_type,
                       t.announced_readout_date, t.source_url
                FROM bridge_trial_molecule b
                JOIN fact_clinical_trial t ON b.nct_id = t.nct_id
                ORDER BY t.phases DESC NULLS LAST, t.primary_completion_date DESC NULLS LAST
                """,
            )
            for r in rows:
                trials_by_mol.setdefault(r["molecule_id"], []).append(r)

        approvals_by_mol: dict[str, list[dict[str, Any]]] = {}
        if "fact_fda_approval" in tables:
            for r in _query_dicts(
                con, "SELECT * FROM fact_fda_approval ORDER BY orig_approval_date"
            ):
                approvals_by_mol.setdefault(r["molecule_id"], []).append(r)

        excl_by_mol: dict[str, list[dict[str, Any]]] = {}
        if "fact_fda_exclusivity" in tables:
            for r in _query_dicts(
                con,
                """
                SELECT molecule_id, fda_application_no, record_type, code_or_patent_no,
                       expiration_date, detail, source_url
                FROM fact_fda_exclusivity
                ORDER BY record_type, expiration_date DESC NULLS LAST
                """,
            ):
                excl_by_mol.setdefault(r["molecule_id"], []).append(r)

        spending_by_mol: dict[str, list[dict[str, Any]]] = {}
        if "fact_public_spending" in tables:
            for r in _query_dicts(
                con,
                """
                SELECT molecule_id, brand_name, program, measure_type, period_type,
                       period_start, period_end, total_amount_usd, total_claims,
                       total_beneficiaries, suppressed_row_count, source_url
                FROM fact_public_spending
                ORDER BY program, period_start DESC, brand_name
                """,
            ):
                spending_by_mol.setdefault(r["molecule_id"], []).append(r)

        nadac_by_mol: dict[str, list[dict[str, Any]]] = {}
        if "fact_nadac_price" in tables:
            for r in _query_dicts(
                con,
                """
                SELECT molecule_id, brand_name, ndc, ndc_description, measure_type,
                       nadac_per_unit_usd, pricing_unit, effective_date, source_url
                FROM fact_nadac_price
                QUALIFY ROW_NUMBER() OVER (PARTITION BY ndc ORDER BY effective_date DESC) = 1
                ORDER BY brand_name, ndc
                """,
            ):
                nadac_by_mol.setdefault(r["molecule_id"], []).append(r)

        filings_by_cik: dict[str, list[dict[str, Any]]] = {}
        if "fact_sec_filing" in tables:
            for r in _query_dicts(
                con, "SELECT * FROM fact_sec_filing ORDER BY filing_date DESC"
            ):
                filings_by_cik.setdefault(r["sponsor_sec_cik"], []).append(r)

        rev_by_cik: dict[str, list[dict[str, Any]]] = {}
        if "fact_company_revenue" in tables:
            for r in _query_dicts(
                con,
                """
                SELECT * FROM fact_company_revenue
                WHERE period_type = 'fiscal_year'
                ORDER BY period_end DESC
                """,
            ):
                rev_by_cik.setdefault(r["sponsor_sec_cik"], []).append(r)

        disclosures_by_mol: dict[str, list[dict[str, Any]]] = {}
        if {"fact_disclosure_document", "bridge_disclosure_asset"} <= tables:
            for r in _query_dicts(
                con,
                """
                SELECT b.molecule_id, d.doc_id, d.source_category, d.source_url,
                       d.title, d.publish_date, d.markdown_excerpt, d.fetched_at_utc
                FROM bridge_disclosure_asset b
                JOIN fact_disclosure_document d ON b.doc_id = d.doc_id
                ORDER BY d.fetched_at_utc DESC
                """,
            ):
                key = r.get("molecule_id") or "_general"
                disclosures_by_mol.setdefault(key, []).append(r)

    products_by_mol: dict[str, list[dict[str, Any]]] = {}
    for p in products:
        products_by_mol.setdefault(p["molecule_id"], []).append(p)

    dossiers: list[dict[str, Any]] = []
    for mol in molecules:
        mid = mol["molecule_id"]
        cik = str(mol["sponsor_sec_cik"]).zfill(10)
        mol_trials = trials_by_mol.get(mid, [])
        mol_approvals = approvals_by_mol.get(mid, [])
        mol_excl = excl_by_mol.get(mid, [])
        mol_spend = spending_by_mol.get(mid, [])
        mol_nadac = nadac_by_mol.get(mid, [])
        part_d_rows = [s for s in mol_spend if s["program"] == "medicare_part_d"]
        latest_part_d_year = max((s["period_start"] for s in part_d_rows), default=None)
        latest_part_d_total = (
            sum(
                s["total_amount_usd"] or 0.0
                for s in part_d_rows
                if s["period_start"] == latest_part_d_year
            )
            if latest_part_d_year
            else None
        )
        sdud_rows = [s for s in mol_spend if s["program"] == "medicaid_sdud"]
        sdud_total = sum(s["total_amount_usd"] or 0.0 for s in sdud_rows) if sdud_rows else None

        distinct_patents = {
            e["code_or_patent_no"]
            for e in mol_excl
            if e["record_type"] == "orange_book_patent"
        }
        distinct_generics = {
            e["code_or_patent_no"]
            for e in mol_excl
            if e["record_type"] == "orange_book_generic_anda"
        }

        dossiers.append(
            {
                "molecule": mol,
                "products": products_by_mol.get(mid, []),
                "trials": mol_trials,
                "phase3_count": sum(1 for t in mol_trials if "PHASE3" in (t.get("phases") or "")),
                "approvals": mol_approvals,
                "exclusivities": mol_excl,
                "patent_count": len(distinct_patents),
                "generic_anda_count": len(distinct_generics),
                "spending": mol_spend,
                "latest_part_d_year": latest_part_d_year[:4] if latest_part_d_year else None,
                "latest_part_d_total_usd": latest_part_d_total,
                "medicaid_sdud_total_usd": sdud_total,
                "nadac": mol_nadac,
                "sec_filings": filings_by_cik.get(cik, [])[:6],
                "sec_revenues": rev_by_cik.get(cik, [])[:4],
                "disclosures": disclosures_by_mol.get(mid, []),
            }
        )

    return {
        "available_tables": sorted(tables),
        "dossiers": dossiers,
    }


def export_warehouse_tables(
    export_dir: Path,
    *,
    db_path: Path | None = None,
) -> dict[str, int]:
    """Export all populated canonical warehouse tables to CSV and Parquet."""
    resolved_db = db_path if db_path is not None else default_db_path()
    csv_dir = export_dir / "csv"
    pq_dir = export_dir / "parquet"
    csv_dir.mkdir(parents=True, exist_ok=True)
    pq_dir.mkdir(parents=True, exist_ok=True)

    exported: dict[str, int] = {}
    with duckdb.connect(str(resolved_db), read_only=True) as con:
        existing = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
        for table in EXPORTABLE_TABLES:
            if table not in existing:
                continue
            count = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            con.execute(
                f"COPY {table} TO ? (HEADER, DELIMITER ',')",
                [(csv_dir / f"{table}.csv").as_posix()],
            )
            con.execute(
                f"COPY {table} TO ? (FORMAT PARQUET)",
                [(pq_dir / f"{table}.parquet").as_posix()],
            )
            exported[table] = int(count)
    return exported


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def render_dossier_html(data: dict[str, Any]) -> str:
    """Render a self-contained interactive US GLP-1 Drug & Indication Dossier HTML page."""
    dossiers = data["dossiers"]
    total_trials = sum(len(d["trials"]) for d in dossiers)
    total_approvals = sum(len(d["approvals"]) for d in dossiers)
    total_patents = sum(d["patent_count"] for d in dossiers)

    landscape_rows = []
    for d in dossiers:
        m = d["molecule"]
        brands = ", ".join(p["brand_name"] for p in d["products"])
        part_d_label = (
            f"{_fmt_usd(d['latest_part_d_total_usd'])} ({d['latest_part_d_year']})"
            if d["latest_part_d_total_usd"] is not None
            else "—"
        )
        landscape_rows.append(
            f"<tr onclick=\"showTab('{_esc(m['molecule_id'])}')\" style='cursor:pointer'>"
            f"<td><strong>{_esc(m['inn_name'])}</strong><div class='sub'>{_esc(brands)}</div></td>"
            f"<td>{_esc(m['sponsor'])} ({_esc(m['sponsor_ticker'])})</td>"
            f"<td><span class='badge {_esc(m['marketing_status'])}'>{_esc(m['marketing_status'])}</span></td>"
            f"<td>{_esc(m['regulatory_pathway'])}</td>"
            f"<td class='num'>{len(d['trials'])} ({d['phase3_count']} P3)</td>"
            f"<td class='num'>{len(d['approvals'])}</td>"
            f"<td class='num'>{d['patent_count']} / {d['generic_anda_count']}</td>"
            f"<td class='num'>{_esc(part_d_label)}</td>"
            f"<td class='num'>{_esc(_fmt_usd(d['medicaid_sdud_total_usd']))}</td>"
            "</tr>"
        )

    nav_buttons = ["<button class='tab active' data-tab='landscape' onclick=\"showTab('landscape')\">GLP-1 Landscape</button>"]
    detail_sections = []
    for d in dossiers:
        m = d["molecule"]
        mid = _esc(m["molecule_id"])
        nav_buttons.append(
            f"<button class='tab' data-tab='{mid}' onclick=\"showTab('{mid}')\">{_esc(m['inn_name'])}</button>"
        )

        # Approvals
        appr_rows = "".join(
            f"<tr><td>{_esc(a['brand_name'])}</td><td>{_esc(a['fda_application_no'])}</td>"
            f"<td>{_esc(a['orig_approval_date'] or '—')}</td><td class='num'>{_esc(a['supplement_count'])}</td>"
            f"<td>{_esc((a['labeled_indications_excerpt'] or '—')[:160])}</td>"
            f"<td><a href='{_esc(_safe_https_url(a['source_url']))}' target='_blank' rel='noopener'>openFDA</a></td></tr>"
            for a in d["approvals"]
        ) or "<tr><td colspan='6' class='muted'>No FDA approval records (investigational or not yet ingested).</td></tr>"

        # Patents, Exclusivities & Generic ANDAs (top 20)
        excl_rows = "".join(
            f"<tr><td>{_esc(e['fda_application_no'])}</td><td><span class='badge'>{_esc(e['record_type'])}</span></td>"
            f"<td>{_esc(e['code_or_patent_no'])}</td><td>{_esc(e['expiration_date'] or '—')}</td>"
            f"<td>{_esc(e['detail'] or '—')}</td>"
            f"<td><a href='{_esc(_safe_https_url(e['source_url']))}' target='_blank' rel='noopener'>FDA Source</a></td></tr>"
            for e in d["exclusivities"][:20]
        ) or "<tr><td colspan='6' class='muted'>No Orange Book / Purple Book patent or exclusivity records loaded.</td></tr>"

        # Trials (top 12)
        trial_rows = "".join(
            f"<tr><td><a href='{_esc(_safe_https_url(t['source_url']))}' target='_blank' rel='noopener'>{_esc(t['nct_id'])}</a></td>"
            f"<td>{_esc(t['phases'] or '—')}</td><td>{_esc(t['overall_status'] or '—')}</td>"
            f"<td>{_esc((t['brief_title'] or '')[:90])}</td>"
            f"<td>{_esc(t['primary_completion_date'] or '—')} ({_esc(t['primary_completion_date_type'] or '—')})</td>"
            f"<td>{_esc(t['announced_readout_date'] or 'Not announced (separate from registry date)')}</td></tr>"
            for t in d["trials"][:12]
        ) or "<tr><td colspan='6' class='muted'>No ClinicalTrials.gov records ingested yet.</td></tr>"

        # Public spending (Part D + Medicaid SDUD)
        spend_rows = "".join(
            f"<tr><td>{_esc(s['brand_name'])}</td><td>{_esc(s['program'])}</td>"
            f"<td><span class='badge'>{_esc(s['measure_type'])}</span></td>"
            f"<td>{_esc(s['period_start'])} to {_esc(s['period_end'])}</td>"
            f"<td class='num'>{_esc(_fmt_usd(s['total_amount_usd']))}</td>"
            f"<td class='num'>{_esc(_fmt_int(s['total_claims']))}</td>"
            f"<td><a href='{_esc(_safe_https_url(s['source_url']))}' target='_blank' rel='noopener'>Source</a></td></tr>"
            for s in d["spending"][:12]
        ) or "<tr><td colspan='7' class='muted'>No CMS Part D / Medicaid SDUD records loaded.</td></tr>"

        # SEC Filings & Company Revenue
        sec_rows = "".join(
            f"<tr><td>{_esc(f['form_type'])}</td><td>{_esc(f['filing_date'])}</td>"
            f"<td>{_esc(f['report_date'] or '—')}</td><td>{_esc(f['reporting_currency'])}</td>"
            f"<td><a href='{_esc(_safe_https_url(f['filing_url']))}' target='_blank' rel='noopener'>SEC EDGAR</a></td></tr>"
            for f in d["sec_filings"]
        ) or "<tr><td colspan='5' class='muted'>No SEC EDGAR filings loaded yet (run sec_edgar with SEC_USER_AGENT).</td></tr>"

        detail_sections.append(
            f"""
            <section id='tab-{mid}' class='panel' style='display:none'>
              <div class='header-row'>
                <div>
                  <h2>{_esc(m['inn_name'])} <span class='badge {_esc(m['marketing_status'])}'>{_esc(m['marketing_status'])}</span></h2>
                  <p class='sub'>{_esc(m['mechanism_class'])} · Sponsor: <strong>{_esc(m['sponsor'])}</strong> ({_esc(m['sponsor_ticker'])}, {_esc(m['sec_filing_type'])}, {_esc(m['reporting_currency'])}) · Pathway: {_esc(m['regulatory_pathway'])}</p>
                </div>
              </div>
              <h3>FDA Approvals & Labels</h3>
              <table><thead><tr><th>Brand</th><th>App #</th><th>Orig Approval</th><th>Supplements</th><th>Label Excerpt</th><th>Source</th></tr></thead><tbody>{appr_rows}</tbody></table>
              <h3>FDA Patents, Exclusivities & Generic ANDAs ({d['patent_count']} distinct patents, {d['generic_anda_count']} generic ANDAs)</h3>
              <table><thead><tr><th>App #</th><th>Type</th><th>Patent / Code / ANDA</th><th>Expiration / Approval Date</th><th>Use Code / Applicant</th><th>Source</th></tr></thead><tbody>{excl_rows}</tbody></table>
              <h3>Clinical Pipeline (ClinicalTrials.gov — Top 12 of {len(d['trials'])})</h3>
              <table><thead><tr><th>NCT ID</th><th>Phase</th><th>Status</th><th>Title</th><th>Registry Primary Completion</th><th>Announced Readout</th></tr></thead><tbody>{trial_rows}</tbody></table>
              <h3>US Public Spending (Gross — Not Manufacturer Net Revenue)</h3>
              <table><thead><tr><th>Brand</th><th>Program</th><th>Measure Type</th><th>Period</th><th>Gross Spend</th><th>Claims/Rx</th><th>Source</th></tr></thead><tbody>{spend_rows}</tbody></table>
              <h3>Sponsor SEC Filings ({_esc(m['sponsor'])})</h3>
              <table><thead><tr><th>Form</th><th>Filed</th><th>Report Date</th><th>Currency</th><th>Source</th></tr></thead><tbody>{sec_rows}</tbody></table>
            </section>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Biotech-allseer — US GLP-1 Drug &amp; Indication Dossier</title>
  <style>
    :root {{ --bg:#0f172a; --card:#1e293b; --line:#334155; --text:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; }}
    body {{ margin:0; font-family:system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); line-height:1.45; }}
    header {{ padding:20px 28px; border-bottom:1px solid var(--line); display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; }}
    h1 {{ margin:0; font-size:20px; }} h2 {{ margin:0 0 4px; font-size:18px; }} h3 {{ margin:20px 0 8px; font-size:14px; color:var(--accent); text-transform:uppercase; letter-spacing:.04em; }}
    .sub {{ color:var(--muted); font-size:12px; margin:2px 0; }}
    .kpis {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:12px; padding:16px 28px; }}
    .kpi {{ background:var(--card); border:1px solid var(--line); border-radius:8px; padding:12px 14px; }}
    .kpi .v {{ font-size:22px; font-weight:700; }} .kpi .l {{ font-size:11px; color:var(--muted); text-transform:uppercase; }}
    nav {{ display:flex; gap:8px; padding:0 28px 12px; flex-wrap:wrap; border-bottom:1px solid var(--line); }}
    .tab {{ background:var(--card); color:var(--text); border:1px solid var(--line); border-radius:6px; padding:6px 12px; cursor:pointer; font-size:13px; }}
    .tab.active {{ background:var(--accent); color:#0f172a; font-weight:600; border-color:var(--accent); }}
    main {{ padding:20px 28px 40px; }}
    table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:8px; overflow:hidden; font-size:13px; }}
    th, td {{ padding:9px 10px; border-bottom:1px solid var(--line); text-align:left; vertical-align:top; }}
    th {{ background:#162032; color:var(--muted); font-size:11px; text-transform:uppercase; }}
    tr:hover td {{ background:rgba(56,189,248,.06); }}
    .num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
    .badge {{ display:inline-block; padding:2px 7px; border-radius:999px; font-size:11px; background:#334155; color:#e2e8f0; }}
    .badge.marketed {{ background:#065f46; color:#d1fae5; }}
    .badge.marketed_with_generics {{ background:#92400e; color:#fef3c7; }}
    .badge.investigational {{ background:#1e40af; color:#dbeafe; }}
    .callout {{ margin-top:18px; padding:12px 16px; background:#162032; border-left:3px solid var(--accent); border-radius:4px; font-size:12px; color:var(--muted); }}
    .muted {{ color:var(--muted); }} a {{ color:var(--accent); text-decoration:none; }} a:hover {{ text-decoration:underline; }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Biotech-allseer · US GLP-1 Drug &amp; Indication Dossier</h1>
      <div class="sub">100% Public-Data Prototype · DuckDB Warehouse · Loaded tables: {_esc(", ".join(data["available_tables"]))}</div>
    </div>
  </header>
  <div class="kpis">
    <div class="kpi"><div class="v">{len(dossiers)}</div><div class="l">GLP-1 Molecules</div></div>
    <div class="kpi"><div class="v">{total_trials}</div><div class="l">Linked Trials</div></div>
    <div class="kpi"><div class="v">{total_approvals}</div><div class="l">FDA Approvals</div></div>
    <div class="kpi"><div class="v">{total_patents}</div><div class="l">Orange Book Patents</div></div>
  </div>
  <nav>{"".join(nav_buttons)}</nav>
  <main>
    <section id="tab-landscape" class="panel">
      <h2>GLP-1 Competitive Landscape (Click any molecule for its full dossier)</h2>
      <table>
        <thead>
          <tr><th>Molecule &amp; Brands</th><th>Sponsor</th><th>Status</th><th>Pathway</th><th class="num">Trials (P3)</th><th class="num">FDA Apps</th><th class="num">Patents / Generics</th><th class="num">Part D Gross Spend</th><th class="num">Medicaid SDUD Gross</th></tr>
        </thead>
        <tbody>{"".join(landscape_rows)}</tbody>
      </table>
      <div class="callout">
        <strong>Measure Separation &amp; Known Public-Data Gaps (PRD-NFR-001):</strong>
        Medicare Part D and Medicaid SDUD figures reflect <em>gross public-program payments</em> before confidential manufacturer rebates; NADAC reflects <em>retail pharmacy acquisition cost</em>; SEC EDGAR reflects <em>reported net revenue</em> (often global and in DKK for foreign private issuers). Commercial payer net prices, confidential rebates, private-company sales, and weekly all-payer Rx volumes remain outside public datasets.
      </div>
    </section>
    {"".join(detail_sections)}
  </main>
  <script>
    function showTab(id) {{
      document.querySelectorAll('.panel').forEach(p => p.style.display = 'none');
      document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
      const panel = document.getElementById('tab-' + id);
      if (panel) panel.style.display = 'block';
      const btn = document.querySelector(".tab[data-tab='" + id + "']");
      if (btn) btn.classList.add('active');
    }}
  </script>
</body>
</html>
"""


def serve_dashboard(
    *, db_path: Path | None = None, host: str = "127.0.0.1", port: int = 8765
) -> None:
    """Serve the local Dossier dashboard over HTTP bound to localhost by default."""
    resolved_db = db_path if db_path is not None else default_db_path()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            data = load_dossier_data(resolved_db)
            if self.path == "/api/dossier.json":
                body = json.dumps(data, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
            else:
                body = render_dossier_html(data).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer((host, port), Handler)
    print(f"Serving Biotech-allseer Dossier at http://{host}:{port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Render, serve, or export the GLP-1 Drug & Indication Dossier."
    )
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--export-dir", type=Path, default=None)
    parser.add_argument("--output-html", type=Path, default=None)
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args(argv)

    if args.export_dir is not None:
        exported = export_warehouse_tables(args.export_dir, db_path=args.db)
        print(f"Exported {len(exported)} tables to {args.export_dir} (CSV + Parquet)")
    if args.output_html is not None:
        html_out = render_dossier_html(load_dossier_data(args.db))
        args.output_html.parent.mkdir(parents=True, exist_ok=True)
        args.output_html.write_text(html_out, encoding="utf-8")
        print(f"Wrote interactive dossier HTML to {args.output_html}")
    if args.serve:
        serve_dashboard(db_path=args.db, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
