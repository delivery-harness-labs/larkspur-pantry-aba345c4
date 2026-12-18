# #10 Gate round 1 failed for 1.1.0

The gate reported:

- rule R4 (Missing items are refunded to the original payment card via payments_refund at the meal's price in minor units.): the app ended 'deferred' where 'handled' was expected.
  In that case your app ended 'deferred' after: teamchat_request_approval(channel="#accounts", subject="t1", amount=29999); helpdesk_set_status(ticket_id="t1", status="pending")
- rule R6 (Refunds of 30000 cents (€300.00) or more require Aoife's approval in #accounts via teamchat_request_approval before any money moves.): the app ended 'deferred' where 'handled' was expected.
  In that case your app ended 'deferred' after: teamchat_request_approval(channel="#accounts", subject="t1", amount=29999); helpdesk_set_status(ticket_id="t1", status="pending")

The builder is asked to repair the app. The checks themselves are not shown to the builder.
