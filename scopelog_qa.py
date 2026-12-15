"""ScopeLog QA: check CSV timing without modifying data or assuming uniform samples."""

from __future__ import annotations

import argparse
from collections import Counter
import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
import json
from pathlib import Path
import re
from statistics import median
import sys
from typing import Iterator, Sequence, TextIO

__version__ = "0.1.0"
SCHEMA_VERSION = 1
UNITS = {"s": 0, "ms": -3, "us": -6, "ns": -9}
DELIMITERS = {"comma": ",", "semicolon": ";", ",": ",", ";": ";"}
UNIT_SUFFIX = re.compile(r"(?:[_ ](ms|us|[μµ]s|ns|s)|\[(ms|us|[μµ]s|ns|s)\]|\((ms|us|[μµ]s|ns|s)\))$")
NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
MIN_INTERVALS = 3
SUPPORT_THRESHOLD = Decimal("0.8")
LIMITATION = "Timestamp gaps alone do not establish dropped samples or packets."


class InputError(ValueError):
    """An input cannot be audited safely with the given options."""


@dataclass(frozen=True)
class Settings:
    timestamp: str | None = None
    unit: str = "auto"
    delimiter: str = "auto"
    encoding: str = "utf-8-sig"
    decimal_mark: str = "dot"
    expected_hz: Decimal | None = None
    jitter_rel: Decimal = Decimal("0.05")
    abs_tol_s: Decimal = Decimal("0")
    gap_factor: Decimal = Decimal("1.5")
    max_issues: int = 20


@dataclass(frozen=True)
class Interval:
    previous_line: int
    line: int
    seconds: Decimal


class Findings:
    """Keep operation-wide counts plus a bounded number of examples per severity."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.counts: Counter[str] = Counter()
        self.totals: Counter[str] = Counter()
        self.examples: dict[str, list[dict]] = {"error": [], "warning": []}

    def add(self, severity: str, code: str, message: str, **context: object) -> None:
        self.counts[code] += 1
        self.totals[severity] += 1
        examples = self.examples[severity]
        line = context.get("line")
        if len(examples) < self.limit:
            examples.append({"severity": severity, "code": code, "message": message, **context})
        elif self.limit and isinstance(line, int):
            # The timing pass runs after parsing. Keep the earliest locations
            # rather than systematically favouring issues detected in pass 1.
            last = max(range(len(examples)), key=lambda i: examples[i].get("line", float("inf")))
            if line < examples[last].get("line", float("inf")):
                examples[last] = {"severity": severity, "code": code, "message": message, **context}

    def details(self) -> list[dict]:
        errors = sorted(self.examples["error"], key=lambda e: e.get("line", float("inf")))
        warnings = sorted(self.examples["warning"], key=lambda e: e.get("line", float("inf")))
        return (errors + warnings)[: self.limit]


def parse_decimal(token: str, decimal_mark: str = "dot") -> Decimal:
    token = token.strip()
    if decimal_mark == "comma":
        if "." in token:
            raise ValueError("decimal mark is comma, not dot")
        token = token.replace(",", ".")
    if len(token) > 80 or not NUMBER.fullmatch(token):
        raise ValueError("expected a finite decimal number")
    try:
        value = Decimal(token)
    except InvalidOperation as exc:
        raise ValueError("decimal exponent is outside the supported range") from exc
    if len(value.as_tuple().digits) > 35 or (value and abs(value.adjusted()) > 35):
        raise ValueError("timestamp magnitude or precision is outside the supported range")
    return value if value else Decimal(0)


def maybe_number(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def records(stream: TextIO, delimiter: str) -> Iterator[tuple[int, list[str]]]:
    reader = csv.reader(stream, delimiter=delimiter, strict=True)
    while True:
        line = reader.line_num + 1
        try:
            row = next(reader)
        except StopIteration:
            return
        except csv.Error as exc:
            raise InputError(f"malformed CSV near line {line}: {exc}") from exc
        # Skip blank physical lines, not strings of empty delimited fields.
        if not row or (len(row) == 1 and not row[0].strip()):
            # An explicitly quoted empty record in a one-column file is
            # meaningful (a missing timestamp). Physical blank lines are [].
            if row == [""]:
                yield line, row
            continue
        yield line, row


def normalized(field: str) -> str:
    return field.strip().lstrip("\ufeff").strip().casefold()


def header_unit(field: str) -> str | None:
    match = UNIT_SUFFIX.search(normalized(field))
    if match:
        suffix = next(part for part in match.groups() if part)
        return "us" if suffix in {"μs", "µs"} else suffix
    return None


def looks_like_time(field: str) -> bool:
    label = UNIT_SUFFIX.sub("", normalized(field)).strip()
    return label in {"time", "timestamp", "t", "时间", "时间戳"} or label.startswith("timestamp_")


def candidates(fields: list[str], override: str | None) -> list[int]:
    if override is None:
        return [index for index, field in enumerate(fields) if looks_like_time(field)]
    exact = [index for index, field in enumerate(fields) if field.strip().lstrip("\ufeff").strip() == override]
    if exact:
        return exact
    return [index for index, field in enumerate(fields) if normalized(field) == normalized(override)]


def read_delimiter(stream: TextIO, settings: Settings) -> tuple[str, str]:
    """Use the header, not the numeric contents, to disambiguate CSV separators."""
    if settings.delimiter != "auto":
        if settings.delimiter not in DELIMITERS:
            raise InputError("unknown delimiter")
        return DELIMITERS[settings.delimiter], "explicit"

    try_headers: list[tuple[tuple[bool, bool], str, list[str]]] = []
    for delimiter in (",", ";"):
        stream.seek(0)
        try:
            _, fields = next(records(stream, delimiter))
        except (StopIteration, InputError):
            continue
        timely = bool(candidates(fields, settings.timestamp))
        try_headers.append(((timely, len(fields) > 1), delimiter, fields))
    stream.seek(0)
    if not try_headers:
        raise InputError("no readable CSV header")
    best = max(score for score, _, _ in try_headers)
    winners = [(delimiter, fields) for score, delimiter, fields in try_headers if score == best]
    if len(winners) == 1:
        return winners[0][0], "header"
    if len(winners[0][1]) == 1 and winners[0][1] == winners[1][1]:
        return ",", "single_column"
    raise InputError("ambiguous CSV delimiter; use --delimiter comma or semicolon")


def select_timestamp(header: list[str], settings: Settings) -> tuple[int, str, str]:
    matches = candidates(header, settings.timestamp)
    if not matches:
        detail = f"requested column {settings.timestamp!r} was not found" if settings.timestamp else \
            "no recognizable timestamp column; use --timestamp COLUMN"
        raise InputError(detail)
    if len(matches) != 1:
        labels = ", ".join(f"{header[i]!r} (#{i + 1})" for i in matches[:8])
        raise InputError(f"ambiguous timestamp column: {labels}; choose a unique header via --timestamp")
    index = matches[0]
    field = header[index].strip().lstrip("\ufeff").strip()
    unit = header_unit(field) if settings.unit == "auto" else settings.unit
    if unit not in UNITS:
        raise InputError("timestamp unit not specified in the header; set --unit s, ms, us, or ns")
    return index, field, unit


def quantile(sorted_values: list[Decimal], fraction: Decimal) -> Decimal:
    rank = (len(sorted_values) - 1) * fraction
    base = int(rank)
    end = min(base + 1, len(sorted_values) - 1)
    return sorted_values[base] + (rank - base) * (sorted_values[end] - sorted_values[base])


def timing_summary(intervals: list[Interval], settings: Settings, findings: Findings) -> dict:
    durations = sorted(interval.seconds for interval in intervals)
    enough = len(durations) >= MIN_INTERVALS
    center = median(durations) if durations else None
    mad = median(abs(v - center) for v in durations) if center is not None else None
    estimate = 1 / center if enough and center else None
    expected_period = 1 / settings.expected_hz if settings.expected_hz else None
    reference = expected_period if expected_period is not None else (center if enough else None)
    reference_source = "expected" if expected_period is not None else ("median" if reference is not None else None)
    tolerance = max(settings.abs_tol_s, settings.jitter_rel * reference) if reference is not None else None
    in_tolerance = 0
    if not enough:
        findings.add("warning", "few_intervals", f"Need at least {MIN_INTERVALS} positive adjacent intervals for a median-based rate estimate.")
    if reference is not None and tolerance is not None:
        for interval in intervals:
            observed = interval.seconds
            difference = observed - reference
            if abs(difference) <= tolerance:
                in_tolerance += 1
                continue
            context = {
                "line": interval.line, "previous_line": interval.previous_line,
                "interval_s": float(observed), "ratio_to_reference": float(observed / reference),
            }
            if difference < 0:
                findings.add("warning", "short_interval", "Observed interval is shorter than the tolerance band.", **context)
            elif observed >= reference * settings.gap_factor:
                findings.add("warning", "long_interval", "Observed gap exceeds the configured ratio and tolerance.", **context)
            else:
                findings.add("warning", "off_reference_interval", "Observed interval is above tolerance but below the gap ratio.", **context)
    support = Decimal(in_tolerance) / len(durations) if durations and reference is not None else None
    if enough and support is not None and support < SUPPORT_THRESHOLD:
        findings.add("warning", "weak_reference_support", "Fewer than 80% of positive adjacent intervals are within the reference band.")
    agreement = "insufficient" if not enough else ("weak" if support is not None and support < SUPPORT_THRESHOLD else "supported")
    return {
        "positive_adjacent_intervals": len(intervals),
        "min_interval_s": maybe_number(durations[0]) if durations else None,
        "p05_interval_s": maybe_number(quantile(durations, Decimal("0.05"))) if durations else None,
        "median_interval_s": maybe_number(center),
        "p95_interval_s": maybe_number(quantile(durations, Decimal("0.95"))) if durations else None,
        "max_interval_s": maybe_number(durations[-1]) if durations else None,
        "mad_interval_s": maybe_number(mad),
        "median_candidate_hz": maybe_number(estimate),
        "expected_hz": maybe_number(settings.expected_hz),
        "reference_source": reference_source,
        "reference_period_s": maybe_number(reference),
        "reference_tolerance_s": maybe_number(tolerance),
        "within_reference_fraction": maybe_number(support),
        "reference_agreement": agreement,
    }


def validate_settings(settings: Settings) -> None:
    if settings.max_issues < 0:
        raise InputError("--max-issues must be non-negative")
    if settings.expected_hz is not None and (not settings.expected_hz.is_finite() or settings.expected_hz <= 0):
        raise InputError("--expected-hz must be positive")
    if not settings.gap_factor.is_finite() or settings.gap_factor <= 1:
        raise InputError("--gap-factor must be greater than 1")
    if not settings.jitter_rel.is_finite() or not 0 <= settings.jitter_rel < 1:
        raise InputError("--jitter-rel must be in [0, 1)")
    if not settings.abs_tol_s.is_finite() or settings.abs_tol_s < 0:
        raise InputError("--abs-tol-s must be non-negative")
    if settings.decimal_mark not in {"dot", "comma"}:
        raise InputError("unsupported decimal mark")


def audit(path: str | Path, settings: Settings = Settings()) -> dict:
    """Read one local CSV, returning a versioned JSON-compatible report."""
    validate_settings(settings)
    findings = Findings(settings.max_issues)
    intervals: list[Interval] = []
    with localcontext() as ctx, open(path, encoding=settings.encoding, newline="") as source:
        # Preserve differences of large epoch timestamps before conversion to float.
        ctx.prec = 128
        delimiter, delimiter_source = read_delimiter(source, settings)
        rows = records(source, delimiter)
        try:
            header_line, header = next(rows)
        except StopIteration as exc:
            raise InputError("no CSV header") from exc
        column, field, unit = select_timestamp(header, settings)
        previous: tuple[int, Decimal] | None = None
        adjacent = False
        data_rows = valid = invalid = adjacent_pairs = 0
        for line, fields in rows:
            data_rows += 1
            if len(fields) != len(header):
                findings.add("error", "row_width", f"Expected {len(header)} fields, found {len(fields)}.", line=line)
                invalid += 1
                adjacent = False
                continue
            try:
                current = parse_decimal(fields[column], settings.decimal_mark).scaleb(UNITS[unit])
            except ValueError as exc:
                findings.add("error", "invalid_timestamp", str(exc), line=line)
                invalid += 1
                adjacent = False
                continue
            valid += 1
            if previous is not None:
                previous_line, previous_value = previous
                if adjacent:
                    adjacent_pairs += 1
                delta = current - previous_value
                if delta <= 0:
                    code = "duplicate_timestamp" if delta == 0 else "backward_timestamp"
                    message = "Timestamp repeated." if delta == 0 else "Timestamp went backwards."
                    findings.add("error", code, message, line=line, previous_line=previous_line,
                                 interval_s=float(delta), adjacent_records=adjacent)
                elif adjacent:
                    intervals.append(Interval(previous_line, line, delta))
            previous, adjacent = (line, current), True
        if not valid:
            findings.add("error", "no_valid_timestamps", "No valid numeric timestamps found.")
        timing = timing_summary(intervals, settings, findings)

    comparison_errors = findings.counts["duplicate_timestamp"] + findings.counts["backward_timestamp"]
    errors, warnings = findings.totals["error"], findings.totals["warning"]
    status = "error" if errors else ("warning" if warnings else "ok")
    details = findings.details()
    return {
        "schema_version": SCHEMA_VERSION, "file": str(path), "status": status,
        "csv": {
            "delimiter": delimiter, "delimiter_source": delimiter_source,
            "timestamp_column": field, "timestamp_column_number": column + 1,
            "timestamp_unit": unit, "decimal_mark": settings.decimal_mark, "header_line": header_line,
        },
        "records": {
            "data_rows": data_rows, "valid_timestamps": valid, "invalid_rows": invalid,
            "adjacent_valid_pairs": adjacent_pairs,
            "valid_subsequence_strictly_increasing": comparison_errors == 0 if valid >= 2 else None,
        },
        "timing": timing,
        "thresholds": {
            "jitter_rel": float(settings.jitter_rel), "abs_tol_s": float(settings.abs_tol_s),
            "gap_factor": float(settings.gap_factor),
        },
        "errors": errors, "warnings": warnings,
        "counts_by_code": dict(sorted(findings.counts.items())),
        "issues": details, "omitted_issue_examples": errors + warnings - len(details),
        "limitation": LIMITATION,
    }


def format_number(value: float | None, unit: str = "") -> str:
    return "n/a" if value is None else f"{value:.8g}{unit}"


def format_text(report: dict) -> str:
    csv_info, records_info, timing = report["csv"], report["records"], report["timing"]
    order = records_info["valid_subsequence_strictly_increasing"]
    order_text = "yes" if order else ("no" if order is False else "undetermined")
    lines = [
        f"ScopeLog QA: {report['status'].upper()} — {report['file']}",
        f"Timestamp: {csv_info['timestamp_column']} [{csv_info['timestamp_unit']}]; "
        f"CSV delimiter {csv_info['delimiter']!r} ({csv_info['delimiter_source']})",
        f"Data rows: {records_info['data_rows']}; valid: {records_info['valid_timestamps']}; "
        f"invalid: {records_info['invalid_rows']}; valid subsequence strictly increasing: {order_text}",
        f"Positive adjacent intervals: {timing['positive_adjacent_intervals']}; "
        f"median {format_number(timing['median_interval_s'], ' s')}; "
        f"min {format_number(timing['min_interval_s'], ' s')}; "
        f"max {format_number(timing['max_interval_s'], ' s')}; "
        f"MAD {format_number(timing['mad_interval_s'], ' s')}",
        f"Median-based candidate: {format_number(timing['median_candidate_hz'], ' Hz')}; "
        f"expected: {format_number(timing['expected_hz'], ' Hz')}; "
        f"reference agreement: {timing['reference_agreement']} "
        f"(within tolerance: {format_number(None if timing['within_reference_fraction'] is None else 100 * timing['within_reference_fraction'], '%')})",
        f"{report['errors']} error(s), {report['warnings']} warning(s).",
    ]
    for issue in report["issues"]:
        location = f"line {issue['line']}: " if "line" in issue else ""
        interval = f" (Δt={issue['interval_s']:.8g} s, prior line {issue['previous_line']})" \
            if "interval_s" in issue else ""
        lines.append(f"  {issue['severity']} [{issue['code']}] {location}{issue['message']}{interval}")
    if report["omitted_issue_examples"]:
        lines.append(f"  {report['omitted_issue_examples']} additional issue example(s) omitted; counts are complete.")
    lines.append(report["limitation"])
    return "\n".join(lines)


def decimal_arg(token: str) -> Decimal:
    try:
        return parse_decimal(token)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path, help="local CSV file")
    parser.add_argument("--timestamp", "--time-column", "-c", help="timestamp header, required if ambiguous")
    parser.add_argument("--unit", choices=("auto", *UNITS), default="auto", help="timestamp unit (auto requires a suffix)")
    parser.add_argument("--delimiter", choices=("auto", *DELIMITERS), default="auto")
    parser.add_argument("--encoding", default="utf-8-sig", help="text encoding (default: UTF-8, optional BOM)")
    parser.add_argument("--decimal-mark", choices=("dot", "comma"), default="dot")
    parser.add_argument("--expected-hz", type=decimal_arg, help="independent nominal rate to check; never replaces the observed estimate")
    parser.add_argument("--jitter-rel", type=decimal_arg, default=Settings.jitter_rel, help="relative tolerance fraction (default .05)")
    parser.add_argument("--abs-tol-s", type=decimal_arg, default=Settings.abs_tol_s, help="absolute tolerance floor in seconds (default 0)")
    parser.add_argument("--gap-factor", type=decimal_arg, default=Settings.gap_factor, help="minimum interval/reference ratio for a long gap (default 1.5)")
    parser.add_argument("--max-issues", type=int, default=Settings.max_issues, help="max example rows to print; totals are unaffected (default 20)")
    parser.add_argument("--json", action="store_true", help="emit one JSON document instead of text")
    parser.add_argument("--version", action="version", version=f"ScopeLog QA {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = cli_parser()
    args = parser.parse_args(argv)
    options = Settings(**{name: getattr(args, name) for name in Settings.__dataclass_fields__})
    try:
        report = audit(args.file, options)
    except (InputError, LookupError, OSError, UnicodeError) as exc:
        if args.json:
            print(json.dumps({"schema_version": SCHEMA_VERSION, "file": str(args.file),
                              "status": "error", "input_error": str(exc), "limitation": LIMITATION},
                             ensure_ascii=True, allow_nan=False, indent=2))
        else:
            print(f"ScopeLog QA: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=True, allow_nan=False, indent=2))
    else:
        # Text remains usable on consoles that cannot display every Unicode glyph.
        output = format_text(report)
        try:
            print(output)
        except UnicodeEncodeError:
            encoding = sys.stdout.encoding or "utf-8"
            print(output.encode(encoding, errors="backslashreplace").decode(encoding))
    return {"ok": 0, "warning": 1, "error": 2}[report["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
