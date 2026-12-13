# Copyright (c) 2026
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html)

from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    unicenta_sql_path = fields.Char(
        string="uniCenta oPOS SQL dump path",
        config_parameter="unicenta_opos_migration.sql_path",
        help="Default path used by the uniCenta import wizard.",
    )
