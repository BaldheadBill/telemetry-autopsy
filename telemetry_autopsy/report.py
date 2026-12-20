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
    findings = "".join(
        "<tr>"
        f"<td>{_esc(f.get('row', ''))}</td>"
        f"<td>{_esc(f.get('column', ''))}</td>"
        f"<td>{_esc(f['severity'])}</td>"
        f"<td>{_esc(f['code'])}</td>"
        f"<td>{_esc(f['detail'])}</td>"
        f"<td>{_esc(f.get('original', ''))}</td>"
        "</tr>"
        for f in audit["findings"])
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
<th>Detail</th><th>Original</th></tr>{findings}</table>
<p>Findings truncated beyond storage cap:
{audit['findings_truncated']}</p>
</body></html>
"""
    Path(path).write_text(document, encoding="utf-8")
