import json
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from platform.reporting import write_session_report
from platform.redact import redact_data
from platform.testing import run_tests


class ManualSessionReportTests(unittest.TestCase):
    def test_structured_redaction_preserves_valid_json_and_hides_multiline_secret(self) -> None:
        secret = 'secret with "quotes"\nand newline'
        payload = {"issue": "Contains " + secret, "count": 1, "nested": [secret]}
        encoded = json.dumps(redact_data(payload, [secret]))
        self.assertNotIn("quotes", encoded)
        self.assertEqual(json.loads(encoded)["count"], 1)
        self.assertEqual(json.loads(encoded)["nested"], ["[redacted]"])

    def test_readable_reports_preserve_evidence_and_escape_untrusted_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = '<script>alert("test")</script>\nexpected 1, got 2\n'
            (root / "application.log").write_text(log, encoding="utf-8")
            (root / "003-source-copy.log").write_text("", encoding="utf-8")
            (root / "cleanup.json").write_text(json.dumps({"containers_remaining": [], "networks_remaining": [], "images_remaining": [], "errors": []}), encoding="utf-8")
            result = {"state": "ready", "detail": "Environment available", "images": {"sample:1": "sha256:example"},
                      "manual_results": [{"title": "<img src=x onerror=alert(1)>", "outcome": "failed", "notes": log}],
                      "endpoints": [{"name": "web", "url": "http://127.0.0.1:12345"}]}
            write_session_report(root, result, {"profile": {"start": ["python", "service.py"]}})
            page = (root / "report.html").read_text(encoding="utf-8")
            self.assertIn("No application tests were run automatically", page)
            self.assertIn("&lt;script&gt;", page)
            self.assertNotIn("<script>", page)
            self.assertNotIn("<img ", page)
            self.assertIn('href="application.log"', page)
            self.assertIn('href="http://127.0.0.1:12345"', page)
            self.assertIn("no console output", page)
            self.assertTrue((root / "summary.md").is_file())
            self.assertEqual((root / "application.log").read_text(encoding="utf-8"), log)

    def test_missing_evidence_is_not_reported_as_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_session_report(root, {"state": "setup_failure", "detail": "Image unavailable"}, {})
            page = (root / "report.html").read_text(encoding="utf-8")
            self.assertIn("No application test result was assigned", page)
            self.assertIn("No manual test results have been recorded", page)
            self.assertIn("cleanup confirmation was not recorded", page)
            self.assertNotIn('href="baseline.log"', page)

    def test_inactive_session_does_not_link_to_reused_local_ports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            write_session_report(root, {"state": "stopped", "endpoints": [{"name": "web", "url": "http://127.0.0.1:12345"}]}, {})
            page = (root / "report.html").read_text(encoding="utf-8")
            self.assertNotIn('href="http://127.0.0.1:12345"', page)
            self.assertIn("No manual test results", page)


class TestSuiteReportTests(unittest.TestCase):
    def test_errors_expected_failures_and_unexpected_successes_are_separate(self) -> None:
        class Cases(unittest.TestCase):
            def test_error(self):
                raise ValueError("intentional reporter error")

            @unittest.expectedFailure
            def test_known_failure(self):
                self.fail("known failure")

            @unittest.expectedFailure
            def test_unexpected_success(self):
                pass

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = run_tests(Path(directory), suite_factory=lambda: unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["counts"]["errors"], 1)
        self.assertEqual(result["counts"]["expected_failures"], 1)
        self.assertEqual(result["counts"]["unexpected_successes"], 1)

    def test_interrupted_suite_still_saves_a_report(self) -> None:
        class Cases(unittest.TestCase):
            def test_interrupt(self):
                raise KeyboardInterrupt()

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = run_tests(Path(directory), suite_factory=lambda: unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
            self.assertTrue((Path(result["record"]) / "report.html").is_file())
        self.assertEqual(result["state"], "interrupted")
        self.assertEqual(result["counts"]["incomplete"], 1)

    def test_saves_pass_failure_skip_and_console_output(self) -> None:
        class Cases(unittest.TestCase):
            def test_pass(self):
                print("captured stdout")

            def test_fail(self):
                self.fail("intentional failure for reporter validation")

            @unittest.skip("deliberate skip")
            def test_skip(self):
                pass

        with tempfile.TemporaryDirectory() as directory:
            previous = os.environ.get("RUN_DOCKER_TESTS")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                result = run_tests(Path(directory), suite_factory=lambda: unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
            self.assertEqual(os.environ.get("RUN_DOCKER_TESTS"), previous)
            self.assertEqual(result["state"], "failed")
            self.assertEqual(result["tests_run"], 3)
            self.assertEqual(result["counts"]["passed"], 1)
            self.assertEqual(result["counts"]["failed"], 1)
            self.assertEqual(result["counts"]["skipped"], 1)
            root = Path(result["record"])
            self.assertIn("captured stdout", (root / "test.log").read_text())
            self.assertIn("intentional failure", (root / "report.html").read_text())
            self.assertTrue((root / "summary.md").is_file())
            self.assertEqual(json.loads((root / "result.json").read_text())["state"], "failed")

    def test_subtest_failures_do_not_produce_negative_counts(self) -> None:
        class Cases(unittest.TestCase):
            def test_subtests(self):
                for value in (1, 2):
                    with self.subTest(value=value):
                        self.fail("subtest failure")

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = run_tests(Path(directory), suite_factory=lambda: unittest.defaultTestLoader.loadTestsFromTestCase(Cases))
        self.assertEqual(result["tests_run"], 1)
        self.assertEqual(result["counts"]["failed"], 1)
        self.assertEqual(len(result["tests"][0]["details"]), 2)

    def test_empty_suite_is_not_claimed_as_passed(self) -> None:
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            result = run_tests(Path(directory), suite_factory=unittest.TestSuite)
        self.assertEqual(result["state"], "no_tests")
        self.assertEqual(result["tests_run"], 0)

    def test_cli_returns_failure_status_and_prints_report_path(self) -> None:
        from platform.cli import main
        result = {"state": "failed", "tests_run": 2, "counts": {"skipped": 0}, "record": "reports/example"}
        with patch("platform.cli.run_tests", return_value=result) as run, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["self-test", "--docker"]), 1)
        self.assertTrue(run.call_args.kwargs["docker"])
        self.assertIn("report.html", output.getvalue())


if __name__ == "__main__":
    unittest.main()