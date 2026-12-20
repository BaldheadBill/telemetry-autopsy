# Telemetry Autopsy

**Code Olympics Winter Championship 2026, Precision discipline.**

Provenance-ledger ingest for hostile plant telemetry exports: every row
accepted, repaired by a named rule, or quarantined with a reason code.
Standard library only, nothing to install. Start it with:

```bash
python3 -m telemetry_autopsy examples/hostile_export.csv --profile examples/plant_profile.json --out clean.jsonl --audit audit.json
```

Plant telemetry exports lie by omission. A historian dump mixes timezones,
decimal commas, sentinel values, and units, and most cleaning tools quietly
coerce, drop, or guess their way through it. The result looks clean and
cannot be trusted.

Telemetry Autopsy refuses to guess. Every data row lands in exactly 1 of
3 buckets, and the audit file proves the arithmetic:

- **Accepted**: kept unchanged.
- **Repaired**: kept, with every transformation named by a rule code and
  the original value preserved in the audit.
- **Quarantined**: kept out of the clean output, with a reason code
  explaining why no honest reading exists.

`accepted + repaired + quarantined == data_rows`, for every input. That
reconciliation is the product. It is a provenance ledger for plant data:
run it on an export and you learn, in writing, how much of the data can be
trusted and exactly why the rest cannot.

## Run it

Python 3.9 or newer, standard library only, nothing to install.

```bash
python3 -m telemetry_autopsy examples/hostile_export.csv \
    --profile examples/plant_profile.json \
    --out clean.jsonl --audit audit.json --html-report report.html
```

A plant profile (JSON, TOML, or YAML, see `examples/plant_profile.json`) carries
the explicit per-site decisions: timezone, locale, delimiter, sentinels,
timestamp column, column mapping and declared units, physical ranges,
rate-of-change limits, sensor calibration, expected sample interval, and
Excel date system. Unknown profile keys are an error, not silently
ignored. Command-line flags override profile values.

Input formats: delimited text, JSON Lines, JSON array, and XML, detected
from extension and content or forced with `--input-format`. Nested JSON
objects flatten by dotted key; a record carrying fields the first record
did not declare quarantines as schema drift (`EXTRA_FIELDS`) instead of
dropping data silently. Output formats: JSON Lines, CSV, SQLite, and Parquet
(`--format sqlite --out clean.db`). With `--state state.db`, reprocessing
the same export is idempotent: identical clean rows quarantine as
`DUPLICATE_ALREADY_PROCESSED` instead of duplicating downstream.

Plant context travels with the data. A profile `asset_path` such as
`Plant/Line3/Compressor1` stamps every clean row, and the audit reports
a per-asset data-quality score: accepted rows count full, repaired rows
count half, quarantined rows count zero. Audit findings are
hash-chained with SHA-256, so editing a finding after the fact breaks
the chain; `--verify-audit audit.json` recomputes it. PLC tick counters
unwrap across wraparound when a profile declares `tick_bits`, `tick_hz`,
and `tick_epoch`, and flatline detection can be suppressed while a
status column says the machine is stopped, because a stopped machine is
supposed to be flat.

Quarantine adjudication closes the human loop. Run once with
`--decisions-template decisions.json` to get a review entry for every
quarantine and nulled cell (see `examples/decisions_template.json`), fill
in an action for entries a human has reviewed, then rerun with
`--decisions decisions.json`. Actions include
`accept_with_locale:en-US`, `accept_with_timezone:<IANA name>`,
`accept_timestamp:<ISO 8601>`, `accept_value:<number>`, and
`confirm_quarantine`. A decision only applies when row, code, column,
and original text all match, so a changed input cannot inherit a
decision made about different data; unmatched decisions report as
`DECISION_NOT_APPLIED`, and applied ones are counted in the audit.

MQTT output publishes clean rows, quarantine findings, and a retained
audit summary: `--mqtt-host broker --mqtt-prefix plant/line3` for JSON
topics, or `--mqtt-mode sparkplug --mqtt-group Plant --mqtt-node line3`
for Sparkplug B NBIRTH/NDATA with an NDEATH last will. The client is a
minimal MQTT 3.1.1 publisher written on the standard library, with
optional TLS; credentials come from the `MQTT_USERNAME` and
`MQTT_PASSWORD` environment variables, never from arguments or
profiles. Publishing survives a broker outage: reconnect with backoff,
QoS 1 redelivery with the DUP flag, and an optional SQLite spool
(`--mqtt-spool`) that queues rows during the outage and flushes them on
reconnect. Sparkplug mode assigns metric aliases in the birth
certificate, publishes alias-only data, supports device birth and data
with `--mqtt-device`, and answers rebirth commands. The same client
runs live ingest in the other direction: `--mqtt-ingest-topic`
subscribes and processes JSON messages through the identical pipeline.
All of it is battle-tested against a real Mosquitto broker by
`tests/battle_mqtt.py`: delivery, retained audit, last will, auth
refusal, TLS, broker kill and restart with spool recovery, live ingest,
and 10,000 QoS 1 rows at roughly 10,000 messages per second.

Output on the bundled hostile export (semicolon-delimited, decimal commas,
epoch milliseconds, a DST fold, an ambiguous date, a sentinel, a formula
injection attempt, and a ragged row):

```text
data rows:   11
accepted:    0
repaired:    8
quarantined: 3
audit:       audit.json
```

Accepted is 0 because every kept row needed imperial-to-metric unit
conversion. The 3 quarantined rows are the ambiguous date `03/04/2026`,
the daylight-saving fold `2026-11-01 01:30:00` in New York (that wall
time happened twice), and the ragged row with an extra field. Expected
outputs are committed at `examples/clean.jsonl` and `examples/audit.json`,
and a walkthrough video is linked from the submission.

Clean output is JSON Lines by default, or CSV with `--format csv`. CSV
output escapes spreadsheet formula injection: a status cell reading
`=cmd|' /C calc'!A0` is written as `'=cmd|' /C calc'!A0`, so opening the
clean file in a spreadsheet cannot execute it.

## Test it

One command, no test framework to install:

```bash
python3 -m unittest discover -s tests
```

134 tests cover the edge cases named below, plus 2 invariants that matter
more than any single case: mutated-garbage and random-byte inputs never
crash and always reconcile, and the clean CSV output re-ingests to a
byte-identical file.

## What it handles, by named rule

Timestamps (a bad timestamp quarantines the whole row, because telemetry
without a trustworthy time is not telemetry):

- ISO 8601 with `Z` or numeric offset, converted to UTC
  (`OFFSET_CONVERTED_TO_UTC`)
- Naive timestamps only with an explicit `--timezone`
  (`TIMEZONE_APPLIED`); without one they quarantine as
  `AMBIGUOUS_TIMEZONE` instead of assuming UTC or local time
- Daylight-saving gaps (`NONEXISTENT_LOCAL_TIME`) and folds
  (`AMBIGUOUS_LOCAL_TIME`) detected by round-trip through UTC
- Slash dates: ambiguous day/month order quarantines as
  `AMBIGUOUS_DATE` unless `--locale en-US`, `en-GB`, or `de-DE` settles
  it; a date that contradicts the locale quarantines as
  `DATE_LOCALE_MISMATCH` and is never swapped to make it fit
- AM/PM, year-first slash dates, date-only values (midnight only with an
  explicit timezone), sub-microsecond digits truncated by named rule
  (`SUBSECOND_TRUNCATED`), leap seconds and February 30 rejected
- Epoch values by digit count only: 10 digits seconds, 13 milliseconds,
  16 microseconds, 19 nanoseconds. Any other width quarantines as
  `AMBIGUOUS_EPOCH`
- Excel serial dates only when a profile or `--excel-date-system`
  declares the 1900 or 1904 system; serial 60 in the 1900 system
  quarantines as `EXCEL_FAKE_LEAP_DAY`, because February 29, 1900
  never occurred

Measurement cells (a bad cell is nulled and named; 1 bad sensor does not
kill the other sensors in the row):

- Decimal commas, thousands separators (comma, dot, or space), and the
  both-separators case where the last one is the decimal point
- `1,234` with no locale quarantines the cell as `AMBIGUOUS_NUMBER`,
  because it is 1234 in one convention and 1.234 in another
- Missing-data tokens (`NA`, `N/A`, `null`, `NaN`, `--`, `*`, `BAD`, and
  kin) become null with a `MISSING_VALUE` flag
- Numeric sentinels such as 9999 are nulled only when declared with
  `--sentinel 9999`. Undeclared, 9999 might be a real RPM, so it is kept
- Units in the header (`vibration (in/s)`, `temp_degc`), in the cell
  (`14.7 psi`), or declared in the profile, converted to canonical
  metric across velocity, temperature, pressure, power, torque,
  frequency, flow, length, mass, current, voltage, resistance, rpm,
  and percent. Profile calibration scale and offset apply after
  conversion, named as `CALIBRATION_APPLIED`. A cell whose unit dimension contradicts its column
  (`2.5 mm/s` in a pressure column) is nulled as `DIMENSION_MISMATCH`;
  an unknown unit is nulled as `UNKNOWN_UNIT`
- Underscore numbers, hex, malformed grouping, and overflow to infinity
  (`1e999`) are nulled as `INVALID_NUMBER` or `NON_FINITE_NUMBER`
- Genuine text (RUNNING, OPEN) is preserved verbatim

File and row structure:

- Delimiter auto-detection across comma, semicolon, tab, and pipe; a
  sample that fits 2 delimiters equally well is fatal
  (`AMBIGUOUS_DELIMITER`) unless `--delimiter` chooses
- UTF-8, UTF-8 BOM, UTF-16 and UTF-32 BOM (the Excel export), and a
  Latin-1 fallback that maps every byte and loses nothing
- NUL bytes or undecodable bytes null only their cell
  (`INVALID_ENCODING_OR_NUL`), with the raw bytes preserved
  base64-encoded in the audit for exact replay; a damaged timestamp
  cell still quarantines its row
- Quoted fields with embedded delimiters and newlines, duplicate
  headers renamed with a finding, blank and `#` comment lines counted
  separately from data rows, `--skip-rows` for export preambles
- Ragged rows: extra fields quarantine the row (they cannot be mapped
  without guessing), missing fields null the missing cells
- Duplicate timestamps, out-of-order timestamps, and 5-row flatlines
  (possible stuck sensor) are flagged and kept. Nothing is dropped,
  sorted, or smoothed silently
- With a declared sample interval, gaps flag as `SAMPLE_GAP` with an
  estimated missing count. Profile ranges and rate-of-change limits
  flag `OUT_OF_RANGE` and `RATE_OF_CHANGE` readings and keep them

## Exit codes

- `0`: input processed. Quarantined rows are data, not failure.
- `2`: fatal problem (empty input, no timestamp column, ambiguous
  delimiter, unreadable file, a field over the 1 MB limit). The audit
  file is still written whenever one was requested, and it still
  reconciles over the rows that were processed.

## Design decisions

- **Refuse, do not guess.** Ambiguity is a finding, not an inconvenience.
  Every refusal carries a stable reason code a judge, a test, or a
  downstream tool can assert on.
- **Deterministic audit.** No generated-at timestamp, no absolute paths,
  sorted reason counts. Same input and options produce byte-identical
  clean output and audit, so a result can be diffed and reproduced.
- **Streaming.** Rows are processed and written one at a time; memory
  grows only with the set of distinct timestamps used for duplicate
  detection. Stored findings are capped at 10,000 with a truncation
  count, while reason counts stay complete at any file size.
- **Standard library only, by choice.** Precision allows libraries, but
  a judge's clean checkout should run with zero installs. The test
  suite is `unittest` for the same reason.
- **Cell-level versus row-level failure.** A bad timestamp quarantines
  the row; a bad measurement nulls only that cell. Both are named in
  the audit with row, physical line, column, and original text.

## Known limitations, stated plainly

- Plain-language dates are accepted (`Dec 19, 2026 4:00 PM`,
  `19 December 2026 at 16:00`, weekday names cross-checked against
  the date), but the refusals stay: no year quarantines as
  `MISSING_YEAR`, a wrong weekday as `WEEKDAY_MISMATCH`, timezone
  abbreviations like EST as `AMBIGUOUS_TIMEZONE_ABBREV`, and relative
  dates (`yesterday`) need a profile `reference_date` so they never
  resolve against whenever the tool happens to run.
- Profiles are JSON, TOML, or YAML. The YAML parser covers the
  subset profiles use (nested maps, block and flow lists, scalars);
  anchors, tags, and multiline strings are a loud error, not a
  silent misread.
- Structured input streams, including JSON arrays. The first record
  declares the schema by default and later extra fields quarantine
  as schema drift; a profile `schema: union` buffers the input and
  keeps every field instead, trading memory for completeness.
- A legitimately occurring U+FFFD replacement character nulls its
  cell, the same as undecodable bytes, with raw bytes preserved.
- Parquet output is a minimal writer: flat schema, PLAIN encoding,
  no compression, one row group, verified by reading it back with
  pyarrow (`tests/battle_parquet.py`). Sparkplug birth carries
  engUnit and Quality metric properties, and `--mqtt-template`
  declares a TelemetryRow template with instance data.
- Named timezones use the system tz database through `zoneinfo`. On
  a Windows machine without tz data, `--timezone America/New_York`
  fails with a clear error; `--timezone UTC` and fixed offsets like
  `--timezone UTC-05:00` always work.
- With `--state`, duplicate-timestamp detection is disk-backed in
  SQLite and persists across runs; without it, it is in memory for
  the run.
- Flatline and out-of-order detection flag data; they do not judge
  it. Deciding whether a stuck sensor invalidates a shift is a
  human call, and the audit gives that human the evidence.

## Build notes

Built during the 72-hour window for the Precision lane, in staged
commits that show the build. No pre-existing project code was reused;
the tool is generic ingest logic and contains no proprietary
algorithms. Every behaviour claimed above is covered by the test
suite.
