from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scopelog_qa import InputError, Settings, audit


ROOT = Path(__file__).resolve().parents[1]


class AuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name, "case.csv")

    def check(self, text: str, **kwargs: object) -> dict:
        self.path.write_bytes(text.encode("utf-8"))
        return audit(self.path, Settings(**kwargs))

    def test_regular_and_estimated_rate(self) -> None:
        report = self.check("time_s,sig\n0,1\n0.02,2\n0.04,3\n0.06,4\n0.08,5\n")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["timing"]["median_candidate_hz"], 50.0)
        self.assertEqual(report["timing"]["reference_source"], "median")
        self.assertEqual(report["timing"]["within_reference_fraction"], 1.0)
        self.assertTrue(report["records"]["valid_subsequence_strictly_increasing"])

    def test_semicolon_gap_and_no_dropped_packet_claim(self) -> None:
        report = self.check("timestamp_ms;x\n0;1\n10;1\n20;1\n30;1\n70;2\n80;2\n90;2\n")
        self.assertEqual(report["csv"]["delimiter"], ";")
        self.assertEqual(report["timing"]["median_candidate_hz"], 100)
        self.assertEqual(report["counts_by_code"], {"long_interval": 1})
        issue = report["issues"][0]
        self.assertEqual((issue["previous_line"], issue["line"]), (5, 6))
        self.assertEqual(issue["interval_s"], .04)
        self.assertIn("do not establish", report["limitation"])

    def test_decimal_comma_with_semicolon(self) -> None:
        report = self.check("timestamp_s;label\n0,00;A\n0,01;B\n0,02;C\n0,03;D", decimal_mark="comma")
        self.assertEqual(report["timing"]["median_candidate_hz"], 100)
        self.assertEqual(report["status"], "ok")

    def test_bom_windows_newline_and_quoted_note(self) -> None:
        report = self.check('\ufeff"Time (ms)","note"\r\n0,"comma, here"\r\n10,A\r\n20,B\r\n30,C\r\n')
        self.assertEqual(report["csv"]["timestamp_column"], "Time (ms)")
        self.assertEqual(report["status"], "ok")

    def test_select_prefixed_channel_and_explicit_unit(self) -> None:
        report = self.check("timestamp_sampling;x;timestamp_SOGI\n0;1;0\n6;1;5\n15;1;10\n20;0;15\n",
                            timestamp="timestamp_SOGI", unit="ms")
        self.assertEqual(report["timing"]["median_candidate_hz"], 200)
        self.assertEqual(report["csv"]["timestamp_column_number"], 3)

    def test_requires_choice_with_multiple_timestamp_columns(self) -> None:
        with self.assertRaisesRegex(InputError, "ambiguous timestamp"):
            self.check("time_s,timestamp_ms\n0,0\n")

    def test_requires_timestamp_unit_when_no_suffix(self) -> None:
        with self.assertRaisesRegex(InputError, "unit not specified"):
            self.check("timestamp,x\n10,1\n20,2\n")

    def test_no_assumption_for_unknown_header(self) -> None:
        with self.assertRaisesRegex(InputError, "no recognizable timestamp"):
            self.check("x,y\n10,1\n20,2\n")

    def test_invalid_records_break_interval_adjacency_but_not_order_check(self) -> None:
        report = self.check('time_ms,x\n0,A\n10,B\n10,C\n,D\n9,E\n20,F\n30,G\n40,H')
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["counts_by_code"]["duplicate_timestamp"], 1)
        self.assertEqual(report["counts_by_code"]["backward_timestamp"], 1)
        self.assertEqual(report["counts_by_code"]["invalid_timestamp"], 1)
        backward = next(issue for issue in report["issues"] if issue["code"] == "backward_timestamp")
        self.assertFalse(backward["adjacent_records"])
        self.assertEqual(report["timing"]["positive_adjacent_intervals"], 4)

    def test_nan_infinity_and_unrepresentable_exponent(self) -> None:
        report = self.check("time_s,x\nNaN,1\ninf,2\n9e9999999999999999999999,3\n0,4\n")
        self.assertEqual(report["counts_by_code"]["invalid_timestamp"], 3)
        self.assertEqual(report["records"]["valid_timestamps"], 1)

    def test_epoch_nanoseconds_keep_small_differences(self) -> None:
        base = 1_801_234_567_012_345_678
        report = self.check("timestamp_ns,x\n" + "\n".join(f"{base + i},X" for i in range(6)))
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["timing"]["median_interval_s"], 1e-9)
        self.assertEqual(report["timing"]["median_candidate_hz"], 1e9)

    def test_expected_rate_independent_of_observed_estimate(self) -> None:
        report = self.check("time_ms,x\n0,A\n10,B\n20,C\n30,D\n40,E", expected_hz=Decimal(200))
        self.assertEqual(report["status"], "warning")
        self.assertEqual(report["timing"]["median_candidate_hz"], 100)
        self.assertEqual(report["timing"]["reference_source"], "expected")
        self.assertEqual(report["counts_by_code"]["long_interval"], 4)
        self.assertEqual(report["timing"]["reference_agreement"], "weak")

    def test_short_interval_and_off_reference_interval_are_distinct(self) -> None:
        report = self.check("time_ms,x\n0,A\n8,A\n18,A\n30,A\n40,A\n50,A\n60,A\n",
                            expected_hz=Decimal(100))
        self.assertEqual(report["counts_by_code"]["short_interval"], 1)
        self.assertEqual(report["counts_by_code"]["off_reference_interval"], 1)
        self.assertNotIn("long_interval", report["counts_by_code"])

    def test_absolute_tolerance_is_a_floor(self) -> None:
        report = self.check("time_ms,x\n0,A\n9,A\n20,A\n30,A\n40,A\n",
                            expected_hz=Decimal(100), abs_tol_s=Decimal("0.001"))
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["timing"]["reference_tolerance_s"], .001)

    def test_row_width_does_not_fabricate_gap(self) -> None:
        report = self.check("time_ms,x\n0,A\n10,A\n20,too,many\n30,A\n40,A\n50,A\n")
        self.assertEqual(report["counts_by_code"]["row_width"], 1)
        self.assertNotIn("long_interval", report["counts_by_code"])
        self.assertEqual(report["timing"]["positive_adjacent_intervals"], 3)

    def test_multiline_fields_use_physical_line_numbers(self) -> None:
        report = self.check('time_ms,notes\n0,"first\nsecond"\n10,x\n20,x\n30,x\n70,x\n80,x\n90,x\n')
        self.assertEqual(report["issues"][0]["line"], 7)
        self.assertEqual(report["issues"][0]["previous_line"], 6)

    def test_invalid_quoted_csv_is_fatal_input_error(self) -> None:
        with self.assertRaisesRegex(InputError, "malformed CSV near line 3"):
            self.check('time_s,name\n0,a\n1,"never closed\n')

    def test_too_few_intervals_does_not_report_nominal_rate(self) -> None:
        report = self.check("time_s\n0\n1\n2\n")
        self.assertIsNone(report["timing"]["median_candidate_hz"])
        self.assertIsNone(report["timing"]["reference_period_s"])
        self.assertEqual(report["timing"]["reference_agreement"], "insufficient")

    def test_blank_lines_skip_but_delimited_empty_rows_are_invalid(self) -> None:
        report = self.check("time_ms;x\n0;A\n\n10;B\n;\n30;C\n40;D\n50;E\n")
        self.assertEqual(report["records"]["data_rows"], 6)
        self.assertEqual(report["records"]["invalid_rows"], 1)
        self.assertEqual(report["timing"]["positive_adjacent_intervals"], 3)

    def test_max_issue_examples_does_not_truncate_counts(self) -> None:
        report = self.check("time_s,x\n0,x\n0,x\n0,x\n0,x\n", max_issues=1)
        self.assertEqual(report["errors"], 3)
        self.assertEqual(len(report["issues"]), 1)
        self.assertEqual(report["omitted_issue_examples"], report["errors"] + report["warnings"] - 1)

    def test_explicit_delimiter_and_timestamp(self) -> None:
        report = self.check("t;value\n0;0\n1;1\n2;2\n3;3\n", delimiter="semicolon", unit="s", timestamp="t")
        self.assertEqual(report["csv"]["delimiter_source"], "explicit")
        self.assertEqual(report["timing"]["median_candidate_hz"], 1)

    def test_invalid_configuration(self) -> None:
        with self.assertRaisesRegex(InputError, "positive"):
            self.check("time_s,x\n0,x\n", expected_hz=Decimal(0))


class CliTests(unittest.TestCase):
    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", "scopelog_qa", *args],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False,
        )

    def test_three_example_exit_codes(self) -> None:
        for example, expected in (("regular_seconds.csv", 0), ("gaps_ms_semicolon.csv", 1),
                                  ("invalid_order.csv", 2)):
            with self.subTest(example=example):
                result = self.run_cli(f"examples/{example}", "--json")
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assertEqual(json.loads(result.stdout)["schema_version"], 1)

    def test_plain_text_cli(self) -> None:
        result = self.run_cli("examples/regular_seconds.csv")
        self.assertEqual(result.returncode, 0)
        self.assertIn("Median-based candidate: 100 Hz", result.stdout)

    def test_missing_file_has_clean_error(self) -> None:
        result = self.run_cli("examples/not-a-file.csv", "--json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("input_error", json.loads(result.stdout))
        self.assertNotIn("Traceback", result.stderr)

    def test_generator_reproduces_checked_in_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            subprocess.run([sys.executable, "-B", "examples/generate_examples.py", "--output-dir", tmpdir],
                           cwd=ROOT, check=True)
            names = ("regular_seconds.csv", "gaps_ms_semicolon.csv", "invalid_order.csv")
            for filename in names:
                self.assertEqual(Path(tmpdir, filename).read_bytes(), (ROOT / "examples" / filename).read_bytes())


if __name__ == "__main__":
    unittest.main()
