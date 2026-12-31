from odoo import Command
from odoo.tests import tagged

from .common import WmsCommon, inbound_row, outbound_row


@tagged('post_install', '-at_install')
class TestExclusion(WmsCommon):
    """Move hasil tarikan tidak boleh masuk antrean erdigma_stock_move_sync."""

    def setUp(self):
        super().setUp()
        self.Queue = self.env['erdigma.stock.move.queue']
        self.Queue.search([]).unlink()

    def _queue_rows(self, moves):
        self.env.flush_all()
        self.Queue._absorb_dirty()
        self.env.invalidate_all()
        return self.Queue.search([('move_id', 'in', moves.ids)])

    def test_pulled_moves_never_reach_dirty_log_or_queue_through_lifecycle(self):
        self.configure(inbound_mode='done', outbound_mode='done', opening_stock_ok='True')
        self.stock(self.product, 20)
        self.sync('inbound', [inbound_row('e1', received=4)])
        self.sync('outbound', [outbound_row('e2', quantity=3)])
        moves = self.line('e1').move_ids | self.line('e2').move_ids
        self.assertEqual(len(moves), 2)
        self.assertEqual(moves.mapped('state'), ['done', 'done'])
        self.assertEqual(self.dirty_count(moves), 0)
        self.assertFalse(self._queue_rows(moves))

    def test_backorder_split_of_pulled_move_is_not_sent(self):
        self.configure()
        self.sync('inbound', [inbound_row('bo1', received=10)])
        picking = self.line('bo1').picking_id
        picking.move_ids.quantity = 4
        picking.move_ids.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        self.assertEqual(picking.state, 'done')
        moves = self.env['stock.move'].search([('erdigma_wms_line_id', '=', self.line('bo1').id)])
        self.assertEqual(len(moves), 2)  # done 4 + backorder 6
        self.assertTrue(all(moves.mapped('erdigma_wms_pulled')))
        self.assertEqual(self.dirty_count(moves), 0)
        self.assertFalse(self._queue_rows(moves))

    def test_tombstone_and_backfill_skip_pulled_moves(self):
        self.configure()
        self.sync('inbound', [inbound_row('t1')])
        moves = self.line('t1').move_ids
        self.assertEqual(self.Queue._build_tombstones(moves.ids), {})
        self.Queue._force_enqueue_moves(moves.ids)
        self.assertFalse(self.Queue.search([('move_id', 'in', moves.ids)]))
        wizard = self.env['erdigma.stock.move.backfill'].create({
            'date_field': 'write_date', 'date_from': '2000-01-01 00:00:00'})
        wizard.action_backfill()
        self.assertFalse(self.Queue.search([('move_id', 'in', moves.ids)]))

    def test_user_created_move_is_still_sent_even_in_pulled_picking(self):
        self.configure()
        self.sync('inbound', [inbound_row('u1')])
        picking = self.line('u1').picking_id
        manual = self.env['stock.move'].create({
            'product_id': self.product2.id, 'product_uom_qty': 1, 'product_uom': self.product2.uom_id.id,
            'picking_id': picking.id, 'location_id': picking.location_id.id,
            'location_dest_id': picking.location_dest_id.id})
        self.assertFalse(manual.erdigma_wms_pulled)
        self.assertEqual(len(self._queue_rows(manual)), 1)
        # picking terpisah buatan user (mis. retur manual) tetap terkirim
        retur = self.Picking.create({
            'picking_type_id': self.warehouse.in_type_id.id, 'location_id': self.customers.id,
            'location_dest_id': self.stock_loc.id,
            'move_ids': [Command.create({
                'product_id': self.product.id, 'product_uom_qty': 1, 'product_uom': self.product.uom_id.id,
                'location_id': self.customers.id, 'location_dest_id': self.stock_loc.id})]})
        self.assertEqual(len(self._queue_rows(retur.move_ids)), 1)

    def test_pulled_moves_are_not_merged_with_each_other(self):
        self.configure()
        self.sync('outbound', [outbound_row('m1', quantity=1), outbound_row('m2', quantity=2)])
        picking = self.line('m1').picking_id
        self.assertEqual(len(picking.move_ids), 2)

    def _done_pulled_inbound(self, api_id='rt1', received=5):
        self.configure(inbound_mode='done', opening_stock_ok='True')
        self.sync('inbound', [inbound_row(api_id, order_no='GR-' + api_id, received=received)])
        picking = self.line(api_id).picking_id
        self.assertEqual(picking.state, 'done')
        return picking

    def test_standard_return_wizard_move_is_user_made_and_sent(self):
        picking = self._done_pulled_inbound()
        line = self.line('rt1')
        wizard = self.env['stock.return.picking'].with_context(
            active_id=picking.id, active_model='stock.picking').create({'picking_id': picking.id})
        self.assertTrue(wizard.product_return_moves)
        wizard.product_return_moves.write({'quantity': 2})
        action = wizard.action_create_returns()
        returned = self.Picking.browse(action['res_id'])
        self.assertTrue(returned.move_ids)
        for move in returned.move_ids:
            self.assertFalse(move.erdigma_wms_pulled)
            self.assertFalse(move.erdigma_wms_line_id)
        self.assertEqual(len(self._queue_rows(returned.move_ids)), len(returned.move_ids))
        # baris tarikan tidak tercemar: tetap satu move, qty diterapkan tidak berubah
        self.assertEqual(len(line.move_ids), 1)
        self.line('rt1').action_reprocess()
        self.process()
        line = self.line('rt1')
        self.assertEqual((line.state, line.applied_qty, line.picking_id), ('done', 5, picking))
        self.assertEqual(len(line.move_ids), 1)

    def test_manual_picking_duplicate_is_user_made_and_sent(self):
        picking = self._done_pulled_inbound('dp1')
        duplicate = picking.copy()
        self.assertTrue(duplicate.move_ids)
        for move in duplicate.move_ids:
            self.assertFalse(move.erdigma_wms_pulled)
            self.assertFalse(move.erdigma_wms_line_id)
        self.assertFalse(duplicate.erdigma_wms_key)
        self.assertEqual(len(self._queue_rows(duplicate.move_ids)), len(duplicate.move_ids))
        self.assertEqual(len(self.line('dp1').move_ids), 1)
