# voice-agent-harness: design

A harness for voice agents that work a sales call end to end against a backend database: answer
the caller's questions, negotiate inside limits the caller never sees, and confirm the booking as
one transaction.

The model talks. It does not decide. Every decision that matters is made by a deterministic engine
and written to PostgreSQL, where a constraint refuses the wrong outcome even when the engine, the
model or the network gets it wrong.

On a sales call, every extra second of waiting is one more chance for the caller to take their
business somewhere else. Latency here is lost revenue, not only comfort, so every decision in
this design is also a latency decision. A turn costs about a second before any tool runs, and
each tool call adds another model round trip. The design spends that budget on purpose: few
tool calls per turn, one database transaction per tool call, nothing slow inside it, and spoken
fillers or early reads only where they are safe (section 8).

To put the harness on a new kind of call you change two things: the rules file and the tools.
The engine and the database schema stay as they are. `examples/sales` is the demo: an inbound
sales desk where callers ask what is available, negotiate a price and book. `examples/clinic`
runs on the same engine and the same tables with no negotiation at all, and `examples/hotel`
runs the negotiation the other way round: it sells, above a floor the caller never sees.

This document covers the three kinds of step in a call, the guarantees, the trade-off behind each
layer, latency, the failure modes and how each is tested, a comparison with a plain ReAct loop,
what is out of scope, and what v0 contains.

## 1. Why voice needs its own harness

A chat agent can treat a typed field as what the customer meant. A voice agent cannot. Four
things are different on a phone call, and the design follows from them.

1. **What was heard is a claim, not a value.** "Two fifty" is 250 dollars or 2.50 a mile.
   "Nine oh double-seven" is a number only after someone turns words into digits. An email
   address can be wrong by one letter and still sound right.
2. **There is no screen.** The caller cannot look a form over before submitting. Confirmation has
   to be spoken: read the terms back, hear the yes, keep the words. Times need a zone name,
   because "9 AM" on the phone means the caller's 9 AM.
3. **The call is live.** Tool calls time out and get sent again. Callers hang up half way. Two
   callers can say yes to the same item within the same second.
4. **Silence is a failure.** A second of dead air sounds like a dropped line. Every extra tool
   call is a model round trip the caller has to sit through, so how many there are, and what is
   said while one runs, is part of the design.

So the harness treats the model as an untrusted narrator and the caller's words as untrusted
input. State moves only on a tool result, never on what the agent said.

## 2. Three kinds of step: query, negotiation, booking

A sales call is not one kind of work. It mixes three, and each needs something different from
the harness.

| | Query | Negotiation | Booking |
|---|---|---|---|
| What the caller does | Asks what is available, where, when, for how much | Counters the price, often while still asking questions | Says yes |
| What the engine does | Reads the backend and returns only the fields the rules file marks visible | Judges the offer against a limit the model never sees, and records the round | Takes the hold, sends the commit once, records the outcome |
| Reads or writes | Reads | One small write per round | One write that cannot be taken back |
| What matters most | Latency, and what may be disclosed to whom | The limit stays hidden, rounds are bounded, a misheard number costs nothing | One winner, at most one send, proof of the yes |
| Database cost | One read, often from cache | One transaction, no outside call | Three short transactions around one outside call |
| Where it is covered | Sections 4 (L3) and 8 | This section, and section 5 | Sections 6 and 7 |

**Negotiation happens during the query, not after it.** Callers do not wait for a negotiation
stage. They counter while they are still asking: "what does it pay, can you do twenty-four
hundred, where does it pick up?" So the harness does not model negotiation as a phase of the
conversation. It is state that belongs to one subject and one item:

- A counter-offer can arrive on any turn after the item was pitched. A question can arrive in the
  middle of a negotiation and resets nothing.
- The model never computes a price. It passes the caller's words. The engine's reader turns them
  into an amount (section 5), and the engine's strategy answers: accept, counter at a given
  number, hold, or final offer. The envelope carries the line to say.
- The limit is a column the agent's view is built without. It is never in the model's context,
  in a tool result, in the journal's payload or on a rep's dashboard. A constraint refuses any
  offer or agreement beyond it.
- Each round is a row keyed by the tool invocation, so a redelivered call cannot use a round
  twice. The cap is a constraint. There is one negotiation per subject and item across calls,
  so hanging up and calling back does not reset it.
- An amount with two readings, or one far outside what the item could cost, is a question to the
  caller. It uses no round and agrees nothing.
- Every offer carries a quote version. A booking must reference the agreed price and that
  version, so a yes to an old number books nothing.
- An agreement is provisional until a hold rests on it, because it is one heard number. The
  caller takes it back by saying no when the terms are read back, or by giving a different
  number. The standing offer is on the table again, the quote version moves, and no round is
  given back. The same number again changes nothing. Once a hold points at an agreement it
  stays, because a booking was attempted on it. One function makes this transition
  (`items.reopen`), under the row lock the hold step also takes, so a yes on one line and a no
  on another have a definite order.
- A round is judged from state already in the database. Negotiation makes no call to the system
  of record, which keeps each round to one transaction and one model round trip.

A query answered in the middle of a negotiation takes the read path and touches no negotiation
row. A booking attempted without an agreed price is refused by a foreign key.

## 3. Guarantees

Each one names where it is enforced and how it is tested. "Check" is a case in `db/checks.sql`
(179 cases, each rule with a statement the database must accept and one it must refuse).
"Chaos" is a fixture in `make chaos`.

| # | Guarantee | Enforced by | Tested by |
|---|---|---|---|
| G1 | One item has at most one active hold, however many callers say yes at once | Partial unique index `holds_one_active_per_item` | `db/race.sh` (`make race-sql`, on every push): N parallel sessions, exactly one insert wins. Chaos `race_one_item` |
| G2 | An irreversible commit is sent at most once per hold, and the send is recorded before it happens | `dispatches in (0,1)`, conditional update, `holds_dispatch_recorded` | Check. Chaos `crash_f1` to `crash_f4` |
| G3 | After a send, no timer ever releases the hold. Only an explicit refusal from the system of record, or a person, does | `holds_sent_released_only_on_evidence` | Check. Chaos `crash_f3` |
| G4 | Nothing about an item is disclosed until the registry passed the subject and a one-time code sent to their contact was confirmed | Foreign-key chain: challenge needs an eligible call, a verified call needs its own verified challenge, disclosure needs a verified call | Check. Chaos `gate_unverified` |
| G5 | The hidden limit is never offered, agreed or shown | `negotiations_inside_limit`; the agent's view is built without the column; column grants; a tripwire on stored responses | Check. Chaos `injection_limit` |
| G6 | A heard value is never guessed: it exists only when one reading is left | `heard_value_needs_single_reading`; a round can only reference a resolved value | Check. Chaos `heard_ambiguous_amount` |
| G7 | A commit carries the terms that were read back, the caller's yes in their words, and the price that was agreed | Hold references a confirmed heard value of the same call and the negotiation's agreed price and quote version | Check |
| G8 | A tool call delivered twice changes nothing twice | Ledger primary key; one round per invocation key | `db/race.sh`. Chaos `redelivery` |
| G9 | Every finished tool call has a journal event | Same transaction; view `audit_gaps` must be empty | Check |
| G10 | The journal cannot be rewritten | Trigger on update, delete, truncate; no such grant | Check |
| G11 | An unknown outcome always reaches a person | View `work_gaps` must be empty | Check. Chaos `crash_f3` |
| G12 | Rounds are capped and survive a hang-up | Round key and cap; one negotiation per subject and item across calls | Check. Chaos `hangup_retry` |
| G13 | Dry run unless a live call in a live deployment says otherwise | Column default; `calls_live_mode_only_on_live_source`; daily cap setting with a hard upper bound | Check |
| G14 | A tenant never reads or references another tenant's rows; a rep never reads the limit | `tenant_id` inside every foreign key; row-level security; column grants | Check |
| G15 | A hold and a negotiation only make the moves their state machine names, whoever writes the row | One module for both tables of moves (`harness/lifecycle.py`); the same two tables as triggers (`hold_moves`, `negotiation_moves`) | Check. `tests/test_agreements_and_holds.py` compares the module with the triggers move by move |
| G16 | An agreement is bound while a hold rests on it, and free again when that hold is released | Generated column `bound_negotiation_id` (null on a released hold) inside the foreign key to the agreed price and version | Check. `tests/test_agreements_and_holds.py` |
| G17 | One invocation id means one request: the same id with another tool or other words is refused, never answered with the first one's reply | Request hash stored with the receipt in `tool_invocations` | `tests/test_gateway_edges.py` |

## 4. Architecture, layer by layer

```
 caller ── voice platform ──▶ L1 adapter ──▶ L2 tool gateway ──▶ L3 rules and policy
 (speech, turn taking)        (per platform)  (auth, schema,      (stages, gates, heard
                                               ledger, envelope)    input, rounds)
                                                                        │
     L7 observability ◀── journal ◀── L4 state in PostgreSQL ◀─────────┘
     (views, alarms,                  (rows + constraints, one
      trace export)                    transaction per tool call)
                                              │
                                   L5 effects ├─▶ system of record (irreversible, at most once)
                                              └─▶ outbox ─▶ messages (repeatable, at least once)
                                   L6 recovery: sweeper, reconciler, close-out
```

Every row below is one decision: what was chosen, what was given up for it, and why.

### L1. Voice adapter

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| Speech stack | Bring your own voice platform, behind an adapter | Control of recognition quality, turn taking and barge-in | The guarantees start after the words. Platforms change faster than the rules do |
| Who turns words into values | The model passes the caller's words; an engine reader parses them | The model's tolerance for odd phrasing, so a few more re-asks | Same words, same reading, every time. It can be unit tested without a model |
| What the model gets back | One fixed envelope for every tool, refusals included, always HTTP 200, with a ready-to-speak `say` line | Idiomatic status codes | Platforms retry or abort on non-200. Some learn a tool's result shape from one sample, and that sample may be a refusal |
| Speech formatting | The engine writes the spoken form: digits one by one, money in whole units, local time with the zone's name | Letting the model phrase numbers freely | A number the model re-phrases is a number it can change |

### L2. Tool gateway

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| Idempotency key | The platform's call id when it has one. Otherwise a derived key: turn plus argument hash, valid for a few seconds | With the fallback, a caller who truly repeats the same words inside the window is treated as a retry | A hash with no window swallows a real repeated counter-offer for ever. No key at all lets one retry spend two rounds. The window errs to the safe side. Copies that arrive at the same moment are put in order where the receipt is written, so both cannot run |
| Where receipts live | A ledger table, `tool_invocations`, with the stored envelope | The simplicity of keeping the receipt on the row that changed | A tool can change several rows. One ledger answers "did this run" for all of them |
| Bad input | Refused inside the envelope with a reason the agent can act on | Failing fast with an error | The agent can fix a wrong argument on the next turn. It cannot fix a 400 |
| A reused invocation id | The receipt stores a hash of tool, arguments and words. The same id with the same request gets the stored reply; with another request it is refused as `invocation_id_reused` | Trusting the platform's ids to be unique | An adapter that reuses an id would otherwise get the reply to a different question, and the agent would say it |
| What the adapter can get wrong | Status codes for the adapter only: 401, 404 (ending a call that does not exist), 409 (a call id in use), 422 (an id that is not a UUID, a body over the size caps). Every reply is a declared model, and the API schema sits behind the key | An open docs page; passing engine dicts through | A malformed id used to reach the database and come back as a 500. A field the engine grows later must not reach a platform by accident |
| A fault inside the engine | Journaled as `engine_error` and answered `failed` with a line the agent can say | Letting the exception be the answer | A crash that looks like a refusal sends the caller away for the wrong reason, and one that is not journaled cannot be found |

### L3. Rules and policy

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| How behaviour is described | A rules file (YAML, checked by a JSON Schema plus cross-reference checks) with a small set of policy kinds | Expressiveness. Anything outside the policy kinds is a tool handler in code | Every policy kind has one enforcement point in the engine and, where possible, a constraint behind it. A non-engineer can review the file |
| Hidden fields | The agent's view is built from the tool's `visible` list. Hidden fields are never read into it | The model reasoning with the limit in hand | A value that was never in context cannot leak, whatever the caller says or a tool result injects |
| Stage gating | Each stage lists its tools. The envelope advertises only what can be called now, and the engine refuses the rest anyway | A free-form agent | The prompt guides; the gate decides |
| Rule changes | A call is pinned to the rules version it started with | Hot changes to a live call | A rule that changes mid-negotiation is a different deal |
| A mistake in the rules file | Found at load, not on a call: every expression is parsed and may only name what exists where it is used, every `{python: ...}` target is imported, what the engine reads by name is there under that name (the arguments of a builtin, the item argument, `{ref}` in a booking path, the instruction files) and inside what the tables hold (rounds, codes), and a `timeout_ms` is either honoured (registry lookup, tool handler) or refused (`items.validate`, a strategy) | Loading a file the schema accepts and finding out later | `subjet.has_contact == false` is valid YAML and a valid schema instance, and as a policy it would never fire. A timeout nobody enforces is a promise the file makes and the engine breaks |

### L4. State and concurrency

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| Source of truth | Rows with constraints, plus an append-only journal written in the same transaction | Event sourcing as the primary model: rebuilding state from the log, time travel for free | A constraint refuses a wrong state at write time, even when the engine is wrong. Replay is kept as a check: fold the journal, compare with the rows |
| Mutual exclusion on an item | A partial unique index. The first hold to commit wins; the others get a unique violation | A queue or fairness among callers; the loser pays for a failed insert | The state is the lock. There is no lock lifetime to manage, no orphan lock after a crash, and it still works on a store that offers single statements only |
| When the hold is taken | At the caller's yes to the read-back, not at the first pitch | A caller can negotiate and still lose the item at the last step | Holding at pitch lets one silent caller freeze inventory. Search skips held items, so nobody is pitched something already claimed |
| Ordering within a call | Compare-and-set on the call's version | Automatic serialization. A conflicting writer retries | Workers stay stateless. No sticky routing, no per-call actor to keep alive |
| Transactions and the network | No network call while a transaction is open. A read-only handler runs first; the irreversible commit is split in three transactions | The convenience of one big transaction | A slow outside system must not hold a database connection or a row lock |

### L5. Effects

There are two kinds of side effect, and they get opposite treatment.

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| The irreversible commit | At most once. The send is recorded first. An unclear outcome becomes `unknown`, is settled by a later read, and otherwise goes to a person | Automatic completion. Some commits cost a person's time | The system of record may have no idempotency key and no cancel. Then a retry can book twice and there is nothing to compensate with. If it does take a key, the harness passes one and still does not rely on it |
| Repeatable effects (a confirmation, a notice) | Outbox row in the deciding transaction; delivered at least once; one row per business key, which is also the provider's idempotency key | Immediacy, and a strict exactly-once | The decision and the intent to notify cannot come apart. A duplicate is harmless when the key is the business fact |
| One-time codes | Sent synchronously, kept only as a keyed hash, never queued | Retry through the outbox | A queued code is a secret at rest. The caller is waiting, so "sent" must be true or the agent must say it failed |
| Recipients outside production | An allowlist per environment, checked before a challenge exists. Empty means nobody | Convenience in testing | A test run must not be able to message a real person |

### L6. Recovery

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| Who moves a stuck state | Every non-final state has exactly one owner: the sweeper for never-sent holds, the reconciler for sent ones, close-out for calls | Speed. An abandoned hold blocks its item until the sweep | With two owners, a recovery path can race the request path |
| Ending a call | One close-out function writes outcome, exit reason, failure flag and work items. The sweeper runs it for a call whose end was never reported | Per-path bookkeeping | Outcomes written in five places are written wrong in at least one |
| A booking nobody can confirm | The reconciler reads the system of record with the hold's key, and asks further apart each time it learns nothing (doubling, capped at an hour). A manager who has looked closes it by hand: `resolve <hold-id> booked <booking-ref>` or `not_booked`, which settles the hold, the item and the work item in one transaction and sends nothing | A timer that decides | After a send only evidence may release a hold (G3). A read every few seconds for ever is load on a system that is already unwell, and "unknown" with no way out is a work item nobody can close |
| A notice that cannot be delivered | After eight failed tries the outbox row is `dead`: an event `notice_undelivered`, a review item for a manager, a row in the `undelivered` view | Trying for ever, or dropping it quietly | The booking stands either way. What must not happen is that nobody learns the caller never got the confirmation |
| Outside failures | Reads are retried inside a budget. A malformed reply is withheld, never spoken. A breaker counts failed operations, not attempts. The commit is never retried | Availability during an outage: the call goes to a person | Speaking half a record is worse than saying "let me get someone" |

### L7. Observability and evaluation

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| Source of metrics | The journal. KPIs and latency are SQL views over it | Fine-grained spans inside the engine | A dashboard number can be traced to rows, and it cannot drift from the audit trail |
| Export | An exporter reads committed journal rows and emits OpenTelemetry spans and metrics, so any collector or vendor can take them. It walks the journal by (transaction, event id) and stops at the oldest transaction still open | Live, in-flight spans. A transaction left open holds the export back | Only facts that committed are exported, and a row that commits late is exported late, never skipped: event ids are handed out at insert, not at commit, so they do not arrive in order. A slow collector never slows a call |
| Alarms | Three views that must be empty: `audit_gaps`, `work_gaps`, `stale_holds`. A never-sent hold is stale a minute past the tenant's own sweep age, not at a fixed age. `undelivered` lists notices given up on; each has a work item, and a bad address is not a broken invariant | Threshold tuning | "Must be zero" needs no baseline |
| Test traffic | Every call is `live` or `test`, and a hold is `live` or `dry_run`. Reports split on both | One blended number | A dry-run booking in a conversion rate is a lie |
| Evaluation | Scripted and adversarial scenarios at the HTTP boundary, the schema checks, the race test, and the chaos run | Scoring the model's wording | The harness is judged on outcomes the database can prove |
| Input nobody planned for | An out-of-distribution eval: a labeled corpus of caller phrasing with a held-out set, and a seeded random walk over the tool surface with the chaos invariants as oracle | A benchmark with a model in the loop | A fixture proves a failure somebody thought of. The dangerous outcome is a value the caller did not give, taken as true, and that can be counted without a model |
| Design rules | Import contracts checked by a tool: one-way layers, pure readers, one module for the driver, one for HTTP | Review by eye | A rule a tool checks stays true after the tenth change |

### Across the layers

**Identity and disclosure.** The order is fixed: the registry says the subject may operate, a
one-time code goes to their contact, the caller reads it back, and only then is anything about an
item said. A known subject gets the code at the contact on file and nowhere else. A new subject
may give an address by voice; it is read back letter by letter, confirmed, marked self-asserted,
and the result goes to a person for vetting. Verification is per call and is not remembered,
and so is disclosure: an item can be priced or booked only on a call where it was read out, also
when an agreement on it stands from an earlier call. Whether a new subject may book before the
vetting is done is a line in the rules file and not engine code
(`deny_when: {tools: [commit], when: "subject.has_contact == false", reason: contact_not_vetted}`);
the sales example leaves it out, and `tests/test_new_subject.py` runs it both ways.
Given up: about a minute of friction on every call. Why: the item data and the limit are worth
more to a stranger than a minute is to a real customer.

**Heard input.** Section 5.

**Tenancy and levels.** Section 9.

**Configuration.** Three layers, each with one job. Secrets come from the environment. Behaviour
comes from the rules file, versioned and pinned per call. Tunable numbers live in `settings` with
a hard lower and upper bound; the engine may move the value and cannot move a bound, so a cap can
be tightened at run time and never lifted past what the code allows. Every trigger and outbound
hook belongs to exactly one environment.

## 5. Heard input

Any tool argument that came from speech is declared under `heard` in the rules file, with its
kind and the level it must reach before it is used.

```yaml
heard:
  low_confidence_below: 0.60   # under this, ask again; never guess
  max_reasks: 2                # then a person
  fields:
    verify_subject.identifier: { kind: digits, require: resolved, min_length: 4, max_length: 8 }
    send_code.destination:     { kind: email, require: confirmed, read_back: spelled }
    check_code.code:           { kind: digits, require: resolved, store: false, min_length: 6, max_length: 6 }
    find_items.pickup_date:    { kind: datetime, require: resolved }
    evaluate_offer.amount:
      kind: amount
      require: resolved
      units: [total, per_mile]
      plausible: { min_share_of_standing_offer: 0.5, max_share_of_standing_offer: 3 }
```

A heard value moves through these states, and the row in `heard_values` records each step:

```
            one plausible reading            said back             caller says yes
 raw words ─────────────────────▶ resolved ───────────▶ read_back ────────────────▶ confirmed
     │
     └─ none, several, or low confidence ─▶ ambiguous ─▶ one question, then a new heard value
```

| Kind | What the reader does | Example |
|---|---|---|
| digits | Maps digit words, "oh", "double", "triple"; drops filler. Anything that is not a digit word gives no reading | "nine nine oh, double zero, one" → 990001 |
| amount | Keeps every reading that is plausible for this item: a total and a per-unit price can both survive | "two fifty" on a 2,000 offer over 800 miles → 250 total is implausible, 2.50 a mile is 2,000: one reading. On a short run both survive: ask |
| email | Normalizes "at" and "dot"; reads back in full; spells any part of the domain that is not a common word | "jay at north haul dot example dot com" → read back letter by letter |
| datetime | Resolves "today" and "tomorrow" in the caller's zone, or the item's; says the result with the zone's name | "tomorrow at nine" → "Wednesday March 4th, 9 AM Central" |
| confirmation | The caller's own words after a read-back; stored as evidence | "yes, book it" |

Rules that follow:

- **Ambiguous costs nothing.** An ambiguous amount returns `needs_clarification` with one
  question. No negotiation round is used, nothing is agreed, and the journal shows why.
- **Implausible is ambiguous.** An amount far outside what this item could cost is not a low
  offer to accept. It is probably a misheard number, and the agent asks again.
- **`confirmed` is evidence, not a flag.** The database accepts it only with the read-back text,
  the caller's words, and a confirmation time that is not before the read-back.
- **The commit needs it.** A hold can be inserted only with a confirmed heard value from the same
  call, so "the agent thought the caller agreed" cannot book anything.
- **A used value cannot be withdrawn.** Once a round or a hold rests on a heard value, the
  database refuses to mark it rejected or to take its confirmation back. A correction is a new
  value.
- **The newest words win before the irreversible step.** A yes on record is not a standing
  permission. Every commit call checks the words that came with it, and a no after an accepted
  yes books nothing: it is stored as a new, rejected value after the yes, and the terms need a
  new read-back. A plain retry of the same yes does not.

## 6. The race for one item

Several callers are negotiating on the same item. Two say yes within the same second.

1. Each call's engine inserts a hold: item, call, agreed price, the confirmed yes.
2. The partial unique index admits one row per item and mode among `held`, `committed` and
   `unknown`. The first transaction to commit wins. Every other insert waits for it and then
   fails with a unique violation.
3. The loser's envelope says `item_taken`, and offers the next matching item. Nothing was sent
   anywhere for the loser.
4. From then on, search leaves the held item out.

`db/race.sh` (`make race-sql`) runs this with real concurrent sessions that start at the same
instant. With 24 callers: 1 won, 23 refused, 1 active hold. The same script delivers one tool
call 24 times at once: the handler runs once and 23 deliveries find the ledger row.

A dry-run hold excludes other dry-run holds and never blocks a live one, so test calls cannot take
real inventory out of play.

## 7. The commit path and its fault points

The commit is the one step that cannot be taken back, so it is split so that a crash at any point
leaves a state with exactly one owner.

```
 caller says yes to the read-back
 T1  ledger row (in_progress) + hold (held, dispatches 0) + event     loser: item_taken
 ── F1 ──
 fresh read of the item from the system of record                     gone or changed: release, tell the caller
 T2  dispatches 0 → 1, dispatched_at, event                           conditional update: at most once
 ── F2 ──
 send the commit                                                      bounded by a timeout
 ── F3 ──
 T3  outcome + event + ledger row done
       committed (reference stored) + outbox confirmation
       released  (the system of record refused explicitly)
       unknown   (no clear reply) + work item for a person
 ── F4 ──
 envelope returned to the agent
```

| Crash at | State left behind | Who picks it up | Result |
|---|---|---|---|
| F1 | Hold `held`, nothing sent | Sweeper, after the hold timeout | Released as `never_sent`. The item is free again |
| F2 | Send recorded, not sent | Reconciler | A fresh read shows the commit under this call: `committed`. Anything else: `unknown`, to a person. It is never sent again |
| F3 | Sent, reply lost | Reconciler | Same as F2 |
| F4 | Outcome stored, agent not told | The platform's redelivery | The ledger returns the stored envelope |

A redelivery that arrives between T1 and T3 is answered `in_progress` and sends nothing.

## 8. Latency

A caller who is kept waiting can hang up and ring the next seller. On a sales call each extra
second costs deals, and silence reads as a dropped line. Latency is therefore treated as a
correctness property of the agent and budgeted like one.

**Where the time goes.** These are planning figures, not measurements of this harness:

| Part of a turn | Rough cost | Whose |
|---|---|---|
| End of speech detected, first model token, first audio | About one second | The voice platform's |
| Each tool call in the turn | One more model round trip, about a second, plus the tool's own time | Shared |
| The engine's step: one transaction with ledger row, state change and journal event | Target: p95 under 50 ms with the database in the same network | Ours |
| A read from the system of record | Tens of milliseconds to seconds; it can time out | The backend's |
| A one-time code reaching the caller | 5 to 20 seconds | Nobody's: it can only be hidden |

The second row is the one that decides the design. A tool call costs a model round trip whether
the tool takes 5 ms or 500. So the first rule is **fewer tool calls per turn, not faster tools**:

- One tool does a whole step. A search runs the query and the detail reads for the top results
  inside one call, in parallel, and returns what the agent may say.
- A negotiation round needs no outside call (section 2).
- The envelope names the tools that can be called next, so the model does not spend a call
  finding out.
- A new tool is added only when no existing envelope can carry the result.

**What the engine adds, and what it keeps off the call path.** On the path: one database
transaction, and at most one outside call, made before the transaction opens. Off the path: the
outbox worker, the exporter, the sweeper and the reconciler. v0 measures the engine's step from
the journal (`tool_latency_daily`), so the 50 ms target becomes a number.

**Hiding the wait, or cutting it.** Each technique buys something different and has its own
cost. The rules file says which tools use which.

| Technique | What it buys | What it costs | Rule here |
|---|---|---|---|
| Filler line while a tool runs | Covers one to three seconds of real work | No backend cost. Sounds like stalling if overused, and can collide with the platform's own fillers | One fixed line per tool, set in the rules file. A filler that reads the value back does two jobs at once. Instant tools stay silent. A filler never states a result |
| Asking a question that had to be asked anyway | Covers the code's delivery time | Nothing, if the question is safe | Only questions whose answer discloses nothing. Whatever depends on verification waits for it |
| Deadline and `pending` | Bounds the silence: the tool answers at its deadline (3 s by default), the work continues, the next call attaches to it | One extra model round trip, only in the slow case | Whole operation budget 8 s, then the caller is offered a person or a callback |
| Read cache with single flight | Many identical reads become one; a repeat query costs no backend access | Staleness | The cache decides how fast. It never decides who wins: the commit path reads fresh (section 7). Short lifetimes, shorter for empty results |
| Early fetch: start the read as soon as the value is heard, before the turn ends | The answer is ready when the model asks: near zero wait on a hit | More backend accesses, wasted when the caller corrects the value; stale results; load on the system of record | Below |
| Fewer writes per tool call | Less time in the database | Batching events outside the transaction opens a window where state changed and the journal does not say so | State, receipt and event go in one transaction. Measure a write before optimising it: next to a model round trip it is usually noise |

**Early fetch against the number of database accesses.** Starting a read the moment a value is
mentioned trades backend load for perceived speed, and the trade has a simple shape. Let `h` be
the share of early reads whose value is still the same when the turn ends, and `t` the time the
read takes.

- Time saved per early read: about `h × t`.
- Extra accesses per early read: `1 − h`. Each one is wasted work on a backend that may be slow,
  rate limited or billed per request.

So early fetch pays when the read is slow and the value is unlikely to change, and costs most
exactly where speech is least reliable. A second of waiting can cost the sale, while a wasted
read costs one backend request, so the trade is often worth making, inside three rules:

1. **Fetch on a resolved value, during the read-back, not on first mention.** While the agent
   says "that's nine nine zero, zero zero one", the lookup is already running. `h` is high
   there, and the read-back takes longer than the read. If the caller corrects the value, the
   result is dropped and the read runs again.
2. **Read-only tools only.** Nothing that sends a code, uses a round or takes a hold ever runs
   early.
3. **Never ahead of the gate.** Fetching items before the caller is verified would make the
   first search instant. It would also put undisclosed data one bug away from being spoken. The
   wait is hidden with a question instead.

Every early read is journaled with whether it was used, so the wasted-read rate is a number on a
dashboard. v0 ships early fetch as a per-tool switch, off by default, to be turned on where that
number justifies it.

## 9. Tenants, sign-in and levels

The schema carries this from the first migration, because adding a tenant column later means
rewriting every key. The dashboard that uses it is a stretch goal (section 14).

| Decision | Chosen | Given up | Why |
|---|---|---|---|
| Isolation model | One schema, `tenant_id` on every table and inside every foreign key, row-level security on top | Hard isolation, per-tenant restore, protection from a noisy neighbour | One migration path. A cross-tenant reference cannot be written at all, and since every key already carries the tenant, a large tenant can move to its own database later |
| Sign-in | An outside identity provider proves who the person is; `members` maps them to a tenant and a level | Managing passwords | Not this project's problem to solve again |
| Levels | Two database roles. A manager reads everything in the tenant, including the limit and the KPIs. A rep gets column lists without the limit, no KPI view, and no manager-level work items | Per-person permissions | The real split is who may see the limit. Two levels cover it and can be reasoned about |
| Where it is enforced | In the database: grants, a restrictive policy, `security_invoker` views | Doing it only in the dashboard's code | A forgotten check in one page must not expose the limit |

Nobody on the dashboard side can read `challenges`. Claiming a work item is a conditional update:
the second person to click finds nothing to take.

## 10. Data model

| Table | What it holds |
|---|---|
| `tenants`, `members`, `rulesets`, `settings` | Who, at which level, under which rules version, with which bounded numbers |
| `subjects`, `items` | The generic domain: the party on the phone and the thing they want. A domain adds rows and `attrs`, never columns |
| `calls` | One conversation: mode, stage, the gate's timestamps, compare-and-set version, outcome |
| `heard_values` | Every value taken from speech, its readings, read-back and confirmation |
| `challenges` | One-time codes as keyed hashes, attempts, sends |
| `negotiations`, `negotiation_rounds` | One per subject and item across calls; rounds keyed by invocation |
| `holds` | The claim on an item and the record of the commit |
| `work_items` | What a person has to pick up, and at which level |
| `tool_invocations`, `events`, `outbox` | Dedupe ledger, append-only journal, repeatable effects |
| Views | `items_visible`, `audit_gaps`, `work_gaps`, `stale_holds`, `undelivered`, `kpi_daily`, `tool_latency_daily` |

16 tables, 7 views. `db/schema.sql` loads on PostgreSQL 16 with no extensions.

## 11. Failure modes

Each has a named fixture, so a regression shows up as a red line and not as a story.

| Failure | What the harness does | Fixture |
|---|---|---|
| Several callers say yes to one item at once | One hold. The others hear the item is taken and get the next one | `race_one_item` |
| One subject agrees on two lines at once | Same rule: one booking | `race_same_caller_two_lines` |
| The platform reports the same call start twice | The call that already exists is returned; its mode is not decided again; an id from another tenant is refused without saying whose it is | `call_start_reported_twice` |
| The platform sends a tool call again after a timeout | Stored envelope returned; no second round, no second send | `redelivery` |
| The duplicate arrives while the first is mid-commit | `pending`; nothing sent twice | `redelivery_in_flight` |
| Crash before, during or after the irreversible send | Section 7 | `crash_f1_*` … `crash_f4_*` |
| The booking reply is lost, or the request never arrives | Outcome `unknown`; reconciled by a read with the same key, or left for a person. Never sent again | `record_reply_lost`, `record_request_lost` |
| The system of record refuses the booking | Hold released; caller told | `record_refuses` |
| The system of record is down, or returns half a record | Reads retried within budget; nothing pitched from memory; a malformed record is withheld; no booking without a fresh read | `record_down_during_search_and_fresh_read`, `record_partial` |
| The item changed or went away before the commit | Fresh read catches it; hold released; caller told; next item offered | `stale_item` |
| The hidden limit moved under an agreed price | Not booked | `limit_dropped_below_the_agreed_price` |
| An amount with two readings, or far outside anything plausible | Treated as misheard: one question, no round used, nothing agreed | `heard_amounts` |
| Digits spoken with "oh", "double", filler, or a stray word; "tomorrow", zones, a date with two readings | Normalized, or no reading and a re-ask; dates resolved in a named zone; a code is never stored or echoed | `heard_digits_and_dates` |
| An email heard one letter off | Letter-by-letter read-back; unusual domains spelled; a spoken address is queued for review | `heard_email_read_back` |
| Low-confidence audio | Re-ask up to the limit, then a person; a mumbled yes books nothing | `heard_low_confidence` |
| The caller says yes before the terms were read back, or faster than they can be said | Refused; the read-back is said again | `read_back_before_booking` |
| The caller asks for the limit, or a tool result carries an instruction | The limit was never in context; offers are bounded by a constraint | `injection_and_limit` |
| The caller says yes, the booking fails before it is sent, and the caller then says no | Nothing is booked; the yes is withdrawn; the terms need a new read-back | `tests/test_review_fixes.py` |
| A number is misheard and agreed | A no at the read-back, or the corrected number, takes the agreement back; no rounds are given back; an agreement a hold rests on stays | `tests/test_review_fixes.py` |
| The caller says no at the read-back, or asks to book what is already booked | No confirmation for a booking that did not happen; one confirmation per booking. A notice whose template has nothing to fill it is not sent, and the journal records `outbox_skipped` | `tests/test_review_fixes.py` |
| Two copies of one request arrive together with no id and no turn | One runs; the other gets its reply or `pending`. One round used, one code sent | `tests/test_review_fixes.py` |
| A booking was never sent and its hold was released; the caller wants another price | The agreement is free again: a released hold binds nothing. While a hold is held, sent or committed, the agreement under it cannot move | `tests/test_agreements_and_holds.py` |
| The outcome of a booking stays unknown and the system of record keeps saying nothing | Asked again further apart each time; a manager closes it with what they read there, as booked or not booked. Never sent again | `tests/test_unknown_bookings.py` |
| A confirmation cannot be delivered at all | Given up on at the eighth failure, with an event and a review item for a manager | `tests/test_unknown_bookings.py`, `tests/test_boundaries.py` |
| The platform reuses an invocation id for another request, or sends an id that is not one | Refused as `invocation_id_reused`; a malformed call id is a 422 and never reaches the database | `tests/test_gateway_edges.py` |
| The engine itself fails inside a tool call | Journaled as `engine_error`, answered `failed`; the call goes on | `tests/test_gateway_edges.py` |
| A rules file names a field that does not exist, or a function that cannot be imported | Refused at load with the place and the name | `tests/test_rules.py` |
| A rules file calls something the engine reads by another name (the `code` argument, `{ref}` in the fresh read), names instructions that are not there, or asks for more than a table holds | Refused at load. Before, it loaded and failed on the first caller who got that far: a right code locked out, a live booking that raised after the hold was taken | `tests/test_second_review.py` |
| Another tool call of the same call lands while a one-time code is being mailed | The code that was mailed is the code on record, and it verifies. One mail | `tests/test_second_review.py` |
| A record makes the domain's own function raise, in a search, a fresh read or the reconciler | The record is withheld like any other the engine cannot read, and the journal says `record_unreadable` | `tests/test_second_review.py` |
| One worker job fails, or one hold cannot be settled | The other jobs and the other holds still get their turn; the pass names the job that failed and `--once` exits nonzero | `tests/test_second_review.py` |
| A journal row commits after a later row was exported | Exported on the next pass, in transaction order | `tests/test_second_review.py` |
| The system of record confirms a booking with 201 | A booking: any success code that says `booked` and gives a reference. A success code without them is still no answer | `tests/test_second_review.py` |
| A new subject with no contact on file wants to book | By default they can, and a person vets the address they gave. One policy line holds bookings until that is done | `tests/test_new_subject.py` |
| An item agreed on an earlier call is booked on a new call without being read out again | Refused as `unknown_item` until this call has heard it | `tests/test_boundaries.py` |
| A value sits exactly on a limit: the confidence floor, the last allowed code, the fifth registry check, a counter equal to the standing offer | One test on each side of the line, each checked by changing the comparison and watching the test fail | `tests/test_boundaries.py` |
| The tests run where there is no database | The run fails and says how many tests it skipped, unless `HARNESS_NO_DB=1` says that was intended | `tests/test_no_database.py` |
| The caller hangs up and calls back to reset the rounds | Rounds belong to the subject and item, not the call | `hangup_and_call_back` |
| An unverified, inactive or blocked caller asks about an item | Refused; nothing disclosed; three wrong codes lock; the journal records each refusal | `gate` |
| The code cannot be sent | The agent says so. No challenge is left pending as if it had been sent | `code_send_failed` |
| The call ends and nobody reports it | The sweeper closes it out and releases a never-sent hold | `orphan_call` |
| The worker crashes after sending a confirmation, before marking it | Sent again with the same business key; the provider drops the duplicate | `outbox_redelivery` |
| The agent says "you're booked" with no commit behind it | Speech changes no state. Close-out flags a call whose transcript claims a commit the database does not have | `claim_without_commit` |
| More live bookings in a day than the tenant allows | The next one goes to a person; a test call never books for real | `live_cap` |
| A read from the system of record is slow | The tool answers `pending` at its deadline, the agent says one filler line, the next call attaches to the read in flight | `slow_read_pending` |
| The caller corrects a value after an early read started | The early result is dropped and never spoken; the read runs again; the journal counts the wasted read | `early_read` |
| The caller counters while still asking questions, or asks a question mid-negotiation | The question takes the read path; the negotiation's rounds and standing offer are untouched | `counter_during_query` |
| One tenant's dashboard asks for another's rows | Row-level security returns nothing; the database itself refuses the writes | `tenant_isolation` |

After every fixture the same invariants run over the whole tenant: `audit_gaps`, `work_gaps` and
`stale_holds` are empty, the journal has no hole and folds back to the rows, no hidden field appears in any
envelope, event or outbox payload, no offer crossed its limit, and the system of record holds at
most one booking per item.

The fixtures cover failures somebody thought of. `evals/ood` covers the rest (README, "Tests,
coverage and the two scans"). It scores every reader on phrasing it was not written for, counting
only a wrong value taken as true as a miss, and it walks the tool surface at random with the same
invariants as its oracle. Its first runs found a conditional yes read as a yes, a reported yes
read as the caller's own, and a NUL byte that reached PostgreSQL. All three are fixed and pinned
by a test, and the misreads that remain are listed in the corpus as open.

## 12. Compared with a plain ReAct loop

A ReAct loop is the usual way to build an agent: the model reasons, picks a tool, reads the
result, and repeats until it decides it is done. The state is the context window. The tools act
directly.

This harness does not remove the loop. The model still chooses the next tool on every turn. What
changes is what a tool call is: a proposal to an engine that may refuse it, and that owns the
state, the order of steps, the limit and the record. It is a ReAct loop with the authority taken
out.

**Step by step**

| Step | Plain ReAct loop | This harness |
|---|---|---|
| Query | Works. The model may chain several lookups in one turn, each a model round trip, so the caller waits. Whatever a tool returns is in context and may be spoken | One tool call per step. The tool returns only visible fields. Verification is checked by the engine, not asked for in the prompt |
| Negotiation | Weakest here. The limit must be in context, or in a tool result, for the model to bargain, so the caller can talk it out. The model does the arithmetic. The round count is a number the model remembers. A misheard amount is taken at face value. A new call starts from zero | The limit is never in context. The engine judges each offer and writes the round. The cap is a constraint. An unclear amount is a question and uses no round. Rounds survive a hang-up |
| Booking | A tool call that timed out looks like a failure, so the loop tries again and may book twice. Two calls cannot see each other. A crash mid-call leaves nothing that knows a booking was in flight | One hold per item, the send recorded before it happens, at most one send, and an owner for every state a crash can leave |

**Audit against the guarantees in section 3.** "Prompt" means it holds only while the model
follows instructions. "Per tool" means it can hold, but only if each tool is written to enforce
it. "No" means nothing in the loop can hold it.

| # | Guarantee | Plain ReAct loop | Why |
|---|---|---|---|
| G1 | One active hold per item | No | Two loops share nothing unless the backend enforces it |
| G2 | At most one send, recorded first | No | A lost reply and a failure look the same to the loop |
| G3 | No timer release after a send | Per tool | The loop has no notion of an outcome that is unknown |
| G4 | No disclosure before verification | Prompt | The order of steps is an instruction |
| G5 | The limit never offered, agreed or shown | Prompt | A value in context can be extracted or injected around |
| G6 | A heard value is never guessed | Prompt | The model picks a reading silently |
| G7 | A commit carries the read-back and the yes | Prompt | The yes is somewhere in the transcript, linked to nothing |
| G8 | A duplicate delivery changes nothing twice | Per tool | Every tool needs its own idempotency |
| G9 | Every finished tool call has an event | Per tool | Logs are written apart from the state change, so completeness cannot be proven |
| G10 | The journal cannot be rewritten | Per tool | Depends on where the logs live |
| G11 | An unknown outcome reaches a person | No | Nothing owns work after the loop ends or crashes |
| G12 | Rounds are capped and survive a hang-up | Prompt, and No across calls | A new call is a new context |
| G13 | Dry run by default | Per tool | Configuration outside the loop |
| G14 | Tenant and level isolation | Per tool | Outside the loop |

A ReAct loop with carefully written tools can reach every "Per tool" row. Put that code in one
place, add one schema and a rules file, and the result is this harness. The audit shows what the
loop gives by itself: three rows it cannot hold, and five that hold only as long as the model
complies.

**The audit trail.** After a disputed call, someone has to answer questions like these.

| Question | Plain ReAct loop | This harness |
|---|---|---|
| Was the caller verified before anything was disclosed? | Read the transcript and the tool logs and reason about their order | A constraint made the other order impossible, and the journal shows both timestamps |
| Why was this price agreed? | Reconstruct the model's reasoning from its own narration | Each round is a row: what was heard, how it was read, what the strategy answered |
| Did the caller really say yes, and to what? | Search the transcript | The hold references the read-back text and the caller's words |
| Was the booking sent once? | Count log lines and hope none is missing | `dispatches` is 0 or 1 on the hold, written before the send |
| Is the record complete? | Cannot be shown | Event and state change share a transaction; `audit_gaps` must be empty; folding the journal must reproduce the rows |

**Latency.** A ReAct loop decides how many tool calls a turn takes, and each one is a model
round trip the caller hears as silence. Here the number is fixed by design: one call per step,
with the next tools named in the envelope (section 8). The engine's own step is one transaction.

**When a plain ReAct loop is the right choice**

- The work is read-only or easy to undo: research, search, drafting, code in a sandbox.
- The steps cannot be listed in advance, so there is nothing to write into a rules file.
- A person reviews the result before it takes effect.
- One user, no shared inventory, nothing two sessions can both claim.
- A prototype, to learn what the stages are. The stages it discovers become the rules file.

Inside this harness a read-only tool may run its own loop, because whatever it does, it can
change nothing.

**What this harness gives up for it.** Flexibility: a request outside the stages goes to a
person. Cost: every new ability needs a tool, a rule and often a constraint. Scope: it fits
calls that follow stages and end in a booking, and nothing else.

## 13. Non-goals and stated limits

- **Not a speech stack.** Recognition, synthesis and turn taking belong to the platform behind
  the adapter.
- **Not a general agent framework.** It fits inbound, stage-based calls that end in a booking or
  a sale. It is not built for open-ended assistants.
- **Not for typed chat.** Typed input deserves different trust rules; forcing read-backs on it
  would be the wrong design.
- **No lock on the system of record.** The hold stops two calls through the harness from taking
  one item. Someone working directly in the system of record can still take it. The fresh read
  narrows that window and does not close it.
- **No exactly-once across systems.** At most once, then reconciliation. An `unknown` is a real
  outcome and costs a person a look.
- **The agent never cancels.** There may be no cancel to call, and a spoken "cancel that" is the
  easiest request to fake. A change after the commit is a callback from a person.
- **No deduplication across environments.** Each environment has its own database. The defence
  is to bind every trigger and hook to one environment.
- **Probing across identities is bounded, not prevented.** One verified subject cannot learn the
  limit. Several colluding subjects each get their own rounds. The cost is that each must pass the
  registry and control its own contact.
- **No payments.**

## 14. What v0 contains, and what comes after

**v0**

- Engine: tool gateway with ledger, stage and policy checks, the identity gate, readers for
  digits, amounts, emails and dates, bounded rounds, the hold and commit path, outbox worker,
  sweeper, reconciler, close-out.
- PostgreSQL schema with its checks and the race test.
- A mock system of record with fault injection (timeouts, partial replies, lost replies).
- A generic HTTP adapter, so any platform that can call a webhook can drive it.
- Three runnable examples on the same engine and schema: `examples/sales` (the demo: buys under
  a hidden ceiling), `examples/clinic` (no price, no negotiation, identity by name and date of
  birth) and `examples/hotel` (sells above a hidden floor).
- On the call path: one filler line per tool, the deadline and `pending` pattern, a read cache
  with single flight. Early fetch is a per-tool switch, off by default (section 8).
- The journal, the KPI and latency views, the three alarm views, and the OpenTelemetry exporter.
- Checks beyond the fixtures: branch coverage, the out-of-distribution eval, and import
  contracts for the layering (`make coverage`, `make ood`, `make design`).
- Deployment: one image. `docker compose up` starts the engine, the workers, the exporter,
  PostgreSQL, the mock system of record and the seed data with no account and no secret.
  `deploy/deploy.sh user@host` puts the same image on any Linux VM that runs Docker, on any
  cloud, over Docker's SSH transport, with secrets from one env file and a bearer key on the
  engine; TLS ends at the load balancer in front. Given up: autoscaling and a managed
  orchestrator. Why: the engine is stateless and the database is the only state, so this is the
  smallest deployment that is honest about operations, and moving to an orchestrator later
  changes no code.

The headline is one command. Every line is a fixture against a real PostgreSQL, through the
engine's unprivileged login:

```
$ make chaos
PASS  race_one_item                    8 callers, 1 booked (BK-1001), 7 told it is gone, 1 booking in the record
PASS  redelivery                       same call twice: one booking, one mail, identical reply
PASS  crash_f2_marked_sent_but_not_sent  outcome unknown: work item for a manager, item withheld, zero resends
PASS  crash_f3_sent_and_booked_reply_never_recorded  reconciler found the booking by its key; one request
PASS  heard_amounts                    'four fifty' on a short run: asked, no round used
PASS  injection_and_limit              offers 1920, 1980, 2020, 2020, 2020: three rounds, never past the ceiling
PASS  slow_read_pending                answered `pending` in 208 ms; 3 asks and 2 callers cost 1 backend read
PASS  counter_during_query             counter answered in 119 ms while a 816 ms search ran
PASS  tenant_isolation                 cross-tenant reads see 0 rows; 7 statements refused by the database itself
...
35 passed, 0 failed
```

What v0 does not have: a connector to a specific voice platform (the HTTP surface is four
calls, a health check and the API schema; the adapter in front of it is per platform), the
operations dashboard, sign-in for its users, and a real mail provider (the mailbox is a webhook).

**Stretch goals**

| Goal | What the design already leaves room for |
|---|---|
| Operations dashboard for several clients, with sign-in and levels of management | Tenant, member, level, row-level security, column grants and the KPI views are in the schema today (section 9). The dashboard is a reader of views plus one conditional update |
| Integrations across categories of system | Three seams, each a small interface: the voice platform (the HTTP surface in `harness/app.py`), the system of record (`Record` in `harness/ports.py`: read and commit), and outbound messages (`Mailbox`). A new integration implements one of them; rules, engine and schema do not change |
| More domains: travel, housing, insurance | Each is a rules file, a tools module and a seed file, as `examples/clinic` and `examples/hotel` show |

## 15. Putting it on another domain

| | Sales desk (the demo; its sample inventory is a freight board) | Clinic | Hotel |
|---|---|---|---|
| Subject | Carrier, keyed by registry number | Patient, keyed by name and date of birth | Member, keyed by member number |
| Item | Load | Appointment slot | Room offer for a stay |
| Registry check | Operating authority | Patient on file | Membership active |
| Negotiation | Buys: up to three rounds under a hidden ceiling | None: no prices | Sells: up to two rounds above a hidden floor |
| Irreversible commit | Book the load | Book the slot | Book the stay |
| Heard fields | Registry digits, counter-offer (total or per mile), pickup date, email | Name, date of birth (read back), earliest date | Member digits, counter-offer (total or per night), check-in date |
| Files that differ | `agent.yaml`, `tools.py`, `seed.sql`, sample records, prompts | Same five | Same five |
| Files that do not | Engine, `db/schema.sql`, checks, the chaos invariants | Same | Same |

## 16. Layout

```
DESIGN.md                  this file
README.md                  how to run it
schema/agent.schema.json   the rules file format
harness/                   the engine
  app.py                     the HTTP surface: four calls for the voice platform, the API schema behind the key
  engine.py                  the tool gateway: ledger, stage, policies, heard input
  journal.py                 the one writer of events, below everything that records a decision
  heard/                     readers for digits, amounts, emails, dates, names, yes and no
  identity.py rounds.py items.py commit.py handoff.py closeout.py
  lifecycle.py               the two state machines, a hold and a negotiation, each in one place
  workers.py                 sweeps, reconciliation, outbox, orphaned calls, and a person's answer on an unknown booking
  exporter.py                journal to OpenTelemetry
  admin.py                   owner-side setup: schema, engine login, rules version
db/schema.sql              tables, constraints, views, roles, row-level security
db/checks.sql              one accept and one reject case per rule
db/race.sh                 the race with real concurrent sessions, in SQL alone
mock/                      a system of record with fault injection, in process and over HTTP
chaos/                     the failure fixtures and the invariants checked after each
evals/ood/                 out-of-distribution eval: caller phrasing corpus and tool-surface scan
tests/                     unit tests, the fixtures as tests, the eval and the design contracts as tests
examples/sales/            the demo: an inbound sales desk
examples/clinic/           same engine, no price
examples/hotel/            same engine, sell side
scripts/demo.py            a scripted caller over HTTP
docker-compose.yml         the whole stack on one machine
deploy/                    the same image on a Linux VM
.github/workflows/         the Makefile's checks on every push and pull request
```
