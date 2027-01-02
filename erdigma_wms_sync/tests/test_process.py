from datetime import datetime

from odoo.tests import tagged

from .common import WH_UUID, WmsCommon, inbound_row, outbound_row


@tagged('post_install', '-at_install')
class TestProcess(WmsCommon):

    # -- klasifikasi + validasi data ----------------------------------
    def test_unknown_null_and_internal_order_types_are_skipped_with_reason(self):
        self.configure()
        self.sync('outbound', [
            outbound_row('o1', order_type='RE-Inbound INT', source='ETHIX'),
            outbound_row('o2', order_type='SALES', source='POWERBIZ'),
            outbound_row('o3', order_type=None),
            outbound_row('o4', order_type='so'),  # persis: huruf kecil tidak dikenal
        ])
        for api_id in ('o1', 'o2', 'o3', 'o4'):
            line = self.line(api_id)
            self.assertEqual(line.state, 'skipped', api_id)
            self.assertTrue(line.reason)
            self.assertFalse(line.picking_id)
        self.assertIn('internal', self.line('o1').reason)
        self.assertFalse(self.Picking.search([('erdigma_wms_key', '!=', False)]))
        # bisa diproses ulang (tetap skipped karena aturan sama, tetapi tidak error)
        self.line('o2').action_reprocess()
        self.assertEqual(self.line('o2').state, 'pending')
        self.process()
        self.assertEqual(self.line('o2').state, 'skipped')

    def test_product_not_found_ambiguous_tracked_and_service_fail(self):
        self.configure()
        self.env['product.product'].create({'name': 'Dup A', 'default_code': 'DUP-1'})
        self.env['product.product'].create({'name': 'Dup B', 'default_code': 'DUP-1'})
        self.env['product.product'].create({
            'name': 'Lot', 'default_code': 'LOT-1', 'is_storable': True, 'type': 'consu', 'tracking': 'lot'})
        self.env['product.product'].create({'name': 'Svc', 'default_code': 'SVC-1', 'type': 'service'})
        self.sync('outbound', [outbound_row('f%d' % i, sku=sku) for i, sku in
                               enumerate(['NOPE', 'DUP-1', 'LOT-1', 'SVC-1', 'wms-001'])])
        for i in range(5):
            line = self.line('f%d' % i)
            self.assertEqual(line.state, 'failed', line.reason)
            self.assertFalse(line.picking_id)
        self.assertIn('tidak ditemukan', self.line('f0').reason)
        self.assertIn('ambigu', self.line('f1').reason)
        self.assertIn('tracking', self.line('f2').reason)
        self.assertIn('bukan barang', self.line('f3').reason)
        self.assertIn('tidak ditemukan', self.line('f4').reason)  # case-sensitive: 'wms-001' != 'WMS-001'
        self.assertFalse(self.env['product.product'].search([('default_code', 'in', ['NOPE', 'wms-001'])]))

    def test_unmapped_warehouse_fails_then_mapping_makes_it_pending_and_processed(self):
        self.configure()
        other = '99999999-0000-0000-0000-000000000001'
        self.sync('inbound', [inbound_row('u1', warehouse=other)])
        line = self.line('u1')
        self.assertEqual((line.state, line.attention), ('failed', 'unmapped'))
        self.assertIn('belum dipetakan', line.reason)
        self.assertFalse(self.Picking.search([('erdigma_wms_key', 'like', other)]))
        self.map_warehouse(other)
        self.assertEqual(self.line('u1').state, 'pending')
        self.process()
        self.assertEqual(self.line('u1').state, 'done')

    def test_one_failure_does_not_block_other_lines(self):
        self.configure()
        self.sync('outbound', [outbound_row('g1'), outbound_row('g2', sku='NOPE'),
                               outbound_row('g3', sku='WMS-002')])
        self.assertEqual(self.line('g1').state, 'done')
        self.assertEqual(self.line('g2').state, 'failed')
        self.assertEqual(self.line('g3').state, 'done')
        self.assertEqual(self.line('g1').picking_id, self.line('g3').picking_id)

    # -- struktur picking ------------------------------------------------
    def test_outbound_ready_groups_lines_in_one_picking_to_customers_without_partner(self):
        self.configure()
        self.stock(self.product, 50)
        self.sync('outbound', [outbound_row('r1', quantity=2), outbound_row('r2', sku='WMS-002', quantity=3),
                               outbound_row('r3', order_no='ORD-2', quantity=1)])
        p1 = self.line('r1').picking_id
        self.assertEqual(p1, self.line('r2').picking_id)
        self.assertNotEqual(p1, self.line('r3').picking_id)
        self.assertEqual(p1.picking_type_id, self.warehouse.out_type_id)
        self.assertEqual(p1.location_id, self.stock_loc)
        self.assertEqual(p1.location_dest_id, self.customers)
        self.assertFalse(p1.partner_id)
        self.assertEqual(p1.origin, 'ORD-0001')
        self.assertEqual(sorted(p1.move_ids.mapped('product_uom_qty')), [2.0, 3.0])
        self.assertIn(p1.state, ('assigned', 'confirmed'))
        self.assertEqual(self.line('r1').process_mode, 'ready')
        self.assertTrue(all(p1.move_ids.mapped('erdigma_wms_pulled')))

    def test_inbound_purchase_from_vendors_and_return_from_customers(self):
        self.configure()
        self.sync('inbound', [
            inbound_row('i1'),
            inbound_row('i2', order_no='RET-1', source='SHIPPER', order_type='RT'),
            inbound_row('i3', order_no='RET-2', source='ETHIX', order_type='Return'),
            inbound_row('i4', order_no='RET-3', source='POWERBIZ', order_type='RETURN'),
            inbound_row('i5', order_no='PO-1', source='ETHIX', order_type='Purchase Order'),
            inbound_row('i6', order_no='PO-2', source='SHIPPER', order_type='CG')])
        for api_id, src in (('i1', self.suppliers), ('i5', self.suppliers), ('i6', self.suppliers),
                            ('i2', self.customers), ('i3', self.customers), ('i4', self.customers)):
            picking = self.line(api_id).picking_id
            self.assertEqual(picking.location_id, src, api_id)
            self.assertEqual(picking.location_dest_id, self.stock_loc)
            self.assertEqual(picking.picking_type_id, self.warehouse.in_type_id)
            self.assertEqual(picking.state, 'assigned')

    def test_picking_per_source_and_warehouse_not_just_order_no(self):
        self.configure()
        other_wh = self.env['stock.warehouse'].create({'name': 'WMS WH 2', 'code': 'WW2'})
        other = '22222222-0000-0000-0000-000000000002'
        self.map_warehouse(other, other_wh)
        self.sync('inbound', [inbound_row('s1', order_no='X'), inbound_row('s2', order_no='X', source='ETHIX', order_type='Purchase Order'),
                              inbound_row('s3', order_no='X', warehouse=other)])
        self.assertEqual(len({self.line(i).picking_id.id for i in ('s1', 's2', 's3')}), 3)
        self.assertEqual(self.line('s3').picking_id.picking_type_id, other_wh.in_type_id)

    # -- mode ready / done ---------------------------------------------------
    def test_done_mode_requires_opening_stock_confirmation(self):
        self.configure(inbound_mode='done', outbound_mode='done')
        self.assertEqual(self.Job._get_config()['modes'], {'inbound': 'ready', 'outbound': 'ready'})
        self.sync('inbound', [inbound_row('m1')])
        self.assertEqual(self.line('m1').picking_state, 'assigned')
        self.assertEqual(self.line('m1').process_mode, 'ready')
        self.configure(inbound_mode='done', outbound_mode='ready', opening_stock_ok='True')
        self.assertEqual(self.Job._get_config()['modes'], {'inbound': 'done', 'outbound': 'ready'})

    def test_defaults_are_done_mode_after_confirmation(self):
        self.params.set_param('erdigma_wms_sync.opening_stock_ok', 'True')
        self.params.set_param('erdigma_wms_sync.opening_stock_date', '2026-01-01')
        cfg = self.Job._get_config()
        self.assertEqual((cfg['inbound_mode'], cfg['outbound_mode']), ('done', 'done'))
        self.assertEqual(cfg['modes'], {'inbound': 'done', 'outbound': 'done'})
        self.assertFalse(cfg['active'])

    def test_inbound_done_updates_stock_and_forces_api_date(self):
        self.configure(inbound_mode='done', opening_stock_ok='True')
        self.sync('inbound', [inbound_row('d1', received=7, day='2026-12-20')])
        line = self.line('d1')
        picking = line.picking_id
        self.assertEqual(picking.state, 'done')
        self.assertEqual(line.process_mode, 'done')
        self.assertEqual(self.env['stock.quant']._get_available_quantity(self.product, self.stock_loc), 7)
        stamp = datetime(2026, 12, 20, 5, 0)
        self.assertEqual(picking.date_done, stamp)
        self.assertEqual(picking.move_ids.date, stamp)
        self.assertEqual(picking.move_line_ids.date, stamp)

    def test_outbound_done_validates_when_stock_is_enough(self):
        self.configure(outbound_mode='done', opening_stock_ok='True')
        self.stock(self.product, 10)
        self.sync('outbound', [outbound_row('d2', quantity=4, day='2026-12-18')])
        picking = self.line('d2').picking_id
        self.assertEqual(picking.state, 'done')
        self.assertEqual(self.env['stock.quant']._get_available_quantity(self.product, self.stock_loc), 6)
        self.assertEqual(picking.move_ids.date, datetime(2026, 12, 18, 5, 0))

    def test_outbound_done_without_stock_stays_open_flagged_no_negative_stock_and_retries(self):
        self.configure(outbound_mode='done', opening_stock_ok='True')
        self.stock(self.product, 1)
        self.sync('outbound', [outbound_row('n1', quantity=5)])
        line = self.line('n1')
        self.assertEqual(line.state, 'done')
        self.assertEqual(line.attention, 'no_stock')
        self.assertNotEqual(line.picking_state, 'done')
        quant_qty = self.env['stock.quant']._get_available_quantity(self.product, self.stock_loc, allow_negative=True)
        self.assertGreaterEqual(quant_qty, 0)
        self.assertGreaterEqual(sum(self.env['stock.quant'].search([
            ('product_id', '=', self.product.id), ('location_id', '=', self.stock_loc.id)]).mapped('quantity')), 0)
        # stok datang, lalu "Proses ulang"
        self.stock(self.product, 10)
        line.action_reprocess()
        self.process()
        line = self.line('n1')
        self.assertEqual(line.picking_state, 'done')
        self.assertFalse(line.attention)

    # -- idempotensi & perubahan ---------------------------------------------
    def test_reprocessing_and_repulling_never_duplicates(self):
        self.configure()
        rows = [outbound_row('x1', quantity=2)]
        self.sync('outbound', rows)
        picking = self.line('x1').picking_id
        for _i in range(3):
            self.sync('outbound', rows)
            self.line('x1').action_reprocess()
            self.process()
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', self.line('x1').group_key)]), 1)
        self.assertEqual(picking.move_ids.mapped('product_uom_qty'), [2.0])
        self.assertEqual(self.line('x1').applied_qty, 2)

    def test_inbound_zero_or_null_received_waits_then_becomes_picking(self):
        self.configure()
        self.sync('inbound', [inbound_row('w1', received=0), inbound_row('w2', received=None)])
        for api_id in ('w1', 'w2'):
            line = self.line(api_id)
            self.assertEqual(line.state, 'pending')
            self.assertFalse(line.picking_id)
        self.process()  # tidak ada kerja berulang untuk baris menunggu
        self.assertEqual(self.Line._due_group_keys(), [])
        self.sync('inbound', [inbound_row('w1', received=6)])
        self.assertEqual(self.line('w1').state, 'done')
        self.assertEqual(self.line('w1').picking_id.move_ids.product_uom_qty, 6)

    def test_inbound_qty_change_on_open_picking_updates_move(self):
        self.configure()
        self.sync('inbound', [inbound_row('o1', received=5)])
        picking = self.line('o1').picking_id
        self.sync('inbound', [inbound_row('o1', received=9)])
        self.assertEqual(picking.move_ids.product_uom_qty, 9)
        self.assertEqual(picking.move_ids.quantity, 9)
        self.sync('inbound', [inbound_row('o1', received=3)])
        self.assertEqual(picking.move_ids.product_uom_qty, 3)
        self.assertEqual(self.line('o1').applied_qty, 3)
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', self.line('o1').group_key)]), 1)

    def test_inbound_increase_after_done_creates_additional_receipt_for_delta(self):
        self.configure(inbound_mode='done', opening_stock_ok='True')
        self.sync('inbound', [inbound_row('a1', received=5, day='2026-12-10')])
        first = self.line('a1').picking_id
        self.assertEqual(first.state, 'done')
        self.sync('inbound', [inbound_row('a1', received=8, day='2026-12-12')])
        line = self.line('a1')
        self.assertNotEqual(line.picking_id, first)
        self.assertEqual(line.picking_id.move_ids.product_uom_qty, 3)
        self.assertEqual(line.picking_id.state, 'done')
        self.assertEqual(line.applied_qty, 8)
        self.assertEqual(self.env['stock.quant']._get_available_quantity(self.product, self.stock_loc), 8)
        self.assertEqual(line.picking_id.date_done, datetime(2026, 12, 12, 5, 0))
        self.assertEqual(first.date_done, datetime(2026, 12, 10, 5, 0))

    def test_inbound_decrease_below_done_is_flagged_for_manual_review(self):
        self.configure(inbound_mode='done', opening_stock_ok='True')
        self.sync('inbound', [inbound_row('b1', received=5)])
        self.sync('inbound', [inbound_row('b1', received=2)])
        line = self.line('b1')
        self.assertEqual(line.attention, 'review')
        self.assertEqual(self.env['stock.quant']._get_available_quantity(self.product, self.stock_loc), 5)
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', line.group_key)]), 1)

    def test_new_line_for_order_with_done_picking_gets_new_picking(self):
        self.configure(inbound_mode='done', opening_stock_ok='True')
        self.sync('inbound', [inbound_row('n1', order_no='GR-9')])
        self.sync('inbound', [inbound_row('n2', order_no='GR-9', sku='WMS-002')])
        self.assertNotEqual(self.line('n1').picking_id, self.line('n2').picking_id)
        self.assertEqual(self.line('n2').picking_state, 'done')

    # -- dibatalkan / dihapus user -------------------------------------------
    def test_cancelled_picking_is_not_recreated_unless_forced(self):
        self.configure()
        self.sync('outbound', [outbound_row('c1', quantity=2)])
        picking = self.line('c1').picking_id
        picking.action_cancel()
        self.sync('outbound', [outbound_row('c1', quantity=2)])  # tidak berubah
        self.sync('outbound', [outbound_row('c1', quantity=4)])  # berubah
        line = self.line('c1')
        self.assertEqual((line.state, line.attention), ('skipped', 'cancelled'))
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', line.group_key), ('state', '!=', 'cancel')]), 0)
        # baris baru pada order yang pickingnya dibatalkan user juga tidak membuat picking
        self.sync('outbound', [outbound_row('c2', sku='WMS-002', quantity=1)])
        self.assertEqual(self.line('c2').attention, 'cancelled')
        self.line('c1').action_reprocess()
        self.process()
        self.assertEqual(self.line('c1').state, 'done')
        self.assertNotEqual(self.line('c1').picking_id, picking)

    def test_deleted_picking_is_not_recreated(self):
        self.configure()
        self.sync('inbound', [inbound_row('del1', received=3)])
        picking = self.line('del1').picking_id
        picking.action_cancel()
        picking.unlink()
        self.sync('inbound', [inbound_row('del1', received=5)])
        line = self.line('del1')
        self.assertEqual((line.state, line.attention), ('skipped', 'cancelled'))
        self.assertFalse(self.Picking.search([('erdigma_wms_key', '=', line.group_key)]))

    # -- konkurensi -----------------------------------------------------------
    def test_locked_group_is_skipped_not_duplicated(self):
        self.configure()
        self.upsert('outbound', [outbound_row('k1')])
        line = self.line('k1')
        key = line.group_key
        # proses lain yang memegang kunci: baris dilewati (SKIP LOCKED) -> 'busy'
        original = self.env.cr.execute
        state = {}

        def fake_execute(query, params=None, **kw):
            if isinstance(query, str) and 'FOR UPDATE SKIP LOCKED' in query and 'erdigma_wms_line' in query:
                state['hit'] = True
                return original("SELECT id FROM erdigma_wms_line WHERE false")
            return original(query, params, **kw)

        from unittest.mock import patch
        with patch.object(type(self.env.cr), 'execute', lambda s, q, p=None, **k: fake_execute(q, p, **k)):
            self.assertEqual(self.Line._process_group(key), 'busy')
        self.assertTrue(state.get('hit'))
        self.assertFalse(self.line('k1').picking_id)
        self.assertEqual(self.Line._process_group(key), 'ok')
        self.assertEqual(self.Line._process_group(key), 'idle')
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', key)]), 1)

    def test_unexpected_exception_in_one_line_is_isolated_by_savepoint(self):
        from unittest.mock import patch
        self.configure()
        Line = type(self.Line)
        original = Line._create_move

        def flaky(line, warehouse, kind, product, qty, dt):
            if line.api_id == 'z1':
                raise ValueError('boom')
            return original(line, warehouse, kind, product, qty, dt)

        with patch.object(Line, '_create_move', flaky):
            self.sync('outbound', [outbound_row('z1'), outbound_row('z2', sku='WMS-002')])
        self.assertEqual(self.line('z1').state, 'failed')
        self.assertIn('boom', self.line('z1').reason)
        self.assertEqual(self.line('z2').state, 'done')
        self.assertFalse(self.line('z1').move_ids)
        # gagal -> dicoba lagi otomatis setelah jeda; tidak ada picking ganda
        self.line('z1').next_attempt_at = '2000-01-01 00:00:00'
        self.process()
        self.assertEqual(self.line('z1').state, 'done')
        self.assertEqual(self.line('z1').picking_id, self.line('z2').picking_id)
