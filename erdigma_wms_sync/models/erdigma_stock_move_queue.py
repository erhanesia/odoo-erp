from odoo import api, models
from odoo.tools import SQL


class ErdigmaStockMoveQueue(models.Model):
    """Move hasil tarikan Erdigma WMS tidak boleh dikirim balik ke Erdigma oleh
    ``erdigma_stock_move_sync``. Semua pintu masuk antrean disaring di sini:
    penanda dirty (create/write move & move line), tombstone (unlink), dan
    backfill/resync. Move baru buatan user (mis. retur manual) tetap dikirim."""
    _inherit = 'erdigma.stock.move.queue'

    @api.model
    def _erdigma_wms_not_pulled(self, move_ids):
        ids = sorted({i for i in move_ids if isinstance(i, int) and not isinstance(i, bool) and i})
        if not ids:
            return []
        self.env.cr.execute(
            "SELECT id FROM stock_move WHERE id = ANY(%s) AND NOT COALESCE(erdigma_wms_pulled, FALSE)", [ids])
        return [row[0] for row in self.env.cr.fetchall()]

    @api.model
    def _enqueue_moves(self, move_ids):
        """Sama dengan ``erdigma_stock_move_sync`` (satu ``INSERT ... SELECT`` append-only,
        tanpa lock) ditambah syarat move bukan hasil tarikan. Disatukan dalam SATU statement
        (bukan SELECT terpisah) agar jalur panas transaksi user tetap satu statement."""
        ids = sorted({i for i in move_ids if isinstance(i, int) and not isinstance(i, bool) and i})
        if not ids:
            return
        self.env.cr.execute(SQL(
            """
            INSERT INTO %(dirty)s (move_id, company_id, create_date)
            SELECT m.id, m.company_id, (NOW() AT TIME ZONE 'UTC')
              FROM stock_move m
             WHERE m.id = ANY(%(ids)s) AND NOT COALESCE(m.erdigma_wms_pulled, FALSE)
            """,
            dirty=SQL.identifier(self.env['erdigma.stock.move.dirty']._table), ids=ids,
        ))

    @api.model
    def _build_tombstones(self, move_ids):
        return super()._build_tombstones(self._erdigma_wms_not_pulled(move_ids))

    @api.model
    def _force_enqueue_moves(self, move_ids):
        return super()._force_enqueue_moves(self._erdigma_wms_not_pulled(move_ids))
