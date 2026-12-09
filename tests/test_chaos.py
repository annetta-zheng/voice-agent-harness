"""The chaos fixtures as tests. They need a real PostgreSQL with the schema loaded and the two
logins a deployment has (see `make chaos`); without them they are skipped, not faked."""

import os

import pytest

from chaos import run
from harness import faults

needs_db = pytest.mark.skipif(not (os.environ.get("HARNESS_DSN") and os.environ.get("HARNESS_ADMIN_DSN")),
                              reason="set HARNESS_DSN and HARNESS_ADMIN_DSN to run against PostgreSQL")


@needs_db
@pytest.mark.parametrize("fixture", run.FIXTURES, ids=lambda fn: fn.__name__)
def test_fixture(fixture):
    lab = None
    try:
        lab, _ = fixture()
        run.invariants(lab)
    finally:
        faults.clear()
        if lab is not None:
            lab.close()
