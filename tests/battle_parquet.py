"""Battle test: read our Parquet output back with pyarrow.

Not a unit test.  Run with a python that has pyarrow installed:
    python3 tests/battle_parquet.py
pyarrow is a verification tool only, never a runtime dependency.
"""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from telemetry_autopsy.parquet_out import write_parquet


def main():
    import pyarrow.parquet as pq

    rows = [
        {"timestamp": "2026-12-19T04:00:00Z", "vibration_mm_s": 2.5,
         "count": 3, "running": True, "note": "bearing ΔT ok"},
        {"timestamp": "2026-12-19T04:05:00Z", "vibration_mm_s": None,
         "count": 4, "running": False, "note": None},
        {"timestamp": "2026-12-19T04:10:00Z", "vibration_mm_s": 2.7,
         "count": None, "running": None, "note": "flat"},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "clean.parquet")
        write_parquet(rows, path)
        table = pq.read_table(path)
        back = table.to_pylist()
        assert back == rows, f"round trip mismatch: {back}"
        print(table.schema)
        print("parquet round trip verified with pyarrow:",
              len(back), "rows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
