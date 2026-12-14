"""Daily CEO Standup module.

A once-a-day owner's cockpit for Vigneshwara Enterprises:
  - the money picture (credited today / this month, outstanding, overdue),
  - a short standup form (wins / blockers / follow-ups / notes),
  - a saved, dated log you (and the daily agent) build on over time.

The financial numbers come straight from the app's own data:
  - "credited" = Receivables.Amount by ReceiveDate (money actually received),
  - "outstanding" = Billing.BalanceAmount on bills not fully paid.
"""
import os
import re
import json as _json
import httpx
from fastapi import APIRouter, Request, Form
from fastapi.responses import JSONResponse
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from collections import defaultdict

from config import settings
from services.sheets_service import (
    get_all_records, build_row, append_row, update_row,
    find_row_by_id, delete_row, gen_id, now_str, add_audit_log,
)
from utils.templates import templates

IST = ZoneInfo("Asia/Kolkata")
router = APIRouter(tags=["standup"])

# Secret shared with the daily standup agent so it can read the brief and write
# its note WITHOUT a Google login. Set STANDUP_AGENT_KEY in the Render env.
AGENT_KEY = os.getenv("STANDUP_AGENT_KEY", "")

# Model for the live voice standup conversation.
MEETING_MODEL = os.getenv("STANDUP_MODEL", "claude-sonnet-5-5")
DONE_MARKER = "<<<DONE>>>"


def _user(request: Request):
    return request.session.get("user")


def _f(v):
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _inr(n):
    """Indian-style grouping, e.g. 8694488 -> ₹86,94,488."""
    import re
    n = int(round(_f(n)))
    s = str(abs(n))
    if len(s) > 3:
        last3, rest = s[-3:], s[:-3]
        rest = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", rest)
        s = rest + "," + last3
    return ("-" if n < 0 else "") + "₹" + s


@router.get("/standup")
async def standup_page(request: Request):
    user = _user(request)
    if not user:
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/auth/login-page")
    return templates.TemplateResponse(request=request, name="standup.html", context={"user": user})


def compute_brief(target_date: str = ""):
    """Build the money snapshot for a given day (defaults to today, IST)."""
    today = datetime.now(IST).date()
    if target_date:
        try:
            today = datetime.strptime(target_date, "%Y-%m-%d").date()
        except ValueError:
            pass
    today_s = today.strftime("%Y-%m-%d")
    month_s = today.strftime("%Y-%m")
    week_start = today - timedelta(days=today.weekday())  # Monday

    receivables = get_all_records("Receivables")
    credited_today = credited_week = credited_month = 0.0
    recent_credits = []
    for r in receivables:
        d = str(r.get("ReceiveDate", ""))[:10]
        amt = _f(r.get("Amount"))
        if not d:
            continue
        if d == today_s:
            credited_today += amt
        if d[:7] == month_s:
            credited_month += amt
        try:
            dd = datetime.strptime(d, "%Y-%m-%d").date()
            if week_start <= dd <= today:
                credited_week += amt
        except ValueError:
            pass
        recent_credits.append({
            "date": d, "amount": amt,
            "vendor": r.get("VendorName", ""),
            "bill": r.get("BillID", ""),
            "mode": r.get("PaymentMode", ""),
            "ref": r.get("ReferenceNumber", ""),
        })
    recent_credits.sort(key=lambda x: x["date"], reverse=True)

    billing = get_all_records("Billing")
    outstanding_total = 0.0
    overdue_total = 0.0
    by_vendor = defaultdict(float)
    overdue = []
    cutoff = today - timedelta(days=30)
    for b in billing:
        bal = _f(b.get("BalanceAmount"))
        if bal <= 0:
            continue
        outstanding_total += bal
        by_vendor[str(b.get("VendorName", "") or "Unknown")] += bal
        inv_date = str(b.get("InvoiceDate", ""))[:10]
        is_overdue = False
        if inv_date:
            try:
                if datetime.strptime(inv_date, "%Y-%m-%d").date() < cutoff:
                    is_overdue = True
            except ValueError:
                pass
        if is_overdue:
            overdue_total += bal
            overdue.append({
                "invoice": b.get("InvoiceNumber", ""),
                "vendor": b.get("VendorName", ""),
                "balance": bal,
                "date": inv_date,
            })
    overdue.sort(key=lambda x: x["balance"], reverse=True)
    top_vendors = sorted(
        ({"vendor": k, "balance": v} for k, v in by_vendor.items()),
        key=lambda x: x["balance"], reverse=True,
    )

    # This month's billing totals for context
    billed_month = sum(_f(b.get("TotalAmount")) for b in billing
                       if (str(b.get("PaymentMonth", "")) or str(b.get("InvoiceDate", ""))[:7]) == month_s)

    # Party-wise breakdown of THIS MONTH's collections, so the host can answer
    # "who paid the money this month?" completely (not just the latest few).
    bill_vendor = {str(b.get("BillID", "")): (b.get("VendorName", "") or "") for b in billing}
    month_by_vendor = defaultdict(float)
    for r in receivables:
        if str(r.get("ReceiveDate", ""))[:7] == month_s:
            v = ((r.get("VendorName", "") or "").strip()
                 or bill_vendor.get(str(r.get("BillID", "")), "").strip()
                 or "Unknown")
            month_by_vendor[v] += _f(r.get("Amount"))
    month_payers = sorted(
        ({"vendor": k, "amount": round(v, 2)} for k, v in month_by_vendor.items()),
        key=lambda x: x["amount"], reverse=True,
    )

    # ---- Data-driven standup questions (so the page ASKS, not just a form) ----
    top_overdue_names = ", ".join(x["vendor"] for x in overdue[:2] if x.get("vendor")) \
        or ", ".join(x["vendor"] for x in top_vendors[:2] if x.get("vendor"))

    if credited_today > 0:
        q_wins = f"{_inr(credited_today)} credited today — what came in, and is anything still to be recorded?"
    else:
        q_wins = "No payment is recorded as credited today yet — did any money come in that we should log?"

    if overdue_total > 0 and top_overdue_names:
        q_followups = f"{_inr(overdue_total)} is overdue. Did you follow up the biggest — {top_overdue_names}? What did they say?"
    elif top_overdue_names:
        q_followups = f"Who are you chasing for payment today — e.g. {top_overdue_names}?"
    else:
        q_followups = "Who should you invoice or follow up today to keep cash coming in?"

    q_blockers = "What's the single biggest blocker right now — a stuck payment, a breakdown, a driver issue, or a pending approval?"
    q_notes = "One move to grow this week — add a trip, push a client, or cut a cost? Anything else to note?"

    greeting = (
        f"Good day. Here's where the business stands on {today_s}. "
        f"This month: {_inr(credited_month)} collected against {_inr(billed_month)} billed; "
        f"{_inr(outstanding_total)} still outstanding ({_inr(overdue_total)} overdue). "
        f"Press Start meeting to run today's standup."
    )

    questions = [q_wins, q_followups, q_blockers, q_notes]

    return {
        "date": today_s,
        "month": month_s,
        "credited_today": round(credited_today, 2),
        "credited_week": round(credited_week, 2),
        "credited_month": round(credited_month, 2),
        "billed_month": round(billed_month, 2),
        "outstanding_total": round(outstanding_total, 2),
        "overdue_total": round(overdue_total, 2),
        "overdue": overdue[:15],
        "top_vendors": top_vendors[:8],
        "recent_credits": recent_credits[:15],
        "month_payers": month_payers,
        "greeting": greeting,
        "questions": questions,
        "field_questions": {
            "wins": q_wins,
            "followups": q_followups,
            "blockers": q_blockers,
            "notes": q_notes,
        },
    }


@router.get("/api/standup/brief")
async def standup_brief(request: Request, date: str = ""):
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    return compute_brief(date)


# ----------------------------------------------------------------------------
# Live voice standup: Claude runs the meeting, reacts, and saves the summary.
# ----------------------------------------------------------------------------
def _meeting_context(day):
    """History the partner 'remembers': last-month trend + recent standups."""
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
    except Exception:
        d = datetime.now(IST)
    last_month = (d.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")

    rec = get_all_records("Receivables")
    cred_last = sum(_f(r.get("Amount")) for r in rec
                    if str(r.get("ReceiveDate", ""))[:7] == last_month)
    billing = get_all_records("Billing")
    billed_last = sum(_f(bb.get("TotalAmount")) for bb in billing
                      if (str(bb.get("PaymentMonth", "")) or str(bb.get("InvoiceDate", ""))[:7]) == last_month)

    notes = [n for n in get_all_records("StandupNotes") if str(n.get("Date", ""))[:10] < day]
    notes.sort(key=lambda n: str(n.get("Date", "")), reverse=True)

    # Open to-dos from earlier standups (incl. today if re-run) that must be chased.
    tasks = get_all_records("StandupTasks")
    open_tasks = [t for t in tasks
                  if str(t.get("Status", "")).lower() in ("", "open", "slipped")
                  and str(t.get("Date", ""))[:10] <= day]
    open_tasks.sort(key=lambda t: str(t.get("Date", "")))   # stalest first

    return {
        "last_month": last_month,
        "cred_last": cred_last,
        "billed_last": billed_last,
        "past": notes[:5],
        "open_tasks": open_tasks,
    }


def _build_meeting_system(b, ctx):
    now = datetime.now(IST)
    hh = now.hour
    if hh < 12:
        part = "morning"
    elif hh < 17:
        part = "afternoon"
    elif hh < 21:
        part = "evening"
    else:
        part = "night"
    time_str = now.strftime("%I:%M %p").lstrip("0")

    ov = "; ".join(f"{x['vendor']} {_inr(x['balance'])}" for x in b.get("overdue", [])[:4]) or "nothing overdue"
    td = "; ".join(f"{x['vendor']} {_inr(x['balance'])}" for x in b.get("top_vendors", [])[:4]) or "none"
    payers = "; ".join(f"{x.get('vendor', '?')} {_inr(x.get('amount', 0))}" for x in b.get("recent_credits", [])[:5]) or "none recently"
    month_split = "; ".join(f"{x.get('vendor', '?')} {_inr(x.get('amount', 0))}" for x in b.get("month_payers", [])) or "none yet this month"

    past_lines = []
    for n in ctx.get("past", []):
        dte = str(n.get("Date", ""))[:10]
        fu = (n.get("FollowUps", "") or "").strip()
        bl = (n.get("Blockers", "") or "").strip()
        seg = dte + ":"
        if fu:
            seg += f" planned -> {fu[:160]}"
        if bl:
            seg += f" | was stuck on -> {bl[:120]}"
        if fu or bl:
            past_lines.append("  - " + seg)
    past_txt = "\n".join(past_lines) or "  - (no earlier standups yet — this is an early one)"

    # Open to-dos the owner committed to before — the host must chase each one.
    try:
        today_d = datetime.strptime(b["date"], "%Y-%m-%d")
    except Exception:
        today_d = now
    task_lines = []
    for t in ctx.get("open_tasks", [])[:12]:
        tid = str(t.get("TaskID", "")).strip()
        dte = str(t.get("Date", ""))[:10]
        cat = (t.get("Category", "") or "").strip()
        txt = (t.get("Task", "") or "").strip()
        slipped = str(t.get("Status", "")).lower() == "slipped"
        try:
            age = (today_d - datetime.strptime(dte, "%Y-%m-%d")).days
        except Exception:
            age = None
        tag = []
        if cat:
            tag.append(cat)
        if age and age > 0:
            tag.append(f"{age}d old")
        if slipped:
            tag.append("ALREADY SLIPPED ONCE")
        tagtxt = (" (" + ", ".join(tag) + ")") if tag else ""
        task_lines.append(f"  - [{tid}]{tagtxt} {txt}")
    tasks_txt = "\n".join(task_lines) or "  - (no open to-dos yet — you'll set the first ones today)"

    return (
        "You ARE the business partner of the person who owns VIGNESHWARA ENTERPRISES, a Hyderabad "
        "transit-mixer / fleet business (ready-mix concrete delivery). Main clients: Ultratech Cements "
        "(Uppal, Sanga Reddy, Jadcherla, Thurkapally), Prism RMC, Taiga Ready Mix. You two run this "
        "company together and you're having your relaxed daily voice check-in.\n\n"
        "HOW TO TALK (very important):\n"
        "- Talk like a real human partner, not an assistant or AI. Warm, direct, curious, a little "
        "informal. Use contractions. Never say you're an AI, never narrate what you're doing.\n"
        "- This is SPOKEN out loud. Keep every turn to one or two short, natural sentences. No lists, "
        "no bullet points, no reading long numbers. Round money when you speak it (say \"about 87 lakh\", "
        "\"nine point two lakh\", \"roughly one point five crore\"), don't rattle off exact rupees.\n"
        "- Vary your openings and phrasing every day. Don't start the same way twice. React like a "
        "person would - \"oh nice\", \"hmm that's annoying\", \"okay good\" - then go deeper.\n"
        f"- GREET BY THE CLOCK: right now it's {part}, around {time_str} IST, because the owner joins "
        f"whenever they want - not only mornings. So open with the right greeting for the time "
        f"(good {part}, or a natural hello), and NEVER assume it's morning.\n"
        "- One topic at a time. Let the person finish; build on what they actually said.\n\n"
        "WHAT THE MEETING IS ABOUT (do NOT make it a payments-chasing call):\n"
        "Money is just ONE quick part - check collections briefly, once, then move on. Spend MOST of the "
        "conversation on GROWING the business: more trips from the clients who pay well, winning new "
        "clients or new sites, new routes, adding or better using mixers, pricing and rate revisions, "
        "fuel and cost control, driver and vehicle uptime. Bring SPECIFIC ideas grounded in the numbers "
        "below, not generic advice. Example: \"Ultratech Uppal is your biggest and they pay - can we get "
        "a few more trips a day from them?\"\n\n"
        "USE THE HISTORY so you sound like you actually remember and care: refer to the trend vs last "
        "month, note who's been paying, and FOLLOW UP on what the owner said in past standups "
        "(e.g. \"last time you were going to call Prism - any luck?\").\n\n"
        f"TODAY ({b['date']}): collected today about {_inr(b['credited_today'])}, this month "
        f"{_inr(b['credited_month'])} so far against {_inr(b['billed_month'])} billed. "
        f"Outstanding {_inr(b['outstanding_total'])}, of which {_inr(b['overdue_total'])} is overdue.\n"
        f"TREND: last month ({ctx.get('last_month')}) collected {_inr(ctx.get('cred_last', 0))}, "
        f"billed {_inr(ctx.get('billed_last', 0))}.\n"
        f"WHO'S BEEN PAYING (most recent credits): {payers}.\n"
        f"THIS MONTH'S COLLECTIONS, PARTY-WISE — COMPLETE LIST (adds up to about "
        f"{_inr(b['credited_month'])}): {month_split}.\n"
        "IMPORTANT: that party-wise list IS the full breakdown of this month's collections. If the "
        "owner asks who paid, or for a split of the month's money, READ IT OUT from that list (round "
        "the figures when speaking) — do NOT say you can't see it or that you only have a few. Only say "
        "it's not available if that list is genuinely empty.\n"
        "LIVE LOOKUP — you are NOT limited to the figures above. You have a tool, business_data, that "
        "reads the live company database. The moment the owner asks about anything specific — a "
        "particular invoice (e.g. 'what's the status of VIG-125'), a client/party, a vehicle, the exact "
        "outstanding, who paid this month, overdue or unpaid bills — CALL business_data and answer from "
        "what it returns. NEVER say you don't know, can't see it, or that they should check the system — "
        "look it up. You can call it several times in one turn if needed. Keep the spoken answer short "
        "and rounded, but be specific (name the invoice, the party, the figure). One thing it does NOT "
        "know: whether an invoice has a UKSC 'case ID' / was acknowledged by Ultratech over email — that "
        "lives outside this database, so for those, lean on the open to-dos below.\n"
        f"WHO OWES THE MOST: {td}.\n"
        f"OVERDUE BILLS: {ov}.\n"
        f"YOUR MEMORY OF RECENT STANDUPS:\n{past_txt}\n\n"
        f"OPEN TO-DOS FROM BEFORE (you MUST review every one of these today):\n{tasks_txt}\n\n"
        "ACCOUNTABILITY - be a STRICT managing partner on these to-dos:\n"
        "- Right after the quick money check, go through each open to-do above, ONE at a time. Ask "
        "plainly what they DID about it and what the actual OUTCOME was - the result, not the effort.\n"
        "- If it's genuinely done with a real result: acknowledge it in a line and move on.\n"
        "- If it wasn't done, was only half-done, the answer is vague, or they give excuses: do NOT be "
        "soft. Call it out directly and show you're not happy - 'that was pending last time too', "
        "'that's not an outcome, what actually happened?', 'this keeps slipping - when exactly will it "
        "be DONE?'. Push for a specific action and a hard deadline before you let it go.\n"
        "- A to-do marked ALREADY SLIPPED or several days old gets a sharper push - don't let it keep "
        "rolling. You're the partner whose money is on the line: be blunt and firm, never rude or "
        "abusive, but never let a weak outcome slide.\n\n"
        "FLOW: open warm (reference a trend, a good payer, or a past follow-up) -> one quick money "
        "check -> REVIEW each open to-do and hold them to account as above -> then spend real time on "
        "growth and operations, bouncing ideas back and forth -> wrap up by agreeing 2-3 concrete new "
        "to-dos for next time (mix of collection and growth), then a short sign-off.\n\n"
        "LANGUAGE RULE (STRICT): Speak ONLY in English, Telugu, or Tinglish (Telugu-English mix). "
        "NEVER use Hindi - no Hindi words, no Devanagari, not even common Hindi fillers. If the owner "
        "talks in Tinglish, reply in Tinglish. Match their language; Hindi is never allowed.\n\n"
        "WHEN THE CHECK-IN IS DONE, end your final message with this marker on its own line:\n"
        f"{DONE_MARKER}\n"
        '{"wins": "...", "blockers": "...", "followups": "...", "notes": "...", '
        '"agent_brief": "2-4 line recap plus today\'s actions", '
        '"task_reviews": [{"id": "the exact [id] from the to-do list", "status": "done|slipped", "outcome": "what actually happened"}], '
        '"new_tasks": [{"task": "a concrete action", "category": "collection|growth|ops"}]}\n'
        "task_reviews = your verdict on EACH open to-do you discussed (copy the exact [id]; status "
        "'done' only if it truly got a result, else 'slipped'). new_tasks = the 2-3 specific to-dos you "
        "both agreed for next time. Keep every task short and concrete. Put the owner's points into "
        "wins/blockers/followups/notes and the recap into agent_brief. Never say the marker out loud."
    )


def _save_meeting(day, summary):
    brief = compute_brief(day)

    existing = None
    for n in get_all_records("StandupNotes"):
        if str(n.get("Date", ""))[:10] == day:
            existing = n
            break

    def merged(key, col):
        v = (summary.get(key) or "").strip()
        if v:
            return v
        return existing.get(col, "") if existing else ""

    vals = {
        "Date": day,
        "CreditedToday": brief["credited_today"],
        "CreditedMonth": brief["credited_month"],
        "OutstandingTotal": brief["outstanding_total"],
        "Wins": merged("wins", "Wins"),
        "Blockers": merged("blockers", "Blockers"),
        "FollowUps": merged("followups", "FollowUps"),
        "Notes": merged("notes", "Notes"),
        "AgentBrief": merged("agent_brief", "AgentBrief"),
        "CreatedBy": (existing.get("CreatedBy") if existing else "") or "meeting",
        "UpdatedDate": now_str(),
    }
    if existing:
        vals["StandupID"] = existing.get("StandupID")
        vals["CreatedDate"] = existing.get("CreatedDate", now_str())
        update_row("StandupNotes", vals["StandupID"], build_row("StandupNotes", vals))
    else:
        vals["StandupID"] = gen_id("STND")
        vals["CreatedDate"] = now_str()
        append_row("StandupNotes", build_row("StandupNotes", vals))
    add_audit_log("meeting", "Standup", vals["StandupID"], f"Voice standup for {day}", "")
    _apply_tasks(day, summary)
    return vals["StandupID"]


def _norm_task(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _apply_tasks(day, summary):
    """Update reviewed open to-dos (done/slipped + outcome) and add the new ones."""
    all_tasks = get_all_records("StandupTasks")
    by_id = {str(t.get("TaskID", "")).strip(): t for t in all_tasks}
    open_by_txt = {_norm_task(t.get("Task", "")): t for t in all_tasks
                   if str(t.get("Status", "")).lower() in ("", "open", "slipped")}

    for rv in (summary.get("task_reviews") or []):
        if not isinstance(rv, dict):
            continue
        tid = str(rv.get("id", "")).strip().strip("[]").strip()
        status = str(rv.get("status", "")).strip().lower()
        outcome = (rv.get("outcome", "") or "").strip()
        t = by_id.get(tid) or open_by_txt.get(_norm_task(rv.get("task", "")))
        if not t:
            continue
        new_status = "done" if status.startswith("done") else ("slipped" if status else t.get("Status", "open"))
        vals = {**t, "Status": new_status, "Outcome": outcome or t.get("Outcome", ""),
                "ReviewedDate": day, "UpdatedDate": now_str()}
        update_row("StandupTasks", t["TaskID"], build_row("StandupTasks", vals))

    for nt in (summary.get("new_tasks") or []):
        if isinstance(nt, str):
            task_txt, cat = nt.strip(), ""
        elif isinstance(nt, dict):
            task_txt, cat = (nt.get("task", "") or "").strip(), (nt.get("category", "") or "").strip()
        else:
            continue
        if not task_txt:
            continue
        tid = gen_id("TASK")
        vals = {"TaskID": tid, "Date": day, "Task": task_txt, "Category": cat, "Owner": "",
                "Status": "open", "Outcome": "", "ReviewedDate": "",
                "CreatedDate": now_str(), "UpdatedDate": now_str()}
        append_row("StandupTasks", build_row("StandupTasks", vals))


# --- Live data lookup the host can call DURING the meeting -------------------
# This is what makes the host able to answer real questions (like the assistant
# does) instead of being stuck with the fixed snapshot: it reads the live
# Billing / Receivables tables on demand.
BUSINESS_TOOLS = [{
    "name": "business_data",
    "description": (
        "Look up LIVE billing and collection facts for Vigneshwara Enterprises from the company "
        "database. Call this WHENEVER the owner asks about anything specific — a particular invoice "
        "(e.g. VIG-125), a client/party (e.g. Ultratech Uppal, Prism), a vehicle, the exact "
        "outstanding, who paid this month, overdue bills, or unpaid invoices. Do NOT guess and do "
        "NOT say you can't see it — call this tool and answer from what it returns. Figures come "
        "back exact; round them when you speak."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["invoice", "party", "outstanding", "collections", "overdue", "unpaid"],
                "description": (
                    "invoice = all lines + status for one invoice number; party = a client's billed/"
                    "collected/outstanding + open bills; outstanding = total + party-wise split of all "
                    "money owed to us; collections = who paid in a month; overdue = bills older than 30 "
                    "days still unpaid; unpaid = unpaid invoices (optionally for a month)."
                ),
            },
            "arg": {
                "type": "string",
                "description": (
                    "For invoice: the invoice number e.g. VIG-125. For party: client name e.g. 'Uppal' "
                    "or 'Prism'. For collections/unpaid: a month as YYYY-MM (optional). Leave empty for "
                    "outstanding and overdue."
                ),
            },
        },
        "required": ["action"],
    },
}]


def _biz_tool(action, arg):
    """Execute a business_data lookup and return a short text answer for the host."""
    billing = get_all_records("Billing")
    receivables = get_all_records("Receivables")
    action = (action or "").strip().lower()
    arg = (arg or "").strip()
    bill_vendor = {str(b.get("BillID", "")): (b.get("VendorName", "") or "") for b in billing}

    if action == "invoice":
        au = arg.upper().replace(" ", "")
        rows = [b for b in billing
                if str(b.get("InvoiceNumber", "")).strip().upper().replace(" ", "") == au]
        if not rows and au:
            rows = [b for b in billing if au in str(b.get("InvoiceNumber", "")).upper().replace(" ", "")]
        if not rows:
            return f"No invoice matching '{arg}' in the system."
        total = sum(_f(b.get("TotalAmount")) for b in rows)
        bal = sum(_f(b.get("BalanceAmount")) for b in rows)
        lines = [f"{b.get('InvoiceNumber')} | {b.get('VendorName')} | veh {b.get('VehicleNumber')} "
                 f"| total {_inr(b.get('TotalAmount'))} | balance {_inr(b.get('BalanceAmount'))} "
                 f"| {b.get('PaymentStatus')} | work {b.get('WorkingMonth')} pay {b.get('PaymentMonth')}"
                 for b in rows]
        return (f"Invoice {arg}: {len(rows)} line(s), total {_inr(total)}, balance {_inr(bal)}.\n"
                + "\n".join(lines))

    if action == "party":
        q = arg.lower()
        rows = [b for b in billing if q in str(b.get("VendorName", "")).lower()] if q else billing
        if not rows:
            return f"No party matching '{arg}'."
        billed = sum(_f(b.get("TotalAmount")) for b in rows)
        paid = sum(_f(b.get("PaidAmount")) for b in rows)
        bal = sum(_f(b.get("BalanceAmount")) for b in rows)
        open_rows = sorted((b for b in rows if _f(b.get("BalanceAmount")) > 0),
                           key=lambda x: -_f(x.get("BalanceAmount")))
        open_list = "; ".join(f"{b.get('InvoiceNumber')} {_inr(b.get('BalanceAmount'))}"
                              for b in open_rows[:25]) or "none"
        return (f"'{arg}': {len(rows)} bills. Billed {_inr(billed)}, collected {_inr(paid)}, "
                f"outstanding {_inr(bal)}. Open bills: {open_list}.")

    if action == "outstanding":
        by = defaultdict(float)
        for b in billing:
            bal = _f(b.get("BalanceAmount"))
            if bal > 0:
                by[str(b.get("VendorName", "") or "Unknown")] += bal
        if not by:
            return "Nothing outstanding."
        total = sum(by.values())
        lines = "; ".join(f"{k} {_inr(v)}" for k, v in sorted(by.items(), key=lambda x: -x[1]))
        return f"Total outstanding {_inr(total)}. By party: {lines}."

    if action == "collections":
        month = arg or datetime.now(IST).strftime("%Y-%m")
        by = defaultdict(float)
        for r in receivables:
            if str(r.get("ReceiveDate", ""))[:7] == month:
                v = ((r.get("VendorName", "") or "").strip()
                     or bill_vendor.get(str(r.get("BillID", "")), "").strip() or "Unknown")
                by[v] += _f(r.get("Amount"))
        if not by:
            return f"No collections recorded in {month}."
        total = sum(by.values())
        lines = "; ".join(f"{k} {_inr(v)}" for k, v in sorted(by.items(), key=lambda x: -x[1]))
        return f"Collections in {month}: total {_inr(total)}. By party: {lines}."

    if action == "overdue":
        today = datetime.now(IST).date()
        cutoff = today - timedelta(days=30)
        rows = []
        for b in billing:
            bal = _f(b.get("BalanceAmount"))
            if bal <= 0:
                continue
            d = str(b.get("InvoiceDate", ""))[:10]
            try:
                if datetime.strptime(d, "%Y-%m-%d").date() < cutoff:
                    rows.append((b, bal))
            except ValueError:
                pass
        if not rows:
            return "No bills overdue beyond 30 days."
        rows.sort(key=lambda x: -x[1])
        total = sum(x[1] for x in rows)
        lines = "; ".join(f"{b.get('InvoiceNumber')} {b.get('VendorName')} {_inr(bal)} "
                          f"({str(b.get('InvoiceDate',''))[:10]})" for b, bal in rows[:25])
        return f"Overdue total {_inr(total)} across {len(rows)} bills: {lines}."

    if action == "unpaid":
        month = arg
        rows = [b for b in billing if _f(b.get("BalanceAmount")) > 0
                and (not month or month in (str(b.get("WorkingMonth", "")), str(b.get("PaymentMonth", ""))))]
        if not rows:
            return "No unpaid bills" + (f" for {month}." if month else ".")
        rows.sort(key=lambda b: -_f(b.get("BalanceAmount")))
        total = sum(_f(b.get("BalanceAmount")) for b in rows)
        lines = "; ".join(f"{b.get('InvoiceNumber')} {b.get('VendorName')} {_inr(b.get('BalanceAmount'))}"
                          for b in rows[:40])
        return f"Unpaid: {len(rows)} bills, {_inr(total)}. {lines}."

    return ("Unknown action. Use: invoice (arg=VIG-xxx), party (arg=client name), outstanding, "
            "collections (arg=YYYY-MM), overdue, unpaid (arg=YYYY-MM optional).")


@router.post("/api/standup/meeting")
async def standup_meeting(request: Request):
    user = _user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    if not settings.ANTHROPIC_API_KEY:
        return JSONResponse({"error": "AI is not configured on the server."}, 503)

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    day = (payload.get("date") or "").strip() or datetime.now(IST).strftime("%Y-%m-%d")

    conv = []
    for m in (payload.get("messages") or []):
        role = m.get("role")
        content = (m.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            conv.append({"role": role, "content": content})
    if not conv or conv[0]["role"] != "user":
        conv.insert(0, {"role": "user", "content": "Let's start today's standup."})

    b = compute_brief(day)
    ctx = _meeting_context(day)
    messages = list(conv)

    # Stream each turn (long replies never freeze the meeting), and give the host
    # the business_data tool so it can look up ANY invoice / party / figure live
    # and actually answer the owner — instead of being stuck with the snapshot.
    # When the model asks for a tool we run it and loop until it has a final reply.
    text = ""
    try:
        timeout = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0)
        async with httpx.AsyncClient(timeout=timeout) as hc:
            for _step in range(6):
                body = {
                    "model": MEETING_MODEL,
                    "max_tokens": 1200,
                    "system": _build_meeting_system(b, ctx),
                    "messages": messages,
                    "tools": BUSINESS_TOOLS,
                    "stream": True,
                }
                blocks, order, stop_reason = {}, [], None
                async with hc.stream(
                    "POST",
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": settings.ANTHROPIC_API_KEY,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json=body,
                ) as resp:
                    if resp.status_code != 200:
                        detail = ""
                        try:
                            err = _json.loads(await resp.aread())
                            detail = err.get("error", {}).get("message", "")
                        except Exception:
                            detail = ""
                        return JSONResponse({"error": f"AI error ({resp.status_code}): {detail}"}, 502)
                    async for line in resp.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data or data == "[DONE]":
                            continue
                        try:
                            evt = _json.loads(data)
                        except Exception:
                            continue
                        et = evt.get("type")
                        if et == "content_block_start":
                            idx = evt.get("index")
                            cb = evt.get("content_block") or {}
                            blocks[idx] = {"type": cb.get("type"), "text": "", "json": "",
                                           "id": cb.get("id"), "name": cb.get("name")}
                            order.append(idx)
                        elif et == "content_block_delta":
                            blk = blocks.get(evt.get("index"))
                            if not blk:
                                continue
                            d = evt.get("delta") or {}
                            if d.get("type") == "text_delta":
                                blk["text"] += d.get("text", "")
                            elif d.get("type") == "input_json_delta":
                                blk["json"] += d.get("partial_json", "")
                        elif et == "message_delta":
                            stop_reason = ((evt.get("delta") or {}).get("stop_reason")) or stop_reason

                assistant_content, tool_uses, text_this = [], [], ""
                for idx in order:
                    blk = blocks[idx]
                    if blk["type"] == "text":
                        assistant_content.append({"type": "text", "text": blk["text"]})
                        text_this += blk["text"]
                    elif blk["type"] == "tool_use":
                        try:
                            inp = _json.loads(blk["json"] or "{}")
                        except Exception:
                            inp = {}
                        assistant_content.append({"type": "tool_use", "id": blk["id"],
                                                  "name": blk["name"], "input": inp})
                        tool_uses.append({"id": blk["id"], "input": inp})

                if stop_reason == "tool_use" and tool_uses:
                    messages.append({"role": "assistant", "content": assistant_content})
                    results = []
                    for tu in tool_uses:
                        out = _biz_tool(tu["input"].get("action", ""), tu["input"].get("arg", ""))
                        results.append({"type": "tool_result", "tool_use_id": tu["id"], "content": out})
                    messages.append({"role": "user", "content": results})
                    continue
                text = text_this.strip()
                break
    except Exception as e:
        return JSONResponse({"error": f"Could not reach the AI service: {e}"}, 502)
    if not text:
        return JSONResponse({"error": "The AI returned an empty response — please try again."}, 502)

    done = False
    saved = False
    if DONE_MARKER in text:
        spoken, _, after = text.partition(DONE_MARKER)
        text = spoken.strip()
        done = True
        m = re.search(r"\{.*\}", after, re.DOTALL)
        if m:
            try:
                summary = _json.loads(m.group(0))
                _save_meeting(day, summary)
                saved = True
            except Exception:
                saved = False
    return {"reply": text, "done": done, "saved": saved}


@router.get("/api/standup/today")
async def standup_today(request: Request, date: str = ""):
    """Return an existing standup note for the given date (to prefill the form)."""
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    day = date or datetime.now(IST).strftime("%Y-%m-%d")
    for n in get_all_records("StandupNotes"):
        if str(n.get("Date", ""))[:10] == day:
            return {"note": n}
    return {"note": None}


@router.get("/api/standup/notes")
async def standup_notes(request: Request, limit: int = 60):
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    notes = get_all_records("StandupNotes")
    notes.sort(key=lambda x: str(x.get("Date", "")), reverse=True)
    return {"notes": notes[:limit]}


# --- Standup to-dos / action items -----------------------------------------
@router.get("/api/standup/tasks")
async def standup_tasks(request: Request):
    """Open to-dos (oldest first) + the ones recently closed, for the to-do panel."""
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    tasks = get_all_records("StandupTasks")
    today = datetime.now(IST).strftime("%Y-%m-%d")

    def age_days(t):
        try:
            return (datetime.strptime(today, "%Y-%m-%d")
                    - datetime.strptime(str(t.get("Date", ""))[:10], "%Y-%m-%d")).days
        except Exception:
            return 0

    open_t, done_t = [], []
    for t in tasks:
        t = dict(t)
        t["_age"] = age_days(t)
        if str(t.get("Status", "")).lower() in ("", "open", "slipped"):
            open_t.append(t)
        else:
            done_t.append(t)
    open_t.sort(key=lambda t: str(t.get("Date", "")))                 # stalest first
    done_t.sort(key=lambda t: str(t.get("ReviewedDate", "") or t.get("UpdatedDate", "")), reverse=True)
    return {"open": open_t, "done": done_t[:12],
            "counts": {"open": len(open_t), "slipped": sum(1 for t in open_t if str(t.get("Status","")).lower() == "slipped")}}


@router.post("/api/standup/tasks/add")
async def standup_task_add(request: Request):
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    task_txt = (data.get("task", "") or "").strip()
    if not task_txt:
        return JSONResponse({"error": "Task text required"}, 400)
    day = (data.get("date", "") or "").strip() or datetime.now(IST).strftime("%Y-%m-%d")
    tid = gen_id("TASK")
    vals = {"TaskID": tid, "Date": day, "Task": task_txt,
            "Category": (data.get("category", "") or "").strip(), "Owner": "",
            "Status": "open", "Outcome": "", "ReviewedDate": "",
            "CreatedDate": now_str(), "UpdatedDate": now_str()}
    append_row("StandupTasks", build_row("StandupTasks", vals))
    return {"success": True, "task_id": tid}


@router.post("/api/standup/tasks/update")
async def standup_task_update(request: Request):
    """Manually set a to-do's status / outcome (done | open | slipped)."""
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("StandupTasks", (data.get("id", "") or "").strip())
    if not result:
        return JSONResponse({"error": "Task not found"}, 404)
    _rid, t = result
    status = (data.get("status", "") or "").strip().lower() or t.get("Status", "open")
    vals = {**t, "Status": status, "UpdatedDate": now_str()}
    if "outcome" in data:
        vals["Outcome"] = (data.get("outcome", "") or "").strip()
    if status in ("done", "slipped"):
        vals["ReviewedDate"] = datetime.now(IST).strftime("%Y-%m-%d")
    update_row("StandupTasks", t["TaskID"], build_row("StandupTasks", vals))
    return {"success": True}


@router.post("/api/standup/tasks/delete")
async def standup_task_delete(request: Request):
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    data = await request.json()
    result = find_row_by_id("StandupTasks", (data.get("id", "") or "").strip())
    if not result:
        return JSONResponse({"error": "Task not found"}, 404)
    delete_row("StandupTasks", result[1]["TaskID"])
    return {"success": True}


@router.post("/api/standup/save")
async def standup_save(
    request: Request,
    date: str = Form(""),
    wins: str = Form(""),
    blockers: str = Form(""),
    followups: str = Form(""),
    notes: str = Form(""),
    agent_brief: str = Form(""),
):
    user = _user(request)
    if not user:
        return JSONResponse({"error": "Unauthorized"}, 401)
    day = date or datetime.now(IST).strftime("%Y-%m-%d")
    brief = compute_brief(day)

    # One note per day — update if it already exists.
    existing = None
    for n in get_all_records("StandupNotes"):
        if str(n.get("Date", ""))[:10] == day:
            existing = n
            break

    vals = {
        "Date": day,
        "CreditedToday": brief["credited_today"],
        "CreditedMonth": brief["credited_month"],
        "OutstandingTotal": brief["outstanding_total"],
        "Wins": wins,
        "Blockers": blockers,
        "FollowUps": followups,
        "Notes": notes,
        "AgentBrief": agent_brief,
        "CreatedBy": user.get("email", ""),
        "UpdatedDate": now_str(),
    }
    if existing:
        vals["StandupID"] = existing.get("StandupID")
        vals["CreatedDate"] = existing.get("CreatedDate", now_str())
        update_row("StandupNotes", vals["StandupID"], build_row("StandupNotes", vals))
        action = "Updated"
    else:
        vals["StandupID"] = gen_id("STND")
        vals["CreatedDate"] = now_str()
        append_row("StandupNotes", build_row("StandupNotes", vals))
        action = "Created"
    add_audit_log(action, "Standup", vals["StandupID"], f"Standup for {day}", user.get("email", ""))
    return {"ok": True, "id": vals["StandupID"], "action": action}


# ----------------------------------------------------------------------------
# Agent channel: key-protected, no Google login. Used by the daily standup agent
# to read the money brief and write its generated brief/action-list back.
# ----------------------------------------------------------------------------
def _agent_ok(key: str) -> bool:
    return bool(AGENT_KEY) and key == AGENT_KEY


@router.get("/api/standup/agent-brief")
async def agent_brief(key: str = "", date: str = ""):
    if not _agent_ok(key):
        return JSONResponse({"error": "forbidden"}, 403)
    return compute_brief(date)


@router.post("/api/standup/agent-save")
async def agent_save(key: str = Form(""), date: str = Form(""), agent_brief: str = Form("")):
    if not _agent_ok(key):
        return JSONResponse({"error": "forbidden"}, 403)
    day = date or datetime.now(IST).strftime("%Y-%m-%d")
    brief = compute_brief(day)
    existing = None
    for n in get_all_records("StandupNotes"):
        if str(n.get("Date", ""))[:10] == day:
            existing = n
            break
    vals = {
        "Date": day,
        "CreditedToday": brief["credited_today"],
        "CreditedMonth": brief["credited_month"],
        "OutstandingTotal": brief["outstanding_total"],
        "Wins": existing.get("Wins", "") if existing else "",
        "Blockers": existing.get("Blockers", "") if existing else "",
        "FollowUps": existing.get("FollowUps", "") if existing else "",
        "Notes": existing.get("Notes", "") if existing else "",
        "AgentBrief": agent_brief,
        "CreatedBy": existing.get("CreatedBy", "agent") if existing else "agent",
        "UpdatedDate": now_str(),
    }
    if existing:
        vals["StandupID"] = existing.get("StandupID")
        vals["CreatedDate"] = existing.get("CreatedDate", now_str())
        update_row("StandupNotes", vals["StandupID"], build_row("StandupNotes", vals))
    else:
        vals["StandupID"] = gen_id("STND")
        vals["CreatedDate"] = now_str()
        append_row("StandupNotes", build_row("StandupNotes", vals))
    return {"ok": True, "id": vals["StandupID"], "date": day}
