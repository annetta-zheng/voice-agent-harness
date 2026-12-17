-- voice-agent-harness: schema checks.
--
-- Run after db/schema.sql:  psql -v ON_ERROR_STOP=1 -f db/checks.sql
--
-- Every rule in the schema gets a statement the database must accept and one it must refuse,
-- with the SQLSTATE it must refuse it with. Everything runs in one transaction that is rolled
-- back, so the database is left as it was. The script fails if any case fails.
--
--   23514 check   23503 foreign key   23505 unique   P0001 trigger   42501 privilege or row security

\set QUIET on
\o /dev/null
begin;
set local search_path = harness, public;

create temp table ids (name text primary key, id uuid not null default gen_random_uuid());
create temp table results (n serial, name text, kind text, expected text, got text, pass boolean, hit text);
grant all on ids, results to public;
grant usage on sequence results_n_seq to public;

-- A named uuid: the same name always gives the same id.
create function pg_temp.id(p text) returns uuid language plpgsql as $$
declare v uuid;
begin
  select id into v from ids where name = p;
  if v is null then insert into ids (name) values (p) returning id into v; end if;
  return v;
end $$;

-- The statement must be accepted. Its effect stays, so later cases can build on it.
create function pg_temp.ok(p_name text, p_sql text) returns void language plpgsql as $$
begin
  begin
    execute p_sql;
    insert into results (name, kind, expected, got, pass) values (p_name, 'accept', 'accepted', 'accepted', true);
  exception when others then
    insert into results (name, kind, expected, got, pass) values (p_name, 'accept', 'accepted', sqlstate || ' ' || sqlerrm, false);
  end;
end $$;

-- The statement must be refused with this SQLSTATE. Nothing it did stays.
create function pg_temp.no(p_name text, p_state text, p_sql text) returns void language plpgsql as $$
declare got text; hit text;
begin
  begin
    execute p_sql;
    raise exception 'accepted' using errcode = 'VA000';
  exception when others then
    got := case when sqlstate = 'VA000' then 'accepted' else sqlstate end;
    get stacked diagnostics hit = constraint_name;   -- which rule refused it; printed with -v show=1
  end;
  insert into results (name, kind, expected, got, pass, hit) values (p_name, 'reject', p_state, got, got = p_state, hit);
end $$;

-- A query must return this value.
create function pg_temp.eq(p_name text, p_expected text, p_sql text) returns void language plpgsql as $$
declare got text;
begin
  begin
    execute p_sql into got;
  exception when others then
    got := sqlstate || ' ' || sqlerrm;
  end;
  insert into results (name, kind, expected, got, pass)
  values (p_name, 'value', p_expected, got, got is not distinct from p_expected);
end $$;

-- A caller who has passed the whole gate and said yes to terms, ready to take a hold.
-- p_price null means the item is not negotiated.
create function pg_temp.ready_call(p_call text, p_subject text, p_item text, p_price numeric,
                                   p_mode text default 'dry_run') returns void language plpgsql as $$
declare c uuid := pg_temp.id(p_call); t uuid := pg_temp.id('t1'); ch uuid := gen_random_uuid(); h bigint;
begin
  insert into calls (call_id, tenant_id, rules_version, subject_id, registry_result, registry_checked_at, mode, source)
  values (c, t, 'v1', pg_temp.id(p_subject), 'eligible', now(), p_mode,
          case p_mode when 'live' then 'live' else 'test' end);
  insert into challenges (challenge_id, tenant_id, call_id, destination, destination_source, code_hmac, send_no, status, expires_at)
  values (ch, t, c, 'dispatch@carrier.example', 'on_file', decode(repeat('ab', 32), 'hex'), 1, 'verified', now() + interval '10 minutes');
  update calls set verified_at = now(), verified_challenge_id = ch, verified_challenge_status = 'verified', stage = 'sales', past_gate = true
   where call_id = c;
  if p_price is not null then
    -- A negotiation is born open and moves to agreed: the schema refuses one that starts anywhere else.
    insert into negotiations (negotiation_id, tenant_id, subject_id, item_id, call_id, direction, limit_price, last_counter)
    select pg_temp.id(p_call || '.neg'), t, pg_temp.id(p_subject), i.item_id, c, i.direction, i.limit_price, p_price
      from items i where i.item_id = pg_temp.id(p_item);
    update negotiations set agreed_price = p_price, quote_version = 1, state = 'agreed'
     where negotiation_id = pg_temp.id(p_call || '.neg');
  end if;
  insert into heard_values (tenant_id, call_id, kind, field, raw_text, readings, value, status,
                            read_back_text, read_back_at, confirmed_words, confirmed_at)
  values (t, c, 'confirmation', 'commit_terms', 'yes go ahead and book it', '["yes"]', 'yes', 'confirmed',
          'terms read back', now(), 'yes go ahead and book it', now())
  returning heard_id into h;
  insert into ids (name, id) values (p_call || '.terms', ('00000000-0000-0000-0000-' || lpad(h::text, 12, '0'))::uuid);
end $$;

-- The heard_id that ready_call stored for a call's confirmed terms.
create function pg_temp.terms(p_call text) returns bigint language sql as
$$ select right(id::text, 12)::bigint from ids where name = p_call || '.terms' $$;

-- =============================================================================================
-- Fixtures: tenants, rules, people, subjects, items
-- =============================================================================================
select pg_temp.ok('tenant t1', $$insert into tenants (tenant_id, name, tz) values (pg_temp.id('t1'), 'Checks One', 'America/Chicago')$$);
select pg_temp.ok('tenant t2', $$insert into tenants (tenant_id, name) values (pg_temp.id('t2'), 'Checks Two')$$);
select pg_temp.ok('rules for t1', $$insert into rulesets values (pg_temp.id('t1'), 'v1', 'sales', decode(repeat('00', 32), 'hex'))$$);
select pg_temp.ok('rules for t2', $$insert into rulesets values (pg_temp.id('t2'), 'v1', 'sales', decode(repeat('00', 32), 'hex'))$$);
select pg_temp.ok('members', $$insert into members (member_id, tenant_id, idp_subject, role) values
  (pg_temp.id('mgr'), pg_temp.id('t1'), 'idp|manager', 'manager'),
  (pg_temp.id('rep'), pg_temp.id('t1'), 'idp|rep', 'rep'),
  (pg_temp.id('mgr2'), pg_temp.id('t2'), 'idp|manager', 'manager')$$);
select pg_temp.ok('subjects', $$insert into subjects (subject_id, tenant_id, kind, external_key, status, contact_email, contact_source) values
  (pg_temp.id('s1'), pg_temp.id('t1'), 'carrier', '900001', 'active', 'dispatch@carrier.example', 'on_file'),
  (pg_temp.id('s2'), pg_temp.id('t1'), 'carrier', '900002', 'active', 'ops@hauler.example', 'on_file'),
  (pg_temp.id('s3'), pg_temp.id('t1'), 'carrier', '900003', 'new', null, null),
  (pg_temp.id('s4'), pg_temp.id('t1'), 'carrier', '900004', 'active', 'desk@fleet.example', 'on_file'),
  (pg_temp.id('sx'), pg_temp.id('t2'), 'carrier', '900001', 'active', 'other@tenant.example', 'on_file')$$);
select pg_temp.ok('items', $$insert into items (item_id, tenant_id, kind, external_ref, direction, posted_price, limit_price, starts_at, starts_at_raw, tz) values
  (pg_temp.id('i1'), pg_temp.id('t1'), 'load', 'L-1001', 'buy', 2000, 2300, '2030-03-04 15:00+00', '2030-03-04 09:00', 'America/Chicago'),
  (pg_temp.id('i2'), pg_temp.id('t1'), 'load', 'L-1002', 'buy', 1500, 1700, '2030-03-05 15:00+00', '2030-03-05 08:00', 'America/Phoenix'),
  (pg_temp.id('i3'), pg_temp.id('t1'), 'slot', 'S-2001', 'none', null, null, '2030-03-06 17:00+00', '2030-03-06 09:00', 'America/Los_Angeles'),
  (pg_temp.id('ix'), pg_temp.id('t2'), 'load', 'L-1001', 'buy', 900, 1000, null, null, null)$$);

select pg_temp.no('item: negotiable without a limit', '23514', $$insert into items (tenant_id, kind, external_ref, direction, posted_price) values (pg_temp.id('t1'), 'load', 'L-bad1', 'buy', 100)$$);
select pg_temp.no('item: a limit on a non-negotiable item', '23514', $$insert into items (tenant_id, kind, external_ref, direction, limit_price) values (pg_temp.id('t1'), 'slot', 'S-bad1', 'none', 100)$$);
select pg_temp.no('item: a time without its zone', '23514', $$insert into items (tenant_id, kind, external_ref, starts_at) values (pg_temp.id('t1'), 'slot', 'S-bad2', now())$$);
select pg_temp.no('setting: outside its bounds', '23514', $$insert into settings values (pg_temp.id('t1'), 'live_commit_daily_cap', 50, 0, 10)$$);
select pg_temp.ok('setting: inside its bounds', $$insert into settings values (pg_temp.id('t1'), 'live_commit_daily_cap', 10, 0, 10)$$);

-- =============================================================================================
-- Identity gate: registry -> challenge -> verified -> disclosure
-- =============================================================================================
select pg_temp.ok('call c1 opens', $$insert into calls (call_id, tenant_id, rules_version, subject_id) values (pg_temp.id('c1'), pg_temp.id('t1'), 'v1', pg_temp.id('s1'))$$);
select pg_temp.eq('call: dry run is the default', 'dry_run', $$select mode from calls where call_id = pg_temp.id('c1')$$);
select pg_temp.no('call: subject from another tenant', '23503', $$insert into calls (tenant_id, rules_version, subject_id) values (pg_temp.id('t1'), 'v1', pg_temp.id('sx'))$$);
select pg_temp.no('call: live mode on a test call', '23514', $$insert into calls (tenant_id, rules_version, mode, source) values (pg_temp.id('t1'), 'v1', 'live', 'test')$$);
select pg_temp.no('call: disclose before verified', '23514', $$update calls set first_disclosed_at = now() where call_id = pg_temp.id('c1')$$);
select pg_temp.no('call: past the gate before verified', '23514', $$update calls set past_gate = true where call_id = pg_temp.id('c1')$$);
select pg_temp.no('call: verified with no challenge', '23514', $$update calls set registry_result = 'eligible', verified_at = now() where call_id = pg_temp.id('c1')$$);
select pg_temp.no('challenge: before the registry passed', '23503', $$insert into challenges (tenant_id, call_id, destination, destination_source, code_hmac, send_no, expires_at) values (pg_temp.id('t1'), pg_temp.id('c1'), 'dispatch@carrier.example', 'on_file', decode(repeat('ab', 32), 'hex'), 1, now() + interval '10 minutes')$$);
select pg_temp.ok('call c1: registry says eligible', $$update calls set registry_result = 'eligible', registry_checked_at = now() where call_id = pg_temp.id('c1')$$);
select pg_temp.no('challenge: code stored as anything but a 32-byte hash', '23514', $$insert into challenges (tenant_id, call_id, destination, destination_source, code_hmac, send_no, expires_at) values (pg_temp.id('t1'), pg_temp.id('c1'), 'dispatch@carrier.example', 'on_file', '482913'::bytea, 1, now() + interval '10 minutes')$$);
select pg_temp.ok('challenge: to the contact on file', $$insert into challenges (challenge_id, tenant_id, call_id, destination, destination_source, code_hmac, send_no, expires_at) values (pg_temp.id('ch1'), pg_temp.id('t1'), pg_temp.id('c1'), 'dispatch@carrier.example', 'on_file', decode(repeat('ab', 32), 'hex'), 1, now() + interval '10 minutes')$$);
select pg_temp.no('challenge: a second pending one for the same call', '23505', $$insert into challenges (tenant_id, call_id, destination, destination_source, code_hmac, send_no, expires_at) values (pg_temp.id('t1'), pg_temp.id('c1'), 'dispatch@carrier.example', 'on_file', decode(repeat('cd', 32), 'hex'), 2, now() + interval '10 minutes')$$);
select pg_temp.no('challenge: a fourth send', '23514', $$insert into challenges (tenant_id, call_id, destination, destination_source, code_hmac, send_no, status, expires_at) values (pg_temp.id('t1'), pg_temp.id('c1'), 'dispatch@carrier.example', 'on_file', decode(repeat('cd', 32), 'hex'), 4, 'expired', now())$$);
select pg_temp.no('challenge: a fourth wrong attempt', '23514', $$update challenges set attempts = 4 where challenge_id = pg_temp.id('ch1')$$);
select pg_temp.no('call: verified while its challenge is still pending', '23503', $$update calls set verified_at = now(), verified_challenge_id = pg_temp.id('ch1'), verified_challenge_status = 'verified' where call_id = pg_temp.id('c1')$$);
select pg_temp.ok('challenge ch1: code matched', $$update challenges set status = 'verified' where challenge_id = pg_temp.id('ch1')$$);
select pg_temp.ok('call c1: verified by its own challenge', $$update calls set verified_at = now(), verified_challenge_id = pg_temp.id('ch1'), verified_challenge_status = 'verified', stage = 'sales', past_gate = true where call_id = pg_temp.id('c1')$$);
select pg_temp.ok('call c1: first disclosure after verified', $$update calls set first_disclosed_at = now() where call_id = pg_temp.id('c1')$$);
select pg_temp.no('challenge: un-verify after the call relied on it', '23503', $$update challenges set status = 'expired' where challenge_id = pg_temp.id('ch1')$$);
select pg_temp.ok('call c2 opens, registry eligible', $$insert into calls (call_id, tenant_id, rules_version, subject_id, registry_result) values (pg_temp.id('c2'), pg_temp.id('t1'), 'v1', pg_temp.id('s2'), 'eligible')$$);
select pg_temp.no('call: verified by another call''s challenge', '23503', $$update calls set verified_at = now(), verified_challenge_id = pg_temp.id('ch1'), verified_challenge_status = 'verified' where call_id = pg_temp.id('c2')$$);
select pg_temp.ok('call c3 opens for a new subject', $$insert into calls (call_id, tenant_id, rules_version, subject_id, registry_result) values (pg_temp.id('c3'), pg_temp.id('t1'), 'v1', pg_temp.id('s3'), 'eligible')$$);
select pg_temp.no('call: registry ineligible yet verified', '23514', $$insert into calls (tenant_id, rules_version, subject_id, registry_result, verified_at, verified_challenge_id, verified_challenge_status) values (pg_temp.id('t1'), 'v1', pg_temp.id('s1'), 'ineligible', now(), pg_temp.id('ch1'), 'verified')$$);

-- =============================================================================================
-- Heard input: one reading, read back, then the caller's yes
-- =============================================================================================
select pg_temp.ok('heard: an address given by voice, not yet read back', $$insert into heard_values (heard_id, tenant_id, call_id, kind, field, raw_text, readings, value, status) overriding system value values (9001, pg_temp.id('t1'), pg_temp.id('c3'), 'email', 'contact_email', 'jay at north haul dot com', '["jay@northhaul.example"]', 'jay@northhaul.example', 'resolved')$$);
select pg_temp.no('challenge: spoken address with no heard value', '23514', $$insert into challenges (tenant_id, call_id, destination, destination_source, code_hmac, send_no, expires_at) values (pg_temp.id('t1'), pg_temp.id('c3'), 'jay@northhaul.example', 'self_asserted', decode(repeat('ab', 32), 'hex'), 1, now() + interval '10 minutes')$$);
select pg_temp.no('challenge: spoken address that was never confirmed', '23503', $$insert into challenges (tenant_id, call_id, destination, destination_source, destination_heard_id, destination_heard_status, code_hmac, send_no, expires_at) values (pg_temp.id('t1'), pg_temp.id('c3'), 'jay@northhaul.example', 'self_asserted', 9001, 'confirmed', decode(repeat('ab', 32), 'hex'), 1, now() + interval '10 minutes')$$);
select pg_temp.no('heard: confirmed without a read-back', '23514', $$update heard_values set status = 'confirmed', confirmed_words = 'yes', confirmed_at = now() where heard_id = 9001$$);
select pg_temp.no('heard: confirmed before it was read back', '23514', $$update heard_values set status = 'confirmed', read_back_text = 'j a y at ...', read_back_at = now(), confirmed_words = 'yes', confirmed_at = now() - interval '1 minute' where heard_id = 9001$$);
select pg_temp.no('heard: confirmed with empty words', '23514', $$update heard_values set status = 'confirmed', read_back_text = 'j a y at ...', read_back_at = now(), confirmed_words = '  ', confirmed_at = now() where heard_id = 9001$$);
select pg_temp.ok('heard: read back, then confirmed', $$update heard_values set status = 'confirmed', read_back_text = 'j a y at n o r t h h a u l dot example', read_back_at = now(), confirmed_words = 'yes that is right', confirmed_at = now() where heard_id = 9001$$);
select pg_temp.ok('challenge: to the confirmed spoken address', $$insert into challenges (tenant_id, call_id, destination, destination_source, destination_heard_id, destination_heard_status, code_hmac, send_no, expires_at) values (pg_temp.id('t1'), pg_temp.id('c3'), 'jay@northhaul.example', 'self_asserted', 9001, 'confirmed', decode(repeat('ab', 32), 'hex'), 1, now() + interval '10 minutes')$$);
select pg_temp.no('heard: a value while two readings remain', '23514', $$insert into heard_values (tenant_id, call_id, kind, field, raw_text, readings, value, status) values (pg_temp.id('t1'), pg_temp.id('c1'), 'amount', 'counter_offer', 'two fifty', '[{"total": 250}, {"per_mile": 2.5}]', '250', 'resolved')$$);
select pg_temp.no('heard: resolved with no value', '23514', $$insert into heard_values (tenant_id, call_id, kind, field, raw_text, readings, status) values (pg_temp.id('t1'), pg_temp.id('c1'), 'amount', 'counter_offer', 'two fifty', '[]', 'resolved')$$);
select pg_temp.ok('heard: "two fifty" kept as ambiguous', $$insert into heard_values (heard_id, tenant_id, call_id, kind, field, raw_text, asr_confidence, readings) overriding system value values (9002, pg_temp.id('t1'), pg_temp.id('c1'), 'amount', 'counter_offer', 'two fifty', 0.61, '[{"total": 250}, {"per_mile": 2.5}]')$$);
select pg_temp.ok('heard: "twenty-two hundred total" has one reading', $$insert into heard_values (heard_id, tenant_id, call_id, kind, field, raw_text, readings, value, status) overriding system value values (9003, pg_temp.id('t1'), pg_temp.id('c1'), 'amount', 'counter_offer', 'twenty-two hundred total', '[{"total": 2200}]', '2200', 'resolved')$$);

-- =============================================================================================
-- Tool ledger and negotiation
-- =============================================================================================
select pg_temp.ok('invocation: recorded in progress', $$insert into tool_invocations (tenant_id, call_id, invocation_key, tool, request_hash) values (pg_temp.id('t1'), pg_temp.id('c1'), 'k1', 'evaluate_offer', '\x01'), (pg_temp.id('t1'), pg_temp.id('c1'), 'k2', 'evaluate_offer', '\x02'), (pg_temp.id('t1'), pg_temp.id('c1'), 'k3', 'evaluate_offer', '\x03')$$);
select pg_temp.no('invocation: the same key twice', '23505', $$insert into tool_invocations (tenant_id, call_id, invocation_key, tool, request_hash) values (pg_temp.id('t1'), pg_temp.id('c1'), 'k1', 'evaluate_offer', '\x01')$$);
select pg_temp.no('invocation: done with no stored response', '23514', $$update tool_invocations set status = 'done' where invocation_key = 'k1'$$);
select pg_temp.no('invocation: a response that carries the limit', '23514', $$update tool_invocations set status = 'done', response = '{"status": "ok", "data": {"item": {"limit_price": 2300}}}' where invocation_key = 'k1'$$);
select pg_temp.no('negotiation: for a call that is not verified', '23503', $$insert into negotiations (tenant_id, subject_id, item_id, call_id, direction, limit_price) values (pg_temp.id('t1'), pg_temp.id('s2'), pg_temp.id('i1'), pg_temp.id('c2'), 'buy', 2300)$$);
select pg_temp.no('negotiation: for a subject other than the call''s', '23503', $$insert into negotiations (tenant_id, subject_id, item_id, call_id, direction, limit_price) values (pg_temp.id('t1'), pg_temp.id('s2'), pg_temp.id('i1'), pg_temp.id('c1'), 'buy', 2300)$$);
select pg_temp.no('negotiation: born already agreed', 'P0001', $$insert into negotiations (tenant_id, subject_id, item_id, call_id, direction, limit_price, last_counter, agreed_price, state) values (pg_temp.id('t1'), pg_temp.id('s1'), pg_temp.id('i1'), pg_temp.id('c1'), 'buy', 2300, 2100, 2100, 'agreed')$$);
select pg_temp.ok('negotiation: opens for c1 on i1', $$insert into negotiations (negotiation_id, tenant_id, subject_id, item_id, call_id, direction, limit_price, last_offer) values (pg_temp.id('n1'), pg_temp.id('t1'), pg_temp.id('s1'), pg_temp.id('i1'), pg_temp.id('c1'), 'buy', 2300, 2000)$$);
select pg_temp.no('negotiation: a second one for the same subject and item', '23505', $$insert into negotiations (tenant_id, subject_id, item_id, call_id, direction, limit_price) values (pg_temp.id('t1'), pg_temp.id('s1'), pg_temp.id('i1'), pg_temp.id('c1'), 'buy', 2300)$$);
select pg_temp.no('negotiation: our offer past the limit', '23514', $$update negotiations set last_offer = 2400 where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('negotiation: agreeing past the limit', '23514', $$update negotiations set last_counter = 2500, agreed_price = 2500, state = 'agreed' where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('negotiation: agreeing a number nobody proposed', '23514', $$update negotiations set last_counter = 2200, agreed_price = 2100, state = 'agreed' where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('negotiation: agreed state with no price', '23514', $$update negotiations set state = 'agreed' where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('negotiation: a state the schema does not have', 'P0001', $$update negotiations set state = 'declined' where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('round: spent on an ambiguous amount', '23503', $$insert into negotiation_rounds (tenant_id, negotiation_id, round_no, max_rounds, call_id, invocation_key, heard_id, counter, decision) values (pg_temp.id('t1'), pg_temp.id('n1'), 1, 3, pg_temp.id('c1'), 'k1', 9002, 250, 'counter')$$);
select pg_temp.eq('round: none used by the ambiguous amount', '0', $$select count(*)::text from negotiation_rounds where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.ok('round 1: on the resolved amount', $$insert into negotiation_rounds (tenant_id, negotiation_id, round_no, max_rounds, call_id, invocation_key, heard_id, counter, offer, decision) values (pg_temp.id('t1'), pg_temp.id('n1'), 1, 3, pg_temp.id('c1'), 'k1', 9003, 2200, 2100, 'counter')$$);
select pg_temp.no('round: a redelivered call spending a second round', '23505', $$insert into negotiation_rounds (tenant_id, negotiation_id, round_no, max_rounds, call_id, invocation_key, heard_id, counter, decision) values (pg_temp.id('t1'), pg_temp.id('n1'), 2, 3, pg_temp.id('c1'), 'k1', 9003, 2200, 'counter')$$);
select pg_temp.no('round: past the cap', '23514', $$insert into negotiation_rounds (tenant_id, negotiation_id, round_no, max_rounds, call_id, invocation_key, heard_id, counter, decision) values (pg_temp.id('t1'), pg_temp.id('n1'), 4, 3, pg_temp.id('c1'), 'k2', 9003, 2200, 'counter')$$);
select pg_temp.no('round: claiming a higher cap than the negotiation has', '23503', $$insert into negotiation_rounds (tenant_id, negotiation_id, round_no, max_rounds, call_id, invocation_key, heard_id, counter, decision) values (pg_temp.id('t1'), pg_temp.id('n1'), 4, 5, pg_temp.id('c1'), 'k2', 9003, 2200, 'counter')$$);
select pg_temp.no('heard: rejecting an amount a round already used', '23503', $$update heard_values set status = 'rejected' where heard_id = 9003$$);
select pg_temp.ok('negotiation: agreed at the caller''s 2150, inside the limit', $$update negotiations set last_offer = 2100, last_counter = 2150, agreed_price = 2150, quote_version = 1, state = 'agreed' where negotiation_id = pg_temp.id('n1')$$);

-- =============================================================================================
-- Holds: confirmation evidence, the agreed price, one active hold per item
-- =============================================================================================
select pg_temp.ok('heard: terms read back, waiting for the yes', $$insert into heard_values (heard_id, tenant_id, call_id, kind, field, raw_text, readings, value, status, read_back_text, read_back_at) overriding system value values (9004, pg_temp.id('t1'), pg_temp.id('c1'), 'confirmation', 'commit_terms', 'uh', '["pending"]', 'pending', 'read_back', 'L-1001 for 2150 all in, pickup March 4 at 9 AM Central', now())$$);
select pg_temp.no('hold: terms read back but no yes on record', '23503', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c1'), pg_temp.id('s1'), 'dry_run', pg_temp.id('n1'), 2150, 1, 9004)$$);
select pg_temp.ok('heard: the caller says yes to the terms', $$update heard_values set status = 'confirmed', raw_text = 'yes book it', value = 'yes', readings = '["yes"]', confirmed_words = 'yes book it', confirmed_at = now() where heard_id = 9004$$);
select pg_temp.no('hold: a price other than the agreed one', '23503', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c1'), pg_temp.id('s1'), 'dry_run', pg_temp.id('n1'), 2250, 1, 9004)$$);
select pg_temp.no('hold: an old quote version', '23503', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c1'), pg_temp.id('s1'), 'dry_run', pg_temp.id('n1'), 2150, 0, 9004)$$);
select pg_temp.no('hold: a negotiated item with no negotiation', '23514', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c1'), pg_temp.id('s1'), 'dry_run', 9004)$$);
select pg_temp.no('hold: lying about the item''s direction to skip the price', '23503', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'none', pg_temp.id('c1'), pg_temp.id('s1'), 'dry_run', 9004)$$);
select pg_temp.no('hold: for a call that is not verified', '23503', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i3'), 'none', pg_temp.id('c2'), pg_temp.id('s2'), 'dry_run', 9004)$$);
select pg_temp.no('hold: a mode other than the call''s', '23503', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c1'), pg_temp.id('s1'), 'live', pg_temp.id('n1'), 2150, 1, 9004)$$);
select pg_temp.ok('hold h1: c1 takes i1 at the agreed price', $$insert into holds (hold_id, tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('h1'), pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c1'), pg_temp.id('s1'), 'dry_run', pg_temp.id('n1'), 2150, 1, 9004)$$);
select pg_temp.no('negotiation: changing the price under a hold', '23503', $$update negotiations set last_counter = 2250, agreed_price = 2250 where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('negotiation: taking the agreement back under a hold', '23503', $$update negotiations set state = 'open', agreed_price = null, quote_version = quote_version + 1 where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('hold: born committed', 'P0001', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, terms_heard_id, state) values (pg_temp.id('t1'), pg_temp.id('i3'), 'none', pg_temp.id('c1'), pg_temp.id('s1'), 'dry_run', 9004, 'committed')$$);
select pg_temp.no('heard: withdrawing the yes a hold rests on', '23503', $$update heard_values set status = 'rejected' where heard_id = 9004$$);
select pg_temp.no('call: un-verifying a call that holds an item', '23503', $$update calls set verified_at = null, verified_challenge_id = null, verified_challenge_status = null, first_disclosed_at = null, stage = 'verify', past_gate = false where call_id = pg_temp.id('c1')$$);

select pg_temp.ok('a second caller is verified and has agreed on the same item', $$select pg_temp.ready_call('c5', 's4', 'i1', 2200)$$);
select pg_temp.no('hold: the second caller on a held item (the race)', '23505', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c5'), pg_temp.id('s4'), 'dry_run', pg_temp.id('c5.neg'), 2200, 1, pg_temp.terms('c5'))$$);
select pg_temp.no('hold: a dry run that dispatched', '23514', $$update holds set dispatches = 1, dispatched_at = now() where hold_id = pg_temp.id('h1')$$);
select pg_temp.ok('hold h1: dry-run commit', $$update holds set state = 'committed' where hold_id = pg_temp.id('h1')$$);
select pg_temp.no('hold: a committed hold going back to held', 'P0001', $$update holds set state = 'held' where hold_id = pg_temp.id('h1')$$);
select pg_temp.no('hold: a committed hold being released', 'P0001', $$update holds set state = 'released', release_reason = 'call_ended' where hold_id = pg_temp.id('h1')$$);
select pg_temp.no('negotiation: taking the agreement back under a committed hold', '23503', $$update negotiations set state = 'open', agreed_price = null, quote_version = quote_version + 1 where negotiation_id = pg_temp.id('n1')$$);
select pg_temp.no('hold: still one per item after the commit', '23505', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i1'), 'buy', pg_temp.id('c5'), pg_temp.id('s4'), 'dry_run', pg_temp.id('c5.neg'), 2200, 1, pg_temp.terms('c5'))$$);

-- A live call on i2: the send is recorded before it happens, and only evidence can undo it.
select pg_temp.ok('a live caller is ready on i2', $$select pg_temp.ready_call('c6', 's2', 'i2', 1600, 'live')$$);
select pg_temp.ok('hold h2: live hold on i2', $$insert into holds (hold_id, tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('h2'), pg_temp.id('t1'), pg_temp.id('i2'), 'buy', pg_temp.id('c6'), pg_temp.id('s2'), 'live', pg_temp.id('c6.neg'), 1600, 1, pg_temp.terms('c6'))$$);
select pg_temp.ok('a dry-run caller is ready on i2', $$select pg_temp.ready_call('c7', 's4', 'i2', 1650)$$);
select pg_temp.ok('hold: a dry-run hold beside a live one', $$insert into holds (hold_id, tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('h3'), pg_temp.id('t1'), pg_temp.id('i2'), 'buy', pg_temp.id('c7'), pg_temp.id('s4'), 'dry_run', pg_temp.id('c7.neg'), 1650, 1, pg_temp.terms('c7'))$$);
select pg_temp.no('hold: unknown before anything was sent', '23514', $$update holds set state = 'unknown' where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('hold: a live commit with no send on record', '23514', $$update holds set state = 'committed', external_ref = 'B-1' where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('hold: a second dispatch', '23514', $$update holds set dispatches = 2, dispatched_at = now() where hold_id = pg_temp.id('h2')$$);
select pg_temp.ok('hold h2: the send is recorded', $$update holds set dispatches = 1, dispatched_at = now() where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('hold: a timer releasing a hold that was sent', '23514', $$update holds set state = 'released', release_reason = 'never_sent' where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('hold: a live commit with no reference from the system of record', '23514', $$update holds set state = 'committed' where hold_id = pg_temp.id('h2')$$);
select pg_temp.ok('hold h2: no clear reply, so unknown', $$update holds set state = 'unknown' where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('hold: an unknown hold going back to held', 'P0001', $$update holds set state = 'held' where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('negotiation: taking the agreement back while the booking is unknown', '23503', $$update negotiations set state = 'open', agreed_price = null, quote_version = quote_version + 1 where negotiation_id = pg_temp.id('c6.neg')$$);
select pg_temp.no('hold: a negative count of checks', '23514', $$update holds set checks = -1 where hold_id = pg_temp.id('h2')$$);
select pg_temp.ok('hold h2: the reconciler learned nothing and will ask again later', $$update holds set checks = checks + 1, next_check_at = now() + interval '30 seconds' where hold_id = pg_temp.id('h2')$$);
select pg_temp.eq('work_gaps: an unknown commit with nobody assigned shows up', '1', $$select count(*)::text from work_gaps where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('work: claimed with no owner', '23514', $$insert into work_items (tenant_id, call_id, hold_id, kind, status, summary) values (pg_temp.id('t1'), pg_temp.id('c6'), pg_temp.id('h2'), 'unknown_commit', 'claimed', 'check booking')$$);
select pg_temp.ok('work: the unknown commit goes to a manager', $$insert into work_items (work_id, tenant_id, call_id, hold_id, kind, required_role, summary) values (pg_temp.id('w1'), pg_temp.id('t1'), pg_temp.id('c6'), pg_temp.id('h2'), 'unknown_commit', 'manager', 'Commit sent, no clear reply. Check the system of record.')$$);
select pg_temp.eq('work_gaps: clear again', '0', $$select count(*)::text from work_gaps where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('work: a second item of the same kind for one call', '23505', $$insert into work_items (tenant_id, call_id, kind, summary) values (pg_temp.id('t1'), pg_temp.id('c6'), 'unknown_commit', 'again')$$);
select pg_temp.no('work: an owner from another tenant', '23503', $$update work_items set status = 'claimed', owner_member_id = pg_temp.id('mgr2') where work_id = pg_temp.id('w1')$$);
select pg_temp.no('work: closed with no reason', '23514', $$update work_items set status = 'closed', owner_member_id = pg_temp.id('mgr') where work_id = pg_temp.id('w1')$$);
select pg_temp.no('hold: a sweep releasing an unknown commit', '23514', $$update holds set state = 'released', release_reason = 'never_sent' where hold_id = pg_temp.id('h2')$$);
select pg_temp.ok('hold h2: a person checks the system of record and releases it', $$update holds set state = 'released', release_reason = 'resolved_by_person' where hold_id = pg_temp.id('h2')$$);
select pg_temp.no('hold: a released hold coming back', 'P0001', $$update holds set state = 'unknown', release_reason = null where hold_id = pg_temp.id('h2')$$);
select pg_temp.eq('hold: a released hold binds no agreement', 'true', $$select (bound_negotiation_id is null and negotiation_id is not null)::text from holds where hold_id = pg_temp.id('h2')$$);
select pg_temp.ok('negotiation: taken back once its hold is released', $$update negotiations set state = 'open', agreed_price = null, quote_version = quote_version + 1 where negotiation_id = pg_temp.id('c6.neg')$$);
select pg_temp.ok('negotiation: agreed again at a new number', $$update negotiations set last_counter = 1580, agreed_price = 1580, quote_version = quote_version + 1, state = 'agreed' where negotiation_id = pg_temp.id('c6.neg')$$);
select pg_temp.no('negotiation: deleted while a released hold still names it', '23503', $$delete from negotiations where negotiation_id = pg_temp.id('c6.neg')$$);
select pg_temp.ok('a third caller is ready on i2 (live)', $$select pg_temp.ready_call('c8', 's1', 'i2', 1620, 'live')$$);
select pg_temp.ok('hold: i2 can be held again after the release', $$insert into holds (hold_id, tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id) values (pg_temp.id('h4'), pg_temp.id('t1'), pg_temp.id('i2'), 'buy', pg_temp.id('c8'), pg_temp.id('s1'), 'live', pg_temp.id('c8.neg'), 1620, 1, pg_temp.terms('c8'))$$);
select pg_temp.ok('hold h4: sent and confirmed by the system of record', $$update holds set dispatches = 1, dispatched_at = now(), state = 'committed', external_ref = 'B-7781' where hold_id = pg_temp.id('h4')$$);
select pg_temp.no('hold: released with no reason', '23514', $$update holds set state = 'released' where hold_id = pg_temp.id('h3')$$);
select pg_temp.ok('hold h3: released, never sent', $$update holds set state = 'released', release_reason = 'never_sent' where hold_id = pg_temp.id('h3')$$);
select pg_temp.ok('a fourth caller is ready on i2 (dry run)', $$select pg_temp.ready_call('c10', 's3', 'i2', 1640)$$);
select pg_temp.ok('negotiation: an agreement nobody holds runs out of rounds', $$update negotiations set state = 'exhausted', agreed_price = null, quote_version = quote_version + 1 where negotiation_id = pg_temp.id('c10.neg')$$);
select pg_temp.no('negotiation: out of rounds and open again', 'P0001', $$update negotiations set state = 'open' where negotiation_id = pg_temp.id('c10.neg')$$);
select pg_temp.ok('negotiation: the caller takes the final offer after the last round', $$update negotiations set agreed_price = last_counter, quote_version = quote_version + 1, state = 'agreed' where negotiation_id = pg_temp.id('c10.neg')$$);

-- An item with no negotiation (an appointment slot) needs only a verified caller and a yes.
select pg_temp.ok('a caller is ready on the slot', $$select pg_temp.ready_call('c9', 's2', 'i3', null)$$);
select pg_temp.ok('hold: a slot with no price', $$insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, terms_heard_id) values (pg_temp.id('t1'), pg_temp.id('i3'), 'none', pg_temp.id('c9'), pg_temp.id('s2'), 'dry_run', pg_temp.terms('c9'))$$);

-- =============================================================================================
-- Journal, outbox, close-out
-- =============================================================================================
select pg_temp.ok('invocation k1: done, response stored', $$update tool_invocations set status = 'done', response = '{"status": "counter", "offer": 2100}', finished_at = now() where invocation_key = 'k1'$$);
select pg_temp.eq('audit_gaps: a finished tool call with no event shows up', '1', $$select count(*)::text from audit_gaps$$);
select pg_temp.ok('event: appended with the next sequence', $$insert into events (tenant_id, call_id, seq, item_id, type, tool, invocation_key, result, duration_ms, payload) values (pg_temp.id('t1'), pg_temp.id('c1'), 1, pg_temp.id('i1'), 'tool_result', 'evaluate_offer', 'k1', 'ok', 41, '{"round": 1, "offer": 2100}')$$);
select pg_temp.eq('audit_gaps: clear again', '0', $$select count(*)::text from audit_gaps$$);
select pg_temp.no('event: reusing a sequence number', '23505', $$insert into events (tenant_id, call_id, seq, type) values (pg_temp.id('t1'), pg_temp.id('c1'), 1, 'note')$$);
select pg_temp.no('event: for a tool call that was never recorded', '23503', $$insert into events (tenant_id, call_id, seq, type, invocation_key) values (pg_temp.id('t1'), pg_temp.id('c1'), 2, 'tool_result', 'nope')$$);
select pg_temp.no('event: a payload that carries a code', '23514', $$insert into events (tenant_id, call_id, seq, type, payload) values (pg_temp.id('t1'), pg_temp.id('c1'), 2, 'code_sent', '{"challenge": {"code": "482913"}}')$$);
select pg_temp.no('event: rewriting history', 'P0001', $$update events set reason = 'edited' where call_id = pg_temp.id('c1')$$);
select pg_temp.no('event: deleting history', 'P0001', $$delete from events where call_id = pg_temp.id('c1')$$);
select pg_temp.ok('outbox: one confirmation for the commit', $$insert into outbox (tenant_id, call_id, effect, business_key, payload) values (pg_temp.id('t1'), pg_temp.id('c1'), 'send_confirmation', pg_temp.id('h1')::text, '{"template": "commit_confirmed"}')$$);
select pg_temp.no('outbox: the same confirmation queued twice', '23505', $$insert into outbox (tenant_id, call_id, effect, business_key) values (pg_temp.id('t1'), pg_temp.id('c1'), 'send_confirmation', pg_temp.id('h1')::text)$$);
select pg_temp.no('outbox: marked sent with no time', '23514', $$update outbox set status = 'sent' where call_id = pg_temp.id('c1')$$);
select pg_temp.eq('undelivered: empty while the notice is still being tried', '0', $$select count(*)::text from undelivered$$);
select pg_temp.ok('a second notice is queued', $$insert into outbox (tenant_id, call_id, effect, business_key) values (pg_temp.id('t1'), pg_temp.id('c1'), 'send_summary', 'c1')$$);
select pg_temp.ok('outbox: given up on after the last try', $$update outbox set status = 'dead', attempts = 8, last_error = 'recipient_not_allowed' where effect = 'send_summary' and call_id = pg_temp.id('c1')$$);
select pg_temp.eq('undelivered: the dead notice shows up', '1 send_summary', $$select count(*) || ' ' || min(effect) from undelivered$$);
select pg_temp.no('call: an outcome while still open', '23514', $$update calls set outcome = 'committed' where call_id = pg_temp.id('c1')$$);
select pg_temp.ok('call c1: closed out as committed', $$update calls set outcome = 'committed', exit_reason = 'committed', stage = 'closed', ended_at = now() where call_id = pg_temp.id('c1')$$);
select pg_temp.eq('kpi_daily: one commit, headroom (2300-2150)/2300', '1 0.0652', $$select commits || ' ' || avg_headroom from kpi_daily where tenant_id = pg_temp.id('t1') and source = 'test'$$);
select pg_temp.eq('tool_latency_daily: read from the journal', 'evaluate_offer 41', $$select tool || ' ' || p50_ms from tool_latency_daily where tenant_id = pg_temp.id('t1')$$);

-- =============================================================================================
-- Tenants and levels
-- =============================================================================================
select pg_temp.ok('a call in the other tenant', $$insert into calls (call_id, tenant_id, rules_version, subject_id) values (pg_temp.id('cx'), pg_temp.id('t2'), 'v1', pg_temp.id('sx'))$$);
select pg_temp.ok('a rep-level work item', $$insert into work_items (tenant_id, call_id, kind, summary) values (pg_temp.id('t1'), pg_temp.id('c1'), 'handoff', 'Booked dry run. Send the paperwork.')$$);
select set_config('app.tenant_id', pg_temp.id('t1')::text, true) \gset

set local role harness_engine;
select pg_temp.eq('engine: sees only its tenant''s calls', '0', $$select count(*)::text from calls where tenant_id <> pg_temp.id('t1')$$);
select pg_temp.eq('engine: does see its own tenant', 'true', $$select (count(*) > 0)::text from calls$$);
select pg_temp.no('engine: writing a row into another tenant', '42501', $$insert into calls (tenant_id, rules_version) values (pg_temp.id('t2'), 'v1')$$);
select pg_temp.no('engine: deleting a hold', '42501', $$delete from holds$$);
select pg_temp.no('engine: updating the journal', '42501', $$update events set reason = 'x'$$);
select pg_temp.no('engine: moving a setting''s bounds', '42501', $$update settings set max_value = 1000$$);
select pg_temp.no('engine: a setting past its bounds', '23514', $$update settings set value = 11 where key = 'live_commit_daily_cap'$$);
select pg_temp.ok('engine: a setting inside its bounds', $$update settings set value = 3 where key = 'live_commit_daily_cap'$$);
reset role;

set local role ops_rep;
select pg_temp.no('rep: reading the limit on items', '42501', $$select limit_price from items$$);
select pg_temp.no('rep: reading the limit on negotiations', '42501', $$select limit_price from negotiations$$);
select pg_temp.no('rep: reading the KPI view', '42501', $$select * from kpi_daily$$);
select pg_temp.no('rep: reading challenges', '42501', $$select * from challenges$$);
select pg_temp.eq('rep: sees items without the limit, own tenant only', '3', $$select count(*)::text from items_visible$$);
select pg_temp.eq('rep: does not see manager-level work', '1 handoff', $$select count(*) || ' ' || min(kind) from work_items$$);
select pg_temp.eq('rep: cannot claim manager-level work (no row matches)', '0', $$with u as (update work_items set status = 'claimed', owner_member_id = pg_temp.id('rep') where kind = 'unknown_commit' returning 1) select count(*)::text from u$$);
select pg_temp.eq('rep: claims rep-level work', '1', $$with u as (update work_items set status = 'claimed', owner_member_id = pg_temp.id('rep'), version = version + 1 where kind = 'handoff' and status = 'open' returning 1) select count(*)::text from u$$);
select pg_temp.eq('rep: a second claim finds nothing to take', '0', $$with u as (update work_items set status = 'claimed', owner_member_id = pg_temp.id('rep') where kind = 'handoff' and status = 'open' returning 1) select count(*)::text from u$$);
select pg_temp.no('rep: editing a call', '42501', $$update calls set exit_reason = 'x'$$);
reset role;

set local role ops_manager;
select pg_temp.eq('manager: reads the limit', '2300.00', $$select limit_price::text from items where external_ref = 'L-1001'$$);
select pg_temp.eq('manager: reads the KPIs, own tenant only', '1', $$select count(distinct tenant_id)::text from kpi_daily$$);
select pg_temp.eq('manager: sees both levels of work', '2', $$select count(*)::text from work_items$$);
select pg_temp.no('manager: reading challenges', '42501', $$select * from challenges$$);
select pg_temp.eq('manager: sees what was never delivered', '1', $$select count(*)::text from undelivered$$);
select pg_temp.no('manager: editing a hold', '42501', $$update holds set state = 'released'$$);
reset role;

select set_config('app.tenant_id', '', true) \gset
set local role ops_manager;
select pg_temp.eq('no tenant set: nothing is visible', '0', $$select count(*)::text from calls$$);
reset role;

-- =============================================================================================
\o
\set QUIET off
\if :{?show}
select n, name, coalesce(hit, got) as refused_by from results where kind = 'reject' order by n;
\endif
select kind, count(*) as cases, count(*) filter (where pass) as passed from results group by kind order by kind;
select n, name, kind, expected, got from results where not pass order by n;
do $$
declare f int; t int;
begin
  select count(*) filter (where not pass), count(*) into f, t from results;
  if f > 0 then raise exception '% of % schema checks failed', f, t; end if;
  raise notice 'all % schema checks passed', t;
end $$;
rollback;
