from odoo import fields, models


class ErdigmaStockMoveDirty(models.Model):
    """Log "dirty move" append-only.

    Transaksi user HANYA ``INSERT`` baris baru ke tabel ini (satu statement
    ``INSERT ... SELECT``). Tidak ada UNIQUE, FK, UPDATE, atau kunci baris,
    sehingga tidak pernah bentrok dengan cron pengirim yang menulis
    ``erdigma.stock.move.queue``. Cron "menyerap" log ini ke antrean
    (``erdigma.stock.move.queue._absorb_dirty``) dalam transaksi pendek:
    ``DELETE ... RETURNING`` baris yang sudah committed lalu upsert ke antrean.

    Baris di sini tidak dibaca lewat ORM dan tidak punya tampilan; hanya
    manager stock yang boleh membaca (untuk diagnosis jeda penyerapan).

    ``tombstone_payload`` terisi hanya pada baris yang ditulis hook
    ``stock.move.unlink`` (payload terakhir move yang dihapus, ``state=cancel``);
    baris dirty biasa membiarkannya NULL.
    """
    _name = 'erdigma.stock.move.dirty'
    _description = 'Erdigma Stock Move Dirty Log'
    _log_access = False
    _order = 'id'

    # Integer biasa, bukan FK: baris tetap ada walau move dihapus.
    move_id = fields.Integer(string='Move ID', required=True, readonly=True)
    company_id = fields.Integer(string='Company ID', readonly=True)
    create_date = fields.Datetime(string='Created On', readonly=True)
    tombstone_payload = fields.Json(
        string='Tombstone Payload', readonly=True,
        help="Payload move yang dihapus (state cancel); NULL untuk baris dirty biasa.")
