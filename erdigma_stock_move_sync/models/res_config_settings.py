from odoo import _, api, Command, fields, models
from odoo.exceptions import ValidationError

from .erdigma_stock_move_queue import endpoint_allowed

PARAM_PREFIX = 'erdigma_stock_move_sync.'
MAX_PAYLOAD_KB_LIMIT = 250  # kontrak Erdigma: maksimal 256 KB per request


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    erdigma_sync_active = fields.Boolean(
        string='Aktifkan Erdigma Stock Move Sync',
        config_parameter='erdigma_stock_move_sync.active',
        help="Default nonaktif. Selama nonaktif cron tidak mengirim apa pun "
             "(perubahan move tetap dicatat di antrean).")
    erdigma_sync_endpoint_url = fields.Char(
        string='Endpoint URL',
        config_parameter='erdigma_stock_move_sync.endpoint_url')
    erdigma_sync_token = fields.Char(
        string='Token (X-Odoo-Token)',
        config_parameter='erdigma_stock_move_sync.token')
    erdigma_sync_batch_size = fields.Integer(
        string='Batch Size', default=50,
        config_parameter='erdigma_stock_move_sync.batch_size')
    erdigma_sync_max_payload_kb = fields.Integer(
        string='Max Payload (KB)', default=200,
        config_parameter='erdigma_stock_move_sync.max_payload_kb')
    erdigma_sync_max_attempts = fields.Integer(
        string='Max Attempts (batas kenaikan backoff)', default=6,
        config_parameter='erdigma_stock_move_sync.max_attempts')
    # Many2many TIDAK didukung config_parameter oleh res.config.settings, jadi
    # disimpan manual sebagai "1,2,3" di get_values()/set_values().
    erdigma_sync_company_ids = fields.Many2many(
        'res.company', 'erdigma_sync_settings_company_rel',
        'settings_id', 'company_id', string='Filter Company',
        help="Kosong = semua company.")

    def _erdigma_sync_allowed_company_ids(self):
        """Company yang boleh dilihat user ini di form (res.company dapat
        dibaca semua user internal, jadi batas visibilitasnya company akses user)."""
        return set(self.env.user.sudo().company_ids.ids)

    @api.model
    def get_values(self):
        res = super().get_values()
        raw = self.env['ir.config_parameter'].sudo().get_param(
            PARAM_PREFIX + 'company_ids') or ''
        ids = [int(x) for x in raw.split(',') if x.strip().isdigit()]
        # exists(): abaikan company yang sudah dihapus; hanya company akses user
        # yang ditampilkan (sisanya dipertahankan di set_values)
        allowed = self._erdigma_sync_allowed_company_ids()
        ids = [i for i in self.env['res.company'].browse(ids).exists().ids if i in allowed]
        res['erdigma_sync_company_ids'] = [Command.set(ids)]
        return res

    def set_values(self):
        super().set_values()
        params = self.env['ir.config_parameter'].sudo()
        raw = params.get_param(PARAM_PREFIX + 'company_ids') or ''
        stored = {int(x) for x in raw.split(',') if x.strip().isdigit()}
        # ID tersimpan di luar akses user ini tidak boleh ikut terhapus saat Save.
        allowed = self._erdigma_sync_allowed_company_ids()
        hidden = {
            i for i in self.env['res.company'].sudo().browse(sorted(stored)).exists().ids
            if i not in allowed}
        ids = sorted(set(self.erdigma_sync_company_ids.ids) | hidden)
        params.set_param(PARAM_PREFIX + 'company_ids', ','.join(map(str, ids)) or False)

    @api.constrains(
        'erdigma_sync_endpoint_url', 'erdigma_sync_batch_size',
        'erdigma_sync_max_payload_kb', 'erdigma_sync_max_attempts')
    def _check_erdigma_sync_settings(self):
        for rec in self:
            url = (rec.erdigma_sync_endpoint_url or '').strip()
            if url and not endpoint_allowed(url):
                raise ValidationError(_(
                    "Endpoint URL harus https:// (http:// hanya boleh untuk localhost atau 127.0.0.1)."))
            if rec.erdigma_sync_batch_size < 1 or rec.erdigma_sync_max_attempts < 1:
                raise ValidationError(_("Batch size dan max attempts minimal 1."))
            if not 1 <= rec.erdigma_sync_max_payload_kb <= MAX_PAYLOAD_KB_LIMIT:
                raise ValidationError(_(
                    "Max payload harus antara 1 dan %s KB (batas Erdigma 256 KB per request).",
                    MAX_PAYLOAD_KB_LIMIT))
