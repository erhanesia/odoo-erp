{
    'name': 'Erdigma Stock Move Sync',
    'version': '19.0.1.0.0',
    'category': 'Inventory/Inventory',
    'summary': 'Kirim setiap stock.move (dibuat/berubah) ke Erdigma lewat antrean transactional',
    'depends': ['stock'],
    'description': """
Erdigma Stock Move Sync
=======================

Setiap ``stock.move`` yang dibuat atau berubah (semua jenis operasi, semua
state) dicatat di dirty log append-only ``erdigma.stock.move.dirty`` pada
transaksi database yang SAMA dengan perubahannya (hanya INSERT). Cron
menyerapnya ke antrean ``erdigma.stock.move.queue`` lalu mengirim state terbaru move
(format ``read()`` Odoo) secara batch ke endpoint Erdigma
``POST /api/open/odoo/v1/stock-move`` dengan header ``X-Odoo-Token``.

* Pemicu: create/write ``stock.move`` (termasuk recompute field stored) dan
  create/write/unlink ``stock.move.line``.
* Pengiriman: ir.cron + ``SELECT ... FOR UPDATE SKIP LOCKED`` (tanpa lock selama HTTP).
* Konfigurasi: Inventory > Configuration > Settings > Erdigma Sync.
* Default NONAKTIF, dan dimatikan otomatis saat database di-neutralize.

Lihat README.md untuk urutan aktivasi, backfill, dan risiko.
""",
    'data': [
        'security/security.xml',
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'views/erdigma_stock_move_queue_views.xml',
        'wizard/erdigma_stock_move_backfill_views.xml',
        'views/stock_picking_views.xml',
        'views/res_config_settings_views.xml',
        'views/menus.xml',
    ],
    'installable': True,
    'application': False,
    'author': 'IT Erdigma',
    'license': 'LGPL-3',
}
