"""A test run that could not reach PostgreSQL must not look like a pass (tests/conftest.py)."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ONE_DB_TEST = "tests/test_boundaries.py::test_five_registry_checks_are_answered_and_the_sixth_is_not"
ONE_PURE_TEST = "tests/test_boundaries.py::test_equal_is_good_enough_in_both_directions"


def run(*tests: str, **env: str) -> subprocess.CompletedProcess:
    clean = {k: v for k, v in os.environ.items() if k not in ("HARNESS_DSN", "HARNESS_ADMIN_DSN", "HARNESS_NO_DB")}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", *tests], cwd=ROOT, env={**clean, **env},
                          capture_output=True, text=True, timeout=120)


def test_a_run_that_skipped_the_database_tests_fails_and_says_why():
    out = run(ONE_DB_TEST, ONE_PURE_TEST)
    assert out.returncode == 1, out.stdout
    assert "1 tests need PostgreSQL and were skipped: the engine was not tested." in out.stdout
    assert "This run is failed for it." in out.stdout and "6 passed, 1 skipped" in out.stdout


def test_skipping_them_on_purpose_is_allowed_and_still_said():
    out = run(ONE_DB_TEST, ONE_PURE_TEST, HARNESS_NO_DB="1")
    assert out.returncode == 0, out.stdout
    assert "1 tests need PostgreSQL and were skipped" in out.stdout and "HARNESS_NO_DB=1 is set" in out.stdout


def test_a_run_with_nothing_skipped_says_nothing_about_it():
    out = run(ONE_PURE_TEST)
    assert out.returncode == 0 and "no database" not in out.stdout, out.stdout


def test_a_failing_test_keeps_its_own_exit_code(tmp_path):
    bad = tmp_path / "test_bad.py"
    bad.write_text("def test_bad():\n    assert False\n")
    out = run(str(bad), ONE_DB_TEST, "--rootdir", str(ROOT), "-c", str(ROOT / "pyproject.toml"))
    assert out.returncode == 1 and "1 failed" in out.stdout, out.stdout


@pytest.mark.skipif(not (os.environ.get("HARNESS_DSN") and os.environ.get("HARNESS_ADMIN_DSN")), reason="needs the two logins to compare")
def test_with_the_database_the_same_tests_run():
    out = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:randomly", ONE_DB_TEST], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0 and "1 passed" in out.stdout and "skipped" not in out.stdout, out.stdout
