# Correct an executed decision

An agent selected ALFA as the customer for an opportunity. It created a draft
quote and scheduled a follow-up from that choice. A salesperson subsequently
added a note and changed the discount. Another opportunity for ALFA came from
an independent decision. The quote was also emailed to ALFA.

Run the prototype from the repository root with Python 3.12 or later.

```sh
python examples/decision_correction.py --customer BETA
python examples/decision_correction.py --customer BETA --apply
python examples/decision_correction.py --customer GAMMA
```

The preview identifies the affected fields by following recorded dependencies.
Applying the preview changes the customer on the opportunity, draft quote and
follow-up in one transaction. It preserves the note, discount and independent
opportunity. The sent message appears as an irreversible effect. The JSON
contains the observed fields after the transaction commits.

BETA permits a discount of up to 15%. GAMMA permits up to 10%, so the 12%
discount entered by the salesperson blocks the GAMMA plan. The preview shows
the reason. Applying a blocked plan exits with status 2.

A plan digest binds confirmation to its proposed writes and observed field
revisions. The application opens a write transaction and regenerates the plan
before writing. A changed customer field or a newly violated discount rule
invalidates the plan. All writes are checked before commit. A change to an
unrelated field can still be kept.

This example uses a fresh in-memory SQLite fixture for each run. Its dependency
edges and field revisions are supplied by the fixture. The command-line flag
is confirmation for the demo. This does not implement Odoo adapters, operational
approver authentication, durable history or production policy enforcement.
Belay's [evidence and rewind specification](../docs/spec.md#9-event-ledger)
describes the existing runtime behavior.
