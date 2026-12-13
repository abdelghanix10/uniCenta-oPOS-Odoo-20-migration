{
    "name": "uniCenta oPOS Data Migration",
    "version": "20.0.2.1.0",
    "category": "Point of Sale/Migration",
    "summary": "Import products, partners, cash sessions, orders, sales and payments from a uniCenta oPOS MySQL dump",
    "description": """
Import historical data from a uniCenta oPOS 5.x MySQL dump into Odoo 20.

Migrated data:
  * Categories          -> product.category
  * Taxes               -> account.tax
  * Products            -> product.product / product.template
  * Customers/Suppliers -> res.partner
  * Employees           -> res.users
  * Locations           -> stock.location
  * Closed cash sessions-> pos.session
  * Tickets/Receipts    -> pos.order / pos.order.line / pos.payment
  * Stock (optional)    -> stock.quant

Features: streaming parser for large dumps, idempotent re-runs, batching,
date/range filters, dry-run mode and a per-run migration log.
    """,
    "author": "OpenCode",
    "license": "LGPL-3",
    "depends": ["point_of_sale", "stock", "account"],
    "data": [
        "security/ir.access.csv",
        "views/migration_wizard_views.xml",
        "views/menus.xml",
        "views/res_config_settings_views.xml",
    ],
    "installable": True,
    "application": False,
}
