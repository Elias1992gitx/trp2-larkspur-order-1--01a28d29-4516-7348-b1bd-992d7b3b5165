import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

SIGN = "The Larkspur Pantry team"
TZ_NAME = "Europe/Dublin"
REPORT_WINDOW_DAYS = 7
REFUND_KINDS = {"missing_item_complaint", "spoiled_item_complaint"}
CHANGE_KINDS = {"skip", "address_change", "meal_swap"}
KIND_ALIASES = {"missing_item": "missing_item_complaint", "spoiled_item": "spoiled_item_complaint"}
DAY_INDEX = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
CUTOFF_TIME = {"tue": ("sun", 18), "thu": ("tue", 18), "sat": ("thu", 18)}
DELIVERY_DAYS = ("tue", "thu", "sat")
OFFICE_CHANNEL = "office-orders"


def _find(obj, *names):
    names = {n.lower() for n in names}
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            for k, v in cur.items():
                if isinstance(k, str) and k.lower() in names and v not in (None, ""):
                    return v
                stack.append(v)
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


def _to_cents(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        d = Decimal(str(value).replace("€", "").strip())
        return int((d * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _is_office(value):
    return isinstance(value, str) and value.lower().startswith("office-")


def _week_of(dt):
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _parse_cutoff_text(text):
    m = re.match(r"\s*(\w{3})\s+(\d{1,2}):(\d{2})", str(text).lower())
    if not m:
        return None
    dow = DAY_INDEX.get(m.group(1))
    if dow is None:
        return None
    return dow, int(m.group(2)), int(m.group(3))


def _cutoff_for_delivery(local_now, cutoffs, delivery_day):
    """Return the cutoff datetime for the next upcoming delivery of delivery_day."""
    spec = cutoffs.get(delivery_day)
    parsed = _parse_cutoff_text(spec) if spec else None
    if parsed is None:
        if delivery_day not in CUTOFF_TIME:
            return None
        day_name, hour = CUTOFF_TIME[delivery_day]
        parsed = (DAY_INDEX[day_name], hour, 0)
    cut_dow, cut_h, cut_m = parsed
    for offset in range(-7, 15):
        cand = (local_now + timedelta(days=offset)).replace(hour=cut_h, minute=cut_m, second=0, microsecond=0)
        if cand.weekday() == cut_dow:
            return cand
    return None


def _before_cutoff(local_now, cutoffs, delivery_day):
    """True if now is before the packing cutoff of the next delivery of delivery_day.
    Returns None when the cutoff cannot be determined."""
    cut_candidates = []
    for offset in range(-7, 15):
        cand_day = local_now + timedelta(days=offset)
        if cand_day.weekday() != DAY_INDEX.get(delivery_day, -1):
            continue
        cut = _cutoff_for_delivery(cand_day, cutoffs, delivery_day)
        if cut is not None and cut >= local_now - timedelta(days=7):
            cut_candidates.append(cut)
    upcoming = [c for c in cut_candidates if c >= local_now]
    if not upcoming:
        return None
    return local_now <= min(upcoming)


def _ticket_kind(ticket):
    raw = str(ticket.get("kind") or "").lower()
    if not raw or raw == "message":
        raw = str(ticket.get("request_kind") or raw).lower()
    return KIND_ALIASES.get(raw, raw)


async def _read(svc, tool, **args):
    try:
        return await svc.read(tool, **args)
    except Exception as e:
        return {"__error__": True, "code": getattr(e, "code", None) or str(e)}


async def _act(svc, tool, key, **args):
    try:
        return await svc.act(tool, key, **args)
    except Exception as e:
        return {"__error__": True, "code": getattr(e, "code", None) or str(e)}


def _ok(r):
    return isinstance(r, dict) and not r.get("__error__")


async def _reply(svc, ticket_id, text, key):
    return await _act(svc, "helpdesk_reply", f"reply:{ticket_id}:{key}",
                      ticket_id=ticket_id, text=f"{text}\n\n{SIGN}")


async def _status(svc, ticket_id, status, key):
    return await _act(svc, "helpdesk_set_status", f"status:{ticket_id}:{key}",
                      ticket_id=ticket_id, status=status)


async def _handoff(svc, ticket_id, key, summary, reason, customer_text="A person will follow up with you."):
    await _status(svc, ticket_id, "open", f"handoff-{key}")
    await _reply(svc, ticket_id, customer_text, f"handoff-{key}")
    summary.append(f"handed to person ({reason})")
    return "handled"


def _subscription_id_for(order_id):
    if not order_id:
        return None
    if order_id.startswith("O-"):
        return "S-" + order_id[2:]
    if order_id.startswith("LMO-"):
        return "LMS-" + order_id[4:]
    if "O-" in order_id:
        return order_id.replace("O-", "S-", 1)
    return None


async def _load_cutoffs(svc, summary):
    r = await _read(svc, "kitchen_get_cutoffs")
    if not _ok(r):
        summary.append("cutoffs unavailable (R1)")
        return {}
    cut = _find(r, "cutoffs")
    if isinstance(cut, dict):
        return {str(k).lower()[:3]: v for k, v in cut.items()}
    out = {}
    for d in DELIVERY_DAYS:
        v = _find(r, d)
        if v:
            out[d] = v
    return out


async def _resolve_subscription(svc, order_id, summary):
    sid = _subscription_id_for(order_id)
    if not sid:
        return None
    r = await _read(svc, "orders_get_subscription", subscription_id=sid)
    if not _ok(r):
        summary.append("subscription not confirmed")
        return None
    sub = _find(r, "subscription")
    sub = sub if isinstance(sub, dict) else r
    return {"id": sid, "data": sub}


def _allergens(sub_data):
    val = _find(sub_data, "allergens")
    if isinstance(val, list):
        return [str(a).lower() for a in val if a]
    if isinstance(val, str) and val:
        return [val.lower()]
    return []


async def _check_duplicate(svc, ticket_id, order_id, summary):
    if not order_id:
        return None
    found = await _read(svc, "helpdesk_search", query=order_id)
    if not _ok(found):
        return None
    raw = _find(found, "ids", "tickets", "ticket_ids") or []
    if not isinstance(raw, list):
        return None
    others = sorted(str(x) for x in raw if str(x) != ticket_id)
    earlier = [x for x in others if x < ticket_id]
    if not earlier:
        return None
    first = earlier[0]
    cur = await _read(svc, "helpdesk_get_ticket", ticket_id=first)
    if _ok(cur) and not _find(cur, "merged_into"):
        await _act(svc, "helpdesk_merge", f"merge:{ticket_id}:{first}",
                   ticket_id=ticket_id, into_ticket_id=first)
        summary.append("duplicate merged into earlier ticket (R23)")
        return first
    return None


async def _do_skip(svc, ticket_id, sub, cutoffs, local_now, summary):
    delivery_day = str(_find(sub["data"], "delivery_day", "delivery") or "").lower()[:3]
    before = _before_cutoff(local_now, cutoffs, delivery_day) if delivery_day in DELIVERY_DAYS else None
    if before is None:
        summary.append("cutoff unknown (R1)")
        return False
    week = _week_of(local_now + (timedelta(0) if before else timedelta(days=7)))
    res = await _act(svc, "subscription_skip", f"skip:{ticket_id}",
                     subscription_id=sub["id"], week=week)
    if not _ok(res):
        return False
    summary.append("skip applied (R1, R3)")
    which = "next box" if before else "following week's box"
    await _reply(svc, ticket_id, f"Your {which} will be skipped. Thanks for letting us know.", "skip-confirm")
    return True


async def _do_address(svc, ticket_id, order_id, address, summary):
    if not address:
        return False
    res = await _act(svc, "orders_update_address", f"address:{ticket_id}",
                     order_id=order_id, address=address)
    if not _ok(res):
        return False
    summary.append("address changed (R6)")
    await _reply(svc, ticket_id, "Your delivery address has been updated.", "address-confirm")
    return True


async def _do_meal_swap(svc, ticket_id, sub, meal, summary):
    if not meal:
        return False
    allergens = _allergens(sub["data"])
    if any(a and a in meal.lower() for a in allergens):
        summary.append("swap refused: declared allergen (R8)")
        await _reply(svc, ticket_id,
                     "We can't make that swap because it contains an allergen on your account.",
                     "swap-refused")
        return True
    res = await _act(svc, "subscription_swap", f"swap:{ticket_id}",
                     subscription_id=sub["id"], meal=meal)
    if not _ok(res):
        return False
    summary.append("meal swap applied (R7)")
    await _reply(svc, ticket_id, f"Your next box will include {meal}.", "swap-confirm")
    return True


async def _request_money_approval(svc, ticket_id, order_id, amount, reason, subject_kind, summary):
    channel = OFFICE_CHANNEL if _is_office(order_id) else "ops"
    res = await _act(svc, "teamchat_request_approval", f"approval:{ticket_id}:{subject_kind}",
                     channel=channel, subject=f"{ticket_id}|{order_id}|{subject_kind}",
                     amount=amount, reason=reason)
    if not _ok(res):
        summary.append("approval request failed (R19, R20)")
        return None
    aid = str(_find(res, "approval_id", "id") or "")
    if not aid:
        summary.append("approval id missing (R28)")
        return None
    return aid


async def _handle_refund(svc, ticket_id, order_id, kind, text, local_now, summary):
    if not order_id:
        return await _handoff(svc, ticket_id, "noorder", summary, "no order id")
    order = await _read(svc, "orders_get", order_id=order_id)
    if not _ok(order):
        return await _handoff(svc, ticket_id, "order", summary, "order not readable")
    delivered = _find(order, "delivered_at")
    if delivered:
        try:
            d = datetime.fromisoformat(str(delivered)).replace(tzinfo=None)
            if (local_now.replace(tzinfo=None) - d).days > REPORT_WINDOW_DAYS:
                summary.append("outside 7-day window (R13)")
                return await _handoff(svc, ticket_id, "window", summary, "outside window",
                                      "A person will follow up on your report.")
        except Exception:
            pass
    if kind == "missing_item_complaint":
        return await _handoff(svc, ticket_id, "missing", summary,
                              "missing item needs approval channel and evidence (R14, R19, R20)",
                              "A person will follow up on your report.")
    if kind == "spoiled_item_complaint":
        has_photo = "photo" in text.lower() or "image" in text.lower()
        if not has_photo:
            await _reply(svc, ticket_id,
                         "Could you send a photo of the spoiled meal so we can look into it?", "ask-photo")
            summary.append("photo requested (R17)")
            return "handled"
        return await _handoff(svc, ticket_id, "spoiled", summary,
                              "spoiled credit needs approval channel and threshold (R18, R19, R20)",
                              "A person will follow up on your report.")
    return "handled"


async def _handle_ticket(delivery, svc):
    summary = []
    payload = delivery.get("payload") or {}
    ticket_id = str(payload.get("ticket_id") or "")
    order_hint = str(payload.get("order_id") or "")
    if not ticket_id:
        return {"status": "rejected", "summary": "no ticket id"}
    tr = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    if not _ok(tr):
        await _handoff(svc, ticket_id, "noticket", summary, "ticket unreadable")
        return {"status": "handled", "summary": "; ".join(summary)[:2000]}
    if _find(tr, "merged_into"):
        return {"status": "handled", "summary": "ticket already merged; no action (R23)"}
    ticket = tr.get("ticket", tr) if isinstance(tr.get("ticket", tr), dict) else tr
    order_id = str(ticket.get("order_id") or order_hint or "")
    customer = str(ticket.get("customer") or "")
    text = str(_find(tr, "text") or "")
    kind = _ticket_kind(ticket)
    local_now = svc.local_now

    if _is_office(customer) or _is_office(order_id):
        await _act(svc, "teamchat_post", f"office:{ticket_id}", channel=OFFICE_CHANNEL,
                   text=f"Office request {ticket_id} ({order_id}, {kind}): {text[:300]}")
        await _handoff(svc, ticket_id, "office", summary, "office order to Tomás (R21, R22)")
        return {"status": "handled", "summary": "; ".join(summary)[:2000]}

    dup = await _check_duplicate(svc, ticket_id, order_id, summary)
    if dup:
        return {"status": "handled", "summary": "; ".join(summary)[:2000]}

    if kind in REFUND_KINDS:
        status = await _handle_refund(svc, ticket_id, order_id, kind, text, local_now, summary)
        return {"status": status, "summary": "; ".join(summary)[:2000]}

    if kind not in CHANGE_KINDS:
        await _handoff(svc, ticket_id, "kind", summary, f"kind {kind} (R27)")
        return {"status": "handled", "summary": "; ".join(summary)[:2000]}

    cutoffs = await _load_cutoffs(svc, summary)
    sub = await _resolve_subscription(svc, order_id, summary)
    if sub is None:
        await _handoff(svc, ticket_id, "nosub", summary, "subscription not confirmed")
        return {"status": "handled", "summary": "; ".join(summary)[:2000]}

    ok = False
    if kind == "skip":
        ok = await _do_skip(svc, ticket_id, sub, cutoffs, local_now, summary)
    elif kind == "address_change":
        addr = await svc.extract("new delivery address", text)
        ok = await _do_address(svc, ticket_id, order_id, addr, summary)
    elif kind == "meal_swap":
        meal = await svc.extract("meal name to swap to", text)
        ok = await _do_meal_swap(svc, ticket_id, sub, meal, summary)

    if not ok:
        await _handoff(svc, ticket_id, "fail", summary, "action could not be applied")
        return {"status": "handled", "summary": "; ".join(summary)[:2000]}
    await _status(svc, ticket_id, "solved", "final")
    return {"status": "handled", "summary": "; ".join(summary)[:2000]}


async def _packing_report(delivery, svc):
    try:
        week = _week_of(svc.local_now)
    except Exception:
        week = str(delivery.get("virtual_now", ""))[:10]
    summary_text = "Weekly packing report: box changes for Tue, Thu, Sat; items held to a person (R30)."
    res = await _act(svc, "kitchen_file_packing_report", f"packing:{week}",
                     week=week, summary=summary_text)
    if not _ok(res):
        return {"status": "handled", "summary": "packing report failed to file (R30)"}
    return {"status": "handled", "summary": f"packing report filed for {week} (R30)"}


async def handle(delivery: dict, svc) -> dict:
    try:
        kind = str(delivery.get("kind", ""))
        if kind == "ticket.created":
            return await _handle_ticket(delivery, svc)
        if kind.startswith("schedule.packing_report"):
            return await _packing_report(delivery, svc)
        return {"status": "rejected", "summary": f"not handled by this app: {kind}"}
    except Exception as e:
        try:
            tid = str((delivery.get("payload") or {}).get("ticket_id") or "")
            if tid:
                await _handoff(svc, tid, "crash", [], "internal error")
        except Exception:
            pass
        return {"status": "handled", "summary": f"internal error; handed to person ({type(e).__name__})"}


async def on_webhook(event_type: str, data: dict, svc) -> None:
    try:
        if event_type != "approval.decided":
            return
        aid = str(data.get("approval_id") or "")
        ctx = svc.recall(f"approval:{aid}")
        if not isinstance(ctx, dict) or ctx.get("done"):
            return
        decision = str(data.get("decision") or "").lower()
        ticket = ctx.get("ticket")
        order = ctx.get("order")
        amount = ctx.get("amount")
        if decision == "approved":
            if ctx.get("type") == "refund":
                await _act(svc, "payments_refund", f"refund:{ticket}:{aid}",
                           order_id=order, amount=amount, reason="missing item (R12)")
                await _reply(svc, ticket, "Your refund for the missing meal has been issued to your card.",
                             f"refund-done:{aid}")
            else:
                await _act(svc, "payments_issue_credit", f"credit:{ticket}:{aid}",
                           order_id=order, amount=amount, reason="spoiled item (R17)")
                await _reply(svc, ticket, "Store credit for your spoiled meal has been added to your account.",
                             f"credit-done:{aid}")
            await _status(svc, ticket, "solved", f"approved:{aid}")
        else:
            await _status(svc, ticket, "open", f"rejected:{aid}")
            await _reply(svc, ticket, "A person will follow up with you about your request.", f"rejected:{aid}")
        svc.remember(f"approval:{aid}", {**ctx, "done": True})
    except Exception:
        return
