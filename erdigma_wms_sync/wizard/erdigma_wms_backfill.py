from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.erdigma_wms_job import CHUNK_DAYS, MAX_BACKFILL_DAYS


class ErdigmaWmsBackfill(models.TransientModel):
    """Backfill data inbound/outbound lampau untuk rentang tanggal bebas.

    Wizard hanya mengantrekan job per potongan tanggal (cepat); penarikan dan
    pemrosesan dilakukan worker cron dengan commit per halaman/grup, jadi rentang
    besar tidak membuat request web timeout.
    """
    _name = 'erdigma.wms.backfill'
    _description = 'Backfill Erdigma WMS'

    date_from = fields.Date(string='Dari Tanggal', required=True)
    date_to = fields.Date(string='Sampai Tanggal', required=True, default=fields.Date.context_today)
    direction = fields.Selection(
        [('both', 'Inbound dan Outbound'), ('inbound', 'Hanya Inbound'), ('outbound', 'Hanya Outbound')],
        string='Arah', required=True, default='both')
    job_count = fields.Integer(string='Jumlah Job', compute='_compute_job_count')
    mode_info = fields.Char(string='Mode Proses', compute='_compute_mode_info')

    @api.depends('date_from', 'date_to', 'direction')
    def _compute_job_count(self):
        for rec in self:
            if rec.date_from and rec.date_to and rec.date_from <= rec.date_to:
                chunks = -(-((rec.date_to - rec.date_from).days + 1) // CHUNK_DAYS)
                rec.job_count = chunks * (2 if rec.direction == 'both' else 1)
            else:
                rec.job_count = 0

    @api.depends('direction')
    def _compute_mode_info(self):
        cfg = self.env['erdigma.wms.job']._get_config()
        for rec in self:
            rec.mode_info = _(
                "Mode efektif saat ini: Inbound = %(inbound)s, Outbound = %(outbound)s.",
                inbound=cfg['modes']['inbound'].capitalize(), outbound=cfg['modes']['outbound'].capitalize())
            cutoff = cfg['opening_stock_date']
            rec.mode_info += ' ' + (
                _("Tanggal mulai stok: %s (baris bertanggal sebelumnya Dilewati).", cutoff) if cutoff
                else _("Tanggal mulai stok belum diisi: mode Done belum berlaku dan tidak ada batas tanggal."))

    def action_backfill(self):
        self.ensure_one()
        self.env['erdigma.wms.line']._check_manager()
        Job = self.env['erdigma.wms.job']
        problem = Job._config_problem(Job._get_config())
        if problem:
            raise UserError(problem)
        if self.date_from > self.date_to:
            raise UserError(_("Tanggal 'Dari' tidak boleh setelah tanggal 'Sampai'."))
        if (self.date_to - self.date_from).days + 1 > MAX_BACKFILL_DAYS:
            raise UserError(_("Rentang maksimal %s hari per backfill.", MAX_BACKFILL_DAYS))
        if self.date_from > fields.Date.context_today(self) + timedelta(days=1):
            raise UserError(_("Tanggal 'Dari' tidak boleh di masa depan."))
        directions = ('inbound', 'outbound') if self.direction == 'both' else (self.direction,)
        jobs = Job._enqueue_range(self.date_from, self.date_to, directions, 'backfill')
        Job._trigger_worker()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'title': _("Backfill Erdigma WMS"), 'type': 'success', 'sticky': False,
                       'message': _("%s job tarikan diantrekan; diproses worker cron.", len(jobs)),
                       'next': {'type': 'ir.actions.act_window_close'}},
        }
