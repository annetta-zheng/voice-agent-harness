-- voice-agent-harness: PostgreSQL 16 schema.
--
-- Load:  psql -v ON_ERROR_STOP=1 -1 -f db/schema.sql
-- Test:  psql -v ON_ERROR_STOP=1 -f db/checks.sql      (one accept and one reject case per rule)
--
-- The rule of this file: where a guarantee can be a constraint, it is one. The engine checks
-- the same rules first so the caller hears a useful answer; the constraint is what still holds
-- when the engine has a bug, a worker crashes half way, or two calls race.
--
-- Vocabulary is the rules file's, not a domain's:
--   subject  the party on the phone (a carrier, a patient, a guest)
--   item     the thing they want (a load, an appointment slot, a room night)
--   call     one conversation
--   hold     this call's claim on one item, taken before the irreversible commit
--
-- Every table carries tenant_id, and every foreign key includes it, so a row can never point
-- at another tenant's row. Row-level security then limits each connection to one tenant.

create schema if not exists harness;
set search_path = harness, public;

-- ---------------------------------------------------------------------------------------------
-- 1. Tenancy and configuration
-- ---------------------------------------------------------------------------------------------

create table tenants (
  tenant_id   uuid primary key default gen_random_uuid(),
  name        text not null unique,
  tz          text not null default 'UTC',     -- IANA zone name; report days are cut in this zone
  created_at  timestamptz not null default now()
);

-- People who use the operations dashboard. Who they are is proven by the identity provider;
-- this table only maps that proof to a tenant and a level.
create table members (
  member_id    uuid primary key default gen_random_uuid(),
  tenant_id    uuid not null references tenants,
  idp_subject  text not null,
  role         text not null check (role in ('manager', 'rep')),
  unique (tenant_id, idp_subject),
  unique (tenant_id, member_id)
);

-- A call is pinned to the rules it started with, so a rules change never alters a live call.
create table rulesets (
  tenant_id      uuid not null references tenants,
  rules_version  text not null,
  domain         text not null,
  sha256         bytea not null check (octet_length(sha256) = 32),
  loaded_at      timestamptz not null default now(),
  primary key (tenant_id, rules_version)
);

-- Runtime settings. The bounds come from code; the engine role may change value only, so a
-- setting can be tightened or relaxed inside its bounds and never past them.
create table settings (
  tenant_id  uuid not null references tenants,
  key        text not null,
  value      numeric not null,
  min_value  numeric not null,
  max_value  numeric not null,
  primary key (tenant_id, key),
  constraint settings_within_bounds check (value between min_value and max_value)
);

-- ---------------------------------------------------------------------------------------------
-- 2. Domain tables (generic; a domain adds rows and attrs, never columns)
-- ---------------------------------------------------------------------------------------------

create table subjects (
  subject_id      uuid primary key default gen_random_uuid(),
  tenant_id       uuid not null references tenants,
  kind            text not null,
  external_key    text not null,               -- the key the caller says: a registry or member number
  display_name    text,
  status          text not null default 'new' check (status in ('active', 'blocked', 'new')),
  contact_email   text,
  contact_source  text check (contact_source in ('on_file', 'self_asserted')),
  attrs           jsonb not null default '{}',
  created_at      timestamptz not null default now(),
  unique (tenant_id, kind, external_key),
  unique (tenant_id, subject_id),
  constraint subjects_contact_has_source check ((contact_email is null) = (contact_source is null))
);

create table items (
  item_id        uuid primary key default gen_random_uuid(),
  tenant_id      uuid not null references tenants,
  kind           text not null,
  external_ref   text not null,                -- the key in the system of record
  status         text not null default 'open' check (status in ('open', 'closed')),
  direction      text not null default 'none' check (direction in ('buy', 'sell', 'none')),
  posted_price   numeric(12,2) check (posted_price > 0),
  limit_price    numeric(12,2) check (limit_price > 0),   -- hidden: ceiling when buying, floor when selling
  starts_at      timestamptz,
  starts_at_raw  text,                         -- the source string, kept as evidence
  tz             text,                         -- IANA zone of the place, for saying the time aloud
  attrs          jsonb not null default '{}',
  unique (tenant_id, kind, external_ref),
  unique (tenant_id, item_id),
  unique (tenant_id, item_id, direction),
  constraint items_priced_when_negotiable
    check ((direction = 'none') = (limit_price is null) and (direction = 'none' or posted_price is not null)),
  -- A time is never stored without the zone it will be spoken in.
  constraint items_time_has_zone check (starts_at is null or tz is not null)
);

-- ---------------------------------------------------------------------------------------------
-- 3. Calls and the identity gate
-- ---------------------------------------------------------------------------------------------

create table calls (
  call_id                    uuid primary key default gen_random_uuid(),
  tenant_id                  uuid not null references tenants,
  channel                    text not null default 'voice' check (channel = 'voice'),
  source                     text not null default 'test' check (source in ('live', 'test')),
  mode                       text not null default 'dry_run' check (mode in ('dry_run', 'live')),
  rules_version              text not null,
  subject_id                 uuid,
  stage                      text not null default 'start',     -- the rules file's name for where the call is
  past_gate                  boolean not null default false,    -- true once the call is in a stage that may see items
  registry_result            text check (registry_result in ('eligible', 'ineligible', 'unavailable')),
  registry_checked_at        timestamptz,
  verified_at                timestamptz,
  verified_challenge_id      uuid,
  verified_challenge_status  text check (verified_challenge_status = 'verified'),
  verified                   boolean generated always as (verified_at is not null) stored,
  first_disclosed_at         timestamptz,      -- first time any item detail was said to the caller
  version                    integer not null default 0,   -- compare-and-set: one writer per call at a time
  seq                        bigint not null default 0,    -- last journal sequence used by this call
  outcome                    text check (outcome in
                               ('committed', 'no_deal', 'not_verified', 'handoff', 'callback', 'abandoned', 'failed')),
  exit_reason                text,
  had_system_failure         boolean not null default false,
  started_at                 timestamptz not null default now(),
  ended_at                   timestamptz,
  foreign key (tenant_id, rules_version) references rulesets,
  foreign key (tenant_id, subject_id) references subjects (tenant_id, subject_id),
  unique (tenant_id, call_id),
  -- Targets for composite foreign keys. A child row that must belong to a verified call, or
  -- copy the call's mode or subject, references one of these and so cannot disagree with it.
  unique (tenant_id, call_id, verified),
  unique (tenant_id, call_id, mode),
  unique (tenant_id, call_id, subject_id),
  unique (tenant_id, call_id, registry_result),
  -- The gate, in order: registry says eligible -> a challenge of this call is verified ->
  -- only then may anything about an item be disclosed.
  constraint calls_verified_needs_eligible_subject
    check (verified_at is null or (registry_result = 'eligible' and subject_id is not null)),
  constraint calls_verified_needs_challenge
    check ((verified_at is null) = (verified_challenge_id is null)
       and (verified_challenge_id is null) = (verified_challenge_status is null)),
  constraint calls_disclose_after_verified check (first_disclosed_at is null or verified_at is not null),
  constraint calls_past_gate_needs_verified check (not past_gate or verified_at is not null),
  constraint calls_closed_has_outcome check ((ended_at is null) = (outcome is null)),
  constraint calls_live_mode_only_on_live_source check (mode = 'dry_run' or source = 'live')
);

-- ---------------------------------------------------------------------------------------------
-- 4. Heard input
--    Anything that came from speech is a claim until the engine has narrowed it to one reading,
--    and for the fields that matter, until it was read back and the caller said yes.
-- ---------------------------------------------------------------------------------------------

create table heard_values (
  heard_id         bigint generated always as identity primary key,
  tenant_id        uuid not null,
  call_id          uuid not null,
  kind             text not null check (kind in ('digits', 'amount', 'email', 'datetime', 'name', 'confirmation')),
  field            text not null,              -- which slot: subject_key, counter_offer, contact_email, commit_terms
  raw_text         text not null check (length(btrim(raw_text)) > 0),   -- what the model transcribed
  asr_confidence   numeric(4,3) check (asr_confidence between 0 and 1),
  readings         jsonb not null default '[]' check (jsonb_typeof(readings) = 'array'),  -- the engine's plausible readings
  value            text,                       -- the one canonical value, once a single reading remains
  status           text not null default 'ambiguous'
                     check (status in ('ambiguous', 'resolved', 'read_back', 'confirmed', 'rejected')),
  resolved         boolean generated always as (value is not null and status <> 'rejected') stored,
  read_back_text   text,
  read_back_at     timestamptz,
  confirmed_words  text,
  confirmed_at     timestamptz,
  created_at       timestamptz not null default now(),
  foreign key (tenant_id, call_id) references calls (tenant_id, call_id),
  unique (tenant_id, call_id, heard_id, status),
  unique (tenant_id, call_id, heard_id, resolved),
  -- No guessing: a value exists only when exactly one reading is left.
  constraint heard_value_needs_single_reading check (value is null or jsonb_array_length(readings) = 1),
  constraint heard_ambiguous_has_no_value check (status <> 'ambiguous' or value is null),
  constraint heard_usable_has_value check (status not in ('resolved', 'read_back', 'confirmed') or value is not null),
  constraint heard_read_back_recorded
    check (status not in ('read_back', 'confirmed') or (read_back_text is not null and read_back_at is not null)),
  -- Confirmed means: said back first, then the caller's own words, in that order.
  constraint heard_confirmed_has_evidence
    check (status <> 'confirmed'
        or (length(btrim(confirmed_words)) > 0 and confirmed_at is not null and confirmed_at >= read_back_at))
);

-- One-time codes. The code is never stored: only its keyed hash. A challenge can exist only for
-- a call the registry passed. A destination the caller gave by voice must be a confirmed heard
-- value of this same call; a destination on file needs none.
create table challenges (
  challenge_id             uuid primary key default gen_random_uuid(),
  tenant_id                uuid not null,
  call_id                  uuid not null,
  call_registry_result     text not null default 'eligible' check (call_registry_result = 'eligible'),
  destination              text not null,
  destination_source       text not null check (destination_source in ('on_file', 'self_asserted')),
  destination_heard_id     bigint,
  destination_heard_status text check (destination_heard_status = 'confirmed'),
  code_hmac                bytea not null check (octet_length(code_hmac) = 32),
  send_no                  smallint not null check (send_no between 1 and 3),
  attempts                 smallint not null default 0 check (attempts between 0 and 3),
  status                   text not null default 'pending'
                             check (status in ('pending', 'verified', 'expired', 'locked', 'superseded')),
  expires_at               timestamptz not null,
  created_at               timestamptz not null default now(),
  foreign key (tenant_id, call_id, call_registry_result) references calls (tenant_id, call_id, registry_result),
  foreign key (tenant_id, call_id, destination_heard_id, destination_heard_status)
    references heard_values (tenant_id, call_id, heard_id, status),
  unique (tenant_id, call_id, send_no),
  unique (tenant_id, call_id, challenge_id, status),
  constraint challenges_spoken_destination_was_confirmed
    check ((destination_source = 'self_asserted') = (destination_heard_id is not null)
       and (destination_heard_id is null) = (destination_heard_status is null))
);
create unique index challenges_one_pending on challenges (tenant_id, call_id) where status = 'pending';

-- Close the loop: a call is verified only by a verified challenge of that same call.
alter table calls add constraint calls_verified_by_own_challenge
  foreign key (tenant_id, call_id, verified_challenge_id, verified_challenge_status)
  references challenges (tenant_id, call_id, challenge_id, status);

-- ---------------------------------------------------------------------------------------------
-- 5. Harness: dedupe ledger and journal
-- ---------------------------------------------------------------------------------------------

-- One row per tool call. The key is the platform's call id when it gives one, else a fallback
-- the gateway derives (turn + argument hash inside a short window). A redelivery finds the row
-- and gets the stored response; it never runs the handler again.
create table tool_invocations (
  tenant_id       uuid not null,
  call_id         uuid not null,
  invocation_key  text not null,
  tool            text not null,
  request_hash    bytea not null,
  status          text not null default 'in_progress' check (status in ('in_progress', 'done')),
  response        jsonb,
  created_at      timestamptz not null default now(),
  finished_at     timestamptz,
  primary key (tenant_id, call_id, invocation_key),
  foreign key (tenant_id, call_id) references calls (tenant_id, call_id),
  constraint invocations_done_has_response check ((status = 'done') = (response is not null)),
  -- Tripwire, not the defence: the agent's view is built without these fields in the first place.
  constraint invocations_response_hides_secrets
    check (response is null or not jsonb_path_exists(response, '$.**.limit_price')
                              and not jsonb_path_exists(response, '$.**.code'))
);

-- Append-only journal, written in the same transaction as the state change it describes.
-- seq orders one call; event_id orders everything that touched one item.
create table events (
  event_id        bigint generated always as identity primary key,
  tenant_id       uuid not null,
  call_id         uuid not null,
  seq             bigint not null check (seq > 0),
  item_id         uuid,
  type            text not null,
  tool            text,
  invocation_key  text,
  result          text check (result in ('ok', 'refused', 'error')),
  reason          text,
  duration_ms     integer check (duration_ms >= 0),
  payload         jsonb not null default '{}',
  at              timestamptz not null default now(),
  -- The transaction that wrote the row. event_id is handed out at insert and a transaction may commit
  -- long after, so ids do not arrive in order: a reader that walks the journal by event_id alone passes
  -- a row that is not there yet and never comes back for it. The exporter walks (txid, event_id) and
  -- stops at the oldest transaction still open (harness/exporter.py).
  txid            xid8 not null default pg_current_xact_id(),
  foreign key (tenant_id, call_id) references calls (tenant_id, call_id),
  foreign key (tenant_id, item_id) references items (tenant_id, item_id),
  foreign key (tenant_id, call_id, invocation_key) references tool_invocations,
  unique (tenant_id, call_id, seq),
  constraint events_payload_hides_secrets
    check (not jsonb_path_exists(payload, '$.**.limit_price') and not jsonb_path_exists(payload, '$.**.code'))
);
create index events_by_item on events (tenant_id, item_id, event_id) where item_id is not null;
create index events_by_invocation on events (tenant_id, call_id, invocation_key) where invocation_key is not null;
create index events_by_day on events (tenant_id, at);
create index events_in_commit_order on events (tenant_id, txid, event_id);

create function events_are_append_only() returns trigger language plpgsql as $$
begin
  raise exception 'events is append-only' using errcode = 'P0001';
end $$;
create trigger events_no_update_delete before update or delete on events
  for each row execute function events_are_append_only();
create trigger events_no_truncate before truncate on events
  for each statement execute function events_are_append_only();

-- ---------------------------------------------------------------------------------------------
-- 6. Negotiation
-- ---------------------------------------------------------------------------------------------

-- One negotiation per subject and item, across calls: hanging up and calling again does not
-- reset the rounds. The limit is copied from the item when the negotiation opens.
create table negotiations (
  negotiation_id  uuid primary key default gen_random_uuid(),
  tenant_id       uuid not null,
  subject_id      uuid not null,
  item_id         uuid not null,
  call_id         uuid not null,               -- the call that owns it now
  call_verified   boolean not null default true check (call_verified),
  direction       text not null check (direction in ('buy', 'sell')),
  limit_price     numeric(12,2) not null,      -- hidden
  max_rounds      smallint not null default 3 check (max_rounds between 1 and 5),
  last_offer      numeric(12,2),               -- ours
  last_counter    numeric(12,2),               -- theirs
  agreed_price    numeric(12,2),
  quote_version   integer not null default 0,
  state           text not null default 'open' check (state in ('open', 'agreed', 'exhausted')),
  updated_at      timestamptz not null default now(),
  foreign key (tenant_id, subject_id) references subjects (tenant_id, subject_id),
  foreign key (tenant_id, item_id, direction) references items (tenant_id, item_id, direction),
  foreign key (tenant_id, call_id, call_verified) references calls (tenant_id, call_id, verified),
  foreign key (tenant_id, call_id, subject_id) references calls (tenant_id, call_id, subject_id),
  unique (tenant_id, subject_id, item_id),
  unique (tenant_id, negotiation_id),
  unique (tenant_id, negotiation_id, max_rounds),
  unique (tenant_id, negotiation_id, subject_id, item_id, agreed_price, quote_version),
  -- We never offer or agree past the limit, whatever the model said.
  constraint negotiations_inside_limit check (
    case direction
      when 'buy'  then coalesce(last_offer, limit_price) <= limit_price and coalesce(agreed_price, limit_price) <= limit_price
      when 'sell' then coalesce(last_offer, limit_price) >= limit_price and coalesce(agreed_price, limit_price) >= limit_price
    end),
  -- The agreed price is a number one side actually proposed.
  constraint negotiations_agreed_was_proposed
    check (agreed_price is null or agreed_price = last_offer or agreed_price = last_counter),
  constraint negotiations_agreed_iff_state check ((state = 'agreed') = (agreed_price is not null))
);

-- The moves a negotiation may make. harness/lifecycle.py holds the same table for the code, and
-- a test tries every pair against this trigger, so the two cannot drift apart.
--   open -> agreed | exhausted      exhausted -> agreed      agreed -> open | exhausted (taken back)
create function negotiation_moves() returns trigger language plpgsql as $$
begin
  if tg_op = 'INSERT' then
    if new.state <> 'open' then
      raise exception 'a negotiation starts open, not %', new.state using errcode = 'P0001';
    end if;
  elsif new.state <> old.state and not (
          (old.state = 'open'      and new.state in ('agreed', 'exhausted'))
       or (old.state = 'exhausted' and new.state = 'agreed')
       or (old.state = 'agreed'    and new.state in ('open', 'exhausted'))) then
    raise exception 'a negotiation cannot move from % to %', old.state, new.state using errcode = 'P0001';
  end if;
  return new;
end $$;
create trigger negotiations_moves before insert or update of state on negotiations
  for each row execute function negotiation_moves();

create table negotiation_rounds (
  tenant_id       uuid not null,
  negotiation_id  uuid not null,
  round_no        smallint not null check (round_no >= 1),
  max_rounds      smallint not null,
  call_id         uuid not null,
  invocation_key  text not null,
  heard_id        bigint not null,
  heard_resolved  boolean not null default true check (heard_resolved),
  counter         numeric(12,2) not null check (counter > 0),
  offer           numeric(12,2),
  decision        text not null check (decision in ('counter', 'accept', 'final')),
  at              timestamptz not null default now(),
  primary key (tenant_id, negotiation_id, round_no),
  foreign key (tenant_id, negotiation_id, max_rounds) references negotiations (tenant_id, negotiation_id, max_rounds),
  foreign key (tenant_id, call_id, invocation_key) references tool_invocations,
  -- A round can only be spent on an amount the engine narrowed to one reading, heard on this call.
  foreign key (tenant_id, call_id, heard_id, heard_resolved)
    references heard_values (tenant_id, call_id, heard_id, resolved),
  -- A redelivered tool call cannot spend a second round.
  unique (tenant_id, call_id, invocation_key),
  constraint rounds_within_cap check (round_no <= max_rounds)
);

-- ---------------------------------------------------------------------------------------------
-- 7. Holds: the claim on an item and the record of the irreversible commit
-- ---------------------------------------------------------------------------------------------

create table holds (
  hold_id             uuid primary key default gen_random_uuid(),
  tenant_id           uuid not null,
  item_id             uuid not null,
  item_direction      text not null,
  call_id             uuid not null,
  call_verified       boolean not null default true check (call_verified),
  subject_id          uuid not null,
  mode                text not null,
  negotiation_id      uuid,
  -- The negotiation this hold binds. A released hold binds nothing: it keeps its own copy of the
  -- price and version as history, and this column is null, so the foreign key below lets go.
  bound_negotiation_id uuid generated always as (case when state <> 'released' then negotiation_id end) stored,
  price               numeric(12,2),
  quote_version       integer,
  terms_heard_id      bigint not null,
  terms_heard_status  text not null default 'confirmed' check (terms_heard_status = 'confirmed'),
  state               text not null default 'held' check (state in ('held', 'committed', 'unknown', 'released')),
  dispatches          smallint not null default 0 check (dispatches in (0, 1)),
  dispatched_at       timestamptz,
  checks              smallint not null default 0 check (checks >= 0),   -- reads of the system of record that settled nothing
  next_check_at       timestamptz,                                       -- the reconciler asks again after this
  external_ref        text,
  release_reason      text check (release_reason in
                        ('never_sent', 'caller_withdrew', 'refused_by_record', 'resolved_by_person')),
  created_at          timestamptz not null default now(),
  updated_at          timestamptz not null default now(),
  foreign key (tenant_id, item_id, item_direction) references items (tenant_id, item_id, direction),
  foreign key (tenant_id, call_id, call_verified) references calls (tenant_id, call_id, verified),
  foreign key (tenant_id, call_id, subject_id) references calls (tenant_id, call_id, subject_id),
  foreign key (tenant_id, call_id, mode) references calls (tenant_id, call_id, mode),
  foreign key (tenant_id, negotiation_id) references negotiations (tenant_id, negotiation_id),
  -- The price on a hold is the price that was agreed, for this subject and item, at this quote
  -- version; and while the hold is held, sent or committed the negotiation cannot be changed
  -- under it. Once the hold is released the agreement is free again: a caller who never booked,
  -- or whose booking the system of record refused, is not held to that number for ever.
  foreign key (tenant_id, bound_negotiation_id, subject_id, item_id, price, quote_version)
    references negotiations (tenant_id, negotiation_id, subject_id, item_id, agreed_price, quote_version),
  -- The terms were read back on this call and the caller's yes is on record.
  foreign key (tenant_id, call_id, terms_heard_id, terms_heard_status)
    references heard_values (tenant_id, call_id, heard_id, status),
  unique (tenant_id, hold_id),
  constraint holds_negotiated_items_carry_a_price
    check ((item_direction = 'none') = (negotiation_id is null)
       and (negotiation_id is null or (price is not null and quote_version is not null))),
  constraint holds_dry_run_never_dispatches check (mode = 'live' or dispatches = 0),
  constraint holds_dispatch_recorded check ((dispatches = 1) = (dispatched_at is not null)),
  constraint holds_unknown_means_sent check (state <> 'unknown' or dispatches = 1),
  constraint holds_live_commit_has_proof
    check (state <> 'committed' or mode = 'dry_run' or (dispatches = 1 and external_ref is not null)),
  constraint holds_released_has_reason check ((state = 'released') = (release_reason is not null)),
  -- A timer may free only a hold that never sent anything. After a send, only an explicit
  -- refusal from the system of record, or a person, does.
  constraint holds_sent_released_only_on_evidence
    check (state <> 'released' or dispatches = 0
        or release_reason in ('refused_by_record', 'resolved_by_person'))
);

-- The race rule. Of any number of calls that reach "yes" on one item, exactly one inserts.
-- Dry-run holds exclude each other and never block a live one.
create unique index holds_one_active_per_item on holds (tenant_id, item_id, mode)
  where state in ('held', 'committed', 'unknown');
create index holds_sweepable on holds (created_at) where state = 'held' and dispatches = 0;
create index holds_to_reconcile on holds (dispatched_at) where state in ('held', 'unknown') and dispatches = 1;

-- The moves a hold may make. `released` and `committed` are final; a hold is never revived, a
-- new one is taken. harness/lifecycle.py holds the same table, and a test compares the two.
--   held -> committed | unknown | released      unknown -> committed | released
create function hold_moves() returns trigger language plpgsql as $$
begin
  if tg_op = 'INSERT' then
    if new.state <> 'held' then
      raise exception 'a hold starts held, not %', new.state using errcode = 'P0001';
    end if;
  elsif new.state <> old.state and not (
          (old.state = 'held'    and new.state in ('committed', 'unknown', 'released'))
       or (old.state = 'unknown' and new.state in ('committed', 'released'))) then
    raise exception 'a hold cannot move from % to %', old.state, new.state using errcode = 'P0001';
  end if;
  return new;
end $$;
create trigger holds_moves before insert or update of state on holds
  for each row execute function hold_moves();

-- ---------------------------------------------------------------------------------------------
-- 8. Work for people, and effects that may repeat
-- ---------------------------------------------------------------------------------------------

create table work_items (
  work_id          uuid primary key default gen_random_uuid(),
  tenant_id        uuid not null,
  call_id          uuid not null,
  hold_id          uuid,
  kind             text not null check (kind in ('handoff', 'unknown_commit', 'callback', 'review')),
  required_role    text not null default 'rep' check (required_role in ('rep', 'manager')),
  status           text not null default 'open' check (status in ('open', 'claimed', 'closed')),
  owner_member_id  uuid,
  summary          text not null,
  closed_reason    text,
  version          integer not null default 0,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  foreign key (tenant_id, call_id) references calls (tenant_id, call_id),
  foreign key (tenant_id, hold_id) references holds (tenant_id, hold_id),
  foreign key (tenant_id, owner_member_id) references members (tenant_id, member_id),
  unique (tenant_id, call_id, kind),
  constraint work_open_has_no_owner check ((status = 'open') = (owner_member_id is null)),
  constraint work_closed_has_reason check ((status = 'closed') = (closed_reason is not null))
);
create index work_items_open on work_items (tenant_id, status, kind, created_at);

-- Effects that are safe to repeat (a confirmation message, a notice to the queue). Written in
-- the transaction that decides them, delivered at least once, deduplicated by business key,
-- which is also passed to the provider as its idempotency key.
-- One-time codes do not go through here: a queued code would be a secret at rest.
create table outbox (
  outbox_id        bigint generated always as identity primary key,
  tenant_id        uuid not null,
  call_id          uuid not null,
  effect           text not null,
  business_key     text not null,
  payload          jsonb not null default '{}',
  status           text not null default 'pending' check (status in ('pending', 'sent', 'dead')),
  attempts         integer not null default 0 check (attempts >= 0),
  next_attempt_at  timestamptz not null default now(),
  last_error       text,
  sent_at          timestamptz,
  created_at       timestamptz not null default now(),
  foreign key (tenant_id, call_id) references calls (tenant_id, call_id),
  unique (tenant_id, effect, business_key),
  constraint outbox_sent_has_time check ((status = 'sent') = (sent_at is not null)),
  constraint outbox_payload_hides_secrets
    check (not jsonb_path_exists(payload, '$.**.limit_price') and not jsonb_path_exists(payload, '$.**.code'))
);
create index outbox_due on outbox (next_attempt_at) where status = 'pending';

-- ---------------------------------------------------------------------------------------------
-- 9. Views. security_invoker: a view never shows a reader more than the tables would.
-- ---------------------------------------------------------------------------------------------

-- What the agent and a rep may see of an item: everything except the limit.
create view items_visible with (security_invoker = true) as
  select item_id, tenant_id, kind, external_ref, status, direction, posted_price,
         starts_at, starts_at_raw, tz, attrs
    from items;

-- These three must always return no rows. They are the alarms.
create view audit_gaps with (security_invoker = true) as
  select i.tenant_id, i.call_id, i.invocation_key, i.tool, i.finished_at
    from tool_invocations i
   where i.status = 'done'
     and not exists (select 1 from events e
                      where e.tenant_id = i.tenant_id and e.call_id = i.call_id
                        and e.invocation_key = i.invocation_key);

create view work_gaps with (security_invoker = true) as
  select h.tenant_id, h.call_id, h.hold_id, 'unknown_commit'::text as missing
    from holds h
   where h.state = 'unknown'
     and not exists (select 1 from work_items w
                      where w.tenant_id = h.tenant_id and w.hold_id = h.hold_id and w.kind = 'unknown_commit')
  union all
  select c.tenant_id, c.call_id, null, c.outcome
    from calls c
   where c.outcome in ('handoff', 'callback')
     and not exists (select 1 from work_items w
                      where w.tenant_id = c.tenant_id and w.call_id = c.call_id and w.kind = c.outcome);

-- A hold nobody moved on. Never sent: the sweeper releases it at the tenant's own age
-- (settings.hold_sweep_after_seconds, the number workers.sweep_holds reads) and runs every few
-- seconds, so a minute past that age means the sweeper is not running. A fixed age here would ring
-- for every tenant that set a longer one. Sent: the reconciler takes it after 30 seconds.
create view stale_holds with (security_invoker = true) as
  select h.tenant_id, h.hold_id, h.item_id, h.call_id, h.state, h.dispatches, h.created_at, h.dispatched_at
    from holds h
   where (h.state = 'held' and h.dispatches = 0
          and h.created_at < now() - make_interval(secs => 60 + coalesce(
                (select s.value from settings s where s.tenant_id = h.tenant_id and s.key = 'hold_sweep_after_seconds'), 120)::float8))
      or (h.state = 'held' and h.dispatches = 1 and h.dispatched_at < now() - interval '2 minutes');

-- Notices that will not be tried again. Not an alarm (a bad address is not a broken invariant),
-- but nobody should have to query the outbox to learn that a confirmation never arrived: each
-- row here also has a work item of kind `review`.
create view undelivered with (security_invoker = true) as
  select tenant_id, outbox_id, call_id, effect, business_key, attempts, last_error, created_at
    from outbox
   where status = 'dead';

-- Daily numbers, cut by the tenant's own day. Headroom reads the limit, so this view is for managers.
create view kpi_daily with (security_invoker = true) as
  with committed as (
    select h.tenant_id, h.call_id,
           avg(case n.direction when 'buy'  then (n.limit_price - h.price) / n.limit_price
                                when 'sell' then (h.price - n.limit_price) / n.limit_price end) as headroom
      from holds h join negotiations n
        on n.tenant_id = h.tenant_id and n.negotiation_id = h.negotiation_id
     where h.state = 'committed'
     group by h.tenant_id, h.call_id)
  select c.tenant_id,
         (c.started_at at time zone t.tz)::date as day,
         c.source,
         count(*) as calls,
         count(*) filter (where c.verified) as verified_calls,
         count(*) filter (where c.outcome = 'committed') as commits,
         round(count(*) filter (where c.outcome = 'committed')::numeric
               / nullif(count(*) filter (where c.verified), 0), 3) as conversion,
         percentile_cont(0.5) within group (order by extract(epoch from c.first_disclosed_at - c.started_at))
           filter (where c.first_disclosed_at is not null) as median_seconds_to_first_offer,
         round(1 - count(*) filter (where c.had_system_failure)::numeric / count(*), 3) as failure_free_rate,
         round(avg(k.headroom), 4) as avg_headroom
    from calls c
    join tenants t on t.tenant_id = c.tenant_id
    left join committed k on k.tenant_id = c.tenant_id and k.call_id = c.call_id
   group by c.tenant_id, (c.started_at at time zone t.tz)::date, c.source;

-- Latency and refusals per tool, straight from the journal. The same rows feed the trace export.
create view tool_latency_daily with (security_invoker = true) as
  select e.tenant_id, (e.at at time zone t.tz)::date as day, e.tool,
         count(*) as calls,
         count(*) filter (where e.result = 'refused') as refused,
         count(*) filter (where e.result = 'error') as errors,
         percentile_cont(0.5)  within group (order by e.duration_ms) as p50_ms,
         percentile_cont(0.95) within group (order by e.duration_ms) as p95_ms
    from events e join tenants t on t.tenant_id = e.tenant_id
   where e.tool is not null and e.duration_ms is not null
   group by e.tenant_id, (e.at at time zone t.tz)::date, e.tool;

-- ---------------------------------------------------------------------------------------------
-- 10. Roles and row-level security
--     harness_engine  the engine and its workers
--     ops_manager     dashboard, full view of its own tenant, including the limit and the KPIs
--     ops_rep         dashboard, its own tenant, without the limit, the KPIs or manager-level work
--     Nobody on the dashboard side can read challenges.
--     A connection sets its tenant per transaction:  set local app.tenant_id = '<uuid>';
-- ---------------------------------------------------------------------------------------------

do $$
declare r text;
begin
  foreach r in array array['harness_engine', 'ops_manager', 'ops_rep'] loop
    if not exists (select 1 from pg_roles where rolname = r) then
      execute format('create role %I nologin', r);
    end if;
  end loop;
end $$;

grant usage on schema harness to harness_engine, ops_manager, ops_rep;

-- Engine: reads and writes, never deletes; the journal is insert-only; settings move inside bounds.
grant select, insert, update on all tables in schema harness to harness_engine;
revoke update on events from harness_engine;
revoke insert, update on tenants, members, rulesets, settings from harness_engine;
grant update (value) on settings to harness_engine;

-- Manager: reads its tenant; acts only on work items.
grant select on tenants, members, subjects, items, calls, heard_values, negotiations, negotiation_rounds,
                holds, work_items, events, outbox, settings,
                items_visible, audit_gaps, work_gaps, stale_holds, undelivered, kpi_daily, tool_latency_daily
  to ops_manager;
grant select on tool_invocations to ops_manager;
grant update (status, owner_member_id, closed_reason, version, updated_at) on work_items to ops_manager, ops_rep;

-- Rep: column lists leave the limit out; no KPI view.
grant select (item_id, tenant_id, kind, external_ref, status, direction, posted_price,
              starts_at, starts_at_raw, tz, attrs) on items to ops_rep;
grant select (negotiation_id, tenant_id, subject_id, item_id, call_id, direction, max_rounds,
              last_offer, last_counter, agreed_price, quote_version, state, updated_at) on negotiations to ops_rep;
grant select on tenants, members, subjects, calls, heard_values, negotiation_rounds, holds, work_items, events,
                items_visible, work_gaps
  to ops_rep;

do $$
declare t text;
begin
  foreach t in array array['members', 'rulesets', 'settings', 'subjects', 'items', 'calls', 'heard_values',
                           'challenges', 'tool_invocations', 'events', 'negotiations', 'negotiation_rounds',
                           'holds', 'work_items', 'outbox'] loop
    execute format('alter table %I enable row level security', t);
    execute format($p$create policy tenant_isolation on %I
                        using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)
                        with check (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid)$p$, t);
  end loop;
end $$;

alter table tenants enable row level security;
create policy tenant_isolation on tenants
  using (tenant_id = nullif(current_setting('app.tenant_id', true), '')::uuid);

-- Levels of management: a rep does not see or claim work marked for a manager.
create policy rep_level on work_items as restrictive for all to ops_rep
  using (required_role = 'rep');
