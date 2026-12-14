# Copyright (c) 2026
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html)
"""Migration engine: uniCenta oPOS MySQL dump -> Odoo 20 models.

Mapping of source tables to Odoo models
---------------------------------------
    categories      -> product.category
    taxes           -> account.tax
    products        -> product.product (+ product.template)
    customers       -> res.partner (customer)
    suppliers       -> res.partner (supplier)
    people          -> res.users
    locations       -> stock.location
    closedcash      -> pos.session (one session per cashier shift)
    receipts/tickets/ticketlines/payments/taxlines
                    -> pos.order / pos.order.line / pos.payment
    stockcurrent    -> stock.quant (inventory adjustment, optional)

All writes are performed with ``sudo()`` and in configurable batches, and a
persistent ``unicenta.mapping`` table makes repeated runs idempotent.
"""

import logging
import re
import time
from collections import defaultdict

from odoo import Command, fields

from .unicenta_parser import UnicentaDumpParser

_logger = logging.getLogger(__name__)

BIT_TRUE = (1, True, "1", "\x01", b"\x01")


def _partner_key(table, source_id):
    """Customers and suppliers may share ids; qualify them by table."""
    return "%s:%s" % (table, source_id)


def _bit(value):
    """Return True for MySQL bit(1) / tinyint flag values."""
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() in ("1", "\x01", "true", "True") or value == "\x01"
    return value in (1, True)


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _slug(value):
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")[:30] or "user"


class UnicentaMigrator:
    """Stateful importer. One instance per migration run."""

    STEP_OPTIONS = {
        "currency": "import_currency",
        "categories": "import_categories",
        "taxes": "import_taxes",
        "products": "import_products",
        "partners": "import_partners",
        "people": "import_people",
        "locations": "import_locations",
        "payment_methods": "import_orders",
        "sessions": "import_sessions",
        "orders": "import_orders",
        "stock": "import_stock",
    }

    def __init__(self, env, options, log=None):
        self.env = env
        self.opts = options or {}
        self.log = log
        self.company = env["res.company"].browse(
            self.opts.get("company_id") or env.company.id
        ).exists() or env.company
        self.parser = UnicentaDumpParser(
            self.opts["source_path"],
        )
        self.dry = bool(self.opts.get("dry_run"))
        self.batch = max(1, int(self.opts.get("batch_size") or 500))
        self.currency = self.company.currency_id
        self._maps = {}
        self._pending = []
        self.created = 0
        self.updated = 0
        self.orders_created = 0
        self.skipped = 0
        self.messages = []
        self.skip_reasons = defaultdict(int)
        self.started = time.time()
        # User selections from the wizard
        self.mapping = self.opts.get("mapping") or {}
        self.pos_config_id = self.opts.get("pos_config_id") or False
        self.session_user_id = self.opts.get("session_user_id") or False
        self.default_payment_method_id = self.opts.get("default_payment_method_id") or False
        self._payment_info_cache = None
        self._zero_tax_id_cache = None

    # ------------------------------------------------------------------ utils
    def _note(self, message):
        self.messages.append(str(message))
        _logger.info("unicenta migration: %s", message)

    def _skip(self, reason):
        self.skipped += 1
        self.skip_reasons[reason] += 1

    def _enabled(self, step):
        option = self.STEP_OPTIONS.get(step)
        if not option:
            return True
        if step == "currency":
            return True
        if step == "sessions":
            # Sessions are a prerequisite of POS orders.
            return bool(self.opts.get("import_sessions") or self.opts.get("import_orders"))
        return bool(self.opts.get(option))

    def _sudo(self, model):
        return self.env[model].sudo().with_company(self.company)

    def _context(self):
        return dict(
            self.env.context,
            tracking_disable=True,
            mail_create_nolog=True,
            mail_notrack=True,
            no_reset_password=True,
        )

    def _map_load(self, source_table, target_model):
        key = (source_table, target_model)
        if key not in self._maps:
            recs = self._sudo("unicenta.mapping").search(
                [
                    ("source_table", "=", source_table),
                    ("target_model", "=", target_model),
                ]
            )
            self._maps[key] = {r.source_id: r.res_id for r in recs}
        return self._maps[key]

    def _map_get(self, source_table, source_id, target_model):
        return self._map_load(source_table, target_model).get(str(source_id))

    def _map_set(self, source_table, source_id, target_model, res_id):
        source_id = str(source_id)
        mapping = self._map_load(source_table, target_model)
        if source_id in mapping:
            # Never insert a duplicate: update the persisted row instead.
            if mapping[source_id] != res_id and not self.dry:
                rec = self._sudo("unicenta.mapping").search(
                    [
                        ("source_table", "=", source_table),
                        ("source_id", "=", source_id),
                        ("target_model", "=", target_model),
                    ],
                    limit=1,
                )
                if rec:
                    rec.res_id = res_id
            mapping[source_id] = res_id
            return res_id
        # In dry runs keep the map in memory only, so later steps still resolve
        # IDs, but do not persist anything.
        mapping[source_id] = res_id
        if self.dry:
            return res_id
        self._pending.append(
            {
                "source_table": source_table,
                "source_id": source_id,
                "target_model": target_model,
                "res_id": res_id,
            }
        )
        if len(self._pending) >= 1000:
            self._flush_maps()
        return res_id

    def _flush_maps(self):
        if not self._pending or self.dry:
            self._pending = []
            return
        self._sudo("unicenta.mapping").create(self._pending)
        self._pending = []

    def _resolve(self, source_table, source_id, model, vals):
        """Create a record unless this source row was already imported."""
        existing = self._map_get(source_table, source_id, model)
        if existing and self._sudo(model).browse(existing).exists():
            self._skip("already imported")
            return existing
        if self.dry:
            self.created += 1
            return self._map_set(source_table, source_id, model, 0)
        record = self._sudo(model).with_context(self._context()).create(vals)
        self._map_set(source_table, source_id, model, record.id)
        self.created += 1
        return record.id

    def _mapping_target(self, entity, source_id):
        """Return the Odoo id the user selected for a SQL record, if any."""
        return self.mapping.get(entity, {}).get(str(source_id))

    def _resolve_mapped(
        self, source_table, source_id, model, vals, entity=None, mapping_key=None
    ):
        """Use the user's mapping when present; otherwise normal import."""
        lookup = str(mapping_key if mapping_key is not None else source_id)
        target = self._mapping_target(entity or source_table, lookup)
        if target and self._sudo(model).browse(target).exists():
            self._map_set(source_table, source_id, model, target)
            self._skip("mapped to existing Odoo record")
            return target
        return self._resolve(source_table, source_id, model, vals)

    def _ensure_tax_group(self):
        group = self._sudo("account.tax.group").search(
            [("company_id", "=", self.company.id)], limit=1
        )
        if not group and not self.dry:
            group = self._sudo("account.tax.group").create(
                {"name": "uniCenta Taxes", "company_id": self.company.id, "sequence": 99}
            )
        return group

    def _zero_tax_id(self):
        """Return (and create if needed) an id of a 0% sale tax."""
        if self._zero_tax_id_cache:
            return self._zero_tax_id_cache
        tax = self._sudo("account.tax").search(
            [
                ("amount", "=", 0),
                ("amount_type", "=", "percent"),
                ("type_tax_use", "=", "sale"),
                ("company_id", "=", self.company.id),
            ],
            limit=1,
        )
        if not tax and not self.dry:
            self._ensure_tax_group()
            tax = self._sudo("account.tax").with_context(self._context()).create(
                {
                    "name": "0% Tax (uniCenta)",
                    "amount": 0.0,
                    "amount_type": "percent",
                    "type_tax_use": "sale",
                    "company_id": self.company.id,
                    "active": True,
                }
            )
        self._zero_tax_id_cache = 0 if self.dry else (tax.id if tax else False)
        return self._zero_tax_id_cache

    def _payment_info(self):
        """Return (payment_types, cash_total_by_closedcash_id) in one pass."""
        if self._payment_info_cache is not None:
            return self._payment_info_cache
        receipt_money = {}
        payment_rows = []
        for table, row in self.parser.iter_rows(["receipts", "payments"]):
            if table == "receipts":
                receipt_money[str(row["id"])] = row.get("money")
            else:
                payment_rows.append(row)
        types = set()
        cash_by_money = defaultdict(float)
        for row in payment_rows:
            ptype = str(row.get("payment") or "").strip().lower()
            if ptype:
                types.add(ptype)
            if ptype in ("cash", "free"):
                money = receipt_money.get(str(row.get("receipt")))
                if money:
                    cash_by_money[str(money)] += _num(row.get("total"))
        self._payment_info_cache = (types, cash_by_money)
        return self._payment_info_cache

    def _date_ok(self, date_str):
        """Filter by the optional date_from / date_to (YYYY-MM-DD)."""
        if not date_str:
            return True
        day = str(date_str)[:10]
        date_from = self.opts.get("date_from")
        date_to = self.opts.get("date_to")
        if date_from and day < str(date_from):
            return False
        if date_to and day > str(date_to):
            return False
        return True

    def _summary(self):
        duration = time.time() - self.started
        lines = [
            "uniCenta oPOS migration finished%s." % (" (dry run)" if self.dry else ""),
            "Created: %d | Skipped: %d | Duration: %.1fs" % (
                self.created, self.skipped, duration,
            ),
        ]
        if self.skip_reasons:
            lines.append("Skips: " + ", ".join(
                "%s=%d" % (k, v)
                for k, v in sorted(self.skip_reasons.items(), key=lambda x: -x[1])
            ))
        lines.extend(self.messages)
        return "\n".join(lines)

    def _update_log(self, state=None, error=None):
        if not self.log:
            return
        vals = {
            "summary": self._summary(),
            "created_count": self.created,
            "updated_count": self.updated,
            "skipped_count": self.skipped,
            "duration": time.time() - self.started,
        }
        if state:
            vals["state"] = state
        if error:
            vals["error"] = str(error)
        self.log.sudo().write(vals)

    # ------------------------------------------------------------------- flow
    def run(self):
        steps = [
            ("currency", self.prepare_currency),
            ("categories", self.import_categories),
            ("taxes", self.import_taxes),
            ("products", self.import_products),
            ("partners", self.import_partners),
            ("people", self.import_people),
            ("locations", self.import_locations),
            ("payment_methods", self.import_payment_methods),
            ("sessions", self.import_sessions),
            ("orders", self.import_orders),
            ("stock", self.import_stock),
        ]
        try:
            for name, func in steps:
                if not self._enabled(name):
                    continue
                self._note(">>> Step: %s" % name)
                self._flush_maps()
                func()
                self._flush_maps()
                self._update_log()
            self._flush_maps()
            self._update_log("done")
        except Exception as exc:  # noqa: BLE001 - surfaced to the user
            _logger.exception("uniCenta migration failed")
            self._note("ERROR: %s" % exc)
            self._update_log("error", exc)
            raise
        return self._summary()

    # --------------------------------------------------------------- steps
    def prepare_currency(self):
        currency = self._sudo("res.currency").with_context(
            active_test=False
        ).search([("name", "=", "MAD")], limit=1)
        if currency and not currency.active and not self.dry:
            currency.sudo().write({"active": True})
            self._note("Reactivated existing MAD currency.")
        if not currency and not self.dry:
            currency = self._sudo("res.currency").create(
                {
                    "name": "MAD",
                    "symbol": "DH",
                    "decimal_places": 2,
                    "rounding": 0.01,
                    "currency_unit_label": "Moroccan Dirham",
                    "currency_subunit_label": "Centime",
                    "active": True,
                }
            )
            self._note("Created currency MAD (DH).")
        self.currency = currency or self.currency
        if self.opts.get("set_company_currency") and not self.dry:
            if self.company.currency_id != self.currency:
                self.company.sudo().write({"currency_id": self.currency.id})
                self._note("Company currency set to MAD.")

    def import_categories(self):
        rows = [row for _table, row in self.parser.iter_rows(["categories"])]
        parents = [r for r in rows if not r.get("parentid")]
        children = [r for r in rows if r.get("parentid")]
        for row in parents + children:
            parent_id = False
            if row.get("parentid"):
                parent_id = self._map_get("categories", row["parentid"], "product.category")
            vals = {
                "name": row.get("name") or "Uncategorized",
                "parent_id": parent_id,
                "company_id": self.company.id,
            }
            if row.get("texttip"):
                vals["note"] = row["texttip"]
            self._resolve_mapped(
                "categories", row["id"], "product.category", vals, entity="category"
            )
        self._note("Categories processed: %d" % len(rows))

    def import_taxes(self):
        # A tax group is required by account.tax in Odoo 20.
        self._ensure_tax_group()
        taxcat_names = {}
        for _table, row in self.parser.iter_rows(["taxcategories"]):
            taxcat_names[str(row["id"])] = row.get("name")

        count = 0
        for _table, row in self.parser.iter_rows(["taxes"]):
            name = row.get("name") or "Tax"
            taxcat = str(row.get("category") or "")
            vals = {
                "name": name,
                "amount": _num(row.get("rate")),
                "amount_type": "percent",
                "type_tax_use": "sale",
                "company_id": self.company.id,
                "active": True,
            }
            tax_id = self._resolve_mapped(
                "taxes", row["id"], "account.tax", vals, entity="tax"
            )
            if taxcat:
                # Keep a taxcategory -> tax id helper in the mapping table too.
                self._map_set("taxcategories", taxcat, "account.tax", tax_id)
            count += 1
        self._note("Taxes processed: %d" % count)

    def _tax_for_taxcat(self, taxcat):
        # When taxes are not imported (or no tax could be resolved) every
        # product and order line uses the 0% tax instead.
        return (
            self._map_get("taxcategories", taxcat, "account.tax")
            or self._zero_tax_id()
        )

    def import_products(self):
        uom = self.env.ref("uom.product_uom_unit", raise_if_not_found=False)
        uom_id = uom.id if uom else False
        fallback_categ = self.env.ref(
            "product.product_category_goods", raise_if_not_found=False
        ) or self._sudo("product.category").search([], limit=1)
        count = 0
        for _table, row in self.parser.iter_rows(["products"]):
            mapped = self._mapping_target("product", row["id"])
            if mapped and self._sudo("product.product").browse(mapped).exists():
                self._map_set("products", row["id"], "product.product", mapped)
                self._skip("mapped to existing product")
                continue
            if self._map_get("products", row["id"], "product.product") is not None:
                self._skip("product already imported")
                continue
            code = str(row.get("code") or "").strip()
            reference = str(row.get("reference") or "").strip()
            name = row.get("name") or code or reference or "Unnamed product"
            categ_id = self._map_get("categories", row.get("category"), "product.category")
            tax_id = self._tax_for_taxcat(row.get("taxcat"))
            vals = {
                "name": name,
                "default_code": code or reference or False,
                "type": "service" if _bit(row.get("isservice")) else "consu",
                "sale_ok": True,
                "purchase_ok": True,
                "categ_id": categ_id or (fallback_categ.id if fallback_categ else False),
                "list_price": _num(row.get("pricesell")),
                "standard_price": _num(row.get("pricebuy")),
                "company_id": self.company.id,
                "taxes_id": [Command.set([tax_id])] if tax_id else [],
                "uom_id": uom_id,
            }
            codetype = str(row.get("codetype") or "").upper()
            if codetype in ("EAN-13", "EAN13", "UPC-A", "UPC") and code.isdigit() and len(code) in (8, 12, 13, 14):
                vals["barcode"] = code

            # Reuse an existing product with the same internal reference.
            if code or reference:
                existing = self._sudo("product.product").search(
                    ["|", ("default_code", "=", code or reference),
                     ("barcode", "=", code)], limit=1
                )
                if existing:
                    self._map_set("products", row["id"], "product.product", existing.id)
                    self._skip("existing product")
                    continue
            if self.dry:
                self.created += 1
                self._map_set("products", row["id"], "product.product", 0)
                count += 1
                continue
            template = self._sudo("product.template").with_context(
                self._context()
            ).create(vals)
            product = template.product_variant_id
            self._map_set("products", row["id"], "product.product", product.id)
            self.created += 1
            count += 1
        self._note("Products processed: %d" % count)

    def _country_id(self, name):
        if not name:
            return False
        country = self._sudo("res.country").search([("name", "ilike", name)], limit=1)
        return country.id if country else False

    def _state_id(self, name, country_id):
        if not name:
            return False
        domain = [("name", "ilike", name)]
        if country_id:
            domain.append(("country_id", "=", country_id))
        state = self._sudo("res.country.state").search(domain, limit=1)
        return state.id if state else False

    def _partner_vals(self, row, is_customer):
        country_id = self._country_id(row.get("country"))
        vals = {
            "name": row.get("name") or row.get("searchkey") or "Unnamed",
            "street": row.get("address") or False,
            "street2": row.get("address2") or False,
            "zip": row.get("postal") or False,
            "city": row.get("city") or False,
            "country_id": country_id,
            "state_id": self._state_id(row.get("region"), country_id),
            "email": row.get("email") or False,
            "phone": row.get("phone") or row.get("phone2") or False,
            "comment": "\n".join(
                part
                for part in (
                    row.get("notes"),
                    ("Phone 2: %s" % row["phone2"]) if row.get("phone2") else False,
                    ("Fax: %s" % row["fax"]) if row.get("fax") else False,
                )
                if part
            ) or False,
            "vat": row.get("taxid") or False,
            "active": _bit(row.get("visible")) if row.get("visible") is not None else True,
        }
        if is_customer:
            vals["customer_rank"] = 1
            if _bit(row.get("isvip")):
                vals["category_id"] = [Command.link(self._ensure_partner_tag("VIP").id)]
        else:
            vals["supplier_rank"] = 1
        return vals

    def _ensure_partner_tag(self, name):
        tag = self._sudo("res.partner.category").search([("name", "=", name)], limit=1)
        if not tag and not self.dry:
            tag = self._sudo("res.partner.category").create({"name": name})
        return tag

    def import_partners(self):
        for table, model, is_customer in (
            ("customers", "res.partner", True),
            ("suppliers", "res.partner", False),
        ):
            count = 0
            for _t, row in self.parser.iter_rows([table]):
                # Mapping lines use a table-qualified key for partners.
                self._resolve_mapped(
                    table, row["id"], model, self._partner_vals(row, is_customer),
                    entity="partner",
                    mapping_key=_partner_key(table, row["id"]),
                )
                count += 1
            self._note("%s processed: %d" % (table.capitalize(), count))

    def import_people(self):
        user_group = self.env.ref("base.group_user", raise_if_not_found=False)
        pos_group = self.env.ref("point_of_sale.group_pos_user", raise_if_not_found=False)
        groups = []
        if user_group:
            groups.append(Command.link(user_group.id))
        if pos_group:
            groups.append(Command.link(pos_group.id))
        for _t, row in self.parser.iter_rows(["people"]):
            mapped = self._mapping_target("employee", row["id"])
            if mapped and self._sudo("res.users").browse(mapped).exists():
                self._map_set("people", row["id"], "res.users", mapped)
                self._skip("mapped to existing user")
                continue
            if self._map_get("people", row["id"], "res.users") is not None:
                self._skip("employee already imported")
                continue
            if str(row["id"]) == "0":
                self._map_set("people", row["id"], "res.users", self.env.uid)
                self._skip("administrator mapped to current user")
                continue
            login = "unicenta_%s_%s" % (_slug(row.get("name")), str(row["id"])[:12])
            user = self._sudo("res.users").search([("login", "=", login)], limit=1)
            if not user and not self.dry:
                user = self._sudo("res.users").with_context(self._context()).create(
                    {
                        "name": row.get("name") or "uniCenta Employee",
                        "login": login,
                        "company_id": self.company.id,
                        "company_ids": [Command.set([self.company.id])],
                        "group_ids": groups,
                    }
                )
                self.created += 1
            res_id = self.env.uid if self.dry else (user.id if user else 0)
            self._map_set("people", row["id"], "res.users", res_id)
            if self.dry:
                self.created += 1
        self._note("Employees processed.")

    def import_locations(self):
        root = self.env.ref("stock.stock_location_stock", raise_if_not_found=False)
        if not root:
            root = self._sudo("stock.location").search(
                [("usage", "=", "internal"), ("company_id", "=", self.company.id)], limit=1
            )
        for _t, row in self.parser.iter_rows(["locations"]):
            vals = {
                "name": row.get("name") or "uniCenta Location",
                "usage": "internal",
                "company_id": self.company.id,
                "location_id": root.id if root else False,
            }
            self._resolve("locations", row["id"], "stock.location", vals)
        self._note("Locations processed.")

    def _default_sale_journal(self):
        journal = self._sudo("account.journal").search(
            [("type", "=", "sale"), ("company_id", "=", self.company.id)], limit=1
        )
        if not journal and not self.dry:
            journal = self._sudo("account.journal").create(
                {
                    "name": "uniCenta POS Sales",
                    "code": "UCPOS",
                    "type": "sale",
                    "company_id": self.company.id,
                }
            )
        return journal

    def _allowed_method_ids(self):
        """The payment methods actually used by imported payments."""
        return sorted(
            method_id
            for method_id in self._map_load("payments", "pos.payment.method").values()
            if method_id
        )

    def _dedicated_cash_method(self, config, base_method):
        """A cash method can serve only one POS: create a private copy."""
        name = "%s [%s]" % (base_method.name or "Cash", config.name)
        method = self._sudo("pos.payment.method").search(
            [("name", "=", name), ("company_id", "=", self.company.id),
             ("type", "=", "cash")],
            limit=1,
        )
        if method and config._can_use_cash_payment_method(method):
            return method
        if self.dry:
            return base_method
        code = "UC%s" % str(config.id)[-3:]
        counter = 0
        while self._sudo("account.journal").search_count(
            [("code", "=", code), ("company_id", "=", self.company.id)]
        ):
            counter += 1
            code = "U%s%02d" % (str(config.id)[-2:], counter)
        journal = self._sudo("account.journal").create(
            {
                "name": name,
                "code": code,
                "type": "cash",
                "company_id": self.company.id,
            }
        )
        return self._sudo("pos.payment.method").create(
            {
                "name": name,
                "journal_id": journal.id,
                "type": "cash",
                "company_id": self.company.id,
                "payment_method_type": "none",
            }
        )

    def _ensure_config_payment_methods(self, config_id):
        """pos.payment requires its method to be allowed on the POS config.

        A POS config allows at most one cash payment method, and a cash method
        can only serve one POS. When the required cash method is used by
        another POS a private copy is created and the payments are re-mapped.
        """
        if self.dry or not config_id:
            return
        config = self._sudo("pos.config").browse(config_id).exists()
        method_ids = self._allowed_method_ids()
        if not config or not method_ids:
            return
        methods = self._sudo("pos.payment.method").browse(method_ids)
        cash = methods.filtered(lambda m: m.type == "cash")
        commands = []
        if cash:
            keep = cash.filtered(
                lambda m: m.id == self.default_payment_method_id
            ) or cash[:1]
            if not config._can_use_cash_payment_method(keep):
                replacement = self._dedicated_cash_method(config, keep)
                if replacement.id != keep.id:
                    payments_map = self._map_load("payments", "pos.payment.method")
                    for ptype, mid in list(payments_map.items()):
                        if mid == keep.id:
                            self._map_set(
                                "payments", ptype, "pos.payment.method",
                                replacement.id,
                            )
                    keep = replacement
            for existing in config.payment_method_ids.filtered(
                lambda m: m.type == "cash" and m.id != keep.id
            ):
                commands.append(Command.unlink(existing.id))
            if keep.id not in config.payment_method_ids.ids:
                commands.append(Command.link(keep.id))
        for method in methods.filtered(lambda m: m.type != "cash"):
            if method.id not in config.payment_method_ids.ids:
                commands.append(Command.link(method.id))
        if commands:
            config.sudo().write({"payment_method_ids": commands})

    def _ensure_config(self, host):
        key = "host:%s" % (host or "default")
        existing = self._map_get("closedcash", key, "pos.config")
        if existing and self._sudo("pos.config").browse(existing).exists():
            return existing
        name = "uniCenta - %s" % (host or "Default")
        config = self._sudo("pos.config").search([("name", "=", name)], limit=1)
        if not config and not self.dry:
            journal = self._default_sale_journal()
            config = self._sudo("pos.config").with_context(self._context()).create(
                {
                    "name": name,
                    "company_id": self.company.id,
                    "journal_id": journal.id if journal else False,
                }
            )
            self._ensure_config_payment_methods(config.id)
        res_id = 0 if self.dry else config.id
        self._map_set("closedcash", key, "pos.config", res_id)
        return res_id

    def import_payment_methods(self):
        types, _cash = self._payment_info()
        if not types:
            types = {"cash"}
        resolved = {}
        for ptype in sorted(types):
            existing = self._map_get("payments", ptype, "pos.payment.method")
            if existing and self._sudo("pos.payment.method").browse(existing).exists():
                resolved[ptype] = self._sudo("pos.payment.method").browse(existing)
                continue
            mapped = self._mapping_target("payment", ptype)
            method = self._sudo("pos.payment.method").browse(mapped).exists() if mapped \
                else self.env["pos.payment.method"]
            if not method and self.default_payment_method_id:
                method = self._sudo("pos.payment.method").browse(
                    self.default_payment_method_id
                ).exists()
            if not method:
                method = self._sudo("pos.payment.method").search(
                    [("name", "ilike", ptype), ("company_id", "=", self.company.id)],
                    limit=1,
                )
            if not method and not self.dry:
                method = self._sudo("pos.payment.method").create(
                    {
                        "name": ptype.capitalize(),
                        "company_id": self.company.id,
                        "type": "cash" if ptype in ("cash", "free") else "bank",
                        "payment_method_type": "none",
                    }
                )
            resolved[ptype] = method

        # A POS config only allows one cash payment method: unify cash types.
        cash_methods = {m.id: m for m in resolved.values() if m and m.type == "cash"}
        if len(cash_methods) > 1:
            keep = cash_methods.get(self.default_payment_method_id) or cash_methods[
                sorted(cash_methods)[0]
            ]
            for ptype, method in resolved.items():
                if method and method.type == "cash" and method.id != keep.id:
                    resolved[ptype] = keep

        for ptype, method in resolved.items():
            self._map_set(
                "payments", ptype, "pos.payment.method",
                0 if self.dry else (method.id if method else False),
            )
        self._note("Payment methods: %s" % ", ".join(sorted(types)))

    def _set_session_balances(self, session, money, cash_total):
        """Opening 0, closing = net cash collected during the session."""
        if not session or session.bank_statement_id:
            return
        closing = round(cash_total, 4)
        day = str(session.stop_at or session.start_at or fields.Date.today())[:10]
        stmt = self._sudo("account.bank.statement").with_context(
            self._context()
        ).create(
            {
                "name": "UC-%s" % str(money)[:8],
                "date": day,
                "balance_start": 0.0,
                "balance_end_real": closing,
            }
        )
        # These fields are computed/stored; write explicitly so the values
        # entered by the user are kept.
        stmt.write({"balance_start": 0.0, "balance_end_real": closing})
        session.sudo().write({"bank_statement_id": stmt.id})

    def _reassign_sessions_to_config(self):
        """When the user picks a POS, move already-imported sessions to it.

        Without this, a re-run with another POS would keep old sessions on the
        old config, and their orders could not use the new payment method.
        """
        if not self.pos_config_id or self.dry:
            return
        session_ids = [
            sid for sid in self._map_load("closedcash", "pos.session").values() if sid
        ]
        sessions = self._sudo("pos.session").browse(session_ids).exists()
        sessions = sessions.filtered(lambda s: s.config_id.id != self.pos_config_id)
        if sessions:
            try:
                sessions.sudo().write({"config_id": self.pos_config_id})
                self._note("Reassigned %d session(s) to the selected POS." % len(sessions))
            except Exception as exc:  # pragma: no cover - defensive
                self._note("Could not reassign sessions: %s" % exc)

    def import_sessions(self):
        _types, cash_by_money = self._payment_info()
        if self.pos_config_id:
            self._ensure_config_payment_methods(self.pos_config_id)
            self._reassign_sessions_to_config()
        count = 0
        for _t, row in self.parser.iter_rows(["closedcash"]):
            money = str(row["money"])
            existing_id = self._map_get("closedcash", money, "pos.session")
            if existing_id:
                self._skip("session already imported")
                if not self.dry:
                    session = self._sudo("pos.session").browse(existing_id).exists()
                    if session and not session.bank_statement_id:
                        self._set_session_balances(
                            session, money, cash_by_money.get(money, 0.0)
                        )
                continue
            config_id = self.pos_config_id or self._ensure_config(row.get("host"))
            vals = {
                "name": "UC-%s-%s" % (row.get("hostsequence"), money[:8]),
                "config_id": config_id,
                "user_id": self.session_user_id or self.env.uid,
                "start_at": row.get("datestart") or False,
                "stop_at": row.get("dateend") or False,
                "state": "closed" if row.get("dateend") else "opened",
            }
            session_id = self._resolve("closedcash", money, "pos.session", vals)
            if not self.dry and session_id:
                self._set_session_balances(
                    self._sudo("pos.session").browse(session_id),
                    money,
                    cash_by_money.get(money, 0.0),
                )
            count += 1
        self._note("Sessions processed: %d" % count)

    # ------------------------------------------------------------- orders
    def _collect_order_data(self):
        """Build lookup dicts for lines/payments/taxes keyed by receipt id."""
        lines = defaultdict(list)
        payments = defaultdict(list)
        taxes = defaultdict(list)
        receipts = {}
        tickets = {}
        for table, row in self.parser.iter_rows(
            ["tickets", "receipts", "ticketlines", "payments", "taxlines"]
        ):
            if table == "tickets":
                tickets[str(row["id"])] = row
            elif table == "receipts":
                receipts[str(row["id"])] = row
            elif table == "ticketlines":
                lines[str(row["ticket"])].append(row)
            elif table == "payments":
                payments[str(row["receipt"])].append(row)
            elif table == "taxlines":
                taxes[str(row["receipt"])].append(row)
        return tickets, receipts, lines, payments, taxes

    def _order_line_vals(self, line):
        product_id = self._map_get("products", line.get("product"), "product.product")
        if product_id is None:
            self._skip("unknown product on order line")
            return None
        qty = _num(line.get("units"), 1.0)
        price = _num(line.get("price"))
        subtotal = round(qty * price, 4)
        tax_id = (
            self._map_get("taxes", line.get("taxid"), "account.tax")
            or self._zero_tax_id()
        )
        return {
            "name": str(int(line.get("line") or 0) + 1),
            "product_id": product_id,
            "qty": qty,
            "price_unit": price,
            "price_subtotal": subtotal,
            "price_subtotal_incl": subtotal,
            "tax_ids": [Command.set([tax_id])] if tax_id else [],
        }

    def _payment_vals(self, payment, date_order):
        ptype = str(payment.get("payment") or "cash").strip().lower()
        method_id = self._map_get("payments", ptype, "pos.payment.method")
        if method_id is None:
            self._skip("unknown payment method")
            return None
        return {
            "amount": _num(payment.get("total")),
            "payment_method_id": method_id,
            "payment_date": date_order or fields.Datetime.now(),
            "is_change": False,
        }

    def _flush_orders(self, batch):
        if not batch:
            return
        if self.dry:
            self.created += len(batch)
            self.orders_created += len(batch)
            return
        values = [vals for _sid, vals in batch]
        records = self._sudo("pos.order").with_context(self._context()).create(values)
        if self.opts.get("post_orders"):
            # Flush newly created orders and payments while state is still 'paid'
            # so all ORM computations and constraints complete before posting,
            # then set state='done' in SQL to avoid pos.payment's posted-order
            # validation ("You cannot edit a payment for a posted order.").
            self.env.flush_all()
            self.env.cr.execute(
                "UPDATE pos_order SET state = 'done' WHERE id = ANY(%s)",
                [records.ids],
            )
            records.invalidate_recordset(["state"], flush=False)
        for record, (source_id, _vals) in zip(records, batch):
            self._map_set("tickets", source_id, "pos.order", record.id)
        self.created += len(records)
        self.orders_created += len(records)

    def import_orders(self):
        tickets, receipts, lines, payments, taxes = self._collect_order_data()
        self._note(
            "Orders to process: %d tickets / %d lines / %d payments"
            % (len(tickets), sum(len(v) for v in lines.values()),
               sum(len(v) for v in payments.values()))
        )
        pricelist = self.env.ref("product.list0", raise_if_not_found=False)
        max_orders = int(self.opts.get("max_orders") or 0)
        batch = []
        for source_id, ticket in tickets.items():
            if max_orders and self.orders_created + len(batch) >= max_orders:
                self._note("Stopped at max_orders=%d" % max_orders)
                break
            if self._map_get("tickets", source_id, "pos.order"):
                self._skip("order already imported")
                continue
            receipt = receipts.get(source_id)
            if not receipt:
                self._skip("ticket without receipt")
                continue
            date_order = receipt.get("datenew") or False
            if not self._date_ok(date_order):
                self._skip("outside date range")
                continue
            session_id = self._map_get("closedcash", receipt.get("money"), "pos.session")
            if session_id is None:
                self._skip("session not imported")
                continue

            line_vals = []
            for line in lines.get(source_id, []):
                lv = self._order_line_vals(line)
                if lv:
                    line_vals.append(lv)
            if not line_vals:
                self._skip("order without valid lines")
                continue

            amount_total = round(sum(lv["price_subtotal"] for lv in line_vals), 4)
            amount_tax = round(sum(_num(t.get("amount")) for t in taxes.get(source_id, [])), 4)
            payment_vals = []
            for payment in payments.get(source_id, []):
                pv = self._payment_vals(payment, date_order)
                if pv:
                    payment_vals.append(pv)
            amount_paid = round(sum(pv["amount"] for pv in payment_vals), 4)

            partner_id = False
            if ticket.get("customer"):
                partner_id = self._map_get("customers", ticket["customer"], "res.partner")
            user_id = (
                self._map_get("people", ticket.get("person"), "res.users")
                or self.session_user_id or self.env.uid
            )
            ticket_number = int(ticket.get("ticketid") or 0)

            vals = {
                "name": str(ticket_number or source_id[:10]),
                "pos_reference": "UC-%s" % source_id,
                "sequence_number": ticket_number,
                "date_order": date_order,
                "session_id": session_id,
                "user_id": user_id,
                "partner_id": partner_id,
                "company_id": self.company.id,
                "pricelist_id": pricelist.id if pricelist else False,
                "amount_total": amount_total,
                "amount_tax": amount_tax,
                "amount_paid": amount_paid,
                "amount_return": round(max(amount_paid - amount_total, 0.0), 4),
                # Create as Paid first: pos.payment forbids adding payments to
                # an already posted (Done) order. Posting is done in batches
                # after creation in _flush_orders().
                "state": "paid",
                "lines": [Command.create(lv) for lv in line_vals],
                "payment_ids": [Command.create(pv) for pv in payment_vals],
            }
            batch.append((source_id, vals))
            if len(batch) >= self.batch:
                self._flush_orders(batch)
                batch = []
        self._flush_orders(batch)
        self._note("Orders processed.")

    def import_stock(self):
        for _t, row in self.parser.iter_rows(["stockcurrent"]):
            product_id = self._map_get("products", row.get("product"), "product.product")
            location_id = self._map_get("locations", row.get("location"), "stock.location")
            if not product_id or not location_id:
                self._skip("stock row without product/location")
                continue
            if self.dry:
                self.created += 1
                continue
            try:
                quant = self._sudo("stock.quant").search(
                    [("product_id", "=", product_id), ("location_id", "=", location_id)],
                    limit=1,
                )
                qty = _num(row.get("units"))
                if quant:
                    quant.inventory_quantity = qty
                    quant.action_apply_inventory()
                else:
                    new_quant = self._sudo("stock.quant").create(
                        {
                            "product_id": product_id,
                            "location_id": location_id,
                            "inventory_quantity": qty,
                        }
                    )
                    new_quant.action_apply_inventory()
                self.created += 1
            except Exception as exc:  # pragma: no cover - depends on stock config
                self._skip("stock adjustment failed: %s" % str(exc)[:80])
                _logger.warning("uniCenta stock import skipped: %s", exc)
        self._note("Stock processed.")
