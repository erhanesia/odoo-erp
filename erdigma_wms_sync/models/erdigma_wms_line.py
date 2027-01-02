import json
import logging
import time
import traceback
from datetime import datetime, time as dtime, timedelta, timezone

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.fields import Domain

from .common import RETRYABLE_DB_ERRORS, in_test, try_txn
from .erdigma_wms_api import scrub

_logger = logging.getLogger(__name__)

# (source, orderType) yang tercantum di tabel "Arti orderType" dokumentasi API.
INBOUND_TYPES = {
    ('ETHIX', 'Purchase Order'): 'purchase',
    ('ETHIX', 'Return'): 'return',
    ('SHIPPER', 'CG'): 'purchase',
    ('SHIPPER', 'RT'): 'return',
    ('POWERBIZ', 'GOOD_RECEIVE'): 'purchase',
    ('POWERBIZ', 'RETURN'): 'return',
}
OUTBOUND_TYPES = {
    ('ETHIX', 'Delivery Order'): 'sale',
    ('SHIPPER', 'SO'): 'sale',
    ('POWERBIZ', 'external_web'): 'sale',
}
OUTBOUND_EXCLUDED = {
    ('ETHIX', 'RE-Inbound INT'): "Transfer stok internal (RE-Inbound INT) bukan penjualan; tidak diproses.",
}

# Perubahan salah satunya mengembalikan baris ke Pending (diproses ulang).
RESET_KEYS = ('source', 'warehouse_uuid', 'order_no', 'order_type', 'sku', 'expected_qty', 'qty', 'date')
# Diperbarui bila berubah, tetapi tidak memicu proses ulang.
PASSIVE_KEYS = ('warehouse_name', 'product_uuid', 'api_status', 'api_created_at', 'api_updated_at')

RETRY_AFTER = timedelta(hours=1)
GROUP_BATCH = 50
# 12:00 WIB = 05:00 UTC: tanggal API (WIB) jatuh di hari yang sama di zona waktu mana pun.
DATE_UTC_TIME = dtime(5, 0)


def _clean(value):
    return value if value not in (None, '') else False


class ErdigmaWmsLine(models.Model):
    """Tabel staging: satu baris per baris API (upsert per ``direction`` + ``id``)."""
    _name = 'erdigma.wms.line'
    _description = 'Data Tarikan Erdigma WMS'
    _order = 'date desc, id desc'

    direction = fields.Selection(
        [('inbound', 'Masuk (Inbound)'), ('outbound', 'Keluar (Outbound)')],
        string='Arah', required=True, index=True, readonly=True)
    api_id = fields.Char(string='ID Baris API', required=True, index=True, readonly=True)
    source = fields.Char(string='Sumber WMS', index=True, readonly=True)
    warehouse_uuid = fields.Char(string='Warehouse ID Erdigma', index=True, readonly=True)
    warehouse_name = fields.Char(string='Nama Gudang Erdigma', readonly=True)
    product_uuid = fields.Char(string='Product ID Erdigma', readonly=True)
    sku = fields.Char(string='SKU', index=True, readonly=True)
    order_no = fields.Char(string='No. Order', index=True, readonly=True)
    order_type = fields.Char(string='Tipe Order', readonly=True)
    api_status = fields.Char(string='Status WMS', readonly=True)
    expected_qty = fields.Integer(string='Qty Rencana', readonly=True)
    qty = fields.Integer(
        string='Qty', readonly=True,
        help="Outbound: quantity. Inbound: receivedQty (kosong/0 = menunggu).")
    date = fields.Date(string='Tanggal', index=True, readonly=True)
    api_created_at = fields.Datetime(string='Dibuat di Erdigma', readonly=True)
    api_updated_at = fields.Datetime(string='Diubah di Erdigma', readonly=True)
    raw = fields.Json(string='Data Mentah', readonly=True)
    raw_pretty = fields.Text(string='Data Mentah (JSON)', compute='_compute_raw_pretty')
    group_key = fields.Char(string='Kunci Picking', index=True, readonly=True)

    state = fields.Selection(
        [('pending', 'Menunggu'), ('done', 'Selesai'), ('failed', 'Gagal'), ('skipped', 'Dilewati')],
        string='Status', required=True, default='pending', index=True, readonly=True, copy=False)
    reason = fields.Text(string='Alasan / Catatan', readonly=True, copy=False)
    attention = fields.Selection(
        [('review', 'Perlu cek manual'), ('no_stock', 'Stok tidak cukup'),
         ('cancelled', 'Dibatalkan/dihapus user'), ('validate', 'Gagal validasi'),
         ('unmapped', 'Gudang belum dipetakan')],
        string='Perhatian', index=True, readonly=True, copy=False)
    applied_qty = fields.Integer(
        string='Qty Diterapkan', readonly=True, copy=False,
        help="Qty yang sudah diminta ke Odoo untuk baris ini (menjadi acuan selisih bila qty API berubah).")
    force_reprocess = fields.Boolean(string='Paksa Proses Ulang', readonly=True, copy=False)
    cutoff_override = fields.Boolean(
        string='Abaikan Tanggal Mulai Stok', readonly=True, copy=False,
        help="Diset oleh Proses ulang eksplisit: baris ini diproses walau tanggalnya sebelum "
             "'Tanggal mulai stok'. Bertahan pada retry dan tarik ulang.")
    next_attempt_at = fields.Datetime(string='Coba Lagi Setelah', readonly=True, copy=False)
    last_processed_at = fields.Datetime(string='Terakhir Diproses', readonly=True, copy=False)
    process_mode = fields.Selection(
        [('ready', 'Ready'), ('done', 'Done')], string='Mode Proses', readonly=True, copy=False,
        help="Mode efektif saat baris terakhir diproses (Done hanya berlaku bila 'Stok awal sudah benar' dicentang).")
    company_id = fields.Many2one('res.company', string='Company', index=True, readonly=True)
    product_id = fields.Many2one('product.product', string='Produk Odoo', readonly=True, copy=False)
    picking_id = fields.Many2one('stock.picking', string='Picking Terakhir', readonly=True, copy=False,
                                 ondelete='set null', index='btree_not_null')
    picking_state = fields.Selection(related='picking_id.state', string='Status Picking')
    move_ids = fields.One2many('stock.move', 'erdigma_wms_line_id', string='Stock Move', readonly=True)

    _api_uniq = models.Constraint(
        'UNIQUE (direction, api_id)', 'Baris API ini sudah ada di tabel tarikan.')

    @api.depends('raw')
    def _compute_raw_pretty(self):
        for rec in self:
            rec.raw_pretty = json.dumps(rec.raw, indent=2, ensure_ascii=False) if rec.raw else False

    @api.depends('order_no', 'sku', 'direction')
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = '%s / %s / %s' % (
                'IN' if rec.direction == 'inbound' else 'OUT', rec.order_no or '?', rec.sku or '?')

    # ------------------------------------------------------------------
    # Parsing + upsert dari API
    # ------------------------------------------------------------------
    @staticmethod
    def _to_qty(value):
        if value is None:
            return 0
        if isinstance(value, bool):
            raise ValueError("bukan angka")
        if isinstance(value, (int, float)):
            number = value
        else:
            number = float(str(value).strip())
        if number != int(number) or number < 0:
            raise ValueError("harus bilangan bulat >= 0")
        return int(number)

    @staticmethod
    def _to_date(value):
        try:
            return fields.Date.to_date(str(value)[:10]) if value else False
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _to_datetime(value):
        if not value:
            return False
        try:
            parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except ValueError:
            return False
        if parsed.tzinfo:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    @api.model
    def _parse_row(self, direction, row):
        """Nilai staging dari satu baris API, atau ``None`` bila baris tak bisa
        dipakai (tanpa id/gudang/orderNo)."""
        if not isinstance(row, dict) or not row.get('id'):
            return None
        warehouse = row.get('warehouse') if isinstance(row.get('warehouse'), dict) else {}
        product = row.get('product') if isinstance(row.get('product'), dict) else {}
        uuid = str(row.get('warehouseId') or warehouse.get('id') or '').strip()
        order_no = str(row.get('orderNo') or '').strip()
        if not uuid or not order_no:
            return None
        source = str(row.get('source') or '').strip().upper()
        order_type = str(row.get('orderType') or '').strip()
        qty_key = 'receivedQty' if direction == 'inbound' else 'quantity'
        vals = {
            'direction': direction, 'api_id': str(row['id']), 'source': source,
            'warehouse_uuid': uuid, 'warehouse_name': _clean(warehouse.get('name')),
            'product_uuid': _clean(row.get('productId') or product.get('id')),
            'sku': _clean(row.get('sku')), 'order_no': order_no, 'order_type': _clean(order_type),
            'api_status': _clean(row.get('status')) if direction == 'inbound' else False,
            'date': self._to_date(row.get('date')),
            'api_created_at': self._to_datetime(row.get('createdAt')),
            'api_updated_at': self._to_datetime(row.get('updatedAt')),
            'raw': row,
            'group_key': '|'.join((direction, source, order_no, uuid)),
            'expected_qty': 0, 'qty': 0,
        }
        invalid = []
        for field, key in (('qty', qty_key), ('expected_qty', 'expectedQty')):
            try:
                vals[field] = self._to_qty(row.get(key))
            except ValueError as exc:
                invalid.append("%s tidak valid (%s)" % (key, exc))
        vals['_invalid'] = '; '.join(invalid) or False
        return vals

    @api.model
    def _upsert_rows(self, direction, rows):
        """Upsert halaman API ke staging (per ``id``); tarik ulang tidak pernah
        menggandakan. Dipanggil dalam transaksi yang dilindungi retry konflik.
        Mengembalikan statistik."""
        stats = {'created': 0, 'updated': 0, 'unchanged': 0, 'invalid': 0}
        parsed = {}
        for row in rows:
            vals = self._parse_row(direction, row)
            if vals is None:
                stats['invalid'] += 1
            else:
                parsed[vals['api_id']] = vals
        if not parsed:
            return stats
        mappings = self.env['erdigma.wms.warehouse']._ensure_rows(
            {(v['warehouse_uuid'], v['warehouse_name']) for v in parsed.values()})
        company_by_uuid = {m.warehouse_uuid: m.company_id.id for m in mappings}
        existing = {rec.api_id: rec for rec in self.sudo().search(
            [('direction', '=', direction), ('api_id', 'in', list(parsed))])}
        to_create = []
        for api_id, vals in parsed.items():
            invalid = vals.pop('_invalid')
            rec = existing.get(api_id)
            if not rec:
                vals['company_id'] = company_by_uuid.get(vals['warehouse_uuid']) or False
                if invalid:
                    vals.update(state='failed', reason="Data API tidak valid: %s" % invalid)
                to_create.append(vals)
                continue
            changed = {key for key in RESET_KEYS + PASSIVE_KEYS if _clean(rec[key]) != _clean(vals[key])}
            if not changed:
                stats['unchanged'] += 1
                continue
            write = {key: vals[key] for key in RESET_KEYS + PASSIVE_KEYS + ('raw', 'group_key')}
            if changed & set(RESET_KEYS) and not (rec.state == 'skipped' and rec.attention == 'cancelled'):
                write.update(state='pending', reason=False, attention=False, next_attempt_at=False)
                if invalid:
                    write.update(state='failed', reason="Data API tidak valid: %s" % invalid)
            rec.write(write)
            stats['updated'] += 1
        if to_create:
            self.sudo().create(to_create)
            stats['created'] = len(to_create)
        return stats

    # ------------------------------------------------------------------
    # Antrean pemrosesan (cron / tombol)
    # ------------------------------------------------------------------
    @api.model
    def _due_domain(self):
        now = fields.Datetime.now()
        due_time = Domain.OR([[('next_attempt_at', '=', False)], [('next_attempt_at', '<=', now)]])
        has_work = Domain.OR([[('qty', '>', 0)], [('applied_qty', '>', 0)], [('force_reprocess', '=', True)]])
        return Domain.OR([
            Domain('state', '=', 'pending') & due_time & has_work,
            Domain('state', '=', 'failed') & Domain('next_attempt_at', '<=', now),
            # stok tidak cukup / validasi otomatis gagal: dicoba lagi sesudah jeda
            Domain('state', '=', 'done') & Domain('attention', 'in', ('no_stock', 'validate'))
            & Domain('next_attempt_at', '<=', now),
        ])

    @api.model
    def _due_group_keys(self, limit=None):
        groups = self.sudo()._read_group(
            self._due_domain(), ['direction', 'group_key'], ['id:min'], order='direction asc, id:min asc',
            limit=limit)
        return [group_key for _direction, group_key, _min in groups if group_key]

    @api.model
    def _cron_process_lines(self, limit=GROUP_BATCH):
        """Proses sampai ``limit`` grup (inbound lebih dulu supaya stok masuk sebelum
        keluar). Satu grup = satu transaksi (commit per grup). Mengembalikan
        ``(jumlah grup diproses, sisa grup jatuh tempo)``."""
        self = self.sudo()
        processed = 0
        for group_key in self._due_group_keys(limit):
            try:
                result = self._process_group_txn(group_key)
            except Exception:  # noqa: BLE001 - satu grup tidak boleh menghentikan yang lain
                _logger.error("Erdigma WMS sync: grup %s gagal diproses:\n%s",
                              group_key, traceback.format_exc())
                self.env.invalidate_all()
                continue
            if result == 'ok':
                processed += 1
        remaining = len(self._due_group_keys()) if processed else 0
        return processed, remaining

    @api.model
    def _process_group_txn(self, group_key):
        """Satu grup = satu transaksi (commit per grup); konflik PostgreSQL diulang."""
        for delay in (0, 0.5, 1.0):
            if delay:
                time.sleep(delay)
            ok, result = try_txn(self.env, lambda: self._process_group(group_key))
            if ok:
                if not in_test():
                    self.env.cr.commit()
                return result
        return 'conflict'

    @api.model
    def _process_group(self, group_key):
        """Proses semua baris jatuh tempo dalam satu grup (satu picking per grup).
        Baris dikunci ``FOR UPDATE SKIP LOCKED``: bila ada yang terkunci proses lain
        (cron/tombol/backfill bersamaan) grup dilewati. Kembalian: 'busy', 'idle', 'ok'."""
        self = self.sudo()
        cr = self.env.cr
        self.env.flush_all()
        cr.execute(
            "SELECT id FROM erdigma_wms_line WHERE group_key = %s ORDER BY id FOR UPDATE SKIP LOCKED",
            [group_key])
        ids = [row[0] for row in cr.fetchall()]
        if len(ids) < self.search_count([('group_key', '=', group_key)]):
            return 'busy'
        lines = self.browse(ids)
        lines.invalidate_recordset()
        due = lines.filtered_domain(self._due_domain())
        if not due:
            return 'idle'
        cfg = self.env['erdigma.wms.job']._get_config()
        mapping = self.env['erdigma.wms.warehouse'].search(
            [('warehouse_uuid', '=', due[0].warehouse_uuid)], limit=1)
        warehouse = mapping.warehouse_id
        if not warehouse:
            due._fail(
                "Gudang Erdigma '%s' (%s) belum dipetakan ke gudang Odoo."
                % (due[0].warehouse_name or '-', due[0].warehouse_uuid), attention='unmapped')
            return 'ok'
        mode = cfg['modes'][due[0].direction]
        due = due.with_company(warehouse.company_id)
        for line in due:
            try:
                with cr.savepoint():
                    line._process_line(warehouse, mode, cfg['opening_stock_date'])
            except RETRYABLE_DB_ERRORS:
                raise
            except Exception as exc:  # noqa: BLE001 - satu baris gagal, yang lain lanjut
                _logger.warning("Erdigma WMS sync: baris %s gagal diproses: %s", line.id, type(exc).__name__)
                line.invalidate_recordset()
                line._fail(self._error_text(exc))
        Picking = self.env['stock.picking'].with_company(warehouse.company_id)
        for picking in Picking.search([
                ('erdigma_wms_key', '=', group_key), ('state', 'not in', ('done', 'cancel'))]):
            try:
                with cr.savepoint():
                    self._finalize_picking(picking, mode)
            except RETRYABLE_DB_ERRORS:
                raise
            except Exception as exc:  # noqa: BLE001
                _logger.warning("Erdigma WMS sync: finalisasi picking %s gagal: %s", picking.id, type(exc).__name__)
                picking.invalidate_recordset()
                picking.move_ids.erdigma_wms_line_id.write({
                    'attention': 'validate', 'next_attempt_at': fields.Datetime.now() + RETRY_AFTER,
                    'reason': _("Picking %(picking)s gagal diproses/divalidasi: %(error)s",
                                picking=picking.name, error=self._error_text(exc))})
        return 'ok'

    @staticmethod
    def _error_text(exc):
        return scrub('%s: %s' % (type(exc).__name__, exc), None, 500)

    def _fail(self, reason, attention=False, **extra):
        vals = {
            'state': 'failed', 'reason': reason, 'attention': attention,
            'last_processed_at': fields.Datetime.now(), 'force_reprocess': False,
            'next_attempt_at': False if attention == 'unmapped' else fields.Datetime.now() + RETRY_AFTER,
        }
        vals.update(extra)
        self.write(vals)

    # ------------------------------------------------------------------
    # Pemrosesan satu baris
    # ------------------------------------------------------------------
    def _classify(self):
        """``(kind, alasan_skip)``; kind = purchase/return/sale."""
        self.ensure_one()
        order_type = (self.order_type or '').strip()
        if not order_type:
            return None, "orderType kosong; tidak diproses."
        key = (self.source, order_type)
        table = INBOUND_TYPES if self.direction == 'inbound' else OUTBOUND_TYPES
        if key in table:
            return table[key], None
        if self.direction == 'outbound' and key in OUTBOUND_EXCLUDED:
            return None, OUTBOUND_EXCLUDED[key]
        return None, ("orderType '%s' dari %s tidak dikenal untuk %s; tidak diproses "
                      "(bisa diproses ulang bila aturan diperbarui)."
                      % (order_type, self.source or '-', self.direction))

    def _find_product(self, company):
        """``(product, error)``: ``sku`` == ``default_code`` persis."""
        self.ensure_one()
        sku = self.sku or ''
        if not sku.strip():
            return None, "SKU kosong."
        products = self.env['product.product'].with_company(company).search([
            ('default_code', '=', sku), '|', ('company_id', '=', False), ('company_id', '=', company.id)])
        if not products:
            return None, "Produk dengan Internal Reference '%s' tidak ditemukan." % sku
        if len(products) > 1:
            return None, "SKU '%s' ambigu: cocok dengan %d produk." % (sku, len(products))
        if products.type != 'consu':
            return None, "Produk '%s' bukan barang (tipe %s); tidak bisa masuk transfer." % (sku, products.type)
        if products.tracking != 'none':
            return None, "Produk '%s' memakai tracking lot/serial; belum didukung." % sku
        return products, None

    def _date_to_datetime(self):
        self.ensure_one()
        day = self.date or (self.api_created_at.date() if self.api_created_at else fields.Date.today())
        return datetime.combine(day, DATE_UTC_TIME)

    def _effective_date(self):
        self.ensure_one()
        return self.date or (self.api_created_at.date() if self.api_created_at else False)

    def _before_cutoff_reason(self, cutoff):
        """``(alasan, attention)`` bila tanggal baris < tanggal mulai stok, selain itu
        ``None``. Tanpa ``date`` dipakai ``createdAt``. Bila ``date`` lama tetapi ``createdAt``
        sudah >= tanggal batas (mis. order Ethix/Shipper lama yang baru dikirim) ditandai
        Perlu cek manual."""
        self.ensure_one()
        day = self._effective_date()
        if not day or day >= cutoff:
            return None
        created = self.api_created_at.date() if self.api_created_at else False
        reason = ("Tanggal %s sebelum Tanggal mulai stok (%s); stok awal sudah mencakupnya, jadi "
                  "tidak diproses. Gunakan Proses ulang untuk memaksa." % (day, cutoff))
        if self.date and created and created >= cutoff:
            return (reason + " PERLU CEK MANUAL: baris ini baru dibuat di Erdigma pada %s (>= tanggal "
                    "batas) walau tanggal ordernya lama; mungkin order lama yang baru dikirim." % created,
                    'review')
        return reason, False

    def _order_cancelled_by_user(self):
        """Order ini pernah dibuat lalu dibatalkan user (dan tidak ada picking aktif/done)."""
        self.ensure_one()
        Picking = self.env['stock.picking']
        key = self.group_key
        if Picking.search_count([('erdigma_wms_key', '=', key), ('state', '!=', 'cancel')], limit=1):
            return False
        if Picking.search_count([('erdigma_wms_key', '=', key), ('state', '=', 'cancel')], limit=1):
            return True
        return bool(self.search_count([
            ('group_key', '=', key), ('attention', '=', 'cancelled'), ('id', '!=', self.id)], limit=1))

    def _get_open_picking(self, warehouse, kind):
        self.ensure_one()
        Picking = self.env['stock.picking']
        picking = Picking.search([
            ('erdigma_wms_key', '=', self.group_key), ('state', 'not in', ('done', 'cancel'))],
            order='id desc', limit=1)
        if picking:
            return picking
        stock = warehouse.lot_stock_id
        if kind == 'sale':
            picking_type = warehouse.out_type_id
            src, dest = stock, self.env.ref('stock.stock_location_customers')
        else:
            picking_type = warehouse.in_type_id
            src = (self.env.ref('stock.stock_location_suppliers') if kind == 'purchase'
                   else self.env.ref('stock.stock_location_customers'))
            dest = stock
        if not picking_type:
            raise UserError(_("Gudang %s tidak punya operation type untuk transfer ini.", warehouse.display_name))
        return Picking.create({
            'picking_type_id': picking_type.id, 'location_id': src.id, 'location_dest_id': dest.id,
            'origin': self.order_no, 'erdigma_wms_key': self.group_key,
        })

    def _create_move(self, warehouse, kind, product, qty, dt):
        self.ensure_one()
        picking = self._get_open_picking(warehouse, kind)
        return self.env['stock.move'].create({
            'product_id': product.id, 'product_uom_qty': qty, 'product_uom': product.uom_id.id,
            'picking_id': picking.id, 'location_id': picking.location_id.id,
            'location_dest_id': picking.location_dest_id.id, 'date': dt, 'origin': self.order_no,
            'company_id': picking.company_id.id,
            'erdigma_wms_pulled': True, 'erdigma_wms_line_id': self.id,
        })

    def _process_line(self, warehouse, mode, cutoff=False):
        """Terapkan baris ke Odoo (di dalam savepoint pemanggil). Idempotensi memakai
        ``applied_qty``: hanya selisih ``qty - applied_qty`` yang diterapkan."""
        self.ensure_one()
        now = fields.Datetime.now()
        force = self.force_reprocess
        base = {'last_processed_at': now, 'process_mode': mode, 'force_reprocess': False}
        kind, why = self._classify()
        if not kind:
            self.write(dict(base, state='skipped', reason=why, attention=False, next_attempt_at=False))
            return
        qty = self.qty
        applied = self.applied_qty
        moves = self.move_ids.filtered(lambda m: m.state != 'cancel')
        if cutoff and not applied and not moves and not self.cutoff_override:
            skip = self._before_cutoff_reason(cutoff)
            if skip:
                self.write(dict(base, state='skipped', reason=skip[0], attention=skip[1],
                                next_attempt_at=False))
                return
        product, error = self._find_product(warehouse.company_id)
        if error:
            self._fail(error)
            return
        if applied and not moves:
            if not force:
                self.write(dict(
                    base, state='skipped', attention='cancelled', next_attempt_at=False,
                    reason="Picking/move baris ini dibatalkan atau dihapus user; tidak dibuat ulang otomatis. "
                           "Gunakan Proses ulang untuk membuat ulang."))
                return
            applied = 0
        if not applied:
            if qty <= 0:
                if self.direction == 'outbound':
                    self.write(dict(base, state='skipped', reason="Kuantitas 0; tidak ada yang diproses.",
                                    attention=False, next_attempt_at=False))
                else:
                    self.write(dict(base, state='pending', applied_qty=0, attention=False, next_attempt_at=False,
                                    reason="Menunggu receivedQty > 0 dari WMS."))
                return
            if not force and self._order_cancelled_by_user():
                self.write(dict(
                    base, state='skipped', attention='cancelled', next_attempt_at=False,
                    reason="Picking order ini dibatalkan user; baris baru tidak dibuat otomatis. "
                           "Gunakan Proses ulang untuk membuat picking."))
                return
        dt = self._date_to_datetime()
        open_moves = moves.filtered(lambda m: m.state != 'done')
        review = False
        new_applied = qty
        if qty > applied:
            delta = qty - applied
            if open_moves:
                open_moves[0].write({'product_uom_qty': open_moves[0].product_uom_qty + delta})
            else:
                self._create_move(warehouse, kind, product, delta, dt)
        elif qty < applied:
            need = applied - qty
            for move in reversed(open_moves):
                if not need:
                    break
                take = min(need, move.product_uom_qty)
                if take >= move.product_uom_qty:
                    move._action_cancel()
                else:
                    move.write({'product_uom_qty': move.product_uom_qty - take})
                need -= take
            for picking in open_moves.picking_id:
                if picking.state == 'cancel':
                    picking.erdigma_wms_key = False  # dibatalkan sistem, bukan user
            if need:
                review = True
                new_applied = qty + need
        open_moves = self.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        open_moves.filtered(lambda m: m.date != dt).write({'date': dt})
        live = self.move_ids.filtered(lambda m: m.state != 'cancel').sorted('id')
        vals = dict(
            base, state='done', applied_qty=new_applied, product_id=product.id,
            company_id=warehouse.company_id.id, next_attempt_at=False,
            picking_id=live[-1:].picking_id.id or False, attention=False, reason=False)
        if review:
            vals.update(
                attention='review',
                reason="Qty dari WMS (%s) turun di bawah qty yang sudah divalidasi (%s). "
                       "Tidak ada perubahan otomatis; periksa manual (retur/koreksi)." % (qty, new_applied))
        self.write(vals)

    def _finalize_picking(self, picking, mode):
        """Konfirmasi + reservasi picking terbuka; mode done: validasi bila semua move
        ter-reservasi penuh (tanpa stok minus), lalu paksa tanggal mengikuti API."""
        lines = picking.move_ids.erdigma_wms_line_id
        if picking.state == 'draft':
            picking.action_confirm()
        if picking.state not in ('done', 'cancel'):
            picking.action_assign()
        if mode != 'done':
            return
        open_moves = picking.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        if not open_moves:
            return
        short = open_moves.filtered(lambda m: m.state != 'assigned')
        if short:
            short.erdigma_wms_line_id.write({
                'attention': 'no_stock', 'next_attempt_at': fields.Datetime.now() + RETRY_AFTER,
                'reason': _("Stok tidak cukup untuk validasi otomatis (mode Done); picking %(picking)s dibiarkan "
                            "%(state)s dan dicoba lagi saat diproses ulang.",
                            picking=picking.name, state=picking.state)})
            return
        open_moves.write({'picked': True})
        picking.with_context(skip_backorder=True).button_validate()
        if picking.state != 'done':
            raise UserError(_("Validasi otomatis tidak selesai (status %s).", picking.state))
        days = [d for d in lines.mapped('date') if d]
        stamp = datetime.combine(max(days), DATE_UTC_TIME) if days else False
        if stamp:
            # Odoo menimpa date move/move line/date_done dengan "sekarang" saat validasi
            picking.write({'date_done': stamp})
            picking.move_ids.filtered(lambda m: m.state == 'done').write({'date': stamp})
        lines.filtered(lambda l: l.attention in ('no_stock', 'validate')).write(
            {'attention': False, 'reason': False})

    # ------------------------------------------------------------------
    # Aksi pengguna
    # ------------------------------------------------------------------
    @api.model
    def _check_manager(self):
        user = self.env.user
        if not (user.has_group('stock.group_stock_manager') or user.has_group('base.group_system')):
            raise AccessError(_("Hanya manager Inventory atau administrator yang boleh melakukan ini."))

    def action_reprocess(self):
        """Proses ulang: kembalikan baris ke Pending (paksa) dan minta worker cron
        memprosesnya. Tidak memproses di request web, jadi aman untuk banyak baris."""
        self._check_manager()
        lines = self.sudo()
        lines.write({'state': 'pending', 'force_reprocess': True, 'cutoff_override': True,
                     'next_attempt_at': False})
        self.env['erdigma.wms.job']._trigger_worker()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'title': _("Proses ulang"), 'type': 'success', 'sticky': False,
                       'message': _("%s baris dijadwalkan; diproses worker dalam beberapa saat.", len(lines))},
        }
