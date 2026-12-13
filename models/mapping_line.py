# Copyright (c) 2026
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html)
"""Transient rows used by the preview/mapping step of the import wizard."""

from odoo import api, fields, models

ENTITY_TARGET = {
    "category": ("product.category", "category_id"),
    "product": ("product.product", "product_id"),
    "partner": ("res.partner", "partner_id"),
    "employee": ("res.users", "user_id"),
    "tax": ("account.tax", "tax_id"),
    "payment": ("pos.payment.method", "payment_method_id"),
}


class UnicentaMappingLine(models.TransientModel):
    _name = "unicenta.mapping.line"
    _description = "uniCenta source record / Odoo record mapping"
    _order = "sequence, id"

    # One inverse field per tab: keeps each list scoped without relying on a
    # one2many domain (which is client-side only in Odoo).
    map_categories_id = fields.Many2one("unicenta.migration.wizard")
    map_products_id = fields.Many2one("unicenta.migration.wizard")
    map_partners_id = fields.Many2one("unicenta.migration.wizard")
    map_employees_id = fields.Many2one("unicenta.migration.wizard")
    map_taxes_id = fields.Many2one("unicenta.migration.wizard")
    map_payments_id = fields.Many2one("unicenta.migration.wizard")
    cat_categories_id = fields.Many2one("unicenta.migration.wizard")
    cat_products_id = fields.Many2one("unicenta.migration.wizard")
    cat_partners_id = fields.Many2one("unicenta.migration.wizard")
    cat_employees_id = fields.Many2one("unicenta.migration.wizard")
    cat_taxes_id = fields.Many2one("unicenta.migration.wizard")
    cat_payments_id = fields.Many2one("unicenta.migration.wizard")

    entity = fields.Selection(
        [
            ("category", "Category"),
            ("product", "Product"),
            ("partner", "Customer / Supplier"),
            ("employee", "Employee"),
            ("tax", "Tax"),
            ("payment", "Payment Method"),
        ],
        required=True,
    )
    is_catalog = fields.Boolean(string="Odoo catalog row", default=False)
    sequence = fields.Integer(default=10)

    # Source (SQL) information
    source_id = fields.Char(string="SQL ID")
    source_name = fields.Char(string="SQL name")
    source_ref = fields.Char(string="SQL code / key")
    source_info = fields.Char(string="SQL details")
    source_count = fields.Integer(string="Qty")

    # Existing Odoo catalog information (used by the right-hand table)
    odoo_name = fields.Char(string="Odoo name")
    odoo_ref = fields.Char(string="Odoo reference")
    catalog_res_id = fields.Integer(string="Odoo ID")

    # Chosen Odoo record (left-hand mapping table)
    category_id = fields.Many2one("product.category", string="Odoo category")
    product_id = fields.Many2one("product.product", string="Odoo product")
    partner_id = fields.Many2one("res.partner", string="Odoo contact")
    user_id = fields.Many2one("res.users", string="Odoo user")
    tax_id = fields.Many2one("account.tax", string="Odoo tax")
    payment_method_id = fields.Many2one(
        "pos.payment.method", string="Odoo payment method"
    )

    target_model = fields.Char(
        string="Target model", compute="_compute_target", store=True
    )
    target_id = fields.Integer(
        string="Target ID", compute="_compute_target", store=True
    )

    @api.depends(
        "category_id", "product_id", "partner_id", "user_id", "tax_id",
        "payment_method_id", "entity",
    )
    def _compute_target(self):
        for line in self:
            model, field = ENTITY_TARGET.get(line.entity, (False, False))
            line.target_model = model
            line.target_id = line[field].id if field and line[field] else 0

