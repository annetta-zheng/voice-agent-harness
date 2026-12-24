#!/bin/sh
# voice-agent-harness: the race, at the database, with real concurrent sessions.
#
#   db/race.sh [callers]        default 8; uses PGHOST / PGPORT / PGUSER like psql does
#   make race-sql               the same, in the stack's database container (CI runs this)
#
# Plain sh, so it also runs where there is no bash (the PostgreSQL image). RACE_SCHEMA names the
# schema file when the script is not run from its own folder.
#
# Scenario 1: N verified callers have each agreed a price on the same item and said yes.
#             All N try to take the hold at the same moment, each in its own session.
#             Expected: exactly one insert succeeds; every other gets SQLSTATE 23505.
# Scenario 2: the platform redelivers one tool call N times at once.
#             Expected: exactly one ledger row; every other delivery finds it.
#
# Runs in its own scratch database and drops it afterwards.
set -eu
n="${1:-8}"
db="vah_race_$$"
schema="${RACE_SCHEMA:-$(cd "$(dirname "$0")" && pwd)/schema.sql}"
out="$(mktemp -d)"
trap 'dropdb --if-exists "$db" >/dev/null 2>&1; rm -rf "$out"' EXIT

createdb "$db"
psql -q -v ON_ERROR_STOP=1 -1 -d "$db" -f "$schema" >/dev/null

psql -q -v ON_ERROR_STOP=1 -d "$db" -v n="$n" >/dev/null <<'SQL'
set search_path = harness, public;
insert into tenants (tenant_id, name) values ('00000000-0000-0000-0000-0000000000a1', 'Race');
insert into rulesets values ('00000000-0000-0000-0000-0000000000a1', 'v1', 'sales', decode(repeat('00', 32), 'hex'));
insert into items (item_id, tenant_id, kind, external_ref, direction, posted_price, limit_price)
values ('00000000-0000-0000-0000-0000000000b1', '00000000-0000-0000-0000-0000000000a1', 'load', 'L-RACE', 'buy', 2000, 2300);
create table public.racers (i int primary key, call_id uuid, subject_id uuid, negotiation_id uuid, heard_id bigint);
select set_config('race.n', :'n', false);
do $$
declare t uuid := '00000000-0000-0000-0000-0000000000a1'; it uuid := '00000000-0000-0000-0000-0000000000b1';
        c uuid; s uuid; ch uuid; ng uuid; h bigint;
begin
  for i in 1..current_setting('race.n')::int loop
    c := gen_random_uuid(); s := gen_random_uuid(); ch := gen_random_uuid(); ng := gen_random_uuid();
    insert into subjects (subject_id, tenant_id, kind, external_key, status, contact_email, contact_source)
    values (s, t, 'carrier', (910000 + i)::text, 'active', 'desk' || i || '@carrier.example', 'on_file');
    insert into calls (call_id, tenant_id, rules_version, subject_id, registry_result) values (c, t, 'v1', s, 'eligible');
    insert into challenges (challenge_id, tenant_id, call_id, destination, destination_source, code_hmac, send_no, status, expires_at)
    values (ch, t, c, 'desk' || i || '@carrier.example', 'on_file', decode(repeat('ab', 32), 'hex'), 1, 'verified', now() + interval '10 minutes');
    update calls set verified_at = now(), verified_challenge_id = ch, verified_challenge_status = 'verified', stage = 'sales', past_gate = true where call_id = c;
    -- A negotiation starts open (the trigger refuses anything else); the agreement is a move.
    insert into negotiations (negotiation_id, tenant_id, subject_id, item_id, call_id, direction, limit_price, last_offer, quote_version)
    values (ng, t, s, it, c, 'buy', 2300, 2000, 0);
    update negotiations set state = 'agreed', last_counter = 2100 + i, agreed_price = 2100 + i, quote_version = 1 where negotiation_id = ng;
    insert into heard_values (tenant_id, call_id, kind, field, raw_text, readings, value, status, read_back_text, read_back_at, confirmed_words, confirmed_at)
    values (t, c, 'confirmation', 'commit_terms', 'yes book it', '["yes"]', 'yes', 'confirmed', 'terms read back', now(), 'yes book it', now())
    returning heard_id into h;
    insert into public.racers values (i, c, s, ng, h);
  end loop;
end $$;
SQL

# Every session waits for the same wall-clock instant, then inserts.
go="$(psql -Atq -d "$db" -c "select (clock_timestamp() + interval '1.5 seconds')::text")"
for i in $(seq 1 "$n"); do
  psql -Atq -d "$db" -v i="$i" -v go="$go" >"$out/hold.$i" 2>&1 <<'SQL' &
set search_path = harness, public;
\set VERBOSITY sqlstate
select pg_sleep(greatest(0, extract(epoch from (:'go'::timestamptz - clock_timestamp())))) \g /dev/null
insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id)
select '00000000-0000-0000-0000-0000000000a1', '00000000-0000-0000-0000-0000000000b1', 'buy',
       r.call_id, r.subject_id, 'dry_run', r.negotiation_id, 2100 + r.i, 1, r.heard_id
  from public.racers r where r.i = :i
returning 'won';
SQL
done
wait

go="$(psql -Atq -d "$db" -c "select (clock_timestamp() + interval '1.5 seconds')::text")"
for i in $(seq 1 "$n"); do
  psql -Atq -d "$db" -v go="$go" >"$out/inv.$i" 2>&1 <<'SQL' &
set search_path = harness, public;
select pg_sleep(greatest(0, extract(epoch from (:'go'::timestamptz - clock_timestamp())))) \g /dev/null
insert into tool_invocations (tenant_id, call_id, invocation_key, tool, request_hash)
select '00000000-0000-0000-0000-0000000000a1', call_id, 'turn-7:commit', 'commit', '\x07' from public.racers where i = 1
on conflict do nothing
returning 'ran';
SQL
done
wait

won="$(cat "$out"/hold.* | grep -c '^won$' || true)"
lost="$(cat "$out"/hold.* | grep -c '23505' || true)"
other="$(cat "$out"/hold.* | grep -v -e '^won$' -e '23505' | grep -c . || true)"
active="$(psql -Atq -d "$db" -c "select count(*) from harness.holds where state in ('held','committed','unknown')")"
ran="$(cat "$out"/inv.* | grep -c '^ran$' || true)"
rows="$(psql -Atq -d "$db" -c "select count(*) from harness.tool_invocations")"

echo "hold race:       $n callers -> $won won, $lost refused (23505), $other other; active holds on the item: $active"
echo "redelivery race: $n deliveries -> $ran ran the handler, $((n - ran)) found the ledger row; ledger rows: $rows"

if [ "$won" = 1 ] && [ "$lost" = "$((n - 1))" ] && [ "$other" = 0 ] && [ "$active" = 1 ] && [ "$ran" = 1 ] && [ "$rows" = 1 ]; then
  echo "PASS"
else
  echo "FAIL"; cat "$out"/hold.* "$out"/inv.*; exit 1
fi
