import json
import re
from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import POST, SyncCommon, _response, ok_response
from .test_dirty import DIRTY, QUEUE, DirtyCommon
from .test_payload import CONTRACT_KEYS, DT_RE, EXTRA_KEYS

TOMBSTONE_KEYS = CONTRACT_KEYS | EXTRA_KEYS | {'deleted'}


def posted(mocked):
    """Semua objek move yang dikirim, {id: objek}, lintas semua panggilan post."""
    items = {}
    for call in mocked.call_args_list:
        for item in json.loads(call.kwargs['data']):
            items[item['id']] = item
    return items


class TombstoneCommon(DirtyCommon):

    def setUp(self):
        super().setUp()
        self._configure()

    def _send_all(self):
        """Jalankan cron (semua sukses); kembalikan mock post."""
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.env.invalidate_all()
        return mocked

    def _tombstone_rows(self):
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT move_id FROM %s WHERE tombstone_payload IS NOT NULL ORDER BY move_id" % DIRTY)
        return [row[0] for row in self.env.cr.fetchall()]

    def _fresh_sent_move(self, n_moves=1):
        """Picking draft yang move-nya sudah `sent` di Erdigma."""
        picking = self._make_picking(n_moves=n_moves, confirm=False)
        self._send_all()
        moves = picking.move_ids.sorted('id')
        self.assertEqual(set(self._rows(moves).mapped('state')), {'sent'})
        return picking


@tagged('post_install', '-at_install')
class TestTombstone(TombstoneCommon):

    def _rows(self, moves):
        return self.Queue.search([('move_id', 'in', moves.ids)], order='move_id')

    def test_deleted_sent_move_sends_cancel_with_newer_write_date(self):
        picking = self._fresh_sent_move()
        move = picking.move_ids
        move_id = move.id
        row = self._rows(move)
        sent_wd = fields.Datetime.to_string(row.last_sent_write_date)
        picking.unlink()  # picking draft: _action_cancel lalu unlink move
        self.assertEqual(self._tombstone_rows(), [move_id])
        mocked = self._send_all()
        self.assertEqual(mocked.call_count, 1)
        item = posted(mocked)[move_id]
        self.assertEqual(set(item), TOMBSTONE_KEYS)
        self.assertEqual(item['state'], 'cancel')
        self.assertIs(item['deleted'], True)
        self.assertRegex(item['write_date'], DT_RE)
        # versi yang terkirim sebelumnya lebih lama (detik)
        self.assertGreater(item['write_date'], sent_wd)
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertEqual(row.state, 'sent')
        self.assertEqual(row.last_response_code, 200)
        self.assertEqual(fields.Datetime.to_string(row.last_sent_write_date), item['write_date'])
        self.assertEqual(row.last_payload['state'], 'cancel')
        # tidak dikirim lagi
        self.assertEqual(self._send_all().call_count, 0)

    def test_tombstone_keeps_last_known_values(self):
        picking = self._fresh_sent_move()
        move = picking.move_ids
        expected = self.Queue._build_payloads(move.ids)[move.id]
        picking.unlink()
        item = posted(self._send_all())[move.id]
        for key in ('id', 'reference', 'picking_id', 'picking_type_id', 'product_id',
                    'product_uom', 'product_uom_qty', 'location_id', 'location_dest_id',
                    'company_id', 'date', 'product_default_code', 'picking_type_code',
                    'location_usage', 'location_dest_usage'):
            self.assertEqual(item[key], expected[key], key)

    def test_write_date_is_strictly_newer_even_within_the_same_second(self):
        move = self._make_picking(confirm=False).move_ids
        now = self.env.cr.now().replace(microsecond=0)
        for write_date in (now, now - timedelta(days=3), now + timedelta(seconds=5)):
            self.env.flush_all()
            self.env.cr.execute(
                "UPDATE stock_move SET write_date = %s WHERE id = %s", [write_date, move.id])
            self.env.invalidate_all()
            tombstone = self.Queue._build_tombstones(move.ids)[move.id]
            self.assertGreater(tombstone['write_date'], fields.Datetime.to_string(write_date))
            self.assertGreaterEqual(tombstone['write_date'], fields.Datetime.to_string(now))
        # tombstone untuk move yang barusan ditulis (write_date = sekarang): now + 1 detik
        self.env.flush_all()
        self.env.cr.execute("UPDATE stock_move SET write_date = %s WHERE id = %s", [now, move.id])
        self.env.invalidate_all()
        tombstone = self.Queue._build_tombstones(move.ids)[move.id]
        self.assertEqual(
            tombstone['write_date'], fields.Datetime.to_string(now + timedelta(seconds=1)))

    def test_removed_operation_line_sends_tombstone(self):
        """Baris operasi dihapus dari picking yang sudah dikonfirmasi (Ready)."""
        product2 = self.env['product.product'].create({
            'name': 'Sync Product 2', 'is_storable': True, 'type': 'consu'})
        self.env['stock.quant']._update_available_quantity(product2, self.stock_loc, 10)
        picking = self._make_picking(confirm=False)
        extra = self.Move.create({
            'picking_id': picking.id, 'product_id': product2.id,
            'product_uom_qty': 1, 'product_uom': product2.uom_id.id,
            'location_id': self.stock_loc.id, 'location_dest_id': self.sub_loc.id,
        })
        picking.action_confirm()
        picking.action_assign()
        self._send_all()
        gone_id = extra.id
        self.assertEqual(self._rows(extra).state, 'sent')
        extra._action_cancel()
        extra.unlink()
        mocked = self._send_all()
        self.assertEqual(posted(mocked)[gone_id]['state'], 'cancel')
        self.assertEqual(self.Queue.search([('move_id', '=', gone_id)]).state, 'sent')

    def test_merge_on_confirm_in_same_transaction_is_not_dead_and_not_sent(self):
        picking = self._make_picking(n_moves=2, confirm=False)
        ids = picking.move_ids.ids
        picking.action_confirm()
        keep = picking.move_ids
        self.assertEqual(len(keep), 1)  # digabung
        gone_id = (set(ids) - set(keep.ids)).pop()
        self.assertEqual(self._tombstone_rows(), [gone_id])
        mocked = self._send_all()
        self.assertEqual(list(posted(mocked)), keep.ids)  # tombstone tidak dikirim
        self.assertFalse(self.Queue.search([('move_id', '=', gone_id)]))
        self.assertFalse(self.Queue.search([('state', '=', 'dead')]))
        self.assertEqual(self.Queue.search([('move_id', '=', keep.id)]).state, 'sent')

    def test_merge_after_move_was_sent_sends_tombstone(self):
        picking = self._fresh_sent_move(n_moves=2)
        ids = picking.move_ids.ids
        picking.action_confirm()
        keep = picking.move_ids
        self.assertEqual(len(keep), 1)
        gone_id = (set(ids) - set(keep.ids)).pop()
        mocked = self._send_all()
        items = posted(mocked)
        self.assertEqual(items[gone_id]['state'], 'cancel')
        self.assertIs(items[gone_id]['deleted'], True)
        self.assertIn(items[keep.id]['state'], ('confirmed', 'assigned'))
        self.assertFalse(self.Queue.search([('state', '=', 'dead')]))
        self.assertEqual(self.Queue.search([('move_id', '=', gone_id)]).state, 'sent')

    def test_created_then_deleted_before_ever_sent_is_not_sent_nor_dead(self):
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        move.unlink()
        mocked = self._send_all()
        self.assertEqual(mocked.call_count, 0)
        self.assertFalse(self.Queue.search([('move_id', '=', move_id)]))
        self.assertFalse(self.Queue.search([('state', '=', 'dead')]))
        self.assertEqual(self._dirty_count(), 0)

    def test_deleted_after_failed_attempt_still_sends_tombstone(self):
        """Percobaan gagal bisa ambigu (Erdigma menyimpan lalu timeout): tombstone dikirim."""
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        with patch(POST, return_value=_response(503, text='down')):
            self.Queue._cron_send_queue()
        self.env.invalidate_all()
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertEqual(row.state, 'failed')
        move.unlink()
        self._absorb()
        row.write({'next_attempt_at': fields.Datetime.now()})
        mocked = self._send_all()
        self.assertEqual(posted(mocked)[move_id]['state'], 'cancel')
        self.assertEqual(row.state, 'sent')

    def test_worker_died_during_http_then_deleted_sends_tombstone(self):
        """Worker mati sesudah POST (hasil tak tercatat, tanpa last_payload), baris
        dipulihkan dari in_flight, move dihapus: tombstone dikirim, bukan di-drop."""
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        with patch(POST, return_value=ok_response()), \
                patch.object(type(self.Queue), '_finalize', lambda *a, **k: None):
            self.Queue._cron_send_queue()
        self.env.invalidate_all()
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertEqual(row.state, 'in_flight')
        self.assertFalse(row.last_payload)
        self.assertTrue(row.send_attempted)
        row.write({'last_attempt_at': fields.Datetime.now() - timedelta(minutes=30)})
        move.unlink()
        mocked = self._send_all()
        self.assertEqual(posted(mocked)[move_id]['state'], 'cancel')
        self.assertEqual(row.state, 'sent')

    def test_unexpected_exception_after_post_then_deleted_sends_tombstone(self):
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        with patch.object(type(self.Queue), '_send_chunk', side_effect=RuntimeError('boom')):
            self.Queue._cron_send_queue()
        self.env.invalidate_all()
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertEqual(row.state, 'failed')
        self.assertFalse(row.last_payload)
        self.assertTrue(row.send_attempted)
        move.unlink()
        self._absorb()
        row.write({'next_attempt_at': fields.Datetime.now()})
        mocked = self._send_all()
        self.assertEqual(posted(mocked)[move_id]['state'], 'cancel')

    def test_created_deleted_never_sent_row_has_no_send_attempt_and_is_dropped(self):
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        self._absorb()
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertFalse(row.send_attempted)
        move.unlink()
        self.assertEqual(self._send_all().call_count, 0)
        self.assertFalse(self.Queue.search([('move_id', '=', move_id)]))

    def test_deleted_while_claimed_is_released_then_dropped_without_http(self):
        """Move dihapus tepat setelah baris diklaim: tombstone masih di dirty log
        (belum diserap) -> baris dilepas (bukan dead), lalu dibuang sesudah diserap."""
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        self._absorb()
        config = self.Queue._get_sync_config()
        claimed = self.Queue._claim_batch(config)
        self.assertEqual(len(claimed), 1)
        move.unlink()
        self.env.flush_all()
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._process_batch(claimed, config, self.Queue._new_run())
        self.assertEqual(mocked.call_count, 0)
        self.env.invalidate_all()
        self.assertEqual(claimed.state, 'pending')
        self.assertNotEqual(claimed.last_error, 'move sudah dihapus')
        self.assertEqual(self._send_all().call_count, 0)
        self.assertFalse(self.Queue.search([('move_id', '=', move_id)]))

    def test_deleted_while_in_flight_after_delivery_sends_tombstone(self):
        picking = self._fresh_sent_move()
        move = picking.move_ids
        move_id = move.id
        row = self._rows(move)
        row.write({'state': 'in_flight', 'claimed_seq': row.dirty_seq,
                   'last_attempt_at': fields.Datetime.now()})
        picking.unlink()
        self._absorb()
        self.assertEqual(row.state, 'in_flight')
        self.assertTrue(row.tombstone_payload)
        # hasil in_flight dicatat: dirty_seq naik -> pending, lalu tombstone terkirim
        config = self.Queue._get_sync_config()
        self.Queue._finalize(row, {row.id: {
            'outcome': 'sent', 'code': 200,
            'payload': {'write_date': fields.Datetime.to_string(row.last_sent_write_date)}}}, config)
        self.env.invalidate_all()
        self.assertEqual(row.state, 'pending')
        self.assertEqual(posted(self._send_all())[move_id]['state'], 'cancel')

    def test_tombstone_revives_dead_row_that_was_delivered(self):
        picking = self._fresh_sent_move()
        move_id = picking.move_ids.id
        row = self._rows(picking.move_ids)
        row.write({'state': 'dead'})
        picking.unlink()
        self._absorb()
        self.assertEqual(row.state, 'pending')
        self.assertEqual(posted(self._send_all())[move_id]['state'], 'cancel')

    def test_tombstone_keeps_failed_backoff(self):
        picking = self._fresh_sent_move()
        row = self._rows(picking.move_ids)
        later = fields.Datetime.now() + timedelta(minutes=60)
        row.write({'state': 'failed', 'attempt_count': 3, 'next_attempt_at': later})
        picking.unlink()
        self._absorb()
        self.assertEqual(row.state, 'failed')
        self.assertEqual(row.attempt_count, 3)
        self.assertEqual(row.next_attempt_at, later)
        self.assertTrue(row.tombstone_payload)

    def test_tombstone_400_is_dead_like_any_move(self):
        picking = self._fresh_sent_move()
        move_id = picking.move_ids.id
        picking.unlink()
        with patch(POST, return_value=_response(400, {'ok': False, 'error': 'x'})):
            self.Queue._cron_send_queue()
        self.env.invalidate_all()
        self.assertEqual(self.Queue.search([('move_id', '=', move_id)]).state, 'dead')

    # -- invarian transaksi user -----------------------------------------
    def test_rollback_discards_tombstone(self):
        move = self._make_picking(confirm=False).move_ids
        self._clear_queue()
        with self.assertRaises(RuntimeError), self.cr.savepoint():
            move.unlink()
            self.assertEqual(self._tombstone_rows(), [move.id])
            raise RuntimeError('rollback')
        self.env.invalidate_all()
        self.assertTrue(move.exists())
        self.assertEqual(self._tombstone_rows(), [])
        self.assertEqual(self._dirty_count(), 0)

    def test_blocked_unlink_leaves_no_tombstone(self):
        """``@api.ondelete`` menolak (move non-draft yang tertaut): tidak ada tombstone."""
        picking = self._make_picking(n_moves=1, confirm=True)
        move = picking.move_ids
        other = self._make_picking(confirm=True).move_ids
        other.move_orig_ids = [Command.link(move.id)]
        self._clear_queue()
        with self.assertRaises(UserError), self.cr.savepoint():
            move.unlink()
        self.env.invalidate_all()
        self.assertTrue(move.exists())
        self.assertEqual(self._tombstone_rows(), [])

    def test_unlink_picking_is_one_tombstone_insert_and_never_touches_queue(self):
        picking = self._make_picking(n_moves=5, confirm=False)
        self._clear_queue()

        def delete():
            picking.unlink()
            self.env.flush_all()

        statements = self._statements(delete)
        self.assertFalse([q for q in statements if QUEUE in q], 'menyentuh tabel antrean')
        dirty = [q for q in statements if DIRTY in q]
        self.assertTrue(dirty)
        for query in dirty:
            self.assertTrue(query.lstrip().startswith('INSERT INTO'), query)
            self.assertNotIn('FOR ', query)
        tombstone_inserts = [q for q in dirty if 'tombstone_payload' in q]
        self.assertEqual(len(tombstone_inserts), 1)  # bulk: satu INSERT untuk semua move
        self.assertEqual(len(self._tombstone_rows()), 5)
        # tidak ada UPDATE/DELETE ke tabel modul
        for query in statements:
            self.assertNotRegex(query, r'(?i)^\s*(UPDATE|DELETE FROM)\s+"?erdigma_stock_move')

    def test_no_foreign_key_from_queue_to_stock_move(self):
        """Tanpa FK: menghapus stock_move tidak menjalankan UPDATE/ON DELETE ke antrean."""
        self.env.cr.execute("""
            SELECT conname FROM pg_constraint
             WHERE contype = 'f' AND confrelid = 'stock_move'::regclass
               AND conrelid IN ('erdigma_stock_move_queue'::regclass,
                                'erdigma_stock_move_dirty'::regclass)""")
        self.assertEqual(self.env.cr.fetchall(), [])
        self.env.cr.execute("""
            SELECT 1 FROM information_schema.columns
             WHERE table_name = 'erdigma_stock_move_queue' AND column_name = 'stock_move_id'""")
        self.assertFalse(self.env.cr.fetchall())

    def test_tombstone_payload_is_json_contract(self):
        picking = self._make_picking(n_moves=3, confirm=False)
        ids = picking.move_ids.ids
        tombstones = self.Queue._build_tombstones(ids)
        self.assertEqual(sorted(tombstones), sorted(ids))
        for payload in tombstones.values():
            self.assertEqual(set(payload), TOMBSTONE_KEYS)
            self.assertEqual(json.loads(json.dumps(payload)), payload)
            self.assertTrue(re.match(DT_RE, payload['write_date']))
        self.assertEqual(self.Queue._build_tombstones([]), {})
        self.assertEqual(self.Queue._build_tombstones([999999999, 0, None]), {})


@tagged('post_install', '-at_install')
class TestQueueDisplayFields(SyncCommon):
    """Tanpa FK ke stock_move: stock_move_id dkk compute non-stored yang tetap
    bisa dicari/ditampilkan (list, form, search view, smart button picking)."""

    def test_computed_fields_follow_the_move_and_survive_deletion(self):
        picking = self._make_picking(confirm=False)
        move = picking.move_ids
        row = self._row(move)
        self.assertEqual(row.stock_move_id, move)
        self.assertEqual(row.picking_id, picking)
        self.assertEqual(row.picking_type_id, self.int_type)
        self.assertEqual(row.product_id, self.product)
        self.assertIn(picking.name, row.display_name)
        picking.unlink()
        row.invalidate_recordset()
        self.assertFalse(row.stock_move_id)
        self.assertFalse(row.picking_id)
        self.assertIn('dihapus', row.display_name)

    def test_search_by_computed_fields(self):
        picking = self._make_picking(n_moves=2, confirm=False)
        move_a, move_b = picking.move_ids.sorted('id')
        other = self._make_picking(self.out_type, self.stock_loc, self.customer_loc, confirm=False)
        rows = self._row(picking.move_ids | other.move_ids)
        Q = self.Queue
        mine = rows.filtered(lambda r: r.move_id in picking.move_ids.ids)
        theirs = rows - mine
        domain = [('move_id', 'in', rows.mapped('move_id'))]

        def found(extra):
            return Q.search(domain + extra)

        self.assertEqual(found([('stock_move_id', '=', move_a.id)]).move_id, move_a.id)
        self.assertEqual(found([('stock_move_id', 'in', [move_a.id, move_b.id])]), mine)
        self.assertEqual(
            sorted(found([('stock_move_id', '!=', move_a.id)]).mapped('move_id')),
            sorted(set(rows.mapped('move_id')) - {move_a.id}))
        self.assertEqual(found([('stock_move_id', 'ilike', picking.name)]), mine)
        self.assertEqual(found([('picking_id', '=', picking.id)]), mine)
        self.assertEqual(found([('picking_id', '=', other.id)]), theirs)
        self.assertEqual(found([('picking_id', 'ilike', other.name)]), theirs)
        self.assertEqual(found([('picking_id', '!=', picking.id)]), theirs)
        self.assertEqual(found([('picking_type_id', '=', self.out_type.id)]), theirs)
        self.assertEqual(found([('picking_type_id', 'ilike', self.int_type.name)]), mine)
        self.assertEqual(found([('product_id', '=', self.product.id)]), rows)
        self.assertEqual(found([('product_id.default_code', '=', 'SYN-001')]), rows)
        self.assertEqual(found([('picking_id.name', '=', picking.name)]), mine)
        self.assertEqual(found([('stock_move_id.picking_id', '=', picking.id)]), mine)
        self.assertEqual(found([('stock_move_id', '=', False)]), Q)
        self.assertEqual(found([('stock_move_id', '!=', False)]), rows)
        # baris yang move-nya dihapus: stock_move_id kosong
        other.unlink()
        self.assertEqual(found([('stock_move_id', '=', False)]), theirs)
        self.assertEqual(found([('stock_move_id', '!=', False)]), mine)

    def test_views_read_and_group_by_state(self):
        picking = self._make_picking(confirm=False)
        self._absorb()
        spec = {name: {'fields': {'display_name': {}}} for name in
                ('stock_move_id', 'picking_id', 'picking_type_id', 'product_id')}
        spec.update(state={}, move_id={})
        data = self.Queue.web_search_read([('picking_id', '=', picking.id)], spec, limit=10)
        self.assertEqual(data['length'], 1)
        record = data['records'][0]
        self.assertEqual(record['picking_id']['id'], picking.id)
        self.assertEqual(record['stock_move_id']['id'], picking.move_ids.id)
        self.assertEqual(record['product_id']['id'], self.product.id)
        groups = self.Queue._read_group([('picking_id', '=', picking.id)], ['state'], ['__count'])
        self.assertEqual(groups, [('pending', 1)])
        for view_type in ('list', 'form', 'search'):
            self.Queue.get_view(view_type=view_type)
        action = picking.action_view_erdigma_sync()
        self.assertEqual(len(self.Queue.search(action['domain'])), 1)
