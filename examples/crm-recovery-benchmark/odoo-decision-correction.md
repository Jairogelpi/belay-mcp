# Correct a customer decision in Odoo 19

The lab creates an opportunity and uses Odoo's native New Quotation action to
create a related draft. The correction discovers quotations through
`sale.order.opportunity_id`. It checks the origin set by the native action.
A linked order with a different origin requires review. An independent
quotation for the same customer is outside the correction.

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

The tests include separate JSON-2 requests to preview, apply and read back
the quotation through the salesperson's ordinary Odoo permissions.
Reapplying requires a current plan. The digest
identifies that plan. It does not authenticate a separate human approver.
The demonstration uses native links and the quotation's origin field. That
field is not a trusted causal ledger. The addon is scoped to the lab and
contains no support for external messages, accounting corrections or Odoo
installations with custom side effects.
