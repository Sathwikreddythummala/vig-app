from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
import io
from services.sheets_service import get_all_records
from utils.templates import templates

router = APIRouter(prefix="/delivery-challans", tags=["delivery-challans"])


def get_user(request: Request):
    return request.session.get("user")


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
        request=request, name="delivery_challans.html", context={"user": user}
    )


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
