"""Shared pieces. Tests that need PostgreSQL are skipped without the two logins a deployment has,
never faked: the engine's guarantees are the database's, so a fake would test nothing.

A run that skipped them has not tested the engine, so it does not end green: it fails and says why.
`HARNESS_NO_DB=1` is the way to say "only the tests that need no database, and I know it"."""

import os

import pytest

from harness import faults

HAVE_DB = bool(os.environ.get("HARNESS_DSN") and os.environ.get("HARNESS_ADMIN_DSN"))
NO_DB_REASON = "set HARNESS_DSN and HARNESS_ADMIN_DSN to run against PostgreSQL"
needs_db = pytest.mark.skipif(not HAVE_DB, reason=NO_DB_REASON)
_skipped_for_no_db = 0


def pytest_runtest_logreport(report):
    global _skipped_for_no_db
    if report.skipped and NO_DB_REASON in str(report.longrepr):
        _skipped_for_no_db += 1


def pytest_sessionfinish(session, exitstatus):
    if _skipped_for_no_db and os.environ.get("HARNESS_NO_DB") != "1" and exitstatus == 0:
        session.exitstatus = 1


def pytest_terminal_summary(terminalreporter):
    if not _skipped_for_no_db:
        return
    allowed = os.environ.get("HARNESS_NO_DB") == "1"
    terminalreporter.section("no database", sep="=", red=not allowed, yellow=allowed, bold=True)
    terminalreporter.write_line(f"{_skipped_for_no_db} tests need PostgreSQL and were skipped: the engine was not tested.")
    if allowed:
        terminalreporter.write_line("HARNESS_NO_DB=1 is set, so the run is not failed for it.")
    else:
        terminalreporter.write_line("This run is failed for it. `make test` runs them all in Docker. Outside Docker, " + NO_DB_REASON +
                                    ", or set HARNESS_NO_DB=1 to run only the tests that need no database.")


@pytest.fixture
def lab():
    """A fresh tenant with the sales example, the real engine and the mock system of record in process."""
    if not HAVE_DB:
        pytest.skip(NO_DB_REASON)
    from chaos.lab import Lab
    made = Lab()
    try:
        yield made
    finally:
        faults.clear()
        made.close()
