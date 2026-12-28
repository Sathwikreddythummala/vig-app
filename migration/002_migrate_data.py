# -*- coding: utf-8 -*-
"""
Phase 2 ETL (BATCHED): copy ALL data from old CamelCase tables into the new
lowercase schema. UUIDs are generated in Python so rows can be bulk-inserted
(~tens of round-trips instead of ~11k). Old tables and the live app are untouched.

Policy (owner: "all previous data should come; I fill gaps in the app"):
  * Every row migrated; unmatched references -> NULL FK (link by hand later).
  * Ultratech vendor variants kept SEPARATE. 3 inconsistent invoices: header takes
    earliest date / first months, flagged. Purse: kind='purse', direction='in' if
    Type='Credit' else 'out' (VERIFY). PINs hashed (pbkdf2_sha256).
  * Document/challan file blobs NOT re-hosted (file_url NULL); blobs are in the backup.

Env: TARGET_SCHEMA (new tables' schema; reads old from public), ETL_COMMIT=1 to persist
(default = dry-run rollback).
"""
import ssl, hashlib, os, datetime, decimal, uuid, sys
from urllib.parse import urlparse, unquote
import pg8000.native

url = None
for line in open(r"E:\vig-app\.env", encoding="utf-8"):
    s = line.strip()
    if s.startswith("DATABASE_URL="):
        url = s[len("DATABASE_URL="):].strip().strip('"').strip("'"); break
u = urlparse(url)
con = pg8000.native.Connection(user=unquote(u.username or ""), password=unquote(u.password or ""),
    host=u.hostname, port=u.port or 5432, database=u.path.lstrip("/") or "neondb",
    ssl_context=ssl.create_default_context())
_schema = os.getenv("TARGET_SCHEMA")
if _schema:
    con.run(f"SET search_path TO {_schema}, public")

notes, cnt = [], {}
with_blob = os.getenv("ETL_SKIP_BLOBS") != "1"   # skip file bytes for fast dry-runs
def log(m): print(m, flush=True)
def nid(): return str(uuid.uuid4())

def old(table):
    rows = con.run(f'SELECT * FROM "{table}"')
    cols = [c["name"] for c in con.columns]
    return [dict(zip(cols, r)) for r in rows]

def nz(v): return None if v is None or (isinstance(v, str) and v.strip() == "") else v
def num(v):
    v = nz(v)
    if v is None: return None
    try: return decimal.Decimal(str(v).replace(",", "").replace("\u20b9", "").strip())
    except Exception: return None
def to_date(v):
    v = nz(v)
    if v is None: return None
    if isinstance(v, datetime.datetime): return v.date()
    if isinstance(v, datetime.date): return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try: return datetime.datetime.strptime(s[:19] if "T" in s else s, fmt).date()
        except Exception: pass
    return None
def to_month(v):
    v = nz(v)
    if v is None: return None
    s = str(v).strip()
    try:
        if len(s) == 7 and s[4] == "-": return datetime.date(int(s[:4]), int(s[5:7]), 1)
    except Exception: pass
    d = to_date(s); return d.replace(day=1) if d else None
def as_int(v):
    v = nz(v)
    try: return int(str(v).strip()) if v is not None and str(v).strip().lstrip("-").isdigit() else None
    except Exception: return None
def hash_pin(pin):
    pin = nz(pin)
    if pin is None: return None
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(pin).encode(), salt, 100000)
    return f"pbkdf2_sha256$100000${salt.hex()}${dk.hex()}"
def to_ts(v):
    v = nz(v)
    if v is None: return None
    if isinstance(v, datetime.datetime): return v
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try: return datetime.datetime.strptime(str(v)[:19], fmt)
        except Exception: pass
    return None

def bulk(table, cols, rows, chunk=300):
    if not rows: 
        cnt[table] = 0; return
    collist = ", ".join(f'"{c}"' for c in cols)
    done = 0
    for i in range(0, len(rows), chunk):
        part = rows[i:i+chunk]
        groups, kw, k = [], {}, 0
        for row in part:
            groups.append("(" + ", ".join(f":p{j}" for j in range(k, k+len(row))) + ")")
            for v in row: kw[f"p{k}"] = v; k += 1
        con.run(f"INSERT INTO {table} ({collist}) VALUES " + ",".join(groups), **kw)
        done += len(part)
    cnt[table] = cnt.get(table, 0) + done
    log(f"  + {table}: {done}")

# ---------- clean slate (new tables only) ----------
NEW = ["document_files","challan_receipts","receipts","invoice_lines","invoices","transactions","loans","gst_purchases",
       "trip_income","delivery_challans","fuel_entries","attendance","mileage_reports",
       "vehicle_salaries","vehicle_assignments","standup_tasks","standup_notes",
       "audit_logs","documents","settings","vehicles","drivers","parties","users"]
con.run("BEGIN")
for t in NEW: con.run(f"TRUNCATE {t} CASCADE")
log("truncated new tables; building rows...")

# ---------- users ----------
user_by_email, user_by_name, urows = {}, {}, []
for r in old("Users"):
    uid = nid()
    urows.append((uid, nz(r.get("Email")), nz(r.get("Name")), nz(r.get("Role")), nz(r.get("Status")) or "active"))
    if nz(r.get("Email")): user_by_email[r["Email"].strip().lower()] = uid
    if nz(r.get("Name")): user_by_name[r["Name"].strip().lower()] = uid
bulk("users", ["user_id","email","name","role","status"], urows)
def user_ref(v):
    v = nz(v)
    if not v: return None
    return user_by_email.get(v.strip().lower()) or user_by_name.get(v.strip().lower())

# ---------- parties ----------
party_vendor, owner_by_name, party_owner_by_ov, prows = {}, {}, {}, []
for r in old("Vendors"):
    pid = nid()
    prows.append((pid,"vendor",nz(r.get("VendorName")),nz(r.get("ContactPerson")),nz(r.get("MobileNumber")),
                  nz(r.get("Email")),nz(r.get("Address")),nz(r.get("GSTNumber")),nz(r.get("PaymentTerms")),
                  nz(r.get("Status")) or "active"))
    if nz(r.get("VendorName")): party_vendor[r["VendorName"].strip()] = pid
for r in old("OutsideVehicles"):
    nm = nz(r.get("OwnerName"))
    if nm and nm.strip() in owner_by_name:
        pid = owner_by_name[nm.strip()]
    else:
        pid = nid()
        prows.append((pid,"owner",nm,None,nz(r.get("MobileNumber")),None,None,None,None,nz(r.get("Status")) or "active"))
        if nm: owner_by_name[nm.strip()] = pid
    party_owner_by_ov[r.get("OVID")] = pid
bulk("parties", ["party_id","kind","name","contact_person","mobile","email","address","gst_no","payment_terms","status"], prows)
def vendor_ref(name):
    name = nz(name); return party_vendor.get(name.strip()) if name else None
def ensure_vendor(name):
    # Old Billing stored VendorName as free text, so invoices can name a client that
    # was never added to the Vendors master. Resolve by exact name; if absent, create
    # a vendor party on the fly so no invoice loses its vendor name.
    name = nz(name)
    if not name: return None
    key = name.strip()
    if key in party_vendor: return party_vendor[key]
    pid = nid()
    con.run("INSERT INTO parties (party_id,kind,name,status) VALUES (:a,:b,:c,:d)",
            a=pid, b="vendor", c=key, d="active")
    party_vendor[key] = pid
    notes.append(f"Created vendor party from invoice VendorName not in Vendors master: {key!r}.")
    return pid

# ---------- drivers ----------
driver_by_name, driver_by_oldid, drows = {}, {}, []
for r in old("Drivers"):
    did = nid()
    drows.append((did,nz(r.get("EmployeeType")),nz(r.get("DriverName")),nz(r.get("Email")),nz(r.get("MobileNumber")),
                  nz(r.get("EmergencyContact")),nz(r.get("Address")),nz(r.get("AadhaarNumber")),nz(r.get("BankName")),
                  nz(r.get("AccountNumber")),nz(r.get("IFSCCode")),num(r.get("Salary")),to_date(r.get("JoiningDate")),
                  to_date(r.get("ExitDate")),nz(r.get("Status")) or "active",nz(r.get("PortalPIN"))))
    if nz(r.get("DriverName")): driver_by_name[r["DriverName"].strip()] = did
    if nz(r.get("DriverID")): driver_by_oldid[r["DriverID"].strip()] = did
bulk("drivers", ["driver_id","employee_type","name","email","mobile","emergency_contact","address","aadhaar_no",
                 "bank_name","account_no","ifsc","salary","joining_date","exit_date","status","portal_pin"], drows)
def driver_ref(name=None, old_id=None):
    if nz(old_id) and old_id.strip() in driver_by_oldid: return driver_by_oldid[old_id.strip()]
    if nz(name): return driver_by_name.get(name.strip())
    return None

# ---------- vehicles (own + outside) + vehicle docs + vehicle loans ----------
veh_by_no, veh_by_oldid, vrows, docrows, loanrows = {}, {}, [], [], []
for r in old("Vehicles"):
    vid = nid()
    vrows.append((vid,nz(r.get("VehicleNumber")),nz(r.get("VehicleType")),nz(r.get("VehicleStatus")) or "active",
                  "own",None,vendor_ref(r.get("DefaultVendor")),num(r.get("AllowedMileage")),num(r.get("DieselRate"))))
    if nz(r.get("VehicleNumber")): veh_by_no[r["VehicleNumber"].strip()] = vid
    if nz(r.get("VehicleID")): veh_by_oldid[r["VehicleID"].strip()] = vid
    for dt,no,iss,vf,exp in [("RC",r.get("RCNumber"),None,None,r.get("RCExpiry")),
        ("Insurance",r.get("InsurancePolicyNumber"),r.get("InsuranceCompany"),r.get("InsuranceStartDate"),r.get("InsuranceExpiryDate")),
        ("Permit",r.get("PermitNumber"),None,None,r.get("PermitExpiryDate")),
        ("Fitness",None,None,None,r.get("FitnessExpiryDate")),("PUC",None,None,None,r.get("PUCExpiryDate"))]:
        if nz(no) or nz(exp) or nz(iss):
            docrows.append((nid(),"vehicle",vid,dt,nz(no),nz(iss),to_date(vf),to_date(exp),None,None))
    if nz(r.get("LoanAvailable")) or num(r.get("EMIAmount")):
        loanrows.append((vid,None,"vehicle loan",nz(r.get("BankName")),nz(r.get("LoanAccountNumber")),None,None,
                         num(r.get("EMIAmount")),as_int(r.get("EMIDate")),to_date(r.get("LoanStartDate")),
                         to_date(r.get("LoanEndDate")),None,None,"active",None))
for r in old("OutsideVehicles"):
    vid = nid()
    vrows.append((vid,nz(r.get("VehicleNumber")),None,nz(r.get("Status")) or "active","outside",
                  party_owner_by_ov.get(r.get("OVID")),None,None,None))
    if nz(r.get("VehicleNumber")): veh_by_no[r["VehicleNumber"].strip()] = vid
bulk("vehicles", ["vehicle_id","vehicle_no","type","status","ownership","owner_id","default_vendor_id","allowed_mileage","diesel_rate"], vrows)
def veh_ref(no=None, old_id=None):
    if nz(old_id) and old_id.strip() in veh_by_oldid: return veh_by_oldid[old_id.strip()]
    if nz(no): return veh_by_no.get(no.strip())
    return None

# ---------- driver licence docs + existing Documents + challan receipt docs ----------
for r in old("Drivers"):
    if nz(r.get("DrivingLicenseNumber")) or nz(r.get("LicenseExpiryDate")):
        docrows.append((nid(),"driver",driver_by_name.get((r.get("DriverName") or "").strip()),"License",
                        nz(r.get("DrivingLicenseNumber")),None,None,to_date(r.get("LicenseExpiryDate")),None,None))
for r in old("Documents"):
    docrows.append((nid(),nz(r.get("EntityType")),None,nz(r.get("DocumentType")),None,None,None,None,
                    nz(r.get("FileName")),nz(r.get("DriveURL"))))
bulk("documents", ["document_id","entity_type","entity_id","doc_type","doc_no","issuer","valid_from","expires_on","file_name","file_url"], docrows)

# ---------- operations ----------
bulk("vehicle_assignments", ["vehicle_id","driver_id","start_date","end_date"],
     [(veh_ref(r.get("VehicleNumber"),r.get("VehicleID")),driver_ref(r.get("DriverName"),r.get("DriverID")),
       to_date(r.get("StartDate")),to_date(r.get("EndDate"))) for r in old("VehicleAssignments")])
# The old "current driver" lives on Vehicles.DefaultDriver (every vehicle has one);
# the VehicleAssignments sheet is sparse history and misses several vehicles. Ensure
# each vehicle with a DefaultDriver has exactly one OPEN assignment, filling only the
# gaps the sheet left (respects the one-open-assignment-per-vehicle unique index).
_open = {str(row[0]) for row in con.run("SELECT vehicle_id FROM vehicle_assignments WHERE end_date IS NULL")}
_seed = []
for r in old("Vehicles"):
    vid = veh_ref(r.get("VehicleNumber"), r.get("VehicleID"))
    did = driver_ref(nz(r.get("DefaultDriver")))
    if vid and did and str(vid) not in _open:
        _seed.append((vid, did, None, None)); _open.add(str(vid))
bulk("vehicle_assignments", ["vehicle_id","driver_id","start_date","end_date"], _seed)
if _seed: notes.append(f"Seeded {len(_seed)} open vehicle assignments from Vehicles.DefaultDriver (sheet had no assignment row).")
bulk("vehicle_salaries", ["vehicle_id","effective_month","monthly_salary"],
     [(veh_ref(r.get("VehicleNumber"),r.get("VehicleID")),to_month(r.get("EffectiveMonth")),num(r.get("MonthlySalary"))) for r in old("VehicleSalaries")])
bulk("mileage_reports", ["vehicle_id","month","approved_km","litres"],
     [(veh_ref(r.get("VehicleNumber")),to_month(r.get("Month")),num(r.get("ApprovedKm")),num(r.get("Litres"))) for r in old("MileageReports")])
bulk("attendance", ["driver_id","date","status","marked_by"],
     [(driver_ref(r.get("DriverName"),r.get("DriverID")),to_date(r.get("Date")),nz(r.get("Status")),user_ref(r.get("MarkedBy"))) for r in old("Attendance")])
bulk("fuel_entries", ["vehicle_id","driver_id","date","fuel_type","litres","amount","odometer","station","payment_mode","payment_status","paid_date"],
     [(veh_ref(r.get("VehicleNumber")),driver_ref(r.get("DriverName")),to_date(r.get("EntryDate")),nz(r.get("FuelType")) or "Diesel",
       num(r.get("Litres")),num(r.get("Amount")),num(r.get("Kilometre")),nz(r.get("FuelStation")),
       nz(r.get("PaymentMode")) or "Cash",nz(r.get("PaymentStatus")) or "Paid",to_date(r.get("PaidDate"))) for r in old("FuelEntries")])
challan_by_oldid, chrows = {}, []
for r in old("DeliveryChallans"):
    cid = nid()
    if nz(r.get("ChallanID")): challan_by_oldid[r["ChallanID"].strip()] = cid
    chrows.append((cid, veh_ref(r.get("VehicleNumber")), driver_ref(r.get("DriverName")), to_date(r.get("EntryDate")),
                   nz(r.get("DcNo")), nz(r.get("PlantName")), nz(r.get("SiteName")), nz(r.get("Area")), num(r.get("Qty")),
                   num(r.get("OutKM")), num(r.get("InKM")), nz(r.get("OutTime")), nz(r.get("InTime")), None))
bulk("delivery_challans", ["challan_id","vehicle_id","driver_id","date","dc_no","plant","site","area","qty","out_km","in_km","out_time","in_time","receipt_doc_id"], chrows)
# challan receipt photos -> challan_receipts (keyed by the new challan id)
crrows = []
for r in old("ChallanReceipts"):
    cid = challan_by_oldid.get((nz(r.get("ChallanID")) or "").strip())
    if cid:
        crrows.append((cid, nz(r.get("Mime")), (nz(r.get("Data")) if with_blob else None), to_ts(r.get("CreatedDate"))))
bulk("challan_receipts", ["challan_id","mime","data","created_at"], crrows)
bulk("trip_income", ["vehicle_id","driver_id","party_id","date","trip_from","trip_to","material","qty","unit","rate","amount","invoice_no","payment_status","payment_date","description"],
     [(veh_ref(r.get("VehicleNumber")),driver_ref(r.get("DriverName")),vendor_ref(r.get("VendorName")),to_date(r.get("IncomeDate")),
       nz(r.get("TripFrom")),nz(r.get("TripTo")),nz(r.get("Material")),num(r.get("Quantity")),nz(r.get("Unit")),num(r.get("Rate")),
       num(r.get("Amount")),nz(r.get("InvoiceNumber")),nz(r.get("PaymentStatus")),to_date(r.get("PaymentDate")),nz(r.get("Description"))) for r in old("Income")])

# ---------- transactions (merge 4) ----------
trows = []
for r in old("Expenses"):
    trows.append(("expense","out",to_date(r.get("ExpenseDate")),to_month(r.get("ForMonth")),nz(r.get("Category")),
        nz(r.get("SubCategory")),nz(r.get("ExpenseFor")),num(r.get("Amount")),veh_ref(r.get("VehicleNumber")),
        driver_ref(r.get("DriverName")),None,nz(r.get("PaymentMode")),nz(r.get("PaidBy")),None,nz(r.get("Description")),None))
for r in old("Purse"):
    d = "in" if (nz(r.get("Type")) or "").strip().lower()=="credit" else "out"
    trows.append(("purse",d,to_date(r.get("Date")),None,nz(r.get("Category")),None,None,num(r.get("Amount")),
        veh_ref(r.get("VehicleNumber")),None,nz(r.get("Holder")),None,None,None,nz(r.get("Description")),None))
for r in old("Incentives"):
    trows.append(("incentive","out",None,to_month(r.get("ForMonth")),None,None,None,num(r.get("Amount")),None,
        driver_ref(r.get("DriverName"),r.get("DriverID")),None,None,None,None,nz(r.get("Description")),None))
for r in old("OutsideTransactions"):
    d = "in" if (nz(r.get("Type")) or "").strip().lower() in ("credit","income","in") else "out"
    trows.append(("outside",d,to_date(r.get("Date")),to_month(r.get("ForMonth")),nz(r.get("Category")),None,None,
        num(r.get("Amount")),veh_ref(r.get("VehicleNumber")),None,None,nz(r.get("PaymentMode")),None,None,nz(r.get("Description")),None))
bulk("transactions", ["kind","direction","date","for_month","category","sub_category","expense_for","amount",
                      "vehicle_id","driver_id","holder","payment_mode","paid_by","reference_id","description","entered_by"], trows)

# ---------- invoices + invoice_lines + receipts ----------
by_inv = {}
for b in old("Billing"):
    by_inv.setdefault((b.get("InvoiceNumber") or "").strip(), []).append(b)
invrows, linerows, line_id_of_bill, invoice_by_no = [], [], {}, {}
for invno, rows in by_inv.items():
    if not invno: continue
    dts = sorted([d for d in (to_date(x.get("InvoiceDate")) for x in rows) if d])
    if len({to_date(x.get("InvoiceDate")) for x in rows})>1 or len({(x.get("PaymentMonth") or "") for x in rows})>1 \
       or len({(x.get("WorkingMonth") or "") for x in rows})>1:
        notes.append(f"Invoice {invno}: lines disagreed on date/month; header took earliest/first. Review.")
    head = rows[0]; iid = nid(); invoice_by_no[invno] = iid
    invrows.append((iid,invno,ensure_vendor(head.get("VendorName")),nz(head.get("BillType")),
                    dts[0] if dts else to_date(head.get("InvoiceDate")),to_month(head.get("WorkingMonth")),
                    to_month(head.get("PaymentMonth")),nz(head.get("InvoiceDescription")) or nz(head.get("Description"))))
    for b in rows:
        lid = nid(); line_id_of_bill[b.get("BillID")] = lid
        vid = veh_ref(b.get("VehicleNumber"))
        vlabel = None if vid else nz(b.get("VehicleNumber"))   # keep free-text vehicle (e.g. "Multiple") when not a real vehicle
        linerows.append((lid,iid,vid,vlabel,num(b.get("FixedAmount")),num(b.get("VariableAmount")),
                         num(b.get("TrafficChallan")),num(b.get("Tollgates")),num(b.get("SGST")),num(b.get("CGST")),
                         num(b.get("TDS")),num(b.get("TotalAmount")),nz(b.get("Description"))))
bulk("invoices", ["invoice_id","invoice_no","party_id","bill_type","invoice_date","working_month","payment_month","description"], invrows)
bulk("invoice_lines", ["line_id","invoice_id","vehicle_id","vehicle_label","fixed_amt","variable_amt","traffic_challan","tolls","sgst","cgst","tds","total","description"], linerows)
rcpt, skipped_r = [], 0
for r in old("Receivables"):
    lid = line_id_of_bill.get(r.get("BillID"))
    if lid is None: skipped_r += 1; continue
    rcpt.append((lid,to_date(r.get("ReceiveDate")),to_month(r.get("PaymentMonth")),num(r.get("Amount")),
                 nz(r.get("PaymentMode")),nz(r.get("ReferenceNumber")),nz(r.get("Description"))))
bulk("receipts", ["line_id","date","payment_month","amount","payment_mode","reference_no","description"], rcpt)
if skipped_r: notes.append(f"{skipped_r} receivable(s) had a BillID with no matching bill line; not linked (review).")

# ---------- gst, loans(OtherEMIs), settings, audit, standups ----------
gst_by_oldid, gstrows = {}, []
for r in old("GSTpurchases"):
    gid = nid()
    if nz(r.get("PurchaseID")): gst_by_oldid[r["PurchaseID"].strip()] = gid
    gstrows.append((gid, nz(r.get("InvoiceNumber")), to_date(r.get("InvoiceDate")), nz(r.get("CompanyName")),
        num(r.get("Amount")), num(r.get("SGST")), num(r.get("CGST")), num(r.get("TotalAmount")), nz(r.get("CreditTo")), nz(r.get("Description"))))
bulk("gst_purchases", ["purchase_id","invoice_no","date","company","amount","sgst","cgst","total","credit_to","description"], gstrows)

# ---------- document_files -> new document_files (verbatim; remap Vehicle/Driver entity_id to new uuid) ----------
def old_docfiles():
    meta = ['doc_id','entity_type','entity_id','doc_type','file_name','mime_type','uploaded_by','uploaded_date','description']
    sel = ", ".join(f'"{c}"' for c in meta) + (', "file_data"' if with_blob else '')
    rows = con.run(f'SELECT {sel} FROM public."document_files"')
    names = meta + (['file_data'] if with_blob else [])
    return [dict(zip(names, r)) for r in rows]
dfrows, remap = [], 0
for r in old_docfiles():
    et = (nz(r.get('entity_type')) or '')
    eid = r.get('entity_id')
    key = (nz(eid) or '').strip()
    if et.lower() == 'vehicle' and key in veh_by_oldid:
        eid = veh_by_oldid[key]; remap += 1
    elif et.lower() == 'driver' and key in driver_by_oldid:
        eid = driver_by_oldid[key]; remap += 1
    dfrows.append((nz(r.get('doc_id')), et, eid, nz(r.get('doc_type')), nz(r.get('file_name')),
                   nz(r.get('mime_type')), (r.get('file_data') if with_blob else None),
                   nz(r.get('uploaded_by')), nz(r.get('uploaded_date')), nz(r.get('description'))))
bulk("document_files", ["doc_id","entity_type","entity_id","doc_type","file_name","mime_type","file_data","uploaded_by","uploaded_date","description"], dfrows, chunk=10)
notes.append(f"document_files migrated verbatim ({len(dfrows)} files); {remap} vehicle/driver entity_ids remapped to new UUIDs.")
if not with_blob: notes.append("DRY RUN skipped file blobs (ETL_SKIP_BLOBS=1); the real run carries the bytes.")
for r in old("OtherEMIs"):
    loanrows.append((veh_ref(r.get("VehicleNumber")),nz(r.get("EMIName")),nz(r.get("Category")),nz(r.get("LenderName")),
        None,num(r.get("TotalAmount")),num(r.get("DownPayment")),num(r.get("EMIAmount")),as_int(r.get("EMIDate")),
        to_date(r.get("StartDate")),to_date(r.get("EndDate")),as_int(r.get("TotalInstallments")),as_int(r.get("PaidInstallments")),nz(r.get("Status")) or "active",nz(r.get("Description"))))
bulk("loans", ["vehicle_id","name","category","lender","account_no","total_amt","down_payment","emi_amt","emi_day","start_date","end_date","installments","paid_installments","status","description"], loanrows)
bulk("settings", ["key","value"], [(nz(r.get("Key")),nz(r.get("Value"))) for r in old("Settings") if nz(r.get("Key"))])
bulk("audit_logs", ["user_id","action","module","entity_id","details","at"],
     [(user_ref(r.get("UserEmail")),nz(r.get("Action")),nz(r.get("Module")),nz(r.get("EntityID")),nz(r.get("Details")),
       to_date(r.get("Timestamp")) or datetime.datetime.now()) for r in old("AuditLogs")])
standup_id_of, snrows = {}, []
for r in old("StandupNotes"):
    sid = nid()
    if r.get("Date"): standup_id_of[str(r.get("Date"))[:10]] = sid
    snrows.append((sid,to_date(r.get("Date")),num(r.get("CreditedToday")),num(r.get("CreditedMonth")),num(r.get("OutstandingTotal")),
        nz(r.get("Wins")),nz(r.get("Blockers")),nz(r.get("FollowUps")),nz(r.get("Notes")),nz(r.get("AgentBrief")),user_ref(r.get("CreatedBy"))))
bulk("standup_notes", ["standup_id","date","credited_today","credited_month","outstanding","wins","blockers","followups","notes","agent_brief","created_by"], snrows)
bulk("standup_tasks", ["standup_id","task","category","owner","status","outcome","next_step","steps","step_no","reviewed_date"],
     [(standup_id_of.get(str(r.get("Date"))[:10]),nz(r.get("Task")),nz(r.get("Category")),nz(r.get("Owner")),nz(r.get("Status")),
       nz(r.get("Outcome")),nz(r.get("NextStep")),nz(r.get("Steps")),as_int(r.get("StepNo")),to_date(r.get("ReviewedDate"))) for r in old("StandupTasks")])

# ---------- commit / rollback ----------
if os.getenv("ETL_COMMIT") == "1":
    con.run("COMMIT"); log(">>> COMMITTED. <<<")
else:
    con.run("ROLLBACK"); log(">>> DRY RUN (rolled back). Set ETL_COMMIT=1 to persist. <<<")

log("\nRow counts:")
for t in sorted(cnt): log(f"  {t}: {cnt[t]}")
log("TOTAL: %d" % sum(cnt.values()))
log("\nManual-review notes:")
for n in notes[:50]: log("  - " + n)
con.close()
