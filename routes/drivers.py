from fastapi import APIRouter, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse
from services.sheets_service import (
    get_all_records, find_row_by_id, append_row, update_row, delete_row,
    gen_id, now_str, add_audit_log, invalidate_cache,
)
from services.db import execute as _db_execute
from services.drive_service import upload_file
from utils.templates import templates

router = APIRouter(prefix="/drivers", tags=["drivers"])


def get_user(request: Request):
    return request.session.get("user")


def _sync_user_access(email: str, name: str, emp_type: str, access_type: str):
    if not email or not email.strip():
        return
    email = email.strip().lower()
    emp_type_norm = str(emp_type or "").strip().lower()
    if emp_type_norm == "employee" and access_type:
        users = get_all_records("Users")
        for idx, u in enumerate(users):
            if str(u.get("Email", "")).strip().lower() == email:
                from services.sheets_service import SHEET_HEADERS
                headers = SHEET_HEADERS["Users"]
                row_data = [str(u.get(h, "")) for h in headers]
                row_data[headers.index("Name")] = name
                row_data[headers.index("Role")] = access_type
                row_data[headers.index("Status")] = "Active"
                row_data[headers.index("UpdatedDate")] = now_str()
                update_row("Users", idx + 2, row_data)
                return
        append_row("Users", [gen_id("USR"), email, name, access_type, "Active", now_str(), now_str()])
    elif emp_type_norm == "driver":
        users = get_all_records("Users")
        for idx, u in enumerate(users):
            if str(u.get("Email", "")).strip().lower() == email:
                from services.sheets_service import SHEET_HEADERS
                headers = SHEET_HEADERS["Users"]
                row_data = [str(u.get(h, "")) for h in headers]
                row_data[headers.index("Status")] = "Inactive"
                row_data[headers.index("UpdatedDate")] = now_str()
                update_row("Users", idx + 2, row_data)
                return


@router.get("")
async def drivers_page(request: Request):
    user = get_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="drivers.html", context={"user": user})


@router.get("/api/list")
async def list_drivers(request: Request, active_only: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    drivers = get_all_records("Drivers")
    if active_only in ("1", "true", "yes"):
        drivers = [d for d in drivers if str(d.get("Status", "Active")).strip().lower() != "inactive"]
    drivers.sort(key=lambda d: str(d.get("AssignedVehicle", "") or "ZZZ"))
    return {"drivers": drivers}


@router.get("/api/salaries")
async def salaries_api(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    drivers = get_all_records("Drivers")
    expenses = get_all_records("Expenses")
    incentives = get_all_records("Incentives")
    result = []
    for d in drivers:
        status = str(d.get("Status", "Active")).strip().lower()
        exit_month = str(d.get("ExitDate", ""))[:7]
        # An inactive (exited) driver still worked the months up to & including the one
        # they left, so keep them visible for those months; only hide them for a month
        # AFTER their exit. With no month filter (all-time view) always show them.
        if status == "inactive" and month and (not exit_month or month > exit_month):
            continue
        if str(d.get("EmployeeType", "Driver")).strip().lower() != "driver":
            continue
        did = d.get("DriverID", "")
        name = str(d.get("DriverName", "")).strip()
        name_l = name.lower()
        profile_salary = float(d.get("Salary", 0) or 0)
        # Only Driver Expense category counts for salary calculation.
        # Match driver name case-insensitively so a casing/spacing slip in an expense
        # row doesn't silently drop it from the salary calc.
        drv_expenses = [e for e in expenses if str(e.get("DriverName", "")).strip().lower() == name_l and str(e.get("Category", "")) == "Driver Expense"]
        if month:
            drv_expenses = [e for e in drv_expenses if (e.get("ForMonth") or str(e.get("ExpenseDate", ""))[:7]) == month]
        salary_paid = sum(float(e.get("Amount", 0) or 0) for e in drv_expenses if e.get("SubCategory") == "Salary")
        advance = sum(float(e.get("Amount", 0) or 0) for e in drv_expenses if e.get("SubCategory") == "Advance")
        meals = sum(float(e.get("Amount", 0) or 0) for e in drv_expenses if e.get("SubCategory") == "Meals")
        deductions = sum(float(e.get("Amount", 0) or 0) for e in drv_expenses if e.get("SubCategory") == "Deductions")
        other = sum(float(e.get("Amount", 0) or 0) for e in drv_expenses if e.get("SubCategory") not in ("Salary", "Advance", "Meals", "Deductions"))
        incentive_row = None
        if month:
            incentive_row = next((i for i in incentives if str(i.get("DriverID", "")) == did and str(i.get("ForMonth", "")) == month), None)
        incentive = float(incentive_row.get("Amount", 0) or 0) if incentive_row else 0.0
        net_payable = profile_salary + incentive - salary_paid - advance - meals - deductions - other
        result.append({
            "DriverID": did,
            "DriverName": name,
            "EmployeeType": d.get("EmployeeType", "Driver"),
            "AssignedVehicle": d.get("AssignedVehicle", ""),
            "ProfileSalary": profile_salary,
            "SalaryPaid": salary_paid,
            "Advance": advance,
            "Meals": meals,
            "Deductions": deductions,
            "Other": other,
            "Incentive": incentive,
            "IncentiveID": incentive_row.get("IncentiveID", "") if incentive_row else "",
            "NetPayable": net_payable,
        })
    result.sort(key=lambda x: x["DriverName"])
    totals = {
        "ProfileSalary": sum(r["ProfileSalary"] for r in result),
        "SalaryPaid": sum(r["SalaryPaid"] for r in result),
        "Advance": sum(r["Advance"] for r in result),
        "Meals": sum(r["Meals"] for r in result),
        "Deductions": sum(r["Deductions"] for r in result),
        "Other": sum(r["Other"] for r in result),
        "Incentive": sum(r["Incentive"] for r in result),
        "NetPayable": sum(r["NetPayable"] for r in result),
    }
    return {"salaries": result, "totals": totals, "month": month}


def _overlap_days(start_str, end_str, month_start, month_end):
    """Days an assignment [start, end] overlaps the month (inclusive). Blank end = ongoing."""
    from datetime import datetime
    try:
        s = datetime.strptime(str(start_str)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        s = month_start
    if str(end_str).strip():
        try:
            e = datetime.strptime(str(end_str)[:10], "%Y-%m-%d").date()
        except (ValueError, TypeError):
            e = month_end
    else:
        e = month_end
    lo = max(s, month_start)
    hi = min(e, month_end)
    return (hi - lo).days + 1 if hi >= lo else 0


@router.get("/api/vehicle-salaries")
async def vehicle_salaries_api(request: Request, month: str = ""):
    """Vehicle-wise salary: each vehicle's monthly salary is split across the drivers who
    worked it during the month, pro-rated by their assignment days (salary / calendar days)."""
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    import calendar
    from datetime import datetime, date
    from collections import defaultdict
    if not month:
        month = now_str()[:7]  # IST, not server-local
    y, m = int(month[:4]), int(month[5:7])
    dim = calendar.monthrange(y, m)[1]
    month_days = [date(y, m, dd).strftime("%Y-%m-%d") for dd in range(1, dim + 1)]

    vehicles = get_all_records("Vehicles")
    assignments = get_all_records("VehicleAssignments")
    drivers = get_all_records("Drivers")
    expenses = get_all_records("Expenses")
    incentives = get_all_records("Incentives")
    driver_by_name = {str(d.get("DriverName", "")).strip(): d for d in drivers}

    # Month-effective vehicle salary: a salary set for month M applies to M and every
    # month AFTER it (until a later change). Earlier months keep their own value, so
    # editing a salary never changes previous months.
    _sal_over = defaultdict(list)  # VehicleID -> [(EffectiveMonth, MonthlySalary)]
    for _s in get_all_records("VehicleSalaries"):
        _vid = str(_s.get("VehicleID", "")).strip()
        _em = str(_s.get("EffectiveMonth", "")).strip()
        if _vid and _em:
            _sal_over[_vid].append((_em, float(_s.get("MonthlySalary", 0) or 0)))

    def _eff_salary(v):
        applicable = [(em, amt) for em, amt in _sal_over.get(str(v.get("VehicleID", "")).strip(), []) if em <= month]
        if applicable:
            applicable.sort(key=lambda x: x[0])
            return applicable[-1][1]
        return float(v.get("MonthlySalary", 0) or 0)
    seen_driver = set()  # so a driver's deductions/incentive are counted once even across vehicles

    # Classify assignments: single-day (Start==End) are per-day overrides that take
    # precedence; everything else is a normal date range. Overrides also mark the
    # driver "busy" that day so they aren't double-counted on their usual vehicle.
    override_map = {}                 # (vehicle_number, 'YYYY-MM-DD') -> driver
    overridden_by_day = defaultdict(set)
    ranges_by_vehicle = defaultdict(list)
    for a in assignments:
        vn = str(a.get("VehicleNumber", "")).strip()
        drv = str(a.get("DriverName", "")).strip()
        s, e = str(a.get("StartDate", ""))[:10], str(a.get("EndDate", ""))[:10]
        if s and e and s == e:
            override_map[(vn, s)] = drv
            overridden_by_day[s].add(drv)
        else:
            ranges_by_vehicle[vn].append((drv, s, e))

    # attendance: a Half Day pays 0.5, Absent pays 0, anything else (or no record) pays 1
    att_status = {}   # (driver_id, 'YYYY-MM-DD') -> status
    for a in get_all_records("Attendance"):
        if str(a.get("Date", ""))[:7] == month:
            att_status[(str(a.get("DriverID", "")), str(a.get("Date", ""))[:10])] = str(a.get("Status", ""))

    rows = []
    for v in vehicles:
        vsal = _eff_salary(v)
        if vsal <= 0:
            continue
        vid, vnum = v.get("VehicleID", ""), str(v.get("VehicleNumber", "")).strip()
        per_day = vsal / dim
        default_driver = str(v.get("DefaultDriver", "")).strip()
        vranges = ranges_by_vehicle.get(vnum, [])
        # If the vehicle's standing (default) driver has a dated assignment on THIS
        # vehicle that BEGINS during this month (and isn't already active on day 1),
        # the standing-driver fallback must not pay them for the days before that
        # start. So "assigned from the 15th" is paid from the 15th, not the whole
        # month. A driver already active at month start, or whose only ranges are in
        # other months, is unaffected (fallback still covers the whole month).
        dd_start_cap = None
        if default_driver:
            _dd = [(s, e) for (dn, s, e) in vranges if dn == default_driver and s]
            if _dd:
                _first, _last = month_days[0], month_days[-1]
                _active_at_start = any(s <= _first and (not e or e >= _first) for s, e in _dd)
                if not _active_at_start:
                    _starts = [s for s, e in _dd if _first <= s <= _last]
                    if _starts:
                        dd_start_cap = min(_starts)
        # day-by-day: who drove this vehicle each day of the month, weighted by attendance
        assigned_days = defaultdict(int)     # calendar days on the vehicle
        eff_days = defaultdict(float)        # paid days (half=0.5, absent=0)
        half_ct = defaultdict(int)
        absent_ct = defaultdict(int)
        for dstr in month_days:
            drv_of_day = None
            if (vnum, dstr) in override_map:
                drv_of_day = override_map[(vnum, dstr)]
            else:
                # Ranges covering this day; on overlap the MOST RECENT assignment
                # (latest StartDate) wins, instead of whichever row came first.
                covers = [(s, dname) for (dname, s, e) in vranges
                          if s and s <= dstr and (not e or e >= dstr)]
                if covers:
                    covers.sort(key=lambda c: c[0])
                    cover = covers[-1][1]
                    if cover not in overridden_by_day.get(dstr, ()):  # not covering elsewhere that day
                        drv_of_day = cover
                elif default_driver and not (dd_start_cap and dstr < dd_start_cap):
                    # No range covers this day -> the vehicle's standing (default)
                    # driver gets it, so the monthly salary is never left unattributed.
                    # Exception: days before the standing driver's own mid-month start
                    # (dd_start_cap) stay unattributed, so pay begins on the start date.
                    if default_driver not in overridden_by_day.get(dstr, ()):
                        drv_of_day = default_driver
            if drv_of_day:
                assigned_days[drv_of_day] += 1
                did_d = driver_by_name.get(drv_of_day, {}).get("DriverID", "")
                st = att_status.get((did_d, dstr), "")
                if st == "Absent":
                    absent_ct[drv_of_day] += 1
                elif st == "Half Day":
                    half_ct[drv_of_day] += 1
                    eff_days[drv_of_day] += 0.5
                else:
                    eff_days[drv_of_day] += 1.0
        periods = [(dname, "", assigned_days[dname], eff_days[dname], half_ct[dname], absent_ct[dname]) for dname in assigned_days]
        for dname, did, days, effdays, halfdays, absentdays in periods:
            gross = round(effdays * per_day, 2)
            drv = driver_by_name.get(dname, {})
            did = did or drv.get("DriverID", "")
            first = dname not in seen_driver
            seen_driver.add(dname)
            drv_exp = [e for e in expenses
                       if str(e.get("DriverName", "")).strip().lower() == dname.lower()
                       and str(e.get("Category", "")) == "Driver Expense"
                       and (e.get("ForMonth") or str(e.get("ExpenseDate", ""))[:7]) == month]
            def s(sub):
                return sum(float(e.get("Amount", 0) or 0) for e in drv_exp if e.get("SubCategory") == sub) if first else 0.0
            salary_paid, advance, meals, deductions = s("Salary"), s("Advance"), s("Meals"), s("Deductions")
            other = (sum(float(e.get("Amount", 0) or 0) for e in drv_exp
                         if e.get("SubCategory") not in ("Salary", "Advance", "Meals", "Deductions")) if first else 0.0)
            inc_row = next((i for i in incentives if str(i.get("DriverID", "")) == str(did) and str(i.get("ForMonth", "")) == month), None) if (first and did) else None
            incentive = float(inc_row.get("Amount", 0) or 0) if inc_row else 0.0
            net = gross + incentive - salary_paid - advance - meals - deductions - other
            rows.append({
                "VehicleNumber": vnum, "VehicleID": vid, "VehicleSalary": vsal, "PerDay": round(per_day, 2),
                "VehicleStatus": v.get("VehicleStatus", "") or "Active",
                "DriverName": dname or "Unassigned", "DriverID": did,
                "Days": days,  # calendar days on the vehicle
                "EffectiveDays": round(effdays, 2), "HalfDays": halfdays, "AbsentDays": absentdays,
                "DriverStatus": (drv.get("Status", "") or ("Active" if drv else "")),
                "IncentiveEditable": bool(first and did),
                "Gross": gross, "Incentive": incentive, "SalaryPaid": salary_paid,
                "Advance": advance, "Meals": meals, "Deductions": deductions, "Other": other,
                "NetPayable": round(net, 2),
            })
    rows.sort(key=lambda x: (x["DriverName"] or "zzz", x["VehicleNumber"]))
    keys = ["VehicleSalary", "Gross", "Incentive", "SalaryPaid", "Advance", "Meals", "Deductions", "Other", "NetPayable"]
    totals = {k: sum(r[k] for r in rows) for k in keys}
    totals["VehicleSalary"] = sum({r["VehicleNumber"]: r["VehicleSalary"] for r in rows}.values())  # count each vehicle once
    return {"rows": rows, "totals": totals, "month": month, "days_in_month": dim}


@router.post("/api/incentive")
async def set_incentive(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    driver_id = str(data.get("DriverID", "")).strip()
    for_month = str(data.get("ForMonth", "")).strip()
    amount = data.get("Amount", 0)
    if not driver_id or not for_month:
        return JSONResponse({"error": "DriverID and ForMonth required"}, 400)
    drivers = get_all_records("Drivers")
    driver = next((d for d in drivers if str(d.get("DriverID", "")) == driver_id), None)
    driver_name = driver.get("DriverName", "") if driver else ""
    incentives = get_all_records("Incentives")
    existing = None
    for idx, i in enumerate(incentives):
        if str(i.get("DriverID", "")) == driver_id and str(i.get("ForMonth", "")) == for_month:
            existing = (idx, i)
            break
    from services.sheets_service import SHEET_HEADERS
    headers = SHEET_HEADERS["Incentives"]
    if existing:
        idx, i = existing
        row_data = [str(i.get(h, "")) for h in headers]
        row_data[headers.index("Amount")] = str(amount)
        row_data[headers.index("Description")] = data.get("Description", i.get("Description", ""))
        row_data[headers.index("EnteredBy")] = user.get("email", "")
        row_data[headers.index("UpdatedDate")] = now_str()
        update_row("Incentives", idx + 2, row_data)
        iid = i.get("IncentiveID", "")
    else:
        iid = gen_id("INC")
        row = [iid, driver_id, driver_name, for_month, amount,
               data.get("Description", ""), user.get("email", ""), now_str(), now_str()]
        append_row("Incentives", row)
    add_audit_log("UPDATE", "Incentives", iid, f"Incentive ₹{amount} set for {driver_name} ({for_month})", user["email"])
    return {"success": True, "incentive_id": iid}


@router.get("/api/vehicle-salaries/export")
async def export_vehicle_salaries_excel(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    import io
    body = await vehicle_salaries_api(request, month)
    rows = body["rows"]
    from utils.exports import to_numeric_df
    cols = ["DriverName", "VehicleNumber", "VehicleSalary", "PerDay", "Days", "EffectiveDays", "HalfDays", "AbsentDays",
            "Gross", "Incentive", "SalaryPaid", "Advance", "Meals", "Deductions", "Other", "NetPayable"]
    data = [{c: r.get(c, "") for c in cols} for r in rows]
    df = to_numeric_df(data or [{c: "" for c in cols}],
                       ["VehicleSalary", "PerDay", "Days", "EffectiveDays", "HalfDays", "AbsentDays", "Gross", "Incentive", "SalaryPaid",
                        "Advance", "Meals", "Deductions", "Other", "NetPayable"])[cols]
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl", sheet_name=f"Salaries {month or 'All'}")
    buf.seek(0)
    from fastapi.responses import StreamingResponse
    from utils.exports import filtered_filename
    fname = filtered_filename("vehicle_salaries", month=month) + ".xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@router.get("/api/salaries/export")
async def export_salaries_excel(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    import io
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    except ImportError:
        return JSONResponse({"error": "openpyxl not installed"}, 500)
    body = await salaries_api(request, month)
    rows = body["salaries"]
    totals = body["totals"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Salaries {month or 'All'}"
    header_font = Font(bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill(start_color="D4A017", end_color="D4A017", fill_type="solid")
    thin_border = Border(left=Side(style="thin"), right=Side(style="thin"), top=Side(style="thin"), bottom=Side(style="thin"))
    total_font = Font(bold=True, size=11)
    currency_fmt = '#,##0'
    ws.merge_cells("A1:L1")
    ws["A1"] = f"Salary Report — {month or 'All Months'}"
    ws["A1"].font = Font(bold=True, size=14)
    ws["A1"].alignment = Alignment(horizontal="center")
    headers = ["#", "Name", "Type", "Vehicle", "Salary", "Incentive", "Paid", "Advance", "Meals", "Deductions", "Other", "Net Payable"]
    for col, h in enumerate(headers, 1):
        cell = ws.cell(row=3, column=col, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")
        cell.border = thin_border
    for i, r in enumerate(rows):
        row_num = i + 4
        ws.cell(row=row_num, column=1, value=i+1).border = thin_border
        ws.cell(row=row_num, column=2, value=r["DriverName"]).border = thin_border
        ws.cell(row=row_num, column=3, value=r["EmployeeType"]).border = thin_border
        ws.cell(row=row_num, column=4, value=r["AssignedVehicle"]).border = thin_border
        for col, key in [(5, "ProfileSalary"), (6, "Incentive"), (7, "SalaryPaid"), (8, "Advance"), (9, "Meals"), (10, "Deductions"), (11, "Other"), (12, "NetPayable")]:
            cell = ws.cell(row=row_num, column=col, value=r[key])
            cell.number_format = currency_fmt
            cell.border = thin_border
    total_row = len(rows) + 4
    ws.cell(row=total_row, column=1, value="").border = thin_border
    ws.cell(row=total_row, column=2, value="TOTAL").font = total_font
    ws.cell(row=total_row, column=2).border = thin_border
    ws.cell(row=total_row, column=3, value="").border = thin_border
    ws.cell(row=total_row, column=4, value="").border = thin_border
    for col, key in [(5, "ProfileSalary"), (6, "Incentive"), (7, "SalaryPaid"), (8, "Advance"), (9, "Meals"), (10, "Deductions"), (11, "Other"), (12, "NetPayable")]:
        cell = ws.cell(row=total_row, column=col, value=totals[key])
        cell.number_format = currency_fmt
        cell.font = total_font
        cell.border = thin_border
    ws.column_dimensions["A"].width = 5
    ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 12
    ws.column_dimensions["D"].width = 16
    for c in ["E", "F", "G", "H", "I", "J", "K", "L"]:
        ws.column_dimensions[c].width = 14
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    from fastapi.responses import StreamingResponse
    from utils.exports import filtered_filename
    filename = filtered_filename("salaries", month=month) + ".xlsx"
    return StreamingResponse(buf, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename={filename}'})


@router.get("/api/{driver_id}")
async def get_driver(request: Request, driver_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("Drivers", driver_id)
    if not result:
        return JSONResponse({"error": "Driver not found"}, 404)
    _, record = result
    from services.db import execute as db_exec
    db_exec("CREATE TABLE IF NOT EXISTS document_files (doc_id TEXT PRIMARY KEY, entity_type TEXT, entity_id TEXT, doc_type TEXT, file_name TEXT, mime_type TEXT, file_data BYTEA, uploaded_by TEXT, uploaded_date TEXT)")
    driver_docs = db_exec("SELECT doc_id, entity_type, entity_id, doc_type, file_name, mime_type, uploaded_date FROM document_files WHERE entity_type='Driver' AND entity_id=%s ORDER BY uploaded_date DESC", [driver_id], fetch=True) or []
    driver_docs = [dict(d) for d in driver_docs]
    expenses = get_all_records("Expenses")
    driver_expenses = [e for e in expenses if str(e.get("DriverName", "")) == str(record.get("DriverName", "")) and str(e.get("Category", "")) == "Driver Expense"]
    return {"driver": record, "documents": driver_docs, "expenses": driver_expenses}


@router.post("/api/add")
async def add_driver(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    drivers = get_all_records("Drivers")
    lic = str(data.get("DrivingLicenseNumber", "")).strip().upper()
    if lic:
        for d in drivers:
            if str(d.get("DrivingLicenseNumber", "")).strip().upper() == lic:
                return JSONResponse({"error": "Driving license number already exists"}, 400)
    did = gen_id("DRV")
    from services.sheets_service import SHEET_HEADERS
    headers = SHEET_HEADERS["Drivers"]
    vals = {
        "DriverID": did,
        "EmployeeType": data.get("EmployeeType", "Driver"),
        "DriverName": data.get("DriverName", ""),
        "Email": data.get("Email", ""),
        "MobileNumber": data.get("MobileNumber", ""),
        "EmergencyContact": data.get("EmergencyContact", ""),
        "Address": data.get("Address", ""),
        "AadhaarNumber": data.get("AadhaarNumber", ""),
        "DrivingLicenseNumber": data.get("DrivingLicenseNumber", ""),
        "LicenseExpiryDate": data.get("LicenseExpiryDate", ""),
        "BankName": data.get("BankName", ""),
        "AccountNumber": data.get("AccountNumber", ""),
        "IFSCCode": data.get("IFSCCode", ""),
        "Salary": data.get("Salary", ""),
        "JoiningDate": data.get("JoiningDate", ""),
        "Status": data.get("Status", "Active"),
        "ExitDate": data.get("ExitDate", ""),
        "AssignedVehicle": data.get("AssignedVehicle", ""),
        "CreatedDate": now_str(),
        "UpdatedDate": now_str(),
    }
    row = [vals.get(h, "") for h in headers]
    append_row("Drivers", row)
    new_vehicle = str(data.get("AssignedVehicle", "")).strip()
    if new_vehicle:
        from services.sheets_service import SHEET_HEADERS
        vehicles = get_all_records("Vehicles")
        veh_headers = SHEET_HEADERS["Vehicles"]
        drv_idx = veh_headers.index("DefaultDriver")
        veh_updated_idx = veh_headers.index("UpdatedDate")
        for idx, v in enumerate(vehicles):
            if str(v.get("VehicleNumber", "")).strip() == new_vehicle:
                veh_row = [v.get(h, "") for h in veh_headers]
                veh_row[drv_idx] = data.get("DriverName", "")
                veh_row[veh_updated_idx] = now_str()
                update_row("Vehicles", idx + 2, veh_row)
                break
    _sync_user_access(data.get("Email", ""), data.get("DriverName", ""), data.get("EmployeeType", "Driver"), data.get("AccessType", "viewer"))
    try:
        from routes.vehicles import reconcile_driver_vehicle
        reconcile_driver_vehicle()
    except Exception:
        pass
    add_audit_log("CREATE", "Drivers", did, f"{data.get('EmployeeType','Driver')} {data.get('DriverName','')} added", user["email"])
    return {"success": True, "driver_id": did}


@router.put("/api/{driver_id}")
async def update_driver(request: Request, driver_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("Drivers", driver_id)
    if not result:
        return JSONResponse({"error": "Driver not found"}, 404)
    row_num, existing = result
    lic = str(data.get("DrivingLicenseNumber", "")).strip().upper()
    if lic:
        drivers = get_all_records("Drivers")
        for d in drivers:
            if str(d.get("DrivingLicenseNumber", "")).strip().upper() == lic and str(d.get("DriverID", "")) != driver_id:
                return JSONResponse({"error": "Driving license number already exists"}, 400)
    from services.sheets_service import SHEET_HEADERS
    headers = SHEET_HEADERS["Drivers"]
    exit_date = str(data.get("ExitDate", existing.get("ExitDate", ""))).strip()
    status = "Inactive" if exit_date else data.get("Status", existing.get("Status", "Active"))
    vals = {
        "DriverID": driver_id,
        "EmployeeType": data.get("EmployeeType", existing.get("EmployeeType", "Driver")),
        "DriverName": data.get("DriverName", ""),
        "Email": data.get("Email", existing.get("Email", "")),
        "MobileNumber": data.get("MobileNumber", ""),
        "EmergencyContact": data.get("EmergencyContact", ""),
        "Address": data.get("Address", ""),
        "AadhaarNumber": data.get("AadhaarNumber", ""),
        "DrivingLicenseNumber": data.get("DrivingLicenseNumber", ""),
        "LicenseExpiryDate": data.get("LicenseExpiryDate", ""),
        "BankName": data.get("BankName", ""),
        "AccountNumber": data.get("AccountNumber", ""),
        "IFSCCode": data.get("IFSCCode", ""),
        "Salary": data.get("Salary", ""),
        "JoiningDate": data.get("JoiningDate", ""),
        "Status": status,
        "ExitDate": exit_date,
        "AssignedVehicle": data.get("AssignedVehicle", ""),
        "CreatedDate": existing.get("CreatedDate", now_str()),
        "UpdatedDate": now_str(),
    }
    row = [vals.get(h, "") for h in headers]
    update_row("Drivers", row_num, row)

    # Rename cascade: if the driver's name changed, update it everywhere it's stored as text
    old_name = str(existing.get("DriverName", "")).strip()
    new_name = str(data.get("DriverName", "")).strip()
    if old_name and new_name and old_name != new_name:
        for tbl in ("Expenses", "FuelEntries", "Attendance", "Incentives", "Income", "VehicleAssignments"):
            try:
                _db_execute(f'UPDATE "{tbl}" SET "DriverName"=%s WHERE "DriverName"=%s', [new_name, old_name])
            except Exception:
                pass
        try:
            _db_execute('UPDATE "Vehicles" SET "DefaultDriver"=%s WHERE "DefaultDriver"=%s', [new_name, old_name])
        except Exception:
            pass
        invalidate_cache()

    old_vehicle = str(existing.get("AssignedVehicle", "")).strip()
    new_vehicle = str(data.get("AssignedVehicle", "")).strip()
    driver_name = new_name
    if old_vehicle != new_vehicle:
        from services.sheets_service import SHEET_HEADERS
        vehicles = get_all_records("Vehicles")
        veh_headers = SHEET_HEADERS["Vehicles"]
        drv_idx = veh_headers.index("DefaultDriver")
        veh_updated_idx = veh_headers.index("UpdatedDate")
        if old_vehicle:
            for idx, v in enumerate(vehicles):
                if str(v.get("VehicleNumber", "")).strip() == old_vehicle and str(v.get("DefaultDriver", "")).strip() == driver_name:
                    veh_row = [v.get(h, "") for h in veh_headers]
                    veh_row[drv_idx] = ""
                    veh_row[veh_updated_idx] = now_str()
                    update_row("Vehicles", idx + 2, veh_row)
                    break
        if new_vehicle:
            for idx, v in enumerate(vehicles):
                if str(v.get("VehicleNumber", "")).strip() == new_vehicle:
                    veh_row = [v.get(h, "") for h in veh_headers]
                    veh_row[drv_idx] = driver_name
                    veh_row[veh_updated_idx] = now_str()
                    update_row("Vehicles", idx + 2, veh_row)
                    break
    _sync_user_access(data.get("Email", existing.get("Email", "")), data.get("DriverName", ""), data.get("EmployeeType", existing.get("EmployeeType", "Driver")), data.get("AccessType", "viewer"))
    # keep driver<->vehicle consistent (an inactive driver holds no vehicle; no one drives two)
    try:
        from routes.vehicles import reconcile_driver_vehicle
        reconcile_driver_vehicle()
    except Exception:
        pass
    add_audit_log("UPDATE", "Drivers", driver_id, f"{data.get('EmployeeType','Driver')} {data.get('DriverName','')} updated", user["email"])
    return {"success": True}


@router.delete("/api/{driver_id}")
async def delete_driver_api(request: Request, driver_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("Drivers", driver_id)
    if not result:
        return JSONResponse({"error": "Driver not found"}, 404)
    row_num, record = result
    delete_row("Drivers", row_num)
    add_audit_log("DELETE", "Drivers", driver_id, f"Driver {record.get('DriverName','')} deleted", user["email"])
    return {"success": True}


@router.post("/api/{driver_id}/upload")
async def upload_driver_doc(
    request: Request,
    driver_id: str,
    doc_type: str = Form(...),
    file: UploadFile = File(...),
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    content = await file.read()
    doc_id = gen_id("DOC")
    mime = file.content_type or "application/octet-stream"
    from services.db import execute as db_exec
    db_exec("CREATE TABLE IF NOT EXISTS document_files (doc_id TEXT PRIMARY KEY, entity_type TEXT, entity_id TEXT, doc_type TEXT, file_name TEXT, mime_type TEXT, file_data BYTEA, uploaded_by TEXT, uploaded_date TEXT)")
    db_exec("INSERT INTO document_files (doc_id,entity_type,entity_id,doc_type,file_name,mime_type,file_data,uploaded_by,uploaded_date) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [doc_id, "Driver", driver_id, doc_type, file.filename, mime, content, user["email"], now_str()])
    add_audit_log("UPLOAD", "Documents", doc_id, f"Uploaded {doc_type} for driver {driver_id}", user["email"])
    return {"success": True, "doc_id": doc_id}


@router.get("/salaries")
async def salaries_page(request: Request):
    user = get_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="salaries.html", context={"user": user})


@router.get("/details/{driver_id}")
async def driver_details_page(request: Request, driver_id: str):
    user = get_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="driver_details.html", context={"user": user, "driver_id": driver_id})
