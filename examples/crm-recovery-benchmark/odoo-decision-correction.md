# Correct a customer decision in Odoo 19

The lab creates an opportunity and uses Odoo's native New Quotation action
to create a related draft. Each Belay creation action records its actual
Odoo IDs and authenticated account in a receipt in the same transaction.
The quotation receipt references the original decision receipt. A correction
compares these receipts with `sale.order.opportunity_id` as it exists now.
A linked order without a receipt requires review even if its origin field
matches. A recorded quotation that has been detached also blocks the plan.

The preview shows the current and proposed customer, addresses, pricelist,
fiscal position, taxes, and totals. Odoo calculates the proposed figures using
its regular pricing and tax logic inside a rolled-back savepoint. The
correction preserves the current line discounts and the quotation note.
A sent, confirmed, cancelled or locked quotation blocks the whole proposal.
A manually priced line also requires review.

The test uses a 100.00 unit price and 21% tax for ALFA, and a 120.00 unit
price and 10% mapped tax for BETA. With the existing 12% discount, the total
changes from 106.48 to 116.16. These are synthetic inputs.

## Run the Odoo tests

Use an isolated PostgreSQL-backed Odoo 19 Community database named
`belay_crm_benchmark`. Do not use a copy of business data. This addon
depends on `sale_crm` and is in the existing lab addons directory.

```sh
odoo-bin -d belay_crm_benchmark \
  --addons-path="/path/to/odoo/addons,$PWD/examples/crm-recovery-benchmark/odoo-addons" \
  -i belay_decision_correction --test-tags=/belay_decision_correction \
  --stop-after-init --http-interface=127.0.0.1 --http-port=18071
```

Use `-u belay_decision_correction` instead of `-i` on an existing lab.

## Review a correction in Odoo

1. As the account that created the synthetic opportunity and quotation, open
   the opportunity and select **Decisions**. The tab shows the recorded
   customer, account, and quotation. Existing historical receipts stay
   unchanged after a correction.
2. Select **Correct customer**, choose the replacement customer from the same
   fixture, and select **Calculate preview**. Compare the pricelist, fiscal
   position, taxes, and totals. The preview leaves the business records
   unchanged. A blocked quotation is listed with its reason.
3. Select **Request review**. A different account in the same company with
   the **Belay Correction Reviewer** group opens **Correction reviews** and
   approves or rejects the recorded preview.
4. As the requester, reopen the correction from **Decisions** and select
   **Apply correction**. The correction stays in the opportunity's history
   with the requester, reviewer, and time of application.

Approval and application check that the preview still matches current business
data. If a change invalidates it, open a fresh preview and submit that plan for
review. Resubmitting the same active preview opens its existing request.

The browser regression uses two Odoo logins. To run it in a test environment,
install Chromium and the Python `websocket-client` package used by Odoo's
`HttpCase`, then use
`--test-tags=/belay_decision_correction:TestDecisionCorrectionAPI.test_decisions_tab_in_the_browser_with_two_accounts`.

## JSON-2 integration

The tests cover the following workflow with separately authenticated JSON-2
accounts.

| Account | API action |
| --- | --- |
| Salesperson or integration acting as that account | `crm.lead.belay_open_customer_decision` creates the opportunity and its receipt. |
| Same requester | `crm.lead.belay_create_decision_quotation` creates the related quote and its receipt. |
| Same requester | `crm.lead.belay_preview_customer_correction` calculates the proposal. `crm.lead.belay_request_customer_correction` stores the matching preview and returns its request ID. |
| Another user in the same company with the **Belay Correction Reviewer** group | Read the saved plan on `belay.crm.correction.request`, then call `belay_review` with that digest and an approval or rejection. |
| Same requester | `belay.crm.correction.request.belay_execute` validates the approved plan against current Odoo data, writes the correction and verifies the result. A repeated request returns the recorded result. |

Odoo access rules scope the records by company. Ordinary ORM calls cannot
create or edit receipts or set approval state. A requester with the reviewer
group still cannot review their own request. The workflow retains receipts
and review records on the disposable database. Approval establishes that a
different authorized account accepted a specific preview. It does not
establish that a person controls that account or protect against an Odoo
server or database administrator.

The addon records only actions issued through its creation endpoints. It
does not reconstruct provenance for earlier actions and covers the isolated
CRM and draft quotation fixture. Production side effects and deployment
remain outside this lab.
