"""Out-of-distribution scan. The fixtures in chaos/ ask "does the engine survive this failure?".
This asks the other question: what happens with input nobody wrote a rule or a fixture for?

    heard   what callers say, in ways the readers were not written for. A reader may take the right
            value or ask again. Taking a value the caller did not give is the one thing counted as a
            miss, because it is the one thing the rest of the engine then treats as true.
    scan    what a model may send: a seeded random walk over the tool surface, with calls out of
            stage, undeclared and mistyped arguments, replayed ids and injected text. Every reply
            must be an envelope, and after every call the invariants of the chaos run must hold.

    python -m evals.ood                 both, with a report (the scan needs PostgreSQL: `make ood`)
    python -m evals.ood --heard-only    the readers alone, no database
    python -m evals.ood --json out.json the same, as data

The heard corpus has three sets. `in` is what the readers were written for. `ood` found the
misreads, and the readers were changed against it, so it is a floor that must not move. `held_out`
was written after those changes and nothing is fixed against it: its misread rate is the estimate
of what happens with phrasing nobody has seen. Known misreads are marked `open` in the corpus; the
eval fails on one that is not marked, and on a mark that is no longer needed.

There is no model in this repository, so this measures the deterministic side only: what the
engine does with whatever a model hands it. How a model words its replies is not measured here."""
