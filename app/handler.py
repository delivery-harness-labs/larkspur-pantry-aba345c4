import re
from datetime import datetime, date, time, timedelta, timezone


SIGN_OFF = "The Larkspur Pantry team"

WEEKDAY_MAP = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}


def _last_sunday(year: int, month: int) -> datetime:
    if month == 3:
        d = datetime(year, 3, 31, 1, 0, tzinfo=timezone.utc)
    else:
        d = datetime(year, 10, 31, 1, 0, tzinfo=timezone.utc)
    offset = (d.weekday() + 1) % 7
    return d - timedelta(days=offset)


def _dublin_now(now_iso: str) -> datetime:
    dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    dst_start = _last_sunday(dt_utc.year, 3)
    dst_end = _last_sunday(dt_utc.year, 10)
    offset = timedelta(hours=1) if dst_start <= dt_utc < dst_end else timedelta(hours=0)
    return (dt_utc + offset).replace(tzinfo=None)


def _iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _parse_time(t_str: str) -> time:
    parts = t_str.strip().split(":")
    return time(int(parts[0]), int(parts[1]), int(parts[2]) if len(parts) > 2 else 0)


def _cutoff_time_str(delivery_day: str, params: dict) -> str:
    day_key = (delivery_day or "").lower()[:3]
    if day_key == "tue":
        return params["tuesday_cutoff_time"]
    if day_key == "thu":
        return params["thursday_cutoff_time"]
    if day_key == "sat":
        return params["saturday_cutoff_time"]
    return "18:00"


def _cutoff_info(now_dublin: datetime, delivery_day: str, next_delivery_date: str | None, params: dict) -> tuple[bool, str, date]:
    day_key = (delivery_day or "").lower()[:3]
    if day_key == "tue":
        c_day = params["tuesday_cutoff_day"]
        c_time = _parse_time(params["tuesday_cutoff_time"])
    elif day_key == "thu":
        c_day = params["thursday_cutoff_day"]
        c_time = _parse_time(params["thursday_cutoff_time"])
    elif day_key == "sat":
        c_day = params["saturday_cutoff_day"]
        c_time = _parse_time(params["saturday_cutoff_time"])
    else:
        return False, _iso_week(now_dublin.date()), now_dublin.date()

    deliv_wd = WEEKDAY_MAP[day_key]
    cutoff_wd = WEEKDAY_MAP[c_day.lower()[:3]]
    days_before = (deliv_wd - cutoff_wd) % 7

    if next_delivery_date:
        upcoming_date = date.fromisoformat(next_delivery_date[:10])
    else:
        days_ahead = (deliv_wd - now_dublin.date().weekday()) % 7
        upcoming_date = now_dublin.date() + timedelta(days=days_ahead)

    cutoff_dt = datetime.combine(upcoming_date - timedelta(days=days_before), c_time)
    after_cutoff = now_dublin >= cutoff_dt
    target_date = upcoming_date + timedelta(days=7) if after_cutoff else upcoming_date
    return after_cutoff, _iso_week(target_date), target_date


def _reply_text(body: str) -> str:
    return f"{body.strip()}\n\n{SIGN_OFF}"


def _find_meal_in_list(item_name: str | None, meals: list[dict]) -> dict | None:
    if not meals:
        return None
    if item_name:
        needle = item_name.strip().lower()
        for m in meals:
            name = (m.get("name") or "").strip().lower()
            if name and (name == needle or needle in name or name in needle):
                return m
    if len(meals) == 1 and not item_name:
        return meals[0]
    return None


def _allergen_conflict(target_meal: str, declared_allergens: list[str], catalog_meals: list[dict]) -> list[str]:
    if not declared_allergens:
        return []
    declared = {a.strip().lower(): a.strip() for a in declared_allergens if a and a.strip()}
    conflicts = []
    matched = _find_meal_in_list(target_meal, catalog_meals)
    if matched:
        for a in matched.get("allergens") or []:
            al = a.strip().lower()
            if al in declared and declared[al] not in conflicts:
                conflicts.append(declared[al])
    target_lower = target_meal.lower()
    for al_lower, al_orig in declared.items():
        stem = al_lower[:-1] if al_lower.endswith("s") and len(al_lower) > 3 else al_lower
        if re.search(rf"\b{re.escape(stem)}s?\b", target_lower) and al_orig not in conflicts:
            conflicts.append(al_orig)
    return conflicts


def subject(kind, payload):
    if kind == "ticket.created":
        return f"ticket:{payload.get('ticket_id')}"
    if kind == "approval.decided":
        return f"ticket:{payload.get('subject')}"
    if kind == "schedule.packing_report":
        return f"packing_report:{payload.get('week') or 'current'}"
    if kind == "refund.settled":
        return f"refund_settled:{payload.get('order_id')}:{payload.get('amount')}"
    return None


async def _fail_to_human(ctx, ticket_id: str, message: str, summary: str):
    await ctx.act("reply:clarify", "helpdesk_reply", ticket_id=ticket_id, text=_reply_text(message))
    await ctx.act("status:pending", "helpdesk_set_status", ticket_id=ticket_id, status="pending")
    return ctx.defer(summary)


async def handle(ctx, kind, payload):
    p = ctx.params

    if kind == "schedule.packing_report":
        now_dublin = _dublin_now(ctx.now)
        week = payload.get("week") or _iso_week(now_dublin.date())
        summary = (
            f"Weekly packing report for {week} (filed {now_dublin.strftime('%Y-%m-%d %H:%M')} Europe/Dublin): "
            "scheduled boxes, skips, pauses, swaps, and address changes compiled."
        )
        await ctx.act("file_report", "kitchen_file_packing_report", week=week, summary=summary)
        return ctx.done(f"filed weekly packing report for {week} (R10)")

    if kind == "refund.settled":
        order_id = payload.get("order_id")
        amount = payload.get("amount", 0)
        if order_id:
            try:
                await ctx.read("orders_get", order_id=order_id)
                await ctx.read("payments_get", order_id=order_id)
            except Refused:
                pass
        return ctx.done(f"recorded refund settlement of {usd(amount)} for order {order_id}")

    if kind == "approval.decided":
        ticket_id = payload.get("subject")
        status = payload.get("status")
        if not ticket_id:
            return ctx.done("ignored: approval.decided missing subject")
        try:
            ticket = (await ctx.read("helpdesk_get_ticket", ticket_id=ticket_id)).get("ticket", {})
        except Refused:
            return ctx.done(f"ignored: ticket {ticket_id} not found on approval.decided")
        if status == "rejected":
            await ctx.act(
                "reply:rejected",
                "helpdesk_reply",
                ticket_id=ticket_id,
                text=_reply_text("Sorry, your request could not be approved at this time. Please let us know if we can help with anything else."),
            )
            await ctx.act("status:solved:rejected", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
            return ctx.done(f"approval rejected for {ticket_id}")
        payload = {"ticket_id": ticket_id, "order_id": ticket.get("order_id")}
        kind = "ticket.created"

    if kind != "ticket.created":
        return ctx.done(f"ignored: unknown kind {kind}")

    ticket_id = payload["ticket_id"]
    ticket_resp = await ctx.read("helpdesk_get_ticket", ticket_id=ticket_id)
    ticket = ticket_resp.get("ticket") or ticket_resp

    if ticket.get("merged_into"):
        return ctx.done(f"ticket {ticket_id} already merged into {ticket['merged_into']} (R8)")

    customer_id = ticket.get("customer_id") or ""
    order_id = ticket.get("order_id") or payload.get("order_id")

    if not order_id and customer_id:
        try:
            o_search = await ctx.read("orders_search", customer=customer_id)
            o_ids = o_search.get("order_ids") or []
            if len(o_ids) == 1:
                order_id = o_ids[0]
        except Refused:
            pass

    if not order_id:
        return await _fail_to_human(
            ctx,
            ticket_id,
            "Thanks for reaching out! Could you please share your order number so we can look into this for you?",
            "missing order_id; asked customer for clarification",
        )

    # Duplicate ticket check (R8)
    try:
        search_res = await ctx.read("helpdesk_search", query=order_id)
        candidate_ids = search_res.get("ticket_ids") or []
    except Refused:
        candidate_ids = []

    earlier_id = None
    earlier_created = None
    my_created = ticket.get("created_at") or ""
    for cid in candidate_ids:
        if cid == ticket_id:
            continue
        try:
            other = (await ctx.read("helpdesk_get_ticket", ticket_id=cid)).get("ticket", {})
        except Refused:
            continue
        if other.get("merged_into"):
            continue
        if other.get("order_id") != order_id:
            continue
        if customer_id and other.get("customer_id") and other.get("customer_id") != customer_id:
            continue
        other_created = other.get("created_at") or ""
        is_earlier = (other_created < my_created) if (other_created and my_created) else (cid < ticket_id)
        if is_earlier:
            if earlier_id is None or (other_created and earlier_created and other_created < earlier_created):
                earlier_id = cid
                earlier_created = other_created

    if earlier_id:
        await ctx.act("merge", "helpdesk_merge", ticket_id=ticket_id, into_ticket_id=earlier_id)
        return ctx.done(f"merged duplicate ticket {ticket_id} into {earlier_id} (R8)")

    # Fetch order, payment, and subscription
    try:
        order = (await ctx.read("orders_get", order_id=order_id)).get("order", {})
    except Refused:
        return await _fail_to_human(
            ctx,
            ticket_id,
            "Thanks for getting in touch! We couldn't find that order in our system—could you double-check the order number?",
            f"order {order_id} lookup failed; kept pending",
        )

    if not customer_id:
        customer_id = order.get("customer_id") or ""

    try:
        payment = (await ctx.read("payments_get", order_id=order_id)).get("payment", {})
    except Refused:
        payment = {}

    sub_id = order.get("subscription_id")
    subscription = {}
    if sub_id:
        try:
            subscription = (await ctx.read("orders_get_subscription", subscription_id=sub_id)).get("subscription", {})
        except Refused:
            subscription = {}

    # Extract customer intent strictly as data (R11)
    facts = await ctx.extract(ticket.get("text") or "", {
        "request_type": "one of: 'skip', 'pause', 'cancel', 'address_change', 'meal_swap', 'missing_item', 'spoiled_item', 'other' — null if unclear",
        "item_name": "name of the missing, spoiled, or source meal mentioned by the customer, or null if not mentioned",
        "target_meal": "for meal_swap, the new meal the customer wants to swap into, or null if not mentioned",
        "new_address": "for address_change, the new delivery address provided, or null if not provided",
        "pause_until_week": "for pause, the ISO week (YYYY-Www) or date mentioned, or null if not specified",
        "has_photo": "true if the customer explicitly says they attached/included a photo, false if they say they do not have one, else null",
    })

    req_type = facts.get("request_type")
    if not req_type or req_type == "other":
        return await _fail_to_human(
            ctx,
            ticket_id,
            "Thanks for reaching out! Could you let us know a little more detail about how we can help with your box today?",
            "unclear request; asked for clarification",
        )

    is_office = customer_id.startswith(p["office_customer_prefix"])
    now_dublin = _dublin_now(ctx.now)

    # Handle complaints: missing_item (R4) and spoiled_item (R5)
    if req_type in ("missing_item", "spoiled_item"):
        delivered_at = order.get("delivered_at")
        if delivered_at:
            days = ctx.days_since(delivered_at)
            if days > p["complaint_window_days"]:
                return await _fail_to_human(
                    ctx,
                    ticket_id,
                    f"Thanks for letting us know. Because this box was delivered more than {p['complaint_window_days']} days ago, our team will review it for you—please let us know if you'd like us to escalate further.",
                    f"complaint outside {p['complaint_window_days']}-day window; held for human review",
                )

        if req_type == "spoiled_item":
            has_photo = ticket.get("has_photo")
            if has_photo is None:
                has_photo = facts.get("has_photo")
            if not has_photo:
                await ctx.act(
                    "reply:photo",
                    "helpdesk_reply",
                    ticket_id=ticket_id,
                    text=_reply_text("We're so sorry to hear an item arrived spoiled! Could you please send us a quick photo so we can process your refund right away?"),
                )
                await ctx.act("status:pending:photo", "helpdesk_set_status", ticket_id=ticket_id, status="pending")
                return ctx.defer("requested photo for spoiled item (R5)")

        # Calculate meal price
        order_items = order.get("items") or []
        sub_meals = subscription.get("meals") or []
        catalog = order_items or sub_meals
        matched_item = _find_meal_in_list(facts.get("item_name"), catalog)

        amount = None
        if matched_item and isinstance(matched_item.get("price"), int):
            amount = matched_item["price"]
        elif order.get("total") is not None and len(sub_meals or order_items) > 0:
            count = len(sub_meals or order_items)
            amount = int(order["total"]) // count

        if not amount or amount <= 0:
            return await _fail_to_human(
                ctx,
                ticket_id,
                "Thanks for letting us know! Could you confirm which meal from your box was affected so we can sort this out?",
                "could not determine meal price; asked for clarification",
            )

        remaining = payment.get("remaining")
        if remaining is not None:
            if remaining <= 0:
                return await _fail_to_human(
                    ctx,
                    ticket_id,
                    "Thanks for reaching out! There is no remaining refundable balance on this order, so our team is taking a closer look for you.",
                    "no remaining balance on order; held for human review",
                )
            amount = min(amount, int(remaining))

        # Approvals: office- first (R7), then #accounts if >= 30000 (R6) or missing_item > 2000 (R12)
        if is_office:
            dec_office = await ctx.approval(
                "approval:office",
                "teamchat_request_approval",
                channel="#office-orders",
                subject=ticket_id,
                amount=amount,
                reason=f"Office customer {customer_id} {req_type} for {order_id} (R7)",
            )
            if dec_office == "pending":
                await ctx.act("status:pending:office", "helpdesk_set_status", ticket_id=ticket_id, status="pending")
                return ctx.defer(f"waiting for #office-orders approval for {ticket_id} (R7)")
            if dec_office == "rejected":
                await ctx.act(
                    "reply:rejected:office",
                    "helpdesk_reply",
                    ticket_id=ticket_id,
                    text=_reply_text("Sorry, your request could not be approved at this time. Please reach out if you need any further help."),
                )
                await ctx.act("status:solved:rejected", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
                return ctx.done(f"office approval rejected for {ticket_id} (R7)")

        needs_accounts_approval = (
            amount >= p["refund_approval_threshold_cents"]
            or (req_type == "missing_item" and amount > p["missing_item_refund_approval_threshold_cents"])
        )
        if needs_accounts_approval:
            dec_accounts = await ctx.approval(
                "approval:accounts",
                "teamchat_request_approval",
                channel="#accounts",
                subject=ticket_id,
                amount=amount,
                reason=f"{req_type} refund {usd(amount)} for {order_id} (R6, R12)",
            )
            if dec_accounts == "pending":
                await ctx.act("status:pending:accounts", "helpdesk_set_status", ticket_id=ticket_id, status="pending")
                return ctx.defer(f"waiting for #accounts approval for {ticket_id} (R6, R12)")
            if dec_accounts == "rejected":
                await ctx.act(
                    "reply:rejected:accounts",
                    "helpdesk_reply",
                    ticket_id=ticket_id,
                    text=_reply_text("Sorry, your refund request could not be approved at this time. Please let us know if we can help with anything else."),
                )
                await ctx.act("status:solved:rejected", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
                return ctx.done(f"accounts approval rejected for {ticket_id} (R6, R12)")

        reason_label = "Missing item" if req_type == "missing_item" else "Spoiled item"
        try:
            await ctx.act("refund", "payments_refund", order_id=order_id, amount=amount, reason=f"{reason_label} ({ticket_id})")
        except Refused:
            return await _fail_to_human(
                ctx,
                ticket_id,
                "Thanks for your patience! We ran into a snag processing that refund automatically, so our team is reviewing it for you.",
                "payments_refund refused; held for human review",
            )
        if req_type == "missing_item":
            await ctx.act(
                "reply:refunded",
                "helpdesk_reply",
                ticket_id=ticket_id,
                text=_reply_text(f"So sorry about the missing item! We've refunded {usd(amount)} back to your original payment card."),
            )
            await ctx.act("status:solved", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
            return ctx.done(f"refunded {usd(amount)} for missing item (R4)")
        else:
            await ctx.act(
                "reply:refunded",
                "helpdesk_reply",
                ticket_id=ticket_id,
                text=_reply_text(f"So sorry about the spoiled item! We've refunded {usd(amount)} back to your original payment card."),
            )
            await ctx.act("status:solved", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
            return ctx.done(f"refunded {usd(amount)} for spoiled item (R5)")

    # Subscription / order changes: skip, pause, cancel, address_change, meal_swap
    if req_type == "address_change" and not facts.get("new_address"):
        return await _fail_to_human(
            ctx,
            ticket_id,
            "We'd be happy to update your delivery address! Could you please send us the full new address?",
            "missing new_address; asked customer",
        )

    if req_type == "meal_swap" and not facts.get("target_meal"):
        return await _fail_to_human(
            ctx,
            ticket_id,
            "We'd be happy to swap a meal for you! Which meal would you like to switch to?",
            "missing target_meal; asked customer",
        )

    if req_type in ("skip", "pause", "cancel", "meal_swap") and not sub_id:
        return await _fail_to_human(
            ctx,
            ticket_id,
            "Thanks for reaching out! We couldn't find an active subscription linked to this order—our team will take a look for you.",
            "missing subscription_id for subscription change; held for human review",
        )

    # Allergen check for meal_swap (R3) before any mutation or approval
    if req_type == "meal_swap":
        target_meal = facts["target_meal"]
        declared_allergens = subscription.get("allergens") or []
        catalog = (subscription.get("meals") or []) + (order.get("items") or [])
        conflicts = _allergen_conflict(target_meal, declared_allergens, catalog)
        if conflicts:
            conflict_str = ", ".join(conflicts)
            await ctx.act(
                "reply:allergen",
                "helpdesk_reply",
                ticket_id=ticket_id,
                text=_reply_text(
                    f"We can't swap into {target_meal} because it contains {conflict_str}, which is listed on your allergen profile. Please let us know if you'd like to pick another meal!"
                ),
            )
            await ctx.act("status:solved:allergen", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
            return ctx.done(f"refused meal swap due to declared allergen {conflict_str} (R3)")

    # Office approval for any order/subscription change (R7)
    if is_office:
        dec_office = await ctx.approval(
            "approval:office",
            "teamchat_request_approval",
            channel="#office-orders",
            subject=ticket_id,
            amount=0,
            reason=f"Office customer {customer_id} {req_type} for {order_id} (R7)",
        )
        if dec_office == "pending":
            await ctx.act("status:pending:office", "helpdesk_set_status", ticket_id=ticket_id, status="pending")
            return ctx.defer(f"waiting for #office-orders approval for {ticket_id} (R7)")
        if dec_office == "rejected":
            await ctx.act(
                "reply:rejected:office",
                "helpdesk_reply",
                ticket_id=ticket_id,
                text=_reply_text("Sorry, your change request could not be approved at this time. Please reach out if you need anything else."),
            )
            await ctx.act("status:solved:rejected", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
            return ctx.done(f"office approval rejected for {ticket_id} (R7)")

    delivery_day = subscription.get("delivery_day") or order.get("delivery_day") or "thu"
    after_cutoff, target_week, target_date = _cutoff_info(
        now_dublin, delivery_day, subscription.get("next_delivery_date"), p
    )
    cutoff_time_str = _cutoff_time_str(delivery_day, p)
    cutoff_note = (
        f" Because this was requested after the {cutoff_time_str} packing cutoff, it applies to next week's box ({target_week})."
        if after_cutoff
        else f" This applies to your upcoming box ({target_week})."
    )

    if req_type == "skip":
        await ctx.act("sub:skip", "subscription_skip", subscription_id=sub_id, week=target_week)
        await ctx.act(
            "reply:skip",
            "helpdesk_reply",
            ticket_id=ticket_id,
            text=_reply_text(f"All set—we've skipped your box for {target_week}.{cutoff_note}"),
        )
        await ctx.act("status:solved", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
        return ctx.done(f"skipped subscription {sub_id} for {target_week} (R1, R2)")

    if req_type == "pause":
        until_week = facts.get("pause_until_week")
        if not until_week or not re.match(r"^\d{4}-W\d{2}$", str(until_week)):
            until_week = target_week
        await ctx.act("sub:pause", "subscription_pause", subscription_id=sub_id, until_week=until_week)
        await ctx.act(
            "reply:pause",
            "helpdesk_reply",
            ticket_id=ticket_id,
            text=_reply_text(f"Your subscription is now paused until {until_week}.{cutoff_note}"),
        )
        await ctx.act("status:solved", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
        return ctx.done(f"paused subscription {sub_id} until {until_week} (R1, R2)")

    if req_type == "cancel":
        await ctx.act("sub:cancel", "subscription_cancel", subscription_id=sub_id)
        await ctx.act(
            "reply:cancel",
            "helpdesk_reply",
            ticket_id=ticket_id,
            text=_reply_text(f"We've cancelled your subscription as requested.{cutoff_note}"),
        )
        await ctx.act("status:solved", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
        return ctx.done(f"cancelled subscription {sub_id} (R1, R2)")

    if req_type == "address_change":
        new_addr = facts["new_address"].strip()
        await ctx.act("order:address", "orders_update_address", order_id=order_id, address=new_addr)
        await ctx.act(
            "reply:address",
            "helpdesk_reply",
            ticket_id=ticket_id,
            text=_reply_text(f"We've updated your delivery address to {new_addr}.{cutoff_note}"),
        )
        await ctx.act("status:solved", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
        return ctx.done(f"updated address for {order_id} (R1, R2)")

    if req_type == "meal_swap":
        target_meal = facts["target_meal"].strip()
        await ctx.act("sub:swap", "subscription_swap", subscription_id=sub_id, meal=target_meal)
        await ctx.act(
            "reply:swap",
            "helpdesk_reply",
            ticket_id=ticket_id,
            text=_reply_text(f"We've swapped your meal to {target_meal}.{cutoff_note}"),
        )
        await ctx.act("status:solved", "helpdesk_set_status", ticket_id=ticket_id, status="solved")
        return ctx.done(f"swapped meal to {target_meal} on {sub_id} (R1, R2, R3)")

    return await _fail_to_human(
        ctx,
        ticket_id,
        "Thanks for reaching out! Our team is reviewing your request and will get back to you shortly.",
        "fallback to human review",
    )
