from odoo import _, fields, models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    erdigma_wms_key = fields.Char(
        string='Kunci Erdigma WMS', index='btree_not_null', copy=False, readonly=True,
        help="arah|source|orderNo|warehouseId. Satu picking terbuka per kunci.")

    def _create_backorder_picking(self):
        """Backorder (validasi parsial user) mewarisi kunci. Tidak lewat ``copy=True``
        supaya duplikasi manual picking tidak ikut membawa kunci."""
        backorder = super()._create_backorder_picking()
        for picking in self.filtered('erdigma_wms_key'):
            backorder.erdigma_wms_key = picking.erdigma_wms_key
        return backorder

    def unlink(self):
        """Picking tarikan yang dihapus user (setelah dibatalkan/draft) meninggalkan jejak
        di baris tarikannya (Dilewati, perhatian "Dibatalkan/dihapus user") supaya baris
        BARU pada order yang sama tidak otomatis membuat picking baru. "Proses ulang"
        eksplisit tetap bisa membuatnya."""
        orphaned = self.env['erdigma.wms.line']
        for line in self.filtered('erdigma_wms_key').sudo().move_ids.erdigma_wms_line_id:
            live = line.move_ids.filtered(lambda m: m.state != 'cancel')
            if not live.filtered(lambda m: m.picking_id not in self):
                orphaned |= line
        res = super().unlink()
        if orphaned:
            orphaned.sudo().write({
                'state': 'skipped', 'attention': 'cancelled', 'next_attempt_at': False,
                'reason': _("Picking dihapus user; tidak dibuat ulang otomatis. "
                            "Gunakan Proses ulang untuk membuat ulang.")})
        return res
