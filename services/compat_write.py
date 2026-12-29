"""Write-dispatch layer for the ID-joined schema.

The app writes through old-shaped positional rows (append_row/update_row/
delete_row keyed on SHEET_HEADERS). After cutover the old tables are views, which
can't be written to directly. This module translates each old-shaped write into
the correct INSERT/UPDATE/DELETE on the new normalized tables, resolving names
(VehicleNumber, DriverName, VendorName) to foreign-key IDs so integrity holds.

`vals` is a dict of {OldColumnName: value}. The app pre-generates the row's id
(a UUID now, see gen_id) and places it under the table's first header, so we use
it as the new primary key and the app's later references keep matching.

Fan-out / split tables (Vehicles, Drivers, OutsideVehicles, Billing, Receivables,
OtherEMIs, DeliveryChallans) write to more than one new table and have dedicated
writers here. document_files and challan_receipts are real tables the app reads
and writes directly (document_files unchanged; challan_receipts via the
delivery-challans route), so they need no dispatch writer.
"""
from services.db import execute, transaction
import decimal
import datetime
import uuid


# ---------------- coercion ----------------
def _s(v):
    v = ("" if v is None else str(v)).strip()
    return v or None

def _num(v):
    v = _s(v)
    if v is None:
        return None
    try:
        return decimal.Decimal(v.replace(",", "").replace("\u20b9", "").strip())
    except Exception:
        return None

def _int(v):
    v = _s(v)
    try:
        return int(v) if v is not None and v.lstrip("-").isdigit() else None
    except Exception:
        return None

def _date(v):
    v = _s(v)
    if v is None:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.datetime.strptime(v[:19] if "T" in v else v, fmt).date()
        except Exception:
            pass
    return None

def _month(v):
    v = _s(v)
    if v is None:
        return None
    try:
        if len(v) == 7 and v[4] == "-":
            return datetime.date(int(v[:4]), int(v[5:7]), 1)
    except Exception:
        pass
    d = _date(v)
    return d.replace(day=1) if d else None


# ---------------- id resolution ----------------
def _scalar(sql, params):
    r = execute(sql, params, fetch=True)
    if not r:
        return None
    row = r[0]
    return list(row.values())[0]

def vehicle_id(no):
    no = _s(no)
    return _scalar("SELECT vehicle_id FROM vehicles WHERE vehicle_no=%s", (no,)) if no else None

def driver_id(name):
    name = _s(name)
    return _scalar("SELECT driver_id FROM drivers WHERE name=%s", (name,)) if name else None

def vendor_id(name):
    name = _s(name)
    return _scalar("SELECT party_id FROM parties WHERE kind='vendor' AND name=%s", (name,)) if name else None

def user_id(email):
    email = _s(email)
    return _scalar("SELECT user_id FROM users WHERE lower(email)=lower(%s)", (email,)) if email else None


def _upsert_doc(entity_type, entity_id, doc_type, doc_no=None, issuer=None, valid_from=None, expires_on=None):
    """Create/update a documents row for an entity's typed doc (RC, Insurance, License...)."""
    if not entity_id:
        return
    existing = _scalar("SELECT document_id FROM documents WHERE entity_type=%s AND entity_id=%s AND doc_type=%s LIMIT 1",
                       (entity_type, entity_id, doc_type))
    if existing:
        execute("UPDATE documents SET doc_no=%s, issuer=%s, valid_from=%s, expires_on=%s, updated_at=now() WHERE document_id=%s",
                [doc_no, issuer, valid_from, expires_on, existing])
    else:
        execute("INSERT INTO documents (document_id,entity_type,entity_id,doc_type,doc_no,issuer,valid_from,expires_on) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                [str(uuid.uuid4()), entity_type, entity_id, doc_type, doc_no, issuer, valid_from, expires_on])


# ---------------- generic single-table writer ----------------
class Table:
    """Maps an old view to one new table. `cols` is a list of
    (old_col_or_None, new_col, coercer) tuples. The first tuple is the PK."""
    def __init__(self, table, pk_old, pk_new, cols, derived=None):
        self.table, self.pk_old, self.pk_new, self.cols = table, pk_old, pk_new, cols
        self.derived = derived or (lambda vals: {})

    def _row(self, vals):
        row = {self.pk_new: _s(vals.get(self.pk_old))}
        for old, new, fn in self.cols:
            row[new] = fn(vals.get(old)) if old else None
        row.update(self.derived(vals))
        return {k: v for k, v in row.items() if k is not None}

    def insert(self, vals):
        row = self._row(vals)
        cols = ", ".join(row)
        ph = ", ".join(["%s"] * len(row))
        execute(f'INSERT INTO {self.table} ({cols}) VALUES ({ph})', list(row.values()))

    def update(self, pk, vals):
        row = self._row(vals)
        row.pop(self.pk_new, None)
        row["updated_at"] = datetime.datetime.now()
        sets = ", ".join(f"{c}=%s" for c in row)
        execute(f'UPDATE {self.table} SET {sets} WHERE {self.pk_new}=%s', list(row.values()) + [pk])

    def delete(self, pk):
        execute(f'DELETE FROM {self.table} WHERE {self.pk_new}=%s', (pk,))


def _notimpl(*a, **k):
    raise NotImplementedError("writer not built yet for this table")


# ---------------- table writers ----------------
WRITERS = {}

WRITERS["Vendors"] = Table("parties", "VendorID", "party_id", [
    ("VendorName", "name", _s), ("ContactPerson", "contact_person", _s),
    ("MobileNumber", "mobile", _s), ("Email", "email", _s), ("Address", "address", _s),
    ("GSTNumber", "gst_no", _s), ("PaymentTerms", "payment_terms", _s), ("Status", "status", _s),
], derived=lambda v: {"kind": "vendor"})

WRITERS["Users"] = Table("users", "UserID", "user_id", [
    ("Email", "email", _s), ("Name", "name", _s), ("Role", "role", _s), ("Status", "status", _s),
])

WRITERS["Settings"] = Table("settings", "Key", "key", [("Value", "value", _s)])

WRITERS["FuelEntries"] = Table("fuel_entries", "FuelID", "fuel_id", [
    ("EntryDate", "date", _date), ("FuelType", "fuel_type", _s), ("Litres", "litres", _num),
    ("Amount", "amount", _num), ("Kilometre", "odometer", _num), ("FuelStation", "station", _s),
    ("PaymentMode", "payment_mode", _s), ("PaymentStatus", "payment_status", _s), ("PaidDate", "paid_date", _date),
], derived=lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber")), "driver_id": driver_id(v.get("DriverName"))})

WRITERS["Attendance"] = Table("attendance", "AttendanceID", "attendance_id", [
    ("Date", "date", _date), ("Status", "status", _s),
], derived=lambda v: {"driver_id": driver_id(v.get("DriverName")), "marked_by": user_id(v.get("MarkedBy"))})

WRITERS["VehicleSalaries"] = Table("vehicle_salaries", "SalaryID", "salary_id", [
    ("EffectiveMonth", "effective_month", _month), ("MonthlySalary", "monthly_salary", _num),
], derived=lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber"))})

WRITERS["MileageReports"] = Table("mileage_reports", "MileageID", "mileage_id", [
    ("Month", "month", _month), ("ApprovedKm", "approved_km", _num), ("Litres", "litres", _num),
], derived=lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber"))})

WRITERS["GSTpurchases"] = Table("gst_purchases", "PurchaseID", "purchase_id", [
    ("InvoiceDate", "date", _date), ("InvoiceNumber", "invoice_no", _s), ("CompanyName", "company", _s),
    ("Amount", "amount", _num), ("SGST", "sgst", _num), ("CGST", "cgst", _num),
    ("TotalAmount", "total", _num), ("Description", "description", _s), ("CreditTo", "credit_to", _s),
])

WRITERS["VehicleAssignments"] = Table("vehicle_assignments", "AssignmentID", "assignment_id", [
    ("StartDate", "start_date", _date), ("EndDate", "end_date", _date),
], derived=lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber")), "driver_id": driver_id(v.get("DriverName"))})

WRITERS["Income"] = Table("trip_income", "IncomeID", "income_id", [
    ("IncomeDate", "date", _date), ("TripFrom", "trip_from", _s), ("TripTo", "trip_to", _s),
    ("Material", "material", _s), ("Quantity", "qty", _num), ("Unit", "unit", _s), ("Rate", "rate", _num),
    ("Amount", "amount", _num), ("InvoiceNumber", "invoice_no", _s), ("PaymentStatus", "payment_status", _s),
    ("PaymentDate", "payment_date", _date), ("Description", "description", _s),
], derived=lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber")), "driver_id": driver_id(v.get("DriverName")),
                      "party_id": vendor_id(v.get("VendorName"))})

WRITERS["StandupNotes"] = Table("standup_notes", "StandupID", "standup_id", [
    ("Date", "date", _date), ("CreditedToday", "credited_today", _num), ("CreditedMonth", "credited_month", _num),
    ("OutstandingTotal", "outstanding", _num), ("Wins", "wins", _s), ("Blockers", "blockers", _s),
    ("FollowUps", "followups", _s), ("Notes", "notes", _s), ("AgentBrief", "agent_brief", _s),
], derived=lambda v: {"created_by": user_id(v.get("CreatedBy"))})

WRITERS["StandupTasks"] = Table("standup_tasks", "TaskID", "task_id", [
    ("Task", "task", _s), ("Category", "category", _s), ("Owner", "owner", _s), ("Status", "status", _s),
    ("Outcome", "outcome", _s), ("NextStep", "next_step", _s), ("Steps", "steps", _s),
    ("StepNo", "step_no", _int), ("ReviewedDate", "reviewed_date", _date),
])


# ---- transaction slices (merged into one table, distinguished by kind) ----
class TxnSlice(Table):
    def __init__(self, kind, pk_old, cols, direction):
        super().__init__("transactions", pk_old, "txn_id", cols)
        self.kind, self._dir = kind, direction

    def _row(self, vals):
        row = super()._row(vals)
        row["kind"] = self.kind
        row["direction"] = self._dir(vals)
        return row

_COMMON_VEH = lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber"))}

WRITERS["Expenses"] = TxnSlice("expense", "ExpenseID", [
    ("ExpenseDate", "date", _date), ("ForMonth", "for_month", _month), ("ExpenseFor", "expense_for", _s),
    ("Category", "category", _s), ("SubCategory", "sub_category", _s), ("Description", "description", _s),
    ("Amount", "amount", _num), ("PaymentMode", "payment_mode", _s), ("PaidBy", "paid_by", _s),
    ("UTR", "utr", _s), ("PaymentTime", "paid_time", _s),
], direction=lambda v: "out")
WRITERS["Expenses"].derived = lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber")), "driver_id": driver_id(v.get("DriverName"))}

WRITERS["Purse"] = TxnSlice("purse", "PurseID", [
    ("Date", "date", _date), ("Holder", "holder", _s), ("Amount", "amount", _num),
    ("Description", "description", _s), ("Category", "category", _s),
], direction=lambda v: "in" if (_s(v.get("Type")) or "").lower() == "credit" else "out")
WRITERS["Purse"].derived = _COMMON_VEH

WRITERS["Incentives"] = TxnSlice("incentive", "IncentiveID", [
    ("ForMonth", "for_month", _month), ("Amount", "amount", _num), ("Description", "description", _s),
], direction=lambda v: "out")
WRITERS["Incentives"].derived = lambda v: {"driver_id": driver_id(v.get("DriverName"))}

WRITERS["OutsideTransactions"] = TxnSlice("outside", "TransID", [
    ("Date", "date", _date), ("ForMonth", "for_month", _month), ("Category", "category", _s),
    ("Description", "description", _s), ("Amount", "amount", _num), ("PaymentMode", "payment_mode", _s),
], direction=lambda v: "in" if (_s(v.get("Type")) or "").lower() in ("credit", "income", "in") else "out")
WRITERS["OutsideTransactions"].derived = _COMMON_VEH


# ---- OtherEMIs (single table 'loans'; category != 'vehicle loan' separates it
#      from the vehicle loans that the Vehicles form owns) ----
WRITERS["OtherEMIs"] = Table("loans", "EMIID", "loan_id", [
    ("EMIName", "name", _s), ("Category", "category", _s), ("Description", "description", _s),
    ("LenderName", "lender", _s), ("TotalAmount", "total_amt", _num), ("DownPayment", "down_payment", _num),
    ("EMIAmount", "emi_amt", _num), ("EMIDate", "emi_day", _int), ("StartDate", "start_date", _date),
    ("EndDate", "end_date", _date), ("TotalInstallments", "installments", _int),
    ("PaidInstallments", "paid_installments", _int), ("Status", "status", _s),
], derived=lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber"))})


# ---- OutsideVehicles (vehicles row + its owner party) ----
class OutsideVehicleWriter:
    def _owner(self, vals):
        owner = _s(vals.get("OwnerName"))
        if not owner:
            return None
        oid = _scalar("SELECT party_id FROM parties WHERE kind='owner' AND name=%s", (owner,))
        if oid:
            execute("UPDATE parties SET mobile=%s, bank_name=%s, account_no=%s, ifsc=%s, updated_at=now() WHERE party_id=%s",
                    [_s(vals.get("MobileNumber")), _s(vals.get("BankName")), _s(vals.get("AccountNumber")),
                     _s(vals.get("IFSCCode")), oid])
        else:
            oid = str(uuid.uuid4())
            execute("INSERT INTO parties (party_id,kind,name,mobile,bank_name,account_no,ifsc,status) VALUES (%s,'owner',%s,%s,%s,%s,%s,%s)",
                    [oid, owner, _s(vals.get("MobileNumber")), _s(vals.get("BankName")),
                     _s(vals.get("AccountNumber")), _s(vals.get("IFSCCode")), _s(vals.get("Status")) or "active"])
        return oid

    def insert(self, vals):
        oid = self._owner(vals)
        execute("INSERT INTO vehicles (vehicle_id,vehicle_no,ownership,owner_id,status) VALUES (%s,%s,'outside',%s,%s)",
                [_s(vals.get("OVID")), _s(vals.get("VehicleNumber")), oid, _s(vals.get("Status")) or "active"])

    def update(self, pk, vals):
        oid = self._owner(vals) or _scalar("SELECT owner_id FROM vehicles WHERE vehicle_id=%s", (pk,))
        execute("UPDATE vehicles SET vehicle_no=%s, owner_id=%s, status=%s, updated_at=now() WHERE vehicle_id=%s",
                [_s(vals.get("VehicleNumber")), oid, _s(vals.get("Status")) or "active", pk])

    def delete(self, pk):
        execute("DELETE FROM vehicles WHERE vehicle_id=%s", (pk,))

WRITERS["OutsideVehicles"] = OutsideVehicleWriter()


# ---- Receivables -> receipts (BillID is the invoice_line's id) ----
WRITERS["Receivables"] = Table("receipts", "ReceivableID", "receipt_id", [
    ("ReceiveDate", "date", _date), ("PaymentMonth", "payment_month", _month), ("Amount", "amount", _num),
    ("PaymentMode", "payment_mode", _s), ("ReferenceNumber", "reference_no", _s), ("Description", "description", _s),
], derived=lambda v: {"line_id": _s(v.get("BillID"))})


# ---- Billing -> upsert invoice (by InvoiceNumber) + its line (line_id = BillID) ----
class BillingWriter:
    def _invoice(self, vals):
        inv_no = (_s(vals.get("InvoiceNumber")) or "").upper()
        if not inv_no:
            return None
        f = dict(party_id=vendor_id(vals.get("VendorName")), bill_type=_s(vals.get("BillType")),
                 invoice_date=_date(vals.get("InvoiceDate")), working_month=_month(vals.get("WorkingMonth")),
                 payment_month=_month(vals.get("PaymentMonth")),
                 description=_s(vals.get("InvoiceDescription")) or _s(vals.get("Description")))
        iid = _scalar("SELECT invoice_id FROM invoices WHERE invoice_no=%s", (inv_no,))
        if iid:
            sets = ", ".join(f"{k}=%s" for k in f)
            execute(f"UPDATE invoices SET {sets}, updated_at=now() WHERE invoice_id=%s", list(f.values()) + [iid])
        else:
            iid = str(uuid.uuid4())
            cols = ["invoice_id", "invoice_no"] + list(f)
            execute(f"INSERT INTO invoices ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                    [iid, inv_no] + list(f.values()))
        return iid

    def _line_fields(self, vals):
        _vno = _s(vals.get("VehicleNumber")); _vid = vehicle_id(_vno)
        return dict(vehicle_id=_vid, vehicle_label=(None if _vid else _vno),
                    fixed_amt=_num(vals.get("FixedAmount")),
                    variable_amt=_num(vals.get("VariableAmount")), traffic_challan=_num(vals.get("TrafficChallan")),
                    tolls=_num(vals.get("Tollgates")), sgst=_num(vals.get("SGST")), cgst=_num(vals.get("CGST")),
                    tds=_num(vals.get("TDS")), total=_num(vals.get("TotalAmount")), description=_s(vals.get("Description")))

    def insert(self, vals):
        iid = self._invoice(vals)
        f = self._line_fields(vals)
        f.update(line_id=_s(vals.get("BillID")), invoice_id=iid)
        cols = list(f)
        execute(f"INSERT INTO invoice_lines ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", list(f.values()))

    def update(self, pk, vals):
        iid = self._invoice(vals)
        f = self._line_fields(vals)
        if iid:
            f["invoice_id"] = iid
        f["updated_at"] = datetime.datetime.now()
        sets = ", ".join(f"{k}=%s" for k in f)
        execute(f"UPDATE invoice_lines SET {sets} WHERE line_id=%s", list(f.values()) + [pk])

    def delete(self, pk):
        iid = _scalar("SELECT invoice_id FROM invoice_lines WHERE line_id=%s", (pk,))
        execute("DELETE FROM invoice_lines WHERE line_id=%s", (pk,))
        if iid and not _scalar("SELECT 1 FROM invoice_lines WHERE invoice_id=%s LIMIT 1", (iid,)):
            execute("DELETE FROM invoices WHERE invoice_id=%s", (iid,))

WRITERS["Billing"] = BillingWriter()


# ---- Vehicles (own) -> vehicles + salary history + docs + vehicle loan ----
class VehicleWriter:
    _DOCS = [("RC", "RCNumber", None, None, "RCExpiry"),
             ("Insurance", "InsurancePolicyNumber", "InsuranceCompany", "InsuranceStartDate", "InsuranceExpiryDate"),
             ("Permit", "PermitNumber", None, None, "PermitExpiryDate"),
             ("Fitness", None, None, None, "FitnessExpiryDate"),
             ("PUC", None, None, None, "PUCExpiryDate")]

    def _side(self, vid, vals):
        sal = _num(vals.get("MonthlySalary"))
        if sal is not None:
            execute("INSERT INTO vehicle_salaries (salary_id,vehicle_id,effective_month,monthly_salary) VALUES (%s,%s,%s,%s) "
                    "ON CONFLICT (vehicle_id,effective_month) DO UPDATE SET monthly_salary=EXCLUDED.monthly_salary, updated_at=now()",
                    [str(uuid.uuid4()), vid, datetime.date.today().replace(day=1), sal])
        for dt, no, iss, vf, exp in self._DOCS:
            n = _s(vals.get(no)) if no else None
            i = _s(vals.get(iss)) if iss else None
            vfd = _date(vals.get(vf)) if vf else None
            ex = _date(vals.get(exp)) if exp else None
            if n or i or ex:
                _upsert_doc("vehicle", vid, dt, n, i, vfd, ex)
        if (_s(vals.get("LoanAvailable")) or "").lower() == "yes" or _num(vals.get("EMIAmount")) is not None:
            f = dict(lender=_s(vals.get("BankName")), account_no=_s(vals.get("LoanAccountNumber")),
                     emi_amt=_num(vals.get("EMIAmount")), emi_day=_int(vals.get("EMIDate")),
                     start_date=_date(vals.get("LoanStartDate")), end_date=_date(vals.get("LoanEndDate")))
            existing = _scalar("SELECT loan_id FROM loans WHERE vehicle_id=%s AND category='vehicle loan' LIMIT 1", (vid,))
            if existing:
                sets = ", ".join(f"{k}=%s" for k in f)
                execute(f"UPDATE loans SET {sets}, updated_at=now() WHERE loan_id=%s", list(f.values()) + [existing])
            else:
                cols = ["loan_id", "vehicle_id", "category"] + list(f)
                execute(f"INSERT INTO loans ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                        [str(uuid.uuid4()), vid, "vehicle loan"] + list(f.values()))

    def insert(self, vals):
        vid = _s(vals.get("VehicleID"))
        execute("INSERT INTO vehicles (vehicle_id,vehicle_no,type,status,ownership,default_vendor_id,allowed_mileage,diesel_rate) "
                "VALUES (%s,%s,%s,%s,'own',%s,%s,%s)",
                [vid, _s(vals.get("VehicleNumber")), _s(vals.get("VehicleType")), _s(vals.get("VehicleStatus")) or "active",
                 vendor_id(vals.get("DefaultVendor")), _num(vals.get("AllowedMileage")), _num(vals.get("DieselRate"))])
        self._side(vid, vals)

    def update(self, pk, vals):
        execute("UPDATE vehicles SET vehicle_no=%s, type=%s, status=%s, default_vendor_id=%s, allowed_mileage=%s, diesel_rate=%s, updated_at=now() "
                "WHERE vehicle_id=%s",
                [_s(vals.get("VehicleNumber")), _s(vals.get("VehicleType")), _s(vals.get("VehicleStatus")) or "active",
                 vendor_id(vals.get("DefaultVendor")), _num(vals.get("AllowedMileage")), _num(vals.get("DieselRate")), pk])
        self._side(pk, vals)

    def delete(self, pk):
        # keep financial history (unlink), drop vehicle-owned rows
        for t in ("fuel_entries", "transactions", "delivery_challans", "trip_income", "invoice_lines"):
            execute(f"UPDATE {t} SET vehicle_id=NULL WHERE vehicle_id=%s", (pk,))
        execute("DELETE FROM documents WHERE entity_type='vehicle' AND entity_id=%s", (pk,))
        execute("DELETE FROM loans WHERE vehicle_id=%s AND category='vehicle loan'", (pk,))
        execute("DELETE FROM vehicle_salaries WHERE vehicle_id=%s", (pk,))
        execute("DELETE FROM mileage_reports WHERE vehicle_id=%s", (pk,))
        execute("DELETE FROM vehicle_assignments WHERE vehicle_id=%s", (pk,))
        execute("DELETE FROM vehicles WHERE vehicle_id=%s", (pk,))

WRITERS["Vehicles"] = VehicleWriter()


# ---- Drivers -> drivers + licence doc (PortalPIN stored as-is, not a secret) ----
class DriverWriter:
    _COLS = [("EmployeeType", "employee_type"), ("DriverName", "name"), ("Email", "email"), ("MobileNumber", "mobile"),
             ("EmergencyContact", "emergency_contact"), ("Address", "address"), ("AadhaarNumber", "aadhaar_no"),
             ("BankName", "bank_name"), ("AccountNumber", "account_no"), ("IFSCCode", "ifsc"), ("PortalPIN", "portal_pin")]

    def _licence(self, did, vals):
        dln = _s(vals.get("DrivingLicenseNumber"))
        exp = _date(vals.get("LicenseExpiryDate"))
        if dln or exp:
            _upsert_doc("driver", did, "License", dln, None, None, exp)

    def insert(self, vals):
        did = _s(vals.get("DriverID"))
        cols = {"driver_id": did}
        for old, new in self._COLS:
            cols[new] = _s(vals.get(old))
        cols["salary"] = _num(vals.get("Salary"))
        cols["joining_date"] = _date(vals.get("JoiningDate"))
        cols["exit_date"] = _date(vals.get("ExitDate"))
        cols["status"] = _s(vals.get("Status")) or "active"
        c = list(cols)
        execute(f"INSERT INTO drivers ({', '.join(c)}) VALUES ({', '.join(['%s'] * len(c))})", list(cols.values()))
        self._licence(did, vals)

    def update(self, pk, vals):
        cols = {}
        for old, new in self._COLS:
            cols[new] = _s(vals.get(old))
        cols["salary"] = _num(vals.get("Salary"))
        cols["joining_date"] = _date(vals.get("JoiningDate"))
        cols["exit_date"] = _date(vals.get("ExitDate"))
        cols["status"] = _s(vals.get("Status")) or "active"
        cols["updated_at"] = datetime.datetime.now()
        sets = ", ".join(f"{k}=%s" for k in cols)
        execute(f"UPDATE drivers SET {sets} WHERE driver_id=%s", list(cols.values()) + [pk])
        self._licence(pk, vals)

    def delete(self, pk):
        for t in ("fuel_entries", "transactions", "delivery_challans", "trip_income"):
            execute(f"UPDATE {t} SET driver_id=NULL WHERE driver_id=%s", (pk,))
        execute("DELETE FROM documents WHERE entity_type='driver' AND entity_id=%s", (pk,))
        execute("DELETE FROM attendance WHERE driver_id=%s", (pk,))
        execute("DELETE FROM vehicle_assignments WHERE driver_id=%s", (pk,))
        execute("DELETE FROM drivers WHERE driver_id=%s", (pk,))

WRITERS["Drivers"] = DriverWriter()


# ---- DeliveryChallans (challan row; receipt photo handled separately by the route) ----
class ChallanWriter(Table):
    def delete(self, pk):
        execute("DELETE FROM challan_receipts WHERE challan_id=%s", (pk,))
        super().delete(pk)

WRITERS["DeliveryChallans"] = ChallanWriter("delivery_challans", "ChallanID", "challan_id", [
    ("EntryDate", "date", _date), ("DcNo", "dc_no", _s), ("PlantName", "plant", _s), ("SiteName", "site", _s),
    ("Area", "area", _s), ("Qty", "qty", _num), ("OutKM", "out_km", _num), ("InKM", "in_km", _num),
    ("OutTime", "out_time", _s), ("InTime", "in_time", _s),
], derived=lambda v: {"vehicle_id": vehicle_id(v.get("VehicleNumber")), "driver_id": driver_id(v.get("DriverName"))})

# ---- AuditLogs (append-only; never updated) ----
WRITERS["AuditLogs"] = Table("audit_logs", "LogID", "log_id", [
    ("Action", "action", _s), ("Module", "module", _s), ("EntityID", "entity_id", _s), ("Details", "details", _s),
], derived=lambda v: {"user_id": user_id(v.get("UserEmail")), "at": (_s(v.get("Timestamp")) or None)})

# Documents and ChallanReceipts are written by the app via direct SQL (not append_row):
# document_files is a real table (works unchanged); challan_receipts is written by the
# delivery-challans route. No dispatch writer is needed, so leave them unmapped.
for _t in ("Documents", "ChallanReceipts"):
    WRITERS[_t] = None  # sentinel -> dispatch raises if ever called


# ---------------- dispatch ----------------
def insert_row(sheet, vals):
    w = WRITERS.get(sheet)
    if w is None:
        _notimpl()
    with transaction():
        w.insert(vals)

def update_row(sheet, pk, vals):
    w = WRITERS.get(sheet)
    if w is None:
        _notimpl()
    with transaction():
        w.update(pk, vals)

def delete_row(sheet, pk):
    w = WRITERS.get(sheet)
    if w is None:
        _notimpl()
    with transaction():
        w.delete(pk)
