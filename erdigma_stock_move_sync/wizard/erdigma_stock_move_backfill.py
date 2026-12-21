from odoo import _, api, fields, models
from odoo.exceptions import UserError

CHUNK_SIZE = 5000


class ErdigmaStockMoveBackfill(models.TransientModel):
    """Backfill / resync: masukkan ulang move ke antrean berdasarkan filter.

    Dipakai untuk pemuatan awal (data lama sebelum modul dipasang) dan
    pemulihan. Semua baris yang cocok (selain ``in_flight``) dipaksa
    ``pending`` dan dikirim cron pada run berikutnya. Wizard dijalankan manager
    (bukan jalur panas), jadi menulis langsung ke antrean, tidak lewat dirty log.
    """
    _name = 'erdigma.stock.move.backfill'
    _description = 'Erdigma Stock Move Backfill'

    date_field = fields.Selection(
        [('date', 'Tanggal Move (date)'), ('write_date', 'Terakhir Diubah (write_date)')],
        string='Filter Berdasarkan', required=True, default='date')
    date_from = fields.Datetime(string='Dari')
    date_to = fields.Datetime(string='Sampai')
    company_ids = fields.Many2many(
        'res.company', string='Company', default=lambda self: self.env.companies,
        help="Kosong = semua company yang boleh diakses.")
    state = fields.Selection(
        [('all', 'Semua State'), ('draft', 'Draft'), ('waiting', 'Waiting Another Move'),
         ('confirmed', 'Waiting Availability'), ('partially_available', 'Partially Available'),
         ('assigned', 'Available'), ('done', 'Done'), ('cancel', 'Cancelled')],
        string='State Move', required=True, default='all')
    match_count = fields.Integer(string='Move Cocok', compute='_compute_match_count')

    def _get_domain(self):
        self.ensure_one()
        domain = []
        if self.date_from:
            domain.append((self.date_field, '>=', self.date_from))
        if self.date_to:
            domain.append((self.date_field, '<=', self.date_to))
        if self.company_ids:
            domain.append(('company_id', 'in', self.company_ids.ids))
        if self.state != 'all':
            domain.append(('state', '=', self.state))
        return domain

    @api.depends('date_field', 'date_from', 'date_to', 'company_ids', 'state')
    def _compute_match_count(self):
        Move = self.env['stock.move']
        for wizard in self:
            wizard.match_count = (
                Move.search_count(wizard._get_domain())
                if wizard.date_from or wizard.date_to else 0)

    def action_backfill(self):
        self.ensure_one()
        if not (self.date_from or self.date_to):
            raise UserError(_("Isi minimal salah satu batas tanggal (Dari/Sampai)."))
        Move = self.env['stock.move']
        Queue = self.env['erdigma.stock.move.queue']
        domain = self._get_domain()
        total, last_id = 0, 0
        while True:
            # keyset per chunk: aman untuk jutaan baris, memori konstan
            ids = Move.search(domain + [('id', '>', last_id)], order='id', limit=CHUNK_SIZE).ids
            if not ids:
                break
            Queue._force_enqueue_moves(ids)
            total += len(ids)
            last_id = ids[-1]
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Backfill Erdigma Sync"),
                'message': _("%s move dimasukkan ke antrean.", total),
                'type': 'success',
                'sticky': False,
                'next': {'type': 'ir.actions.act_window_close'},
            },
        }
