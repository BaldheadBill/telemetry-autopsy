"""Self-contained HTML audit report.  No external assets, all escaped."""

from __future__ import annotations

import html
from pathlib import Path


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def write_html_report(audit: dict, path: str) -> None:
    counts = audit["counts"]
    reasons = "".join(
        f"<tr><td>{_esc(code)}</td><td>{count}</td></tr>"
        for code, count in audit["reason_counts"].items())
    adjudicable = {"AMBIGUOUS_DATE", "AMBIGUOUS_TIMEZONE",
                   "DATE_ONLY", "UNRECOGNIZED_TIMESTAMP",
                   "UNKNOWN_UNIT", "DIMENSION_MISMATCH",
                   "SENTINEL_VALUE", "INVALID_ENCODING_OR_NUL"}
    rows_html = []
    for f in audit["findings"]:
        action_cell = ""
        if f["code"] in adjudicable and f.get("row") is not None:
            action_cell = (
                f'<select class="decision" data-row="{f["row"]}" '
                f'data-code="{_esc(f["code"])}" '
                f'data-column="{_esc(f.get("column") or "")}" '
                f'data-original="{_esc(f.get("original") or "")}">'
                "<option value=''>review...</option>"
                "<option>confirm_quarantine</option>"
                "<option>accept_with_locale:en-US</option>"
                "<option>accept_with_locale:en-GB</option>"
                "</select>"
                '<input class="decision-value" size="18" '
                'placeholder="or accept_value:N / '
                'accept_timestamp:ISO / accept_with_timezone:Zone">')
        rows_html.append(
            "<tr>"
            f"<td>{_esc(f.get('row', ''))}</td>"
            f"<td>{_esc(f.get('column', ''))}</td>"
            f"<td>{_esc(f['severity'])}</td>"
            f"<td>{_esc(f['code'])}</td>"
            f"<td>{_esc(f['detail'])}</td>"
            f"<td>{_esc(f.get('original', ''))}</td>"
            f"<td>{action_cell}</td>"
            "</tr>")
    findings = "".join(rows_html)
    fatal = (f"<p class='fatal'>Fatal: {_esc(audit['fatal'])}</p>"
             if audit["fatal"] else "")
    document = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Telemetry Autopsy audit: {_esc(audit['input'])}</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 2rem; color: #0a1628; }}
h1 {{ color: #2563eb; }} table {{ border-collapse: collapse; margin: 1rem 0; }}
th, td {{ border: 1px solid #cbd5e1; padding: 0.35rem 0.6rem;
  text-align: left; font-size: 0.9rem; }}
.fatal {{ color: #b91c1c; font-weight: 600; }}
.ok {{ color: #10b981; font-weight: 600; }}
</style></head><body>
<h1>Telemetry Autopsy audit</h1>
<p>Input: <strong>{_esc(audit['input'])}</strong> |
encoding {_esc(audit['encoding'])} |
format {_esc(audit['options'].get('input_format') or 'delimited')}</p>
{fatal}
<table>
<tr><th>Bucket</th><th>Rows</th></tr>
<tr><td>Data rows</td><td>{counts['data_rows']}</td></tr>
<tr><td>Accepted</td><td>{counts['accepted']}</td></tr>
<tr><td>Repaired</td><td>{counts['repaired']}</td></tr>
<tr><td>Quarantined</td><td>{counts['quarantined']}</td></tr>
<tr><td>Cells nulled</td><td>{counts['cells_nulled']}</td></tr>
</table>
<p class="ok">Reconciliation holds:
{audit['reconciliation']['holds']}</p>
<h2>Reason counts</h2>
<table><tr><th>Code</th><th>Count</th></tr>{reasons}</table>
<h2>Findings</h2>
<table><tr><th>Row</th><th>Column</th><th>Severity</th><th>Code</th>
<th>Detail</th><th>Original</th><th>Adjudication</th></tr>
{findings}</table>
<button onclick="exportDecisions()">Download decisions.json</button>
<p>Choose an action for reviewed rows, download the decisions file,
then rerun with <code>--decisions decisions.json</code>. Decisions
apply only to the exact row, code, column, and original text
reviewed here.</p>
<script>
function exportDecisions() {{
  const decisions = [];
  document.querySelectorAll("select.decision").forEach(sel => {{
    const custom = sel.parentElement.querySelector(
      "input.decision-value").value.trim();
    const action = custom || sel.value;
    if (!action) return;
    decisions.push({{row: Number(sel.dataset.row),
      code: sel.dataset.code,
      column: sel.dataset.column || null,
      original: sel.dataset.original || null,
      action: action, note: ""}});
  }});
  const blob = new Blob([JSON.stringify(
    {{decisions: decisions}}, null, 2)],
    {{type: "application/json"}});
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = "decisions.json";
  link.click();
}}
</script>
<p>Findings truncated beyond storage cap:
{audit['findings_truncated']}</p>
</body></html>
"""
    Path(path).write_text(document, encoding="utf-8")
