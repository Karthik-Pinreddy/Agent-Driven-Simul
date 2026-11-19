"""Run the simulator's unittest suite and persist readable results."""

import json
import os
import sys
import threading
import time
import unittest
import uuid
from collections import Counter
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, TextIO

from platform import ROOT
from platform.reporting import write_test_report


class _Tee:
    def __init__(self, console: TextIO, log: TextIO, lock: threading.Lock):
        self.console = console
        self.log = log
        self.lock = lock

    def write(self, text: str) -> int:
        with self.lock:
            self.log.write(text)
            self.console.write(text)
        return len(text)

    def flush(self) -> None:
        with self.lock:
            self.log.flush()
            self.console.flush()

    def isatty(self) -> bool:
        return False


class RecordingResult(unittest.TextTestResult):
    def __init__(self, stream, descriptions: bool, verbosity: int):
        super().__init__(stream, descriptions, verbosity)
        self.records: list[dict] = []
        self.active: dict[int, tuple[dict, float]] = {}

    def startTest(self, test) -> None:
        super().startTest(test)
        record = {"name": test.id(), "outcome": "incomplete", "duration_seconds": 0.0, "details": []}
        self.records.append(record)
        self.active[id(test)] = (record, time.monotonic())

    def _record(self, test, outcome: str, detail: str = "") -> None:
        active = self.active.get(id(test))
        if active is None:
            record = {"name": test.id(), "outcome": outcome, "duration_seconds": 0.0, "details": []}
            self.records.append(record)
        else:
            record = active[0]
            record["outcome"] = outcome
        if detail:
            record["details"].append(detail)

    def stopTest(self, test) -> None:
        active = self.active.pop(id(test), None)
        if active:
            active[0]["duration_seconds"] = round(time.monotonic() - active[1], 3)
        super().stopTest(test)

    def addSuccess(self, test) -> None:
        super().addSuccess(test)
        self._record(test, "passed")

    def addFailure(self, test, err) -> None:
        super().addFailure(test, err)
        self._record(test, "failed", self._exc_info_to_string(err, test))

    def addError(self, test, err) -> None:
        super().addError(test, err)
        self._record(test, "errors", self._exc_info_to_string(err, test))

    def addSkip(self, test, reason: str) -> None:
        super().addSkip(test, reason)
        self._record(test, "skipped", reason)

    def addExpectedFailure(self, test, err) -> None:
        super().addExpectedFailure(test, err)
        self._record(test, "expected_failures", self._exc_info_to_string(err, test))

    def addUnexpectedSuccess(self, test) -> None:
        super().addUnexpectedSuccess(test)
        self._record(test, "unexpected_successes", "This test passed despite being marked as an expected failure.")

    def addSubTest(self, test, subtest, err) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            outcome = "failed" if issubclass(err[0], test.failureException) else "errors"
            self._record(test, outcome, f"Subtest: {subtest.id()}\n{self._exc_info_to_string(err, test)}")


def run_tests(reports: Path, *, docker: bool = False, pattern: str = "test_*.py",
              suite_factory: Callable[[], unittest.TestSuite] | None = None) -> dict:
    started = time.monotonic()
    started_at = datetime.now(timezone.utc).isoformat()
    directory = reports / ("tests-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8])
    directory.mkdir(parents=True, exist_ok=False)
    previous = os.environ.get("RUN_DOCKER_TESTS")
    os.environ["RUN_DOCKER_TESTS"] = "1" if docker else "0"
    recorded: RecordingResult | None = None
    planned = 0
    state = "failed"
    error = ""

    def result_factory(stream, descriptions, verbosity):
        nonlocal recorded
        recorded = RecordingResult(stream, descriptions, verbosity)
        return recorded

    try:
        with (directory / "test.log").open("w", encoding="utf-8") as log:
            lock = threading.Lock()
            stdout = _Tee(sys.stdout, log, lock)
            stderr = _Tee(sys.stderr, log, lock)
            with redirect_stdout(stdout), redirect_stderr(stderr):
                try:
                    suite = suite_factory() if suite_factory else unittest.TestLoader().discover(str(ROOT / "tests"), pattern=pattern, top_level_dir=str(ROOT))
                    planned = suite.countTestCases()
                    runner = unittest.TextTestRunner(stream=stderr, verbosity=2, resultclass=result_factory)
                    outcome = runner.run(suite)
                    state = "passed" if outcome.wasSuccessful() and planned > 0 else "no_tests" if planned == 0 else "failed"
                except KeyboardInterrupt:
                    state, error = "interrupted", "The test suite was interrupted; not all tests completed."
                    print(error, file=sys.stderr)
                except Exception as exc:
                    state, error = "failed", f"Test discovery or execution failed: {type(exc).__name__}: {exc}"
                    print(error, file=sys.stderr)
    finally:
        if previous is None:
            os.environ.pop("RUN_DOCKER_TESTS", None)
        else:
            os.environ["RUN_DOCKER_TESTS"] = previous
    records = recorded.records if recorded else []
    counts = Counter(entry["outcome"] for entry in records)
    statuses = ("passed", "failed", "errors", "skipped", "expected_failures", "unexpected_successes", "incomplete")
    if state == "passed" and counts["skipped"]:
        state = "passed_with_skips"
    result = {"kind": "test_suite", "state": state, "started_at": started_at,
              "finished_at": datetime.now(timezone.utc).isoformat(), "duration_seconds": round(time.monotonic() - started, 3),
              "tests_discovered": planned, "tests_run": recorded.testsRun if recorded else 0,
              "counts": {status: counts[status] for status in statuses}, "docker_enabled": docker,
              "pattern": pattern, "python_version": sys.version.split()[0], "tests": records,
              "error": error, "record": str(directory.resolve())}
    (directory / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    write_test_report(directory, result)
    return result