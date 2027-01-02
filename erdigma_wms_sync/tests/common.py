import json
from unittest.mock import MagicMock

from odoo import Command, fields
from odoo.tests import TransactionCase

API_GET = 'odoo.addons.erdigma_wms_sync.models.erdigma_wms_api.requests.get'
P = 'erdigma_wms_sync.'
API_KEY = 'dummy-api-key-for-tests-only'
BASE_URL = 'https://wms.example.invalid'
WH_UUID = 'c2a4b7d0-5e13-4a7b-8f55-6d1f3b2e9c02'


def response(code, body=None, text=None):
    if text is None:
        text = json.dumps(body) if body is not None else ''
    return MagicMock(status_code=code, text=text)


def page(rows, current=1, total_pages=1, total=None):
    return response(200, {
        'content': rows, 'currentPage': current, 'totalPages': total_pages,
        'totalElements': len(rows) if total is None else total, 'size': 100})


def inbound_row(row_id, order_no='GR-0001', sku='WMS-001', received=10, source='POWERBIZ',
                order_type='GOOD_RECEIVE', day='2026-12-30', warehouse=WH_UUID, **extra):
    row = {
        'id': row_id, 'source': source, 'warehouseId': warehouse, 'productId': None, 'sku': sku,
        'orderNo': order_no, 'orderType': order_type, 'status': 'RECEIVED', 'expectedQty': received,
        'receivedQty': received, 'date': day, 'createdAt': '2026-12-30T05:30:00.000Z',
        'updatedAt': '2026-12-30T05:30:00.000Z', 'product': None,
        'warehouse': {'id': warehouse, 'name': 'Gudang Uji', 'type': 'x'}}
    row.update(extra)
    return row


def outbound_row(row_id, order_no='ORD-0001', sku='WMS-001', quantity=2, source='SHIPPER',
                 order_type='SO', day='2026-12-30', warehouse=WH_UUID, **extra):
    row = {
        'id': row_id, 'source': source, 'warehouseId': warehouse, 'productId': None, 'sku': sku,
        'orderNo': order_no, 'orderType': order_type, 'quantity': quantity, 'date': day,
        'createdAt': '2026-12-30T05:00:00.000Z', 'product': None,
        'warehouse': {'id': warehouse, 'name': 'Gudang Uji', 'type': 'x'}}
    row.update(extra)
    return row


class WmsCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Line = cls.env['erdigma.wms.line']
        cls.Job = cls.env['erdigma.wms.job']
        cls.Mapping = cls.env['erdigma.wms.warehouse']
        cls.Picking = cls.env['stock.picking']
        cls.params = cls.env['ir.config_parameter'].sudo()
        cls.warehouse = cls.env['stock.warehouse'].search(
            [('company_id', '=', cls.env.company.id)], limit=1)
        cls.stock_loc = cls.warehouse.lot_stock_id
        cls.customers = cls.env.ref('stock.stock_location_customers')
        cls.suppliers = cls.env.ref('stock.stock_location_suppliers')
        cls.product = cls.env['product.product'].create({
            'name': 'WMS Product', 'default_code': 'WMS-001', 'is_storable': True, 'type': 'consu'})
        cls.product2 = cls.env['product.product'].create({
            'name': 'WMS Product 2', 'default_code': 'WMS-002', 'is_storable': True, 'type': 'consu'})

    def setUp(self):
        super().setUp()
        self.params.search([('key', '=like', P + '%')]).unlink()
        self.env.flush_all()
        self.env.cr.execute("DELETE FROM erdigma_stock_move_dirty")
        self.map_warehouse()

    # -- helpers ------------------------------------------------------
    def configure(self, **kwargs):
        values = {'active': 'True', 'base_url': BASE_URL, 'api_key': API_KEY,
                  'window_days': '30', 'inbound_mode': 'ready', 'outbound_mode': 'ready'}
        values.update(kwargs)
        if values.get('opening_stock_ok') == 'True' and 'opening_stock_date' not in values:
            values['opening_stock_date'] = '2000-01-01'  # mode Done butuh centang DAN tanggal
        for key, value in values.items():
            self.params.set_param(P + key, value)

    def map_warehouse(self, uuid=WH_UUID, warehouse=None):
        mapping = self.Mapping.search([('warehouse_uuid', '=', uuid)])
        if not mapping:
            mapping = self.Mapping.create({'warehouse_uuid': uuid, 'name': 'Gudang Uji'})
        mapping.warehouse_id = warehouse or self.warehouse
        return mapping

    def stock(self, product, qty):
        self.env['stock.quant']._update_available_quantity(product, self.stock_loc, qty)

    def upsert(self, direction, rows):
        return self.Line._upsert_rows(direction, rows)

    def process(self):
        self.env.flush_all()
        return self.Line._cron_process_lines()

    def sync(self, direction, rows):
        self.upsert(direction, rows)
        return self.process()

    def line(self, api_id, direction=None):
        domain = [('api_id', '=', api_id)]
        if direction:
            domain.append(('direction', '=', direction))
        self.env.invalidate_all()
        return self.Line.search(domain)

    def dirty_count(self, moves):
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT COUNT(*) FROM erdigma_stock_move_dirty WHERE move_id = ANY(%s)", [moves.ids])
        return self.env.cr.fetchone()[0]
