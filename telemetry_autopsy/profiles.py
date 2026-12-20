"""Plant profiles: explicit per-site decisions in a versionable file.

A profile is JSON, TOML, or YAML.  Unknown keys are an error, not silently
ignored, because a typo in a profile is exactly the kind of quiet
misconfiguration this tool exists to catch.
"""

from __future__ import annotations

import json
from pathlib import Path

KNOWN_KEYS = {
    "name", "timezone", "locale", "delimiter", "sentinels", "skip_rows",
    "timestamp_column", "column_map", "column_units", "ranges",
    "max_rates", "calibrations", "sample_interval_seconds",
    "excel_date_system", "input_format", "asset_path", "asset_column",
    "tick_bits", "tick_hz", "tick_epoch", "flatline_suppress_statuses",
    "reference_date", "schema",
}


class ProfileError(Exception):
    pass


def load_profile(path: str) -> dict:
    profile_path = Path(path)
    try:
        raw = profile_path.read_bytes()
    except OSError as exc:
        raise ProfileError(f"cannot read profile {path}: {exc}") from exc
    try:
        if profile_path.suffix.lower() == ".toml":
            import tomllib
            profile = tomllib.loads(raw.decode("utf-8"))
        elif profile_path.suffix.lower() in (".yaml", ".yml"):
            profile = parse_yaml_profile(raw.decode("utf-8"))
        else:
            profile = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ProfileError(f"profile {path} does not parse: {exc}") from exc
    if not isinstance(profile, dict):
        raise ProfileError(f"profile {path} must contain an object/table")
    unknown = sorted(set(profile) - KNOWN_KEYS)
    if unknown:
        raise ProfileError(
            f"profile {path} has unknown keys {unknown}; known keys are "
            f"{sorted(KNOWN_KEYS)}")
    _validate(profile, path)
    return profile


def _validate(profile: dict, path: str) -> None:
    def fail(message):
        raise ProfileError(f"profile {path}: {message}")

    if "sentinels" in profile and not isinstance(profile["sentinels"], list):
        fail("sentinels must be a list of numbers")
    for key in ("column_map", "column_units", "ranges", "max_rates",
                "calibrations"):
        if key in profile and not isinstance(profile[key], dict):
            fail(f"{key} must be an object/table")
    for column, bounds in profile.get("ranges", {}).items():
        if not (isinstance(bounds, (list, tuple)) and len(bounds) == 2
                and all(isinstance(b, (int, float)) for b in bounds)
                and bounds[0] <= bounds[1]):
            fail(f"ranges.{column} must be [min, max] with min <= max")
    for column, calibration in profile.get("calibrations", {}).items():
        if not isinstance(calibration, dict) or \
                set(calibration) - {"scale", "offset"}:
            fail(f"calibrations.{column} may only set scale and offset")
    if profile.get("excel_date_system") not in (None, 1900, 1904):
        fail("excel_date_system must be 1900 or 1904")
    if profile.get("locale") not in (None, "en-US", "en-GB", "de-DE"):
        fail("locale must be en-US, en-GB, or de-DE")
    if profile.get("tick_bits") not in (None, 16, 32, 64):
        raise ProfileError("profile tick_bits must be 16, 32, or 64")
    if profile.get("tick_hz") is not None and \
            not (isinstance(profile["tick_hz"], (int, float))
                 and profile["tick_hz"] > 0):
        raise ProfileError("profile tick_hz must be a positive number")
    interval = profile.get("sample_interval_seconds")
    if interval is not None and not (isinstance(interval, (int, float))
                                     and interval > 0):
        fail("sample_interval_seconds must be a positive number")


def _yaml_scalar(text):
    text = text.strip()
    if text in ("", "~", "null"):
        return None
    if text in ("true", "True"):
        return True
    if text in ("false", "False"):
        return False
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_yaml_scalar(part) for part in inner.split(",")] \
            if inner else []
    if text.startswith("{") and text.endswith("}"):
        result = {}
        inner = text[1:-1].strip()
        if inner:
            for pair in inner.split(","):
                key, _, value = pair.partition(":")
                result[key.strip().strip("\"'")] = _yaml_scalar(value)
        return result
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def parse_yaml_profile(text: str) -> dict:
    """Parse the YAML subset plant profiles use: nested maps by
    indentation, block and flow lists, scalars, comments.  Anything
    outside that subset (anchors, tags, multiline strings, maps
    inside lists) is a loud ProfileError, never a silent misread."""
    lines = []
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.split(" #", 1)[0].rstrip()
        if not line.strip() or line.strip() == "---":
            continue
        leading = raw_line[:len(raw_line) - len(raw_line.lstrip())]
        if "\t" in leading:
            raise ProfileError(
                f"YAML profile line {number}: tabs are not valid "
                "indentation")
        lines.append((len(line) - len(line.lstrip()), line.strip(),
                      number))

    def parse_block(index, indent):
        if index >= len(lines):
            return {}, index
        if lines[index][1].startswith("- "):
            items = []
            while index < len(lines) and lines[index][0] == indent \
                    and lines[index][1].startswith("- "):
                items.append(_yaml_scalar(lines[index][1][2:]))
                index += 1
            return items, index
        mapping = {}
        while index < len(lines) and lines[index][0] == indent \
                and not lines[index][1].startswith("- "):
            _indent, content, number = lines[index]
            key, separator, value = content.partition(":")
            if not separator:
                raise ProfileError(
                    f"YAML profile line {number}: expected "
                    "'key: value'")
            key = key.strip().strip("\"'")
            value = value.strip()
            if value[:1] in ("&", "*", "|", ">", "!"):
                raise ProfileError(
                    f"YAML profile line {number}: anchors, tags, and "
                    "multiline strings are outside the supported "
                    "subset; use JSON or TOML for those")
            index += 1
            if value == "":
                if index < len(lines) and lines[index][0] > indent:
                    child, index = parse_block(index, lines[index][0])
                    mapping[key] = child
                else:
                    mapping[key] = {}
            else:
                mapping[key] = _yaml_scalar(value)
        return mapping, index

    if not lines:
        return {}
    result, index = parse_block(0, lines[0][0])
    if index != len(lines):
        raise ProfileError(
            f"YAML profile line {lines[index][2]}: inconsistent "
            "indentation")
    if not isinstance(result, dict):
        raise ProfileError("YAML profile must be a mapping at the top")
    return result
