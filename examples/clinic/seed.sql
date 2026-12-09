-- Clinic demo data. Synthetic: no real patient, provider or clinic. Addresses use the reserved
-- .example domain. Same tables as the sales desk; a slot has no price, and no clinical detail
-- is stored: the harness books a slot and nothing else.
--
-- Slots are not seeded: they come from the scheduling system through the search tool. The rules
-- version and the settings come from `python -m harness.admin register examples/clinic/agent.yaml`.
set search_path = harness, public;

insert into tenants (tenant_id, name, tz) values
  ('c0000000-0000-4000-8000-000000000001', 'Demo Family Clinic', 'America/Los_Angeles')
on conflict do nothing;

insert into members (tenant_id, idp_subject, role) values
  ('c0000000-0000-4000-8000-000000000001', 'demo|office-manager', 'manager'),
  ('c0000000-0000-4000-8000-000000000001', 'demo|front-desk', 'rep')
on conflict do nothing;

insert into subjects (tenant_id, kind, external_key, display_name, status, contact_email, contact_source) values
  ('c0000000-0000-4000-8000-000000000001', 'patient', 'P-70001', 'Sample Patient One',   'active', 'one@patients.example', 'on_file'),
  ('c0000000-0000-4000-8000-000000000001', 'patient', 'P-70002', 'Sample Patient Two',   'active', 'two@patients.example', 'on_file'),
  ('c0000000-0000-4000-8000-000000000001', 'patient', 'P-70003', 'Sample Patient Three', 'active', 'three@patients.example', 'on_file')
on conflict do nothing;
