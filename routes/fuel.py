from fastapi import APIRouter, Request, File, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
import pandas as pd
import io
from services.sheets_service import (
    get_all_records, find_row_by_id, append_row, update_row, delete_row,
    gen_id, now_str, today_str, add_audit_log,
)
from utils.templates import templates
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo
_IST = ZoneInfo("Asia/Kolkata")

router = APIRouter(prefix="/fuel", tags=["fuel"])


def get_user(request: Request):
    return request.session.get("user")


@router.get("")
async def fuel_page(request: Request):
    user = get_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="fuel.html", context={"user": user})


def _match_vehicle_number(scanned: str) -> str:
    """Map a scanned (often partial, e.g. '5749') vehicle number to a full
    registered VehicleNumber. Returns '' if no confident match."""
    if not scanned:
        return ""
    import re
    norm = lambda s: re.sub(r"[^A-Z0-9]", "", str(s).upper())
    s = norm(scanned)
    if not s:
        return ""
    vehicles = [str(v.get("VehicleNumber", "")) for v in get_all_records("Vehicles") if v.get("VehicleNumber")]
    # 1) exact normalized match
    for v in vehicles:
        if norm(v) == s:
            return v
    # 2) scanned is a suffix/substring of a full number, or vice-versa
    cands = [v for v in vehicles if s in norm(v) or norm(v).endswith(s)]
    if len(cands) == 1:
        return cands[0]
    # 3) match on the trailing digit block (receipts often print only digits)
    sd = re.sub(r"\D", "", s)
    if sd:
        digmatch = [v for v in vehicles if re.sub(r"\D", "", norm(v)).endswith(sd) or sd in re.sub(r"\D", "", norm(v))]
        if len(digmatch) == 1:
            return digmatch[0]
    return ""


@router.post("/api/scan")
async def scan_receipt(request: Request, file: UploadFile | None = File(None), odometer: UploadFile | None = File(None)):
    """Read a fuel-receipt photo (or a vehicle odometer/dashboard photo) with AI
    vision and return extracted fields for the user to review before saving.
    Two-step flow like the driver app: scan the bill (`file`), then the odometer
    (`odometer`). Does NOT create any entry."""
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from config import settings
    if not settings.ANTHROPIC_API_KEY:
        return JSONResponse({"error": "Receipt scanning isn't configured yet. Add ANTHROPIC_API_KEY to the server environment."}, 400)
    import base64, json as _json, httpx, re
    # Collect whatever photos were sent: the bill (`file`) and/or the odometer (`odometer`).
    # The usual flow sends BOTH at once (bill first, odometer second) in a single request.
    async def _prep(up):
        content = await up.read()
        if not content:
            return None, "Empty file"
        m = (up.content_type or "image/jpeg").lower()
        if "pdf" in m:
            return None, "Please upload a photo/image (JPG/PNG), not a PDF."
        if not m.startswith("image/"):
            m = "image/jpeg"
        return {"type": "image", "source": {"type": "base64", "media_type": m, "data": base64.standard_b64encode(content).decode()}}, None
    img_blocks = []
    if file is not None:
        blk, err = await _prep(file)
        if err:
            return JSONResponse({"error": err}, 400)
        img_blocks.append(blk)
    if odometer is not None:
        blk, err = await _prep(odometer)
        if err:
            return JSONResponse({"error": err}, 400)
        img_blocks.append(blk)
    if not img_blocks:
        return JSONResponse({"error": "No image provided"}, 400)
    is_odo = odometer is not None and file is None   # odometer-only request
    if is_odo:
        prompt = (
            "You are reading a photo of a vehicle's ODOMETER / dashboard. "
            'Return ONLY a JSON object, no prose, no code fences:\n{"odometer_km": integer or null}\n'
            "Read the TOTAL distance (the main odometer), digits only. Ignore the trip meter "
            "(Trip A/Trip B) when a separate total is shown, and ignore the fuel gauge, speed and RPM. "
            "null if the number is not clearly readable."
        )
    else:
        two = odometer is not None   # bill + odometer in one request
        prompt = (
            "You are reading photos for a fleet fuel entry. The FIRST photo is an Indian fuel-station "
            "receipt (petrol bunk). " +
            ("The SECOND photo is the vehicle's ODOMETER / dashboard. " if two else "") +
            "Extract these fields and return ONLY a JSON object, no prose, no code fences:\n"
            '{"date": "YYYY-MM-DD or null", "vehicle_number": "string or null", '
            '"fuel_type": "Diesel|Petrol|AdBlue|null", "litres": number or null, '
            '"rate": number or null, "amount": number or null, "fuel_station": "string or null", '
            '"odometer_km": integer or null}\n'
            "Rules: Dates on these receipts are DD/MM/YY or DD/MM/YYYY (Indian format); "
            "convert to YYYY-MM-DD (two-digit year YY means 20YY). "
            "vehicle_number: copy exactly what's printed next to 'Vehicle No' (may be only digits like 5749). "
            "litres is the Volume(L); amount is Amount(Rs); rate is Rate(Rs/L). " +
            ("odometer_km: read the TOTAL distance from the odometer/dashboard photo (digits only); ignore the "
             "trip meter (Trip A/B), fuel gauge, speed and RPM. "
             if two else
             "odometer_km: the vehicle's km/odometer reading only if it is printed on the bill or written in "
             "the note; otherwise null. ") +
            "Use null for anything not clearly readable. Numbers must be plain (no commas or currency symbols)."
        )
    body = {
        "model": settings.OCR_MODEL,
        # Headroom for the model's internal thinking before the JSON (a low cap
        # truncates the JSON and the scan fails to parse).
        "max_tokens": 1500,
        "output_config": {"effort": "low"},
        "messages": [{
            "role": "user",
            "content": img_blocks + [{"type": "text", "text": prompt}],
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
    # pull the text block(s) out of the Messages API response
    try:
        blocks = resp.json().get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    except Exception:
        return JSONResponse({"error": "Unexpected OCR response format"}, 502)
    # strip code fences if the model added them, then find the JSON object
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return JSONResponse({"error": "Couldn't read the receipt — please enter the details manually.", "raw": text[:300]}, 422)
    try:
        data = _json.loads(m.group(0))
    except Exception:
        return JSONResponse({"error": "Couldn't parse the scanned details — please enter manually.", "raw": text[:300]}, 422)
    def _num(x):
        try:
            return round(float(x), 2) if x is not None and str(x) != "" else ""
        except Exception:
            return ""
    def _km(x):
        s = re.sub(r"[^0-9]", "", str(x if x is not None else ""))
        return s or ""
    if is_odo:
        # odometer-only scan: just the km reading
        return {"success": True, "data": {"kilometre": _km(data.get("odometer_km"))}}
    scanned_vehicle = (data.get("vehicle_number") or "")
    matched = _match_vehicle_number(scanned_vehicle)
    out = {
        "date": data.get("date") or "",
        "vehicle_scanned": scanned_vehicle,
        "vehicle_number": matched,          # '' if no confident match
        "fuel_type": data.get("fuel_type") or "Diesel",
        "litres": _num(data.get("litres")),
        "rate": _num(data.get("rate")),
        "amount": _num(data.get("amount")),
        "fuel_station": data.get("fuel_station") or "",
        "kilometre": _km(data.get("odometer_km")),   # usually '' — km lives on the odometer, scanned next
    }
    return {"success": True, "data": out}


def _is_admin(user) -> bool:
    return bool(user and str(user.get("role", "")) == "admin")


def _km_run_map(all_records: list[dict]) -> dict:
    """FuelID -> distance run since the previous odometer reading for the SAME vehicle
    (this Kilometre minus the previous one, chronologically). Blank when it can't be
    computed (first reading, missing reading, or an odometer that went backwards)."""
    by_vehicle = defaultdict(list)
    for r in all_records:
        try:
            kmv = float(str(r.get("Kilometre", "")).strip())
        except (ValueError, TypeError):
            kmv = None
        if kmv is None or kmv <= 0:
            continue
        by_vehicle[str(r.get("VehicleNumber", "")).strip()].append((r, kmv))
    result = {}
    for _vn, items in by_vehicle.items():
        items.sort(key=lambda t: (str(t[0].get("EntryDate", "")), str(t[0].get("CreatedDate", ""))))
        prev = None
        for r, kmv in items:
            if prev is not None and kmv >= prev:
                result[r.get("FuelID", "")] = round(kmv - prev)
            prev = kmv
    return result


@router.get("/api/list")
async def list_fuel(
    request: Request,
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    vehicle: str = "",
    driver: str = "",
    fuel_type: str = "",
    payment_status: str = "",
    sort: str = "",
    sort_dir: str = "asc",
    page: int = 1,
    per_page: int = 25,
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    all_records = get_all_records("FuelEntries")
    is_admin = _is_admin(user)
    km_map = _km_run_map(all_records) if is_admin else {}
    records = all_records
    if month:
        records = [r for r in records if str(r.get("EntryDate", ""))[:7] == month]
    if date_from:
        records = [r for r in records if str(r.get("EntryDate", "")) >= date_from]
    if date_to:
        records = [r for r in records if str(r.get("EntryDate", "")) <= date_to]
    if payment_status:
        records = [r for r in records if (str(r.get("PaymentStatus", "")).strip() or "Paid") == payment_status]
    from utils.filters import filter_multi
    records = filter_multi(records, "VehicleNumber", vehicle)
    records = filter_multi(records, "DriverName", driver)
    records = filter_multi(records, "FuelType", fuel_type)
    records.sort(key=lambda x: str(x.get("EntryDate", "")), reverse=True)
    if sort:
        from utils.sorting import sort_records
        records = sort_records(records, sort, sort_dir)
    total = len(records)
    total_amount = sum(float(r.get("Amount", 0) or 0) for r in records)
    total_litres = sum(float(r.get("Litres", 0) or 0) for r in records)
    # Mileage (km/L), tank-to-tank, over the filtered set — only meaningful for ONE vehicle:
    #   (ending KM - starting KM) / (total litres filled EXCLUDING the last fill).
    def _f(x):
        try:
            return float(str(x).replace(",", "").strip())
        except (ValueError, TypeError, AttributeError):
            return None
    km_entries = [(_f(r.get("Kilometre")), _f(r.get("Litres")) or 0.0)
                  for r in records if (_f(r.get("Kilometre")) or 0) > 0]
    vehicles_in = {str(r.get("VehicleNumber", "")).strip() for r in records if str(r.get("VehicleNumber", "")).strip()}
    mileage = None
    mileage_info = None
    if len(km_entries) >= 2 and len(vehicles_in) == 1:
        km_entries.sort(key=lambda t: t[0])             # by odometer
        start_km, end_km = km_entries[0][0], km_entries[-1][0]
        last_fill_litres = km_entries[-1][1]            # the fill at the ending odometer
        distance = end_km - start_km
        litres_used = total_litres - last_fill_litres   # exclude the last fill
        if distance > 0 and litres_used > 0:
            mileage = round(distance / litres_used, 2)
            mileage_info = {
                "start_km": start_km, "end_km": end_km, "distance": round(distance, 2),
                "litres_used": round(litres_used, 2), "last_fill_litres": round(last_fill_litres, 2),
                "vehicle": next(iter(vehicles_in)),
            }
    mileage_reason = "" if mileage is not None else (
        "Pick one vehicle to see mileage" if len(vehicles_in) != 1 else "Need at least 2 KM readings")
    start = (page - 1) * per_page
    paginated = records[start:start + per_page]
    if is_admin:
        paginated = [{**e, "KmRun": km_map.get(e.get("FuelID", ""), "")} for e in paginated]
    return {
        "entries": paginated,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": (total + per_page - 1) // per_page if total else 1,
        "total_amount": total_amount,
        "total_litres": total_litres,
        "mileage": mileage,
        "mileage_info": mileage_info,
        "mileage_reason": mileage_reason,
        "show_km_run": is_admin,
    }


@router.get("/api/stats")
async def fuel_stats(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    records = get_all_records("FuelEntries")
    today = datetime.now(_IST).strftime("%Y-%m-%d")
    month_start = datetime.now(_IST).strftime("%Y-%m-01")
    today_records = [r for r in records if str(r.get("EntryDate", "")) == today]
    month_records = [r for r in records if str(r.get("EntryDate", "")) >= month_start]
    total_today = sum(float(r.get("Amount", 0) or 0) for r in today_records)
    total_month = sum(float(r.get("Amount", 0) or 0) for r in month_records)
    month_litres = sum(float(r.get("Litres", 0) or 0) for r in month_records)
    vehicle_wise = defaultdict(float)
    driver_wise = defaultdict(float)
    for r in month_records:
        vehicle_wise[str(r.get("VehicleNumber", "")) or "Unknown"] += float(r.get("Amount", 0) or 0)
        driver_wise[str(r.get("DriverName", "")) or "Unknown"] += float(r.get("Amount", 0) or 0)
    monthly_trend = defaultdict(float)
    for r in records:
        d = str(r.get("EntryDate", ""))
        if len(d) >= 7:
            monthly_trend[d[:7]] += float(r.get("Amount", 0) or 0)
    sorted_months = sorted(monthly_trend.keys())[-12:]
    credit_outstanding = sum(
        float(r.get("Amount", 0) or 0) for r in records
        if str(r.get("PaymentStatus", "")).strip() == "Unpaid"
    )
    return {
        "total_today": total_today,
        "total_month": total_month,
        "month_litres": month_litres,
        "month_entries": len(month_records),
        "credit_outstanding": credit_outstanding,
        "vehicle_wise": {"labels": list(vehicle_wise.keys()), "values": list(vehicle_wise.values())},
        "driver_wise": {"labels": list(driver_wise.keys()), "values": list(driver_wise.values())},
        "monthly_trend": {"labels": sorted_months, "values": [monthly_trend[m] for m in sorted_months]},
    }


def _filtered_fuel(date_from: str, date_to: str, vehicle: str, driver: str, fuel_type: str, month: str = "", payment_status: str = "") -> list[dict]:
    records = get_all_records("FuelEntries")
    if month:
        records = [r for r in records if str(r.get("EntryDate", ""))[:7] == month]
    if date_from:
        records = [r for r in records if str(r.get("EntryDate", "")) >= date_from]
    if date_to:
        records = [r for r in records if str(r.get("EntryDate", "")) <= date_to]
    from utils.filters import filter_multi
    records = filter_multi(records, "VehicleNumber", vehicle)
    records = filter_multi(records, "DriverName", driver)
    records = filter_multi(records, "FuelType", fuel_type)
    if payment_status:
        records = [r for r in records if (str(r.get("PaymentStatus", "")).strip() or "Paid") == payment_status]
    records.sort(key=lambda x: str(x.get("EntryDate", "")), reverse=True)
    return records


@router.get("/api/export/excel")
async def export_excel(
    request: Request,
    month: str = "",
    date_from: str = "",
    date_to: str = "",
    vehicle: str = "",
    driver: str = "",
    fuel_type: str = "",
    payment_status: str = "",
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    records = _filtered_fuel(date_from, date_to, vehicle, driver, fuel_type, month, payment_status)
    num_cols = ["Litres", "Amount", "Kilometre"]
    if _is_admin(user):
        km_map = _km_run_map(get_all_records("FuelEntries"))
        records = [{**r, "Km Run": km_map.get(r.get("FuelID", ""), "")} for r in records]
        num_cols.append("Km Run")
    from utils.exports import to_numeric_df, filtered_filename
    df = to_numeric_df(records, num_cols)
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    buf.seek(0)
    fname = filtered_filename("fuel", month=month, date_from=date_from, date_to=date_to,
                              vehicle=vehicle, subcategory=fuel_type, extra=[driver, payment_status]) + ".xlsx"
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
    driver: str = "",
    fuel_type: str = "",
    payment_status: str = "",
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    records = _filtered_fuel(date_from, date_to, vehicle, driver, fuel_type, month, payment_status)

    def safe(v, limit=30):
        return str(v or "").encode("ascii", "ignore").decode("ascii")[:limit]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4))
    styles = getSampleStyleSheet()
    elements = [Paragraph("Vigneshwara Enterprises - Fuel Report", styles["Title"]), Spacer(1, 20)]
    is_admin = _is_admin(user)
    km_map = _km_run_map(get_all_records("FuelEntries")) if is_admin else {}
    header = ["Date", "Vehicle", "Driver", "Fuel Type", "Litres", "Amount", "KM Reading"] \
        + (["Km Run"] if is_admin else []) + ["Station", "Mode", "Status"]
    data = [header]
    total_amount = 0.0
    total_litres = 0.0
    for r in records:
        amt = float(r.get("Amount", 0) or 0)
        litres = float(r.get("Litres", 0) or 0)
        total_amount += amt
        total_litres += litres
        row = [
            safe(r.get("EntryDate")),
            safe(r.get("VehicleNumber")),
            safe(r.get("DriverName")),
            safe(r.get("FuelType")),
            f"{litres:,.2f}" if litres else "",
            f"Rs.{amt:,.0f}",
            safe(r.get("Kilometre")),
        ]
        if is_admin:
            kmr = km_map.get(r.get("FuelID", ""), "")
            row.append(f"{int(kmr):,}" if kmr != "" else "")
        row += [
            safe(r.get("FuelStation")),
            safe(r.get("PaymentMode")),
            str(r.get("PaymentStatus", "")).strip() or "Paid",
        ]
        data.append(row)
    totals_row = ["", "", "", "Total", f"{total_litres:,.2f}", f"Rs.{total_amount:,.0f}", ""]
    if is_admin:
        totals_row.append("")
    totals_row += ["", "", ""]
    data.append(totals_row)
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
    fname = filtered_filename("fuel", month=month, date_from=date_from, date_to=date_to,
                              vehicle=vehicle, subcategory=fuel_type, extra=[driver, payment_status]) + ".pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@router.get("/api/credit")
async def fuel_credit(request: Request):
    """Unpaid (credit) fuel grouped by fuel station."""
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    records = get_all_records("FuelEntries")
    unpaid = [r for r in records if str(r.get("PaymentStatus", "")).strip() == "Unpaid"]
    unpaid.sort(key=lambda x: str(x.get("EntryDate", "")), reverse=True)
    stations = defaultdict(lambda: {"entries": [], "total": 0.0, "litres": 0.0, "count": 0})
    for r in unpaid:
        st = str(r.get("FuelStation", "")).strip() or "Unknown Station"
        amt = float(r.get("Amount", 0) or 0)
        grp = stations[st]
        grp["entries"].append(r)
        grp["total"] += amt
        grp["litres"] += float(r.get("Litres", 0) or 0)
        grp["count"] += 1
    station_list = [
        {"station": st, "total": d["total"], "litres": d["litres"],
         "count": d["count"], "entries": d["entries"]}
        for st, d in stations.items()
    ]
    station_list.sort(key=lambda x: x["total"], reverse=True)
    return {
        "stations": station_list,
        "total_outstanding": sum(s["total"] for s in station_list),
        "total_entries": len(unpaid),
    }


@router.post("/api/settle")
async def settle_fuel(request: Request):
    """Mark fuel entries Paid. Accepts {fuel_ids: [...]} or {station: name}."""
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    fuel_ids = data.get("fuel_ids") or []
    station = str(data.get("station", "")).strip()
    pay_date = data.get("PaidDate", "") or today_str()
    from services.sheets_service import build_row
    if station and not fuel_ids:
        records = get_all_records("FuelEntries")
        fuel_ids = [
            r.get("FuelID") for r in records
            if str(r.get("PaymentStatus", "")).strip() == "Unpaid"
            and (str(r.get("FuelStation", "")).strip() or "Unknown Station") == station
        ]
    settled = 0
    for fid in fuel_ids:
        result = find_row_by_id("FuelEntries", fid)
        if not result:
            continue
        row_num, existing = result
        if str(existing.get("PaymentStatus", "")).strip() != "Unpaid":
            continue
        vals = {**existing, "PaymentStatus": "Paid", "PaidDate": pay_date}
        update_row("FuelEntries", row_num, build_row("FuelEntries", vals))
        settled += 1
    add_audit_log("UPDATE", "FuelEntries", station or ",".join(fuel_ids[:3]),
                  f"Settled {settled} credit fuel entries", user["email"])
    return {"success": True, "settled": settled}


@router.post("/api/add")
async def add_fuel(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    # Catch the same fuel bill entered twice (e.g. once by the driver, once by the
    # admin) — match on the bill's own invariants only (vehicle + date + fuel type +
    # amount), NOT DriverName/Kilometre, which differ between the two entries.
    # Not a hard block: flag it so the admin can confirm "save anyway".
    if not data.get("allow_duplicate"):
        from utils.duplicate_check import find_duplicate
        dup = find_duplicate("FuelEntries", {
            "EntryDate": data.get("EntryDate", ""),
            "VehicleNumber": data.get("VehicleNumber", ""),
            "FuelType": data.get("FuelType", "Diesel"),
            "Amount": data.get("Amount", 0),
        })
        if dup:
            return JSONResponse({"duplicate": True, "error": "Possible duplicate: a %s fuel entry for %s on %s for ₹%s already exists%s." % (
                data.get("FuelType", "Diesel"), data.get("VehicleNumber", ""), data.get("EntryDate", ""),
                data.get("Amount", 0), (" (added by " + str(dup.get("DriverName")) + ")") if dup.get("DriverName") else "")}, 409)
    fid = gen_id("FUEL")
    from services.sheets_service import build_row
    status = (data.get("PaymentStatus") or "Paid").strip() or "Paid"
    paid_date = data.get("PaidDate", "") if status == "Paid" else ""
    vals = {**data, "FuelID": fid, "FuelType": data.get("FuelType", "Diesel"),
            "PaymentMode": data.get("PaymentMode", "Cash"),
            "PaymentStatus": status, "PaidDate": paid_date, "CreatedDate": now_str()}
    row = build_row("FuelEntries", vals)
    append_row("FuelEntries", row)
    add_audit_log("CREATE", "FuelEntries", fid, f"Fuel ₹{data.get('Amount',0)} for {data.get('VehicleNumber','')}", user["email"])
    return {"success": True, "fuel_id": fid}


@router.get("/api/{fuel_id}")
async def get_fuel(request: Request, fuel_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("FuelEntries", fuel_id)
    if not result:
        return JSONResponse({"error": "Entry not found"}, 404)
    _row_num, record = result
    return {"entry": record}


@router.put("/api/{fuel_id}")
async def update_fuel(request: Request, fuel_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("FuelEntries", fuel_id)
    if not result:
        return JSONResponse({"error": "Entry not found"}, 404)
    row_num, existing = result
    from services.sheets_service import build_row
    status = (data.get("PaymentStatus") or existing.get("PaymentStatus") or "Paid").strip() or "Paid"
    if status == "Paid":
        paid_date = data.get("PaidDate", "") or existing.get("PaidDate", "") or today_str()
    else:
        paid_date = ""
    vals = {**existing, **data, "FuelID": fuel_id, "FuelType": data.get("FuelType", "Diesel"),
            "PaymentMode": data.get("PaymentMode", "Cash"),
            "PaymentStatus": status, "PaidDate": paid_date,
            "CreatedDate": existing.get("CreatedDate", now_str())}
    row = build_row("FuelEntries", vals)
    update_row("FuelEntries", row_num, row)
    add_audit_log("UPDATE", "FuelEntries", fuel_id, f"Fuel entry updated ₹{data.get('Amount',0)}", user["email"])
    return {"success": True}



@router.delete("/api/{fuel_id}")
async def delete_fuel(request: Request, fuel_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("FuelEntries", fuel_id)
    if not result:
        return JSONResponse({"error": "Entry not found"}, 404)
    row_num, record = result
    delete_row("FuelEntries", row_num)
    add_audit_log("DELETE", "FuelEntries", fuel_id, f"Fuel ₹{record.get('Amount',0)} deleted", user["email"])
    return {"success": True}
