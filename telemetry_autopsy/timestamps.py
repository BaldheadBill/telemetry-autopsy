"""Timestamp parsing that refuses to guess.

Every successful parse returns the UTC instant plus the list of named
repair rules that were applied.  Anything ambiguous raises
:class:`Quarantine` with a stable reason code instead of being coerced.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

UTC = timezone.utc
MIN_YEAR = 1900
MAX_YEAR = 2200


class Quarantine(Exception):
    """A value that must not be guessed at, with a stable reason code."""

    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code
        self.detail = detail


_ISO_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})"
    r"(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"\s*(Z|[+-]\d{2}:?\d{2})?)?$"
)
_SLASH_YMD_RE = re.compile(
    r"^(\d{4})/(\d{1,2})/(\d{1,2})"
    r"(?:[ ](\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?)?$"
)
_SLASH_DMY_RE = re.compile(
    r"^(\d{1,2})[/.](\d{1,2})[/.](\d{4})"
    r"(?:[ ](\d{1,2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"\s*([AaPp][Mm])?)?$"
)
_EPOCH_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

# Epoch unit is decided by digit count, never by magnitude guessing:
# 10 digits is seconds, 13 milliseconds, 16 microseconds, 19 nanoseconds.
_EPOCH_DIGITS = {10: ("s", 1), 13: ("ms", 1_000), 16: ("us", 1_000_000),
                 19: ("ns", 1_000_000_000)}


def _check_year(dt: datetime, raw: str) -> None:
    if not MIN_YEAR <= dt.year <= MAX_YEAR:
        raise Quarantine(
            "TIMESTAMP_OUT_OF_RANGE",
            f"{raw!r} is outside the supported {MIN_YEAR}-{MAX_YEAR} range",
        )


def _make(year, month, day, hour, minute, second, frac, raw):
    """Build a naive datetime, reporting sub-microsecond truncation."""
    repairs = []
    micro = 0
    if frac:
        if len(frac) > 6:
            repairs.append("SUBSECOND_TRUNCATED")
            frac = frac[:6]
        micro = int(frac.ljust(6, "0"))
    try:
        dt = datetime(year, month, day, hour, minute, second, micro)
    except ValueError as exc:
        # Covers month 13, Feb 30, leap second 23:59:60, hour 24, and kin.
        raise Quarantine("INVALID_TIMESTAMP", f"{raw!r}: {exc}") from exc
    _check_year(dt, raw)
    return dt, repairs


def _attach_timezone(naive: datetime, tz, raw: str, repairs: list) -> datetime:
    """Attach an explicitly supplied timezone, detecting DST gap and fold."""
    if tz is None:
        raise Quarantine(
            "AMBIGUOUS_TIMEZONE",
            f"{raw!r} has no UTC offset and no --timezone was given; "
            "refusing to assume one",
        )
    candidates = []
    for fold in (0, 1):
        aware = naive.replace(tzinfo=tz, fold=fold)
        round_trip = aware.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
        if round_trip == naive:
            candidates.append(aware)
    if not candidates:
        raise Quarantine(
            "NONEXISTENT_LOCAL_TIME",
            f"{raw!r} falls in a daylight-saving gap in {tz}; it never occurred",
        )
    offsets = {c.utcoffset() for c in candidates}
    if len(offsets) > 1:
        raise Quarantine(
            "AMBIGUOUS_LOCAL_TIME",
            f"{raw!r} occurs twice in {tz} during the daylight-saving fold",
        )
    repairs.append("TIMEZONE_APPLIED")
    return candidates[0].astimezone(UTC)


def _parse_epoch(raw: str):
    if raw.startswith("-"):
        raise Quarantine("TIMESTAMP_OUT_OF_RANGE",
                         f"{raw!r} is a negative epoch value")
    whole = raw.lstrip("+").split(".")[0].lstrip("0") or "0"
    digits = len(whole)
    if digits not in _EPOCH_DIGITS:
        raise Quarantine(
            "AMBIGUOUS_EPOCH",
            f"{raw!r} has {digits} digits; epoch unit is only accepted "
            "for 10 (s), 13 (ms), 16 (us) or 19 (ns) digits",
        )
    unit, divisor = _EPOCH_DIGITS[digits]
    seconds = float(raw) / divisor
    try:
        dt = datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise Quarantine("TIMESTAMP_OUT_OF_RANGE", f"{raw!r}: {exc}") from exc
    _check_year(dt, raw)
    return dt, [f"EPOCH_{unit.upper()}_CONVERTED"]


def _parse_excel_serial(text: str, system: int, tz):
    serial = float(text)
    if not 1 <= serial <= 2958465:
        raise Quarantine('TIMESTAMP_OUT_OF_RANGE',
                         f'{text!r} is outside the Excel serial range')
    if system == 1900 and 60 <= serial < 61:
        raise Quarantine('EXCEL_FAKE_LEAP_DAY',
                         f'{text!r} is Excel serial 60, the fictional '
                         'February 29, 1900; that day never occurred')
    from datetime import datetime as _dt
    if system == 1900:
        base = _dt(1899, 12, 31)
        days = serial - 1 if serial > 60 else serial
    else:
        base = _dt(1904, 1, 1)
        days = serial
    naive = base + timedelta(days=days)
    _check_year(naive, text)
    repairs = [f'EXCEL_SERIAL_{system}_CONVERTED']
    return _attach_timezone(naive, tz, text, repairs), repairs


MONTHS = {name: index + 1 for index, name in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"])}
MONTHS.update({name[:3]: number for name, number in list(MONTHS.items())})
MONTHS["sept"] = 9
WEEKDAYS = {name: index for index, name in enumerate(
    ["monday", "tuesday", "wednesday", "thursday", "friday",
     "saturday", "sunday"])}
WEEKDAYS.update({name[:3]: number
                 for name, number in list(WEEKDAYS.items())})

_PLAIN_RE = re.compile(
    r"^(?:(?P<weekday>[A-Za-z]+)\.?[, ]+)?"
    r"(?:(?P<month1>[A-Za-z]+)\.? (?P<day1>\d{1,2})(?:st|nd|rd|th)?"
    r"|(?P<day2>\d{1,2})(?:st|nd|rd|th)? (?P<month2>[A-Za-z]+)\.?)"
    r"(?:,? (?P<year>\d{4}))?"
    r"(?:,? (?:at )?(?P<time>\d{1,2}:\d{2}(?::\d{2})?"
    r"(?:\s*[AaPp][Mm])?|noon|midnight))?"
    r"(?: (?P<zone>[A-Za-z]{1,5}))?$",
    re.IGNORECASE)


def _parse_plain_language(text, raw, tz, reference_date):
    lowered = text.lower()
    for word, offset_days in (("today", 0), ("yesterday", -1),
                              ("tomorrow", 1)):
        if lowered.startswith(word):
            if reference_date is None:
                raise Quarantine(
                    "RELATIVE_DATE",
                    f"{raw!r} is relative; declare reference_date in "
                    "the profile so it resolves against a stated day, "
                    "never against whenever the tool happens to run")
            from datetime import date, timedelta as _td
            base = date.fromisoformat(reference_date) + _td(
                days=offset_days)
            rest = text[len(word):].strip(" ,")
            if rest.lower().startswith("at "):
                rest = rest[3:]
            rewritten = (f"{base.strftime('%B')} {base.day}, "
                         f"{base.year}" + (f" {rest}" if rest else ""))
            instant, repairs = parse_timestamp(rewritten, tz=tz)
            return instant, repairs + ["RELATIVE_DATE_RESOLVED"]
    match = _PLAIN_RE.match(text)
    if not match:
        return None
    parts = match.groupdict()
    month_name = (parts["month1"] or parts["month2"]).lower()
    if month_name not in MONTHS:
        return None
    if parts["year"] is None:
        raise Quarantine(
            "MISSING_YEAR",
            f"{raw!r} names no year; refusing to assume the current "
            "year")
    day = int(parts["day1"] or parts["day2"])
    hour = minute = second = 0
    repairs = ["PLAIN_LANGUAGE_DATE"]
    time_text = (parts["time"] or "").lower()
    if time_text == "noon":
        hour = 12
    elif time_text == "midnight":
        hour = 0
    elif time_text:
        ampm = None
        if time_text.endswith(("am", "pm")):
            ampm = time_text[-2:]
            time_text = time_text[:-2].strip()
        fields = [int(field) for field in time_text.split(":")]
        hour, minute = fields[0], fields[1]
        second = fields[2] if len(fields) > 2 else 0
        if ampm:
            if not 1 <= hour <= 12:
                raise Quarantine(
                    "INVALID_TIMESTAMP",
                    f"{raw!r} has hour {hour} with {ampm}")
            if ampm == "pm" and hour != 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            repairs.append("AMPM_CONVERTED")
    naive, make_repairs = _make(int(parts["year"]), MONTHS[month_name],
                                day, hour, minute, second, None, raw)
    repairs.extend(make_repairs)
    if parts["weekday"]:
        weekday = WEEKDAYS.get(parts["weekday"].lower())
        if weekday is None:
            return None
        if naive.weekday() != weekday:
            raise Quarantine(
                "WEEKDAY_MISMATCH",
                f"{raw!r} says {parts['weekday']} but the date is a "
                f"{naive.strftime('%A')}; one of them is wrong and "
                "guessing which would corrupt the record")
        repairs.append("WEEKDAY_VERIFIED")
    zone = (parts["zone"] or "").upper()
    if zone in ("UTC", "GMT", "Z"):
        return naive.replace(tzinfo=UTC), repairs
    if zone:
        raise Quarantine(
            "AMBIGUOUS_TIMEZONE_ABBREV",
            f"{raw!r} uses timezone abbreviation {zone}, which names "
            "different offsets in different places; declare the "
            "timezone in the profile instead")
    if parts["time"] is None:
        if tz is None:
            raise Quarantine(
                "DATE_ONLY",
                f"{raw!r} has no time of day and no --timezone was "
                "given")
        repairs.append("DATE_ONLY_MIDNIGHT")
    return _attach_timezone(naive, tz, raw, repairs), repairs


def parse_timestamp(raw: str, locale: str | None = None, tz=None,
                    excel_date_system: int | None = None,
                    reference_date: str | None = None):
    """Return ``(utc_datetime, repair_codes)`` or raise :class:`Quarantine`."""
    text = raw.strip()
    if not text:
        raise Quarantine("MISSING_TIMESTAMP", "timestamp cell is empty")

    match = _ISO_RE.match(text)
    if match:
        year, month, day, hour, minute, second, frac, offset = match.groups()
        if hour is None:  # date only: midnight is a guess without a timezone
            naive, repairs = _make(int(year), int(month), int(day),
                                   0, 0, 0, None, raw)
            if tz is None:
                raise Quarantine(
                    "DATE_ONLY",
                    f"{raw!r} has no time of day and no --timezone was given",
                )
            repairs.append("DATE_ONLY_MIDNIGHT")
            return _attach_timezone(naive, tz, raw, repairs), repairs
        naive, repairs = _make(int(year), int(month), int(day), int(hour),
                               int(minute), int(second or 0), frac, raw)
        if offset is None:
            return _attach_timezone(naive, tz, raw, repairs), repairs
        if offset == "Z":
            return naive.replace(tzinfo=UTC), repairs
        sign = 1 if offset[0] == "+" else -1
        digits = offset[1:].replace(":", "")
        delta = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
        if delta >= timedelta(hours=24):
            raise Quarantine("INVALID_TIMESTAMP",
                             f"{raw!r} has an impossible UTC offset")
        aware = naive.replace(tzinfo=timezone(sign * delta))
        repairs.append("OFFSET_CONVERTED_TO_UTC")
        return aware.astimezone(UTC), repairs

    match = _SLASH_YMD_RE.match(text)
    if match:
        year, month, day, hour, minute, second, frac = match.groups()
        naive, repairs = _make(int(year), int(month), int(day),
                               int(hour or 0), int(minute or 0),
                               int(second or 0), frac, raw)
        repairs.append("SLASH_DATE_FORMAT")
        return _attach_timezone(naive, tz, raw, repairs), repairs

    match = _SLASH_DMY_RE.match(text)
    if match:
        first, second_part, year, hour, minute, second, frac, ampm = \
            match.groups()
        first, second_part = int(first), int(second_part)
        repairs = ["SLASH_DATE_FORMAT"]
        if locale == "en-US":
            month, day = first, second_part
            if month > 12:
                raise Quarantine(
                    "DATE_LOCALE_MISMATCH",
                    f"{raw!r} cannot be month-first as --locale en-US "
                    "requires; refusing to swap day and month",
                )
            repairs.append("LOCALE_DATE_ORDER")
        elif locale in ("en-GB", "de-DE"):
            day, month = first, second_part
            if month > 12:
                raise Quarantine(
                    "DATE_LOCALE_MISMATCH",
                    f"{raw!r} cannot be day-first as --locale {locale} "
                    "requires; refusing to swap day and month",
                )
            repairs.append("LOCALE_DATE_ORDER")
        elif first > 12 and second_part <= 12:
            day, month = first, second_part
            repairs.append("UNAMBIGUOUS_DATE_ORDER")
        elif second_part > 12 and first <= 12:
            month, day = first, second_part
            repairs.append("UNAMBIGUOUS_DATE_ORDER")
        elif first == second_part:
            month = day = first
        else:
            raise Quarantine(
                "AMBIGUOUS_DATE",
                f"{raw!r} could be day-first or month-first and no "
                "--locale was given",
            )
        hour = int(hour or 0)
        if ampm:
            if not 1 <= hour <= 12:
                raise Quarantine("INVALID_TIMESTAMP",
                                 f"{raw!r} has hour {hour} with {ampm}")
            if ampm.lower() == "pm" and hour != 12:
                hour += 12
            elif ampm.lower() == "am" and hour == 12:
                hour = 0
            repairs.append("AMPM_CONVERTED")
        naive, make_repairs = _make(int(year), month, day, hour,
                                    int(minute or 0), int(second or 0),
                                    frac, raw)
        repairs.extend(make_repairs)
        return _attach_timezone(naive, tz, raw, repairs), repairs

    if _EPOCH_RE.match(text):
        if excel_date_system in (1900, 1904):
            return _parse_excel_serial(text, excel_date_system, tz)
        return _parse_epoch(text)

    plain = _parse_plain_language(text, raw, tz, reference_date)
    if plain is not None:
        return plain

    raise Quarantine("UNRECOGNIZED_TIMESTAMP",
                     f"{raw!r} matches no supported timestamp format")


def format_utc(dt: datetime) -> str:
    """Canonical output form: ISO 8601 in UTC, ``Z`` suffix."""
    text = dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S")
    if dt.microsecond:
        text += f".{dt.microsecond:06d}".rstrip("0")
    return text + "Z"
