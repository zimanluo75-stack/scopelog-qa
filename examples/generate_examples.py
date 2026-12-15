"""Write reproducible, fabricated CSV examples. Does not read any input data."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path


EXAMPLES = {
    "regular_seconds.csv": (",", "time_s", [f"{i / 100:.2f}" for i in range(12)]),
    "gaps_ms_semicolon.csv": (";", "timestamp_ms", [0, 10, 20, 30, 40, 90, 100, 110, 120]),
    "invalid_order.csv": (",", "timestamp_ms", [0, 10, 10, "", 5, 15, 25, 35, 45]),
}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for name, (delimiter, header, times) in EXAMPLES.items():
        with (args.output_dir / name).open("w", newline="", encoding="utf-8") as target:
            writer = csv.writer(target, delimiter=delimiter, lineterminator="\n")
            writer.writerow((header, "synthetic_signal"))
            writer.writerows((time, (3 * n) % 11) for n, time in enumerate(times))


if __name__ == "__main__":
    main()
