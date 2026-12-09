"""Database access. Every transaction names its tenant, so row-level security applies to the
engine exactly as it does to everybody else."""

from __future__ import annotations

from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

__all__ = ["Database", "Jsonb", "psycopg"]


class Database:
    def __init__(self, dsn: str, tenant_id: str, min_size: int = 1, max_size: int = 10):
        self.tenant_id = str(tenant_id)
        self.pool = ConnectionPool(
            dsn, min_size=min_size, max_size=max_size, open=True,
            kwargs={"row_factory": dict_row, "options": "-c search_path=harness,public"},
        )

    @contextmanager
    def tx(self):
        """One transaction, bound to this tenant. Commits on exit, rolls back on any exception."""
        with self.pool.connection() as conn:
            with conn.transaction():
                conn.execute("select set_config('app.tenant_id', %s, true)", (self.tenant_id,))
                yield conn

    def close(self):
        self.pool.close()


@contextmanager
def admin(dsn: str):
    """An owner connection, for migrations, seeds and registering rules. Never used on the call path."""
    with psycopg.connect(dsn, row_factory=dict_row, options="-c search_path=harness,public") as conn:
        yield conn
