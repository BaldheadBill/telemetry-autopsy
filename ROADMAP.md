# Roadmap: from contest tool to plant tool

The contest version proves one idea: ingest that refuses to guess, with a
provenance ledger that reconciles. Real plants need more than that. This
roadmap defeats each stated limitation in the README, in the order that
adds usefulness fastest without breaking the never-guess rule.

## Phase A: widen the front door (built, v0.2.0)

1. **Plant profiles.** A small config file per site or line declaring
   timezone, locale, delimiter, sentinel values, column mapping, declared
   units, expected sample interval, and physical ranges. Today those are
   command-line flags repeated every run. A profile makes the tool
   repeatable by a technician, versionable in git, and reviewable when a
   plant changes its export format. Every profile decision is still
   explicit; nothing becomes a guess.
2. **More input formats.** JSON Lines and JSON arrays (streaming, nested
   tag objects flattened by named rule), XML historian exports, and Excel
   workbooks. Excel serial dates only behind an explicit profile setting
   that names the 1900 or 1904 date system, including the fake
   February 29, 1900 bug. Natural-language dates stay refused; a profile
   may declare an exact `strptime` format instead.
3. **Full unit registry.** Data-driven dimensional analysis covering the
   SI system and compound units (kW, Nm, m3/h, gpm, and kin), plus
   per-sensor calibration scale and offset from the profile. Unknown
   units still null the cell; the registry just knows far more units.
4. **Raw-byte forensics.** Decode with surrogateescape so one bad byte
   nulls one cell instead of quarantining the row, and store the original
   bytes of quarantined rows base64-encoded in the audit. A quarantined
   row can then be replayed exactly after the cause is understood. A
   legitimate U+FFFD in the source stops being collateral damage.
5. **Gap and plausibility checks.** With an expected sample interval in
   the profile, missing samples become named findings. Physical range
   and rate-of-change limits per column flag impossible readings (a
   bearing at 900 degC, vibration jumping 100x in one sample) without
   deleting them.

## Phase B: make it operational (built in v0.3.0 except Parquet, CMMS webhook, hash-chained ledger, and packaging; MQTT/Sparkplug wire-tested locally, not yet against a production broker)

6. **Quarantine adjudication.** An HTML report where a human reviews
   quarantined rows and records a decision. The decision becomes a
   profile rule, so the same ambiguity is settled explicitly next run
   instead of being re-litigated or, worse, auto-guessed. This is the
   learning loop that keeps the never-guess rule affordable at scale.
7. **Stateful, idempotent reprocessing.** A local SQLite state store
   holding seen-timestamp hashes, watermarks, and run history. Re-running
   yesterday's export produces no duplicates downstream. Duplicate
   detection stops being an in-memory set, which also defeats the
   memory limitation on very large files.
8. **Outputs plants actually consume.** Parquet and SQLite for analysis,
   clean and quarantine streams published to MQTT (including Sparkplug B)
   for Litmus Edge and similar platforms, and a CMMS webhook when
   quarantine rate or a flatline crosses a threshold. The audit ledger
   travels with the data, hash-chained so a later edit is detectable.
9. **Packaging.** A Windows installer with the tz database bundled
   (defeating the zoneinfo-on-Windows limitation), a Docker image, and
   CI running the hostile corpus plus property-based fuzzing on every
   commit. The contest build stays standard-library only; the product
   build may depend on tzdata and a unit library where that buys
   correctness.

## Phase C: live plant data (months)

10. **Streaming ingest.** OPC UA, Modbus TCP, and MQTT subscriptions
    feeding the same ledger engine, with PLC tick-counter unwrap,
    wraparound handling, and late-data policy declared in the profile.
    The batch tool and the live tool share one correctness core.
11. **Asset hierarchy.** Tag-name parsing (area, line, machine, sensor),
    wide-to-long reshaping for multi-asset exports, and per-asset data
    quality scores that trend over time. A plant manager sees which
    line's data is rotting before an analytics project fails on it.
12. **Context-aware flatlines.** A stuck reading only matters if the
    machine is running and sibling channels are moving. Cross-channel
    context turns a naive flatline flag into a defensible stuck-sensor
    finding.

## What does not change

- Ambiguity is refused or adjudicated by a human, never guessed by the
  tool. Profiles and adjudication move decisions to named humans and
  named rules.
- Every transformation keeps its reason code and original value.
- The reconciliation invariant holds at every phase:
  accepted + repaired + quarantined == data_rows, batch or streaming.
