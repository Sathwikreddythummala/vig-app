# vig-app DB re-architecture — rewrite plan

Moving the app from the flat, all-TEXT, name-joined schema (26 CamelCase tables) to the
ID-joined schema in `001_target_schema.sql` (22 lowercase tables + `document_blobs`).
Goal: real foreign keys so data-integrity drift (vehicle/driver/vendor name mismatches)
can't happen. All existing data migrates; unmatched references are left NULL for manual
in-app fixing.

## Guardrails
- **Production is never touched in place.** Old (CamelCase) and new (lowercase) tables
  coexist in one DB. The live app only sees the old tables until cutover.
- Work happens on branch `feature/db-id-schema`. Nothing deploys until merged.
- Never print the DATABASE_URL or any secret.

## Phases

### Phase 0 — foundation  ✅ (done)
- `migration/001_target_schema.sql` — target DDL (validated against live DB, rolled back).
- `migration/002_migrate_data.py` — batched ETL (dry-run validated: 11,765 rows, all 205 files).
- `services/db.py` — driver-agnostic: prefers psycopg (Render), falls back to pg8000
  (local, where native libpq is blocked). Same `execute()` interface.

### Phase 1 — data-access layer for the new schema  ⬜
- New query helpers that return route-friendly dicts via JOINs (IDs resolved to display
  names on read). Create/update/delete per entity against the new tables.
- Keep `gen_id`, `now_str`, `today_str`, `add_audit_log` equivalents.

### Phase 2 — rewrite routes + templates, module by module  ⬜
Order = most isolated / lowest-risk first; Billing/Invoices (most complex) last.
Read paths first (app keeps working), then writes, then template field names.
- [ ] settings, users
- [ ] parties (vendors + owners)
- [ ] drivers
- [ ] vehicles
- [ ] vehicle_assignments, vehicle_salaries, attendance, incentives
- [ ] fuel_entries
- [ ] mileage_reports
- [ ] delivery_challans + receipts/documents
- [ ] transactions (expenses/purse/incentives/outside merged)
- [ ] gst_purchases
- [ ] loans
- [ ] documents + document_blobs (file serving)
- [ ] invoices + invoice_lines + receipts (billing)  ← last, most complex
- [ ] standup_notes, standup_tasks
- [ ] audit_logs

### Phase 3 — dev/test target  ⬜
- Populate a persistent new schema (local throwaway schema or a Neon branch) via the ETL,
  run the app locally against it with pg8000, click through every screen.

### Phase 4 — cutover  ⬜
- Create the new tables in prod (parallel), run ETL for real (`ETL_COMMIT=1`, with blobs),
  deploy the rewritten app, verify, then drop the old CamelCase tables.

## Known manual-fix items (post-migration, in-app)
- 51 of 205 document links unresolved (file kept, entity blank).
- 3 invoices (VIG-91, VIG-05(1), VIG-75) with inconsistent date/month.
- Billing vehicle/vendor orphans, driver-name orphans (the drift the new FKs prevent).
