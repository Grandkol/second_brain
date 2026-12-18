import pytest

any_test_passed = False


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    global any_test_passed
    if report.when == "call" and report.passed:
        any_test_passed = True


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if exitstatus == pytest.ExitCode.OK and not any_test_passed:
        pytest.exit(
            "No tests passed (all tests skipped or xfailed). Restore required tests.",
            returncode=pytest.ExitCode.TESTS_FAILED,
        )
