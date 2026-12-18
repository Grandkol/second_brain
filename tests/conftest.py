import pytest

test_executed = False


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    global test_executed
    if report.when == "call" and report.passed:
        test_executed = True


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if exitstatus == pytest.ExitCode.OK and not test_executed:
        pytest.exit(
            "No tests passed (all tests skipped or xfailed). Restore required tests.",
            returncode=pytest.ExitCode.TESTS_FAILED,
        )
