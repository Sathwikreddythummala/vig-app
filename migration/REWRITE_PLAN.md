# vig-app DB re-architecture — rewrite plan

Moving the app from the flat, all-TEXT, name-joined schema (26 CamelCase tables) to the
ID-joined schema in `001_target_schema.sql` (22 lowercase tables + 2 attachment tables).
Goal: real foreign keys so data-integrity drift (vehicle/driver/vendor name mismatches)
can't happen. All existing data migrates; unmatched references are left NULL for manual
in-app fixing.

## Approach — strangler / compatibility layer (NOT a route rewrite)

Instead of rewriting every route and template, we keep the app's `SHEET_HEADERS` shape and
translate at the data layer:

- **Reads:** compat VIEWS carry the OLD table names/columns, served FROM the new ID-joined
  tables (everything cast back to TEXT to mimic the old all-TEXT world). `get_all_records`
  and friends keep working unchanged.
- **Writes:** a **dispatch layer** (`services/compat_write.py`) turns each old-shaped
  `append_row/update_row/delete_row` into the right INSERT/UPDATE/DELETE on the new tables,
  resolving names (VehicleNumber, DriverName, VendorName) to FK IDs so integrity lands on
  save. `sheets_service` routes through it when `USE_COMPAT_WRITE=1`.
- Routes and templates are essentially untouched.

Two things stay as real tables the app reads/writes directly (attachment stores, not
relational data to normalize): **`document_files`** (migrated verbatim; Vehicle/Driver
entity_ids remapped to new UUIDs) and **`challan_receipts`** (challan photos, keyed by
challan id).

## Guardrails
- **Production is never touched in place.** Old (CamelCase) and new (lowercase) tables
  coexist in one DB. The live app only sees the old tables until cutover.
- Work happens on branch `feature/db-id-schema`. Nothing deploys until merged to `main`.
- Never print the DATABASE_URL or any secret.
- All testing runs against a throwaway `mig` schema (001 → ETL → 003), then `DROP SCHEMA`.
  Production `public` is read-only during tests.

## Phases

### Phase 0 — foundation  ✅
- `001_target_schema.sql` — target DDL (validated).
- `002_migrate_data.py` — batched ETL, Python-generated UUIDs (dry-run: ~11,765 rows,
  205 files, 4 challan photos).
- `services/db.py` — driver-agnostic (psycopg on Render, pg8000 fallback local) +
  `transaction()` for atomic multi-table writes.

### Phase 1 — read side (compat views)  ✅
- `003_compat_views.sql` — all 27 old names as views over the new tables. Verified: every
  view's row count matches the live table exactly.

### Phase 2 — write side (dispatch layer)  ✅
- `services/compat_write.py` — 24 writers incl. the fan-out/split ones (Vehicles, Drivers,
  OutsideVehicles, Billing, Receivables, OtherEMIs, DeliveryChallans) and AuditLogs.
  Documents + ChallanReceipts are direct-SQL in the app (document_files real table;
  challan_receipts via the challans route), so no dispatch writer.
- `sheets_service` wired to dispatch behind `USE_COMPAT_WRITE` (off by default).
- Verified end-to-end on a throwaway schema: insert/update/delete via the app's own write
  path, name→ID resolution, challan photo flow, polymorphic audit EntityID, document_files
  round trip, and read parity.

### Phase 3 — dev/test target  ✅
- Ran the whole app locally against a populated `mig` schema (ETL with blobs) with
  `APP_SCHEMA=mig USE_COMPAT_WRITE=1`. Every main page read 200 with correct data via the
  compat views (vehicles/fuel/billing/drivers/expenses/vendors/challans/GST/standup), and
  real end-to-end writes dispatched correctly with FK name->ID resolution: a fuel entry and
  a fan-out Billing invoice both landed in the normalized tables.
- **Bug found & fixed:** the DB layer shared one connection across request threads and the
  background audit-log threads -> protocol corruption (`UnicodeDecodeError 0xff`) on the
  read right after a write. Fixed by making the connection + in-transaction flag thread-local
  (`services/db.py`). Verified the exact repro is clean after the fix.

### Phase 4 — cutover  ⬜
1. In prod: create the new tables (apply 001), run the ETL for real (`ETL_COMMIT=1`, WITH
   blobs — no `ETL_SKIP_BLOBS`).
2. Rename the old CamelCase tables out of the way, apply 003 (views take the old names).
3. Deploy with `USE_COMPAT_WRITE=1`. Verify. Then drop the renamed old tables.

## Known manual-fix items (post-migration, in-app)
- 3 invoices (VIG-91, VIG-05(1), VIG-75) with inconsistent line date/month (header took the
  earliest/first) — review in-app.
- Any Billing vehicle/vendor or driver-name orphans surface as blank FKs to fix in-app
  (this is exactly the drift the new FKs now prevent going forward).
