import os
import shutil
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from tests.integration.automation import Result, accepted, automatic


def test_pending_analysis_costs_one_whole_capture() -> None:
    results = {i: Result(100, 8000, int(i > 38), 0) for i in range(1, 41)}
    assert automatic(results) == 38 and accepted(results)
    results[34] = replace(results[34], final_ms=None)
    assert automatic(results) == 37 and not accepted(results)


def test_required_question_and_each_first_reply_are_independent_gates() -> None:
    results = {i: Result(1000, 8000, int(i > 38), 0) for i in range(1, 41)}
    assert accepted(results)
    for override in (
        {39: Result(1, 2, 0, 0)},
        {40: Result(1, None, 1, 0)},
        {7: Result(1001, 1200, 0, 0)},
    ):
        assert not accepted(results | override)
    del results[40]
    assert not accepted(results)


def test_required_automation_run_fails_closed(tmp_path: Path) -> None:
    script = tmp_path / "test_gate.py"
    required = tmp_path / "required.txt"
    required.write_text("test_gate.py::test_required\n")
    shutil.copyfile(Path(__file__).with_name("conftest.py"), tmp_path / "conftest.py")
    for body, reason in (
        ("def test_other(): pass", "Required tests did not pass"),
        ("def test_required(): assert False", "1 failed"),
        ("def test_required(): pass", "Incomplete automation sample"),
    ):
        script.write_text(body)
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "--tb=no",
                "-q",
                "--automation",
                "--required-tests=required.txt",
            ],
            check=False,
            cwd=tmp_path,
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        )
        assert run.returncode == 1 and reason in run.stdout + run.stderr


def test_report_uses_observed_timings_and_costs() -> None:
    from tests.integration.automation import report

    results = {i: Result(12, 72, int(i > 38), 0) for i in range(1, 41)}
    results[34] = Result(30, 500, 0, 2)
    summary = report(results)
    assert "materials 6 6 0 0 0 12-30 72-500 2" in summary
    assert "questions 2 2 0 0 2 12-12 72-72 0" in summary
    assert "38/40" in summary and "37/40" in summary
