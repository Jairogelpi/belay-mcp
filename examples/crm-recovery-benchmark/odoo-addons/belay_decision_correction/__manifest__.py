{  # noqa: B018 - Odoo reads the manifest as a dictionary literal.
    "name": "Belay Decision Correction Lab",
    "summary": "Test CRM decision correction against native Odoo quotations",
    "version": "19.0.2.0.0",
    "depends": ["rpc", "sale_crm"],
    "data": ["security/groups.xml", "security/ir.model.access.csv", "security/rules.xml"],
    "license": "LGPL-3",
    "installable": True,
}
