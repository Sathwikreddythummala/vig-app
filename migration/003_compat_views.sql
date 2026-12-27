-- ============================================================================
-- COMPATIBILITY VIEWS  -  old table names/columns, served from the NEW schema.
--
-- These let the existing read paths (get_all_records) keep working unchanged
-- after cutover: each view has the OLD CamelCase name and columns, but its data
-- comes from the new ID-joined tables with joins resolving IDs back to names.
--
-- Everything is cast to TEXT (dates as 'YYYY-MM-DD', numerics as plain text) to
-- mimic the old all-TEXT tables, so callers that expect strings keep working.
--
-- NOTE: a view takes the old table's NAME, so this is applied at CUTOVER, after
-- the old CamelCase tables are renamed away. In dev we apply it in a throwaway
-- schema that has only the new tables.
-- ============================================================================

-- ---- FuelEntries  (simple-join pattern: vehicle_id/driver_id -> names) ----
CREATE VIEW "FuelEntries" AS
SELECT
  f.fuel_id::text                                        AS "FuelID",
  COALESCE(to_char(f.date,'YYYY-MM-DD'),'')              AS "EntryDate",
  COALESCE(v.vehicle_no,'')                              AS "VehicleNumber",
  COALESCE(d.name,'')                                    AS "DriverName",
  COALESCE(f.fuel_type,'')                               AS "FuelType",
  COALESCE(f.litres::text,'')                            AS "Litres",
  COALESCE(f.amount::text,'')                            AS "Amount",
  COALESCE(f.odometer::text,'')                          AS "Kilometre",
  COALESCE(f.station,'')                                 AS "FuelStation",
  COALESCE(f.payment_mode,'')                            AS "PaymentMode",
  COALESCE(f.payment_status,'')                          AS "PaymentStatus",
  COALESCE(to_char(f.paid_date,'YYYY-MM-DD'),'')         AS "PaidDate",
  COALESCE(to_char(f.created_at,'YYYY-MM-DD HH24:MI:SS'),'') AS "CreatedDate"
FROM fuel_entries f
LEFT JOIN vehicles v ON v.vehicle_id = f.vehicle_id
LEFT JOIN drivers  d ON d.driver_id  = f.driver_id;

-- ---- Expenses  (merged pattern: a slice of transactions) ----
CREATE VIEW "Expenses" AS
SELECT
  t.txn_id::text                                         AS "ExpenseID",
  COALESCE(to_char(t.date,'YYYY-MM-DD'),'')              AS "ExpenseDate",
  COALESCE(to_char(t.for_month,'YYYY-MM'),'')            AS "ForMonth",
  COALESCE(t.expense_for,'')                             AS "ExpenseFor",
  COALESCE(v.vehicle_no,'')                              AS "VehicleNumber",
  COALESCE(d.name,'')                                    AS "DriverName",
  COALESCE(t.category,'')                                AS "Category",
  COALESCE(t.sub_category,'')                            AS "SubCategory",
  COALESCE(t.description,'')                             AS "Description",
  COALESCE(t.amount::text,'')                            AS "Amount",
  COALESCE(t.payment_mode,'')                            AS "PaymentMode",
  COALESCE(t.paid_by,'')                                 AS "PaidBy",
  COALESCE(to_char(t.created_at,'YYYY-MM-DD HH24:MI:SS'),'') AS "CreatedDate",
  COALESCE(to_char(t.updated_at,'YYYY-MM-DD HH24:MI:SS'),'') AS "UpdatedDate"
FROM transactions t
LEFT JOIN vehicles v ON v.vehicle_id = t.vehicle_id
LEFT JOIN drivers  d ON d.driver_id  = t.driver_id
WHERE t.kind = 'expense';
