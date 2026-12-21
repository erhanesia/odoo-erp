from odoo import api, models

# Perubahan move line yang memengaruhi payload move induknya: quantity move
# dihitung dari jumlah quantity (dan UoM) move line, picked dari picked line.
SYNC_LINE_TRIGGER_FIELDS = frozenset({'quantity', 'product_uom_id', 'move_id', 'picked'})


class StockMoveLine(models.Model):
    _inherit = 'stock.move.line'

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        lines.move_id._erdigma_sync_enqueue()
        return lines

    def write(self, vals):
        track = not SYNC_LINE_TRIGGER_FIELDS.isdisjoint(vals)
        # kalau line pindah move, move lama juga berubah
        old_moves = self.move_id if track and 'move_id' in vals else self.env['stock.move']
        res = super().write(vals)
        if track:
            (old_moves | self.move_id)._erdigma_sync_enqueue()
        return res

    def unlink(self):
        # ambil move SEBELUM unlink: setelah itu line sudah tidak punya move_id
        moves = self.move_id
        res = super().unlink()
        moves._erdigma_sync_enqueue()
        return res
