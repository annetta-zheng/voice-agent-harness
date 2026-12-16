"""What a tool handler may do, and when. Each hook runs in exactly one step of the gateway's path,
so a handler cannot hold a transaction open across a network call even by accident."""

from __future__ import annotations


class Handler:
    has_outside = False        # makes one call to the outside world, with no transaction open
    claims_first = False       # that call is a write: the ledger row is taken before it is made

    def precheck(self, conn, ctx) -> dict | None:
        """Step 2, before heard input is read. Return an envelope to refuse."""
        return None

    def check(self, conn, ctx) -> dict | None:
        """Step 2, with the heard values resolved. Return an envelope to refuse."""
        return None

    def refused(self, conn, j, ctx, env: dict) -> dict:
        """Step 4 of a call that step 2 refused. Inside the one write transaction, with the refusal as
        decided. A refusal that changes state (a no that takes something back) does it here, so it
        commits with the journal line that reports it. Returns the envelope to send."""
        return env

    def outside(self, ctx):
        """Step 3. No transaction is open here."""
        return None

    def apply(self, conn, j, ctx, out) -> dict:
        """Step 4. Inside the one write transaction. Returns the envelope."""
        raise NotImplementedError
