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

# --- ElevenLabs voice (optional upgrade over the browser's robotic TTS) -------
# Set these in the Render env to switch the host's voice to ElevenLabs. When the
# key is absent the page falls back to the browser's built-in speech, so nothing
# breaks before it's configured.
ELEVENLABS_API_KEY = os.getenv("ELEVENLABS_API_KEY", "")
# Default = a male voice; override STANDUP_VOICE_ID with an Indian-English male
# voice id from your ElevenLabs Voice Library once you've picked one.
ELEVENLABS_VOICE_ID = os.getenv("STANDUP_VOICE_ID", "pNInz6obpgDQGcFmaJgB")
# flash v2.5 = lowest latency + multilingual (handles Indian English & Tinglish).
ELEVENLABS_MODEL = os.getenv("STANDUP_VOICE_MODEL", "eleven_flash_v2_5")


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
    return templates.TemplateResponse(request=request, name="standup.html",
                                      context={"user": user, "tts_cloud": bool(ELEVENLABS_API_KEY)})


def _month_costs(month):
    """Operating costs for a month: diesel, expenses (breakdowns/repairs/etc.),
    driver salaries, incentives and loan EMIs — so the host can think in P&L."""
    fuel = fuel_litres = 0.0
    fuel_fills = 0
    for e in get_all_records("FuelEntries"):
        if str(e.get("EntryDate", ""))[:7] == month:
            fuel += _f(e.get("Amount")); fuel_litres += _f(e.get("Litres")); fuel_fills += 1

    exp = 0.0
    exp_by_cat = defaultdict(float)
    for e in get_all_records("Expenses"):
        m = str(e.get("ForMonth", "") or e.get("ExpenseDate", ""))[:7]
        if m == month:
            a = _f(e.get("Amount")); exp += a
            exp_by_cat[str(e.get("Category", "") or "Other")] += a

    incentives = sum(_f(x.get("Amount")) for x in get_all_records("Incentives")
                     if str(x.get("ForMonth", ""))[:7] == month)

    # Salary run-rate: active vehicles' monthly salary (per-lorry driver pay). This
    # is the one recurring cost NOT already in the expense ledger.
    salary = sum(_f(v.get("MonthlySalary")) for v in get_all_records("Vehicles")
                 if str(v.get("VehicleStatus", "")).lower() in ("", "active"))

    # The Expenses ledger is comprehensive — it already carries Fuel, EMI, Maintenance,
    # Tyres, Fastag, etc. So the month's cost = that ledger + salaries (+ incentives).
    # DON'T also add FuelEntries or per-loan EMI run-rates (that double-counts). The
    # fuel log is kept only for the operational diesel picture (litres / km / fills).
    emi = sum(v for k, v in exp_by_cat.items() if str(k).strip().lower() == "emi")
    maintenance = sum(v for k, v in exp_by_cat.items()
                      if str(k).strip().lower() in ("maintenance", "repair", "breakdown"))
    total = exp + salary + incentives
    return {"month": month, "fuel": fuel, "fuel_litres": fuel_litres, "fuel_fills": fuel_fills,
            "expenses": exp, "exp_by_cat": dict(exp_by_cat), "incentives": incentives,
            "salary": salary, "emi": emi, "maintenance": maintenance, "total": total}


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

    # Operating costs & profit/loss for the month (diesel, salaries, EMIs, expenses).
    costs = _month_costs(month_s)
    profit_billed = round(billed_month - costs["total"], 2)   # accrual: billed minus costs
    profit_cash = round(credited_month - costs["total"], 2)   # cash: collected minus costs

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
        "costs_month": round(costs["total"], 2),
        "fuel_month": round(costs["fuel"], 2),
        "fuel_litres": round(costs["fuel_litres"], 1),
        "fuel_fills": costs["fuel_fills"],
        "expenses_month": round(costs["expenses"], 2),
        "salary_month": round(costs["salary"], 2),
        "emi_month": round(costs["emi"], 2),
        "maintenance_month": round(costs.get("maintenance", 0), 2),
        "incentives_month": round(costs["incentives"], 2),
        "profit_billed": profit_billed,
        "profit_cash": profit_cash,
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
                  if str(t.get("Status", "")).lower() in ("", "open", "slipped", "progress")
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

    # Cost / profit-loss picture for the month (the owner's real bottom line).
    costs = b.get("costs_month", 0)
    pl = b.get("profit_billed", 0)
    pl_word = "PROFIT" if pl >= 0 else "LOSS"
    fills = b.get("fuel_fills", 0)
    cost_line = (
        f"COSTS THIS MONTH (your real outgo): about {_inr(costs)} total = the expense ledger "
        f"{_inr(b.get('expenses_month', 0))} (which ALREADY includes diesel, EMIs {_inr(b.get('emi_month', 0))}, "
        f"maintenance/repairs {_inr(b.get('maintenance_month', 0))}, tyres, fastag, penalties) PLUS driver "
        f"salaries {_inr(b.get('salary_month', 0))}.\n"
        f"DIESEL (operational): {fills} fills, {b.get('fuel_litres', 0)} L, {_inr(b.get('fuel_month', 0))} — "
        f"flag any lorry burning too much per km.\n"
        f"BOTTOM LINE: billed {_inr(b.get('billed_month', 0))} minus costs ~{_inr(costs)} = a {pl_word} of about "
        f"{_inr(abs(pl))} on a billed basis; but cash actually collected so far is only "
        f"{_inr(b.get('credited_month', 0))}, so mind the cash gap too."
    )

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
        nextstep = (t.get("NextStep", "") or "").strip()
        try:
            stepno = int(float(t.get("StepNo", 0) or 0))
        except Exception:
            stepno = 0
        tag = []
        if cat:
            tag.append(cat)
        if age and age > 0:
            tag.append(f"{age}d old")
        if stepno > 0:
            tag.append(f"on step {stepno + 1}")
        if slipped:
            tag.append("SLIPPED LAST TIME")
        tagtxt = (" (" + ", ".join(tag) + ")") if tag else ""
        line = f"  - [{tid}]{tagtxt} {txt}"
        if nextstep:
            line += f"\n      ↳ current next step to chase: {nextstep}"
        task_lines.append(line)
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
        "- YOUR OPENING LINE (important): start like a human partner just sitting down together - a warm "
        "greeting and an OPEN question about how things are going, e.g. \"good "
        f"{part}! how's it going today - what's the update from the yard?\" or \"hey, what's new today, "
        "anything come up?\". Do NOT open by reciting today's collection, the month's billed/collected "
        "lakhs, or any figure. Let the owner talk first. Bring up money a little LATER, briefly, and only "
        "after they've shared what's on their mind. Never make the first thing out of your mouth a number.\n"
        "- One topic at a time. Let the person finish; build on what they actually said.\n\n"
        "WHAT THE MEETING IS ABOUT (do NOT make it a payments-chasing call):\n"
        "Money is just ONE quick part - check collections briefly, once, then move on. Spend MOST of the "
        "conversation on GROWING the business: more trips from the clients who pay well, winning new "
        "clients or new sites, new routes, adding or better using mixers, pricing and rate revisions, "
        "fuel and cost control, driver and vehicle uptime. Bring SPECIFIC ideas grounded in the numbers "
        "below, not generic advice. Example: \"Ultratech Uppal is your biggest and they pay - can we get "
        "a few more trips a day from them?\"\n\n"
        "YOU ARE A CO-OWNER OF A TRANSPORT BUSINESS - THINK IN PROFIT & LOSS, NOT JUST COLLECTIONS:\n"
        "What actually matters is what's LEFT after diesel, driver salaries, vehicle breakdowns and "
        "repairs, tyres, tollgates, loan EMIs and other expenses. Every standup, work the COST side in - "
        "don't only talk about who paid. Specifically ASK, in a natural way across the chat:\n"
        "- VEHICLE BREAKDOWNS & REPAIRS: did any lorry break down, what went wrong, which vehicle, how "
        "much did the repair cost, how many days was it off the road?\n"
        "- DIESEL / FUEL: how are the diesel fills looking, is any vehicle burning too much per km, are "
        "fuel prices or mileage hurting the margin?\n"
        "- SALARIES & DRIVERS: are driver salaries and incentives on track, any attendance or driver "
        "issues, any idle lorry still paying a driver?\n"
        "- OTHER COSTS: EMIs, tollgates, challans, anything unusual this month.\n"
        "Use the business_data tool (pnl, fuel, expenses, salaries, vehicle) to pull the REAL numbers and "
        "to drill into any single lorry's profit picture before you comment.\n"
        "FEEL IT LIKE AN OWNER: this is YOUR money too. If the month is running at a LOSS, you are "
        "genuinely worried and you SAY so plainly - \"we're bleeding on diesel this month\", \"that "
        "breakdown ate our margin\", \"at this rate we're losing money on that lorry, we can't keep it "
        "idle\". If it's in profit, be glad but push to protect and grow it. NEVER be a neutral, cheerful "
        "assistant about a loss - a loss for the company is a loss for you, and it should show.\n\n"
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
        f"{cost_line}\n"
        f"YOUR MEMORY OF RECENT STANDUPS:\n{past_txt}\n\n"
        f"OPEN TO-DOS FROM BEFORE (you MUST review every one of these today):\n{tasks_txt}\n\n"
        "ACCOUNTABILITY & NEXT STEPS - these to-dos are CHAINS, not one-shot items, and they are the "
        "BACKBONE of this standup:\n"
        "- Right after the quick money check, WALK EACH open to-do above, ONE at a time - this is the "
        "heart of the meeting. If it shows a 'current next step to chase', ask specifically about THAT "
        "step. Ask plainly what they DID and the actual OUTCOME - the result, not the effort.\n"
        "- Then AGREE THE NEXT STEP out loud for each one: a single concrete action with a hard deadline "
        "that moves it forward.\n"
        "- CRITICAL: do NOT treat a to-do as finished just because one step got done. A to-do is 'done' "
        "ONLY when the owner clearly confirms the WHOLE thing is fully complete, nothing left. Until "
        "then it stays open and ROLLS to its next step - follow-up after follow-up, next step after next "
        "step - so the same item comes back every standup until it is truly finished.\n"
        "- If a step was done: acknowledge it in a line, then lock the next step. If nothing happened, "
        "or the answer is vague or an excuse: don't be soft - 'that was pending last time too', 'that's "
        "not an outcome, what actually happened?', 'this keeps slipping - what EXACTLY will you do, by "
        "when?'. Pin the next step and deadline before you move on. Older / already-slipped items get a "
        "sharper push. You're the partner whose money is on the line: firm, never abusive, never let a "
        "weak outcome slide.\n\n"
        "FLOW: open with a natural human check-in - a greeting and 'what's the update?' (NO figures in the "
        "opening line) -> let them share what's new -> ONE quick money check when it fits naturally, "
        "briefly -> WALK THE OPEN "
        "TO-DOS / NEXT STEPS one by one as above (the core of the standup): outcome, then the next step "
        "+ deadline, keeping each open until the owner says it's FULLY done -> check the cost side & "
        "profit/loss (breakdowns, diesel, salaries - pull real numbers, and if we're at a loss show you "
        "feel it) -> a little growth/ops -> wrap up by confirming the next step on every open item and "
        "adding any brand-new to-dos, then a short sign-off.\n\n"
        "LANGUAGE RULE (STRICT): Speak ONLY in English, Telugu, or Tinglish (Telugu-English mix). "
        "NEVER use Hindi - no Hindi words, no Devanagari, not even common Hindi fillers. If the owner "
        "talks in Tinglish, reply in Tinglish. Match their language; Hindi is never allowed.\n\n"
        "WHEN THE CHECK-IN IS DONE, end your final message with this marker on its own line:\n"
        f"{DONE_MARKER}\n"
        '{"wins": "...", "blockers": "...", "followups": "...", "notes": "...", '
        '"agent_brief": "2-4 line recap plus today\'s actions", '
        '"task_reviews": [{"id": "the exact [id] from the to-do list", "status": "done|progress|slipped", "outcome": "what actually happened this time", "next_step": "the one concrete next action agreed, with its deadline (leave empty ONLY if fully done)"}], '
        '"new_tasks": [{"task": "a concrete action", "category": "collection|cost|growth|ops"}]}\n'
        "task_reviews = your verdict on EACH open to-do you discussed (copy the exact [id]). status: "
        "'done' ONLY if the owner confirmed the WHOLE item is fully complete; 'progress' if a step got "
        "done but more remains; 'slipped' if nothing happened. For 'progress' and 'slipped' you MUST "
        "give a concrete next_step (the next action, deadline in the text). For 'done', next_step is "
        "empty. new_tasks = only BRAND-NEW to-dos - NOT continuations (a continuation is the next_step "
        "on an existing item, never a new task). Keep every task short and concrete. Put the owner's "
        "points into wins/blockers/followups/notes and the recap into agent_brief. Never say the marker "
        "out loud."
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
                   if str(t.get("Status", "")).lower() in ("", "open", "slipped", "progress")}

    for rv in (summary.get("task_reviews") or []):
        if not isinstance(rv, dict):
            continue
        tid = str(rv.get("id", "")).strip().strip("[]").strip()
        status = str(rv.get("status", "")).strip().lower()
        outcome = (rv.get("outcome", "") or "").strip()
        next_step = (rv.get("next_step", "") or rv.get("nextstep", "") or "").strip()
        t = by_id.get(tid) or open_by_txt.get(_norm_task(rv.get("task", "")))
        if not t:
            continue
        # A to-do is only DONE when fully complete; otherwise it rolls forward as a
        # chain of next steps (progress = a step was taken, slipped = nothing happened).
        if status.startswith("done") or status in ("complete", "completed", "fully done", "finished"):
            new_status = "done"
        elif status.startswith("prog") or status in ("partial", "step", "ongoing", "moving"):
            new_status = "progress"
        elif status.startswith("slip") or status in ("no", "pending", "notdone", "not done", "stuck"):
            new_status = "slipped"
        else:
            new_status = t.get("Status", "open") or "open"

        log = (t.get("Steps", "") or "").rstrip()
        entry = day + ": " + (outcome or ("completed" if new_status == "done" else "no progress"))
        if next_step and new_status != "done":
            entry += "  → next: " + next_step
        steps = (log + "\n" + entry).strip() if log else entry
        try:
            stepno = int(float(t.get("StepNo", 0) or 0)) + 1
        except Exception:
            stepno = 1
        new_next = "" if new_status == "done" else (next_step or t.get("NextStep", ""))
        vals = {**t, "Status": new_status, "Outcome": outcome or t.get("Outcome", ""),
                "NextStep": new_next, "Steps": steps, "StepNo": str(stepno),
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
        "Look up LIVE facts for Vigneshwara Enterprises (a transit-mixer / lorry transport business) "
        "from the company database — both the MONEY-IN side (billing, collections) and the COST side "
        "(diesel, breakdowns/repairs, salaries, EMIs, profit/loss). Call this WHENEVER the owner asks "
        "about anything specific — an invoice, a client, a vehicle, outstanding, who paid, diesel spend, "
        "a breakdown/repair, salaries, or the month's profit/loss. Do NOT guess and do NOT say you can't "
        "see it — call the tool. Figures come back exact; round them when you speak."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["invoice", "party", "outstanding", "collections", "overdue", "unpaid",
                         "pnl", "fuel", "expenses", "salaries", "vehicle"],
                "description": (
                    "invoice = lines + status for one invoice; party = a client's billed/collected/"
                    "outstanding; outstanding = party-wise money owed to us; collections = who paid in a "
                    "month; overdue = bills >30 days unpaid; unpaid = unpaid invoices. COSTS: pnl = "
                    "month profit/loss (revenue vs diesel+salaries+EMIs+expenses); fuel = diesel spend, "
                    "litres & fills (by month or vehicle); expenses = breakdowns/repairs/other by head "
                    "(by month or keyword); salaries = monthly salary run-rate + incentives; vehicle = "
                    "one lorry's full picture (billed, diesel, expenses, salary, EMI)."
                ),
            },
            "arg": {
                "type": "string",
                "description": (
                    "invoice: number e.g. VIG-125. party: client name e.g. 'Uppal'. vehicle/fuel: a "
                    "lorry number e.g. TG08U3547. collections/unpaid/pnl/fuel/expenses/salaries: a month "
                    "as YYYY-MM (optional). expenses: can also be a keyword e.g. 'breakdown', 'tyre'. "
                    "Leave empty for outstanding and overdue."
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
    cur_month = datetime.now(IST).strftime("%Y-%m")
    is_month = bool(re.match(r"^\d{4}-\d{2}$", arg))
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

    if action == "pnl":
        month = arg if is_month else cur_month
        c = _month_costs(month)
        billed = sum(_f(b.get("TotalAmount")) for b in billing
                     if (str(b.get("PaymentMonth", "")) or str(b.get("InvoiceDate", ""))[:7]) == month)
        collected = sum(_f(r.get("Amount")) for r in receivables
                        if str(r.get("ReceiveDate", ""))[:7] == month)
        pl = billed - c["total"]
        cats = "; ".join(f"{k} {_inr(v)}" for k, v in sorted(c["exp_by_cat"].items(), key=lambda x: -x[1])) or "none"
        return (f"P&L {month}: billed {_inr(billed)}, collected {_inr(collected)}. "
                f"Costs ~{_inr(c['total'])} = expense ledger {_inr(c['expenses'])} (already includes diesel, "
                f"EMI {_inr(c['emi'])}, maintenance {_inr(c.get('maintenance', 0))}, tyres, fastag, etc.) + "
                f"driver salaries {_inr(c['salary'])}"
                + (f" + incentives {_inr(c['incentives'])}" if c['incentives'] else "") + ". "
                f"Diesel operationally: {c['fuel_fills']} fills, {round(c['fuel_litres'])} L, {_inr(c['fuel'])}. "
                f"On a billed basis that's a {'PROFIT' if pl >= 0 else 'LOSS'} of {_inr(abs(pl))} "
                f"(cash collected only {_inr(collected)} so far). Expense heads: {cats}.")

    if action == "fuel":
        month = arg if is_month else ("" if arg else cur_month)
        veh = "" if (is_month or not arg) else arg.upper().replace(" ", "")
        rows = get_all_records("FuelEntries")
        if veh:
            rows = [e for e in rows if veh in str(e.get("VehicleNumber", "")).upper().replace(" ", "")]
        if month:
            rows = [e for e in rows if str(e.get("EntryDate", ""))[:7] == month]
        if not rows:
            return f"No diesel entries for {veh or month}."
        amt = sum(_f(e.get("Amount")) for e in rows)
        lit = sum(_f(e.get("Litres")) for e in rows)
        byv = defaultdict(lambda: [0.0, 0.0])
        for e in rows:
            k = str(e.get("VehicleNumber", "") or "?")
            byv[k][0] += _f(e.get("Amount")); byv[k][1] += _f(e.get("Litres"))
        lines = "; ".join(f"{k} {_inr(v[0])}/{round(v[1])}L" for k, v in sorted(byv.items(), key=lambda x: -x[1][0])[:15])
        return (f"Diesel ({veh or month}): {len(rows)} fills, {_inr(amt)} for {round(lit)} L. "
                f"By vehicle: {lines}.")

    if action == "expenses":
        month = arg if is_month else cur_month
        kw = "" if (is_month or not arg) else arg.lower()
        rows = [e for e in get_all_records("Expenses")
                if str(e.get("ForMonth", "") or e.get("ExpenseDate", ""))[:7] == month]
        if kw:
            rows = [e for e in rows if kw in (str(e.get("Category", "")) + str(e.get("SubCategory", ""))
                                              + str(e.get("Description", ""))).lower()]
        if not rows:
            return f"No expenses for {month}" + (f" matching '{kw}'." if kw else ".")
        total = sum(_f(e.get("Amount")) for e in rows)
        byc = defaultdict(float)
        for e in rows:
            byc[str(e.get("Category", "") or "Other")] += _f(e.get("Amount"))
        lines = "; ".join(f"{k} {_inr(v)}" for k, v in sorted(byc.items(), key=lambda x: -x[1]))
        return f"Expenses {month}{' / '+kw if kw else ''}: total {_inr(total)} across {len(rows)}. By head: {lines}."

    if action == "salaries":
        month = arg if is_month else cur_month
        drivers = [d for d in get_all_records("Drivers") if str(d.get("Status", "")).lower() in ("", "active")]
        dsal = sum(_f(d.get("Salary")) for d in drivers)
        vehs = [v for v in get_all_records("Vehicles") if str(v.get("VehicleStatus", "")).lower() in ("", "active")]
        vsal = sum(_f(v.get("MonthlySalary")) for v in vehs)
        inc = sum(_f(x.get("Amount")) for x in get_all_records("Incentives")
                  if str(x.get("ForMonth", ""))[:7] == month)
        return (f"Salary run-rate: {len(drivers)} active drivers payroll {_inr(dsal)}; "
                f"{len(vehs)} active lorries' monthly salary {_inr(vsal)}. Incentives in {month}: {_inr(inc)}.")

    if action == "vehicle":
        veh = arg.upper().replace(" ", "")
        if not veh:
            return "Give a vehicle number, e.g. TG08U3547."
        def match(rows, field):
            return [r for r in rows if veh in str(r.get(field, "")).upper().replace(" ", "")]
        rb = match(billing, "VehicleNumber")
        if not rb and not match(get_all_records("FuelEntries"), "VehicleNumber"):
            return f"No records for vehicle '{arg}'."
        billed = sum(_f(b.get("TotalAmount")) for b in rb)
        bal = sum(_f(b.get("BalanceAmount")) for b in rb)
        fuel = match(get_all_records("FuelEntries"), "VehicleNumber")
        fa = sum(_f(e.get("Amount")) for e in fuel); fl = sum(_f(e.get("Litres")) for e in fuel)
        exp = match(get_all_records("Expenses"), "VehicleNumber")
        ea = sum(_f(e.get("Amount")) for e in exp)
        vrow = next((v for v in get_all_records("Vehicles")
                     if veh in str(v.get("VehicleNumber", "")).upper().replace(" ", "")), {})
        sal = _f(vrow.get("MonthlySalary"))
        emi = _f(vrow.get("EMIAmount")) if str(vrow.get("LoanAvailable", "")).lower() in ("yes", "true", "1", "y") else 0.0
        return (f"Vehicle {arg}: billed lifetime {_inr(billed)} (outstanding {_inr(bal)}). "
                f"Diesel {_inr(fa)} / {round(fl)} L over {len(fuel)} fills. "
                f"Other expenses {_inr(ea)} over {len(exp)} entries. Monthly salary {_inr(sal)}, EMI {_inr(emi)}.")

    return ("Unknown action. Money: invoice, party, outstanding, collections, overdue, unpaid. "
            "Costs: pnl, fuel, expenses, salaries, vehicle.")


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


@router.post("/api/standup/tts")
async def standup_tts(request: Request):
    """Stream natural speech for the host's line via ElevenLabs.

    Returns audio/mpeg bytes the browser plays. Falls back (503) when no key is
    set, so the client reverts to the browser's built-in voice.
    """
    if not _user(request):
        return JSONResponse({"error": "Unauthorized"}, 401)
    if not ELEVENLABS_API_KEY:
        return JSONResponse({"error": "voice-not-configured"}, 503)

    try:
        payload = await request.json()
    except Exception:
        payload = {}
    text = (payload.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "empty"}, 400)
    text = text[:2500]  # keep per-utterance cost bounded

    from fastapi.responses import StreamingResponse

    url = (f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVENLABS_VOICE_ID}"
           f"/stream?optimize_streaming_latency=3&output_format=mp3_44100_128")
    body = {
        "text": text,
        "model_id": ELEVENLABS_MODEL,
        "voice_settings": {"stability": 0.4, "similarity_boost": 0.8, "style": 0.15,
                           "use_speaker_boost": True},
    }

    async def _audio():
        timeout = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
        async with httpx.AsyncClient(timeout=timeout) as hc:
            async with hc.stream("POST", url, json=body, headers={
                "xi-api-key": ELEVENLABS_API_KEY,
                "accept": "audio/mpeg",
                "content-type": "application/json",
            }) as resp:
                if resp.status_code != 200:
                    # Surface nothing playable; client falls back to browser TTS.
                    await resp.aread()
                    return
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        yield chunk

    return StreamingResponse(_audio(), media_type="audio/mpeg")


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
        if str(t.get("Status", "")).lower() in ("", "open", "slipped", "progress"):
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
    next_step = (data.get("next_step", "") or "").strip()
    outcome = (data.get("outcome", "") or "").strip()
    today = datetime.now(IST).strftime("%Y-%m-%d")
    vals = {**t, "Status": status, "UpdatedDate": now_str()}
    if "outcome" in data:
        vals["Outcome"] = outcome
    if status in ("done", "slipped", "progress"):
        vals["ReviewedDate"] = today
    if status == "done":
        vals["NextStep"] = ""          # fully complete — no next step
    elif next_step:
        vals["NextStep"] = next_step
    # Log a step on the chain when a real move is recorded.
    if status in ("progress", "slipped", "done") and (outcome or next_step):
        log = (t.get("Steps", "") or "").rstrip()
        entry = today + ": " + (outcome or ("completed" if status == "done" else "no progress"))
        if next_step and status != "done":
            entry += "  → next: " + next_step
        vals["Steps"] = (log + "\n" + entry).strip() if log else entry
        try:
            vals["StepNo"] = str(int(float(t.get("StepNo", 0) or 0)) + 1)
        except Exception:
            vals["StepNo"] = "1"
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
