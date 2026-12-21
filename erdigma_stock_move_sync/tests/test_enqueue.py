from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.tests import tagged

from .common import POST, SyncCommon, ok_response


@tagged('post_install', '-at_install')
class TestEnqueue(SyncCommon):

    def test_create_move_is_in_queue_after_absorb(self):
        """Flush sebelum enqueue: move baru terlihat oleh INSERT ... SELECT ke dirty
        log, dan diserap menjadi satu baris antrean."""
        move = self.Move.create({
            'product_id': self.product.id,
            'product_uom_qty': 3,
            'product_uom': self.product.uom_id.id,
            'location_id': self.stock_loc.id,
            'location_dest_id': self.sub_loc.id,
        })
        self.env.cr.execute(
            "SELECT COUNT(*) FROM erdigma_stock_move_dirty WHERE move_id = %s", [move.id])
        self.assertGreaterEqual(self.env.cr.fetchone()[0], 1)
        row = self._row(move)
        self.assertEqual(len(row), 1)
        self.assertEqual(row.state, 'pending')
        self.assertEqual(row.company_id, move.company_id)
        self.assertEqual(row.stock_move_id, move)
        self.assertGreaterEqual(row.dirty_seq, 1)
        self.assertEqual(row.claimed_seq, 0)
        self.assertEqual(row.attempt_count, 0)
        self.assertLessEqual(row.next_attempt_at, fields.Datetime.now())

    def test_picking_create_enqueues_all_moves(self):
        picking = self._make_picking(n_moves=3, confirm=False)
        self.assertEqual(len(picking.move_ids), 3)
        self._absorb()
        self.assertEqual(self.Queue.search_count([('move_id', 'in', picking.move_ids.ids)]), 3)

    def test_one_row_per_move(self):
        move = self._make_picking(confirm=False).move_ids
        for qty in (4, 5, 6):
            move.product_uom_qty = qty
            self.env.flush_all()
        move.picking_id.action_confirm()
        move.picking_id.action_assign()
        self.assertEqual(len(self._row(move)), 1)
        self.assertGreater(self._row(move).dirty_seq, 1)

    def test_write_demand_qty_bumps_dirty_seq(self):
        move = self._make_picking(confirm=False).move_ids
        before = self._row(move).dirty_seq
        move.product_uom_qty = 77
        self.env.flush_all()
        self.assertGreater(self._settle(self._row(move)).dirty_seq, before)

    def test_write_unrelated_field_does_not_enqueue(self):
        move = self._make_picking(confirm=False).move_ids
        self.env.flush_all()
        before = self._settle(self._row(move)).dirty_seq
        move.date_deadline = fields.Datetime.now() + timedelta(days=3)
        self.env.flush_all()
        self.assertEqual(self._settle(self._row(move)).dirty_seq, before)

    def test_state_change_enqueues(self):
        picking = self._make_picking(confirm=False)
        move = picking.move_ids
        self.assertEqual(move.state, 'draft')
        before = self._row(move).dirty_seq
        picking.action_confirm()
        self.env.flush_all()
        self.assertGreater(self._settle(self._row(move)).dirty_seq, before)
        self.assertNotEqual(move.state, 'draft')
        # cancel
        before = self._row(move).dirty_seq
        picking.action_cancel()
        self.env.flush_all()
        self.assertGreater(self._settle(self._row(move)).dirty_seq, before)
        self.assertEqual(move.state, 'cancel')

    def test_move_quantity_recompute_from_move_line_enqueues(self):
        """quantity move = jumlah move line (computed stored, tidak lewat move.write())."""
        picking = self._make_picking()
        move = picking.move_ids
        line = move.move_line_ids
        self.assertTrue(line)
        row = self._row(move)
        row.write({'state': 'sent', 'sent_at': fields.Datetime.now()})
        self.env.flush_all()
        seq = self._settle(row).dirty_seq
        line.quantity = 3
        self.env.flush_all()
        row = self._settle(self._row(move))
        self.assertEqual(move.quantity, 3)
        self.assertGreater(row.dirty_seq, seq)
        self.assertEqual(row.state, 'pending')

    def test_move_line_create_write_unlink_enqueue_parent_move(self):
        picking = self._make_picking()
        move = picking.move_ids
        row = self._row(move)

        def bump():
            seq = self._settle(row).dirty_seq
            self.assertEqual(row.state, 'pending')
            row.write({'state': 'sent'})
            self.env.flush_all()
            return seq

        # create
        seq = bump()
        line = self.env['stock.move.line'].create({
            'move_id': move.id, 'picking_id': picking.id, 'product_id': self.product.id,
            'product_uom_id': self.product.uom_id.id, 'quantity': 1,
            'location_id': self.stock_loc.id, 'location_dest_id': self.sub_loc.id,
        })
        self.assertGreater(self._settle(row).dirty_seq, seq)
        self.assertEqual(row.state, 'pending')
        # write quantity
        seq = bump()
        line.quantity = 2
        self.assertGreater(self._settle(row).dirty_seq, seq)
        # unlink: move_id diambil sebelum super().unlink()
        seq = bump()
        line.unlink()
        self.assertGreater(self._settle(row).dirty_seq, seq)
        self.assertEqual(row.state, 'pending')

    def test_move_line_moved_to_other_move_enqueues_both(self):
        pick_a = self._make_picking()
        pick_b = self._make_picking()
        move_a, move_b = pick_a.move_ids, pick_b.move_ids
        line = move_a.move_line_ids
        for move in (move_a, move_b):
            self._row(move).write({'state': 'sent'})
        self.env.flush_all()
        line.move_id = move_b
        self.env.flush_all()
        self.assertEqual(self._settle(self._row(move_a)).state, 'pending')
        self.assertEqual(self._settle(self._row(move_b)).state, 'pending')

    def test_validate_receipt_internal_delivery(self):
        for ptype, src, dest in (
                (self.in_type, self.supplier_loc, self.stock_loc),
                (self.int_type, self.stock_loc, self.sub_loc),
                (self.out_type, self.stock_loc, self.customer_loc)):
            picking = self._validate(self._make_picking(ptype, src, dest, qty=4))
            self.assertEqual(picking.state, 'done', ptype.name)
            row = self._settle(self._row(picking.move_ids))
            self.assertEqual(len(row), 1, ptype.name)
            self.assertEqual(row.state, 'pending')
            self.assertGreater(row.dirty_seq, 1)
            payload = self.Queue._build_payloads(picking.move_ids.ids)[picking.move_ids.id]
            self.assertEqual(payload['state'], 'done')
            self.assertEqual(payload['quantity'], 4)
            self.assertEqual(payload['picking_type_id'][0], ptype.id)

    def test_sent_row_returns_to_pending_on_change(self):
        move = self._make_picking(confirm=False).move_ids
        row = self._row(move)
        row.write({'state': 'sent', 'attempt_count': 2, 'sent_at': fields.Datetime.now(),
                   'next_attempt_at': fields.Datetime.now() + timedelta(days=1)})
        self.env.flush_all()
        move.product_uom_qty = 9
        self.env.flush_all()
        row = self._settle(row)
        self.assertEqual(row.state, 'pending')
        self.assertEqual(row.attempt_count, 0)
        self.assertLessEqual(row.next_attempt_at, fields.Datetime.now())

    def test_failed_row_keeps_backoff_when_move_changes(self):
        move = self._make_picking(confirm=False).move_ids
        row = self._row(move)
        later = fields.Datetime.now() + timedelta(minutes=60)
        row.write({'state': 'failed', 'attempt_count': 3, 'next_attempt_at': later})
        self.env.flush_all()
        seq = self._settle(row).dirty_seq
        move.product_uom_qty = 11
        self.env.flush_all()
        row = self._settle(row)
        self.assertEqual(row.state, 'failed')
        self.assertEqual(row.attempt_count, 3)
        self.assertEqual(row.next_attempt_at, later)
        self.assertGreater(row.dirty_seq, seq)

    def test_dead_row_stays_dead_when_move_changes(self):
        move = self._make_picking(confirm=False).move_ids
        row = self._row(move)
        row.write({'state': 'dead'})
        self.env.flush_all()
        seq = self._settle(row).dirty_seq
        move.product_uom_qty = 12
        self.env.flush_all()
        row = self._settle(row)
        self.assertEqual(row.state, 'dead')
        self.assertGreater(row.dirty_seq, seq)

    def test_in_flight_row_only_bumps_dirty_seq(self):
        move = self._make_picking(confirm=False).move_ids
        row = self._row(move)
        row.write({'state': 'in_flight', 'claimed_seq': row.dirty_seq})
        self.env.flush_all()
        claimed = self._settle(row).claimed_seq
        move.product_uom_qty = 13
        self.env.flush_all()
        row = self._settle(row)
        self.assertEqual(row.state, 'in_flight')
        self.assertEqual(row.claimed_seq, claimed)
        self.assertGreater(row.dirty_seq, claimed)

    def test_bulk_write_is_one_enqueue_call(self):
        picking = self._make_picking(n_moves=5, confirm=False)
        calls = []
        original = type(self.Queue)._enqueue_moves

        def spy(model, move_ids):
            calls.append(list(move_ids))
            return original(model, move_ids)

        with patch.object(type(self.Queue), '_enqueue_moves', spy):
            picking.move_ids.write({'product_uom_qty': 8})
            self.env.flush_all()
        self.assertEqual(len(calls), 1)
        self.assertEqual(sorted(calls[0]), sorted(picking.move_ids.ids))

    def test_enqueue_inserts_in_ascending_id_order_without_duplicates(self):
        """Id ganda dalam satu panggilan dilipat jadi satu baris dirty; satu baris
        antrean per move (urut move_id naik)."""
        picking = self._make_picking(n_moves=4, confirm=False)
        ids = picking.move_ids.ids
        self._clear_queue()
        self.Queue._enqueue_moves([ids[3], ids[1], ids[2], ids[0], ids[1]])
        self._absorb()
        rows = self.Queue.search([], order='id')
        self.assertEqual(rows.mapped('move_id'), sorted(ids))
        self.assertEqual(
            {row.move_id: row.dirty_seq for row in rows},
            {ids[0]: 1, ids[1]: 1, ids[2]: 1, ids[3]: 1})

    def test_enqueue_runs_while_flag_is_inactive(self):
        self.assertFalse(self.Queue._get_sync_config()['active'])
        move = self._make_picking(confirm=False).move_ids
        self.assertEqual(len(self._row(move)), 1)

    def test_unlink_draft_move_never_fails_and_row_survives(self):
        picking = self._make_picking(confirm=False)
        move = picking.move_ids
        move_id = move.id
        self.assertEqual(self._row(move).state, 'pending')
        move.unlink()  # tidak boleh gagal karena antrean
        self._absorb()
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertEqual(len(row), 1)
        self.assertFalse(row.stock_move_id)
        self.assertEqual(row.move_id, move_id)
        self.assertIn('dihapus', row.display_name)
        self.assertEqual(row.tombstone_payload['state'], 'cancel')
        # belum pernah dikirim: tidak ada HTTP dan bukan dead; barisnya dibuang
        self._configure()
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 0)
        self.assertFalse(self.Queue.search([('move_id', '=', move_id)]))

    def test_unlink_picking_with_draft_moves(self):
        picking = self._make_picking(confirm=False)
        move_ids = picking.move_ids.ids
        picking.unlink()
        self._absorb()
        self.assertEqual(self.Queue.search_count([('move_id', 'in', move_ids)]), 1)
        self.assertFalse(self.Queue.search([('move_id', 'in', move_ids)]).stock_move_id)
