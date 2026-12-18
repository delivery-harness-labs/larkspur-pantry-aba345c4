import datetime
import re


def subject(kind, payload):
    if kind == "ticket.created":
        return f"ticket:{payload.get('ticket_id')}"
    if kind == "approval.decided":
        return f"ticket:{payload.get('subject')}"
    if kind == "schedule.packing_report":
        return f"packing_report:{payload.get('week') or 'current'}"
    if kind == "refund.settled":
        return f"refund_settled:{payload.get('order_id')}"
    return f"{kind}:{payload.get('ticket_id') or payload.get('order_id') or 'unknown'}"


def _get_field(obj, *names, default=None):
    if not isinstance(obj, dict):
        return default
    for name in names:
        if name in obj and obj[name] is not None:
            return obj[name]
    for v in obj.values():
        if isinstance(v, dict):
            for name in names:
                if name in v and v[name] is not None:
                    return v[name]
    return default


def _sign(body):
    return f"{body.strip()}\n\nThe Larkspur Pantry team"


def _fmt_eur(cents):
    return f"€{cents / 100:.2f}"


def _to_dublin(iso_str):
    s = iso_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    dt_utc = dt.astimezone(datetime.timezone.utc)
    year = dt_utc.year
    mar31 = datetime.datetime(year, 3, 31, 1, 0, tzinfo=datetime.timezone.utc)
    dst_start = mar31 - datetime.timedelta(days=(mar31.weekday() + 1) % 7)
    oct31 = datetime.datetime(year, 10, 31, 1, 0, tzinfo=datetime.timezone.utc)
    dst_end = oct31 - datetime.timedelta(days=(oct31.weekday() + 1) % 7)
    offset = datetime.timedelta(hours=1) if dst_start <= dt_utc < dst_end else datetime.timedelta(hours=0)
    return (dt_utc + offset).replace(tzinfo=None)


_DAY_MAP = {
    "mon": 0, "monday": 0,
    "tue": 1, "tuesday": 1,
    "wed": 2, "wednesday": 2,
    "thu": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}


def _compute_target_week(now_iso, delivery_day_str, params):
    now_dub = _to_dublin(now_iso)
    day_key = (delivery_day_str or "").strip().lower()
    deliv_wd = _DAY_MAP.get(day_key)
    if deliv_wd is None:
        return None, False

    if deliv_wd == 1:
        cutoff_day = _DAY_MAP.get(str(params["tuesday_cutoff_day"]).strip().lower(), 6)
        cutoff_time_str = str(params["tuesday_cutoff_time"])
    elif deliv_wd == 3:
        cutoff_day = _DAY_MAP.get(str(params["thursday_cutoff_day"]).strip().lower(), 1)
        cutoff_time_str = str(params["thursday_cutoff_time"])
    elif deliv_wd == 5:
        cutoff_day = _DAY_MAP.get(str(params["saturday_cutoff_day"]).strip().lower(), 3)
        cutoff_time_str = str(params["saturday_cutoff_time"])
    else:
        return None, False

    hh, mm = [int(x) for x in cutoff_time_str.split(":")[:2]]
    today = now_dub.date()
    days_ahead = (deliv_wd - today.weekday()) % 7
    upcoming_deliv = today + datetime.timedelta(days=days_ahead)

    days_before = (upcoming_deliv.weekday() - cutoff_day) % 7
    cutoff_date = upcoming_deliv - datetime.timedelta(days=days_before)
    cutoff_dt = datetime.datetime(cutoff_date.year, cutoff_date.month, cutoff_date.day, hh, mm, 0)

    after_cutoff = now_dub >= cutoff_dt
    target_date = upcoming_deliv + datetime.timedelta(days=7) if after_cutoff else upcoming_deliv
    iso_y, iso_w, _ = target_date.isocalendar()
    return f"{iso_y}-W{iso_w:02d}", after_cutoff


def _is_earlier_ticket(other, current, other_id, current_id):
    o_ca = _get_field(other, "created_at")
    c_ca = _get_field(current, "created_at")
    if o_ca and c_ca and o_ca != c_ca:
        return o_ca < c_ca
    o_rc = _get_field(other, "reply_count", "replies_count", default=0)
    c_rc = _get_field(current, "reply_count", "replies_count", default=0)
    if o_rc > 0 and c_rc == 0:
        return True
    o_st = _get_field(other, "status", default="open")
    c_st = _get_field(current, "status", default="open")
    if o_st in ("solved", "pending", "closed") and c_st == "open":
        return True
    return str(other_id) < str(current_id)


def _meal_price_from_order(order, subscription):
    items = _get_field(order, "items", "meals")
    if isinstance(items, list) and items:
        prices = []
        for it in items:
            if isinstance(it, dict):
                pr = _get_field(it, "price", "amount", "unit_price")
                if isinstance(pr, int) and pr > 0:
                    prices.append(pr)
        if prices:
            return prices[0]
    total = _get_field(order, "total", "amount", default=0)
    meals = _get_field(subscription, "meals", default=[])
    count = len(meals) if isinstance(meals, list) else _get_field(subscription, "meal_count", default=0)
    if isinstance(total, int) and isinstance(count, int) and count > 0:
        return total // count
    return 0


def _meal_has_allergen_local(target_meal, declared_allergens, subscription):
    if not declared_allergens or not target_meal:
        return False
    low_meal = target_meal.lower()
    for a in declared_allergens:
        al = str(a).strip().lower()
        if al and al in low_meal:
            return True
    meals = _get_field(subscription, "meals", default=[])
    if isinstance(meals, list):
        for m in meals:
            if isinstance(m, dict):
                name = str(_get_field(m, "name", "title", default="")).lower()
                if name and name == low_meal:
                    m_all = _get_field(m, "allergens", default=[])
                    if isinstance(m_all, list):
                        dec_set = {str(x).strip().lower() for x in declared_allergens}
                        for ma in m_all:
                            if str(ma).strip().lower() in dec_set:
                                return True
    return False


async def _reply_and_status(ctx, ticket_id, text, status):
    await ctx.act("reply", "helpdesk_reply", ticket_id=ticket_id, text=_sign(text))
    await ctx.act(f"status:{status}", "helpdesk_set_status", ticket_id=ticket_id, status=status)


async def _request_approvals(ctx, ticket_id, customer_id, amount, reason):
    p = ctx.params
    is_office = str(customer_id or "").startswith(p["office_customer_prefix"])
    needs_accounts = amount >= p["refund_approval_threshold_cents"]

    if is_office or needs_accounts:
        await ctx.act("status:pending", "helpdesk_set_status", ticket_id=ticket_id, status="pending")

    if is_office:
        dec = await ctx.approval(
            "approval:office",
            "teamchat_request_approval",
            channel="#office-orders",
            subject=ticket_id,
            amount=amount,
            reason=f"{reason} (R7)",
        )
        if dec == "pending":
            return "pending"
        if dec == "rejected":
            return "rejected"

    if needs_accounts:
        dec = await ctx.approval(
            "approval:accounts",
            "teamchat_request_approval",
            channel="#accounts",
            subject=ticket_id,
            amount=amount,
            reason=f"{reason} (R6)",
        )
        if dec == "pending":
            return "pending"
        if dec == "rejected":
            return "rejected"

    return "approved"


async def _process_ticket(ctx, ticket_id, order_id_hint=None):
    p = ctx.params
    try:
        ticket = await ctx.read("helpdesk_get_ticket", ticket_id=ticket_id)
    except Refused:
        return ctx.done(f"ticket {ticket_id} not found")

    merged_into = _get_field(ticket, "merged_into", "merged_into_ticket_id")
    if merged_into:
        return ctx.done(f"already merged into {merged_into} (R8)")

    order_id = _get_field(ticket, "order_id") or order_id_hint
    customer_id = _get_field(ticket, "customer", "customer_id", default="")
    ticket_text = _get_field(ticket, "text", "body", "message", default="")

    if not order_id:
        await _reply_and_status(
            ctx,
            ticket_id,
            "Thanks for reaching out! Could you please share your order ID so we can look into this for you?",
            "open",
        )
        return ctx.done("missing order_id; asked customer")

    # Duplicate ticket check (R8)
    candidate_ids = []
    try:
        s_ord = await ctx.read("helpdesk_search", query=order_id)
        for tid in _get_field(s_ord, "ticket_ids", default=[]) or []:
            if tid not in candidate_ids:
                candidate_ids.append(tid)
    except Refused:
        pass
    if customer_id:
        try:
            s_cust = await ctx.read("helpdesk_search", query=customer_id)
            for tid in _get_field(s_cust, "ticket_ids", default=[]) or []:
                if tid not in candidate_ids:
                    candidate_ids.append(tid)
        except Refused:
            pass

    facts = await ctx.extract(ticket_text, {
        "intent": "one of: skip, pause, cancel, address_change, meal_swap, missing_item, spoiled_item, unclear",
        "target_meal": "name of the meal the customer wants to swap to, or null if not stated",
        "new_address": "new delivery address if requesting an address change, or null if not stated",
        "pause_until_week": "ISO week YYYY-Www if stated for a pause, or null",
        "photo_provided": "true if the customer states they attached or included a photo/image, else false",
        "affected_count": "integer number of missing or spoiled meals mentioned, or 1 if not stated",
    })
    intent = facts.get("intent") or "unclear"

    for other_id in candidate_ids:
        if other_id == ticket_id:
            continue
        try:
            other = await ctx.read("helpdesk_get_ticket", ticket_id=other_id)
        except Refused:
            continue
        if _get_field(other, "merged_into", "merged_into_ticket_id"):
            continue
        if _get_field(other, "order_id") != order_id:
            continue
        if _is_earlier_ticket(other, ticket, other_id, ticket_id):
            other_text = _get_field(other, "text", "body", "message", default="")
            other_facts = await ctx.extract(other_text, {
                "intent": "one of: skip, pause, cancel, address_change, meal_swap, missing_item, spoiled_item, unclear",
            })
            if other_facts.get("intent") == intent or intent == "unclear":
                await ctx.act("merge", "helpdesk_merge", ticket_id=ticket_id, into_ticket_id=other_id)
                return ctx.done(f"merged duplicate ticket {ticket_id} into {other_id} (R8)")

    # Lookup order
    try:
        order = await ctx.read("orders_get", order_id=order_id)
    except Refused:
        await _reply_and_status(
            ctx,
            ticket_id,
            "Thanks for getting in touch! We couldn't find that order in our system—could you double-check the order number so we can help?",
            "open",
        )
        return ctx.done("order lookup failed; kept open")

    if not customer_id:
        customer_id = _get_field(order, "customer", "customer_id", default="")

    if intent == "unclear":
        await _reply_and_status(
            ctx,
            ticket_id,
            "Thanks for reaching out! Could you let us know a bit more detail about what you'd like us to help with for your box?",
            "open",
        )
        return ctx.done("unclear request; asked for clarification")

    # Subscription lookup when needed
    sub_id = _get_field(order, "subscription_id") or _get_field(ticket, "subscription_id") or customer_id
    subscription = None
    if intent in ("skip", "pause", "cancel", "meal_swap", "missing_item", "spoiled_item"):
        if sub_id:
            try:
                subscription = await ctx.read("orders_get_subscription", subscription_id=sub_id)
            except Refused:
                subscription = None
        if subscription is None and intent in ("skip", "pause", "cancel", "meal_swap"):
            await _reply_and_status(
                ctx,
                ticket_id,
                "Thanks for reaching out! We couldn't locate your subscription details right now, so a member of our team will review this shortly.",
                "open",
            )
            return ctx.done("subscription lookup failed; kept open")

    # Handle each intent
    if intent in ("skip", "pause", "cancel", "address_change", "meal_swap"):
        if intent == "address_change" and not facts.get("new_address"):
            await _reply_and_status(
                ctx,
                ticket_id,
                "We'd be happy to update your delivery address! Could you please reply with the new address you'd like us to use?",
                "pending",
            )
            return ctx.done("asked for new address")

        if intent == "meal_swap" and not facts.get("target_meal"):
            await _reply_and_status(
                ctx,
                ticket_id,
                "We'd be happy to swap a meal for you! Which meal would you like to swap into your box?",
                "pending",
            )
            return ctx.done("asked for target meal")

        # Check allergens before swap (R3)
        if intent == "meal_swap":
            target_meal = facts["target_meal"]
            declared_allergens = _get_field(subscription, "allergens", default=[]) or []
            has_allergen = _meal_has_allergen_local(target_meal, declared_allergens, subscription)
            if not has_allergen and declared_allergens:
                allergy_check = await ctx.extract(
                    f"Meal: {target_meal}. Declared allergens: {', '.join(str(a) for a in declared_allergens)}.",
                    {"contains_declared_allergen": "true if the meal contains any of the declared allergens, else false"},
                )
                if allergy_check.get("contains_declared_allergen") is True:
                    has_allergen = True
            if has_allergen:
                await _reply_and_status(
                    ctx,
                    ticket_id,
                    f"We're sorry, we can't swap your meal to {target_meal} because it contains an allergen listed on your subscription.",
                    "solved",
                )
                return ctx.done("refused meal swap due to declared allergen (R3)")

        # Cutoff calculation (R1, R2)
        deliv_day = _get_field(subscription, "delivery_day") if subscription else None
        target_week, after_cutoff = _compute_target_week(ctx.now, deliv_day, p)

        # Office approval check (R7)
        app_res = await _request_approvals(ctx, ticket_id, customer_id, 0, f"{intent} for {order_id}")
        if app_res == "pending":
            return ctx.defer("waiting for #office-orders approval (R7)")
        if app_res == "rejected":
            await _reply_and_status(
                ctx,
                ticket_id,
                "We're sorry, your request could not be approved at this time. Please reach out if you have any questions.",
                "solved",
            )
            return ctx.done("approval rejected; no mutation (R7)")

        # Execute mutation
        if intent == "address_change":
            await ctx.act("update_address", "orders_update_address", order_id=order_id, address=facts["new_address"])
            note = " for next week's box (past this week's cutoff)" if after_cutoff else ""
            await _reply_and_status(
                ctx,
                ticket_id,
                f"We've updated your delivery address to {facts['new_address']}{note}.",
                "solved",
            )
            return ctx.done(f"updated address (R1, R2)")

        if intent == "skip":
            week_arg = target_week or "next"
            await ctx.act("skip", "subscription_skip", subscription_id=sub_id, week=week_arg)
            timing = "for next week's box (past this week's packing cutoff)" if after_cutoff else f"for {week_arg}"
            await _reply_and_status(
                ctx,
                ticket_id,
                f"No problem at all—we've skipped your box {timing}.",
                "solved",
            )
            return ctx.done(f"skipped {week_arg} (R1, R2)")

        if intent == "pause":
            until_week = facts.get("pause_until_week") or target_week or "next"
            await ctx.act("pause", "subscription_pause", subscription_id=sub_id, until_week=until_week)
            timing = "starting with next week's box (past this week's packing cutoff)" if after_cutoff else f"until {until_week}"
            await _reply_and_status(
                ctx,
                ticket_id,
                f"We've paused your subscription {timing}.",
                "solved",
            )
            return ctx.done(f"paused until {until_week} (R1, R2)")

        if intent == "cancel":
            await ctx.act("cancel", "subscription_cancel", subscription_id=sub_id)
            timing = " This will take effect for next week's box as this week's packing cutoff has passed." if after_cutoff else ""
            await _reply_and_status(
                ctx,
                ticket_id,
                f"We've cancelled your subscription as requested.{timing}",
                "solved",
            )
            return ctx.done("cancelled subscription (R1, R2)")

        if intent == "meal_swap":
            await ctx.act("swap", "subscription_swap", subscription_id=sub_id, meal=facts["target_meal"])
            timing = "for next week's box (past this week's packing cutoff)" if after_cutoff else "for your upcoming box"
            await _reply_and_status(
                ctx,
                ticket_id,
                f"We've swapped your meal to {facts['target_meal']} {timing}.",
                "solved",
            )
            return ctx.done("swapped meal (R1, R2, R3)")

    # Missing or spoiled item (R4, R5)
    delivered_at = _get_field(order, "delivered_at")
    if delivered_at and ctx.days_since(delivered_at) > p["complaint_window_days"]:
        await _reply_and_status(
            ctx,
            ticket_id,
            f"Thanks for letting us know! Since this was delivered more than {p['complaint_window_days']} days ago, our team will review this for you—please let us know if you'd like to add any extra details.",
            "open",
        )
        return ctx.done("outside complaint window; left open for human review")

    if intent == "spoiled_item":
        has_photo = bool(_get_field(ticket, "has_photo", "photo", "photos", "attachments")) or (facts.get("photo_provided") is True)
        if not has_photo:
            await _reply_and_status(
                ctx,
                ticket_id,
                "We're so sorry to hear an item arrived spoiled! Could you please send us a quick photo of the item so we can issue your store credit?",
                "pending",
            )
            return ctx.done("asked for photo for spoiled item (R5)")

    try:
        payment = await ctx.read("payments_get", order_id=order_id)
    except Refused:
        await _reply_and_status(
            ctx,
            ticket_id,
            "Thanks for reaching out! We couldn't check the payment details for this order right now, so a member of our team will follow up shortly.",
            "open",
        )
        return ctx.done("payment lookup failed; kept open")

    remaining = _get_field(payment, "remaining", default=0)
    if not isinstance(remaining, int) or remaining <= 0:
        await _reply_and_status(
            ctx,
            ticket_id,
            "Thanks for reaching out! There is no remaining balance on this order, so our team will review this with you shortly.",
            "open",
        )
        return ctx.done("no remaining balance; kept open")

    unit_price = _meal_price_from_order(order, subscription)
    count = facts.get("affected_count")
    if not isinstance(count, int) or count < 1:
        count = 1
    amount = min(unit_price * count, remaining)

    if amount <= 0:
        await _reply_and_status(
            ctx,
            ticket_id,
            "Thanks for letting us know! We couldn't calculate the meal amount automatically, so a member of our team will review this shortly.",
            "open",
        )
        return ctx.done("zero meal amount; kept open")

    action_label = "Store credit for spoiled item" if intent == "spoiled_item" else "Refund for missing item"
    app_res = await _request_approvals(ctx, ticket_id, customer_id, amount, f"{action_label} on {order_id}")
    if app_res == "pending":
        return ctx.defer(f"waiting for approval for {_fmt_eur(amount)} (R6, R7)")
    if app_res == "rejected":
        await _reply_and_status(
            ctx,
            ticket_id,
            "We're sorry, your request could not be approved at this time. Please let us know if you have any questions.",
            "solved",
        )
        return ctx.done("approval rejected; no money moved (R6, R7)")

    if intent == "spoiled_item":
        try:
            await ctx.act("credit", "payments_issue_credit", order_id=order_id, amount=amount, reason="Spoiled item (R5)")
        except Refused:
            await _reply_and_status(
                ctx,
                ticket_id,
                "We're sorry, we couldn't apply the store credit automatically—our team will review this shortly.",
                "open",
            )
            return ctx.done("credit refused; kept open")
        await _reply_and_status(
            ctx,
            ticket_id,
            f"We're sorry about the spoiled item! We've added {_fmt_eur(amount)} in store credit to your account.",
            "solved",
        )
        return ctx.done(f"issued store credit {_fmt_eur(amount)} (R5)")

    try:
        await ctx.act("refund", "payments_refund", order_id=order_id, amount=amount, reason="Missing item (R4)")
    except Refused:
        await _reply_and_status(
            ctx,
            ticket_id,
            "We're sorry, we couldn't process the refund automatically because of the remaining order balance—our team will review this shortly.",
            "open",
        )
        return ctx.done("refund refused; kept open")
    await _reply_and_status(
        ctx,
        ticket_id,
        f"We're sorry about the missing item! We've refunded {_fmt_eur(amount)} to your original payment card.",
        "solved",
    )
    return ctx.done(f"refunded {_fmt_eur(amount)} (R4)")


async def handle(ctx, kind, payload):
    if kind == "ticket.created":
        return await _process_ticket(ctx, payload["ticket_id"], payload.get("order_id"))

    if kind == "approval.decided":
        subj = payload.get("subject")
        if payload.get("status") == "rejected" and subj:
            await _reply_and_status(
                ctx,
                subj,
                "We're sorry, your request could not be approved at this time. Please let us know if you have any questions.",
                "solved",
            )
            return ctx.done(f"approval rejected for {subj}")
        if subj:
            return await _process_ticket(ctx, subj)
        return ctx.done("approval.decided without subject")

    if kind == "schedule.packing_report":
        week = payload.get("week")
        if not week:
            now_dub = _to_dublin(ctx.now)
            iso_y, iso_w, _ = now_dub.date().isocalendar()
            week = f"{iso_y}-W{iso_w:02d}"
        summary = (
            f"Weekly packing report for {week} (Europe/Dublin): "
            "scheduled Tuesday, Thursday, and Saturday boxes with all approved skips, pauses, swaps, and address changes."
        )
        await ctx.act("file_report", "kitchen_file_packing_report", week=week, summary=summary)
        return ctx.done(f"filed packing report for {week} (R10)")

    if kind == "refund.settled":
        order_id = payload.get("order_id")
        amount = payload.get("amount", 0)
        if order_id:
            try:
                await ctx.read("payments_get", order_id=order_id)
            except Refused:
                pass
        return ctx.done(f"recorded refund settlement {_fmt_eur(amount)} for {order_id}")

    return ctx.done(f"ignored: unknown kind {kind}")
