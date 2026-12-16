"""Shared pieces. Tests that need PostgreSQL are skipped without the two logins a deployment has,
never faked: the engine's guarantees are the database's, so a fake would test nothing."""

import os

import pytest

from harness import faults

HAVE_DB = bool(os.environ.get("HARNESS_DSN") and os.environ.get("HARNESS_ADMIN_DSN"))
needs_db = pytest.mark.skipif(not HAVE_DB, reason="set HARNESS_DSN and HARNESS_ADMIN_DSN to run against PostgreSQL")


@pytest.fixture
def lab():
    """A fresh tenant with the sales example, the real engine and the mock system of record in process."""
    if not HAVE_DB:
        pytest.skip("set HARNESS_DSN and HARNESS_ADMIN_DSN to run against PostgreSQL")
    from chaos.lab import Lab
    made = Lab()
    try:
        yield made
    finally:
        faults.clear()
        made.close()
