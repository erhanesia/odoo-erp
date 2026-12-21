from odoo import api, fields, models

SYNC_STATE_PRIORITY = ('dead', 'failed', 'pending', 'in_flight', 'sent')


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    erdigma_sync_count = fields.Integer(
        string='Erdigma Sync Rows', compute='_compute_erdigma_sync_info', compute_sudo=True)
    erdigma_sync_state = fields.Selection(
        [('pending', 'Pending'), ('in_flight', 'In Flight'), ('sent', 'Sent'),
         ('failed', 'Failed'), ('dead', 'Dead')],
        string='Erdigma Sync', compute='_compute_erdigma_sync_info', compute_sudo=True,
        help="Status terburuk di antara move transfer ini.")

    @api.depends('state', 'move_ids')
    def _compute_erdigma_sync_info(self):
        # compute_sudo=True: user stock biasa tidak punya akses ke model antrean,
        # tetapi tetap boleh melihat ringkasan status (read-only).
        Queue = self.env['erdigma.stock.move.queue'].sudo()
        for picking in self:
            move_ids = picking.move_ids.ids
            groups = Queue._read_group(
                [('move_id', 'in', move_ids)], ['state'], ['__count']) if move_ids else []
            counts = dict(groups)
            picking.erdigma_sync_count = sum(counts.values())
            picking.erdigma_sync_state = next(
                (s for s in SYNC_STATE_PRIORITY if counts.get(s)), False)

    def action_view_erdigma_sync(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id(
            'erdigma_stock_move_sync.action_erdigma_stock_move_queue')
        action['domain'] = [('move_id', 'in', self.move_ids.ids)]
        action['context'] = {}
        return action
