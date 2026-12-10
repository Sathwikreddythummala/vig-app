from fastapi import APIRouter, Request, File, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
import io
from services.sheets_service import (
    get_all_records, find_row_by_id, update_row, build_row, add_audit_log,
    append_row, gen_id, now_str,
)
from utils.templates import templates

router = APIRouter(prefix="/delivery-challans", tags=["delivery-challans"])

# Fields an admin/editor may correct from this page.
# EntryDate defaults to the upload date (drivers can't change it), but the office can correct it here.
EDITABLE = ["EntryDate", "VehicleNumber", "DriverName", "PlantName", "SiteName", "Area",
            "Qty", "DcNo", "OutKM", "InKM", "OutTime", "InTime"]


def get_user(request: Request):
    return request.session.get("user")


def _can_edit(user) -> bool:
    return bool(user and str(user.get("role", "")) in ("admin", "editor"))


def _num(x):
    try:
        if x in (None, ""):
            return 0.0
        return float(str(x).replace(",", "").strip())
    except (ValueError, TypeError):
        return 0.0


def _month_of(rec):
    """Return YYYY-MM for a challan record from its EntryDate."""
    d = str(rec.get("EntryDate", "") or "")
    # EntryDate may be 'YYYY-MM-DD' or 'YYYY-MM-DD HH:MM'
    return d[:7] if len(d) >= 7 else ""


def _filtered(month="", vehicle="", driver=""):
    rows = get_all_records("DeliveryChallans")
    if month:
        rows = [r for r in rows if _month_of(r) == month]
    if vehicle:
        rows = [r for r in rows if str(r.get("VehicleNumber", "")) == vehicle]
    if driver:
        rows = [r for r in rows if str(r.get("DriverName", "")) == driver]
    # newest first
    rows.sort(key=lambda r: (str(r.get("EntryDate", "")), str(r.get("CreatedDate", ""))), reverse=True)
    return rows


@router.get("")
async def challans_page(request: Request):
    user = get_user(request)
    if not user:
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(
        request=request, name="delivery_challans.html",
        context={"user": user, "can_edit": _can_edit(user)},
    )


@router.post("/api/update")
async def challans_update(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    if not _can_edit(user):
        return JSONResponse({"error": "You don't have permission to edit entries."}, 403)

    data = await request.json()
    cid = str(data.get("ChallanID", "")).strip()
    if not cid:
        return JSONResponse({"error": "Missing ChallanID."}, 400)
    res = find_row_by_id("DeliveryChallans", cid)
    if not res:
        return JSONResponse({"error": "Entry not found."}, 404)
    rn, existing = res

    vals = dict(existing)
    for f in EDITABLE:
        if f in data:
            vals[f] = str(data.get(f, "")).strip()

    # Recompute Total KM from Out/In KM: blank In KM => open trip, blank total.
    out_km, in_km = vals.get("OutKM", ""), vals.get("InKM", "")
    if str(in_km).strip():
        try:
            diff = int(round(_num(in_km) - _num(out_km)))
            vals["TotalKM"] = str(diff) if diff >= 0 else ""
        except Exception:
            vals["TotalKM"] = ""
    else:
        vals["TotalKM"] = ""
    vals["UpdatedDate"] = now_str()

    update_row("DeliveryChallans", rn, build_row("DeliveryChallans", vals))
    add_audit_log("UPDATE", "DeliveryChallans", cid,
                  f"Edited trip DC {vals.get('DcNo') or '-'} "
                  f"({vals.get('VehicleNumber') or '-'}, {vals.get('DriverName') or '-'})",
                  user.get("email", ""))
    return {"success": True, "total_km": vals.get("TotalKM", "")}


@router.get("/api/data")
async def challans_data(request: Request, month: str = "", vehicle: str = "", driver: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)

    all_rows = get_all_records("DeliveryChallans")
    # filter option lists built from the full table (not the filtered view)
    vehicles = sorted({str(r.get("VehicleNumber", "")) for r in all_rows if r.get("VehicleNumber")})
    drivers = sorted({str(r.get("DriverName", "")) for r in all_rows if r.get("DriverName")})

    # master lists (from the Vehicles/Drivers tables) for the admin add/scan form
    veh_recs = get_all_records("Vehicles")
    master_vehicles = sorted({str(v.get("VehicleNumber", "")) for v in veh_recs if v.get("VehicleNumber")})
    veh_default_driver = {str(v.get("VehicleNumber", "")): str(v.get("DefaultDriver", "") or "")
                          for v in veh_recs if v.get("VehicleNumber")}
    master_drivers = sorted({str(d.get("DriverName", "")) for d in get_all_records("Drivers") if d.get("DriverName")})

    rows = _filtered(month, vehicle, driver)
    total_qty = sum(_num(r.get("Qty")) for r in rows)
    total_km = sum(_num(r.get("TotalKM")) for r in rows)
    open_trips = sum(1 for r in rows if _num(r.get("InKM")) <= 0)

    return JSONResponse({
        "rows": rows,
        "stats": {
            "trips": len(rows),
            "total_qty": round(total_qty, 2),
            "total_km": round(total_km, 1),
            "open_trips": open_trips,
        },
        "vehicles": vehicles,
        "drivers": drivers,
        "master_vehicles": master_vehicles,
        "master_drivers": master_drivers,
        "veh_default_driver": veh_default_driver,
        "can_edit": _can_edit(user),
    })


@router.get("/api/export/excel")
async def challans_export(request: Request, month: str = "", vehicle: str = "", driver: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    import pandas as pd
    rows = _filtered(month, vehicle, driver)
    cols = ["EntryDate", "VehicleNumber", "DriverName", "PlantName", "SiteName", "Area",
            "Qty", "DcNo", "OutKM", "InKM", "TotalKM", "OutTime", "InTime"]
    headers = ["Date", "Vehicle", "Driver", "Plant Area", "Site", "Area",
               "Qty (m³)", "DC No", "Out KM", "In KM", "Total KM", "Out Time", "In Time"]
    data = [{h: r.get(c, "") for c, h in zip(cols, headers)} for r in rows]
    df = pd.DataFrame(data, columns=headers)
    for ncol in ["Qty (m³)", "Out KM", "In KM", "Total KM"]:
        df[ncol] = pd.to_numeric(df[ncol], errors="coerce")
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    buf.seek(0)
    parts = ["delivery-challans"]
    if month:
        parts.append(month)
    if vehicle:
        parts.append(vehicle.replace(" ", ""))
    if driver:
        parts.append(driver.replace(" ", ""))
    fname = "_".join(parts) + ".xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@router.post("/api/scan")
async def challans_scan(request: Request, receipt: UploadFile | None = File(None), odometer: UploadFile | None = File(None)):
    """Admin uploads a DC photo (+ optional odometer photo). AI reads the fields
    and returns them for review. Saves nothing and keeps no image."""
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    if not _can_edit(user):
        return JSONResponse({"error": "You don't have permission to add entries."}, 403)
    from config import settings
    if not settings.ANTHROPIC_API_KEY:
        return JSONResponse({"error": "Photo scanning isn't set up yet. Ask the office."}, 400)
    # reuse the driver portal's robust vision helpers
    from routes.driver_portal import _collect_images, _vision_json, _scan_num, _scan_int
    from routes.fuel import _match_vehicle_number

    images = await _collect_images((receipt, "delivery challan"), (odometer, "odometer"))
    if not images:
        return JSONResponse({"error": "Please choose a delivery-challan photo first."}, 400)

    parts = [{"type": "text", "text": (
        "You are reading a photo of a concrete/material DELIVERY CHALLAN (and maybe an odometer photo). "
        "Extract the trip details for an office data-entry form."
    )}]
    for label, mime, b64 in images:
        parts.append({"type": "text", "text": f"--- {label.upper()} PHOTO ---"})
        parts.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
    parts.append({"type": "text", "text": (
        "Return ONLY a JSON object, no prose, no code fences:\n"
        '{"date": "YYYY-MM-DD or null", "plant_name": "string or null", "site_name": "string or null", "area": "string or null", '
        '"qty": number or null, "dc_no": "string or null", "invoice_no": "string or null", '
        '"vehicle_no": "string or null", "out_time": "HH:MM 24h or null", "odometer_km": integer or null}\n'
        "date: Indian DD/MM/YY or DD/MM/YYYY -> YYYY-MM-DD, a two-digit YY means 20YY.\n"
        "plant_name is the AREA / LOCATION of the SUPPLIER plant that ISSUED the challan — the locality, town "
        "or area taken from the plant's address printed at the TOP (e.g. 'Nachnar', 'IDA Kukatpally', "
        "'Patancheru'), NOT the company name and NOT the delivery site.\n"
        "site_name is the BUYER / customer the material is delivered TO (the 'Buyer', 'Bill to', 'Ship to' or "
        "'Delivery address' name). area is the delivery place/locality.\n"
        "qty is the quantity of concrete in cubic metres (m3).\n"
        "vehicle_no is the truck/vehicle registration number printed on the challan (e.g. TG08U3393, "
        "AP11AB1234); copy the digits and letters even if spacing differs, else null.\n"
        "dc_no is the delivery challan / DC number. invoice_no is the tax invoice/bill number if printed "
        "(read both separately when both are present).\n"
        "odometer_km: the dashboard odometer reading if a photo of it is included (digits only); otherwise null.\n"
        "Numbers must be plain (no commas, symbols or units).\n"
        "CRITICAL: Transcribe ONLY text you can actually read on the document. If a field is blurry, covered, "
        "cut off or not clearly legible, return null for it. NEVER guess, infer or invent a company name, "
        "customer name, address or number — a wrong value is worse than null. The office will fill blanks in.\n"
        "Always return the JSON object only — no prose, apology or code fences."
    )})

    d, err = await _vision_json(parts, model=settings.OCR_MODEL_ADMIN)
    if err:
        return err
    data = {
        "date": d.get("date") or "",
        "plant_name": d.get("plant_name") or "",
        "site_name": d.get("site_name") or "",
        "area": d.get("area") or "",
        "qty": _scan_num(d.get("qty")),
        # Prefer the DC number; fall back to the invoice number when no DC number is printed.
        "dc_no": (d.get("dc_no") or d.get("invoice_no") or ""),
        # Match the scanned reg number to a registered vehicle ("" if no confident match).
        "vehicle": _match_vehicle_number(d.get("vehicle_no") or ""),
        "out_time": d.get("out_time") or "",
        "out_km": _scan_int(d.get("odometer_km")),
    }
    return {"success": True, "data": data}


@router.post("/api/create")
async def challans_create(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    if not _can_edit(user):
        return JSONResponse({"error": "You don't have permission to add entries."}, 403)

    # Accept multipart (fields + optional photo) or plain JSON.
    photo = None
    ctype = request.headers.get("content-type", "")
    if "multipart/form-data" in ctype or "application/x-www-form-urlencoded" in ctype:
        form = await request.form()
        data = {k: form.get(k) for k in form.keys()}
        photo = form.get("photo")
    else:
        data = await request.json()

    vehicle = str(data.get("VehicleNumber", "") or "").strip()
    if not vehicle:
        return JSONResponse({"error": "Please choose the vehicle."}, 400)

    out_km, in_km = str(data.get("OutKM", "") or "").strip(), str(data.get("InKM", "") or "").strip()
    total = ""
    if in_km:
        try:
            diff = int(round(_num(in_km) - _num(out_km)))
            total = str(diff) if diff >= 0 else ""
        except Exception:
            total = ""

    cid = gen_id("DC")

    # Store the uploaded DC photo in the DB (best-effort; entry still saves if this fails).
    # ReceiptFileID doubles as a marker (= ChallanID) so the list knows a photo exists.
    receipt_file_id = ""
    if photo is not None and hasattr(photo, "read"):
        try:
            content = await photo.read()
            if content:
                import base64 as _b64
                from services.db import execute
                mime = (getattr(photo, "content_type", "") or "image/jpeg").lower()
                if not mime.startswith("image/"):
                    mime = "image/jpeg"
                execute(
                    'INSERT INTO "ChallanReceipts" ("ChallanID","Mime","Data","CreatedDate") '
                    'VALUES (%s,%s,%s,%s)',
                    (cid, mime, _b64.standard_b64encode(content).decode(), now_str()),
                )
                receipt_file_id = cid
        except Exception:
            receipt_file_id = ""

    vals = {
        "ChallanID": cid,
        # Defaults to the upload date; the office may set/correct it from the form.
        "EntryDate": str(data.get("EntryDate", "") or "").strip() or now_str()[:10],
        "VehicleNumber": vehicle,
        "DriverName": str(data.get("DriverName", "") or "").strip(),
        "PlantName": str(data.get("PlantName", "") or "").strip(),
        "SiteName": str(data.get("SiteName", "") or "").strip(),
        "Area": str(data.get("Area", "") or "").strip(),
        "Qty": str(data.get("Qty", "") or "").strip(),
        "DcNo": str(data.get("DcNo", "") or "").strip(),
        "OutKM": out_km,
        "InKM": in_km,
        "TotalKM": total,
        "OutTime": str(data.get("OutTime", "") or "").strip(),
        "InTime": str(data.get("InTime", "") or "").strip(),
        "ReceiptFileID": receipt_file_id,
        "CreatedDate": now_str(),
        "UpdatedDate": now_str(),
    }
    append_row("DeliveryChallans", build_row("DeliveryChallans", vals))
    add_audit_log("CREATE", "DeliveryChallans", cid,
                  f"Office-added trip DC {vals['DcNo'] or '-'} to {vals['SiteName'] or '-'} "
                  f"({vehicle}, {vals['DriverName'] or '-'})",
                  user.get("email", ""))
    return {"success": True, "challan_id": cid}


@router.get("/api/receipt/{cid}")
async def challans_receipt(request: Request, cid: str):
    """Stream the stored DC photo for in-app preview (kept behind our auth)."""
    from fastapi.responses import Response
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    try:
        import base64 as _b64
        from services.db import execute
        rows = execute('SELECT "Mime","Data" FROM "ChallanReceipts" WHERE "ChallanID"=%s',
                       (cid,), fetch=True)
    except Exception as e:
        return JSONResponse({"error": f"Couldn't load the photo: {e}"}, 502)
    if not rows:
        return JSONResponse({"error": "No photo stored for this entry."}, 404)
    content = _b64.standard_b64decode(rows[0]["Data"])
    mime = rows[0].get("Mime") or "image/jpeg"
    return Response(content=content, media_type=mime,
                    headers={"Content-Disposition": f'inline; filename="{cid}.jpg"'})
