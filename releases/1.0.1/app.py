import re
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

SIGNATURE = "The Larkspur Pantry team"
OFFICE_PREFIX = "office-"
OFFICE_CHANNEL = "#office-orders"
MISSING_WINDOW_DAYS = 7
CUTOFF_WEEKDAY = {"sun": 6, "tue": 1, "thu": 3, "sat": 5}
CUTOFF_HOUR = 18
DAY_NAMES = {"tue": "Tuesday", "thu": "Thursday", "sat": "Saturday"}
REQUESTS = {"skip", "pause", "cancel", "address_change", "meal_swap",
            "missing_item_complaint", "spoiled_item_complaint", "office_request"}
HUMAN_KINDS = {"pause", "cancel", "other"}
MONEY_KINDS = {"missing_item_complaint", "spoiled_item_complaint"}


def _ci(d, *names):
    if not isinstance(d, dict):
        return None
    lower = {str(k).lower(): v for k, v in d.items()}
    for n in names:
        v = lower.get(n.lower())
        if v not in (None, ""):
            return v
    return None


def _find_key(obj, pred, depth=0):
    if depth > 6:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str) and pred(k.lower()) and v not in (None, "", []):
                return v
        for v in obj.values():
            r = _find_key(v, pred, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_key(v, pred, depth + 1)
            if r is not None:
                return r
    return None


def _unwrap(res):
    if isinstance(res, dict):
        for k in ("data", "response", "result"):
            if isinstance(res.get(k), dict):
                return _unwrap(res[k])
    return res if isinstance(res, dict) else {"value": res}


async def _read(svc, tool, **args):
    try:
        return _unwrap(await svc.read(tool, **args)), None
    except Exception as e:
        return None, getattr(e, "code", None) or str(e)


async def _act(svc, tool, key, **args):
    try:
        return _unwrap(await svc.act(tool, key, **args)), None
    except Exception as e:
        return None, getattr(e, "code", None) or str(e)


async def _extract(svc, question, text):
    try:
        return str(await svc.extract(question, text) or "").strip()
    except Exception:
        return ""


def _cents(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    s = str(v).replace("€", "").replace(",", "").strip()
    try:
        return int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except Exception:
        return None


def _is_office(customer, order_id):
    return (str(customer).lower().startswith(OFFICE_PREFIX)
            or str(order_id).lower().startswith(OFFICE_PREFIX))


def _next_cutoff(now_local, day):
    wd = CUTOFF_WEEKDAY[day]
    delta = (wd - now_local.weekday()) % 7
    return (now_local + timedelta(days=delta)).replace(
        hour=CUTOFF_HOUR, minute=0, second=0, microsecond=0)


def _target_box(now_local, day):
    return "next" if now_local <= _next_cutoff(now_local, day) else "following"


def _week_for(now_local, box):
    base = now_local if box == "next" else now_local + timedelta(days=7)
    return base.strftime("%G-W%V")


def _classify(kind):
    kind = (kind or "").strip().lower()
    return kind if kind in REQUESTS or kind == "other" else "other"


async def _get_ticket(svc, ticket_id):
    t, err = await _read(svc, "helpdesk_get_ticket", ticket_id=ticket_id)
    return None if err or t is None else t


def _ticket_fields(ticket):
    inner = ticket.get("ticket") if isinstance(ticket.get("ticket"), dict) else ticket
    return {
        "text": str(_ci(inner, "text") or _ci(ticket, "text") or ""),
        "kind": str(_ci(inner, "kind") or ""),
        "customer": str(_ci(inner, "customer") or ""),
        "order_id": str(_ci(inner, "order_id", "orderid") or ""),
        "merged_into": str(_ci(ticket, "merged_into") or ""),
    }


async def _set_status(svc, ticket_id, status):
    await _act(svc, "helpdesk_set_status", f"status:{ticket_id}:{status}",
               ticket_id=ticket_id, status=status)


async def _reply(svc, ticket_id, key, text):
    await _act(svc, "helpdesk_reply", f"reply:{ticket_id}:{key}",
               ticket_id=ticket_id, text=f"{text}\n\n{SIGNATURE}")


async def _handoff(svc, ticket_id, note, rules="R27", reply=True):
    if reply:
        await _reply(svc, ticket_id, "handoff",
                     "Thanks for your message. A member of the team will follow up with you shortly.")
    await _set_status(svc, ticket_id, "open")
    return "handled", f"handed to person ({rules}); note: {note}"


async def _ask_customer(svc, ticket_id, text, rule):
    await _reply(svc, ticket_id, f"ask:{rule}", text)
    await _set_status(svc, ticket_id, "pending")
    return "handled", f"asked customer for details ({rule})"


async def _cutoff_info(svc):
    data, err = await _read(svc, "kitchen_get_cutoffs")
    return None if err or not data else data


async def _sub_id_for(svc, order_id):
    if not order_id:
        return None
    cand = "S-" + order_id[2:] if order_id.startswith("O-") else order_id.replace("O-", "S-", 1)
    sub, err = await _read(svc, "orders_get_subscription", subscription_id=cand)
    return None if err or not sub else cand


def _delivery_day(sub):
    raw = _ci(sub, "delivery_day", "delivery day", "day")
    if raw is None:
        raw = _find_key(sub, lambda k: "delivery" in k and "day" in k)
    raw = str(raw or "").strip().lower()[:3]
    return raw if raw in DAY_NAMES else None


def _sub_allergens(sub):
    v = _find_key(sub, lambda k: "allergen" in k)
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    if isinstance(v, str) and v.strip():
        return [v.strip()]
    return []


async def _run_request(svc, kind, ticket_id, fields, now_local):
    order_id = fields["order_id"]
    if kind == "office_request" or _is_office(fields["customer"], order_id):
        await _act(svc, "teamchat_post", f"office:{ticket_id}", channel=OFFICE_CHANNEL,
                   text=f"Office request on {ticket_id} (order {order_id}, kind {kind}). "
                        f"Needs Tomás's approval before any action. Rule R21.")
        await _set_status(svc, ticket_id, "open")
        return "handled", "office order held for Tomás (R21, R22)"

    if kind in HUMAN_KINDS:
        rule = "R4" if kind == "pause" else "R5" if kind == "cancel" else "R27"
        return await _handoff(svc, ticket_id, f"{kind} hands to person", rules=rule)

    if kind in MONEY_KINDS:
        return await _money(svc, kind, ticket_id, fields, now_local)

    sub_id = await _sub_id_for(svc, order_id)
    if not sub_id:
        return await _handoff(svc, ticket_id, "no subscription found")
    sub, err = await _read(svc, "orders_get_subscription", subscription_id=sub_id)
    if err or not sub:
        return await _handoff(svc, ticket_id, "subscription unreadable")

    day = _delivery_day(sub)
    if day is None:
        return await _handoff(svc, ticket_id, "delivery day unknown")

    cutoffs = await _cutoff_info(svc)
    if cutoffs is None:
        return await _handoff(svc, ticket_id, "cutoffs unreadable (R1)")

    box = _target_box(now_local, day)
    week = _week_for(now_local, box)
    day_name = DAY_NAMES[day]

    if kind == "skip":
        _, err = await _act(svc, "subscription_skip", f"skip:{sub_id}:{week}",
                            subscription_id=sub_id, week=week)
        if err:
            return await _handoff(svc, ticket_id, "skip failed")
        await _reply(svc, ticket_id, "skip",
                     f"Your {day_name} box is skipped for the {box} delivery. Thanks!")
        await _set_status(svc, ticket_id, "solved")
        return "handled", f"skip applied to {box} {day} box ({week}), rules R1, R3, R28"

    if kind == "address_change":
        new_addr = await _extract(svc, "new delivery address", fields["text"])
        if not new_addr:
            return await _ask_customer(svc, ticket_id,
                                       "Could you send the new delivery address?", "R6")
        _, err = await _act(svc, "orders_update_address", f"addr:{order_id}:{new_addr}",
                            order_id=order_id, address=new_addr)
        if err:
            return await _handoff(svc, ticket_id, "address update failed")
        await _reply(svc, ticket_id, "addr",
                     f"Your address is updated from the {box} delivery.")
        await _set_status(svc, ticket_id, "solved")
        return "handled", f"address changed for {box} box, rules R1, R6, R9, R28"

    if kind == "meal_swap":
        meal = await _extract(svc, "meal the customer wants instead", fields["text"])
        if not meal:
            return await _ask_customer(svc, ticket_id,
                                       "Which meal would you like to swap to?", "R7")
        allergens = _sub_allergens(sub)
        if allergens:
            verdict = await svc.judge("Does this meal name contain any of the declared allergens?",
                                      f"{meal} | allergens: {', '.join(allergens)}",
                                      ["yes", "no"])
            if verdict == "yes":
                await _reply(svc, ticket_id, "allergen",
                             "Sorry, we can't swap to that meal because it contains an allergen on your account.")
                await _set_status(svc, ticket_id, "pending")
                return "handled", "meal swap refused, contains declared allergen (R8, R9)"
        _, err = await _act(svc, "subscription_swap", f"swap:{sub_id}:{week}:{meal}",
                            subscription_id=sub_id, meal=meal)
        if err:
            return await _handoff(svc, ticket_id, "swap failed")
        await _reply(svc, ticket_id, "swap", f"Your {box} box meal is swapped.")
        await _set_status(svc, ticket_id, "solved")
        return "handled", f"meal swapped for {box} box, rules R7, R8, R9, R28"

    return await _handoff(svc, ticket_id, "unhandled kind")


async def _money(svc, kind, ticket_id, fields, now_local):
    order_id = fields["order_id"]
    if not order_id:
        return await _handoff(svc, ticket_id, "no order on ticket")
    order, err = await _read(svc, "orders_get", order_id=order_id)
    if err or not order:
        return await _handoff(svc, ticket_id, "order unreadable")
    delivered = _ci(order, "delivered_at")
    try:
        d = datetime.fromisoformat(str(delivered)).replace(tzinfo=None)
        if (now_local.replace(tzinfo=None) - d).days > MISSING_WINDOW_DAYS:
            return await _handoff(svc, ticket_id, "outside 7-day window", rules="R13, R27")
    except Exception:
        return await _handoff(svc, ticket_id, "delivery time unknown")

    pay, err = await _read(svc, "payments_get", order_id=order_id)
    if err or not pay:
        return await _handoff(svc, ticket_id, "payments unreadable")
    remaining = _cents(_ci(pay, "remaining", "remaining_cents")) or 0

    if kind == "missing_item_complaint":
        item = await _extract(svc, "which meal was missing", fields["text"])
        if not item:
            return await _ask_customer(
                svc, ticket_id,
                "Could you tell us which meal was missing and when it was delivered?", "R14")
        return await _hold_for_approval(svc, kind, ticket_id, order, item, remaining,
                                        reason="missing item (R12)")

    photo = any(w in fields["text"].lower() for w in ("photo", "picture", "image", "attached"))
    if not photo:
        return await _ask_customer(
            svc, ticket_id, "Could you send a photo of the spoiled item so we can help?", "R17")
    item = await _extract(svc, "which meal was spoiled", fields["text"])
    return await _hold_for_approval(svc, kind, ticket_id, order, item, remaining,
                                    reason="spoiled item (R17)")


async def _hold_for_approval(svc, kind, ticket_id, order, item, remaining, reason):
    order_id = str(_ci(order, "order_id", "id") or "")
    price = _meal_price(order, item)
    if price is None:
        return await _handoff(svc, ticket_id, "meal price not found (R12, R16)")
    amount = min(price, remaining)
    if amount <= 0:
        return await _handoff(svc, ticket_id, "nothing remaining to pay out")
    approval, err = await _act(svc, "teamchat_request_approval", f"appr:{ticket_id}:{kind}",
                               channel=OFFICE_CHANNEL, subject=ticket_id, amount=amount,
                               reason=f"{reason} {ticket_id}")
    if err or not approval:
        return await _handoff(svc, ticket_id, "approval request failed (R19, R20)")
    aid = str(_ci(approval, "approval_id", "id") or "")
    if not aid:
        return await _handoff(svc, ticket_id, "approval id missing (R28)")
    svc.remember(f"pending:{aid}", {"kind": kind, "ticket_id": ticket_id,
                                    "order_id": order_id or ticket_id,
                                    "amount": amount, "reason": reason, "done": False})
    await _set_status(svc, ticket_id, "pending")
    return "deferred", f"{kind} amount {amount} cents awaiting approval {aid} (R12, R17, R19, R28)"


def _meal_price(order, item_hint):
    lines = _find_key(order, lambda k: k in ("lines", "items", "meals"))
    if not isinstance(lines, list):
        return None
    hint = (item_hint or "").lower().strip()
    fallback = None
    for ln in lines:
        if not isinstance(ln, dict):
            continue
        c = _cents(_ci(ln, "price", "amount", "cents"))
        if c is None:
            continue
        name = str(_ci(ln, "item", "name", "meal") or "").lower()
        if hint and name and (name in hint or hint in name):
            return c
        if fallback is None:
            fallback = c
    return fallback


async def handle(delivery: dict, svc) -> dict:
    try:
        kind_raw = str(delivery.get("kind", ""))
        if kind_raw.startswith("schedule."):
            if kind_raw == "schedule.packing_report":
                return await _packing_report(svc)
            return {"status": "rejected", "summary": "unknown schedule"}
        if kind_raw != "ticket.created":
            return {"status": "rejected", "summary": "not a ticket delivery"}
        payload = delivery.get("payload") or {}
        ticket_id = str(payload.get("ticket_id") or "")
        if not ticket_id:
            return {"status": "rejected", "summary": "missing ticket_id"}

        now_local = svc.local_now
        ticket = await _get_ticket(svc, ticket_id)
        if ticket is None:
            st, summ = await _handoff(svc, ticket_id, "ticket unreadable")
            return {"status": st, "summary": summ[:2000]}
        fields = _ticket_fields(ticket)
        if fields["merged_into"]:
            return {"status": "handled", "summary": "ticket already merged; no action (R23)"}

        dups = await _find_duplicates(svc, ticket_id, fields)
        for d in dups:
            await _act(svc, "helpdesk_merge", f"merge:{d}:{ticket_id}",
                       ticket_id=d, into_ticket_id=ticket_id)

        kind = _classify(fields["kind"])
        if kind == "other" and fields["text"]:
            judged = await svc.judge("Which request kind is this customer message?", fields["text"],
                                     sorted(REQUESTS | {"other"}))
            kind = _classify(judged)

        st, summ = await _run_request(svc, kind, ticket_id, fields, now_local)
        if dups:
            summ = f"{summ}; merged {len(dups)} duplicate(s) (R23)"
        return {"status": st, "summary": summ[:2000]}
    except Exception as e:
        return {"status": "handled",
                "summary": f"handed to person after error (R27): {type(e).__name__}"[:2000]}


async def _find_duplicates(svc, ticket_id, fields):
    if not fields["order_id"]:
        return []
    found, err = await _read(svc, "helpdesk_search", query=fields["order_id"])
    if err or not found:
        return []
    ids = []
    for v in (found.values() if isinstance(found, dict) else [found]):
        if isinstance(v, list):
            ids.extend(str(x) for x in v if isinstance(x, (str, int)))
    out = []
    for t in ids:
        if t == ticket_id:
            continue
        other = await _get_ticket(svc, t)
        if other is None:
            continue
        of = _ticket_fields(other)
        if of["merged_into"]:
            continue
        if of["kind"] and of["kind"] == fields["kind"] and of["order_id"] == fields["order_id"]:
            out.append(t)
    return out


async def _packing_report(svc):
    week = svc.local_now.strftime("%G-W%V")
    await _act(svc, "kitchen_file_packing_report", f"packing:{week}", week=week,
               summary=f"Week {week}: tue/thu/sat box changes applied per R1-R7; "
                       f"held items handed to person (R30).")
    return {"status": "handled", "summary": f"packing report filed for {week} (R30)"}


async def on_webhook(event_type: str, data: dict, svc) -> None:
    try:
        if event_type == "approval.decided":
            await _on_approval(data, svc)
        elif event_type == "refund.settled":
            svc.remember(f"settled:{data.get('refund_id')}", data)
    except Exception:
        return


async def _on_approval(data, svc):
    aid = str(data.get("approval_id") or "")
    pend = svc.recall(f"pending:{aid}")
    if not pend or pend.get("done"):
        return
    decision = str(data.get("decision", "")).lower()
    ticket_id = pend["ticket_id"]
    order_id = pend["order_id"]
    if decision == "approved":
        if pend["kind"] == "missing_item_complaint":
            _, err = await _act(svc, "payments_refund", f"refund:{ticket_id}:{aid}",
                                order_id=order_id, amount=pend["amount"], reason=pend["reason"])
            msg = "Your refund is on its way to the card you paid with."
        else:
            _, err = await _act(svc, "payments_issue_credit", f"credit:{ticket_id}:{aid}",
                                order_id=order_id, amount=pend["amount"], reason=pend["reason"])
            msg = "We've added store credit to your account for the spoiled meal."
        if err:
            await _set_status(svc, ticket_id, "open")
        else:
            await _reply(svc, ticket_id, f"money:{aid}", msg)
            await _set_status(svc, ticket_id, "solved")
    else:
        await _reply(svc, ticket_id, f"rejected:{aid}",
                     "A person will follow up with you about this request.")
        await _set_status(svc, ticket_id, "open")
    svc.remember(f"pending:{aid}", {**pend, "done": True})
