from fastapi import APIRouter, Request, File, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse, Response
from services.sheets_service import (
    get_all_records, find_row_by_id, append_row, update_row,
    build_row, gen_id, now_str, add_audit_log,
)
from services.auth_service import is_driver_record
from utils.templates import templates
from datetime import datetime
from zoneinfo import ZoneInfo
_IST = ZoneInfo("Asia/Kolkata")

router = APIRouter(prefix="/driver-portal", tags=["driver-portal"])


# ---------------------------------------------------------------------------
# Identity: a driver may arrive two ways —
#   1) Google login whose email maps to a Driver record (role == "driver")
#   2) Shared access-code login, stored in session["portal_driver"]
# get_driver_user() returns a uniform dict for either, or None.
# ---------------------------------------------------------------------------
def get_driver_user(request: Request):
    user = request.session.get("user")
    if user and user.get("role") == "driver":
        return {
            "driver_name": user.get("driver_name", ""),
            "assigned_vehicle": user.get("assigned_vehicle", ""),
            "email": user.get("email", ""),
            "picture": user.get("picture", ""),
            "via": "google",
        }
    pd = request.session.get("portal_driver")
    if pd and pd.get("name"):
        return {
            "driver_name": pd.get("name", ""),
            "assigned_vehicle": pd.get("vehicle", ""),
            "email": "driver-portal",
            "picture": "",
            "via": "code",
        }
    return None


def _live_driver(request: Request) -> dict | None:
    """Re-read the signed-in driver's CURRENT record from the DB.

    The session captures the driver's vehicle/name at login time; if the
    office re-assigns the driver afterwards, that session goes stale. Every
    write (fuel/expense) must resolve the driver fresh so the stored
    VehicleNumber/DriverName always match the master assignment.
    """
    pd = request.session.get("portal_driver")
    if pd and pd.get("id"):
        res = find_row_by_id("Drivers", pd.get("id"))
        if res:
            return res[1]
    user = request.session.get("user")
    if user and user.get("role") == "driver":
        email = str(user.get("email", "")).strip().lower()
        name = str(user.get("driver_name", "")).strip()
        for d in get_all_records("Drivers"):
            if email and str(d.get("Email", "")).strip().lower() == email:
                return d
            if name and str(d.get("DriverName", "")).strip() == name:
                return d
    return None


def _active_drivers() -> list[dict]:
    out = []
    for d in get_all_records("Drivers"):
        status = str(d.get("Status", "Active")).strip().lower()
        if status == "inactive":
            continue
        if not is_driver_record(d):
            continue
        out.append(d)
    out.sort(key=lambda x: str(x.get("DriverName", "")).lower())
    return out


def _norm_mobile(s: str) -> str:
    """Digits only, last 10 (so +91 / spaces / 0-prefix all match)."""
    digits = "".join(c for c in str(s or "") if c.isdigit())
    return digits[-10:] if len(digits) >= 10 else digits


def _pin_for(driver: dict) -> str:
    """The driver's app PIN = last 4 digits of their assigned vehicle number.
    Falls back to any manually-set PortalPIN when the driver has no vehicle."""
    digits = "".join(c for c in str(driver.get("AssignedVehicle", "") or "") if c.isdigit())
    if len(digits) >= 4:
        return digits[-4:]
    if digits:
        return digits
    return str(driver.get("PortalPIN", "")).strip()


# ---------------------------------------------------------------------------
# Per-driver PIN login flow
# ---------------------------------------------------------------------------
@router.get("/login")
async def portal_login_page(request: Request):
    # Already signed in? go straight to the portal.
    if get_driver_user(request):
        return RedirectResponse("/driver-portal")
    return templates.TemplateResponse(request=request, name="driver_login.html", context={})


@router.post("/api/login")
async def portal_login(request: Request):
    """Driver signs in with mobile number + PIN."""
    data = await request.json()
    mobile = _norm_mobile(data.get("mobile", ""))
    pin = str(data.get("pin", "")).strip()
    if not mobile or not pin:
        return JSONResponse({"error": "Enter your mobile number and PIN"}, 400)
    driver = None
    for d in _active_drivers():
        if _norm_mobile(d.get("MobileNumber", "")) and _norm_mobile(d.get("MobileNumber", "")) == mobile:
            driver = d
            break
    if not driver:
        return JSONResponse({"error": "Mobile number not found. Ask the office."}, 404)
    expected = _pin_for(driver)  # last 4 digits of the driver's vehicle
    if not expected:
        return JSONResponse({"error": "No vehicle assigned yet. Ask the office to assign your vehicle."}, 400)
    if pin != expected:
        return JSONResponse({"error": "Wrong PIN"}, 401)
    request.session["portal_driver"] = {
        "id": driver.get("DriverID", ""),
        "name": driver.get("DriverName", ""),
        "vehicle": driver.get("AssignedVehicle", ""),
    }
    add_audit_log("LOGIN", "DriverPortal", driver.get("DriverID", ""),
                  f"Driver {driver.get('DriverName','')} signed in", "driver-portal")
    return {"success": True}


@router.get("/logout")
async def portal_logout(request: Request):
    # Clear both the PIN session and (if present) a Google driver session.
    request.session.pop("portal_driver", None)
    if request.session.get("user"):
        request.session.clear()
    return RedirectResponse("/driver-portal/login")


# ---------------------------------------------------------------------------
# Service worker (served from this prefix so its scope covers /driver-portal)
# ---------------------------------------------------------------------------
_SERVICE_WORKER = """
const CACHE = 'fleet-driver-v1';
const SHELL = ['/driver-portal', '/driver-portal/login', '/static/img/driver-app-icon.svg'];
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).catch(()=>{}));
  self.skipWaiting();
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE).map(k => caches.delete(k)))));
  self.clients.claim();
});
self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;                 // never cache POSTs (data entry)
  const url = new URL(req.url);
  if (url.pathname.includes('/api/')) return;       // always fresh data
  e.respondWith(
    fetch(req).then(res => {
      if (res && res.ok && url.origin === location.origin) {
        const copy = res.clone();
        caches.open(CACHE).then(c => c.put(req, copy)).catch(()=>{});
      }
      return res;
    }).catch(() => caches.match(req).then(r => r || caches.match('/driver-portal')))
  );
});
"""


@router.get("/sw.js")
async def service_worker():
    return Response(
        content=_SERVICE_WORKER,
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/driver-portal", "Cache-Control": "no-cache"},
    )


# ---------------------------------------------------------------------------
# Admin: manage the driver-app access code + share/install link
# ---------------------------------------------------------------------------
def _is_admin_user(request: Request) -> bool:
    user = request.session.get("user")
    return bool(user and user.get("role") in ("admin", "editor"))


@router.get("/manage")
async def portal_manage(request: Request):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/auth/login-page")
    if user.get("role") not in ("admin", "editor"):
        return RedirectResponse("/driver-portal")
    return templates.TemplateResponse(
        request=request, name="driver_app_manage.html", context={"user": user},
    )


@router.get("/api/pins")
async def portal_pins(request: Request):
    """Admin view: active drivers and their current PIN, so the office can set/reset them."""
    if not _is_admin_user(request):
        return JSONResponse({"error": "Admins only"}, 403)
    drivers = [
        {"id": d.get("DriverID", ""), "name": d.get("DriverName", ""),
         "vehicle": d.get("AssignedVehicle", ""), "mobile": str(d.get("MobileNumber", "")).strip(),
         "pin": _pin_for(d)}  # PIN is the last 4 digits of the driver's vehicle
        for d in _active_drivers() if d.get("DriverID", "")
    ]
    return {"drivers": drivers, "pin_source": "vehicle"}


@router.post("/api/set-pin")
async def portal_set_pin(request: Request):
    if not _is_admin_user(request):
        return JSONResponse({"error": "Admins only"}, 403)
    data = await request.json()
    driver_id = str(data.get("driver_id", "")).strip()
    pin = str(data.get("pin", "")).strip()
    if pin and (not pin.isdigit() or len(pin) < 4 or len(pin) > 6):
        return JSONResponse({"error": "PIN must be 4 to 6 digits"}, 400)
    result = find_row_by_id("Drivers", driver_id)
    if not result:
        return JSONResponse({"error": "Driver not found"}, 404)
    row_id, existing = result
    vals = {**existing, "PortalPIN": pin, "UpdatedDate": now_str()}
    update_row("Drivers", row_id, build_row("Drivers", vals))
    user = request.session.get("user", {})
    add_audit_log("UPDATE", "DriverPortal", driver_id,
                  ("PIN set" if pin else "PIN cleared") + f" for driver {existing.get('DriverName','')}",
                  user.get("email", ""))
    return {"success": True}


# ---------------------------------------------------------------------------
# The portal itself
# ---------------------------------------------------------------------------
@router.get("")
async def portal_home(request: Request):
    user = get_driver_user(request)
    if not user:
        return RedirectResponse("/driver-portal/login")
    return templates.TemplateResponse(request=request, name="driver_portal.html", context={"user": user})


@router.get("/api/my-data")
async def my_data(request: Request, month: str = ""):
    user = get_driver_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    driver_name = user.get("driver_name", "")
    if not month:
        month = datetime.now(_IST).strftime("%Y-%m")
    month_start = month + "-01"
    month_parts = month.split("-")
    y, m = int(month_parts[0]), int(month_parts[1])
    if m == 12:
        month_end = f"{y+1}-01-01"
    else:
        month_end = f"{y}-{m+1:02d}-01"
    drivers = get_all_records("Drivers")
    driver = None
    for d in drivers:
        if d.get("DriverName", "") == driver_name:
            driver = d
            break
    if not driver:
        return JSONResponse({"error": "Driver not found"}, 404)
    expenses = get_all_records("Expenses")
    my_expenses = [e for e in expenses if str(e.get("DriverName", "")) == driver_name]
    month_expenses = [e for e in my_expenses if month_start <= str(e.get("ExpenseDate", "")) < month_end]
    month_expenses.sort(key=lambda x: str(x.get("ExpenseDate", "")), reverse=True)
    def get_for_month(e):
        fm = str(e.get("ForMonth", "")).strip()
        if fm:
            return fm
        return str(e.get("ExpenseDate", ""))[:7]
    salary_entries = [e for e in my_expenses if e.get("SubCategory") == "Salary" and get_for_month(e) == month]
    advance_entries = [e for e in my_expenses if e.get("SubCategory") == "Advance" and get_for_month(e) == month]
    meals_entries = [e for e in my_expenses if e.get("SubCategory") == "Meals" and get_for_month(e) == month]
    fuel_records = get_all_records("FuelEntries")
    diesel_entries = [f for f in fuel_records if str(f.get("DriverName", "")) == driver_name and month_start <= str(f.get("EntryDate", "")) < month_end]
    diesel_entries.sort(key=lambda x: str(x.get("EntryDate", "")), reverse=True)
    challan_records = get_all_records("DeliveryChallans")
    challan_entries = [r for r in challan_records if str(r.get("DriverName", "")) == driver_name and month_start <= str(r.get("EntryDate", "")) < month_end]
    challan_entries.sort(key=lambda x: (str(x.get("EntryDate", "")), str(x.get("CreatedDate", ""))), reverse=True)
    total_salary = sum(float(e.get("Amount", 0) or 0) for e in salary_entries)
    total_advance = sum(float(e.get("Amount", 0) or 0) for e in advance_entries)
    total_meals = sum(float(e.get("Amount", 0) or 0) for e in meals_entries)
    month_diesel_litres = sum(float(f.get("Litres", 0) or 0) for f in diesel_entries)
    return {
        "driver": driver,
        "month": month,
        "salary_entries": salary_entries,
        "advance_entries": advance_entries,
        "meals_entries": meals_entries,
        "diesel_entries": diesel_entries,
        "challan_entries": challan_entries,
        "total_salary": total_salary,
        "total_advance": total_advance,
        "total_meals": total_meals,
        "month_diesel_litres": month_diesel_litres,
        "recent_expenses": month_expenses,
    }


async def _collect_images(*files_labels):
    """Read each (UploadFile, label) into (label, mime, base64) tuples."""
    import base64
    images = []
    for f, label in files_labels:
        if f is None:
            continue
        content = await f.read()
        if not content:
            continue
        mime = (f.content_type or "image/jpeg").lower()
        if "pdf" in mime or not mime.startswith("image/"):
            mime = "image/jpeg"
        images.append((label, mime, base64.standard_b64encode(content).decode()))
    return images


async def _vision_json(parts, model=None):
    """Call Claude vision with the given content parts and parse the JSON reply.
    Tolerant of markdown fences, trailing commas and stray prose; retries once
    if the model doesn't return clean JSON. `model` overrides settings.OCR_MODEL.
    Returns (data_dict, None) on success or (None, JSONResponse) on failure."""
    from config import settings
    import json as _json, httpx, re
    model = model or settings.OCR_MODEL

    def _parse(text):
        text = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.MULTILINE).strip()
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return None
        raw = m.group(0)
        candidates = [raw, re.sub(r",(\s*[}\]])", r"\1", raw)]  # tolerate trailing commas
        for cand in candidates:
            try:
                return _json.loads(cand)
            except Exception:
                continue
        return None

    content = list(parts)
    for attempt in range(2):  # one retry if the first reply isn't valid JSON
        body = {
            "model": model,
            "max_tokens": 700,
            "output_config": {"effort": "low"},
            "messages": [{"role": "user", "content": content}],
        }
        try:
            async with httpx.AsyncClient(timeout=90) as hc:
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
            return None, JSONResponse({"error": f"Could not reach the scanning service: {e}"}, 502)
        if resp.status_code != 200:
            detail = ""
            try:
                detail = resp.json().get("error", {}).get("message", "")
            except Exception:
                detail = resp.text[:200]
            return None, JSONResponse({"error": f"Scan failed ({resp.status_code}): {detail}"}, 502)
        try:
            blocks = resp.json().get("content", [])
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
        except Exception:
            return None, JSONResponse({"error": "Unexpected scan response"}, 502)
        parsed = _parse(text)
        if parsed is not None:
            return parsed, None
        # Nudge the model to emit ONLY JSON, then try one more time.
        content = list(parts) + [{"type": "text", "text":
            "Your previous reply was not valid JSON. Reply with ONLY the JSON object described above — no words, no apology, no code fences. Use null for anything you cannot read."}]

    return None, JSONResponse({"error": "Couldn't read the photo clearly — please retake it in good light, holding the phone steady and filling the frame."}, 422)


def _scan_num(x):
    try:
        return round(float(x), 2) if x is not None and str(x).strip() != "" else ""
    except Exception:
        return ""


def _scan_int(x):
    try:
        return int(round(float(str(x).replace(",", "")))) if x is not None and str(x).strip() != "" else ""
    except Exception:
        return ""


@router.post("/api/entry/scan")
async def scan_entry(
    request: Request,
    document: UploadFile | None = File(None),
    odometer: UploadFile | None = File(None),
):
    """One scanner for the driver app. Read the DOCUMENT photo, let Claude decide
    whether it is a delivery challan or a diesel/fuel receipt, and return the
    right fields. The ODOMETER photo gives the dashboard km (Out KM for a trip,
    KM reading for diesel). Saves nothing — the caller posts to the matching
    save endpoint (/api/challan or /api/diesel)."""
    user = get_driver_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from config import settings
    if not settings.ANTHROPIC_API_KEY:
        return JSONResponse({"error": "Photo scanning isn't set up yet. Ask the office."}, 400)

    images = await _collect_images((document, "document"), (odometer, "odometer"))
    if not images:
        return JSONResponse({"error": "Please take the document photo."}, 400)

    parts = [{"type": "text", "text": (
        "You are reading a photo a truck driver took. The DOCUMENT photo is EITHER a delivery "
        "challan (DC) for a concrete/material delivery trip, OR a fuel/diesel receipt from a petrol "
        "bunk. Occasionally a separate odometer (dashboard km) photo is also included. Each photo is "
        "labelled below. First decide which kind of document it is, then extract its fields."
    )}]
    for label, mime, b64 in images:
        parts.append({"type": "text", "text": f"--- {label.upper()} PHOTO ---"})
        parts.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
    parts.append({"type": "text", "text": (
        "Return ONLY a JSON object, no prose, no code fences:\n"
        '{"doc_type": "challan|diesel", "date": "YYYY-MM-DD or null", "odometer_km": integer or null, '
        '"plant_name": "string or null", "site_name": "string or null", "area": "string or null", "qty": number or null, '
        '"dc_no": "string or null", "invoice_no": "string or null", "out_time": "HH:MM 24h or null", '
        '"fuel_type": "Diesel|Petrol|AdBlue|null", "litres": number or null, "rate": number or null, '
        '"amount": number or null, "fuel_station": "string or null", "unclear": ["document" and/or "odometer"]}\n'
        "unclear: list EXACTLY the labelled photos that are too blurry, dark, cropped or out of focus to read "
        "reliably; use [] when every photo is clear enough. Use the photo LABELS shown above: include \"document\" "
        "if the receipt/challan photo is unreadable, include \"odometer\" if the separate reading photo is unreadable.\n"
        "doc_type: 'challan' when the document is a delivery challan / delivery note for a material or "
        "concrete delivery (has a site/customer, quantity in m3, a DC number); 'diesel' when it is a "
        "fuel/diesel purchase receipt from a petrol bunk (has litres, rate per litre, total amount, bunk name).\n"
        "date: Indian DD/MM/YY or DD/MM/YYYY -> YYYY-MM-DD, a two-digit YY means 20YY.\n"
        "odometer_km: the odometer / dashboard km reading if it is visible in ANY photo (digits only, ignore trip meters if a total is shown); otherwise null.\n"
        "dc_no: the delivery challan / DC / delivery note number. invoice_no: the tax invoice or bill number if one is printed. Read both separately when both are present.\n"
        "plant_name: the AREA / LOCATION of the supplier plant that issued the challan — the locality/town/area from "
        "the plant's address at the TOP (e.g. 'Nachnar', 'IDA Kukatpally'), NOT the company name and NOT the delivery site. "
        "site_name: the BUYER / customer the material is delivered TO (Buyer / Bill to / Ship to / Delivery address).\n"
        "If doc_type is 'challan', fill plant_name, site_name, area, qty (concrete m3), dc_no, invoice_no, out_time; leave the diesel fields null.\n"
        "If doc_type is 'diesel', fill fuel_type, litres, rate, amount, fuel_station; leave the challan fields null.\n"
        "Numbers must be plain (no commas, currency symbols or units).\n"
        "CRITICAL: Transcribe ONLY text you can actually read. If a field is blurry, covered or not clearly legible, "
        "return null for it — NEVER guess or invent a company name, customer name, address or number. "
        "Always return the JSON object only — no explanation, apology or code fences."
    )})

    d, err = await _vision_json(parts)
    if err:
        return err

    doc_type = str(d.get("doc_type", "")).strip().lower()
    if doc_type not in ("challan", "diesel"):
        # Fall back by shape when the model doesn't label it clearly.
        doc_type = "challan" if (d.get("dc_no") or d.get("site_name") or d.get("qty")) else "diesel"
    odo = _scan_int(d.get("odometer_km"))

    # Which labelled photos the model judged unreadable (so the app can re-ask the RIGHT one).
    unclear = []
    raw_unclear = d.get("unclear")
    if isinstance(raw_unclear, list):
        for x in raw_unclear:
            xs = str(x).strip().lower()
            if xs in ("document", "odometer") and xs not in unclear:
                unclear.append(xs)

    if doc_type == "challan":
        data = {
            "date": d.get("date") or "",
            "plant_name": d.get("plant_name") or "",
            "site_name": d.get("site_name") or "",
            "area": d.get("area") or "",
            "qty": _scan_num(d.get("qty")),
            # Prefer the DC number; fall back to the invoice number when no DC number is printed.
            "dc_no": (d.get("dc_no") or d.get("invoice_no") or ""),
            "out_time": d.get("out_time") or "",
            "out_km": odo,
        }
    else:
        data = {
            "date": d.get("date") or "",
            "fuel_type": d.get("fuel_type") or "Diesel",
            "litres": _scan_num(d.get("litres")),
            "rate": _scan_num(d.get("rate")),
            "amount": _scan_num(d.get("amount")),
            "fuel_station": d.get("fuel_station") or "",
            "kilometre": odo,
        }
    return {"success": True, "doc_type": doc_type, "data": data, "unclear": unclear}


@router.post("/api/scan")
async def scan_diesel(
    request: Request,
    receipt: UploadFile | None = File(None),
    odometer: UploadFile | None = File(None),
):
    """Read the diesel receipt photo (+ optional odometer photo) with AI vision
    and return extracted fields for the driver to review before saving. Creates
    nothing — the driver still taps Submit (which goes through /api/diesel)."""
    user = get_driver_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from config import settings
    if not settings.ANTHROPIC_API_KEY:
        return JSONResponse({"error": "Photo scanning isn't set up yet. Ask the office."}, 400)
    import base64, json as _json, httpx, re

    images = []
    async def _add(f, label):
        if f is None:
            return
        content = await f.read()
        if not content:
            return
        mime = (f.content_type or "image/jpeg").lower()
        if "pdf" in mime or not mime.startswith("image/"):
            mime = "image/jpeg"
        images.append((label, mime, base64.standard_b64encode(content).decode()))

    await _add(receipt, "receipt")
    await _add(odometer, "odometer")
    if not images:
        return JSONResponse({"error": "Please add at least the receipt photo."}, 400)

    parts = [{"type": "text", "text": (
        "You are reading photos a truck driver took to log a diesel fill. "
        "There may be a RECEIPT photo and/or an ODOMETER (dashboard km) photo, each labelled below."
    )}]
    for label, mime, b64 in images:
        parts.append({"type": "text", "text": f"--- {label.upper()} PHOTO ---"})
        parts.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
    parts.append({"type": "text", "text": (
        "Return ONLY a JSON object, no prose, no code fences:\n"
        '{"date": "YYYY-MM-DD or null", "fuel_type": "Diesel|Petrol|AdBlue|null", '
        '"litres": number or null, "rate": number or null, "amount": number or null, '
        '"fuel_station": "string or null", "kilometre": integer or null}\n'
        "From the RECEIPT: date (Indian DD/MM/YY or DD/MM/YYYY -> YYYY-MM-DD, two-digit YY means 20YY), "
        "litres is Volume(L), rate is Rs/L, amount is total Rs, fuel_station is the petrol-bunk name, fuel_type is the product. "
        "From the ODOMETER: kilometre is the total odometer reading on the dashboard (digits only, ignore trip meters if a total is shown). "
        "Use null for anything not clearly readable. Numbers must be plain (no commas or currency symbols)."
    )})

    body = {
        "model": settings.OCR_MODEL,
        "max_tokens": 500,
        "output_config": {"effort": "low"},
        "messages": [{"role": "user", "content": parts}],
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
        return JSONResponse({"error": f"Could not reach the scanning service: {e}"}, 502)
    if resp.status_code != 200:
        detail = ""
        try:
            detail = resp.json().get("error", {}).get("message", "")
        except Exception:
            detail = resp.text[:200]
        return JSONResponse({"error": f"Scan failed ({resp.status_code}): {detail}"}, 502)
    try:
        blocks = resp.json().get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    except Exception:
        return JSONResponse({"error": "Unexpected scan response"}, 502)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return JSONResponse({"error": "Couldn't read the photo — please enter the details manually."}, 422)
    try:
        d = _json.loads(m.group(0))
    except Exception:
        return JSONResponse({"error": "Couldn't read the photo — please enter the details manually."}, 422)

    def _num(x):
        try:
            return round(float(x), 2) if x is not None and str(x).strip() != "" else ""
        except Exception:
            return ""
    def _int(x):
        try:
            return int(round(float(str(x).replace(",", "")))) if x is not None and str(x).strip() != "" else ""
        except Exception:
            return ""
    out = {
        "date": d.get("date") or "",
        "fuel_type": d.get("fuel_type") or "Diesel",
        "litres": _num(d.get("litres")),
        "rate": _num(d.get("rate")),
        "amount": _num(d.get("amount")),
        "fuel_station": d.get("fuel_station") or "",
        "kilometre": _int(d.get("kilometre")),
    }
    return {"success": True, "data": out}


@router.post("/api/diesel")
async def add_diesel(request: Request):
    user = get_driver_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    # Strict sync: always use the driver's CURRENT record, never the (possibly
    # stale) session vehicle or a client-supplied VehicleNumber.
    live = _live_driver(request)
    driver_name = str(live.get("DriverName", "")).strip() if live else user.get("driver_name", "")
    vehicle = str(live.get("AssignedVehicle", "")).strip() if live else user.get("assigned_vehicle", "")
    if not vehicle:
        return JSONResponse({"error": "No vehicle assigned to you. Ask the office."}, 400)
    status = (data.get("PaymentStatus") or "Paid").strip() or "Paid"
    station = str(data.get("FuelStation", "")).strip()
    if status == "Unpaid" and not station:
        return JSONResponse({"error": "Enter the fuel station for credit (unpaid) diesel"}, 400)
    # Catch the same bill entered twice (by the driver and/or the admin) — match on
    # the bill's own invariants only (vehicle + date + fuel type + amount).
    from utils.duplicate_check import is_duplicate
    if is_duplicate("FuelEntries", {
        "EntryDate": data.get("Date", datetime.now(_IST).strftime("%Y-%m-%d")),
        "VehicleNumber": vehicle,
        "FuelType": data.get("FuelType", "Diesel"),
        "Amount": data.get("Amount", 0),
    }):
        return JSONResponse({"error": "This fuel entry is already added — duplicate not saved."}, 400)
    fid = gen_id("FUEL")
    vals = {
        "FuelID": fid,
        "EntryDate": data.get("Date", datetime.now(_IST).strftime("%Y-%m-%d")),
        "VehicleNumber": vehicle,
        "DriverName": driver_name,
        "FuelType": data.get("FuelType", "Diesel"),
        "Litres": data.get("Litres", ""),
        "Amount": data.get("Amount", 0),
        "Kilometre": data.get("Kilometre", ""),
        "FuelStation": station,
        "PaymentMode": data.get("PaymentMode", "Cash"),
        "PaymentStatus": status,
        "PaidDate": now_str()[:10] if status == "Paid" else "",
        "CreatedDate": now_str(),
    }
    row = build_row("FuelEntries", vals)
    append_row("FuelEntries", row)
    add_audit_log("CREATE", "FuelEntries", fid,
                  f"Fuel Rs.{data.get('Amount',0)} ({status}) by driver {driver_name}",
                  user["email"])
    return {"success": True, "fuel_id": fid}


# ---------------------------------------------------------------------------
# Delivery Challan / Trip entry — challan photo + odometer (= Out KM).
# In KM & Total KM auto-fill from the NEXT trip's Out KM for the same vehicle.
# ---------------------------------------------------------------------------
@router.post("/api/challan/scan")
async def scan_challan(
    request: Request,
    challan: UploadFile | None = File(None),
    odometer: UploadFile | None = File(None),
):
    """Read the delivery-challan photo (+ odometer photo for Out KM) with AI
    vision and return extracted fields for the driver to review. Saves nothing."""
    user = get_driver_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from config import settings
    if not settings.ANTHROPIC_API_KEY:
        return JSONResponse({"error": "Photo scanning isn't set up yet. Ask the office."}, 400)
    import base64, json as _json, httpx, re

    images = []
    async def _add(f, label):
        if f is None:
            return
        content = await f.read()
        if not content:
            return
        mime = (f.content_type or "image/jpeg").lower()
        if "pdf" in mime or not mime.startswith("image/"):
            mime = "image/jpeg"
        images.append((label, mime, base64.standard_b64encode(content).decode()))

    await _add(challan, "challan")
    await _add(odometer, "odometer")
    if not images:
        return JSONResponse({"error": "Please add at least the delivery-challan photo."}, 400)

    parts = [{"type": "text", "text": (
        "You are reading photos a truck driver took for a delivery trip. "
        "There may be a DELIVERY CHALLAN (DC) photo and/or an ODOMETER (dashboard km) photo, each labelled below."
    )}]
    for label, mime, b64 in images:
        parts.append({"type": "text", "text": f"--- {label.upper()} PHOTO ---"})
        parts.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}})
    parts.append({"type": "text", "text": (
        "Return ONLY a JSON object, no prose, no code fences:\n"
        '{"date": "YYYY-MM-DD or null", "plant_name": "string or null", "site_name": "string or null", "area": "string or null", '
        '"qty": number or null, "dc_no": "string or null", "invoice_no": "string or null", "out_time": "HH:MM 24h or null", '
        '"out_km": integer or null}\n'
        "From the DELIVERY CHALLAN: date (Indian DD/MM/YY or DD/MM/YYYY -> YYYY-MM-DD, two-digit YY means 20YY), "
        "plant_name is the AREA/LOCATION of the supplier plant that issued the challan (the locality/town/area from the "
        "plant's address at the top, e.g. 'Nachnar', 'IDA Kukatpally'), NOT the company name and NOT the delivery site, "
        "site_name is the BUYER/customer the concrete is delivered TO (Buyer/Bill to/Ship to/Delivery address), area is the place/locality, "
        "qty is the quantity of concrete in cubic metres (m3), dc_no is the challan/DC number, "
        "invoice_no is the tax invoice/bill number if one is printed (read both separately when present), "
        "out_time is the dispatch time if printed. "
        "From the ODOMETER: out_km is the total odometer reading on the dashboard (digits only, ignore trip meters if a total is shown). "
        "Numbers must be plain (no commas or units). "
        "CRITICAL: Transcribe ONLY what you can actually read; return null for any field that is blurry, covered or "
        "not clearly legible — NEVER guess or invent a company name, customer name, address or number."
    )})

    body = {
        "model": settings.OCR_MODEL,
        "max_tokens": 500,
        "output_config": {"effort": "low"},
        "messages": [{"role": "user", "content": parts}],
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
        return JSONResponse({"error": f"Could not reach the scanning service: {e}"}, 502)
    if resp.status_code != 200:
        detail = ""
        try:
            detail = resp.json().get("error", {}).get("message", "")
        except Exception:
            detail = resp.text[:200]
        return JSONResponse({"error": f"Scan failed ({resp.status_code}): {detail}"}, 502)
    try:
        blocks = resp.json().get("content", [])
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()
    except Exception:
        return JSONResponse({"error": "Unexpected scan response"}, 502)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if not m:
        return JSONResponse({"error": "Couldn't read the challan — please enter the details manually."}, 422)
    try:
        d = _json.loads(m.group(0))
    except Exception:
        return JSONResponse({"error": "Couldn't read the challan — please enter the details manually."}, 422)

    def _num(x):
        try:
            return round(float(x), 2) if x is not None and str(x).strip() != "" else ""
        except Exception:
            return ""
    def _int(x):
        try:
            return int(round(float(str(x).replace(",", "")))) if x is not None and str(x).strip() != "" else ""
        except Exception:
            return ""
    out = {
        "date": d.get("date") or "",
        "plant_name": d.get("plant_name") or "",
        "site_name": d.get("site_name") or "",
        "area": d.get("area") or "",
        "qty": _num(d.get("qty")),
        # Prefer the DC number; fall back to the invoice number when no DC number is printed.
        "dc_no": (d.get("dc_no") or d.get("invoice_no") or ""),
        "out_time": d.get("out_time") or "",
        "out_km": _int(d.get("out_km")),
    }
    return {"success": True, "data": out}


@router.post("/api/challan")
async def add_challan(request: Request):
    user = get_driver_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    live = _live_driver(request)
    driver_name = str(live.get("DriverName", "")).strip() if live else user.get("driver_name", "")
    vehicle = str(live.get("AssignedVehicle", "")).strip() if live else user.get("assigned_vehicle", "")
    if not vehicle:
        return JSONResponse({"error": "No vehicle assigned to you. Ask the office."}, 400)
    # A delivery challan is always dated by when it's uploaded, never the printed challan date.
    entry_date = datetime.now(_IST).strftime("%Y-%m-%d")
    out_time = str(data.get("OutTime", "")).strip() or datetime.now(_IST).strftime("%H:%M")
    out_km = str(data.get("OutKM", "")).strip()

    # Auto-close the vehicle's most recent OPEN trip: its In KM = this Out KM.
    closed_prev = False
    records = get_all_records("DeliveryChallans")
    opens = [r for r in records
             if str(r.get("VehicleNumber", "")).strip() == vehicle
             and not str(r.get("InKM", "")).strip()]
    opens.sort(key=lambda r: (str(r.get("EntryDate", "")), str(r.get("CreatedDate", ""))))
    if opens and out_km:
        prev = opens[-1]
        res = find_row_by_id("DeliveryChallans", prev.get("ChallanID", ""))
        if res:
            rn, ex = res
            total = ""
            try:
                diff = int(round(float(out_km) - float(ex.get("OutKM") or 0)))
                total = str(diff) if diff >= 0 else ""
            except Exception:
                total = ""
            vals = {**ex, "InKM": out_km, "TotalKM": total, "InTime": out_time, "UpdatedDate": now_str()}
            update_row("DeliveryChallans", rn, build_row("DeliveryChallans", vals))
            closed_prev = True

    cid = gen_id("DC")
    vals = {
        "ChallanID": cid,
        "EntryDate": entry_date,
        "VehicleNumber": vehicle,
        "DriverName": driver_name,
        "PlantName": str(data.get("PlantName", "")).strip(),
        "SiteName": str(data.get("SiteName", "")).strip(),
        "Area": str(data.get("Area", "")).strip(),
        "Qty": str(data.get("Qty", "")).strip(),
        "DcNo": str(data.get("DcNo", "")).strip(),
        "OutKM": out_km,
        "InKM": "",
        "TotalKM": "",
        "OutTime": out_time,
        "InTime": "",
        "CreatedDate": now_str(),
        "UpdatedDate": now_str(),
    }
    append_row("DeliveryChallans", build_row("DeliveryChallans", vals))
    add_audit_log("CREATE", "DeliveryChallans", cid,
                  f"Trip DC {vals['DcNo'] or '-'} to {vals['SiteName'] or '-'} by {driver_name} (Out KM {out_km or '-'})",
                  user["email"])
    return {"success": True, "challan_id": cid, "closed_prev": closed_prev}
