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
    gen_id, now_str, add_audit_log,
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
        f"Let's run your standup — answer below."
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
    return {
        "last_month": last_month,
        "cred_last": cred_last,
        "billed_last": billed_last,
        "past": notes[:5],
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
        f"WHO'S BEEN PAYING (recent credits): {payers}.\n"
        f"WHO OWES THE MOST: {td}.\n"
        f"OVERDUE BILLS: {ov}.\n"
        f"YOUR MEMORY OF RECENT STANDUPS:\n{past_txt}\n\n"
        "FLOW: open warm (maybe reference a trend, a good payer, or a past follow-up) -> one quick "
        "money check -> then spend the real time on growth and operations, bouncing ideas back and "
        "forth -> after about 5-6 exchanges wrap up with 2-3 concrete things to do today (mix of "
        "collection and growth), then a short warm sign-off.\n\n"
        "LANGUAGE RULE (STRICT): Speak ONLY in English, Telugu, or Tinglish (Telugu-English mix). "
        "NEVER use Hindi - no Hindi words, no Devanagari, not even common Hindi fillers. If the owner "
        "talks in Tinglish, reply in Tinglish. Match their language; Hindi is never allowed.\n\n"
        "WHEN THE CHECK-IN IS DONE, end your final message with this marker on its own line:\n"
        f"{DONE_MARKER}\n"
        '{"wins": "...", "blockers": "...", "followups": "...", "notes": "...", '
        '"agent_brief": "2-4 line recap plus today\'s actions"}\n'
        "Put the owner's points into wins/blockers/followups/notes and the recap + actions into "
        "agent_brief. Never say the marker out loud or mention it."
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
    return vals["StandupID"]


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
    body = {
        "model": MEETING_MODEL,
        "max_tokens": 1200,
        "system": _build_meeting_system(b, ctx),
        "messages": conv,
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
        return JSONResponse({"error": f"Could not reach the AI service: {e}"}, 502)
    if resp.status_code != 200:
        detail = ""
        try:
            detail = resp.json().get("error", {}).get("message", "")
        except Exception:
            detail = resp.text[:200]
        return JSONResponse({"error": f"AI error ({resp.status_code}): {detail}"}, 502)
    try:
        blocks = resp.json().get("content", [])
        text = "".join(bl.get("text", "") for bl in blocks if bl.get("type") == "text").strip()
    except Exception:
        return JSONResponse({"error": "Unexpected AI response format."}, 502)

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
