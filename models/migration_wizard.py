# Copyright (c) 2026
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html)

import base64
import json
import os
import tempfile
from collections import defaultdict

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .mapping_line import ENTITY_TARGET
from .unicenta_migrator import UnicentaMigrator
from .unicenta_parser import UnicentaDumpParser

DEFAULT_PATH_PARAM = "unicenta_opos_migration.sql_path"

MAP_INVERSE = {
    "category": "map_categories_id",
    "product": "map_products_id",
    "partner": "map_partners_id",
    "employee": "map_employees_id",
    "tax": "map_taxes_id",
    "payment": "map_payments_id",
}
CAT_INVERSE = {
    "category": "cat_categories_id",
    "product": "cat_products_id",
    "partner": "cat_partners_id",
    "employee": "cat_employees_id",
    "tax": "cat_taxes_id",
    "payment": "cat_payments_id",
}


def _partner_key(table, source_id):
    """Customers and suppliers can share ids; qualify them by table."""
    return "%s:%s" % (table, source_id)


class UnicentaMigrationWizard(models.TransientModel):
    _name = "unicenta.migration.wizard"
    _description = "Import data from a uniCenta oPOS SQL dump"

    # ------------------------------------------------------------- source
    sql_file = fields.Binary(
        string="Upload SQL dump",
        help="Upload the .sql file exported from uniCenta oPOS.",
    )
    sql_filename = fields.Char(string="Uploaded file name")
    source_path = fields.Char(
        string="SQL dump path",
        help="Path on the Odoo server. Filled automatically after an upload.",
    )

    # ------------------------------------------------------------- steps
    step = fields.Selection(
        [
            ("upload", "1. Source"),
            ("preview", "2. Preview & Mapping"),
            ("done", "3. Imported"),
        ],
        default="upload",
        readonly=True,
    )
    preview_summary = fields.Text(string="Preview", readonly=True)
    preview_tickets = fields.Integer(string="Tickets", readonly=True)
    preview_lines = fields.Integer(string="Ticket lines", readonly=True)
    preview_payments = fields.Integer(string="Payments", readonly=True)
    preview_sessions = fields.Integer(string="Sessions", readonly=True)
    preview_products = fields.Integer(string="Products", readonly=True)
    result_summary = fields.Text(string="Result", readonly=True)
    log_id = fields.Many2one("unicenta.migration.log", string="Last run", readonly=True)

    # ------------------------------------------------------------- options
    company_id = fields.Many2one(
        "res.company", string="Company", required=True,
        default=lambda self: self.env.company.id,
    )
    dry_run = fields.Boolean(string="Dry run")
    pos_config_id = fields.Many2one(
        "pos.config",
        string="Import into POS",
        help="All imported sessions/orders/payments belong to this Point of Sale.",
    )
    session_user_id = fields.Many2one(
        "res.users",
        string="Opened By / Cashier",
        help="User set on imported cash sessions (and used as order fallback).",
    )
    default_payment_method_id = fields.Many2one(
        "pos.payment.method",
        string="Default payment method",
        help="Fallback for SQL payment types without an explicit mapping below.",
    )

    import_currency = fields.Boolean(string="Currency (MAD)", default=True)
    import_categories = fields.Boolean(string="Categories", default=True)
    import_taxes = fields.Boolean(string="Taxes", default=True)
    import_products = fields.Boolean(string="Products", default=True)
    import_partners = fields.Boolean(string="Customers & Suppliers", default=True)
    import_people = fields.Boolean(string="Employees (users)", default=True)
    import_locations = fields.Boolean(string="Locations", default=True)
    import_sessions = fields.Boolean(string="Cash sessions", default=True)
    import_orders = fields.Boolean(string="Orders / Sales / Payments", default=True)
    import_stock = fields.Boolean(string="Stock levels (optional)", default=False)
    set_company_currency = fields.Boolean(string="Set company currency to MAD")
    post_orders = fields.Boolean(string="Post orders (state = Done)")

    batch_size = fields.Integer(string="Batch size", default=500)
    max_orders = fields.Integer(string="Max orders", default=0)
    date_from = fields.Date(string="Orders from")
    date_to = fields.Date(string="Orders to")

    # ------------------------------------------------------------- mapping
    map_category_ids = fields.One2many(
        "unicenta.mapping.line", "map_categories_id", string="SQL categories"
    )
    cat_category_ids = fields.One2many(
        "unicenta.mapping.line", "cat_categories_id", string="Odoo categories"
    )
    map_product_ids = fields.One2many(
        "unicenta.mapping.line", "map_products_id", string="SQL products"
    )
    cat_product_ids = fields.One2many(
        "unicenta.mapping.line", "cat_products_id", string="Odoo products"
    )
    map_partner_ids = fields.One2many(
        "unicenta.mapping.line", "map_partners_id", string="SQL contacts"
    )
    cat_partner_ids = fields.One2many(
        "unicenta.mapping.line", "cat_partners_id", string="Odoo contacts"
    )
    map_employee_ids = fields.One2many(
        "unicenta.mapping.line", "map_employees_id", string="SQL employees"
    )
    cat_employee_ids = fields.One2many(
        "unicenta.mapping.line", "cat_employees_id", string="Odoo users"
    )
    map_tax_ids = fields.One2many(
        "unicenta.mapping.line", "map_taxes_id", string="SQL taxes"
    )
    cat_tax_ids = fields.One2many(
        "unicenta.mapping.line", "cat_taxes_id", string="Odoo taxes"
    )
    map_payment_ids = fields.One2many(
        "unicenta.mapping.line", "map_payments_id", string="SQL payment types"
    )
    cat_payment_ids = fields.One2many(
        "unicenta.mapping.line", "cat_payments_id", string="Odoo payment methods"
    )

    @api.model
    def default_get(self, fields_list):
        result = super().default_get(fields_list)
        param = self.env["ir.config_parameter"].sudo().get_str(
            DEFAULT_PATH_PARAM, default=""
        )
        if param and "source_path" in fields_list:
            result.setdefault("source_path", param)
        if "session_user_id" in fields_list:
            result.setdefault("session_user_id", self.env.uid)
        if "pos_config_id" in fields_list:
            config = self.env["pos.config"].search([], limit=1)
            if config:
                result.setdefault("pos_config_id", config.id)
        return result

    # ------------------------------------------------------------- helpers
    def _clear_mapping_lines(self):
        self.ensure_one()
        fields = [
            (field, "=", self.id)
            for field in list(MAP_INVERSE.values()) + list(CAT_INVERSE.values())
        ]
        self.env["unicenta.mapping.line"].sudo().search(
            ["|"] * (len(fields) - 1) + fields
        ).unlink()

    def _suggest(self, entity, name, ref):
        model, _field = ENTITY_TARGET[entity]
        records = self.env[model].sudo()
        if entity == "product" and ref:
            found = records.search([("default_code", "=", ref)], limit=1)
            if found:
                return found.id
        if entity == "payment":
            found = records.search([("name", "ilike", name)], limit=1)
            return found.id if found else 0
        if name:
            found = records.search([("name", "ilike", name)], limit=1)
            return found.id if found else 0
        return 0

    def _add_mapping_rows(self, entity, rows, suggest=True):
        """Add source rows (with an auto-suggested target) to the wizard."""
        inverse = MAP_INVERSE[entity]
        vals_list = []
        for sequence, (source_id, name, ref, info) in enumerate(rows, start=10):
            target = self._suggest(entity, name, ref) if suggest else 0
            vals_list.append(
                {
                    inverse: self.id,
                    "entity": entity,
                    "is_catalog": False,
                    "sequence": sequence,
                    "source_id": str(source_id),
                    "source_name": name,
                    "source_ref": ref,
                    "source_info": info,
                    ENTITY_TARGET[entity][1]: target or False,
                }
            )
        self.env["unicenta.mapping.line"].sudo().create(vals_list)

    def _add_catalog_rows(self, entity):
        inverse = CAT_INVERSE[entity]
        model, _field = ENTITY_TARGET[entity]
        records = self.env[model].sudo().search([], limit=200)
        vals_list = []
        for sequence, record in enumerate(records, start=10):
            ref = record.default_code if entity == "product" else (
                record.login if entity == "employee" else getattr(record, "name", "")
            )
            vals_list.append(
                {
                    inverse: self.id,
                    "entity": entity,
                    "is_catalog": True,
                    "sequence": sequence,
                    "source_id": str(record.id),
                    "odoo_name": record.display_name,
                    "odoo_ref": ref or "",
                    "catalog_res_id": record.id,
                }
            )
        self.env["unicenta.mapping.line"].sudo().create(vals_list)

    def _save_uploaded_file(self):
        self.ensure_one()
        if not self.sql_file:
            return
        data = self.sql_file
        # Odoo 20 Binary fields may expose bytes directly or a base64 string.
        content = base64.b64decode(data) if isinstance(data, str) else bytes(data)
        folder = os.path.join(tempfile.gettempdir(), "unicenta_opos_import")
        os.makedirs(folder, exist_ok=True)
        name = self.sql_filename or "unicentaopos.sql"
        path = os.path.join(folder, os.path.basename(name))
        with open(path, "wb") as handle:
            handle.write(content)
        self.source_path = path

    def _check_path(self):
        self.ensure_one()
        path = (self.source_path or "").strip().strip('"')
        if not path:
            raise UserError(_("Upload a SQL dump or provide its path on the server."))
        if not os.path.isfile(path):
            raise UserError(_("The file does not exist or is not accessible:\n%s") % path)
        return path

    def _reload(self):
        return {
            "type": "ir.actions.act_window",
            "name": _("Import uniCenta oPOS data"),
            "res_model": self._name,
            "view_mode": "form",
            "res_id": self.id,
            "target": "new",
            "context": dict(self.env.context),
        }

    # ------------------------------------------------------------- actions
    def action_preview(self):
        """Parse the dump, show counts and fill the mapping tables."""
        self.ensure_one()
        if self.batch_size < 1:
            raise UserError(_("Batch size must be at least 1."))
        self._save_uploaded_file()
        path = self._check_path()
        parser = UnicentaDumpParser(path)
        tables = [
            "categories", "products", "customers", "suppliers", "people",
            "taxes", "payments", "closedcash", "tickets", "ticketlines",
        ]
        counts = defaultdict(int)
        category_rows, product_rows, partner_rows = [], [], []
        employee_rows, tax_rows, payment_rows = [], [], []
        payment_types = {}
        for table, row in parser.iter_rows(tables):
            counts[table] += 1
            if table == "categories":
                category_rows.append((row["id"], row.get("name"), "", ""))
            elif table == "products":
                product_rows.append(
                    (row["id"], row.get("name"), row.get("code"), row.get("reference"))
                )
            elif table in ("customers", "suppliers"):
                partner_rows.append(
                    (
                        _partner_key(table, row["id"]),
                        row.get("name"),
                        row.get("searchkey"),
                        "Customer" if table == "customers" else "Supplier",
                    )
                )
            elif table == "people":
                employee_rows.append((row["id"], row.get("name"), "", row.get("role")))
            elif table == "taxes":
                tax_rows.append(
                    (row["id"], row.get("name"), "%s%%" % row.get("rate"), "")
                )
            elif table == "payments":
                ptype = str(row.get("payment") or "").strip().lower()
                if ptype:
                    payment_types[ptype] = payment_types.get(ptype, 0) + 1
        payment_rows = [(key, key, "", "%d payments" % qty)
                        for key, qty in sorted(payment_types.items())]

        self._clear_mapping_lines()
        if self.import_categories:
            self._add_mapping_rows("category", category_rows)
            self._add_catalog_rows("category")
        if self.import_products:
            self._add_mapping_rows("product", product_rows)
            self._add_catalog_rows("product")
        if self.import_partners:
            self._add_mapping_rows("partner", partner_rows)
            self._add_catalog_rows("partner")
        if self.import_people:
            self._add_mapping_rows("employee", employee_rows)
            self._add_catalog_rows("employee")
        if self.import_taxes:
            self._add_mapping_rows("tax", tax_rows)
            self._add_catalog_rows("tax")
        if self.import_orders:
            # When a default payment method is selected, do not pre-fill the
            # mapping so that it is actually used (unless the user maps a type).
            self._add_mapping_rows(
                "payment", payment_rows,
                suggest=not bool(self.default_payment_method_id),
            )
            self._add_catalog_rows("payment")

        summary = "\n".join(
            [
                "Preview of %s" % os.path.basename(path),
                "Tickets: %d | Ticket lines: %d | Payments: %d" % (
                    counts["tickets"], counts["ticketlines"], counts["payments"]
                ),
                "Sessions: %d | Products: %d | Categories: %d | Taxes: %d" % (
                    counts["closedcash"], counts["products"],
                    counts["categories"], counts["taxes"],
                ),
                "Customers: %d | Suppliers: %d | Employees: %d" % (
                    counts["customers"], counts["suppliers"], counts["people"],
                ),
                "Review the mapping tables below. Leave an Odoo record empty to "
                "create a new one, then click 'Confirm Import'.",
            ]
        )
        self.write(
            {
                "step": "preview",
                "preview_summary": summary,
                "preview_tickets": counts["tickets"],
                "preview_lines": counts["ticketlines"],
                "preview_payments": counts["payments"],
                "preview_sessions": counts["closedcash"],
                "preview_products": counts["products"],
            }
        )
        return self._reload()

    def action_back(self):
        self.ensure_one()
        self._clear_mapping_lines()
        self.write(
            {
                "step": "upload",
                "preview_summary": False,
                "result_summary": False,
            }
        )
        return self._reload()

    def _collect_mapping(self):
        self.ensure_one()
        mapping = defaultdict(dict)
        wizard_fields = [(field, "=", self.id) for field in MAP_INVERSE.values()]
        domain = ["|"] * (len(wizard_fields) - 1) + wizard_fields
        domain.append(("is_catalog", "=", False))
        for line in self.env["unicenta.mapping.line"].sudo().search(domain):
            if line.target_id:
                mapping[line.entity][line.source_id] = line.target_id
        return dict(mapping)

    def action_migrate(self):
        self.ensure_one()
        if self.step != "preview":
            raise UserError(_("Please run the preview step before importing."))
        path = self._check_path()
        if self.batch_size < 1:
            raise UserError(_("Batch size must be at least 1."))
        if self.max_orders < 0:
            raise UserError(_("Max orders cannot be negative."))
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise UserError(_("'Orders from' must be before 'Orders to'."))

        options = {
            "source_path": path,
            "company_id": self.company_id.id,
            "dry_run": self.dry_run,
            "batch_size": self.batch_size,
            "max_orders": self.max_orders,
            "date_from": fields.Date.to_string(self.date_from) if self.date_from else False,
            "date_to": fields.Date.to_string(self.date_to) if self.date_to else False,
            "set_company_currency": self.set_company_currency,
            "post_orders": self.post_orders,
            "import_currency": self.import_currency,
            "import_categories": self.import_categories,
            "import_taxes": self.import_taxes,
            "import_products": self.import_products,
            "import_partners": self.import_partners,
            "import_people": self.import_people,
            "import_locations": self.import_locations,
            "import_sessions": self.import_sessions,
            "import_orders": self.import_orders,
            "import_stock": self.import_stock,
            "pos_config_id": self.pos_config_id.id,
            "session_user_id": self.session_user_id.id,
            "default_payment_method_id": self.default_payment_method_id.id,
            "mapping": self._collect_mapping(),
        }
        log = self.env["unicenta.migration.log"].sudo().create(
            {
                "name": "uniCenta import - %s" % fields.Datetime.now(),
                "company_id": self.company_id.id,
                "user_id": self.env.uid,
                "source_path": path,
                "dry_run": self.dry_run,
                "options": json.dumps(options, indent=2, default=str),
            }
        )
        migrator = UnicentaMigrator(self.env, options, log)
        summary = migrator.run()
        self.write({"step": "done", "result_summary": summary, "log_id": log.id})
        return self._reload()

    def action_open_log(self):
        self.ensure_one()
        if not self.log_id:
            return {"type": "ir.actions.do_nothing"}
        return {
            "type": "ir.actions.act_window",
            "res_model": "unicenta.migration.log",
            "res_id": self.log_id.id,
            "view_mode": "form",
            "target": "new",
        }
