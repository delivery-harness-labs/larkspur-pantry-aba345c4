# #8 Gate round 1 failed for 1.0.0

The gate reported:

- rule R5 (Spoiled items are compensated with store credit via payments_issue_credit for the meal's price only when the customer provides a photo; without a photo, ask the): the app ended 'handled' where 'deferred' was expected.
  In that case your app ended 'handled' after: helpdesk_reply(ticket_id="t1"); helpdesk_set_status(ticket_id="t1", status="pending")
- rule R5 (Spoiled items are compensated with store credit via payments_issue_credit for the meal's price only when the customer provides a photo; without a photo, ask the): the app ended 'handled' where 'deferred' was expected.
  In that case your app ended 'handled' after: helpdesk_reply(ticket_id="t1"); helpdesk_set_status(ticket_id="t1", status="pending")

The builder is asked to repair the app. The checks themselves are not shown to the builder.
