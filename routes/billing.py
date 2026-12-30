from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from services.sheets_service import (
    get_all_records, find_row_by_id, append_row, update_row, delete_row,
    gen_id, now_str, add_audit_log,
)
from utils.templates import templates
from utils.duplicate_check import is_duplicate
from datetime import datetime
from zoneinfo import ZoneInfo
_IST = ZoneInfo("Asia/Kolkata")

router = APIRouter(prefix="/billing", tags=["billing"])


def get_user(request: Request):
    return request.session.get("user")


def next_invoice_number():
    # Continue the existing VIG-<n> sequence rather than emitting a different scheme.
    import re
    records = get_all_records("Billing")
    nums = []
    for r in records:
        m = re.match(r"^VIG-(\d+)$", str(r.get("InvoiceNumber", "")).strip().upper())
        if m:
            nums.append(int(m.group(1)))
    return f"VIG-{(max(nums) + 1) if nums else 1}"


SETTLE_THRESHOLD = 10.0  # a remaining balance at/under this (once paid) is auto-marked Paid


def recalc_bill(bill_id: str):
    result = find_row_by_id("Billing", bill_id)
    if not result:
        return
    row_num, bill = result
    receivables = get_all_records("Receivables")
    paid = sum(float(r.get("Amount", 0) or 0) for r in receivables if str(r.get("BillID", "")) == bill_id)
    total = float(bill.get("TotalAmount", 0) or 0)
    balance = total - paid
    # A leftover under Rs.10 (rounding / TDS shortfall) is treated as settled
    if paid > 0 and balance <= SETTLE_THRESHOLD:
        status = "Paid"
        balance = 0
    elif paid > 0:
        status = "Partial"
    else:
        status = "Pending"
    from services.sheets_service import SHEET_HEADERS
    headers = SHEET_HEADERS["Billing"]
    row_data = [str(bill.get(h, "")) for h in headers]
    row_data[headers.index("PaymentStatus")] = status
    row_data[headers.index("PaidAmount")] = str(paid)
    row_data[headers.index("BalanceAmount")] = str(balance)
    row_data[headers.index("UpdatedDate")] = now_str()
    update_row("Billing", row_num, row_data)


@router.get("")
async def billing_page(request: Request):
    user = get_user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="billing.html", context={"user": user})


@router.get("/api/list")
async def list_bills(
    request: Request,
    date_from: str = "",
    date_to: str = "",
    month: str = "",
    working_month: str = "",
    vehicle: str = "",
    vendor: str = "",
    status: str = "",
    invoice: str = "",
    page: int = 1,
    per_page: int = 25,
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    all_records = get_all_records("Billing")
    records = list(all_records)
    inv_q = invoice.strip().upper()
    if inv_q:
        # Invoice search spans every period — ignore the month/working/date filters
        # so an invoice can be found whatever month is currently selected.
        records = [r for r in records if inv_q in str(r.get("InvoiceNumber", "")).strip().upper()]
    else:
        if month:
            records = [r for r in records if (str(r.get("PaymentMonth", "")) or str(r.get("InvoiceDate", ""))[:7]) == month]
        if working_month:
            records = [r for r in records if str(r.get("WorkingMonth", "")) == working_month]
        if date_from:
            records = [r for r in records if (str(r.get("PaymentMonth", "")) or str(r.get("InvoiceDate", ""))[:7]) >= date_from[:7]]
        if date_to:
            records = [r for r in records if (str(r.get("PaymentMonth", "")) or str(r.get("InvoiceDate", ""))[:7]) <= date_to[:7]]
    from utils.filters import filter_multi
    records = filter_multi(records, "VehicleNumber", vehicle)
    records = filter_multi(records, "VendorName", vendor)
    records = filter_multi(records, "PaymentStatus", status)
    # An invoice is one unit for period filters (month/date), so when any of its
    # bills match, include the rest of the invoice too. But a vehicle/vendor/status
    # filter is a targeted search — only show the bills that actually match, never
    # pull in the invoice's other vehicles.
    if not (vehicle or vendor or status):
        matched_invs = {str(r.get("InvoiceNumber", "")).strip().upper() for r in records if str(r.get("InvoiceNumber", "")).strip()}
        if matched_invs:
            seen_ids = {r.get("BillID") for r in records}
            for r in all_records:
                if str(r.get("InvoiceNumber", "")).strip().upper() in matched_invs and r.get("BillID") not in seen_ids:
                    records.append(r)
                    seen_ids.add(r.get("BillID"))
    records.sort(key=lambda x: (str(x.get("PaymentMonth", "")) or str(x.get("InvoiceDate", ""))[:7]), reverse=True)
    total = len(records)
    total_amount = sum(float(r.get("TotalAmount", 0) or 0) for r in records)
    total_paid = sum(float(r.get("PaidAmount", 0) or 0) for r in records)
    total_balance = sum(float(r.get("BalanceAmount", 0) or 0) for r in records)
    # attach receivables to each bill
    all_recv = get_all_records("Receivables")
    recv_by_bill = {}
    for r in all_recv:
        bid = r.get("BillID", "")
        if bid:
            recv_by_bill.setdefault(bid, []).append({
                "ReceivableID": r.get("ReceivableID", ""),
                "ReceiveDate": r.get("ReceiveDate", ""),
                "PaymentMonth": r.get("PaymentMonth", "") or str(r.get("ReceiveDate", ""))[:7],
                "Amount": r.get("Amount", "0"),
            })
    # group-aware pagination: bills of one invoice always stay on the same page
    grouped = {}
    group_order = []
    for r in records:
        key = str(r.get("InvoiceNumber", "")).strip().upper() or f"#{r.get('BillID', '')}"
        if key not in grouped:
            grouped[key] = []
            group_order.append(key)
        grouped[key].append(r)
    pages = [[]]
    for key in group_order:
        if pages[-1] and len(pages[-1]) + len(grouped[key]) > per_page:
            pages.append([])
        pages[-1].extend(grouped[key])
    total_pages = len(pages)
    paginated = pages[page - 1] if 1 <= page <= total_pages else []
    for b in paginated:
        b["_receivables"] = recv_by_bill.get(b.get("BillID", ""), [])
    return {
        "bills": paginated,
        "total": total,
        "page": page,
        "total_pages": total_pages,
        "total_amount": total_amount,
        "total_paid": total_paid,
        "total_balance": total_balance,
    }


def _filter_bills(all_records, month="", working_month="", date_from="", date_to="",
                  vehicle="", vendor="", status="", invoice=""):
    """Apply the Billing list filters (shared by list + exports). Period filters
    use PaymentMonth (falling back to InvoiceDate's month), matching the list.
    An invoice search spans every period (month/date filters are ignored)."""
    from utils.filters import filter_multi
    records = list(all_records)
    inv_q = (invoice or "").strip().upper()
    if inv_q:
        records = [r for r in records if inv_q in str(r.get("InvoiceNumber", "")).strip().upper()]
    else:
        if month:
            records = [r for r in records if (str(r.get("PaymentMonth", "")) or str(r.get("InvoiceDate", ""))[:7]) == month]
        if working_month:
            records = [r for r in records if str(r.get("WorkingMonth", "")) == working_month]
        if date_from:
            records = [r for r in records if (str(r.get("PaymentMonth", "")) or str(r.get("InvoiceDate", ""))[:7]) >= date_from[:7]]
        if date_to:
            records = [r for r in records if (str(r.get("PaymentMonth", "")) or str(r.get("InvoiceDate", ""))[:7]) <= date_to[:7]]
    records = filter_multi(records, "VehicleNumber", vehicle)
    records = filter_multi(records, "VendorName", vendor)
    records = filter_multi(records, "PaymentStatus", status)
    # For a pure period filter, pull in the rest of each matched invoice (same as list)
    if not (vehicle or vendor or status):
        matched = {str(r.get("InvoiceNumber", "")).strip().upper() for r in records if str(r.get("InvoiceNumber", "")).strip()}
        if matched:
            seen = {r.get("BillID") for r in records}
            for r in all_records:
                if str(r.get("InvoiceNumber", "")).strip().upper() in matched and r.get("BillID") not in seen:
                    records.append(r); seen.add(r.get("BillID"))
    records.sort(key=lambda x: (str(x.get("PaymentMonth", "")) or str(x.get("InvoiceDate", ""))[:7]), reverse=True)
    return records


_EXPORT_COLS = [
    "InvoiceNumber", "InvoiceDate", "PaymentMonth", "WorkingMonth", "VehicleNumber",
    "VendorName", "FixedAmount", "VariableAmount", "Tollgates", "TrafficChallan",
    "SubTotal", "SGST", "CGST", "TDS", "TotalAmount", "PaidAmount", "BalanceAmount",
    "PaymentStatus",
]
_EXPORT_NUM = ["FixedAmount", "VariableAmount", "Tollgates", "TrafficChallan", "SubTotal",
               "SGST", "CGST", "TDS", "TotalAmount", "PaidAmount", "BalanceAmount"]


@router.get("/api/export/excel")
async def export_bills_excel(
    request: Request, month: str = "", working_month: str = "", date_from: str = "",
    date_to: str = "", vehicle: str = "", vendor: str = "", status: str = "", invoice: str = "",
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    import io
    from fastapi.responses import StreamingResponse
    from utils.exports import to_numeric_df, filtered_filename
    bills = _filter_bills(get_all_records("Billing"), month, working_month, date_from, date_to, vehicle, vendor, status, invoice)
    data = [{c: b.get(c, "") for c in _EXPORT_COLS} for b in bills]
    df = to_numeric_df(data or [{c: "" for c in _EXPORT_COLS}], _EXPORT_NUM)[_EXPORT_COLS]
    buf = io.BytesIO()
    df.to_excel(buf, index=False, engine="openpyxl")
    buf.seek(0)
    fname = filtered_filename("billing", month=month, date_from=date_from, date_to=date_to,
                              vehicle=vehicle, extra=[vendor, status,
                              ("work" + working_month if working_month else "")]) + ".xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@router.get("/api/export/pdf")
async def export_bills_pdf(
    request: Request, month: str = "", working_month: str = "", date_from: str = "",
    date_to: str = "", vehicle: str = "", vendor: str = "", status: str = "", invoice: str = "",
):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    import io
    from fastapi.responses import StreamingResponse
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet
    from utils.exports import filtered_filename
    bills = _filter_bills(get_all_records("Billing"), month, working_month, date_from, date_to, vehicle, vendor, status, invoice)

    def safe(v, limit=22):
        return str(v or "").encode("ascii", "ignore").decode("ascii")[:limit]

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4))
    styles = getSampleStyleSheet()
    elements = [Paragraph("Vigneshwara Enterprises - Billing Report", styles["Title"]), Spacer(1, 16)]
    header = ["Invoice", "Date", "Pay Mon", "Vehicle", "Vendor", "SubTotal", "GST", "TDS", "Total", "Paid", "Balance", "Status"]
    data = [header]
    t_total = t_paid = t_bal = 0.0
    for b in bills:
        total = float(b.get("TotalAmount", 0) or 0)
        paid = float(b.get("PaidAmount", 0) or 0)
        bal = float(b.get("BalanceAmount", 0) or 0)
        gst = float(b.get("SGST", 0) or 0) + float(b.get("CGST", 0) or 0)
        t_total += total; t_paid += paid; t_bal += bal
        data.append([
            safe(b.get("InvoiceNumber"), 16), safe(b.get("InvoiceDate"), 11),
            safe(b.get("PaymentMonth"), 8), safe(b.get("VehicleNumber"), 12),
            safe(b.get("VendorName"), 18),
            f"{float(b.get('SubTotal',0) or 0):,.0f}", f"{gst:,.0f}",
            f"{float(b.get('TDS',0) or 0):,.0f}", f"{total:,.0f}",
            f"{paid:,.0f}", f"{bal:,.0f}", safe(b.get("PaymentStatus"), 10),
        ])
    data.append(["", "", "", "", "Total", "", "", "", f"{t_total:,.0f}", f"{t_paid:,.0f}", f"{t_bal:,.0f}", ""])
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#FFD54F")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#FFF9C4")),
        ("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -2), [colors.white, colors.HexColor("#FFFDE7")]),
    ]))
    elements.append(table)
    doc.build(elements)
    buf.seek(0)
    fname = filtered_filename("billing", month=month, date_from=date_from, date_to=date_to,
                              vehicle=vehicle, extra=[vendor, status,
                              ("work" + working_month if working_month else "")]) + ".pdf"
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@router.get("/api/invoice-docs")
async def invoice_docs(request: Request):
    """Map of InvoiceNumber -> uploaded invoice documents, so the Billing page can
    flag invoices that have no invoice document attached."""
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    from services.db import execute
    out = {}
    try:
        rows = execute(
            "SELECT doc_id, entity_id, file_name, uploaded_date FROM document_files "
            "WHERE entity_type = %s ORDER BY uploaded_date DESC",
            ["Invoice"], fetch=True,
        )
        for r in (rows or []):
            inv = str(r["entity_id"]).strip().upper()
            if inv:
                out.setdefault(inv, []).append({
                    "doc_id": r["doc_id"], "file_name": r["file_name"],
                    "uploaded_date": r.get("uploaded_date", ""),
                })
    except Exception:
        # document_files table may not exist yet (no upload has created it) -> no docs
        out = {}
    return {"docs": out}


@router.post("/api/add")
async def add_bill(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    fixed = float(data.get("FixedAmount", 0) or 0)
    variable = float(data.get("VariableAmount", 0) or 0)
    challan = float(data.get("TrafficChallan", 0) or 0)
    tolls = float(data.get("Tollgates", 0) or 0)
    sub_total = fixed + variable + tolls + challan
    sgst = round(sub_total * 0.09, 2)
    cgst = round(sub_total * 0.09, 2)
    tds = float(data.get("TDS", 0) or 0)
    total = round(sub_total + sgst + cgst - tds, 2)
    inv_num = (data.get("InvoiceNumber", "") or next_invoice_number()).strip().upper()
    bid = gen_id("BILL")
    from services.sheets_service import build_row
    vals = {**data, "BillID": bid, "InvoiceNumber": inv_num, "FixedAmount": fixed, "VariableAmount": variable, "TrafficChallan": challan, "Tollgates": tolls, "SubTotal": sub_total, "SGST": sgst, "CGST": cgst, "TDS": tds, "TotalAmount": total, "PaymentStatus": "Pending", "PaidAmount": 0, "BalanceAmount": total, "CreatedDate": now_str(), "UpdatedDate": now_str()}
    row = build_row("Billing", vals)
    append_row("Billing", row)
    add_audit_log("CREATE", "Billing", bid, f"Bill {inv_num} ₹{total} for {data.get('VendorName','')}", user["email"])
    return {"success": True, "bill_id": bid, "invoice_number": inv_num}


@router.post("/api/add-invoice")
async def add_invoice_bills(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    items = data.get("items") or []
    if not items:
        return JSONResponse({"error": "Add at least one vehicle bill"}, 400)
    inv_num = (data.get("InvoiceNumber", "") or next_invoice_number()).strip().upper()
    # block duplicate vehicle bills on the same invoice
    existing_bills = get_all_records("Billing")
    billed_vehicles = {
        str(b.get("VehicleNumber", "")).strip().upper()
        for b in existing_bills
        if str(b.get("InvoiceNumber", "")).strip().upper() == inv_num
    }
    seen_in_batch = set()
    dups = []
    for it in items:
        v = str(it.get("VehicleNumber", "")).strip().upper()
        if v in billed_vehicles or v in seen_in_batch:
            dups.append(it.get("VehicleNumber", ""))
        seen_in_batch.add(v)
    if dups:
        return JSONResponse({"error": f"Already billed in {inv_num}: {', '.join(dups)}. Edit the existing bill instead."}, 400)
    from services.sheets_service import build_row
    # Optional invoice-level GST override -> split across items in proportion to their subtotal
    def _ov(key):
        v = data.get(key, "")
        return float(v) if str(v).strip() != "" else None
    sgst_override, cgst_override = _ov("SGSTOverride"), _ov("CGSTOverride")
    grand_sub = sum(float(i.get("FixedAmount", 0) or 0) + float(i.get("VariableAmount", 0) or 0)
                    + float(i.get("TrafficChallan", 0) or 0) + float(i.get("Tollgates", 0) or 0) for i in items)
    created = []
    for it in items:
        fixed = float(it.get("FixedAmount", 0) or 0)
        variable = float(it.get("VariableAmount", 0) or 0)
        challan = float(it.get("TrafficChallan", 0) or 0)
        tolls = float(it.get("Tollgates", 0) or 0)
        sub_total = fixed + variable + tolls + challan
        prop = (sub_total / grand_sub) if grand_sub > 0 else (1 / len(items))
        sgst = round(sgst_override * prop, 2) if sgst_override is not None else round(sub_total * 0.09, 2)
        cgst = round(cgst_override * prop, 2) if cgst_override is not None else round(sub_total * 0.09, 2)
        tds = float(it.get("TDS", 0) or 0)
        total = round(sub_total + sgst + cgst - tds, 2)
        bid = gen_id("BILL")
        vals = {
            "BillID": bid, "InvoiceNumber": inv_num,
            "BillType": data.get("BillType", ""),
            "InvoiceDate": data.get("InvoiceDate", ""),
            "PaymentMonth": data.get("PaymentMonth", ""),
            "WorkingMonth": data.get("WorkingMonth", ""),
            "VehicleNumber": it.get("VehicleNumber", ""),
            "VendorName": it.get("VendorName", ""),
            "FixedAmount": fixed, "VariableAmount": variable,
            "TrafficChallan": challan, "Tollgates": tolls,
            "SubTotal": sub_total, "SGST": sgst, "CGST": cgst, "TDS": tds,
            "TotalAmount": total, "PaymentStatus": "Pending",
            "PaidAmount": 0, "BalanceAmount": total,
            "Description": data.get("Description", ""),
            "CreatedDate": now_str(), "UpdatedDate": now_str(),
        }
        append_row("Billing", build_row("Billing", vals))
        created.append(bid)
    add_audit_log("CREATE", "Billing", inv_num, f"Invoice {inv_num} created with {len(created)} vehicle bill(s)", user["email"])
    return {"success": True, "invoice_number": inv_num, "bill_ids": created}


@router.put("/api/{bill_id}")
async def update_bill(request: Request, bill_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("Billing", bill_id)
    if not result:
        return JSONResponse({"error": "Bill not found"}, 404)
    row_num, existing = result
    # Partial update (e.g. just PaymentMonth from inline edit)
    if data.get("_partial"):
        from services.sheets_service import build_row
        vals = {**existing, **{k: v for k, v in data.items() if k != "_partial"}, "UpdatedDate": now_str()}
        row = build_row("Billing", vals)
        update_row("Billing", row_num, row)
        return {"success": True}
    fixed = float(data.get("FixedAmount", 0) or 0)
    variable = float(data.get("VariableAmount", 0) or 0)
    challan = float(data.get("TrafficChallan", 0) or 0)
    tolls = float(data.get("Tollgates", 0) or 0)
    sub_total = fixed + variable + tolls + challan
    # SGST/CGST default to 9% but can be overridden from the form
    sgst = round(float(data["SGST"]), 2) if str(data.get("SGST", "")).strip() != "" else round(sub_total * 0.09, 2)
    cgst = round(float(data["CGST"]), 2) if str(data.get("CGST", "")).strip() != "" else round(sub_total * 0.09, 2)
    tds = float(data.get("TDS", 0) or 0)
    total = round(sub_total + sgst + cgst - tds, 2)
    paid = float(existing.get("PaidAmount", 0) or 0)
    balance = total - paid
    if not data.get("_statusOverride") and paid > 0 and balance <= SETTLE_THRESHOLD:
        balance = 0
    status = data.get("_statusOverride") or ("Paid" if (paid > 0 and balance <= SETTLE_THRESHOLD) else "Partial" if paid > 0 else "Pending")
    from services.sheets_service import build_row
    vals = {**existing, **{k: v for k, v in data.items() if not k.startswith("_")}, "BillID": bill_id, "InvoiceNumber": (data.get("InvoiceNumber", existing.get("InvoiceNumber", "")) or "").strip().upper(), "FixedAmount": fixed, "VariableAmount": variable, "TrafficChallan": challan, "Tollgates": tolls, "SubTotal": sub_total, "SGST": sgst, "CGST": cgst, "TDS": tds, "TotalAmount": total, "PaymentStatus": status, "PaidAmount": paid, "BalanceAmount": balance, "CreatedDate": existing.get("CreatedDate", now_str()), "UpdatedDate": now_str()}
    row = build_row("Billing", vals)
    update_row("Billing", row_num, row)
    # Marking a bill Paid records the outstanding balance as a received payment,
    # so received/balance totals stay consistent with the status
    if data.get("_statusOverride") == "Paid" and balance > 0:
        rid = gen_id("RCV")
        recv_vals = {
            "ReceivableID": rid,
            "ReceiveDate": datetime.now(_IST).strftime("%Y-%m-%d"),
            "PaymentMonth": str(vals.get("PaymentMonth", "")) or datetime.now(_IST).strftime("%Y-%m"),
            "BillID": bill_id,
            "VendorName": vals.get("VendorName", ""),
            "Amount": balance,
            "PaymentMode": "Adjustment",
            "Description": "Auto entry — bill marked as Paid",
            "CreatedDate": now_str(),
        }
        append_row("Receivables", build_row("Receivables", recv_vals))
        add_audit_log("CREATE", "Receivables", rid, f"Auto payment ₹{balance} (bill marked Paid)", user["email"])
        recalc_bill(bill_id)
    add_audit_log("UPDATE", "Billing", bill_id, f"Bill updated ₹{total}", user["email"])
    return {"success": True}


@router.put("/api/invoice/{inv_num}/description")
async def update_invoice_description(request: Request, inv_num: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    desc = data.get("InvoiceDescription", "")
    inv_num = inv_num.strip().upper()
    all_bills = get_all_records("Billing")
    from services.sheets_service import build_row
    updated = 0
    for bill in all_bills:
        if str(bill.get("InvoiceNumber", "")).upper() == inv_num:
            result = find_row_by_id("Billing", bill["BillID"])
            if result:
                row_num, existing = result
                vals = {**existing, "InvoiceDescription": desc, "UpdatedDate": now_str()}
                row = build_row("Billing", vals)
                update_row("Billing", row_num, row)
                updated += 1
    add_audit_log("UPDATE", "Billing", inv_num, f"Invoice description updated for {inv_num}", user["email"])
    return {"success": True, "updated": updated}


@router.delete("/api/{bill_id}")
async def delete_bill(request: Request, bill_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("Billing", bill_id)
    if not result:
        return JSONResponse({"error": "Bill not found"}, 404)
    row_num, record = result
    delete_row("Billing", row_num)
    add_audit_log("DELETE", "Billing", bill_id, f"Bill {record.get('InvoiceNumber','')} deleted", user["email"])
    return {"success": True}


@router.get("/api/receivables")
async def list_receivables(request: Request, bill_id: str = "", vendor: str = "", payment_month: str = ""):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    records = get_all_records("Receivables")
    if bill_id:
        records = [r for r in records if str(r.get("BillID", "")) == bill_id]
    from utils.filters import filter_multi
    records = filter_multi(records, "VendorName", vendor)
    if payment_month:
        records = [r for r in records if (str(r.get("PaymentMonth", "")) or str(r.get("ReceiveDate", ""))[:7]) == payment_month]
    # enrich with InvoiceNumber from Billing
    bills = get_all_records("Billing")
    bill_map = {b.get("BillID", ""): b for b in bills}
    for r in records:
        bid = r.get("BillID", "")
        bill = bill_map.get(bid, {})
        r["InvoiceNumber"] = bill.get("InvoiceNumber", "")
        r["BillType"] = bill.get("BillType", "")
        r["VehicleNumber"] = bill.get("VehicleNumber", r.get("VehicleNumber", ""))
        r["PaymentMonth"] = r.get("PaymentMonth", "") or str(r.get("ReceiveDate", ""))[:7]
        r["WorkingMonth"] = bill.get("WorkingMonth", "")
    records.sort(key=lambda x: (str(x.get("InvoiceNumber", "")), str(x.get("ReceiveDate", ""))))
    total_received = sum(float(r.get("Amount", 0) or 0) for r in records)
    # invoice-level payment status (all bills of the invoice combined)
    invoice_status = {}
    for b in bills:
        inv = str(b.get("InvoiceNumber", "") or "")
        if not inv:
            continue
        s = invoice_status.setdefault(inv, {"total": 0.0, "paid": 0.0, "balance": 0.0})
        s["total"] += float(b.get("TotalAmount", 0) or 0)
        s["paid"] += float(b.get("PaidAmount", 0) or 0)
        s["balance"] += float(b.get("BalanceAmount", 0) or 0)
    for inv, s in invoice_status.items():
        if s["paid"] > 0 and s["balance"] <= 0:
            s["status"] = "Fully Received"
        elif s["paid"] > 0:
            s["status"] = "Partially Received"
        else:
            s["status"] = "Pending"
    return {"receivables": records, "total_received": total_received, "invoice_status": invoice_status}


@router.post("/api/receivables/add")
async def add_receivable(request: Request):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    payment_month = data.get("PaymentMonth", "") or str(data.get("ReceiveDate", ""))[:7]
    from services.sheets_service import build_row
    bill_id = data.get("BillID", "")

    # Explicit per-invoice split (multi-vendor): client sends InvoiceSplits =
    # [{invoice, amount}] (amounts already resolved from the percentages). Each
    # invoice's amount is split across its own unpaid bills by balance, and the
    # receivable's vendor is taken from each bill (so vendors can differ).
    splits = data.get("InvoiceSplits") or []
    if splits:
        all_bills = get_all_records("Billing")
        bills_by_inv = {}
        for b in all_bills:
            inv = str(b.get("InvoiceNumber", "")).strip().upper()
            if inv:
                bills_by_inv.setdefault(inv, []).append(b)
        created = []
        used_invoices = 0
        skip_keys = ("InvoiceSplits", "Invoices", "Vendors", "BillID")
        for sp in splits:
            inv = str(sp.get("invoice", "")).strip().upper()
            inv_amount = float(sp.get("amount", 0) or 0)
            if not inv or inv_amount <= 0:
                continue
            inv_bills = [b for b in bills_by_inv.get(inv, []) if b.get("PaymentStatus") != "Paid"]
            if not inv_bills:
                continue
            used_invoices += 1
            total_balance = sum(float(b.get("BalanceAmount", 0) or 0) for b in inv_bills)
            acc = 0.0
            for i, b in enumerate(inv_bills):
                bill_balance = float(b.get("BalanceAmount", 0) or 0)
                proportion = (bill_balance / total_balance) if total_balance > 0 else (1 / len(inv_bills))
                # last bill absorbs the rounding remainder so the invoice's split is exact
                if i == len(inv_bills) - 1:
                    split_amount = round(inv_amount - acc, 2)
                else:
                    split_amount = round(inv_amount * proportion, 2)
                    acc += split_amount
                rid = gen_id("RCV")
                bill_pay_month = str(b.get("PaymentMonth", "")).strip() or str(b.get("InvoiceDate", ""))[:7] or payment_month
                vals = {k: v for k, v in data.items() if k not in skip_keys}
                vals.update({
                    "ReceivableID": rid, "BillID": b["BillID"], "Amount": split_amount,
                    "VendorName": b.get("VendorName", ""),
                    "PaymentMonth": bill_pay_month,
                    "PaymentMode": data.get("PaymentMode", "Bank Transfer"),
                    "Description": (data.get("Description", "") + f" [{b.get('InvoiceNumber','')}]").strip(),
                    "CreatedDate": now_str(),
                })
                append_row("Receivables", build_row("Receivables", vals))
                recalc_bill(b["BillID"])
                created.append(rid)
        if not created:
            return JSONResponse({"error": "No unpaid bills found for the selected invoice(s)"}, 400)
        add_audit_log("CREATE", "Receivables",
                      ",".join(sorted({str(s.get("invoice", "")).strip().upper() for s in splits if s.get("invoice")})),
                      f"Payment split across {used_invoices} invoice(s) / {len(created)} bill(s)", user["email"])
        return {"success": True, "receivable_ids": created, "split_count": len(created), "invoice_count": used_invoices}

    # Multi-invoice payment: one payment split across all unpaid bills of the selected invoices
    invoices = data.get("Invoices") or []
    invoices = [str(i).strip().upper() for i in invoices if str(i).strip()]
    if invoices:
        inv_set = set(invoices)
        all_bills = get_all_records("Billing")
        inv_bills = [b for b in all_bills
                     if str(b.get("InvoiceNumber", "")).strip().upper() in inv_set and b.get("PaymentStatus") != "Paid"]
        if not inv_bills:
            return JSONResponse({"error": "No unpaid bills found for the selected invoice(s)"}, 400)
        total_balance = sum(float(b.get("BalanceAmount", 0) or 0) for b in inv_bills)
        total_payment = float(data.get("Amount", 0) or 0)
        created = []
        for b in inv_bills:
            bill_balance = float(b.get("BalanceAmount", 0) or 0)
            proportion = (bill_balance / total_balance) if total_balance > 0 else (1 / len(inv_bills))
            split_amount = round(total_payment * proportion, 2)
            rid = gen_id("RCV")
            # attribute the receivable to the invoice's own payment month (form no longer asks it)
            bill_pay_month = str(b.get("PaymentMonth", "")).strip() or str(b.get("InvoiceDate", ""))[:7] or payment_month
            vals = {**{k: v for k, v in data.items() if k != "Invoices"},
                    "ReceivableID": rid, "BillID": b["BillID"], "Amount": split_amount,
                    "PaymentMonth": bill_pay_month, "PaymentMode": data.get("PaymentMode", "Bank Transfer"),
                    "Description": (data.get("Description", "") + f" [{b.get('InvoiceNumber','')}]").strip(),
                    "CreatedDate": now_str()}
            append_row("Receivables", build_row("Receivables", vals))
            recalc_bill(b["BillID"])
            created.append(rid)
        add_audit_log("CREATE", "Receivables", ",".join(invoices),
                      f"Payment ₹{total_payment} split across {len(inv_bills)} bill(s) of {len(inv_set)} invoice(s)", user["email"])
        return {"success": True, "receivable_ids": created, "split_count": len(created), "invoice_count": len(inv_set)}

    # Invoice-level payment: split proportionally across all bills under this invoice
    if str(bill_id).startswith("INV:"):
        inv_num = bill_id[4:].strip().upper()
        all_bills = get_all_records("Billing")
        inv_bills = [b for b in all_bills if str(b.get("InvoiceNumber", "")).upper() == inv_num and b.get("PaymentStatus") != "Paid"]
        if not inv_bills:
            return JSONResponse({"error": "No unpaid bills found for this invoice"}, 400)
        total_balance = sum(float(b.get("BalanceAmount", 0) or 0) for b in inv_bills)
        total_payment = float(data.get("Amount", 0) or 0)
        created = []
        for b in inv_bills:
            bill_balance = float(b.get("BalanceAmount", 0) or 0)
            proportion = (bill_balance / total_balance) if total_balance > 0 else (1 / len(inv_bills))
            split_amount = round(total_payment * proportion, 2)
            rid = gen_id("RCV")
            vals = {**data, "ReceivableID": rid, "BillID": b["BillID"], "Amount": split_amount,
                    "PaymentMonth": payment_month, "PaymentMode": data.get("PaymentMode", "Bank Transfer"),
                    "Description": (data.get("Description", "") + f" [{inv_num}]").strip(),
                    "CreatedDate": now_str()}
            row = build_row("Receivables", vals)
            append_row("Receivables", row)
            recalc_bill(b["BillID"])
            created.append(rid)
        add_audit_log("CREATE", "Receivables", inv_num, f"Invoice payment ₹{total_payment} split across {len(inv_bills)} bills", user["email"])
        return {"success": True, "receivable_ids": created, "split_count": len(created)}

    # Single bill payment
    rid = gen_id("RCV")
    vals = {**data, "ReceivableID": rid, "PaymentMonth": payment_month, "PaymentMode": data.get("PaymentMode", "Bank Transfer"), "CreatedDate": now_str()}
    row = build_row("Receivables", vals)
    append_row("Receivables", row)
    add_audit_log("CREATE", "Receivables", rid, f"Received ₹{data.get('Amount',0)} from {data.get('VendorName','')}", user["email"])
    if bill_id:
        recalc_bill(bill_id)
    return {"success": True, "receivable_id": rid}


@router.put("/api/receivables/{recv_id}")
async def update_receivable(request: Request, recv_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("Receivables", recv_id)
    if not result:
        return JSONResponse({"error": "Not found"}, 404)
    row_num, existing = result
    from services.sheets_service import build_row
    vals = {**existing, **data, "ReceivableID": recv_id}
    row = build_row("Receivables", vals)
    update_row("Receivables", row_num, row)
    add_audit_log("UPDATE", "Receivables", recv_id, f"Receivable updated", user["email"])
    bill_id = str(vals.get("BillID", "") or "")
    if bill_id:
        recalc_bill(bill_id)
    return {"success": True}


@router.delete("/api/receivables/{recv_id}")
async def delete_receivable(request: Request, recv_id: str):
    user = get_user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    result = find_row_by_id("Receivables", recv_id)
    if not result:
        return JSONResponse({"error": "Not found"}, 404)
    row_num, record = result
    bill_id = record.get("BillID", "")
    delete_row("Receivables", row_num)
    add_audit_log("DELETE", "Receivables", recv_id, f"Receivable deleted", user["email"])
    if bill_id:
        recalc_bill(bill_id)
    return {"success": True}
