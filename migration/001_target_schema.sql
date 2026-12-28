-- ============================================================================
-- Vigneshwara Fleet Management  -  TARGET SCHEMA (compressed architecture)
-- 26 flat, name-joined tables  ->  22 ID-joined tables with real foreign keys.
--
-- Source of truth: vig-app-compressed-db-architecture.pdf.
-- Apply on a NEON BRANCH (a copy), never directly on production, because the
-- deployed app still queries the old schema. Data migration + app rewrite follow.
--
-- Conventions:
--   * Primary keys are UUID (gen_random_uuid()).  "longer IDs", collision-free.
--   * Money is NUMERIC(12,2).  Dates are DATE.  A month is stored as its 1st day.
--   * Every table has created_at / updated_at TIMESTAMPTZ.
--   * Logical polymorphic links (documents.entity_id, transactions.reference_id,
--     audit_logs.entity_id) are UUID with no FK, by design.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- for gen_random_uuid()

-- ===================== CORE (4) =====================

CREATE TABLE parties (
  party_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind            text NOT NULL CHECK (kind IN ('vendor','owner')),
  name            text NOT NULL,
  contact_person  text,
  mobile          text,
  email           text,
  address         text,
  gst_no          text,
  payment_terms   text,
  bank_name       text,
  account_no      text,
  ifsc            text,
  status          text DEFAULT 'active',
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, name)
);

CREATE TABLE vehicles (
  vehicle_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_no         text NOT NULL UNIQUE,
  type               text,
  status             text DEFAULT 'active',
  ownership          text NOT NULL DEFAULT 'own' CHECK (ownership IN ('own','outside')),
  owner_id           uuid REFERENCES parties(party_id),            -- for outside vehicles
  default_vendor_id  uuid REFERENCES parties(party_id),
  allowed_mileage    numeric,
  diesel_rate        numeric(12,2),
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE drivers (
  driver_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  employee_type    text,
  name             text NOT NULL,
  email            text,
  mobile           text,
  emergency_contact text,
  address          text,
  aadhaar_no       text,                 -- restrict access (sensitive)
  bank_name        text,
  account_no       text,
  ifsc             text,
  salary           numeric(12,2),
  joining_date     date,
  exit_date        date,
  status           text DEFAULT 'active',
  portal_pin       text,                 -- app PIN fallback; NOT a secret (admin views it; usually = last 4 of vehicle no)
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
  user_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  email       text NOT NULL UNIQUE,
  name        text,
  role        text,
  status      text DEFAULT 'active',
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- ===================== OPERATIONS (7) =====================

CREATE TABLE vehicle_assignments (
  assignment_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id     uuid NOT NULL REFERENCES vehicles(vehicle_id),
  driver_id      uuid NOT NULL REFERENCES drivers(driver_id),
  start_date     date,
  end_date       date,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);
-- A vehicle / a driver can each have only ONE open (end_date IS NULL) assignment.
CREATE UNIQUE INDEX uq_assign_open_vehicle ON vehicle_assignments (vehicle_id) WHERE end_date IS NULL;
CREATE UNIQUE INDEX uq_assign_open_driver  ON vehicle_assignments (driver_id)  WHERE end_date IS NULL;

CREATE TABLE vehicle_salaries (
  salary_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id       uuid NOT NULL REFERENCES vehicles(vehicle_id),
  effective_month  date NOT NULL,          -- first day of month
  monthly_salary   numeric(12,2),
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now(),
  UNIQUE (vehicle_id, effective_month)
);

CREATE TABLE mileage_reports (
  mileage_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id   uuid NOT NULL REFERENCES vehicles(vehicle_id),
  month        date NOT NULL,              -- first day of month
  approved_km  numeric,
  litres       numeric(12,2),
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (vehicle_id, month)
);

CREATE TABLE attendance (
  attendance_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  driver_id      uuid NOT NULL REFERENCES drivers(driver_id),
  date           date NOT NULL,
  status         text,                     -- Present | Absent | Half Day
  marked_by      uuid REFERENCES users(user_id),
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  UNIQUE (driver_id, date)
);

CREATE TABLE fuel_entries (
  fuel_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id      uuid REFERENCES vehicles(vehicle_id),
  driver_id       uuid REFERENCES drivers(driver_id),
  date            date,
  fuel_type       text DEFAULT 'Diesel',
  litres          numeric(12,2),
  amount          numeric(12,2),
  odometer        numeric,
  station         text,
  payment_mode    text DEFAULT 'Cash',
  payment_status  text DEFAULT 'Paid',
  paid_date       date,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE delivery_challans (
  challan_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id      uuid REFERENCES vehicles(vehicle_id),
  driver_id       uuid REFERENCES drivers(driver_id),
  date            date,
  dc_no           text,
  plant           text,
  site            text,
  area            text,
  qty             numeric(12,2),
  out_km          numeric,
  in_km           numeric,
  out_time        text,
  in_time         text,
  receipt_doc_id  uuid,                                      -- FK to documents added after documents table exists
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE trip_income (
  income_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id      uuid REFERENCES vehicles(vehicle_id),
  driver_id       uuid REFERENCES drivers(driver_id),
  party_id        uuid REFERENCES parties(party_id),
  date            date,
  trip_from       text,
  trip_to         text,
  material        text,
  qty             numeric(12,2),
  unit            text,
  rate            numeric(12,2),
  amount          numeric(12,2),
  invoice_no      text,
  payment_status  text,
  payment_date    date,
  description     text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);

-- ===================== FINANCE (6) =====================

CREATE TABLE transactions (
  txn_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind          text NOT NULL CHECK (kind IN ('expense','purse','incentive','outside')),
  direction     text NOT NULL CHECK (direction IN ('in','out')),
  date          date,
  for_month     date,                      -- first day of month
  category      text,
  sub_category  text,
  expense_for   text,
  amount        numeric(12,2),
  vehicle_id    uuid REFERENCES vehicles(vehicle_id),
  driver_id     uuid REFERENCES drivers(driver_id),
  holder        text,                      -- purse holder (TSR / MSR ...)
  payment_mode  text,
  paid_by       text,
  reference_id  uuid,                      -- polymorphic, no FK
  description   text,
  entered_by    uuid REFERENCES users(user_id),
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE invoices (
  invoice_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  invoice_no     text NOT NULL UNIQUE,
  party_id       uuid REFERENCES parties(party_id),
  bill_type      text,
  invoice_date   date,
  working_month  date,
  payment_month  date,
  description    text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE invoice_lines (
  line_id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  invoice_id      uuid NOT NULL REFERENCES invoices(invoice_id) ON DELETE CASCADE,
  vehicle_id      uuid REFERENCES vehicles(vehicle_id),
  vehicle_label   text,                                      -- free-text vehicle when not a real vehicle row (e.g. "Multiple")
  fixed_amt       numeric(12,2) DEFAULT 0,
  variable_amt    numeric(12,2) DEFAULT 0,
  traffic_challan numeric(12,2) DEFAULT 0,
  tolls           numeric(12,2) DEFAULT 0,
  sgst            numeric(12,2) DEFAULT 0,
  cgst            numeric(12,2) DEFAULT 0,
  tds             numeric(12,2) DEFAULT 0,
  total           numeric(12,2) DEFAULT 0,
  description     text,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE receipts (
  receipt_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  line_id        uuid NOT NULL REFERENCES invoice_lines(line_id) ON DELETE CASCADE,
  date           date,
  payment_month  date,
  amount         numeric(12,2),
  payment_mode   text,
  reference_no   text,
  description    text,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE gst_purchases (
  purchase_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  invoice_no   text,
  date         date,
  company      text,
  amount       numeric(12,2),
  sgst         numeric(12,2),
  cgst         numeric(12,2),
  total        numeric(12,2),
  credit_to    text,
  description  text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE loans (
  loan_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  vehicle_id    uuid REFERENCES vehicles(vehicle_id),   -- nullable: non-vehicle loans
  name          text,
  category      text,
  lender        text,
  account_no    text,
  total_amt     numeric(12,2),
  down_payment  numeric(12,2),
  emi_amt       numeric(12,2),
  emi_day       int,
  start_date    date,
  end_date      date,
  installments  int,
  paid_installments int,                                  -- historical count carried from OtherEMIs
  status        text DEFAULT 'active',
  description   text,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now()
);

-- ===================== SYSTEM (5) =====================

CREATE TABLE documents (
  document_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  entity_type  text,                   -- 'vehicle' | 'driver' | 'challan' | ...
  entity_id    uuid,                   -- polymorphic, no FK
  doc_type     text,                   -- RC | Insurance | Permit | PUC | License | Receipt ...
  doc_no       text,
  issuer       text,
  valid_from   date,
  expires_on   date,
  file_name    text,
  file_url     text,                   -- Drive / object storage
  created_at   timestamptz NOT NULL DEFAULT now(),
  updated_at   timestamptz NOT NULL DEFAULT now()
);
-- (delivery_challans.receipt_doc_id references this; add the FK after both exist)
ALTER TABLE delivery_challans
  ADD CONSTRAINT fk_challan_receipt_doc FOREIGN KEY (receipt_doc_id) REFERENCES documents(document_id);

-- Uploaded file attachments. Kept as a real table with the SAME shape the app
-- already uses (it reads/writes document_files directly), so those paths work
-- unchanged. This is an attachment store, not a relational table to normalize;
-- entity_id stays TEXT (a vehicle/driver UUID, or an invoice/purchase number,
-- exactly as the app keys it).
CREATE TABLE document_files (
  doc_id         text PRIMARY KEY,
  entity_type    text,
  entity_id      text,
  doc_type       text,
  file_name      text,
  mime_type      text,
  file_data      bytea,
  uploaded_by    text,
  uploaded_date  text,
  description    text
);
CREATE INDEX ix_docfiles_entity ON document_files (entity_type, entity_id);

-- Delivery-challan receipt photos, keyed by the challan id (written before the
-- challan row exists, read by challan id) - matches how the app uses it.
CREATE TABLE challan_receipts (
  challan_id   uuid PRIMARY KEY,
  mime         text,
  data         text,                 -- base64-encoded image, as the app stores it
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit_logs (
  log_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id    uuid REFERENCES users(user_id),
  action     text,
  module     text,
  entity_id  text,                     -- polymorphic (uuid / invoice no / doc id), kept as text
  details    text,
  at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE settings (
  key         text PRIMARY KEY,
  value       text,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE standup_notes (
  standup_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  date             date NOT NULL UNIQUE,
  credited_today   numeric(12,2),
  credited_month   numeric(12,2),
  outstanding      numeric(12,2),
  wins             text,
  blockers         text,
  followups        text,
  notes            text,
  agent_brief      text,
  created_by       uuid REFERENCES users(user_id),
  created_at       timestamptz NOT NULL DEFAULT now(),
  updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE standup_tasks (
  task_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  standup_id    uuid REFERENCES standup_notes(standup_id),
  task          text,
  category      text,
  owner         text,
  status        text,                  -- open | done | slipped
  outcome       text,
  next_step     text,
  steps         text,
  step_no       int,
  reviewed_date date,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now()
);

-- ===================== HELPFUL INDEXES =====================
CREATE INDEX ix_fuel_vehicle_date      ON fuel_entries (vehicle_id, date);
CREATE INDEX ix_txn_kind_date          ON transactions (kind, date);
CREATE INDEX ix_txn_vehicle            ON transactions (vehicle_id);
CREATE INDEX ix_lines_invoice          ON invoice_lines (invoice_id);
CREATE INDEX ix_receipts_line          ON receipts (line_id);
CREATE INDEX ix_challan_vehicle_date   ON delivery_challans (vehicle_id, date);
CREATE INDEX ix_attendance_driver_date ON attendance (driver_id, date);
CREATE INDEX ix_documents_entity       ON documents (entity_type, entity_id);

-- ===================== COMPUTED-VALUE VIEWS =====================
-- Paid / balance come from receipts, not stored columns.

CREATE VIEW v_invoice_line_balance AS
SELECT l.line_id, l.invoice_id, l.total,
       COALESCE((SELECT sum(r.amount) FROM receipts r WHERE r.line_id = l.line_id), 0) AS paid,
       l.total - COALESCE((SELECT sum(r.amount) FROM receipts r WHERE r.line_id = l.line_id), 0) AS balance
FROM invoice_lines l;

CREATE VIEW v_invoice_balance AS
SELECT i.invoice_id, i.invoice_no,
       COALESCE(sum(l.total), 0) AS total,
       COALESCE(sum(b.paid), 0)  AS paid,
       COALESCE(sum(l.total), 0) - COALESCE(sum(b.paid), 0) AS balance
FROM invoices i
LEFT JOIN invoice_lines l ON l.invoice_id = i.invoice_id
LEFT JOIN v_invoice_line_balance b ON b.line_id = l.line_id
GROUP BY i.invoice_id, i.invoice_no;

CREATE VIEW v_challan_km AS
SELECT challan_id, vehicle_id, date,
       CASE WHEN in_km IS NOT NULL AND out_km IS NOT NULL THEN in_km - out_km END AS total_km
FROM delivery_challans;

-- Loan installments paid: counts EMI-type payments recorded in transactions.
-- NOTE: only accurate once each EMI payment is recorded in transactions
-- (kind='expense', category='EMI', reference_id = loans.loan_id).
CREATE VIEW v_loan_progress AS
SELECT ln.loan_id, ln.name, ln.installments,
       (SELECT count(*) FROM transactions t
         WHERE t.reference_id = ln.loan_id AND t.category = 'EMI') AS installments_paid
FROM loans ln;
