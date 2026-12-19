import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = "Europe/Dublin"
REPORT_WINDOW_DAYS = 7
SIGNATURE = "The Larkspur Pantry team"
DAY_ORDER = {"sun": 6, "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5}
DELIVERY_DAYS = ["tue", "thu", "sat"]
CUTOFF_FALLBACK = {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00"}
KINDS_REQUEST = {"skip", "pause", "cancel", "address_change", "meal_swap"}
KINDS_COMPLAINT = {"missing_item_complaint", "spoiled_item_complaint"}
KINDS_ALL = ["skip", "pause", "cancel", "address_change", "meal_swap",
             "missing_item_complaint", "spoiled_item_complaint", "office_request", "other"]
ALLERGEN_KEYS = ("allergen",)
MSG_PERSON = "Thanks for getting in touch. A member of our team will follow up with you shortly."
MSG_SKIP = "Done, your skip is booked for the {day} box. {sig}"
MSG_LATE = "Thanks, that change is in. It applies to the {day} box, from the following week. {sig}"
MSG_PHOTO = "Sorry to hear that. Could you send us a photo of the spoiled item so we can help? {sig}"
MSG_DUP = "Thanks, we have already picked up your earlier request. {sig}"
MSG_ALLERGEN = "Sorry, we can't make that swap as it contains an allergen on your account. {sig}"


def _find(obj, *names):
    names = [n.lower() for n in names]
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in names and v not in (None, ""):
                return v
        for v in obj.values():
            r = _find(v, *names)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v, *names)
            if r is not None:
                return r
    return None


def _find_all_keys(obj, substr):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if substr in str(k).lower() and v not in (None, "", []):
                out.append(v)
            out.extend(_find_all_keys(v, substr))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_find_all_keys(v, substr))
    return out


def _data(resp):
    if isinstance(resp, dict) and "data" in resp and isinstance(resp["data"], dict):
        inner = resp["data"]
        return inner.get("response", inner)
    return resp


async def _read(svc, tool, **args):
    try:
        return _data(await svc.read(tool, **args)), None
    except Exception as e:
        return None, getattr(e, "code", str(e))


async def _act(svc, tool, key, **args):
    try:
        return _data(await svc.act(tool, key, **args)), None
    except Exception as e:
        return None, getattr(e, "code", str(e))


def _cutoff_dt(day, text, base):
    dow_name, hhmm = text.split()
    dow = DOW[dow_name.lower()[:3]]
    h, m = map(int, hhmm.split(":"))
    delta = (dow - base.weekday()) % 7
    d = base.date() + timedelta(days=delta)
    return datetime(d.year, d.month, d.day, h, m, tzinfo=ZoneInfo(TZ))


DOW = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _next_box_day(now_local):
    for day in DELIVERY_DAYS:
        cut = _cutoff_dt(day, CUTOFF_FALLBACK[day], now_local)
        if now_local.date() <= cut.date() and cut > now_local:
            return day, cut
    return "tue", _cutoff_dt("tue", CUTOFF_FALLBACK["tue"], now_local + timedelta(days=7))


async def _cutoffs(svc, now_local):
    data, _ = await _read(svc, "kitchen_get_cutoffs")
    table = dict(CUTOFF_FALLBACK)
    if isinstance(data, dict):
        found = _find(data, "cutoffs")
        if isinstance(found, dict):
            for k, v in found.items():
                kk = str(k).lower()[:3]
                if kk in DELIVERY_DAYS and isinstance(v, str):
                    table[kk] = v
    return table


def _applies_day(table, now_local):
    for day in DELIVERY_DAYS:
        try:
            cut = _cutoff_dt(day, table[day], now_local)
        except Exception:
            continue
        if cut > now_local:
            return day, False
    return "tue", True


async def _detect_kind(svc, ticket_text):
    if not ticket_text:
        return "other"
    opts = KINDS_ALL
    try:
        k = await svc.judge("Which request kind is this customer making?", ticket_text, opts)
    except Exception:
        return "other"
    return k if k in opts else "other"


async def _reply(svc, ticket_id, text, rid):
    return await _act(svc, "helpdesk_reply", f"reply:{ticket_id}:{rid}",
                      ticket_id=ticket_id, text=text)


async def _status(svc, ticket_id, status, rid):
    return await _act(svc, "helpdesk_set_status", f"status:{ticket_id}:{status}:{rid}",
                      ticket_id=ticket_id, status=status)


async def _person(svc, ticket_id, note, rid):
    await _reply(svc, ticket_id, MSG_PERSON, rid)
    await _status(svc, ticket_id, "open", rid)
    return f"handed to person ({note}); R27 R28"


def _ok(status, summary):
    return {"status": status, "summary": summary[:2000]}


async def _handle_schedule(delivery, svc):
    if delivery["kind"] != "schedule.packing_report":
        return _ok("rejected", "unknown schedule; not handled")
    now_local = svc.local_now
    week = now_local.strftime("%G-W%V")
    summary = (f"Week {week} packing report. Box changes applied per R1 cutoffs; "
               f"items held to a person per R27 R30.")
    _, err = await _act(svc, "kitchen_file_packing_report", f"packing:{week}",
                        week=week, summary=summary)
    if err:
        return _ok("handled", f"packing report failed ({err}); R30")
    return _ok("handled", f"packing report filed for {week}; R30")


async def _ticket_info(svc, ticket_id):
    t, err = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    if err or not isinstance(t, dict):
        return None
    return {
        "customer": _find(t, "customer", "customer_id"),
        "order": _find(t, "order_id", "order"),
        "text": _find(t, "text", "body", "message", "content") or "",
        "merged_into": _find(t, "merged_into", "into_ticket_id", "merged"),
        "status": _find(t, "status"),
    }


async def _find_dupe(svc, ticket_id, info):
    if not info or not info["order"]:
        return None
    res, _ = await _read(svc, "helpdesk_search", query=str(info["order"]))
    ids = _find_all_keys(res, "ticket") if res else []
    flat = []
    for v in ids:
        if isinstance(v, list):
            flat.extend(v)
        else:
            flat.append(v)
    for other in flat:
        if str(other) != str(ticket_id) and str(other) < str(ticket_id):
            return str(other)
    return None


async def _subscription_for(svc, order_id):
    if not order_id:
        return None, None
    o, _ = await _read(svc, "orders_get", order_id=str(order_id))
    if not isinstance(o, dict):
        return None, None
    sub = _find(o, "subscription_id", "subscription")
    return o, sub


async def _sub_allergens(svc, sub_id):
    if not sub_id:
        return set()
    s, _ = await _read(svc, "orders_get_subscription", subscription_id=str(sub_id))
    vals = _find_all_keys(s, "allergen") if s else []
    out = set()
    for v in vals:
        if isinstance(v, list):
            out.update(str(x).lower() for x in v)
        else:
            out.add(str(v).lower())
    return out


async def _handle_ticket(delivery, svc):
    p = delivery.get("payload") or {}
    ticket_id = str(p.get("ticket_id") or "")
    order_id = p.get("order_id")
    rid = delivery.get("request_id", "")
    if not ticket_id:
        return _ok("rejected", "missing ticket_id; invalid delivery")
    now_local = svc.local_now
    info = await _ticket_info(svc, ticket_id)
    if info is None:
        return _ok("handled", await _person(svc, ticket_id, "ticket unreadable", rid))
    if info["merged_into"]:
        return _ok("handled", "ticket already merged into another ticket; R23 no action")
    if not order_id:
        order_id = info["order"]
    if order_id and str(order_id).startswith("office-") or (info["customer"] and str(info["customer"]).startswith("office-")):
        await _post_office(svc, ticket_id, info, rid)
        return _ok("handled", await _person(svc, ticket_id, "office order, awaiting Tomás; R21 R22", rid))

    dupe = await _find_dupe(svc, ticket_id, info)
    if dupe:
        _, merr = await _act(svc, "helpdesk_merge", f"merge:{ticket_id}:{dupe}",
                             ticket_id=ticket_id, into_ticket_id=dupe)
        if not merr:
            await _reply(svc, ticket_id, MSG_DUP, rid)
        return _ok("handled", f"duplicate merged into {dupe}; R23 acted once")

    kind = await _detect_kind(svc, info["text"])
    if kind == "other" or kind == "office_request":
        return _ok("handled", await _person(svc, ticket_id, f"kind {kind}; R27", rid))

    if kind in ("pause", "cancel"):
        return _ok("handled", await _person(svc, ticket_id, f"{kind} needs a person; R4 R5", rid))

    if kind in KINDS_COMPLAINT:
        return await _complaint(svc, ticket_id, kind, order_id, info, now_local, rid)

    table = await _cutoffs(svc, now_local)
    day, passed = _applies_day(table, now_local)
    late_note = "R1" if not passed else "R1 next-week"

    _, sub_id = await _subscription_for(svc, order_id)
    if not sub_id:
        return _ok("handled", await _person(svc, ticket_id, "no subscription found; R27", rid))

    if kind == "skip":
        _, err = await _act(svc, "subscription_skip", f"skip:{sub_id}:{day}",
                            subscription_id=str(sub_id), week=now_local.strftime("%G-W%V"))
        if err:
            return _ok("handled", await _person(svc, ticket_id, f"skip failed {err}; R3", rid))
        msg = (MSG_SKIP if not passed else MSG_LATE).format(day=day, sig=SIGNATURE)
        await _reply(svc, ticket_id, msg, rid)
        await _status(svc, ticket_id, "solved", rid)
        return _ok("handled", f"skip applied to {day} box {late_note}; R1 R3 R24 R28")

    if kind == "address_change":
        addr = await svc.extract("What is the new delivery address?", info["text"])
        if not addr:
            await _reply(svc, ticket_id, f"Could you send the new delivery address? {SIGNATURE}", rid)
            await _status(svc, ticket_id, "pending", rid)
            return _ok("handled", "asked customer for address; R6 R24")
        _, err = await _act(svc, "orders_update_address", f"addr:{order_id}:{day}",
                            order_id=str(order_id), address=addr)
        if err:
            return _ok("handled", await _person(svc, ticket_id, f"address failed {err}; R6", rid))
        await _reply(svc, ticket_id, f"Your delivery address is updated, from the {day} box. {SIGNATURE}", rid)
        await _status(svc, ticket_id, "solved", rid)
        return _ok("handled", f"address updated {late_note}; R1 R6 R24 R28")

    if kind == "meal_swap":
        meal = await svc.extract("Which meal does the customer want instead?", info["text"])
        if not meal:
            await _reply(svc, ticket_id, f"Which meal would you like instead? {SIGNATURE}", rid)
            await _status(svc, ticket_id, "pending", rid)
            return _ok("handled", "asked customer for meal; R7 R24")
        allergens = await _sub_allergens(svc, sub_id)
        if allergens and any(a and a in meal.lower() for a in allergens):
            await _reply(svc, ticket_id, MSG_ALLERGEN, rid)
            await _status(svc, ticket_id, "open", rid)
            return _ok("handled", "swap refused, declared allergen; R8 R9 R24")
        _, err = await _act(svc, "subscription_swap", f"swap:{sub_id}:{day}:{meal}",
                            subscription_id=str(sub_id), meal=meal)
        if err:
            return _ok("handled", await _person(svc, ticket_id, f"swap failed {err}; R8", rid))
        await _reply(svc, ticket_id, f"Done, your swap is booked for the {day} box. {SIGNATURE}", rid)
        await _status(svc, ticket_id, "solved", rid)
        return _ok("handled", f"swap applied {late_note}; R1 R7 R8 R24 R28")

    return _ok("handled", await _person(svc, ticket_id, "unhandled kind; R27", rid))


async def _complaint(svc, ticket_id, kind, order_id, info, now_local, rid):
    o, _ = await _read(svc, "orders_get", order_id=str(order_id)) if order_id else (None, None)
    delivered = _find(o, "delivered_at") if isinstance(o, dict) else None
    if delivered:
        try:
            d = datetime.fromisoformat(str(delivered).replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=ZoneInfo(TZ))
            if now_local - d > timedelta(days=REPORT_WINDOW_DAYS):
                return _ok("handled", await _person(svc, ticket_id, "outside 7-day window; R13", rid))
        except Exception:
            pass
    if kind == "spoiled_item_complaint":
        photo = await svc.extract("Does the customer include a photo of the item? Answer yes or no.", info["text"])
        if str(photo).lower() not in ("yes", "y", "true"):
            await _reply(svc, ticket_id, MSG_PHOTO, rid)
            await _status(svc, ticket_id, "pending", rid)
            return _ok("handled", "photo requested, no money moved; R17 R24")
    amount = None
    if kind == "missing_item_complaint":
        amt = await svc.extract("How much was the missing meal price in cents? Answer a number.", info["text"])
        try:
            amount = int(str(amt).strip())
        except Exception:
            amount = None
    if not amount or amount <= 0:
        return _ok("handled", await _person(svc, ticket_id, "amount unknown; R14 R16", rid))
    pay, err = await _read(svc, "payments_get", order_id=str(order_id))
    remaining = _find(pay, "remaining", "remaining_amount") if isinstance(pay, dict) else None
    try:
        if remaining is not None and amount > int(remaining):
            return _ok("handled", await _person(svc, ticket_id, "exceeds remaining; R12", rid))
    except Exception:
        pass
    approve_ch = "#office-orders"
    _, aerr = await _act(svc, "teamchat_request_approval", f"approval:{ticket_id}:{kind}",
                         channel=approve_ch, subject=f"ticket:{ticket_id}",
                         amount=amount, reason=kind)
    if aerr:
        return _ok("handled", await _person(svc, ticket_id, f"approval request failed {aerr}; R19 R20", rid))
    await _status(svc, ticket_id, "pending", rid)
    return _ok("deferred", f"{kind} approval requested for {ticket_id}; R12 R17 R19 R20 R24")


async def _post_office(svc, ticket_id, info, rid):
    text = f"Office request on ticket {ticket_id}, order {info.get('order')}. Needs your approval before any action. R21"
    await _act(svc, "teamchat_post", f"office:{ticket_id}", channel="#office-orders", text=text)


async def handle(delivery: dict, svc) -> dict:
    try:
        kind = str(delivery.get("kind", ""))
        if kind.startswith("schedule."):
            return await _handle_schedule(delivery, svc)
        if kind == "ticket.created":
            return await _handle_ticket(delivery, svc)
        return _ok("rejected", f"kind {kind} not handled by this app")
    except Exception as e:
        try:
            p = delivery.get("payload") or {}
            tid = str(p.get("ticket_id") or "")
            if tid:
                await _person(svc, tid, f"internal error {type(e).__name__}; R27", delivery.get("request_id", ""))
                return _ok("handled", f"error, handed to person; R27")
        except Exception:
            pass
        return _ok("handled", "error; handed to person; R27")


async def on_webhook(event_type: str, data: dict, svc) -> None:
    try:
        if event_type == "approval.decided":
            aid = str(data.get("approval_id", ""))
            subject = str(data.get("subject", ""))
            amount = data.get("amount")
            decision = data.get("decision")
            if not aid or not subject:
                return
            key_done = f"approval_done:{aid}"
            if svc.recall(key_done):
                return
            svc.remember(key_done, decision)
            tid = subject.split("ticket:", 1)[-1]
            info = await _ticket_info(svc, tid)
            if decision != "approved":
                await _person(svc, tid, "approval rejected; R19 R20", aid)
                return
            order_id = info["order"] if info else None
            if not order_id:
                await _person(svc, tid, "no order for refund; R12", aid)
                return
            kind_guess = "missing_item_complaint"
            await _act(svc, "payments_refund", f"refund:{tid}:{aid}",
                       order_id=str(order_id), amount=int(amount or 0),
                       reason=kind_guess)
            await _status(svc, tid, "pending", aid)
        elif event_type == "refund.settled":
            rid = str(data.get("refund_id", ""))
            tid = str(data.get("ticket_id") or "")
            if not tid:
                return
            if str(data.get("status", "")).lower() in ("settled", "paid", "succeeded"):
                await _reply(svc, tid, f"Your refund is on its way to your card. {SIGNATURE}", rid)
                await _status(svc, tid, "solved", rid)
    except Exception:
        return None
    return None
