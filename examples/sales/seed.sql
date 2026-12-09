-- Sales desk demo data (the sample inventory is a freight board). Synthetic: no real carrier,
-- load, person or system. Registry numbers are in a range kept for examples; addresses use the
-- reserved .example domain.
--
-- This file holds who the tenant is and which subjects it already knows. Items are not seeded:
-- they come from the system of record through the search tool. The rules version and the
-- settings come from `python -m harness.admin register examples/sales/agent.yaml`.
set search_path = harness, public;

insert into tenants (tenant_id, name, tz) values
  ('f0000000-0000-4000-8000-000000000001', 'Demo Freight Brokerage', 'America/Chicago')
on conflict do nothing;

insert into members (tenant_id, idp_subject, role) values
  ('f0000000-0000-4000-8000-000000000001', 'demo|manager', 'manager'),
  ('f0000000-0000-4000-8000-000000000001', 'demo|rep-1', 'rep'),
  ('f0000000-0000-4000-8000-000000000001', 'demo|rep-2', 'rep')
on conflict do nothing;

-- 990004 is new: no contact on file, so the caller gives an address by voice and a person vets it.
-- 990005 passes the registry and is blocked by this tenant.
insert into subjects (tenant_id, kind, external_key, display_name, status, contact_email, contact_source, attrs) values
  ('f0000000-0000-4000-8000-000000000001', 'carrier', '990001', 'Prairie Line Haulers',  'active',  'dispatch@prairieline.example', 'on_file', '{"equipment": ["dry_van"], "power_units": 42}'),
  ('f0000000-0000-4000-8000-000000000001', 'carrier', '990002', 'Cold Creek Transport',  'active',  'ops@coldcreek.example',        'on_file', '{"equipment": ["reefer"], "power_units": 15}'),
  ('f0000000-0000-4000-8000-000000000001', 'carrier', '990003', 'Mesa Flatbed Co',       'active',  'desk@mesaflatbed.example',     'on_file', '{"equipment": ["flatbed"], "power_units": 8}'),
  ('f0000000-0000-4000-8000-000000000001', 'carrier', '990004', 'Two Rivers Freight',    'new',     null,                           null,      '{"equipment": ["dry_van"]}'),
  ('f0000000-0000-4000-8000-000000000001', 'carrier', '990005', 'Lakeshore Cartage',     'blocked', 'office@lakeshore.example',     'on_file', '{"equipment": ["dry_van"], "note": "blocked by the customer"}'),
  ('f0000000-0000-4000-8000-000000000001', 'carrier', '990007', 'Red Oak Carriers',      'active',  'loads@redoak.example',         'on_file', '{"equipment": ["dry_van"], "power_units": 23}'),
  ('f0000000-0000-4000-8000-000000000001', 'carrier', '990008', 'Gulf Plains Logistics', 'active',  'dispatch@gulfplains.example',  'on_file', '{"equipment": ["dry_van"], "power_units": 61}')
on conflict do nothing;
