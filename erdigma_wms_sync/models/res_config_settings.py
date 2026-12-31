from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.erdigma_stock_move_sync.models.erdigma_stock_move_queue import endpoint_allowed

from .erdigma_wms_job import MAX_SWEEP_DAYS, MAX_WINDOW_DAYS, PARAM_PREFIX

MODE_SELECTION = [('ready', 'Ready (picking dibuat, divalidasi manual)'),
                  ('done', 'Done (langsung divalidasi)')]


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    erdigma_wms_active = fields.Boolean(
        string='Tarik Otomatis dari Erdigma WMS',
        config_parameter='erdigma_wms_sync.active',
        help="Default nonaktif. Bila aktif, cron per jam menarik data inbound/outbound.")
    erdigma_wms_base_url = fields.Char(
        string='Base URL', config_parameter='erdigma_wms_sync.base_url',
        help="Alamat dasar API stock history Erdigma (tanpa /stock-history). Wajib https://.")
    erdigma_wms_api_key = fields.Char(
        string='API Key (x-api-key)', config_parameter='erdigma_wms_sync.api_key')
    erdigma_wms_window_days = fields.Integer(
        string='Jendela Mundur (hari)', default=30, config_parameter='erdigma_wms_sync.window_days',
        help="Tiap jam ditarik data dengan tanggal (date) dari N hari lalu sampai hari ini.")
    erdigma_wms_sweep_days = fields.Integer(
        string='Hari Sapuan Harian', default=180, config_parameter='erdigma_wms_sync.sweep_days',
        help="Sekali sehari ditarik juga rentang yang lebih lebar (N hari mundur, di luar jendela per jam) "
             "supaya order lama yang baru muncul di API tidak terlewat.")
    erdigma_wms_inbound_mode = fields.Selection(
        MODE_SELECTION, string='Mode Inbound', default='done',
        config_parameter='erdigma_wms_sync.inbound_mode')
    erdigma_wms_outbound_mode = fields.Selection(
        MODE_SELECTION, string='Mode Outbound', default='done',
        config_parameter='erdigma_wms_sync.outbound_mode')
    erdigma_wms_opening_stock_ok = fields.Boolean(
        string='Stok awal sudah benar', config_parameter='erdigma_wms_sync.opening_stock_ok',
        help="Mode Done mengubah stok Odoo secara nyata. Centang hanya bila stok awal di Odoo sudah "
             "benar (selaras dengan stok WMS pada tanggal awal tarikan). Selama belum dicentang, "
             "semua tarikan diproses sebagai Ready walau mode dipilih Done.")
    erdigma_wms_opening_stock_date = fields.Date(
        string='Tanggal mulai stok',
        help="Tanggal stok awal Odoo (stok per tanggal ini sudah benar). Mode Done hanya berlaku bila "
             "'Stok awal sudah benar' dicentang DAN tanggal ini terisi. Baris tarikan dengan tanggal "
             "sebelum tanggal ini disimpan tetapi Dilewati (tanpa picking), di mode Ready maupun Done, "
             "karena stok awal sudah mencakupnya. Kosong = tidak ada batas.")
    erdigma_wms_effective_info = fields.Char(string='Mode Efektif', compute='_compute_erdigma_wms_effective_info')

    @api.depends('erdigma_wms_inbound_mode', 'erdigma_wms_outbound_mode', 'erdigma_wms_opening_stock_ok',
                 'erdigma_wms_opening_stock_date')
    def _compute_erdigma_wms_effective_info(self):
        for rec in self:
            ready = not (rec.erdigma_wms_opening_stock_ok and rec.erdigma_wms_opening_stock_date)

            def _eff(mode):
                return 'Done' if mode == 'done' and not ready else 'Ready'
            info = _(
                "Inbound diproses sebagai %(inbound)s, Outbound sebagai %(outbound)s.",
                inbound=_eff(rec.erdigma_wms_inbound_mode), outbound=_eff(rec.erdigma_wms_outbound_mode))
            if ready and 'done' in (rec.erdigma_wms_inbound_mode, rec.erdigma_wms_outbound_mode):
                info += ' ' + _("Syarat mode done belum terpenuhi: centang 'Stok awal sudah benar' dan isi "
                                "'Tanggal mulai stok'.")
            rec.erdigma_wms_effective_info = info

    @api.model
    def get_values(self):
        res = super().get_values()
        raw = self.env['ir.config_parameter'].sudo().get_param(PARAM_PREFIX + 'opening_stock_date')
        res['erdigma_wms_opening_stock_date'] = raw or False
        return res

    def set_values(self):
        super().set_values()
        value = self.erdigma_wms_opening_stock_date
        self.env['ir.config_parameter'].sudo().set_param(
            PARAM_PREFIX + 'opening_stock_date', fields.Date.to_string(value) if value else False)

    @api.constrains('erdigma_wms_base_url', 'erdigma_wms_window_days', 'erdigma_wms_sweep_days')
    def _check_erdigma_wms_settings(self):
        for rec in self:
            url = (rec.erdigma_wms_base_url or '').strip()
            if url and not endpoint_allowed(url):
                raise ValidationError(_(
                    "Base URL harus https:// (http:// hanya boleh untuk localhost atau 127.0.0.1)."))
            if not 1 <= rec.erdigma_wms_window_days <= MAX_WINDOW_DAYS:
                raise ValidationError(_("Jendela mundur harus antara 1 dan %s hari.", MAX_WINDOW_DAYS))
            if not 1 <= rec.erdigma_wms_sweep_days <= MAX_SWEEP_DAYS:
                raise ValidationError(_("Hari sapuan harus antara 1 dan %s hari.", MAX_SWEEP_DAYS))
