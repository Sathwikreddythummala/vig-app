from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
import io
from services.sheets_service import (
    get_all_records, find_row_by_id, update_row, build_row, add_audit_log, now_str,
)
from utils.templates import templates

router = APIRouter(prefix="/delivery-challans", tags=["delivery-challans"])

# Fields an admin/editor may correct from this page.
EDITABLE = ["EntryDate", "VehicleNumber", "DriverName", "SiteName", "Area",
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
    })


@router.get("/api/export/excel")
async def challans_export(request: Request, month: str = "", vehicle: str = "", driver: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    import pandas as pd
    rows = _filtered(month, vehicle, driver)
    cols = ["EntryDate", "VehicleNumber", "DriverName", "SiteName", "Area",
            "Qty", "DcNo", "OutKM", "InKM", "TotalKM", "OutTime", "InTime"]
    headers = ["Date", "Vehicle", "Driver", "Site", "Area",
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
