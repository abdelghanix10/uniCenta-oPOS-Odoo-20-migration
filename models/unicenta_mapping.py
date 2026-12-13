# Copyright (c) 2026
# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html)

from odoo import fields, models


class UnicentaMapping(models.Model):
    """Persistent source-id -> Odoo-id map, used to make imports idempotent."""

    _name = "unicenta.mapping"
    _description = "uniCenta oPOS record mapping"
    _rec_name = "source_id"
    _order = "source_table, source_id"

    source_table = fields.Char(required=True, index=True)
    source_id = fields.Char(required=True, index=True)
    target_model = fields.Char(required=True, index=True)
    res_id = fields.Integer(required=True)
    target_ref = fields.Char(
        string="Odoo Reference", compute="_compute_target_ref", store=False
    )

    _unicenta_mapping_uniq = models.Constraint(
        "UNIQUE(source_table, source_id, target_model)",
        "This uniCenta record is already mapped.",
    )

    def _compute_target_ref(self):
        for rec in self:
            record = self.env[rec.target_model].browse(rec.res_id).exists()
            rec.target_ref = record.display_name if record else "Deleted"

    def get_id(self, source_table, source_id, target_model):
        """Return the Odoo id for a source record, or False."""
        rec = self.search(
            [
                ("source_table", "=", source_table),
                ("source_id", "=", str(source_id)),
                ("target_model", "=", target_model),
            ],
            limit=1,
        )
        return rec.res_id if rec else False

    def set_id(self, source_table, source_id, target_model, res_id):
        """Create or update a mapping."""
        source_id = str(source_id)
        rec = self.search(
            [
                ("source_table", "=", source_table),
                ("source_id", "=", source_id),
                ("target_model", "=", target_model),
            ],
            limit=1,
        )
        if rec:
            rec.res_id = res_id
        else:
            self.create(
                {
                    "source_table": source_table,
                    "source_id": source_id,
                    "target_model": target_model,
                    "res_id": res_id,
                }
            )
        return res_id


class UnicentaMigrationLog(models.Model):
    """One line per import run (or per step) with counters and messages."""

    _name = "unicenta.migration.log"
    _description = "uniCenta oPOS migration log"
    _order = "create_date desc, id desc"

    name = fields.Char(required=True)
    state = fields.Selection(
        [
            ("running", "Running"),
            ("done", "Done"),
            ("error", "Error"),
        ],
        default="running",
        required=True,
    )
    company_id = fields.Many2one("res.company", required=True, default=lambda s: s.env.company.id)
    user_id = fields.Many2one("res.users", default=lambda s: s.env.uid)
    source_path = fields.Char()
    dry_run = fields.Boolean()
    options = fields.Text()
    summary = fields.Text()
    error = fields.Text()
    created_count = fields.Integer(default=0)
    updated_count = fields.Integer(default=0)
    skipped_count = fields.Integer(default=0)
    duration = fields.Float(string="Duration (s)")
