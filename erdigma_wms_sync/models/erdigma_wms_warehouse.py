from odoo import _, api, fields, models
from odoo.exceptions import AccessError


class ErdigmaWmsWarehouse(models.Model):
    """Pemetaan warehouseId Erdigma (UUID) ke ``stock.warehouse``.

    Baris dibuat otomatis saat tarikan menemukan gudang baru (target kosong);
    target diisi manual oleh manager. Selama target kosong, baris tarikan
    gudang itu berstatus Gagal.
    """
    _name = 'erdigma.wms.warehouse'
    _description = 'Pemetaan Gudang Erdigma WMS'
    _order = 'name, warehouse_uuid'

    warehouse_uuid = fields.Char(string='Warehouse ID Erdigma (UUID)', required=True, index=True, copy=False)
    name = fields.Char(string='Nama Gudang di Erdigma')
    warehouse_id = fields.Many2one(
        'stock.warehouse', string='Gudang Odoo', check_company=False, ondelete='restrict',
        help="Kosong = baris tarikan gudang ini ditandai Gagal sampai gudang Odoo dipilih.")
    company_id = fields.Many2one(
        'res.company', string='Company', related='warehouse_id.company_id', store=True, index=True)
    line_count = fields.Integer(string='Jumlah Baris Tarikan', compute='_compute_line_count')

    _uuid_uniq = models.Constraint(
        'UNIQUE (warehouse_uuid)', 'Warehouse ID Erdigma ini sudah ada di pemetaan.')

    def _compute_line_count(self):
        Line = self.env['erdigma.wms.line'].sudo()
        groups = dict(Line._read_group(
            [('warehouse_uuid', 'in', self.mapped('warehouse_uuid'))], ['warehouse_uuid'], ['__count']))
        for rec in self:
            rec.line_count = groups.get(rec.warehouse_uuid, 0)

    @api.model
    def _ensure_rows(self, pairs):
        """Pastikan ada baris pemetaan untuk setiap ``(uuid, nama)``; gudang baru
        dibuat dengan target kosong, nama diperbarui bila berubah. Dipanggil dari
        transaksi yang dilindungi retry konflik (lihat ``common.try_txn``)."""
        names = {}
        for uuid, name in pairs:
            if uuid:
                names[uuid] = name or names.get(uuid) or False
        if not names:
            return self.browse()
        existing = self.sudo().search([('warehouse_uuid', 'in', list(names))])
        known = {rec.warehouse_uuid: rec for rec in existing}
        vals_list = []
        for uuid, name in sorted(names.items()):
            rec = known.get(uuid)
            if not rec:
                vals_list.append({'warehouse_uuid': uuid, 'name': name})
            elif name and rec.name != name:
                rec.name = name
        created = self.sudo().create(vals_list) if vals_list else self.browse()
        return existing | created

    def write(self, vals):
        if 'warehouse_uuid' in vals:
            raise AccessError(_("Warehouse ID Erdigma tidak bisa diubah; buat baris baru."))
        before = {rec.id: rec.warehouse_id.id for rec in self}
        res = super().write(vals)
        if 'warehouse_id' in vals:
            self._after_mapping_changed(before)
        return res

    def _after_mapping_changed(self, before):
        """Gudang target berubah: perbarui company baris tarikan, dan baris yang
        Gagal karena gudang belum dipetakan kembali ke Pending."""
        Line = self.env['erdigma.wms.line'].sudo()
        changed = self.filtered(lambda r: before.get(r.id) != r.warehouse_id.id)
        for rec in changed:
            lines = Line.search([('warehouse_uuid', '=', rec.warehouse_uuid)])
            if not lines:
                continue
            lines.write({'company_id': rec.company_id.id or False})
            retry = lines.filtered(lambda l: l.state == 'failed' and l.attention == 'unmapped')
            if rec.warehouse_id and retry:
                retry.write({'state': 'pending', 'next_attempt_at': False, 'attention': False})
        if changed.warehouse_id:
            self.env['erdigma.wms.job']._trigger_worker()

    def action_view_lines(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('erdigma_wms_sync.action_erdigma_wms_line')
        action['domain'] = [('warehouse_uuid', '=', self.warehouse_uuid)]
        return action
