-- Hotel demo data. Synthetic: no real hotel, guest or system. Addresses use the reserved
-- .example domain. Offers are not seeded: they come from the property system through search.
set search_path = harness, public;

insert into tenants (tenant_id, name, tz) values
  ('b0000000-0000-4000-8000-000000000001', 'Demo Harbor Hotel', 'America/New_York')
on conflict do nothing;

insert into members (tenant_id, idp_subject, role) values
  ('b0000000-0000-4000-8000-000000000001', 'demo|revenue-manager', 'manager'),
  ('b0000000-0000-4000-8000-000000000001', 'demo|front-desk', 'rep')
on conflict do nothing;

insert into subjects (tenant_id, kind, external_key, display_name, status, contact_email, contact_source) values
  ('b0000000-0000-4000-8000-000000000001', 'member', '440001', 'Sample Member One', 'active', 'one@members.example', 'on_file'),
  ('b0000000-0000-4000-8000-000000000001', 'member', '440002', 'Sample Member Two', 'active', 'two@members.example', 'on_file')
on conflict do nothing;
