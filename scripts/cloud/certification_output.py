"""Validate sanitized certification markers emitted by the VM bootstrap."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

EXPECTED_DATA_COUNTS: dict[str, str | int] = {
    "run_id": "20260815T124735Z_51798c06",
    "countries": 50,
    "indicators": 50,
    "observations": 61_500,
    "wide_rows": 1_250,
    "metric_catalog_rows": 50,
    "min_year": 2000,
    "max_year": 2024,
}


class CertificationMarkerError(ValueError):
    """Raised when a certification marker is missing or invalid."""


def parse_data_counts_marker(line: str) -> dict[str, Any] | None:
    """Return a DATA_COUNTS object from prefixed or raw bootstrap output."""
    candidate = line.strip()
    log_prefix = "WB-TOOL-API: "
    if candidate.startswith(log_prefix):
        candidate = candidate.removeprefix(log_prefix)
    marker_prefix = "DATA_COUNTS "
    marker_index = candidate.find(marker_prefix)
    if marker_index < 0:
        return None
    candidate = candidate[marker_index:]
    try:
        payload = json.loads(candidate.removeprefix(marker_prefix))
    except json.JSONDecodeError as exc:
        raise CertificationMarkerError("DATA_COUNTS contains invalid JSON") from exc
    if not isinstance(payload, dict):
        raise CertificationMarkerError("DATA_COUNTS must contain a JSON object")
    return payload


def require_expected_data_counts(lines: Iterable[str]) -> dict[str, Any]:
    """Find the latest DATA_COUNTS marker and validate its complete payload."""
    records = [record for line in lines if (record := parse_data_counts_marker(line)) is not None]
    if not records:
        raise CertificationMarkerError("DATA_COUNTS marker was not found")
    record = records[-1]
    if set(record) != set(EXPECTED_DATA_COUNTS):
        raise CertificationMarkerError("DATA_COUNTS keys do not match the certification contract")
    mismatches = {
        key: {"expected": expected, "actual": record.get(key)}
        for key, expected in EXPECTED_DATA_COUNTS.items()
        if record.get(key) != expected
    }
    if mismatches:
        raise CertificationMarkerError(
            "DATA_COUNTS values do not match the certification contract: "
            + json.dumps(mismatches, sort_keys=True, separators=(",", ":"))
        )
    return record


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "input",
        nargs="?",
        type=Path,
        help="Sanitized serial-marker file; reads standard input when omitted.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    lines = args.input.read_text(encoding="utf-8").splitlines() if args.input else sys.stdin
    try:
        record = require_expected_data_counts(lines)
    except (CertificationMarkerError, OSError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    print("DATA_COUNTS " + json.dumps(record, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
