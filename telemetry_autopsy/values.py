"""Measurement-cell parsing: numbers, units, missing tokens, sentinels.

A cell comes back as a :class:`Cell` carrying the cleaned value plus every
finding that explains what happened to the original text.  Ambiguous
numbers are nulled with a reason code, never guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MISSING_TOKENS = {
    "", "na", "n/a", "null", "none", "nan", "inf", "+inf", "-inf",
    "infinity", "-infinity", "--", "-", "*", "bad", "no data",
}

# unit alias -> (dimension, canonical unit, converter to canonical)
_UNITS = {
    "mm/s": ("velocity", "mm/s", lambda v: v),
    "mm/sec": ("velocity", "mm/s", lambda v: v),
    "in/s": ("velocity", "mm/s", lambda v: v * 25.4),
    "in/sec": ("velocity", "mm/s", lambda v: v * 25.4),
    "ips": ("velocity", "mm/s", lambda v: v * 25.4),
    "degc": ("temperature", "degC", lambda v: v),
    "°c": ("temperature", "degC", lambda v: v),
    "degf": ("temperature", "degC", lambda v: (v - 32.0) * 5.0 / 9.0),
    "°f": ("temperature", "degC", lambda v: (v - 32.0) * 5.0 / 9.0),
    "kpa": ("pressure", "kPa", lambda v: v),
    "psi": ("pressure", "kPa", lambda v: v * 6.894757),
    "bar": ("pressure", "kPa", lambda v: v * 100.0),
    "rpm": ("speed", "rpm", lambda v: v),
    "a": ("current", "A", lambda v: v),
    "ma": ("current", "A", lambda v: v / 1000.0),
    "v": ("voltage", "V", lambda v: v),
    "mv": ("voltage", "V", lambda v: v / 1000.0),
    "%": ("percent", "%", lambda v: v),
    "pct": ("percent", "%", lambda v: v),
    "kw": ("power", "kW", lambda v: v),
    "w": ("power", "kW", lambda v: v / 1000.0),
    "nm": ("torque", "Nm", lambda v: v),
    "hz": ("frequency", "Hz", lambda v: v),
    "khz": ("frequency", "Hz", lambda v: v * 1000.0),
    "m3/h": ("flow", "m3/h", lambda v: v),
    "gpm": ("flow", "m3/h", lambda v: v * 0.227124707),
    "l/min": ("flow", "m3/h", lambda v: v * 0.06),
    "mm": ("length", "mm", lambda v: v),
    "cm": ("length", "mm", lambda v: v * 10.0),
    "m": ("length", "mm", lambda v: v * 1000.0),
    "in": ("length", "mm", lambda v: v * 25.4),
    "ft": ("length", "mm", lambda v: v * 304.8),
    "kg": ("mass", "kg", lambda v: v),
    "g": ("mass", "kg", lambda v: v / 1000.0),
    "lb": ("mass", "kg", lambda v: v * 0.45359237),
    "mbar": ("pressure", "kPa", lambda v: v * 0.1),
    "mpa": ("pressure", "kPa", lambda v: v * 1000.0),
    "inhg": ("pressure", "kPa", lambda v: v * 3.386389),
    "ohm": ("resistance", "ohm", lambda v: v),
    "kohm": ("resistance", "ohm", lambda v: v * 1000.0),
}

# Header suffixes such as vibration_mm_s or temp_degc.
_HEADER_SUFFIXES = {
    "_mm_s": "mm/s", "_in_s": "in/s", "_degc": "degc", "_degf": "degf",
    "_kpa": "kpa", "_psi": "psi", "_bar": "bar", "_rpm": "rpm",
    "_ma": "ma", "_mv": "mv", "_a": "a", "_v": "v", "_pct": "%",
    "_kw": "kw", "_hz": "hz", "_m3_h": "m3/h", "_mm": "mm",
    "_kg": "kg", "_nm": "nm", "_ohm": "ohm",
}
_CANONICAL_SUFFIX = {
    "mm/s": "_mm_s", "degC": "_degc", "kPa": "_kpa", "rpm": "_rpm",
    "A": "_a", "V": "_v", "%": "_pct", "kW": "_kw",
    "Hz": "_hz", "m3/h": "_m3_h", "mm": "_mm", "kg": "_kg",
    "Nm": "_nm", "ohm": "_ohm",
}

_NUMBER_RE = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)([eE][+-]?\d+)?$")
_UNIT_TAIL_RE = re.compile(r"^(.*?)\s*([A-Za-z°%][A-Za-z0-9°/%]*)$")
_SPACE_GROUPS_RE = re.compile(r"^[+-]?\d{1,3}( \d{3})+(\.\d+)?$")


@dataclass
class Cell:
    value: object = None
    findings: list = field(default_factory=list)  # (code, severity, detail)
    repaired: bool = False


def canonical_unit(unit: str | None) -> str | None:
    if unit is None:
        return None
    entry = _UNITS.get(unit.lower())
    return entry[1] if entry else None


def split_header_unit(name: str):
    """Split ``vibration (mm/s)`` / ``temp_degc`` into (base, unit or None)."""
    match = re.match(r"^(.*?)\s*[\(\[]\s*([^\)\]]+?)\s*[\)\]]$", name)
    if match and match.group(2).strip().lower() in _UNITS:
        return match.group(1).strip(), match.group(2).strip().lower()
    lowered = name.lower()
    for suffix, unit in sorted(_HEADER_SUFFIXES.items(),
                               key=lambda item: -len(item[0])):
        if lowered.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], unit
    return name, None


def canonical_column_name(base: str, unit: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", base.strip().lower()).strip("_")
    if not cleaned:
        cleaned = "column"
    canon = canonical_unit(unit)
    if canon:
        cleaned += _CANONICAL_SUFFIX[canon]
    return cleaned


def _normalize_number(text: str, locale: str | None, cell: Cell):
    """Return a float, or None after recording why the cell was nulled."""
    original = text
    if _SPACE_GROUPS_RE.match(text):
        text = text.replace(" ", "")
        cell.findings.append(("SPACE_THOUSANDS_SEPARATOR", "repair",
                              f"{original!r} used spaces as thousands "
                              "separators"))
        cell.repaired = True

    has_comma, has_dot = "," in text, "." in text
    if has_comma and has_dot:
        # The last separator is the decimal point; the other groups thousands.
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
            code = "DECIMAL_COMMA"
        else:
            text = text.replace(",", "")
            code = "THOUSANDS_SEPARATOR"
        cell.findings.append((code, "repair",
                              f"{original!r} normalized to {text}"))
        cell.repaired = True
    elif has_comma:
        parts = text.lstrip("+-").split(",")
        if len(parts) > 2:
            if all(len(p) == 3 for p in parts[1:]):
                text = text.replace(",", "")
                cell.findings.append(("THOUSANDS_SEPARATOR", "repair",
                                      f"{original!r} normalized to {text}"))
                cell.repaired = True
            else:
                cell.findings.append(("INVALID_NUMBER", "repair",
                                      f"{original!r} has malformed comma "
                                      "grouping; cell nulled"))
                cell.repaired = True
                return None
        elif len(parts[1]) == 3 and parts[0] not in ("0", "") \
                and locale is None:
            # 1,234 is 1234 in one convention and 1.234 in another.
            cell.findings.append(("AMBIGUOUS_NUMBER", "repair",
                                  f"{original!r} could be a thousands "
                                  "separator or a decimal comma and no "
                                  "--locale was given; cell nulled"))
            cell.repaired = True
            return None
        elif locale == "de-DE" or len(parts[1]) != 3 or parts[0] == "0":
            text = text.replace(",", ".")
            cell.findings.append(("DECIMAL_COMMA", "repair",
                                  f"{original!r} normalized to {text}"))
            cell.repaired = True
        else:  # en-US / en-GB single comma with 3 trailing digits
            text = text.replace(",", "")
            cell.findings.append(("THOUSANDS_SEPARATOR", "repair",
                                  f"{original!r} normalized to {text}"))
            cell.repaired = True
    elif text.count(".") > 1:
        parts = text.lstrip("+-").split(".")
        if all(len(p) == 3 for p in parts[1:]):
            text = text.replace(".", "")
            cell.findings.append(("THOUSANDS_SEPARATOR", "repair",
                                  f"{original!r} normalized to {text}"))
            cell.repaired = True
        else:
            cell.findings.append(("INVALID_NUMBER", "repair",
                                  f"{original!r} has malformed dot "
                                  "grouping; cell nulled"))
            cell.repaired = True
            return None

    if not _NUMBER_RE.match(text):
        cell.findings.append(("INVALID_NUMBER", "repair",
                              f"{original!r} is not a valid number; "
                              "cell nulled"))
        cell.repaired = True
        return None
    value = float(text)
    if value != value or value in (float("inf"), float("-inf")):
        cell.findings.append(("NON_FINITE_NUMBER", "repair",
                              f"{original!r} overflows to a non-finite "
                              "value; cell nulled"))
        cell.repaired = True
        return None
    return value


def parse_cell(raw: str, column_unit: str | None = None,
               locale: str | None = None, sentinels=frozenset()) -> Cell:
    """Parse one measurement cell.  Never raises on hostile input."""
    cell = Cell()
    text = raw.strip()
    if text.lower() in MISSING_TOKENS:
        cell.value = None
        cell.findings.append(("MISSING_VALUE", "flag",
                              f"{raw!r} is a missing-data token"))
        return cell

    number_text, cell_unit = text, None
    # A bare number (including 1.2e3) has no unit tail to split off.
    match = None if _NUMBER_RE.match(text) else _UNIT_TAIL_RE.match(text)
    if match and any(ch.isdigit() for ch in match.group(1)):
        number_text, cell_unit = match.group(1).strip(), match.group(2).lower()

    if not any(ch.isdigit() for ch in number_text):
        # Genuine text (RUNNING, OPEN, a formula-injection attempt, ...).
        # Preserved verbatim; output layers are responsible for escaping.
        cell.value = text
        return cell
    if not re.match(r"^[+-]?[\d., ]", number_text):
        cell.value = text
        return cell

    value = _normalize_number(number_text, locale, cell)
    if value is None:
        cell.value = None
        return cell

    if value in sentinels:
        cell.value = None
        cell.repaired = True
        cell.findings.append(("SENTINEL_VALUE", "repair",
                              f"{raw!r} equals a declared --sentinel "
                              "value; cell nulled"))
        return cell

    unit = cell_unit or column_unit
    if cell_unit is not None and cell_unit not in _UNITS:
        cell.value = None
        cell.repaired = True
        cell.findings.append(("UNKNOWN_UNIT", "repair",
                              f"{raw!r} carries unknown unit "
                              f"{cell_unit!r}; cell nulled"))
        return cell
    if cell_unit and column_unit:
        cell_dim = _UNITS[cell_unit][0]
        column_dim = _UNITS[column_unit][0]
        if cell_dim != column_dim:
            cell.value = None
            cell.repaired = True
            cell.findings.append(("DIMENSION_MISMATCH", "repair",
                                  f"{raw!r} is {cell_dim} but the column "
                                  f"is {column_dim}; cell nulled"))
            return cell
    if unit is not None:
        _, canon, convert = _UNITS[unit]
        converted = round(convert(value), 10)
        if unit != canon.lower():
            cell.repaired = True
            cell.findings.append(("UNIT_CONVERTED", "repair",
                                  f"{raw!r} converted from {unit} to "
                                  f"{canon}"))
        value = converted

    # Keep integers looking like integers in the output.
    if isinstance(value, float) and value.is_integer() \
            and abs(value) < 1e15 and "." not in number_text \
            and "e" not in number_text.lower():
        value = int(value)
    cell.value = value
    return cell
