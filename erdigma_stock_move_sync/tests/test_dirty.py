import json
import time
from datetime import timedelta
from unittest.mock import patch

from psycopg2 import errors as pg_errors

from odoo import fields
from odoo.tests import tagged

from .common import MODEL_PATH, POST, SyncCommon, ok_response

DIRTY = 'erdigma_stock_move_dirty'
QUEUE = 'erdigma_stock_move_queue'


class DirtyCommon(SyncCommon):

    def _statements(self, func):
        """Semua statement SQL (teks) yang dijalankan ``func``."""
        statements = []
        original = self.env.cr.execute

        def spy(query, *args, **kwargs):
            statements.append(str(getattr(query, 'code', query)))
            return original(query, *args, **kwargs)

        with patch.object(self.env.cr, 'execute', spy):
            func()
        return statements

    def _queue_count(self):
        self.env.flush_all()
        self.env.cr.execute("SELECT COUNT(*) FROM " + QUEUE)
        return self.env.cr.fetchone()[0]


@tagged('post_install', '-at_install')
class TestDirtyAppendOnly(DirtyCommon):
    """Jalur transaksi user: hanya INSERT ke dirty log."""

    def test_hooks_only_insert_into_dirty_log_and_never_touch_queue(self):
        picking = self._make_picking(n_moves=3, confirm=False)
        move = picking.move_ids
        self._clear_queue()

        def change():
            move.write({'product_uom_qty': 5})
            picking.action_confirm()
            picking.action_assign()
            move.move_line_ids.write({'quantity': 2})
            self.env.flush_all()

        statements = self._statements(change)
        touching_queue = [q for q in statements if QUEUE in q]
        self.assertFalse(touching_queue, touching_queue)
        dirty = [q for q in statements if DIRTY in q]
        self.assertTrue(dirty)
        for query in dirty:
            self.assertTrue(query.lstrip().startswith('INSERT INTO'), query)
        for query in statements:
            if DIRTY in query or 'FROM stock_move m' in query:
                self.assertNotIn('FOR UPDATE', query)
                self.assertNotIn('FOR NO KEY UPDATE', query)
        # antrean masih kosong; baru terisi setelah diserap
        self.assertEqual(self._queue_count(), 0)
        self.assertGreater(self._dirty_count(move), 0)
        self._absorb()
        self.assertEqual(self.Queue.search_count([('move_id', 'in', move.ids)]), 3)

    def test_enqueue_is_one_bulk_insert_statement_without_locks(self):
        picking = self._make_picking(n_moves=4, confirm=False)
        ids = picking.move_ids.ids
        self._clear_queue()
        statements = self._statements(lambda: self.Queue._enqueue_moves(ids))
        self.assertEqual(len(statements), 1, statements)
        self.assertIn('INSERT INTO "%s"' % DIRTY, statements[0])
        self.assertNotIn(QUEUE, statements[0])
        self.assertNotIn('FOR ', statements[0])
        self.assertEqual(self._dirty_count(), 4)

    def test_enqueue_ignores_missing_moves_and_junk_ids(self):
        picking = self._make_picking(confirm=False)
        self._clear_queue()
        self.Queue._enqueue_moves([picking.move_ids.id, 999999999, 0, None, 'x', True])
        self.assertEqual(self._dirty_count(), 1)

    def test_dirty_row_never_updated_by_hooks(self):
        move = self._make_picking(confirm=False).move_ids
        self.env.cr.execute("SELECT id, create_date FROM %s WHERE move_id = %%s" % DIRTY, [move.id])
        before = self.env.cr.fetchall()
        move.product_uom_qty = 6
        self.env.flush_all()
        self.env.cr.execute("SELECT id, create_date FROM %s WHERE move_id = %%s ORDER BY id" % DIRTY, [move.id])
        after = self.env.cr.fetchall()
        self.assertEqual(after[:len(before)], before)
        self.assertGreater(len(after), len(before))

    def test_unrelated_write_adds_no_dirty_row(self):
        move = self._make_picking(confirm=False).move_ids
        self._clear_queue()
        move.date_deadline = fields.Datetime.now() + timedelta(days=3)
        self.env.flush_all()
        self.assertEqual(self._dirty_count(move), 0)

    def test_picking_status_counts_queue_only_until_absorbed(self):
        """Badge picking dihitung dari antrean: jeda <= 1 run cron."""
        picking = self._make_picking(confirm=False)
        self._clear_queue()
        picking.move_ids.product_uom_qty = 4
        self.env.flush_all()
        picking.invalidate_recordset()
        self.assertEqual(picking.erdigma_sync_count, 0)
        self._absorb()
        picking.invalidate_recordset()
        self.assertEqual(picking.erdigma_sync_count, 1)
        self.assertEqual(picking.erdigma_sync_state, 'pending')


@tagged('post_install', '-at_install')
class TestAbsorb(DirtyCommon):
    """Penyerapan dirty log -> antrean (satu baris per move)."""

    def _fresh_move(self):
        move = self._make_picking(confirm=False).move_ids
        self._clear_queue()
        return move

    def _dirty_n(self, move, n):
        for _i in range(n):
            self.Queue._enqueue_moves(move.ids)

    def test_absorb_empties_dirty_and_creates_one_row_per_move(self):
        picking = self._make_picking(n_moves=3, confirm=False)
        moves = picking.move_ids.sorted('id')
        self._clear_queue()
        for _i in range(3):
            self.Queue._enqueue_moves(moves.ids)
        self.assertEqual(self._dirty_count(), 9)
        self.assertEqual(self._absorb(), 3)
        self.assertEqual(self._dirty_count(), 0)
        rows = self.Queue.search([('move_id', 'in', moves.ids)], order='move_id')
        self.assertEqual(rows.mapped('move_id'), moves.ids)
        for row in rows:
            self.assertEqual(row.state, 'pending')
            self.assertEqual(row.dirty_seq, 3)
            self.assertEqual(row.claimed_seq, 0)
            self.assertEqual(row.attempt_count, 0)
            self.assertEqual(row.stock_move_id.id, row.move_id)
            self.assertEqual(row.company_id, self.env.company)
        self.assertEqual(self._absorb(), 0)  # log kosong: no-op

    def test_sent_becomes_pending_due_now(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)
        row = self._row(move)
        row.write({'state': 'sent', 'attempt_count': 2,
                   'next_attempt_at': fields.Datetime.now() + timedelta(days=1)})
        seq = row.dirty_seq
        self._dirty_n(move, 2)
        row = self._settle(row)
        self.assertEqual(row.state, 'pending')
        self.assertEqual(row.attempt_count, 0)
        self.assertLessEqual(row.next_attempt_at, fields.Datetime.now())
        self.assertEqual(row.dirty_seq, seq + 2)

    def test_failed_keeps_backoff(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)
        row = self._row(move)
        later = fields.Datetime.now() + timedelta(minutes=60)
        row.write({'state': 'failed', 'attempt_count': 3, 'next_attempt_at': later})
        seq = row.dirty_seq
        self._dirty_n(move, 3)
        row = self._settle(row)
        self.assertEqual(row.state, 'failed')
        self.assertEqual(row.attempt_count, 3)
        self.assertEqual(row.next_attempt_at, later)
        self.assertEqual(row.dirty_seq, seq + 3)

    def test_dead_stays_dead(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)
        row = self._row(move)
        row.write({'state': 'dead'})
        seq = row.dirty_seq
        self._dirty_n(move, 1)
        row = self._settle(row)
        self.assertEqual(row.state, 'dead')
        self.assertEqual(row.dirty_seq, seq + 1)

    def test_in_flight_bumps_dirty_seq_then_pending_on_finalize(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)
        self._absorb()
        self._configure()
        config = self.Queue._get_sync_config()
        claimed = self.Queue._claim_batch(config)
        self.assertEqual(claimed.state, 'in_flight')
        self.assertEqual(claimed.claimed_seq, claimed.dirty_seq)
        claimed_seq = claimed.claimed_seq
        self._dirty_n(move, 1)  # move berubah selama pengiriman
        row = self._settle(claimed)
        self.assertEqual(row.state, 'in_flight')
        self.assertEqual(row.claimed_seq, claimed_seq)
        self.assertEqual(row.dirty_seq, claimed_seq + 1)
        self.Queue._finalize(claimed, {claimed.id: {
            'outcome': 'sent', 'code': 200,
            'payload': {'write_date': '2026-01-01 00:00:00'}}}, config)
        self.env.invalidate_all()
        self.assertEqual(row.state, 'pending')
        self.assertEqual(row.attempt_count, 0)

    def test_company_id_comes_from_move(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)
        self.assertEqual(self._row(move).company_id, move.company_id)

    def test_deleted_move_is_absorbed_with_null_stock_move(self):
        move = self._fresh_move()
        move_id = move.id
        self._dirty_n(move, 1)
        move.unlink()
        self._absorb()
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertEqual(len(row), 1)
        self.assertFalse(row.stock_move_id)
        self.assertEqual(row.company_id, self.env.company)

    def test_chunking_absorbs_everything_in_several_transactions(self):
        picking = self._make_picking(n_moves=5, confirm=False)
        moves = picking.move_ids.sorted('id')
        self._clear_queue()
        for _i in range(2):
            self.Queue._enqueue_moves(moves.ids)
        self.assertEqual(self._dirty_count(), 10)
        original = type(self.Queue)._absorb_once
        limits, results = [], []

        def spy(model, limit):
            limits.append(limit)
            res = original(model, limit)
            results.append(res)
            return res

        with patch(MODEL_PATH + '.ABSORB_CHUNK_SIZE', 3), \
                patch.object(type(self.Queue), '_absorb_once', spy):
            self.env.flush_all()
            self.Queue._absorb_dirty()
        self.env.invalidate_all()
        # 10 baris dirty, chunk 3: tiga chunk penuh, satu sisa, satu pemeriksaan kosong
        self.assertEqual(limits, [3] * 5)
        self.assertEqual(results, [3, 3, 3, 1, 0])
        self.assertEqual(self._dirty_count(), 0)
        rows = self.Queue.search([('move_id', 'in', moves.ids)], order='move_id')
        self.assertEqual(rows.mapped('move_id'), moves.ids)
        self.assertEqual(rows.mapped('dirty_seq'), [2] * 5)  # total tetap benar lintas chunk

    def test_absorb_stops_at_deadline(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)
        self.env.flush_all()
        self.assertEqual(self.Queue._absorb_dirty(deadline=time.monotonic() - 1), 0)
        self.assertEqual(self._dirty_count(), 1)

    def test_absorb_retries_after_serialization_failure(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)
        original = type(self.Queue)._absorb_once
        calls = []

        def flaky(model, limit):
            calls.append(1)
            if len(calls) == 1:
                raise pg_errors.SerializationFailure()
            return original(model, limit)

        with patch.object(type(self.Queue), '_absorb_once', flaky), \
                patch(MODEL_PATH + '.time.sleep'):
            self.env.flush_all()
            self.Queue._absorb_dirty()
        self.env.invalidate_all()
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(len(self._row(move)), 1)
        self.assertEqual(self._dirty_count(), 0)

    def test_absorb_gives_up_without_raising(self):
        move = self._fresh_move()
        self._dirty_n(move, 1)

        def always(model, limit):
            raise pg_errors.DeadlockDetected()

        with patch.object(type(self.Queue), '_absorb_once', always), \
                patch(MODEL_PATH + '.time.sleep'), self.assertLogs(MODEL_PATH, 'WARNING'):
            self.env.flush_all()
            self.assertEqual(self.Queue._absorb_dirty(), 0)
        self.assertEqual(self._dirty_count(), 1)  # tetap di log, diserap run berikutnya


@tagged('post_install', '-at_install')
class TestCronAbsorbs(DirtyCommon):

    def test_cron_absorbs_even_when_sending_is_inactive(self):
        move = self._make_picking(confirm=False).move_ids
        self.assertFalse(self.Queue._get_sync_config()['active'])
        self.assertGreater(self._dirty_count(move), 0)
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 0)
        self.assertEqual(self._dirty_count(), 0)
        self.env.invalidate_all()
        row = self.Queue.search([('move_id', '=', move.id)])
        self.assertEqual(len(row), 1)
        self.assertEqual(row.state, 'pending')

    def test_cron_absorbs_with_missing_token_too(self):
        self._configure(token='')
        move = self._make_picking(confirm=False).move_ids
        self.Queue._cron_send_queue()
        self.assertEqual(self._dirty_count(), 0)
        self.assertEqual(len(self._row(move)), 1)

    def test_cron_absorbs_then_sends_in_one_run(self):
        self._configure()
        move = self._make_picking(confirm=False).move_ids
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 1)
        self.env.invalidate_all()
        self.assertEqual(self.Queue.search([('move_id', '=', move.id)]).state, 'sent')

    def test_force_enqueue_revives_dead_while_dirty_pending(self):
        """Kirim ulang / backfill: force menang atas dead walau ada dirty log."""
        move = self._make_picking(confirm=False).move_ids
        row = self._row(move)
        row.write({'state': 'dead', 'attempt_count': 2})
        self.Queue._enqueue_moves(move.ids)
        self.Queue._force_enqueue_moves(move.ids)
        self.env.invalidate_all()
        self.assertEqual(row.state, 'pending')
        self.assertEqual(row.attempt_count, 0)
        self._absorb()
        self.assertEqual(row.state, 'pending')

    def test_sent_move_deleted_sends_tombstone(self):
        """Move yang sudah `sent` lalu dihapus: tombstone (state cancel) dikirim
        sebagai upsert biasa, barisnya `sent` lagi (bukan dead). Rincian payload
        ada di test_tombstone."""
        self._configure()
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 1)
        self.env.invalidate_all()
        row = self.Queue.search([('move_id', '=', move_id)])
        self.assertEqual(row.state, 'sent')
        move.picking_id.unlink()  # picking draft: moves ikut terhapus
        self.assertFalse(self.env['stock.move'].browse(move_id).exists())
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(json.loads(mocked.call_args.kwargs['data'])[0]['state'], 'cancel')
        self.env.invalidate_all()
        self.assertEqual(row.state, 'sent')
        self.assertFalse(row.stock_move_id)
