from fastapi import APIRouter, Request, File, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from services.sheets_service import (
    get_all_records, find_row_by_id, append_row, update_row, delete_row,
    gen_id, now_str, add_audit_log,
)
from utils.templates import templates
import pandas as pd
import io

router = APIRouter(prefix="/expenses", tags=["expenses"])

CATEGORIES = {
    "Fuel": ["Diesel", "AdBlue", "Engine Oil", "Coolant"],
    "Driver Expense": ["Salary", "Advance", "Meals", "Phone Recharge", "Travel", "Accommodation", "Deductions"],
    "Tyres": ["Tyre Purchase", "Tyre Puncture", "Tube", "Alignment", "Balancing"],
    "Maintenance": ["Servicing", "Greasing", "Mechanic Charges", "Electrical", "Welding", "Battery", "Clutch Plate", "Gear Box", "Oil Change", "Engine Repair"],
    "EMI": [],
    "Fastag": [],
    "Insurance": [],
    "Permit": [],
    "Quarterly Tax/Green Tax": ["Quarterly Tax", "Green Tax"],
    "Accident": [],
    "Penalty": [],
    "Helper Expense": [],
    "Office Expense": ["Registration", "Xerox", "Stationery", "GST", "Miscellaneous"],
    "Other": [],
}


def get_user(request: Request):
    return request.session.get("user")


def _filter_expenses(expenses, month="", date_from="", date_to="", vehicle="",
                     category="", subcategory="", paid_by="", search=""):
    """Apply the Expenses page filters (shared by list + exports).
    Month follows the payment date (ExpenseDate), not the salary for-month."""
    from utils.filters import filter_multi
    if month:
        expenses = [e for e in expenses if str(e.get("ExpenseDate", ""))[:7] == month]
    if date_from:
        expenses = [e for e in expenses if str(e.get("ExpenseDate", "")) >= date_from]
    if date_to:
        expenses = [e for e in expenses if str(e.get("ExpenseDate", "")) <= date_to]
    expenses = filter_multi(expenses, "VehicleNumber", vehicle)
    expenses = filter_multi(expenses, "Category", category)
    expenses = filter_multi(expenses, "SubCategory", subcategory)
    expenses = filter_multi(expenses, "PaidBy", paid_by)
    if search:
        s = search.lower().strip()
        _fields = ("ExpenseID", "Description", "VehicleNumber", "DriverName", "Category",
                   "SubCategory", "PaidBy", "PaymentMode", "Amount", "ExpenseFor", "ForMonth", "ExpenseDate")
        expenses = [e for e in expenses if any(s in str(e.get(f, "")).lower() for f in _fields)]
    return expenses


@router.get("")
async def expenses_page(request: Request):
    user = get_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="expenses.html", context={"user": user})


@router.get("/api/categories")
async def get_categories(request: Request):
    user = get_user(request)
    if user and user.get("role") == "driver":
        return {"categories": {"Driver Expense": CATEGORIES["Driver Expense"]}}
    return {"categories": CATEGORIES}


def _best_category(cat, sub):
    """Validate an AI-suggested category/subcategory against the real CATEGORIES map.
    Returns (category, subcategory) with anything unrecognised dropped to ''."""
    cat = str(cat or "").strip()
    sub = str(sub or "").strip()
    # case-insensitive match of the category against the known keys
    real_cat = next((k for k in CATEGORIES if k.lower() == cat.lower()), "")
    if not real_cat:
        return "", ""
    subs = CATEGORIES.get(real_cat, [])
    real_sub = next((s for s in subs if s.lower() == sub.lower()), "")
    return real_cat, real_sub


def _scan_prompt() -> str:
    """The vision prompt for reading + classifying a payment receipt. Kept as a
    function so tests exercise the exact same prompt the endpoint uses."""
    cat_lines = []
    for c, subs in CATEGORIES.items():
        cat_lines.append(f'  - "{c}"' + (f' (sub-categories: {", ".join(subs)})' if subs else ""))
    cat_help = "\n".join(cat_lines)
    return (
        "You are reading a screenshot/photo of an Indian digital payment receipt "
        "(PhonePe, Google Pay, Paytm, a UPI app, or a shop bill) for a truck/fleet business. "
        "Extract the payment and CLASSIFY it into one of the business's expense categories. "
        "Return ONLY a JSON object, no prose, no code fences:\n"
        '{"date": "YYYY-MM-DD or null", "amount": number or null, '
        '"payee": "who was paid / merchant name, or null", '
        '"note": "any message/note on the payment, or null", '
        '"utr": "the 12-digit bank UTR / reference number, or null", '
        '"payment_time": "the time of the payment as 24-hour HH:MM (convert 3:45 PM -> 15:45), or null", '
        '"payment_mode": "UPI|Cash|Bank Transfer|Card|Cheque or null", '
        '"category": "one of the category names below, or null", '
        '"subcategory": "a sub-category of that category, or null", '
        '"vehicle_numbers": ["each vehicle the payment is for — a full registration number OR just the last-4-digits — found in EITHER the paid-to / recipient name OR the payment message/note; usually one, sometimes two; [] if none"], '
        '"driver_name": "the DRIVER/person the money is for (e.g. a salary or advance), taken from the paid-to name or the note, WITHOUT words like driver/advance/salary and WITHOUT the vehicle digits (e.g. \'Alok Yadav 2625 driver advance\' -> \'Alok Yadav\'); null if the payment is clearly to a shop/company/vendor", '
        '"expense_for": "Vehicle Expense|Company Expense or null"}\n\n'
        "Categories to choose from (pick the single best fit from the payee name and note):\n"
        f"{cat_help}\n\n"
        "Rules: Indian dates are DD/MM/YY(YY) or '15 Dec 2026'; convert to YYYY-MM-DD "
        "(two-digit year YY means 20YY). amount is the rupee amount paid (plain number, "
        "no commas or symbols). A PhonePe/GPay/Paytm/UPI receipt means payment_mode='UPI'. "
        "utr: prefer the number printed next to the label 'UTR' (a 12-digit bank reference); "
        "if there is no UTR line, fall back to the 'UPI Ref No' / 'Reference ID' / 'RRN' number. "
        "Do NOT use the app's own 'Transaction ID' (e.g. a value starting with 'T' followed by many "
        "digits) when a UTR/UPI-Ref number exists. Read digits only, no spaces; null if none is visible. "
        "payment_time: the clock time of the payment — usually in the receipt's header next to the date "
        "(e.g. '05:35 pm on 25 Dec 2026' -> 17:35, or '25 Dec 2026, 5:35 PM' -> 17:35). Convert to "
        "24-hour HH:MM; null if no time is shown anywhere. "
        "category/subcategory: choose only from the list above using the payee and note as "
        "clues (e.g. a petrol bunk -> Fuel/Diesel; a tyre shop -> Tyres; a person's name with "
        "'salary'/'advance' -> Driver Expense; toll/FASTag -> Fastag; RTO/tax -> Permit or "
        "Quarterly Tax/Green Tax; a workshop/mechanic -> Maintenance). If unsure, use null — "
        "do NOT guess a category that isn't supported by what's on the receipt. "
        "vehicle_numbers: the vehicle may appear in the PAID-TO / RECIPIENT NAME (e.g. a contact saved "
        "as 'Sakesh 3041', 'TG08W3041', '3041 driver') OR in the PAYMENT MESSAGE/NOTE — ALWAYS check "
        "BOTH places. The payer usually types just the LAST 4 DIGITS (e.g. '3393', 'veh 3393', "
        "'diesel 3393'); capture each such number exactly as written. If either the name or the note "
        "refers to TWO different vehicles (e.g. '0541 tyre rod and 2625 helper', '3393 3547', "
        "'3393/3547'), return BOTH — it's a combined payment to be split across them. Ignore phone "
        "numbers, amounts, dates, UPI IDs and the UTR when looking for vehicle digits. "
        "driver_name: often a payment (salary/advance) is made directly to a driver and there is NO "
        "vehicle number at all — in that case give the driver's plain name in driver_name so it can be "
        "matched to the staff list. "
        "expense_for: 'Vehicle Expense' when it clearly relates to a specific vehicle, else "
        "'Company Expense' for office/general spends. Use null for anything not clearly readable."
    )


def _match_driver_name(name: str, drivers: list) -> str:
    """Match a scanned person's name to a driver in the DB — ACTIVE or INACTIVE
    (advances are often paid to exited drivers). Returns the canonical DriverName,
    or '' when there's no confident single match."""
    import re as _re
    def _norm(s):
        return _re.sub(r"\s+", " ", _re.sub(r"[^a-z0-9 ]", " ", str(s or "").lower())).strip()
    noise = {"driver", "advance", "salary", "adv", "uncle", "bhai", "anna", "sir", "mr",
             "new", "number", "veh", "vehicle", "diesel", "helper", "payment", "cleaner"}
    def _tok(s):
        return [t for t in _norm(s).split() if t and t not in noise and not t.isdigit()]
    scan = _tok(name)
    if not scan:
        return ""
    scan_set, scan_str = set(scan), " ".join(scan)
    exact, superset, subset = [], [], []
    for d in drivers:
        dn = str(d.get("DriverName") or "").strip()
        dt = _tok(dn)
        if not dt:
            continue
        dset = set(dt)
        if " ".join(dt) == scan_str:
            exact.append(dn)
        elif dset.issubset(scan_set):        # DB full name sits inside the scanned text
            superset.append((dn, len(dset)))
        elif scan_set.issubset(dset):        # scanned (e.g. first name) sits inside DB name
            subset.append(dn)
    if len(set(exact)) == 1:
        return exact[0]
    if superset:
        superset.sort(key=lambda x: -x[1])
        top = superset[0][1]
        names = {n for n, l in superset if l == top}
        if len(names) == 1:
            return superset[0][0]
    if len(set(subset)) == 1:                 # unambiguous first-name-only match
        return subset[0]
    return ""


def _build_scan_result(data: dict) -> dict:
    """Turn the model's parsed JSON into the fields the expense form expects:
    validate the category, match the vehicle, tidy the description, default the mode."""
    import re
    def _num(x):
        if x is None:
            return ""
        s = re.sub(r"[^0-9.\-]", "", str(x))  # strip ₹, Rs, commas, spaces
        try:
            return round(float(s), 2) if s not in ("", "-", ".") else ""
        except Exception:
            return ""
    def _norm_time(x):
        if not x:
            return ""
        s = str(x).strip()
        if s.lower() == "null":
            return ""
        m = re.search(r"(\d{1,2}):(\d{2})(?::\d{2})?\s*([ap]\.?m\.?)?", s, re.I)
        if not m:
            return ""
        h, mnt = int(m.group(1)), m.group(2)
        ap = (m.group(3) or "").lower().replace(".", "")
        if ap == "pm" and h < 12:
            h += 12
        if ap == "am" and h == 12:
            h = 0
        if h > 23 or int(mnt) > 59:
            return ""
        return f"{h:02d}:{mnt}"
    from routes.fuel import _match_vehicle_number
    # gather vehicle hints: new array form, or fall back to the old single-string key
    hints = data.get("vehicle_numbers")
    if not isinstance(hints, list):
        single = data.get("vehicle_number")
        hints = [single] if single else []
    hints = [str(h).strip() for h in hints if h and str(h).strip().lower() != "null"]
    matched, unmatched, seen = [], [], set()
    for h in hints:
        mv = _match_vehicle_number(h)
        if mv and mv not in seen:
            matched.append(mv); seen.add(mv)
        elif not mv:
            unmatched.append(h)
    category, subcategory = _best_category(data.get("category"), data.get("subcategory"))
    payee = (data.get("payee") or "").strip()
    note = (data.get("note") or "").strip()
    desc_bits = [b for b in [payee, note] if b and b.lower() != "null"]
    description = " — ".join(desc_bits)
    mode = (data.get("payment_mode") or "").strip()
    if mode not in ("UPI", "Cash", "Bank Transfer", "Card", "Cheque"):
        mode = "UPI"
    total = _num(data.get("amount"))
    split = len(matched) >= 2                       # combined payment across 2+ vehicles
    each_amount = ""
    if split and total != "":
        each_amount = round(float(total) / len(matched), 2)
    # driver by name — works even with NO vehicle (salary/advance); matches inactive drivers too
    driver_hint = str(data.get("driver_name") or "").strip()
    if driver_hint.lower() == "null":
        driver_hint = ""
    driver_name = ""
    try:
        all_drivers = get_all_records("Drivers")
        driver_name = _match_driver_name(driver_hint, all_drivers) if driver_hint else ""
        if not driver_name and payee:
            driver_name = _match_driver_name(payee, all_drivers)
    except Exception:
        driver_name = ""
    exp_for = (data.get("expense_for") or "").strip()
    if exp_for not in ("Vehicle Expense", "Company Expense"):
        # a matched vehicle OR a matched driver means it's a vehicle/driver expense
        exp_for = "Vehicle Expense" if (matched or driver_name) else ""
    utr = re.sub(r"\s+", "", str(data.get("utr") or "").strip())
    if utr.lower() == "null":
        utr = ""
    payment_time = _norm_time(data.get("payment_time"))
    return {
        "date": data.get("date") or "",
        "amount": total,                            # total paid
        "payee": payee,
        "description": description,
        "utr": utr,                                 # transaction / UTR number
        "payment_time": payment_time,               # 24h HH:MM, '' if not on receipt
        "payment_mode": mode,
        "category": category,
        "subcategory": subcategory,
        "vehicle_scanned": hints[0] if hints else "",
        "vehicle_number": matched[0] if matched else "",   # '' if no confident match
        "driver_name": driver_name,                 # matched driver (active or inactive), '' if none
        "vehicles": matched,                        # all matched real vehicles
        "unmatched_vehicles": unmatched,            # hints we couldn't match
        "split": split,
        "each_amount": each_amount,                 # per-vehicle amount when split
        "expense_for": exp_for,
    }


@router.post("/api/scan")
async def scan_expense_receipt(request: Request, file: UploadFile = File(...)):
    """Read a payment receipt photo (PhonePe / GPay / Paytm / UPI / bill) with AI
    vision and return extracted + analysed fields to pre-fill the expense form.
    Does NOT create any entry — the admin reviews and saves."""
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from config import settings
    if not settings.ANTHROPIC_API_KEY:
        return JSONResponse({"error": "Receipt scanning isn't configured yet. Add ANTHROPIC_API_KEY to the server environment."}, 400)
    content = await file.read()
    if not content:
        return JSONResponse({"error": "Empty file"}, 400)
    mime = (file.content_type or "image/jpeg").lower()
    if "pdf" in mime:
        return JSONResponse({"error": "Please upload a screenshot/photo of the receipt (JPG/PNG), not a PDF."}, 400)
    if not mime.startswith("image/"):
        mime = "image/jpeg"
    import base64, json as _json, httpx, re
    b64 = base64.standard_b64encode(content).decode()
    prompt = _scan_prompt()
    body = {
        "model": settings.OCR_MODEL,
        # Headroom: the model spends ~400-500 tokens on internal thinking before
        # emitting the JSON; too low a cap truncates the JSON -> parse 422.
        "max_tokens": 2000,
        "output_config": {"effort": "low"},
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
                {"type": "text", "text": prompt},
            ],
        }],
    }
    try:
        async with httpx.AsyncClient(timeout=60) as hc:
            resp = await hc.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": settings.ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json=body,
            )
    except Exception as e:
        return JSONResponse({"error": f"Could not reach the OCR service: {e}"}, 502)
    if resp.status_code != 200:
        detail = ""
        try:
            detail = resp.json().get("error", {}).get("message", "")
        except Exception:
            detail = resp.text[:200]
        return JSONResponse({"error": f"OCR failed ({resp.status_code}): {detail}"}, 502)
    try:
        blocks = resp.json().get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    except Exception:
        return JSONResponse({"error": "Unexpected OCR response format"}, 502)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return JSONResponse({"error": "Couldn't read the receipt — please enter the details manually.", "raw": text[:300]}, 422)
    try:
        data = _json.loads(m.group(0))
    except Exception:
        return JSONResponse({"error": "Couldn't parse the scanned details — please enter manually.", "raw": text[:300]}, 422)
    return {"success": True, "data": _build_scan_result(data)}


@router.get("/api/list")
async def list_expenses(
    request: Request,
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    vehicle: str = "",
    category: str = "",
    subcategory: str = "",
    paid_by: str = "",
    search: str = "",
    sort: str = "",
    sort_dir: str = "asc",
    page: int = 1,
    per_page: int = 25,
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    expenses = get_all_records("Expenses")
    if month:
        # Month filter follows the payment date (ExpenseDate), not the salary "for-month"
        expenses = [e for e in expenses if str(e.get("ExpenseDate", ""))[:7] == month]
    # Drivers only see their own Driver Expense and Deductions entries
    if user.get("role") == "driver":
        driver_name = user.get("driver_name", "")
        expenses = [e for e in expenses if str(e.get("Category", "")) == "Driver Expense" and str(e.get("DriverName", "")) == driver_name]
    if date_from:
        expenses = [e for e in expenses if str(e.get("ExpenseDate", "")) >= date_from]
    if date_to:
        expenses = [e for e in expenses if str(e.get("ExpenseDate", "")) <= date_to]
    from utils.filters import filter_multi
    expenses = filter_multi(expenses, "VehicleNumber", vehicle)
    expenses = filter_multi(expenses, "Category", category)
    expenses = filter_multi(expenses, "SubCategory", subcategory)
    expenses = filter_multi(expenses, "PaidBy", paid_by)
    if search:
        s = search.lower().strip()
        _fields = ("ExpenseID", "Description", "VehicleNumber", "DriverName", "Category",
                   "SubCategory", "PaidBy", "PaymentMode", "Amount", "ExpenseFor", "ForMonth", "ExpenseDate")
        expenses = [e for e in expenses if any(s in str(e.get(f, "")).lower() for f in _fields)]
    expenses.sort(key=lambda x: str(x.get("CreatedDate", "")), reverse=True)
    if sort:
        from utils.sorting import sort_records
        expenses = sort_records(expenses, sort, sort_dir)
    total = len(expenses)
    start = (page - 1) * per_page
    paginated = expenses[start:start + per_page]
    total_amount = sum(float(e.get("Amount", 0) or 0) for e in expenses)
    return {
        "expenses": paginated,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page,
        "total_amount": total_amount,
    }


def _last_working_month(driver: dict) -> str:
    """The month an (inactive) driver last worked — used to attribute advances/expenses
    paid to them after they left, into their correct salary month."""
    exit_date = str(driver.get("ExitDate", "")).strip()
    if len(exit_date) >= 7:
        return exit_date[:7]
    dname = str(driver.get("DriverName", "")).strip()
    months = []
    for a in get_all_records("VehicleAssignments"):
        if str(a.get("DriverName", "")).strip() == dname:
            for k in ("EndDate", "StartDate"):
                v = str(a.get(k, "")).strip()
                if len(v) >= 7:
                    months.append(v[:7])
                    break
    for at in get_all_records("Attendance"):
        if str(at.get("DriverName", "")).strip() == dname:
            v = str(at.get("Date", ""))[:7]
            if len(v) >= 7:
                months.append(v)
    if months:
        return max(months)
    upd = str(driver.get("UpdatedDate", ""))[:7]
    return upd if len(upd) >= 7 else ""


@router.post("/api/add")
async def add_expense(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    # Warn on a possible duplicate: same date + expense-for (Vehicle/Company) + vehicle + amount.
    # Category, sub-category and description are intentionally ignored.
    # Unless the user chose to continue (_force).
    if not data.get("_force"):
        def _n(x):
            return str(x or "").strip().lower()
        def _amt(x):
            try:
                return round(float(x or 0), 2)
            except (ValueError, TypeError):
                return 0.0
        def _utr(x):
            return "".join(str(x or "").split())   # strip all whitespace; '' when none
        new_utr = _utr(data.get("UTR"))
        for e in get_all_records("Expenses"):
            same_core = (_n(e.get("ExpenseDate")) == _n(data.get("ExpenseDate"))
                         and _n(e.get("ExpenseFor")) == _n(data.get("ExpenseFor", "Vehicle Expense"))
                         and _n(e.get("VehicleNumber")) == _n(data.get("VehicleNumber"))
                         and _amt(e.get("Amount")) == _amt(data.get("Amount")))
            # Bonus: a matching UTR/transaction number — only when BOTH entries have one.
            same_utr = bool(new_utr) and _utr(e.get("UTR")) == new_utr
            if same_core or same_utr:
                return {"duplicate": True,
                        "message": ("A matching expense already exists (same UTR / transaction number)."
                                    if same_utr and not same_core
                                    else "A matching expense already exists (same date, type, vehicle and amount)."),
                        "existing": {
                            "ExpenseDate": e.get("ExpenseDate", ""),
                            "ExpenseFor": e.get("ExpenseFor", ""),
                            "VehicleNumber": e.get("VehicleNumber", ""),
                            "DriverName": e.get("DriverName", ""),
                            "Category": e.get("Category", ""),
                            "SubCategory": e.get("SubCategory", ""),
                            "Amount": e.get("Amount", ""),
                            "UTR": e.get("UTR", ""),
                            "Description": e.get("Description", ""),
                            "PaidBy": e.get("PaidBy", ""),
                            "PaymentMode": e.get("PaymentMode", ""),
                        }}
    eid = gen_id("EXP")
    for_month = data.get("ForMonth", "")
    if not for_month:
        for_month = str(data.get("ExpenseDate", ""))[:7]
    # An advance/expense paid to an INACTIVE driver is attributed to their last working month
    dname = str(data.get("DriverName", "")).strip()
    if dname:
        drv = next((d for d in get_all_records("Drivers") if str(d.get("DriverName", "")).strip() == dname), None)
        if drv and str(drv.get("Status", "Active")).strip().lower() == "inactive":
            lwm = _last_working_month(drv)
            if lwm:
                for_month = lwm
    from services.sheets_service import build_row
    vals = {**data, "ExpenseID": eid, "ForMonth": for_month, "ExpenseFor": data.get("ExpenseFor", "Vehicle Expense"), "PaymentMode": data.get("PaymentMode", "Cash"), "CreatedDate": now_str()}
    row = build_row("Expenses", vals)
    append_row("Expenses", row)
    add_audit_log("CREATE", "Expenses", eid, f"Expense ₹{data.get('Amount',0)} added for {data.get('VehicleNumber','')}", user["email"])
    return {"success": True, "expense_id": eid}


@router.put("/api/{expense_id}")
async def update_expense(request: Request, expense_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("Expenses", expense_id)
    if not result:
        return JSONResponse({"error": "Expense not found"}, 404)
    row_num, existing = result
    for_month = data.get("ForMonth", "")
    if not for_month:
        for_month = existing.get("ForMonth", str(data.get("ExpenseDate", ""))[:7])
    from services.sheets_service import build_row
    vals = {**existing, **data, "ExpenseID": expense_id, "ForMonth": for_month, "ExpenseFor": data.get("ExpenseFor", "Vehicle Expense"), "PaymentMode": data.get("PaymentMode", "Cash"), "CreatedDate": existing.get("CreatedDate", now_str()), "UpdatedDate": now_str()}
    row = build_row("Expenses", vals)
    update_row("Expenses", row_num, row)
    add_audit_log("UPDATE", "Expenses", expense_id, f"Expense updated to ₹{data.get('Amount',0)}", user["email"])
    return {"success": True}


@router.delete("/api/{expense_id}")
async def delete_expense_api(request: Request, expense_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("Expenses", expense_id)
    if not result:
        return JSONResponse({"error": "Expense not found"}, 404)
    row_num, record = result
    delete_row("Expenses", row_num)
    add_audit_log("DELETE", "Expenses", expense_id, f"Expense ₹{record.get('Amount',0)} deleted", user["email"])
    return {"success": True}


@router.get("/api/export/excel")
async def export_excel(
    request: Request,
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    vehicle: str = "",
    category: str = "",
    subcategory: str = "",
    paid_by: str = "",
    search: str = "",
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    expenses = _filter_expenses(get_all_records("Expenses"), month, date_from, date_to,
                                vehicle, category, subcategory, paid_by, search)
    from utils.exports import to_numeric_df, filtered_filename
    df = to_numeric_df(expenses, ["Amount"])
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    buf.seek(0)
    fname = filtered_filename("expenses", month=month, date_from=date_from, date_to=date_to,
                              vehicle=vehicle, category=category, subcategory=subcategory,
                              paid_by=paid_by, search=search) + ".xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@router.get("/api/export/pdf")
async def export_pdf(
    request: Request,
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    vehicle: str = "",
    category: str = "",
    subcategory: str = "",
    paid_by: str = "",
    search: str = "",
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    expenses = _filter_expenses(get_all_records("Expenses"), month, date_from, date_to,
                                vehicle, category, subcategory, paid_by, search)
    def safe(v, limit=30):
        return str(v or "").encode("ascii", "ignore").decode("ascii")[:limit]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4))
    styles = getSampleStyleSheet()
    elements = [Paragraph("Vigneshwara Enterprises - Expense Report", styles["Title"]), Spacer(1, 20)]
    header = ["Date", "Vehicle", "Driver", "Category", "SubCategory", "Description", "Amount", "Mode"]
    data = [header]
    total = 0
    for e in expenses:
        amt = float(e.get("Amount", 0) or 0)
        total += amt
        data.append([
            safe(e.get("ExpenseDate")),
            safe(e.get("VehicleNumber")),
            safe(e.get("DriverName")),
            safe(e.get("Category")),
            safe(e.get("SubCategory")),
            safe(e.get("Description")),
            f"Rs.{amt:,.0f}",
            safe(e.get("PaymentMode")),
        ])
    data.append(["", "", "", "", "", "Total", f"Rs.{total:,.0f}", ""])
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#FFD54F")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FFF9C4")),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#FFFDE7")]),
    ]))
    elements.append(table)
    doc.build(elements)
    buf.seek(0)
    from utils.exports import filtered_filename
    fname = filtered_filename("expenses", month=month, date_from=date_from, date_to=date_to,
                              vehicle=vehicle, category=category, subcategory=subcategory,
                              paid_by=paid_by, search=search) + ".pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )
