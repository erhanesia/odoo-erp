{
    'name': 'Erdigma WMS Sync',
    'version': '19.0.1.0.0',
    'category': 'Inventory/Inventory',
    'summary': 'Tarik data inbound/outbound dari API stock history Erdigma ke transfer Odoo (cron per jam + backfill)',
    'depends': ['stock', 'erdigma_stock_move_sync'],
    'description': """
Erdigma WMS Sync
================

Menarik data inbound dan outbound dari API stock history Erdigma ke tabel staging,
lalu memprosesnya menjadi transfer Odoo. Cron per jam menarik jendela mundur; wizard
Backfill dan menu Tarik Sekarang mengantrekan tarikan manual. Default NONAKTIF.
Move hasil tarikan tidak dikirim balik oleh erdigma_stock_move_sync. Lihat README.md.
""",
    'data': [
        'security/security.xml',
        'security/ir.model.access.csv',
        'data/config_parameter.xml',
        'data/ir_cron.xml',
        'views/erdigma_wms_line_views.xml',
        'views/erdigma_wms_warehouse_views.xml',
        'views/erdigma_wms_job_views.xml',
        'wizard/erdigma_wms_backfill_views.xml',
        'views/res_config_settings_views.xml',
        'views/menus.xml',
    ],
    'installable': True,
    'application': False,
    'author': 'IT Erdigma',
    'license': 'LGPL-3',
}
