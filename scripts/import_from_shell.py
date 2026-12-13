# Copyright (c) 2026
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html)
"""
Run with:

    odoo-bin shell -d DATABASE -c CONFIG.conf < scripts/import_from_shell.py

`env` is provided by the Odoo shell. Edit the options below before running.
"""

import time

from odoo.addons.unicenta_opos_migration.models.unicenta_migrator import (
    UnicentaMigrator,
)

options = {
    "source_path": r"C:\Users\HP\Desktop\unicentaopos.sql",
    "company_id": env.company.id,
    "dry_run": False,
    "batch_size": 1000,
    "max_orders": 0,          # 0 = import everything
    # "date_from": "2026-11-01",
    # "date_to": "2026-11-30",
    "set_company_currency": False,
    "post_orders": False,
    # Optional wizard-equivalent selections (ids / mapping dict):
    # "pos_config_id": env["pos.config"].search([], limit=1).id,
    # "session_user_id": env.uid,
    # "default_payment_method_id": env["pos.payment.method"].search([], limit=1).id,
    # "mapping": {
    #     "category": {"000": <product.category id>},
    #     "product": {"<sql product id>": <product.product id>},
    #     "partner": {"customers:<id>": <res.partner id>},
    #     "employee": {"2": <res.users id>},
    #     "tax": {"<tax id>": <account.tax id>},
    #     "payment": {"cash": <pos.payment.method id>},
    # },
    "import_currency": True,
    "import_categories": True,
    "import_taxes": True,
    "import_products": True,
    "import_partners": True,
    "import_people": True,
    "import_locations": True,
    "import_sessions": True,
    "import_orders": True,
    "import_stock": False,
}

log = env["unicenta.migration.log"].sudo().create(
    {
        "name": "uniCenta shell import - %s" % time.strftime("%Y-%m-%d %H:%M:%S"),
        "company_id": options["company_id"],
        "user_id": env.uid,
        "source_path": options["source_path"],
        "dry_run": options["dry_run"],
    }
)

migrator = UnicentaMigrator(env, options, log)
print(migrator.run())
env.cr.commit()
print("Committed. Log id:", log.id)
