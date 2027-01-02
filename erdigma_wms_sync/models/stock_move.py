from odoo import api, fields, models


class StockMove(models.Model):
    _inherit = 'stock.move'

    erdigma_wms_pulled = fields.Boolean(
        string='Hasil Tarikan Erdigma WMS', default=False, copy=False, readonly=True,
        help="Move dibuat dari tarikan Erdigma WMS (termasuk split/backorder-nya). "
             "TIDAK dikirim balik ke Erdigma oleh erdigma_stock_move_sync. Hanya diwariskan "
             "lewat split/backorder (_prepare_move_split_vals), bukan lewat copy biasa "
             "(wizard Return, duplikasi picking): salinan itu gerakan buatan user.")
    erdigma_wms_line_id = fields.Many2one(
        'erdigma.wms.line', string='Baris Tarikan Erdigma WMS', copy=False, readonly=True,
        ondelete='set null', index='btree_not_null')

    def _prepare_move_split_vals(self, qty):
        # split/backorder (_split -> copy_data(defaults)) meneruskan penanda tarikan;
        # copy lain (Return, duplikasi picking) tidak
        vals = super()._prepare_move_split_vals(qty)
        if self.erdigma_wms_pulled:
            vals.update(erdigma_wms_pulled=True, erdigma_wms_line_id=self.erdigma_wms_line_id.id)
        return vals

    @api.model
    def _prepare_merge_moves_distinct_fields(self):
        # move hasil tarikan tidak digabung dengan move lain (menjaga tautan ke baris API)
        return super()._prepare_merge_moves_distinct_fields() + ['erdigma_wms_pulled', 'erdigma_wms_line_id']
