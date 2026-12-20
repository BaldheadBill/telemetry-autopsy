"""Quarantine adjudication: human decisions become explicit rules.

Workflow: run once with ``--decisions-template decisions.json`` to get a
template entry for every quarantine or nulled cell, fill in an action
for the entries a human has reviewed, then rerun with
``--decisions decisions.json``.  A decision only applies when row, code,
column, and original text all match, so a changed input file cannot
silently inherit a decision made about different data.

Actions:
  accept_with_locale:en-US     retry an ambiguous date as month-first
  accept_with_locale:en-GB     retry an ambiguous date as day-first
  accept_with_timezone:<IANA>  retry a naive timestamp in that timezone
  accept_timestamp:<ISO 8601>  human-supplied replacement timestamp
  accept_value:<number>        human-supplied replacement cell value
  confirm_quarantine           a human reviewed it; keep it quarantined
"""

from __future__ import annotations

import json
from pathlib import Path

KNOWN_ACTIONS = ("accept_with_locale:", "accept_with_timezone:",
                 "accept_timestamp:", "accept_value:",
                 "confirm_quarantine")


class DecisionError(Exception):
    pass


def load_decisions(path: str) -> list:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DecisionError(f"cannot read decisions {path}: {exc}") from exc
    entries = data.get("decisions") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise DecisionError(
            f"decisions {path} must be a list or an object with a "
            "'decisions' list")
    decisions = []
    for entry in entries:
        action = entry.get("action")
        if not action:
            continue  # unreviewed template entry
        if not any(action.startswith(prefix) for prefix in KNOWN_ACTIONS):
            raise DecisionError(
                f"unknown adjudication action {action!r}; known actions "
                f"start with {KNOWN_ACTIONS}")
        decisions.append(entry)
    return decisions


def find_decision(decisions, row, code, column, original):
    for decision in decisions:
        if decision.get("row") != row or decision.get("code") != code:
            continue
        if column is not None and decision.get("column") not in (None,
                                                                 column):
            continue
        if decision.get("original") is not None and \
                str(decision["original"]) != str(original):
            continue
        return decision
    return None


def write_template(audit: dict, path: str) -> int:
    entries = []
    for finding in audit["findings"]:
        if finding["severity"] not in ("quarantine", "repair"):
            continue
        if finding["code"] in ("UNIT_CONVERTED", "TIMEZONE_APPLIED",
                               "OFFSET_CONVERTED_TO_UTC",
                               "SLASH_DATE_FORMAT", "LOCALE_DATE_ORDER",
                               "UNAMBIGUOUS_DATE_ORDER", "DECIMAL_COMMA",
                               "THOUSANDS_SEPARATOR",
                               "SPACE_THOUSANDS_SEPARATOR",
                               "CALIBRATION_APPLIED", "AMPM_CONVERTED",
                               "SUBSECOND_TRUNCATED", "DATE_ONLY_MIDNIGHT",
                               "RAGGED_ROW_MISSING_FIELDS") or \
                finding["code"].startswith("EPOCH_") or \
                finding["code"].startswith("EXCEL_SERIAL_"):
            continue  # routine named repairs need no human decision
        entries.append({
            "row": finding.get("row"),
            "code": finding["code"],
            "column": finding.get("column"),
            "original": finding.get("original"),
            "detail": finding["detail"],
            "action": None,
            "note": "",
        })
    document = {
        "instructions": (
            "Fill in action for entries a human has reviewed, then rerun "
            "with --decisions this-file. Actions: "
            "accept_with_locale:en-US, accept_with_locale:en-GB, "
            "accept_with_timezone:<IANA name>, "
            "accept_timestamp:<ISO 8601>, accept_value:<number>, "
            "confirm_quarantine. Entries left with action null are "
            "ignored."),
        "decisions": entries,
    }
    Path(path).write_text(json.dumps(document, indent=2) + "\n",
                          encoding="utf-8")
    return len(entries)
