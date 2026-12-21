from odoo import api, models

# Field stock.move yang ikut dikirim ke Erdigma (lihat READ_FIELDS di queue).
# Perubahan salah satunya menandai move "kotor". `write_date`/`write_uid`
# sengaja tidak masuk: keduanya diisi otomatis pada setiap tulis.
SYNC_TRIGGER_FIELDS = frozenset({
    'date', 'reference', 'state', 'picking_id', 'picking_type_id', 'product_id',
    'product_uom', 'product_uom_qty', 'quantity', 'location_id', 'location_dest_id',
    'company_id', 'origin', 'picked',
})


class StockMove(models.Model):
    _inherit = 'stock.move'

    @api.model_create_multi
    def create(self, vals_list):
        moves = super().create(vals_list)
        moves._erdigma_sync_enqueue()
        return moves

    def _write_multi(self, vals_list):
        """Titik tunggal penulisan kolom stock.move ke database.

        Di Odoo 19 ``write()`` hanya mengisi cache dan menandai field dirty;
        kolom baru ditulis saat flush lewat ``_write_multi``, juga untuk field
        computed stored yang di-recompute (``quantity`` dari move line,
        ``reference``, ``product_uom``, ``location_dest_id``, dst.) yang TIDAK
        melewati ``stock.move.write()``. Hook di sini menangkap semuanya dengan
        satu statement INSERT per pemanggilan, tanpa rekursi (yang ditulis hanya
        dirty log append-only lewat SQL, bukan antrean). Tidak flush di sini
        (kita sedang di dalam flush).
        """
        res = super()._write_multi(vals_list)
        ids = [
            move_id for move_id, vals in zip(self._ids, vals_list)
            if not SYNC_TRIGGER_FIELDS.isdisjoint(vals)
        ]
        if ids:
            self.env['erdigma.stock.move.queue']._enqueue_moves(ids)
        return res

    def unlink(self):
        """Move yang dihapus (unlink picking draft, baris operasi dihapus,
        ``_merge_moves`` saat confirm) tidak akan pernah berubah lagi, jadi
        Erdigma tetap memegang snapshot terakhirnya dan ikut terhitung.
        Kontrak tidak punya operasi hapus: kirim tombstone (payload terakhir
        dengan ``state=cancel``, ``write_date`` lebih baru).

        Payload dibangun SEBELUM ``super().unlink()`` (bulk: satu ``read()`` untuk
        semua move) dan baru disimpan SESUDAH ``super().unlink()`` berhasil
        (``@api.ondelete`` bisa menolak; tombstone tidak boleh tertinggal untuk
        move yang masih hidup). Penyimpanan = satu ``INSERT`` append-only ke dirty
        log di transaksi yang sama, jadi rollback ikut membatalkannya."""
        queue = self.env['erdigma.stock.move.queue']
        tombstones = queue._build_tombstones(self.ids)
        res = super().unlink()
        queue._enqueue_tombstones(tombstones)
        return res

    def _erdigma_sync_enqueue(self):
        """Catat move di dirty log (di luar jalur flush: create dan hook move
        line). Flush `company_id` dulu agar ``INSERT ... SELECT`` melihat baris
        move yang baru dibuat/diubah."""
        ids = [i for i in self.ids if isinstance(i, int)]
        if not ids:
            return
        self.env['stock.move'].flush_model(['company_id'])
        self.env['erdigma.stock.move.queue']._enqueue_moves(ids)
