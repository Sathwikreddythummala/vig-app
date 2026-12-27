"""Write-dispatch layer for the ID-joined schema.

The app writes through old-shaped positional rows (append_row/update_row/
delete_row keyed on SHEET_HEADERS). After cutover the old tables are views, which
can't be written to directly. This module translates each old-shaped write into
the correct INSERT/UPDATE/DELETE on the new normalized tables, resolving names
(VehicleNumber, DriverName, VendorName) to foreign-key IDs so integrity holds.

`vals` is a dict of {OldColumnName: value}. The app pre-generates the row's id
(a UUID now, see gen_id) and places it under the table's first header, so we use
it as the new primary key and the app's later references keep matching.

NOTE: fan-out / split tables (Vehicles, Drivers, OutsideVehicles, Billing,
Receivables, OtherEMIs, DeliveryChallans, Documents, document_files,
ChallanReceipts) are not yet implemented here - they write to more than one new
table and are built in the next increment. Their writers raise NotImplementedError
rather than risk a wrong write.
"""
from services.db import execute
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


# ---- not-yet-built (fan-out / split / document tables) ----
for _t in ("Vehicles", "Drivers", "Billing", "Receivables",
           "DeliveryChallans", "Documents", "ChallanReceipts"):
    WRITERS[_t] = None  # sentinel -> dispatch raises


# ---------------- dispatch ----------------
def insert_row(sheet, vals):
    w = WRITERS.get(sheet)
    if w is None:
        _notimpl()
    w.insert(vals)

def update_row(sheet, pk, vals):
    w = WRITERS.get(sheet)
    if w is None:
        _notimpl()
    w.update(pk, vals)

def delete_row(sheet, pk):
    w = WRITERS.get(sheet)
    if w is None:
        _notimpl()
    w.delete(pk)
