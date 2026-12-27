-- ============================================================================
-- COMPATIBILITY VIEWS  -  old table names/columns, served from the NEW schema.
--
-- These let the existing READ paths (get_all_records + a few direct SELECTs such
-- as document_files) keep working unchanged after cutover: each view has the OLD
-- name and columns, but its data comes from the new ID-joined tables with joins
-- resolving IDs back to names.
--
-- Everything is cast to TEXT (dates 'YYYY-MM-DD', months 'YYYY-MM', timestamps
-- 'YYYY-MM-DD HH24:MI:SS', numerics plain text) to mimic the old all-TEXT tables.
-- Casting numerics to text also avoids the "Decimal(0) is falsy -> ''" trap in
-- get_all_records (which does `row.get(h) or ''`).
--
-- A view takes the old table's NAME, so this is applied at CUTOVER after the old
-- CamelCase tables are renamed away. In dev we apply it in a throwaway schema
-- that holds only the new tables.
-- ============================================================================

-- ============================ CORE ============================

CREATE VIEW "Vendors" AS
SELECT party_id::text AS "VendorID", name AS "VendorName", contact_person AS "ContactPerson",
       mobile AS "MobileNumber", email AS "Email", address AS "Address", gst_no AS "GSTNumber",
       payment_terms AS "PaymentTerms", status AS "Status",
       to_char(created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM parties WHERE kind='vendor';

CREATE VIEW "Users" AS
SELECT user_id::text AS "UserID", email AS "Email", name AS "Name", role AS "Role", status AS "Status",
       to_char(created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM users;

CREATE VIEW "Settings" AS
SELECT key AS "Key", value AS "Value", to_char(updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM settings;

CREATE VIEW "Vehicles" AS
SELECT
  v.vehicle_id::text                                       AS "VehicleID",
  v.vehicle_no                                             AS "VehicleNumber",
  v.type                                                   AS "VehicleType",
  (SELECT d.name FROM vehicle_assignments a JOIN drivers d ON d.driver_id=a.driver_id
     WHERE a.vehicle_id=v.vehicle_id AND a.end_date IS NULL
     ORDER BY a.start_date DESC NULLS LAST LIMIT 1)        AS "DefaultDriver",
  pv.name                                                  AS "DefaultVendor",
  v.status                                                 AS "VehicleStatus",
  (SELECT s.monthly_salary::text FROM vehicle_salaries s WHERE s.vehicle_id=v.vehicle_id
     ORDER BY s.effective_month DESC LIMIT 1)              AS "MonthlySalary",
  v.allowed_mileage::text                                  AS "AllowedMileage",
  v.diesel_rate::text                                      AS "DieselRate",
  (SELECT dc.doc_no FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='RC' LIMIT 1)        AS "RCNumber",
  (SELECT to_char(dc.expires_on,'YYYY-MM-DD') FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='RC' LIMIT 1) AS "RCExpiry",
  (SELECT dc.doc_no FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='Insurance' LIMIT 1)  AS "InsurancePolicyNumber",
  (SELECT dc.issuer FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='Insurance' LIMIT 1) AS "InsuranceCompany",
  (SELECT to_char(dc.valid_from,'YYYY-MM-DD') FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='Insurance' LIMIT 1) AS "InsuranceStartDate",
  (SELECT to_char(dc.expires_on,'YYYY-MM-DD') FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='Insurance' LIMIT 1) AS "InsuranceExpiryDate",
  (SELECT dc.doc_no FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='Permit' LIMIT 1)     AS "PermitNumber",
  (SELECT to_char(dc.expires_on,'YYYY-MM-DD') FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='Permit' LIMIT 1) AS "PermitExpiryDate",
  (SELECT to_char(dc.expires_on,'YYYY-MM-DD') FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='Fitness' LIMIT 1) AS "FitnessExpiryDate",
  (SELECT to_char(dc.expires_on,'YYYY-MM-DD') FROM documents dc WHERE dc.entity_type='vehicle' AND dc.entity_id=v.vehicle_id AND dc.doc_type='PUC' LIMIT 1)     AS "PUCExpiryDate",
  CASE WHEN ln.loan_id IS NOT NULL THEN 'Yes' ELSE 'No' END AS "LoanAvailable",
  ln.lender                                                AS "BankName",
  ln.account_no                                            AS "LoanAccountNumber",
  ln.emi_amt::text                                         AS "EMIAmount",
  ln.emi_day::text                                         AS "EMIDate",
  to_char(ln.start_date,'YYYY-MM-DD')                      AS "LoanStartDate",
  to_char(ln.end_date,'YYYY-MM-DD')                        AS "LoanEndDate",
  to_char(v.created_at,'YYYY-MM-DD HH24:MI:SS')            AS "CreatedDate",
  to_char(v.updated_at,'YYYY-MM-DD HH24:MI:SS')            AS "UpdatedDate"
FROM vehicles v
LEFT JOIN parties pv ON pv.party_id=v.default_vendor_id
LEFT JOIN LATERAL (SELECT * FROM loans l WHERE l.vehicle_id=v.vehicle_id AND l.category='vehicle loan' ORDER BY l.created_at LIMIT 1) ln ON true
WHERE v.ownership='own';

CREATE VIEW "OutsideVehicles" AS
SELECT v.vehicle_id::text AS "OVID", v.vehicle_no AS "VehicleNumber", p.name AS "OwnerName",
       p.mobile AS "MobileNumber", p.bank_name AS "BankName", p.account_no AS "AccountNumber",
       p.ifsc AS "IFSCCode", v.status AS "Status",
       to_char(v.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(v.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM vehicles v LEFT JOIN parties p ON p.party_id=v.owner_id WHERE v.ownership='outside';

CREATE VIEW "Drivers" AS
SELECT
  d.driver_id::text AS "DriverID", d.employee_type AS "EmployeeType", d.name AS "DriverName",
  d.email AS "Email", d.mobile AS "MobileNumber", d.emergency_contact AS "EmergencyContact",
  d.address AS "Address", d.aadhaar_no AS "AadhaarNumber",
  (SELECT dc.doc_no FROM documents dc WHERE dc.entity_type='driver' AND dc.entity_id=d.driver_id AND dc.doc_type='License' LIMIT 1) AS "DrivingLicenseNumber",
  (SELECT to_char(dc.expires_on,'YYYY-MM-DD') FROM documents dc WHERE dc.entity_type='driver' AND dc.entity_id=d.driver_id AND dc.doc_type='License' LIMIT 1) AS "LicenseExpiryDate",
  d.bank_name AS "BankName", d.account_no AS "AccountNumber", d.ifsc AS "IFSCCode",
  d.salary::text AS "Salary", to_char(d.joining_date,'YYYY-MM-DD') AS "JoiningDate",
  d.status AS "Status", to_char(d.exit_date,'YYYY-MM-DD') AS "ExitDate",
  (SELECT vv.vehicle_no FROM vehicle_assignments a JOIN vehicles vv ON vv.vehicle_id=a.vehicle_id
     WHERE a.driver_id=d.driver_id AND a.end_date IS NULL ORDER BY a.start_date DESC NULLS LAST LIMIT 1) AS "AssignedVehicle",
  d.portal_pin AS "PortalPIN",   -- not a secret (usually last 4 of vehicle no; admin views it)
  to_char(d.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
  to_char(d.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM drivers d;

-- ============================ OPERATIONS ============================

CREATE VIEW "VehicleAssignments" AS
SELECT a.assignment_id::text AS "AssignmentID", a.vehicle_id::text AS "VehicleID", v.vehicle_no AS "VehicleNumber",
       a.driver_id::text AS "DriverID", d.name AS "DriverName",
       to_char(a.start_date,'YYYY-MM-DD') AS "StartDate", to_char(a.end_date,'YYYY-MM-DD') AS "EndDate",
       to_char(a.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(a.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM vehicle_assignments a LEFT JOIN vehicles v ON v.vehicle_id=a.vehicle_id LEFT JOIN drivers d ON d.driver_id=a.driver_id;

CREATE VIEW "VehicleSalaries" AS
SELECT s.salary_id::text AS "SalaryID", s.vehicle_id::text AS "VehicleID", v.vehicle_no AS "VehicleNumber",
       to_char(s.effective_month,'YYYY-MM') AS "EffectiveMonth", s.monthly_salary::text AS "MonthlySalary",
       ''::text AS "UpdatedBy", to_char(s.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM vehicle_salaries s LEFT JOIN vehicles v ON v.vehicle_id=s.vehicle_id;

CREATE VIEW "MileageReports" AS
SELECT m.mileage_id::text AS "MileageID", to_char(m.month,'YYYY-MM') AS "Month", v.vehicle_no AS "VehicleNumber",
       m.approved_km::text AS "ApprovedKm", m.litres::text AS "Litres",
       ''::text AS "UpdatedBy", to_char(m.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM mileage_reports m LEFT JOIN vehicles v ON v.vehicle_id=m.vehicle_id;

CREATE VIEW "Attendance" AS
SELECT a.attendance_id::text AS "AttendanceID", to_char(a.date,'YYYY-MM-DD') AS "Date",
       a.driver_id::text AS "DriverID", d.name AS "DriverName", a.status AS "Status",
       u.email AS "MarkedBy", to_char(a.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM attendance a LEFT JOIN drivers d ON d.driver_id=a.driver_id LEFT JOIN users u ON u.user_id=a.marked_by;

CREATE VIEW "FuelEntries" AS
SELECT
  f.fuel_id::text AS "FuelID", to_char(f.date,'YYYY-MM-DD') AS "EntryDate",
  v.vehicle_no AS "VehicleNumber", d.name AS "DriverName", f.fuel_type AS "FuelType",
  f.litres::text AS "Litres", f.amount::text AS "Amount", f.odometer::text AS "Kilometre",
  f.station AS "FuelStation", f.payment_mode AS "PaymentMode", f.payment_status AS "PaymentStatus",
  to_char(f.paid_date,'YYYY-MM-DD') AS "PaidDate", to_char(f.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM fuel_entries f LEFT JOIN vehicles v ON v.vehicle_id=f.vehicle_id LEFT JOIN drivers d ON d.driver_id=f.driver_id;

CREATE VIEW "DeliveryChallans" AS
SELECT c.challan_id::text AS "ChallanID", to_char(c.date,'YYYY-MM-DD') AS "EntryDate",
       v.vehicle_no AS "VehicleNumber", d.name AS "DriverName", c.plant AS "PlantName",
       c.site AS "SiteName", c.area AS "Area", c.qty::text AS "Qty", c.dc_no AS "DcNo",
       c.out_km::text AS "OutKM", c.in_km::text AS "InKM",
       (c.in_km - c.out_km)::text AS "TotalKM", c.out_time AS "OutTime", c.in_time AS "InTime",
       c.receipt_doc_id::text AS "ReceiptFileID",
       to_char(c.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(c.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM delivery_challans c LEFT JOIN vehicles v ON v.vehicle_id=c.vehicle_id LEFT JOIN drivers d ON d.driver_id=c.driver_id;

-- Challan receipt photo blobs (old: ChallanID, Mime, Data, CreatedDate), from the
-- challan's receipt document + its blob.
CREATE VIEW "ChallanReceipts" AS
SELECT c.challan_id::text AS "ChallanID", b.mime_type AS "Mime", b.file_data AS "Data",
       to_char(b.uploaded_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM delivery_challans c JOIN document_blobs b ON b.document_id=c.receipt_doc_id;

CREATE VIEW "Income" AS
SELECT ti.income_id::text AS "IncomeID", to_char(ti.date,'YYYY-MM-DD') AS "IncomeDate",
       v.vehicle_no AS "VehicleNumber", d.name AS "DriverName", p.name AS "VendorName",
       ti.trip_from AS "TripFrom", ti.trip_to AS "TripTo", ti.material AS "Material",
       ti.qty::text AS "Quantity", ti.unit AS "Unit", ti.rate::text AS "Rate", ti.amount::text AS "Amount",
       ti.invoice_no AS "InvoiceNumber", ti.payment_status AS "PaymentStatus",
       to_char(ti.payment_date,'YYYY-MM-DD') AS "PaymentDate", ti.description AS "Description",
       to_char(ti.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM trip_income ti LEFT JOIN vehicles v ON v.vehicle_id=ti.vehicle_id
LEFT JOIN drivers d ON d.driver_id=ti.driver_id LEFT JOIN parties p ON p.party_id=ti.party_id;

-- ============================ FINANCE (transaction slices) ============================

CREATE VIEW "Expenses" AS
SELECT t.txn_id::text AS "ExpenseID", to_char(t.date,'YYYY-MM-DD') AS "ExpenseDate",
       to_char(t.for_month,'YYYY-MM') AS "ForMonth", t.expense_for AS "ExpenseFor",
       v.vehicle_no AS "VehicleNumber", d.name AS "DriverName", t.category AS "Category",
       t.sub_category AS "SubCategory", t.description AS "Description", t.amount::text AS "Amount",
       t.payment_mode AS "PaymentMode", t.paid_by AS "PaidBy",
       to_char(t.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(t.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM transactions t LEFT JOIN vehicles v ON v.vehicle_id=t.vehicle_id LEFT JOIN drivers d ON d.driver_id=t.driver_id
WHERE t.kind='expense';

CREATE VIEW "Purse" AS
SELECT t.txn_id::text AS "PurseID", to_char(t.date,'YYYY-MM-DD') AS "Date", t.holder AS "Holder",
       CASE t.direction WHEN 'in' THEN 'Credit' ELSE 'Debit' END AS "Type", t.amount::text AS "Amount",
       t.description AS "Description", v.vehicle_no AS "VehicleNumber", t.category AS "Category",
       t.reference_id::text AS "ReferenceID", to_char(t.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM transactions t LEFT JOIN vehicles v ON v.vehicle_id=t.vehicle_id WHERE t.kind='purse';

CREATE VIEW "OutsideTransactions" AS
SELECT t.txn_id::text AS "TransID", to_char(t.date,'YYYY-MM-DD') AS "Date", to_char(t.for_month,'YYYY-MM') AS "ForMonth",
       v.vehicle_no AS "VehicleNumber", po.name AS "OwnerName",
       CASE t.direction WHEN 'in' THEN 'Credit' ELSE 'Debit' END AS "Type", t.category AS "Category",
       t.description AS "Description", t.amount::text AS "Amount", t.payment_mode AS "PaymentMode",
       to_char(t.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM transactions t LEFT JOIN vehicles v ON v.vehicle_id=t.vehicle_id
LEFT JOIN parties po ON po.party_id=v.owner_id WHERE t.kind='outside';

CREATE VIEW "Incentives" AS
SELECT t.txn_id::text AS "IncentiveID", t.driver_id::text AS "DriverID", d.name AS "DriverName",
       to_char(t.for_month,'YYYY-MM') AS "ForMonth", t.amount::text AS "Amount", t.description AS "Description",
       ''::text AS "EnteredBy", to_char(t.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(t.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM transactions t LEFT JOIN drivers d ON d.driver_id=t.driver_id WHERE t.kind='incentive';

CREATE VIEW "GSTpurchases" AS
SELECT purchase_id::text AS "PurchaseID", to_char(date,'YYYY-MM-DD') AS "InvoiceDate", invoice_no AS "InvoiceNumber",
       company AS "CompanyName", amount::text AS "Amount", sgst::text AS "SGST", cgst::text AS "CGST",
       total::text AS "TotalAmount", description AS "Description", credit_to AS "CreditTo",
       to_char(created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM gst_purchases;

CREATE VIEW "Billing" AS
SELECT l.line_id::text AS "BillID", i.invoice_no AS "InvoiceNumber", i.bill_type AS "BillType",
       to_char(i.invoice_date,'YYYY-MM-DD') AS "InvoiceDate", to_char(i.payment_month,'YYYY-MM') AS "PaymentMonth",
       to_char(i.working_month,'YYYY-MM') AS "WorkingMonth", v.vehicle_no AS "VehicleNumber", p.name AS "VendorName",
       l.fixed_amt::text AS "FixedAmount", l.variable_amt::text AS "VariableAmount",
       l.traffic_challan::text AS "TrafficChallan", l.tolls::text AS "Tollgates",
       (COALESCE(l.fixed_amt,0)+COALESCE(l.variable_amt,0)+COALESCE(l.traffic_challan,0)+COALESCE(l.tolls,0))::text AS "SubTotal",
       l.sgst::text AS "SGST", l.cgst::text AS "CGST", l.tds::text AS "TDS", l.total::text AS "TotalAmount",
       CASE WHEN b.balance <= 0 THEN 'Paid' WHEN b.paid > 0 THEN 'Partial' ELSE 'Pending' END AS "PaymentStatus",
       b.paid::text AS "PaidAmount", b.balance::text AS "BalanceAmount",
       l.description AS "Description", i.description AS "InvoiceDescription",
       to_char(l.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(l.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM invoice_lines l JOIN invoices i ON i.invoice_id=l.invoice_id
LEFT JOIN vehicles v ON v.vehicle_id=l.vehicle_id LEFT JOIN parties p ON p.party_id=i.party_id
LEFT JOIN v_invoice_line_balance b ON b.line_id=l.line_id;

CREATE VIEW "Receivables" AS
SELECT r.receipt_id::text AS "ReceivableID", to_char(r.date,'YYYY-MM-DD') AS "ReceiveDate",
       to_char(r.payment_month,'YYYY-MM') AS "PaymentMonth", r.line_id::text AS "BillID", p.name AS "VendorName",
       r.amount::text AS "Amount", r.payment_mode AS "PaymentMode", r.reference_no AS "ReferenceNumber",
       r.description AS "Description", to_char(r.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate"
FROM receipts r JOIN invoice_lines l ON l.line_id=r.line_id JOIN invoices i ON i.invoice_id=l.invoice_id
LEFT JOIN parties p ON p.party_id=i.party_id;

CREATE VIEW "OtherEMIs" AS
SELECT ln.loan_id::text AS "EMIID", ln.name AS "EMIName", ln.category AS "Category", ln.description AS "Description",
       v.vehicle_no AS "VehicleNumber", ln.lender AS "LenderName", ln.total_amt::text AS "TotalAmount",
       ln.down_payment::text AS "DownPayment", ln.emi_amt::text AS "EMIAmount", ln.emi_day::text AS "EMIDate",
       to_char(ln.start_date,'YYYY-MM-DD') AS "StartDate", to_char(ln.end_date,'YYYY-MM-DD') AS "EndDate",
       ln.installments::text AS "TotalInstallments", ln.paid_installments::text AS "PaidInstallments",
       ln.status AS "Status", to_char(ln.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(ln.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM loans ln LEFT JOIN vehicles v ON v.vehicle_id=ln.vehicle_id
WHERE ln.category IS DISTINCT FROM 'vehicle loan';

-- ============================ SYSTEM ============================

CREATE VIEW "AuditLogs" AS
SELECT a.log_id::text AS "LogID", a.action AS "Action", a.module AS "Module", a.entity_id::text AS "EntityID",
       a.details AS "Details", u.email AS "UserEmail", to_char(a.at,'YYYY-MM-DD HH24:MI:SS') AS "Timestamp"
FROM audit_logs a LEFT JOIN users u ON u.user_id=a.user_id;

-- old "Documents" sheet (largely vestigial; app uses document_files). Served from
-- the documents metadata in the old shape.
CREATE VIEW "Documents" AS
SELECT document_id::text AS "DocumentID", entity_type AS "EntityType", entity_id::text AS "EntityID",
       doc_type AS "DocumentType", file_name AS "FileName", file_url AS "DriveURL",
       to_char(created_at,'YYYY-MM-DD HH24:MI:SS') AS "UploadedDate"
FROM documents;

-- document_files: the app's real attachment store, read directly (not via SHEET_HEADERS).
-- Only file-backed documents (those with a blob) are document_files. entity_type is
-- mapped back to the old capitalised values so `WHERE entity_type='Vehicle'` still matches.
CREATE VIEW document_files AS
SELECT d.document_id::text AS doc_id,
       CASE d.entity_type WHEN 'vehicle' THEN 'Vehicle' WHEN 'driver' THEN 'Driver'
            WHEN 'gst_purchase' THEN 'GSTPurchase' WHEN 'invoice' THEN 'GSTSale'
            WHEN 'challan' THEN 'Challan' ELSE initcap(COALESCE(d.entity_type,'')) END AS entity_type,
       d.entity_id::text AS entity_id, d.doc_type AS doc_type,
       COALESCE(b.file_name, d.file_name) AS file_name, b.mime_type AS mime_type, b.file_data AS file_data,
       u.email AS uploaded_by, to_char(b.uploaded_at,'YYYY-MM-DD HH24:MI:SS') AS uploaded_date,
       NULL::text AS description
FROM documents d JOIN document_blobs b ON b.document_id=d.document_id
LEFT JOIN users u ON u.user_id=b.uploaded_by
WHERE d.entity_type IS DISTINCT FROM 'challan';   -- challan photos belong to ChallanReceipts

CREATE VIEW "StandupNotes" AS
SELECT standup_id::text AS "StandupID", to_char(date,'YYYY-MM-DD') AS "Date",
       credited_today::text AS "CreditedToday", credited_month::text AS "CreditedMonth",
       outstanding::text AS "OutstandingTotal", wins AS "Wins", blockers AS "Blockers",
       followups AS "FollowUps", notes AS "Notes", agent_brief AS "AgentBrief",
       (SELECT email FROM users u WHERE u.user_id=standup_notes.created_by) AS "CreatedBy",
       to_char(created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM standup_notes;

CREATE VIEW "StandupTasks" AS
SELECT t.task_id::text AS "TaskID", to_char(n.date,'YYYY-MM-DD') AS "Date", t.task AS "Task",
       t.category AS "Category", t.owner AS "Owner", t.status AS "Status", t.outcome AS "Outcome",
       t.next_step AS "NextStep", t.steps AS "Steps", t.step_no::text AS "StepNo",
       to_char(t.reviewed_date,'YYYY-MM-DD') AS "ReviewedDate",
       to_char(t.created_at,'YYYY-MM-DD HH24:MI:SS') AS "CreatedDate",
       to_char(t.updated_at,'YYYY-MM-DD HH24:MI:SS') AS "UpdatedDate"
FROM standup_tasks t LEFT JOIN standup_notes n ON n.standup_id=t.standup_id;
