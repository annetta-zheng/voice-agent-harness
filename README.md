# voice-agent-harness

A harness for voice agents that do real work on a call: answer questions from a backend, negotiate
inside limits the caller never sees, and confirm a booking as one transaction.

The model talks. It does not decide. Every tool call goes through a deterministic engine that
checks it, records it and executes it, and every state change is one PostgreSQL transaction in
which a constraint refuses the wrong outcome even when the engine, the model or the network gets
it wrong.

To put it on a different kind of call you change the rules file and the tools. The engine and the
schema stay as they are. Three examples run on the same code:

| Example | The call | What differs |
|---|---|---|
| `examples/sales` | An inbound sales desk: verify the caller, find an item, negotiate, book | Buys under a hidden ceiling, up to three rounds |
| `examples/clinic` | Appointment booking | No price and no negotiation; identity by name and date of birth |
| `examples/hotel` | Room reservations | Sells above a hidden floor; amounts per night or in total |

The design, with the trade-off behind each layer, the failure modes and a comparison with a plain
ReAct loop, is in [DESIGN.md](DESIGN.md).

## Run it

The only requirement is Docker. No account, no key, no secret: the system of record and the
mailbox are a mock, and nothing can be booked for real from this setup.

```
make up        # engine, workers, exporter, PostgreSQL, mock system of record
make demo      # a scripted call over HTTP
make race      # eight verified callers say yes to the same load in the same instant
make race-sql  # the same race in SQL alone: eight sessions, one hold, in a scratch database
make chaos     # 35 failure fixtures against the stack's PostgreSQL
make test      # unit tests, rules validation, and the fixtures as tests
make coverage  # the same tests with line and branch coverage
make ood       # out-of-distribution eval: phrasing no reader was written for, and a random walk over the tools
make design    # the design rules an import can break, checked by import-linter
make down      # stop and delete the data
```

`EXAMPLE=clinic make up` or `EXAMPLE=hotel make up` starts the same stack on another domain
(run `make down` first: each example seeds its own tenant).
`make up` loads `db/schema.sql` into an empty database only. After pulling a change to the schema,
run `make down` first; v0 has no migrations.

`make demo` plays the part of the voice platform. It makes the tool calls a model would make and
prints what the agent would say:

```
tool   find_items(origin='Dallas', destination='Memphis')
engine rejected/not_available_in_stage  stage=verify
agent  "Before I can go into that I need to verify you. It only takes a moment."

tool   verify_subject(identifier='9 9 0 0 0 1')
engine ok/eligible  stage=verify
agent  "I found Prairie Line Haulers. To verify you I'll send a one-time code to the address on file, d***@prairieline.example."
...
tool   evaluate_offer(load_id='DEMO-1001', amount='five thousand')
engine ok/counter  stage=sales
agent  "I can't do 5,000 dollars, but I can do 1,920 dollars."
...
tool   commit(load_id='DEMO-1001', quote_version=4, caller_confirmation="yes, that's right, book it")
engine needs_confirmation/confirm_too_soon  stage=sales        <- a yes faster than the read-back can be said
...
engine ok/booked_dry_run  stage=sales
agent  "You're booked: load DEMO-1001, Dallas, TX to Memphis, TN, picking up Friday, ... at 1,980 dollars."
```

`make race` is the lead example of the design: several sessions, one item.

```
8 callers said yes to DEMO-1004 in the same instant:
  1 x ok/booked_dry_run
  7 x rejected/item_taken
  a caller who lost hears: "I'm sorry, that one was just taken. Let me see what else I have."
```

`make chaos` breaks one thing per fixture and checks what the rows say afterwards: crashes at each
point of the commit path, lost replies, redelivered tool calls, misheard amounts and digits, a
caller asking for the hidden limit, a slow backend, another tenant's rows. After every fixture the
same invariants run: the alarm views are empty, the journal folds back to the rows, no hidden
field left the engine, and the system of record holds at most one booking per item.

## Tests, coverage and the two scans

Four commands, and each one fails the build on its own terms:

| Command | What it answers | Result on this commit |
|---|---|---|
| `make test` | Do the rules hold, in units and as failure fixtures against a real PostgreSQL? | 394 tests pass |
| `make coverage` | Which lines and branches of `harness/` and `mock/` did those tests never run? | 93% (lines and branches); fails under 90% |
| `make ood` | What happens with input nobody wrote a rule or a fixture for? | See below |
| `make design` | Do imports still point one way, and do the pure parts stay pure? | 7 contracts kept |

Coverage counts branches as well as lines. The part that is not covered is mostly the error
messages of rules-file validation, the rarer refusals in the commit path, a plain read tool that
no example uses, the workers' endless loop, and the spelling of unusual characters.
`make coverage` lists it per file.

A percentage says which lines ran, not whether a test would notice them change. So the limits
have their own file, `tests/test_boundaries.py`: one test on each side of every line the rules
draw (the confidence floor, the third code and the fourth, the fifth registry check and the
sixth, a counter equal to the standing offer, the eighth failed delivery). Each of them was
checked the hard way: change the one comparison in a copy of the code, and the test has to fail.

Most of these tests need PostgreSQL, and a run without it would skip them and still print a green
line. It does not: a run that had to skip a database test fails and says how many it skipped.
`HARNESS_NO_DB=1` is the way to say that was intended. `.github/workflows/checks.yml` runs
`make up`, then `validate`, `design`, `checks`, `coverage`, `chaos` and `ood`, on every push and
pull request, so the list of checks is the Makefile and nothing else.

**Out of distribution (`make ood`, `evals/ood/`).** There is no model in this repository, so the
eval measures the deterministic side: what the engine does with whatever a caller says and
whatever a model sends.

- *Heard input.* A labeled corpus of things callers say (`evals/ood/heard.yaml`) is run through
  the readers. Each case ends one of three ways: the right value, a re-ask, or a value the caller
  did not give. Only the last one counts as a miss, because the rest of the engine then treats it
  as true. The corpus has three sets. `in` is what the readers were written for. `ood` is the set
  that found the misreads; the readers were changed against it, so it is a floor that must not
  move. `held_out` was written after those changes and nothing is fixed against it, so its rate
  is the honest estimate for phrasing nobody has seen.

  | Set | Cases | Right | Asked again | Misread | Misread before the eval existed |
  |---|---|---|---|---|---|
  | In distribution | 35 | 35 | 0 | 0 | 0 |
  | Out of distribution | 144 | 95 | 47 | 2 (1.4%) | 47 (32.6%) |
  | Held out | 71 | 49 | 14 | 8 (11.3%) | 12 (16.9%) |

  The misreads it found were a yes with a condition attached ("yes but change the price to
  twenty one hundred") taken as a plain yes, a yes reported by somebody else ("the caller confirmed") taken
  as the caller's own, self-corrections, ranges, amounts relative to the last offer, another
  currency or unit, and dates moved by a later word. The ten that remain are marked `open` in the
  corpus with a note each. The eval fails on a misread that is not marked, and on a mark that is
  no longer needed.

- *Tool surface.* A seeded random walk drives the real engine through calls a model might make:
  tools out of stage, unknown tools, undeclared and mistyped arguments, strange text, replayed
  ids, a yes before the read-back, another call's id. After every call the reply must be a
  well-formed envelope with no hidden field, a replayed id must get its stored reply, and a
  booking must have a read-back and a yes behind it; after every episode the invariants of the
  chaos run must hold. Three seeds of 60 calls and 2,400 tool calls each end with no crash and no
  violation. The first run found a crash: a NUL byte in any caller-supplied string was refused
  by PostgreSQL and raised out of the engine. The gateway now strips it.

**Design (`make design`).** Seven import-linter contracts in `pyproject.toml`: the engine's
modules import one way, in layers; the engine knows no example, mock, fixture or eval; an example
imports no engine internals; the readers of heard input touch no database, network or engine;
only `db.py` talks to the database driver; only `ports.py` talks HTTP; the mock knows the engine
only by its ports. Imports inside functions are counted, so a cycle cannot be hidden in one.

## How a voice platform talks to it

Four calls for the platform, plus the API schema for whoever writes the adapter and `/healthz`
for whoever watches the process (`harness/app.py`). The adapter in front of them is per platform
and is not part of this repository.

| Call | When | Answer |
|---|---|---|
| `GET /v1/agent` | Once, to configure the agent | Prompts per stage, the tool list with JSON Schemas, one filler line per tool |
| `POST /v1/calls` | A call starts | `call_id`, the first stage, the tools allowed in it |
| `POST /v1/calls/{id}/tools/{tool}` | The model calls a tool | An envelope, always with HTTP 200 |
| `POST /v1/calls/{id}/end` | The call ends | The outcome, read from rows and not from what was said |
| `GET /openapi.json` | When writing the adapter | The API schema. It needs the key like the rest; there is no open docs page |

A tool call answers HTTP 200 with an envelope also when the answer is a refusal or a failure,
because the model has to be told what happened in words it can say. The other status codes are
for the adapter and never reach the conversation: 401 without the key, 404 for ending a call that
does not exist, 409 for a call id that is in use, 422 for a body or an id that is not what the
schema declares (a call id that is not a UUID, more than 50 arguments, arguments over 16 kB). An
invocation id that comes back with the same tool and words gets the recorded answer; the same id
with another tool or other words is refused as `invocation_id_reused`.

The envelope is the only thing the model sees:

```json
{ "status": "ok | rejected | needs_clarification | needs_confirmation | pending | failed | handoff",
  "reason": "counter", "say": "I can't do 5,000 dollars, but I can do 1,920 dollars.",
  "data": { "offer": 1920 }, "next_actions": ["evaluate_offer", "commit"], "stage": "sales", "quote_version": 2 }
```

The model passes what the caller said in the caller's own words (`"twenty one fifty"`,
`"nine nine oh, double zero, one"`). The engine turns words into values, and asks again when a
value has two readings, none, or is not plausible for this item.

## Put it on another domain

An example is five things, and none of them is engine code:

```
examples/<name>/agent.yaml     stages, tools, heard fields, policies, events, settings
examples/<name>/tools.py       what only the domain knows: registry lookup, item mapping, concession schedule
examples/<name>/seed.sql       the tenant and the subjects it already knows
examples/<name>/records.json   sample data for the mock system of record
examples/<name>/prompts/       what the model is told, per stage
```

`python -m harness.validate examples/<name>/agent.yaml` checks a rules file against
`schema/agent.schema.json` and against itself (every tool, stage and setting it names must exist).
Everything in the format is enforced by the engine; a key the engine would ignore is not in the
format, so a typo is an error and not a silent no-op. The same check runs when the engine starts,
and it reads further than the schema: every expression is parsed and may only name what exists
where it is used (`subject.has_contact` in a policy, not `subjet.has_contact`), and every
`{python: "module:function"}` target is imported. What the engine reads by name must be there
under that name: the arguments of a builtin (`code`, `destination`), the item argument on the
tools that book and negotiate, `{ref}` in a booking path, the instruction files, and numbers
inside what the tables hold (rounds, codes). A `timeout_ms` is honoured where the engine can
stop waiting (a registry lookup, a tool handler) and refused where it cannot (`items.validate`,
a strategy), so a number in the file is never decoration.

## What v0 does, and what it does not

It does:

- The tool gateway: an idempotency ledger, stage and policy checks, one transaction per tool
  call, a journal row for every decision in the same transaction.
- The identity gate: nothing about an item is disclosed until the registry check passed and a
  one-time code sent to the contact on file was read back.
- Heard input as a first-class thing: readers for digits, amounts, emails, dates and names;
  read-back and confirmation as evidence in the database; low confidence leads to a re-ask and
  then to a person.
- Bounded negotiation that belongs to the subject and the item, so hanging up does not reset it.
- The hold and the irreversible commit, sent at most once, with an `unknown` outcome that is
  reconciled by a read or handed to a person, never retried. The reconciler asks further apart
  each time it learns nothing, and a manager who has looked at the system of record closes the
  rest: `python -m harness.workers resolve <hold-id> booked <booking-ref> --by <member-id>`
  (or `not_booked`).
- The two state machines (a hold, a negotiation) in one module and again as triggers in the
  database, so a move the code would allow by mistake still fails at the row. A released hold
  frees the agreement it was taken on; a held, sent or committed one binds it.
- Workers: sweeps, reconciliation, an outbox with at-least-once delivery and a dedupe key,
  close-out of calls nobody ended. A notice that failed eight times is given up on out loud: an
  event, a review item for a manager, and a row in the `undelivered` view.
- Latency tools: one filler line per tool, a deadline after which a slow read answers `pending`,
  a read cache with single flight, and early fetch as a per-tool switch that is off by default.
- Tenants, roles and row-level security in the schema; the engine logs in as an unprivileged role.
- The journal as the source of traces and metrics (OpenTelemetry), plus KPI, latency and three
  alarm views in SQL. A tool call that dies inside the engine is journaled as `engine_error` and
  answered `failed`; it does not look like a refusal.

It does not, yet:

- Ship a connector for a specific voice platform, or handle audio. It starts where the platform
  calls a tool.
- Have the operations dashboard or sign-in for its users. The schema has the tenants, members,
  levels and views they would read.
- Send real mail. The mailbox is a webhook; the mock implements it.
- Run more than one commit path per rules file, or more than one engine process per tenant
  (the single-flight read cache is in process).
- Book anything for real out of the box. `BOOKING_MODE=real` together with a call the platform
  marks `live` is required, and a per-tenant daily cap applies on top.

## Deploy to a server

The same image runs on any Linux VM with Docker, on any cloud:

```
cp deploy/.env.example deploy/.env     # fill in; deploy.sh refuses placeholder values
deploy/deploy.sh user@host
```

The script checks the env file and the rules file, then builds and starts the stack on the VM
through Docker's SSH transport and waits until the engine is healthy. Secrets live only in
`deploy/.env`, which git ignores. The engine requires a bearer key there. Put TLS in front of it.
`COMPOSE_PROFILES=demo` adds the mock system of record, to show the stack before a real backend
exists.

## Observability

Every decision is a row in `harness.events`, written in the transaction that made it.
`harness/exporter.py` turns committed rows into OpenTelemetry spans (one trace per call, the
trace id is the call id, one span per tool call with its duration, result and reason) and two
metrics. With `OTEL_EXPORTER_OTLP_ENDPOINT` set it ships OTLP over HTTP to any backend; without
it, `docker compose logs exporter` shows the spans. Only whitelisted fields are attached: nothing
a caller said, no addresses, no codes. The exporter walks the journal in transaction order and
stops at the oldest transaction still open, so a row that commits late is exported late, never
skipped.

For questions a trace does not answer, ask the database:

```sql
select * from harness.kpi_daily;            -- calls, verified, commits, conversion, time to first offer, per day
select * from harness.tool_latency_daily;   -- calls, refusals, errors, p50 and p95 per tool
select * from harness.audit_gaps;           -- must be empty: a finished tool call without its journal row
select * from harness.work_gaps;            -- must be empty: an unknown outcome or a handoff with no work item for a person
select * from harness.stale_holds;          -- must be empty: a hold the sweeper (at the tenant's own sweep age) or the reconciler should have moved by now
select * from harness.undelivered;          -- a notice the outbox gave up on; not an alarm, each one also has a review item for a manager
```

## Without Docker

Python 3.12 or newer and a PostgreSQL 16 you own:

```
pip install -r requirements.txt
export HARNESS_ADMIN_DSN="dbname=harness user=postgres"          # owner: only the setup uses it
export HARNESS_APP_PASSWORD=dev
export HARNESS_DSN="dbname=harness user=harness_app password=dev" # the engine's unprivileged login
set -a; . examples/sales/example.env; set +a
export HARNESS_CODE_KEY=dev HARNESS_RECORD_URL=http://127.0.0.1:8081 \
       HARNESS_MAILBOX_URL=http://127.0.0.1:8081/mailbox HARNESS_RECIPIENT_ALLOWLIST=.example

python -m harness.admin init
uvicorn mock.app:app --port 8081 &
uvicorn harness.app:app --port 8080 &
python -m harness.workers &
python scripts/demo.py

python -m pytest -q          # needs both DSNs: a run that had to skip the database tests fails and says so
HARNESS_NO_DB=1 python -m pytest -q   # only the tests that need no database; the summary still says what was skipped
python -m pytest -q --cov --cov-report=term-missing   # with coverage
python -m evals.ood          # both parts of the out-of-distribution eval; --heard-only needs no database
lint-imports                 # the design contracts
python -m chaos.run race     # fixtures whose name contains a word
psql -v ON_ERROR_STOP=1 -d harness -f db/checks.sql     # 179 accept/reject cases, rolled back
db/race.sh 8                 # the race in SQL alone, in a scratch database (`make race-sql` in the stack)
```

## Sample data

Everything under `examples/` is synthetic: no real company, person, registry number or system.
Addresses use the reserved `.example` domain, and the stack only mails that domain. Dates in
`records.json` are relative (`D+2T08:00` is two days from today at 08:00), so the demo does not
go stale.

## License

All rights reserved. No license is granted to use, copy, modify or distribute any part of this
repository without written permission. See [LICENSE](LICENSE).
