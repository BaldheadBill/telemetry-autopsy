"""Plant profiles: explicit per-site decisions in a versionable file.

A profile is JSON or TOML.  Unknown keys are an error, not silently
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
    "excel_date_system", "input_format",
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
