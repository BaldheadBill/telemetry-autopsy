"""Measurement-cell edge cases: numbers, units, sentinels, text."""

import unittest

from telemetry_autopsy.values import parse_cell


def codes(cell):
    return [finding[0] for finding in cell.findings]


class Numbers(unittest.TestCase):
    def test_plain_integer_stays_integer(self):
        self.assertEqual(parse_cell("42").value, 42)

    def test_decimal_comma(self):
        cell = parse_cell("1,5")
        self.assertEqual(cell.value, 1.5)
        self.assertIn("DECIMAL_COMMA", codes(cell))

    def test_ambiguous_comma_number_nulled_without_locale(self):
        cell = parse_cell("1,234")
        self.assertIsNone(cell.value)
        self.assertIn("AMBIGUOUS_NUMBER", codes(cell))

    def test_locale_us_comma_is_thousands(self):
        self.assertEqual(parse_cell("1,234", locale="en-US").value, 1234)

    def test_locale_de_comma_is_decimal(self):
        self.assertEqual(parse_cell("1,234", locale="de-DE").value, 1.234)

    def test_both_separators_last_one_is_decimal(self):
        self.assertEqual(parse_cell("1.234,56").value, 1234.56)
        self.assertEqual(parse_cell("1,234.56").value, 1234.56)

    def test_space_thousands(self):
        cell = parse_cell("1 234.5")
        self.assertEqual(cell.value, 1234.5)
        self.assertIn("SPACE_THOUSANDS_SEPARATOR", codes(cell))

    def test_scientific_notation(self):
        self.assertEqual(parse_cell("1.2e3").value, 1200.0)

    def test_underscore_number_rejected(self):
        cell = parse_cell("1_000")
        self.assertIsNone(cell.value)
        self.assertIn("INVALID_NUMBER", codes(cell))

    def test_hex_rejected(self):
        self.assertIsNone(parse_cell("0x10").value)

    def test_overflow_to_infinity_nulled(self):
        cell = parse_cell("1e999")
        self.assertIsNone(cell.value)
        self.assertIn("NON_FINITE_NUMBER", codes(cell))

    def test_malformed_dot_grouping_nulled(self):
        self.assertIsNone(parse_cell("1.2.3.4").value)


class MissingAndSentinels(unittest.TestCase):
    def test_missing_tokens(self):
        for token in ("", "NA", "N/A", "null", "NaN", "--", "*", "BAD"):
            cell = parse_cell(token)
            self.assertIsNone(cell.value, token)
            self.assertIn("MISSING_VALUE", codes(cell), token)

    def test_sentinel_only_when_declared(self):
        self.assertEqual(parse_cell("9999").value, 9999)
        cell = parse_cell("9999", sentinels=frozenset({9999.0}))
        self.assertIsNone(cell.value)
        self.assertIn("SENTINEL_VALUE", codes(cell))


class Units(unittest.TestCase):
    def test_header_unit_converts_to_canonical(self):
        cell = parse_cell("0.10", column_unit="in/s")
        self.assertEqual(cell.value, 2.54)
        self.assertIn("UNIT_CONVERTED", codes(cell))

    def test_cell_unit_overrides_within_dimension(self):
        cell = parse_cell("25.4 mm/s", column_unit="in/s")
        self.assertEqual(cell.value, 25.4)

    def test_fahrenheit_to_celsius(self):
        self.assertEqual(parse_cell("212", column_unit="degf").value, 100.0)

    def test_psi_to_kpa(self):
        self.assertAlmostEqual(parse_cell("14.7 psi").value, 101.353,
                               places=3)

    def test_milliamps_to_amps(self):
        self.assertEqual(parse_cell("500 mA").value, 0.5)

    def test_dimension_mismatch_nulled(self):
        cell = parse_cell("14.7 psi", column_unit="mm/s")
        self.assertIsNone(cell.value)
        self.assertIn("DIMENSION_MISMATCH", codes(cell))

    def test_unknown_unit_nulled(self):
        cell = parse_cell("12 furlongs")
        self.assertIsNone(cell.value)
        self.assertIn("UNKNOWN_UNIT", codes(cell))

    def test_percent_kept_as_percent(self):
        self.assertEqual(parse_cell("45%").value, 45)


class Text(unittest.TestCase):
    def test_status_text_preserved(self):
        self.assertEqual(parse_cell("RUNNING").value, "RUNNING")

    def test_formula_text_preserved_for_output_layer_to_escape(self):
        self.assertEqual(parse_cell("=cmd|' /C calc'!A0").value,
                         "=cmd|' /C calc'!A0")


if __name__ == "__main__":
    unittest.main()
