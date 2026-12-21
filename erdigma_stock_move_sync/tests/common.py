import json
from unittest.mock import MagicMock

from odoo import Command, fields
from odoo.tests import TransactionCase

MODEL_PATH = 'odoo.addons.erdigma_stock_move_sync.models.erdigma_stock_move_queue'
POST = MODEL_PATH + '.requests.post'
P = 'erdigma_stock_move_sync.'
TOKEN = 'dummy-token-for-tests-only'
ENDPOINT = 'https://receiver.example.com/api/open/odoo/v1/stock-move'


def _response(code, body=None, text=None):
    """Response palsu. `body` (dict) dijadikan teks JSON."""
    if text is None:
        text = json.dumps(body) if body is not None else ''
    return MagicMock(status_code=code, text=text)


def ok_response(saved=1):
    return _response(200, {'ok': True, 'saved': saved, 'skipped': 0})


def posted_ids(call):
    """id move pada body satu panggilan requests.post (mock)."""
    return [item['id'] for item in json.loads(call.kwargs['data'])]


class SyncCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Queue = cls.env['erdigma.stock.move.queue']
        cls.Move = cls.env['stock.move']
        cls.params = cls.env['ir.config_parameter'].sudo()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        # int_type_id diarsipkan kalau Multi-Step Routes mati; aktifkan
        cls.int_type = cls.warehouse.int_type_id
        cls.int_type.active = True
        cls.in_type = cls.warehouse.in_type_id
        cls.out_type = cls.warehouse.out_type_id
        cls.stock_loc = cls.warehouse.lot_stock_id
        cls.supplier_loc = cls.env.ref('stock.stock_location_suppliers')
        cls.customer_loc = cls.env.ref('stock.stock_location_customers')
        cls.sub_loc = cls.env['stock.location'].create({
            'name': 'Sync Shelf', 'location_id': cls.stock_loc.id})
        cls.product = cls.env['product.product'].create({
            'name': 'Sync Product', 'default_code': 'SYN-001',
            'is_storable': True, 'type': 'consu',
        })
        cls.env['stock.quant']._update_available_quantity(cls.product, cls.stock_loc, 1000)

    def setUp(self):
        super().setUp()
        # hermetik: tanpa sisa konfigurasi dan antrean kosong (rollback otomatis)
        self.params.search([('key', '=like', P + '%')]).unlink()
        self._clear_queue()

    # -- helpers ------------------------------------------------------
    def _picking_vals(self, picking_type, src, dest, qty=10.0, n_moves=1):
        return {
            'picking_type_id': picking_type.id,
            'location_id': src.id,
            'location_dest_id': dest.id,
            'origin': 'ORIGIN-1',
            'move_ids': [Command.create({
                'product_id': self.product.id,
                'product_uom_qty': qty,
                'product_uom': self.product.uom_id.id,
                'location_id': src.id,
                'location_dest_id': dest.id,
            }) for _i in range(n_moves)],
        }

    def _make_picking(self, picking_type=None, src=None, dest=None, qty=10.0,
                      n_moves=1, confirm=True):
        picking_type = picking_type or self.int_type
        src = src or self.stock_loc
        dest = dest or self.sub_loc
        picking = self.env['stock.picking'].create(
            self._picking_vals(picking_type, src, dest, qty, n_moves))
        if confirm:
            picking.action_confirm()
            picking.action_assign()
        return picking

    def _validate(self, picking):
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.button_validate()
        return picking

    def _draft_move(self):
        """Move draft di picking draft (belum dikonfirmasi)."""
        return self._make_picking(confirm=False).move_ids

    def _clear_queue(self):
        """Kosongkan antrean dan dirty log."""
        self.env.flush_all()
        self.Queue.search([]).unlink()
        self.env.cr.execute("DELETE FROM erdigma_stock_move_dirty")
        self.env.invalidate_all()

    def _absorb(self):
        """Serap dirty log ke antrean (yang dikerjakan cron di awal tiap run)."""
        self.env.flush_all()
        absorbed = self.Queue._absorb_dirty()
        self.env.invalidate_all()
        return absorbed

    def _dirty_count(self, move=None):
        self.env.flush_all()
        if move is None:
            self.env.cr.execute("SELECT COUNT(*) FROM erdigma_stock_move_dirty")
        else:
            self.env.cr.execute(
                "SELECT COUNT(*) FROM erdigma_stock_move_dirty WHERE move_id = ANY(%s)",
                [move.ids])
        return self.env.cr.fetchone()[0]

    def _row(self, move):
        """Baris antrean move (dirty log diserap dulu)."""
        self._absorb()
        return self.Queue.search([('move_id', 'in', move.ids)], order='move_id')

    def _configure(self, **kwargs):
        values = {'active': 'True', 'endpoint_url': ENDPOINT, 'token': TOKEN}
        values.update(kwargs)
        for key, value in values.items():
            self.params.set_param(P + key, value)

    def _settle(self, row):
        """Tulis perubahan ORM yang tertunda lalu baca ulang baris dari DB."""
        self._absorb()
        row.invalidate_recordset()
        return row

    def _due_now(self, rows):
        rows.write({'next_attempt_at': fields.Datetime.now()})
