from pathlib import Path

import pytest

passed: set[str] = set()


def read_required(path: str) -> set[str]:
    try:
        required = set(Path(path).read_text(encoding="utf-8").split())
    except OSError as error:
        raise pytest.UsageError(f"Cannot read required test list: {path}") from error
    if not required:
        raise pytest.UsageError(f"Empty required test list: {path}")
    return required


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--automation", action="store_true", help="Require the full capture sample."
    )
    parser.addoption(
        "--required-tests",
        type=read_required,
        help="File listing the pytest node IDs that must pass, one per line.",
    )


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    if not report.passed or hasattr(report, "wasxfail"):
        passed.discard(report.nodeid)
    elif report.when == "call":
        passed.add(report.nodeid)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    required = session.config.getoption("--required-tests")
    if exitstatus == pytest.ExitCode.OK and required and (missing := required - passed):
        pytest.exit(
            "Required tests did not pass:\n" + "\n".join(sorted(missing)),
            returncode=pytest.ExitCode.TESTS_FAILED,
        )
    if exitstatus == pytest.ExitCode.OK and session.config.getoption("--automation"):
        from tests.integration.automation import accepted, report, results

        if not accepted(results):
            pytest.exit(
                "Incomplete automation sample", returncode=pytest.ExitCode.TESTS_FAILED
            )
        print("\n" + report(results))
