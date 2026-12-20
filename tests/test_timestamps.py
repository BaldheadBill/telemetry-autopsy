"""Timestamp edge cases: every claim in the README has a test here."""

import unittest
from datetime import timezone
from zoneinfo import ZoneInfo

from telemetry_autopsy.timestamps import Quarantine, format_utc, \
    parse_timestamp

NEW_YORK = ZoneInfo("America/New_York")


def parse(raw, **kwargs):
    instant, repairs = parse_timestamp(raw, **kwargs)
    return format_utc(instant), repairs


def code_of(raw, **kwargs):
    try:
        parse_timestamp(raw, **kwargs)
    except Quarantine as exc:
        return exc.code
    raise AssertionError(f"{raw!r} was not quarantined")


class IsoTimestamps(unittest.TestCase):
    def test_utc_z_is_accepted_unchanged(self):
        stamp, repairs = parse("2026-12-19T04:00:00Z")
        self.assertEqual(stamp, "2026-12-19T04:00:00Z")
        self.assertEqual(repairs, [])

    def test_offset_converts_to_utc(self):
        stamp, repairs = parse("2026-12-19T09:30:00+05:30")
        self.assertEqual(stamp, "2026-12-19T04:00:00Z")
        self.assertIn("OFFSET_CONVERTED_TO_UTC", repairs)

    def test_offset_without_colon(self):
        stamp, _ = parse("2026-12-19T09:30:00+0530")
        self.assertEqual(stamp, "2026-12-19T04:00:00Z")

    def test_naive_without_timezone_is_quarantined(self):
        self.assertEqual(code_of("2026-12-19 04:00:00"),
                         "AMBIGUOUS_TIMEZONE")

    def test_naive_with_explicit_timezone(self):
        stamp, repairs = parse("2026-12-19 04:00:00", tz=NEW_YORK)
        self.assertEqual(stamp, "2026-12-19T09:00:00Z")  # EST is UTC-5
        self.assertIn("TIMEZONE_APPLIED", repairs)

    def test_dst_gap_never_occurred(self):
        # 2026-03-08 02:30 does not exist in New York (spring forward).
        self.assertEqual(code_of("2026-03-08 02:30:00", tz=NEW_YORK),
                         "NONEXISTENT_LOCAL_TIME")

    def test_dst_fold_occurs_twice(self):
        # 2026-11-01 01:30 happens twice in New York (fall back).
        self.assertEqual(code_of("2026-11-01 01:30:00", tz=NEW_YORK),
                         "AMBIGUOUS_LOCAL_TIME")

    def test_nanoseconds_truncated_with_named_rule(self):
        stamp, repairs = parse("2026-12-19T04:00:00.123456789Z")
        self.assertEqual(stamp, "2026-12-19T04:00:00.123456Z")
        self.assertIn("SUBSECOND_TRUNCATED", repairs)

    def test_leap_second_rejected(self):
        self.assertEqual(code_of("2026-12-31T23:59:60Z"),
                         "INVALID_TIMESTAMP")

    def test_february_30_rejected(self):
        self.assertEqual(code_of("2026-02-30T00:00:00Z"),
                         "INVALID_TIMESTAMP")

    def test_month_13_rejected(self):
        self.assertEqual(code_of("2026-13-01T00:00:00Z"),
                         "INVALID_TIMESTAMP")

    def test_date_only_needs_timezone(self):
        self.assertEqual(code_of("2026-12-19"), "DATE_ONLY")
        stamp, repairs = parse("2026-12-19", tz=timezone.utc)
        self.assertEqual(stamp, "2026-12-19T00:00:00Z")
        self.assertIn("DATE_ONLY_MIDNIGHT", repairs)

    def test_empty_timestamp(self):
        self.assertEqual(code_of("   "), "MISSING_TIMESTAMP")

    def test_garbage_timestamp(self):
        self.assertEqual(code_of("next Tuesday-ish"),
                         "UNRECOGNIZED_TIMESTAMP")


class SlashDates(unittest.TestCase):
    def test_ambiguous_date_quarantined_without_locale(self):
        self.assertEqual(code_of("03/04/2026 06:00", tz=timezone.utc),
                         "AMBIGUOUS_DATE")

    def test_locale_us_is_month_first(self):
        stamp, _ = parse("03/04/2026 06:00", locale="en-US",
                         tz=timezone.utc)
        self.assertEqual(stamp, "2026-03-04T06:00:00Z")

    def test_locale_gb_is_day_first(self):
        stamp, _ = parse("03/04/2026 06:00", locale="en-GB",
                         tz=timezone.utc)
        self.assertEqual(stamp, "2026-04-03T06:00:00Z")

    def test_locale_mismatch_never_swaps(self):
        self.assertEqual(
            code_of("13/04/2026 06:00", locale="en-US", tz=timezone.utc),
            "DATE_LOCALE_MISMATCH")

    def test_unambiguous_day_first_without_locale(self):
        stamp, repairs = parse("13/04/2026 06:00", tz=timezone.utc)
        self.assertEqual(stamp, "2026-04-13T06:00:00Z")
        self.assertIn("UNAMBIGUOUS_DATE_ORDER", repairs)

    def test_same_day_and_month_is_unambiguous(self):
        stamp, _ = parse("04/04/2026 06:00", tz=timezone.utc)
        self.assertEqual(stamp, "2026-04-04T06:00:00Z")

    def test_am_pm_conversion(self):
        stamp, repairs = parse("12/19/2026 1:05:00 PM", locale="en-US",
                               tz=timezone.utc)
        self.assertEqual(stamp, "2026-12-19T13:05:00Z")
        self.assertIn("AMPM_CONVERTED", repairs)

    def test_year_first_slash_date(self):
        stamp, _ = parse("2026/12/19 04:00:00", tz=timezone.utc)
        self.assertEqual(stamp, "2026-12-19T04:00:00Z")


class EpochTimestamps(unittest.TestCase):
    def test_epoch_seconds(self):
        stamp, repairs = parse("1700000000")
        self.assertEqual(stamp, "2023-11-14T22:13:20Z")
        self.assertIn("EPOCH_S_CONVERTED", repairs)

    def test_epoch_milliseconds_same_instant(self):
        stamp, _ = parse("1700000000000")
        self.assertEqual(stamp, "2023-11-14T22:13:20Z")

    def test_epoch_microseconds_same_instant(self):
        stamp, _ = parse("1700000000000000")
        self.assertEqual(stamp, "2023-11-14T22:13:20Z")

    def test_epoch_wrong_digit_count_is_ambiguous(self):
        self.assertEqual(code_of("170000000"), "AMBIGUOUS_EPOCH")

    def test_negative_epoch_rejected(self):
        self.assertEqual(code_of("-1700000000"),
                         "TIMESTAMP_OUT_OF_RANGE")


if __name__ == "__main__":
    unittest.main()
