from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from services.sheets_service import (
    get_all_records, find_row_by_id, append_row, update_row, delete_row,
    gen_id, now_str, add_audit_log,
)
from services.db import execute
from utils.templates import templates
from datetime import datetime
from zoneinfo import ZoneInfo
import io
import zipfile
_IST = ZoneInfo("Asia/Kolkata")

router = APIRouter(prefix="/gst", tags=["gst"])


def get_user(request: Request):
    return request.session.get("user")


def _zip_documents(entity_type, entity_ids: list[str], zip_name: str):
    """Fetch all document files for the given entities and stream them as a ZIP.

    ``entity_type`` may be a single string or a list of strings. Sales invoice
    PDFs have historically been stored under either ``GSTSale`` or ``Invoice``
    (depending on the upload path), so callers can pass both to catch all of them.
    When an invoice has documents under more than one entity_type, only one copy
    is included (de-duplicated per entity_id).
    """
    if not entity_ids:
        return JSONResponse({"error": "No documents found for this month"}, 404)
    entity_types = [entity_type] if isinstance(entity_type, str) else list(entity_type)
    rows = execute(
        "SELECT doc_id, entity_type, entity_id, doc_type, file_name, file_data "
        "FROM document_files WHERE entity_type = ANY(%s) AND entity_id = ANY(%s) "
        "ORDER BY entity_id, entity_type",
        [entity_types, entity_ids],
        fetch=True,
    ) or []
    if not rows:
        return JSONResponse({"error": "No invoice documents uploaded for this month"}, 404)
    # De-duplicate: one document per entity_id (first match wins, per ORDER BY)
    seen_entities = set()
    unique_rows = []
    for r in rows:
        eid = dict(r).get("entity_id")
        if eid in seen_entities:
            continue
        seen_entities.add(eid)
        unique_rows.append(r)
    rows = unique_rows
    from routes.documents import _build_filename
    buf = io.BytesIO()
    used = {}
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for r in rows:
            row = dict(r)
            name = _build_filename(row)
            # avoid name collisions inside the archive
            if name in used:
                used[name] += 1
                stem, _, ext = name.rpartition(".")
                name = f"{stem}_{used[name]}.{ext}" if stem else f"{name}_{used[name]}"
            else:
                used[name] = 0
            zf.writestr(name, bytes(row["file_data"]))
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{zip_name}"'},
    )


@router.get("")
async def gst_page(request: Request):
    user = get_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="gst.html", context={"user": user})


@router.get("/api/purchases")
async def list_purchases(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    records = get_all_records("GSTpurchases")
    if month:
        records = [r for r in records if str(r.get("InvoiceDate", ""))[:7] == month]
    records.sort(key=lambda x: str(x.get("InvoiceDate", "")), reverse=True)
    total_amount = sum(float(r.get("Amount", 0) or 0) for r in records)
    total_sgst = sum(float(r.get("SGST", 0) or 0) for r in records)
    total_cgst = sum(float(r.get("CGST", 0) or 0) for r in records)
    total = sum(float(r.get("TotalAmount", 0) or 0) for r in records)
    return {
        "purchases": records,
        "total_amount": total_amount,
        "total_sgst": total_sgst,
        "total_cgst": total_cgst,
        "total": total,
    }


@router.get("/api/purchases/zip")
async def download_purchases_zip(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    records = get_all_records("GSTpurchases")
    if month:
        records = [r for r in records if str(r.get("InvoiceDate", ""))[:7] == month]
    ids = [str(r.get("PurchaseID", "")) for r in records if r.get("PurchaseID")]
    label = month or "all"
    return _zip_documents("GSTPurchase", ids, f"gst_input_purchases_{label}.zip")


@router.get("/api/sales/zip")
async def download_sales_zip(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    bills = get_all_records("Billing")
    if month:
        bills = [b for b in bills if str(b.get("InvoiceDate", ""))[:7] == month]
    ids = sorted({str(b.get("InvoiceNumber", "")).upper() for b in bills if b.get("InvoiceNumber")})
    label = month or "all"
    return _zip_documents(["GSTSale", "Invoice"], ids, f"gst_output_sales_{label}.zip")


@router.get("/api/sales")
async def get_sales(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    bills = get_all_records("Billing")
    if month:
        bills = [b for b in bills if str(b.get("InvoiceDate", ""))[:7] == month]
    # Group by InvoiceNumber — one row per invoice
    from collections import defaultdict
    inv_groups = defaultdict(lambda: {"SubTotal": 0, "SGST": 0, "CGST": 0, "TotalAmount": 0, "VendorName": "", "BillType": "", "InvoiceDate": "", "InvoiceNumber": "", "VehicleCount": 0})
    for b in bills:
        inv = str(b.get("InvoiceNumber", "")).upper()
        g = inv_groups[inv]
        g["InvoiceNumber"] = inv
        g["InvoiceDate"] = g["InvoiceDate"] or b.get("InvoiceDate", "")
        g["VendorName"] = g["VendorName"] or b.get("VendorName", "")
        bt = str(b.get("BillType", "") or "")
        if bt and bt not in g["BillType"].split(", "):
            g["BillType"] = g["BillType"] + (", " if g["BillType"] else "") + bt
        g["SubTotal"] += float(b.get("SubTotal", 0) or 0)
        g["SGST"] += float(b.get("SGST", 0) or 0)
        g["CGST"] += float(b.get("CGST", 0) or 0)
        g["TotalAmount"] += float(b.get("TotalAmount", 0) or 0)
        g["VehicleCount"] += 1
    grouped = sorted(inv_groups.values(), key=lambda x: x["InvoiceDate"], reverse=True)
    total_amount = sum(g["SubTotal"] for g in grouped)
    total_sgst = sum(g["SGST"] for g in grouped)
    total_cgst = sum(g["CGST"] for g in grouped)
    total = sum(g["TotalAmount"] for g in grouped)
    return {
        "sales": grouped,
        "total_amount": total_amount,
        "total_sgst": total_sgst,
        "total_cgst": total_cgst,
        "total": total,
    }


@router.get("/api/summary")
async def gst_summary(request: Request, month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    if not month:
        month = datetime.now(_IST).strftime("%Y-%m")
    purchases = get_all_records("GSTpurchases")
    purchases = [r for r in purchases if str(r.get("InvoiceDate", ""))[:7] == month]
    bills = get_all_records("Billing")
    bills = [b for b in bills if str(b.get("InvoiceDate", ""))[:7] == month]
    purchase_sgst = sum(float(r.get("SGST", 0) or 0) for r in purchases)
    purchase_cgst = sum(float(r.get("CGST", 0) or 0) for r in purchases)
    purchase_total_gst = purchase_sgst + purchase_cgst
    sales_sgst = sum(float(b.get("SGST", 0) or 0) for b in bills)
    sales_cgst = sum(float(b.get("CGST", 0) or 0) for b in bills)
    sales_total_gst = sales_sgst + sales_cgst
    sgst_payable = sales_sgst - purchase_sgst
    cgst_payable = sales_cgst - purchase_cgst
    total_payable = sgst_payable + cgst_payable
    return {
        "month": month,
        "purchase_sgst": purchase_sgst,
        "purchase_cgst": purchase_cgst,
        "purchase_total_gst": purchase_total_gst,
        "purchase_count": len(purchases),
        "sales_sgst": sales_sgst,
        "sales_cgst": sales_cgst,
        "sales_total_gst": sales_total_gst,
        "sales_count": len(bills),
        "sgst_payable": sgst_payable,
        "cgst_payable": cgst_payable,
        "total_payable": total_payable,
    }


@router.post("/api/purchases/add")
async def add_purchase(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    amt = float(data.get("Amount", 0) or 0)
    sgst = round(amt * 0.09, 2)
    cgst = round(amt * 0.09, 2)
    if data.get("SGST"):
        sgst = float(data["SGST"])
    if data.get("CGST"):
        cgst = float(data["CGST"])
    total = round(amt + sgst + cgst, 2)
    pid = gen_id("GST")
    from services.sheets_service import build_row
    vals = {**data, "PurchaseID": pid, "Amount": amt, "SGST": sgst, "CGST": cgst, "TotalAmount": total, "CreatedDate": now_str()}
    row = build_row("GSTpurchases", vals)
    append_row("GSTpurchases", row)
    add_audit_log("CREATE", "GSTpurchases", pid, f"GST Purchase ₹{total} from {data.get('CompanyName','')}", user["email"])
    return {"success": True, "purchase_id": pid}


@router.put("/api/purchases/{purchase_id}")
async def update_purchase(request: Request, purchase_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("GSTpurchases", purchase_id)
    if not result:
        return JSONResponse({"error": "Not found"}, 404)
    row_num, existing = result
    amt = float(data.get("Amount", 0) or 0)
    sgst = round(amt * 0.09, 2)
    cgst = round(amt * 0.09, 2)
    if data.get("SGST"):
        sgst = float(data["SGST"])
    if data.get("CGST"):
        cgst = float(data["CGST"])
    total = round(amt + sgst + cgst, 2)
    from services.sheets_service import build_row
    vals = {**existing, **data, "PurchaseID": purchase_id, "Amount": amt, "SGST": sgst, "CGST": cgst, "TotalAmount": total, "CreatedDate": existing.get("CreatedDate", now_str())}
    row = build_row("GSTpurchases", vals)
    update_row("GSTpurchases", row_num, row)
    add_audit_log("UPDATE", "GSTpurchases", purchase_id, f"GST Purchase updated ₹{total}", user["email"])
    return {"success": True}


@router.delete("/api/purchases/{purchase_id}")
async def delete_purchase(request: Request, purchase_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("GSTpurchases", purchase_id)
    if not result:
        return JSONResponse({"error": "Not found"}, 404)
    row_num, record = result
    delete_row("GSTpurchases", row_num)
    add_audit_log("DELETE", "GSTpurchases", purchase_id, "GST Purchase deleted", user["email"])
    return {"success": True}
