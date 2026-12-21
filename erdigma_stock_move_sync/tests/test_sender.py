import json
from datetime import timedelta
from math import inf
from unittest.mock import patch

import requests
from psycopg2 import errors as pg_errors

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import (
    ENDPOINT, MODEL_PATH, POST, TOKEN, SyncCommon, _response, ok_response, posted_ids)

BACKOFF = [1, 5, 15, 60, 240]


class SenderCommon(SyncCommon):

    def setUp(self):
        super().setUp()
        self._configure()

    def _moves(self, n):
        """n move di antrean (pending, jatuh tempo), dalam satu picking draft."""
        picking = self._make_picking(n_moves=n, confirm=False)
        self._absorb()
        return picking.move_ids.sorted('id')

    def _rows(self, moves):
        return self.Queue.search([('move_id', 'in', moves.ids)], order='move_id')

    def _run(self, **post_kwargs):
        with patch(POST, **post_kwargs) as mocked:
            self.Queue._cron_send_queue()
        self.env.invalidate_all()
        return mocked


@tagged('post_install', '-at_install')
class TestSenderBasics(SenderCommon):

    def test_200_ok_marks_sent_and_stores_payload(self):
        move = self._moves(1)
        mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 1)
        row = self._rows(move)
        self.assertEqual(row.state, 'sent')
        self.assertEqual(row.attempt_count, 1)
        self.assertEqual(row.last_response_code, 200)
        self.assertTrue(row.sent_at)
        self.assertFalse(row.last_error)
        self.assertEqual(row.last_payload['id'], move.id)
        self.assertEqual(row.last_payload['product_uom_qty'], 10)
        self.assertEqual(
            fields.Datetime.to_string(row.last_sent_write_date), row.last_payload['write_date'])
        self.assertEqual(row.claimed_seq, row.dirty_seq)
        # sudah sent -> tidak dikirim lagi
        self.assertEqual(self._run(return_value=ok_response()).call_count, 0)

    def test_request_headers_url_and_body(self):
        move = self._moves(2)
        mocked = self._run(return_value=ok_response(2))
        args, kwargs = mocked.call_args
        self.assertEqual(args[0], ENDPOINT)
        self.assertNotIn('token', ENDPOINT)
        headers = kwargs['headers']
        self.assertEqual(headers['X-Odoo-Token'], TOKEN)
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertNotIn('Authorization', headers)
        self.assertEqual(kwargs['timeout'], 10)
        self.assertIs(kwargs['allow_redirects'], False)
        self.assertNotIn('params', kwargs)
        body = json.loads(kwargs['data'])
        self.assertIsInstance(body, list)
        self.assertEqual([item['id'] for item in body], move.ids)
        for item in body:
            self.assertIn('write_date', item)

    def test_200_without_ok_true_is_failed_with_backoff(self):
        move = self._moves(1)
        for text in ('<html>proxy</html>', json.dumps({'ok': False}), json.dumps({'saved': 1}), ''):
            row = self._rows(move)
            row.write({'state': 'pending', 'attempt_count': 0,
                       'next_attempt_at': fields.Datetime.now()})
            before = fields.Datetime.now()
            self._run(return_value=_response(200, text=text))
            row = self._rows(move)
            self.assertEqual(row.state, 'failed', text)
            self.assertIn('tanpa ok:true', row.last_error)
            self.assertGreaterEqual(row.next_attempt_at, before + timedelta(minutes=1))

    def test_2xx_other_than_200_is_not_accepted(self):
        move = self._moves(1)
        self._run(return_value=_response(204, text=''))
        self.assertEqual(self._rows(move).state, 'failed')

    def test_multiple_batches_per_run_until_queue_empty(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '2')
        moves = self._moves(5)
        mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 3)  # 2 + 2 + 1
        self.assertEqual(self._rows(moves).mapped('state'), ['sent'] * 5)

    def test_batch_split_by_payload_size(self):
        moves = self._moves(6)
        one = len(self.Queue._dump(self.Queue._build_payloads(moves.ids)[moves[0].id]))
        # muat paling banyak 2 payload per request (margin tipis)
        self.params.set_param('erdigma_stock_move_sync.max_payload_kb', '1')
        self.assertLess(one, 1024)
        per_request = max((1024 - 2) // (one + 1), 1)
        mocked = self._run(return_value=ok_response())
        self.assertGreater(mocked.call_count, 1)
        self.assertGreaterEqual(mocked.call_count, -(-6 // per_request))
        sent_ids = []
        for call in mocked.call_args_list:
            self.assertLessEqual(len(call.kwargs['data']), 1024)
            sent_ids += posted_ids(call)
        self.assertEqual(sorted(sent_ids), moves.ids)
        self.assertEqual(self._rows(moves).mapped('state'), ['sent'] * 6)

    def test_split_helper_respects_count_and_bytes(self):
        items = [(i, {'id': i, 'pad': 'x' * 100}) for i in range(10)]
        size = len(self.Queue._dump(items[0][1]))
        chunks = self.Queue._split_by_size(items, batch_size=4, max_bytes=10_000)
        self.assertEqual([len(c) for c in chunks], [4, 4, 2])
        chunks = self.Queue._split_by_size(items, batch_size=50, max_bytes=2 + 3 * size + 2)
        self.assertEqual([len(c) for c in chunks], [3, 3, 3, 1])
        for chunk in chunks:
            self.assertLessEqual(len(self.Queue._dump([p for _i, p in chunk])), 2 + 3 * size + 2)
        # satu item melewati batas: tetap dikirim sendirian
        chunks = self.Queue._split_by_size(items[:3], batch_size=50, max_bytes=10)
        self.assertEqual([len(c) for c in chunks], [1, 1, 1])

    def test_inactive_or_misconfigured_is_noop(self):
        move = self._moves(1)
        for key, value in (('active', 'False'), ('endpoint_url', ''), ('token', ''),
                           ('endpoint_url', 'ftp://x'),
                           ('endpoint_url', 'http://receiver.example.com/stock-move'),
                           ('endpoint_url', 'http://localhost.evil.com/x'),
                           ('endpoint_url', 'https://')):
            self._configure(**{key: value})
            self.assertEqual(self._run(return_value=ok_response()).call_count, 0, key)
            self.assertEqual(self._rows(move).state, 'pending')
            self._configure()

    def test_http_is_allowed_only_for_localhost(self):
        move = self._moves(1)
        for url in ('http://localhost:8069/api/x', 'http://127.0.0.1:9100/api/x'):
            self._configure(endpoint_url=url)
            row = self._rows(move)
            row.write({'state': 'pending', 'next_attempt_at': fields.Datetime.now()})
            self.assertEqual(self._run(return_value=ok_response()).call_count, 1, url)

    def test_company_filter_limits_rows(self):
        company_b = self.env['res.company'].create({'name': 'Sync Filter Co B'})
        moves = self._moves(2)
        key = 'erdigma_stock_move_sync.company_ids'
        self.params.set_param(key, str(company_b.id))
        self.assertEqual(self._run(return_value=ok_response()).call_count, 0)
        self.params.set_param(key, '%s,%s' % (company_b.id, moves.company_id.id))
        self.assertEqual(self._run(return_value=ok_response()).call_count, 1)
        self.assertEqual(self._rows(moves).mapped('state'), ['sent'] * 2)

    def test_cron_record_calls_sender(self):
        cron = self.env.ref('erdigma_stock_move_sync.ir_cron_send_stock_move_queue')
        self.assertTrue(cron.active)
        self.assertEqual(cron.interval_number, 1)
        self.assertEqual(cron.interval_type, 'minutes')
        self.assertIn('_cron_send_queue', cron.code)

    def test_run_stops_when_cron_time_is_over(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        moves = self._moves(3)

        def out_of_time(model, processed=0, remaining=None):
            model.env.flush_all()
            # waktu cron habis setelah batch pertama selesai diproses
            return 0.0 if processed else inf

        with patch.object(type(self.Queue), '_commit', out_of_time):
            mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(sorted(self._rows(moves).mapped('state')), ['pending', 'pending', 'sent'])

    def test_remaining_reported_to_commit_progress(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        self._moves(3)
        seen = []
        original = type(self.Queue)._commit

        def spy(model, processed=0, remaining=None):
            seen.append((processed, remaining))
            return original(model, processed, remaining)

        with patch.object(type(self.Queue), '_commit', spy):
            self._run(return_value=ok_response())
        self.assertIn((1, 2), seen)
        self.assertIn((1, 1), seen)
        self.assertIn((1, 0), seen)


@tagged('post_install', '-at_install')
class TestSenderErrors(SenderCommon):

    def test_400_bisects_to_single_bad_move_which_goes_dead(self):
        moves = self._moves(5)
        bad = moves[3]

        def post(url, **kwargs):
            ids = [item['id'] for item in json.loads(kwargs['data'])]
            if bad.id in ids:
                return _response(400, {'ok': False, 'error': 'move tanpa id bulat'})
            return ok_response(len(ids))

        mocked = self._run(side_effect=post)
        self.assertGreater(mocked.call_count, 2)
        rows = self._rows(moves)
        states = dict(zip(rows.mapped('move_id'), rows.mapped('state')))
        self.assertEqual(states[bad.id], 'dead')
        for move in moves - bad:
            self.assertEqual(states[move.id], 'sent', move.id)
        bad_row = self._rows(bad)
        self.assertEqual(bad_row.last_response_code, 400)
        self.assertIn('move tanpa id bulat', bad_row.last_error)

    def test_400_on_single_move_is_dead_without_retry(self):
        move = self._moves(1)
        mocked = self._run(return_value=_response(400, {'ok': False, 'error': 'body kosong'}))
        self.assertEqual(mocked.call_count, 1)
        row = self._rows(move)
        self.assertEqual(row.state, 'dead')
        self.assertIn('body kosong', row.last_error)
        self.assertEqual(self._run(return_value=ok_response()).call_count, 0)

    def test_413_splits_batch_then_succeeds(self):
        moves = self._moves(4)

        def post(url, **kwargs):
            ids = [item['id'] for item in json.loads(kwargs['data'])]
            if len(ids) > 2:
                return _response(413, text='too large')
            return ok_response(len(ids))

        mocked = self._run(side_effect=post)
        self.assertEqual(mocked.call_count, 3)  # 4 -> ditolak, lalu 2 + 2
        self.assertEqual(self._rows(moves).mapped('state'), ['sent'] * 4)

    def test_413_on_single_move_is_dead(self):
        move = self._moves(1)
        self._run(return_value=_response(413, text='too large'))
        row = self._rows(move)
        self.assertEqual(row.state, 'dead')
        self.assertEqual(row.last_response_code, 413)

    def test_404_stops_run_and_never_goes_dead(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        moves = self._moves(3)
        with self.assertLogs(MODEL_PATH, level='ERROR') as logs:
            mocked = self._run(return_value=_response(404, {'ok': False}))
        self.assertEqual(mocked.call_count, 1)  # run dihentikan
        self.assertNotIn(TOKEN, '\n'.join(logs.output))
        self.assertIn('404', '\n'.join(logs.output))
        rows = self._rows(moves)
        self.assertEqual(sorted(rows.mapped('state')), ['failed', 'pending', 'pending'])
        failed = rows.filtered(lambda r: r.state == 'failed')
        self.assertEqual(failed.last_response_code, 404)
        self.assertGreater(failed.next_attempt_at, fields.Datetime.now())
        # berapa kali pun 404 tetap failed (salah konfigurasi, bukan permanen per move);
        # baris pending digeser ke depan supaya yang diklaim selalu baris failed itu
        rows.filtered(lambda r: r.state == 'pending').write(
            {'next_attempt_at': fields.Datetime.now() + timedelta(days=1)})
        for _i in range(8):
            self._rows(moves).filtered(lambda r: r.state == 'failed').write(
                {'next_attempt_at': fields.Datetime.now()})
            with self.assertLogs(MODEL_PATH, level='ERROR'):
                mocked = self._run(return_value=_response(404, {'ok': False}))
            self.assertEqual(mocked.call_count, 1)
        self.assertNotIn('dead', self._rows(moves).mapped('state'))
        self.assertGreaterEqual(max(self._rows(moves).mapped('attempt_count')), 8)

    def test_5xx_backoff_levels_and_never_dead(self):
        self.params.set_param('erdigma_stock_move_sync.max_attempts', '3')
        move = self._moves(1)
        row = self._rows(move)
        # max_attempts=3: tingkat backoff berhenti naik di 15 menit
        expected = [1, 5, 15, 15, 15, 15]
        for attempt, minutes in enumerate(expected, start=1):
            row.write({'next_attempt_at': fields.Datetime.now() - timedelta(seconds=5)})
            before = fields.Datetime.now()
            self._run(return_value=_response(503, text='down'))
            row = self._rows(move)
            after = fields.Datetime.now()
            self.assertEqual(row.state, 'failed', attempt)
            self.assertEqual(row.attempt_count, attempt)
            self.assertIn('HTTP 503', row.last_error)
            self.assertGreaterEqual(row.next_attempt_at, before + timedelta(minutes=minutes))
            # backoff + jitter positif (maks 10%)
            self.assertLessEqual(
                row.next_attempt_at, after + timedelta(minutes=minutes * 1.1, seconds=1))

    def test_5xx_full_backoff_ladder_caps_at_240_and_never_dead(self):
        self.params.set_param('erdigma_stock_move_sync.max_attempts', '6')
        move = self._moves(1)
        row = self._rows(move)
        for attempt in range(1, 11):
            row.write({'next_attempt_at': fields.Datetime.now() - timedelta(seconds=5)})
            before = fields.Datetime.now()
            self._run(return_value=_response(500, text='boom'))
            row = self._rows(move)
            minutes = BACKOFF[min(attempt, len(BACKOFF)) - 1]
            self.assertEqual(row.state, 'failed', attempt)
            self.assertGreaterEqual(row.next_attempt_at, before + timedelta(minutes=minutes))
            self.assertLessEqual(
                row.next_attempt_at,
                fields.Datetime.now() + timedelta(minutes=minutes * 1.1, seconds=1))
        self.assertEqual(row.attempt_count, 10)

    def test_transient_codes_are_failed_not_dead(self):
        move = self._moves(1)
        for code in (500, 502, 503, 504, 408, 429, 301, 302, 307):
            row = self._rows(move)
            row.write({'state': 'pending', 'attempt_count': 0,
                       'next_attempt_at': fields.Datetime.now()})
            self._run(return_value=_response(code, text='x'))
            row = self._rows(move)
            self.assertEqual(row.state, 'failed', code)
            self.assertEqual(row.last_response_code, code)

    def test_other_4xx_on_single_move_is_dead(self):
        move = self._moves(1)
        for code in (409, 410, 422):
            row = self._rows(move)
            row.write({'state': 'pending', 'attempt_count': 0,
                       'next_attempt_at': fields.Datetime.now()})
            self._run(return_value=_response(code, text='bad'))
            self.assertEqual(self._rows(move).state, 'dead', code)

    def test_redirect_is_not_followed(self):
        move = self._moves(1)
        mocked = self._run(return_value=_response(302, text=''))
        self.assertIs(mocked.call_args.kwargs['allow_redirects'], False)
        self.assertEqual(self._rows(move).state, 'failed')

    def test_failed_not_sent_before_next_attempt(self):
        move = self._moves(1)
        self._run(return_value=_response(503))
        self.assertEqual(self._rows(move).state, 'failed')
        self.assertEqual(self._run(return_value=ok_response()).call_count, 0)

    def test_timeout_and_connection_error_are_failed(self):
        move = self._moves(1)
        before = fields.Datetime.now()
        self._run(side_effect=requests.Timeout('timed out'))
        row = self._rows(move)
        self.assertEqual(row.state, 'failed')
        self.assertEqual(row.last_response_code, 0)
        self.assertIn('Timeout', row.last_error)
        self.assertGreaterEqual(row.next_attempt_at, before + timedelta(minutes=1))
        row.write({'next_attempt_at': fields.Datetime.now()})
        self._run(side_effect=requests.ConnectionError('refused'))
        self.assertEqual(self._rows(move).state, 'failed')
        self.assertEqual(self._rows(move).attempt_count, 2)

    def test_circuit_breaker_stops_after_3_network_failures(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        moves = self._moves(6)
        mocked = self._run(side_effect=requests.ConnectionError('down'))
        self.assertEqual(mocked.call_count, 3)
        states = sorted(self._rows(moves).mapped('state'))
        self.assertEqual(states, ['failed'] * 3 + ['pending'] * 3)

    def test_circuit_breaker_resets_on_http_response(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        moves = self._moves(6)
        timeout = requests.Timeout('t')
        mocked = self._run(side_effect=[
            timeout, timeout, ok_response(), timeout, timeout, ok_response()])
        self.assertEqual(mocked.call_count, 6)
        self.assertEqual(
            self._rows(moves).mapped('state'),
            ['failed', 'failed', 'sent', 'failed', 'failed', 'sent'])
        self.assertFalse(self.Queue._get_sync_config()['paused_until'])

    def test_token_never_in_last_error_or_logs(self):
        move = self._moves(1)
        self._run(side_effect=requests.ConnectionError('failed with %s' % TOKEN))
        row = self._rows(move)
        self.assertNotIn(TOKEN, row.last_error)
        self.assertIn('***', row.last_error)
        row.write({'next_attempt_at': fields.Datetime.now()})
        self._run(return_value=_response(500, text='echo %s' % TOKEN))
        self.assertNotIn(TOKEN, self._rows(move).last_error)
        row.write({'next_attempt_at': fields.Datetime.now()})
        self._run(return_value=_response(200, text='{"ok": false, "echo": "%s"}' % TOKEN))
        self.assertNotIn(TOKEN, self._rows(move).last_error)
        # exception tak terduga: log + last_error bersih
        row.write({'next_attempt_at': fields.Datetime.now()})
        with self.assertLogs(MODEL_PATH, level='WARNING') as logs:
            self._run(side_effect=RuntimeError('boom %s' % TOKEN))
        self.assertNotIn(TOKEN, '\n'.join(logs.output))
        self.assertNotIn(TOKEN, self._rows(move).last_error)

    def test_unexpected_exception_while_building_is_failed_not_dead(self):
        move = self._moves(1)
        with patch.object(type(self.Queue), '_build_payloads',
                          side_effect=RuntimeError('boom %s' % TOKEN)), \
                self.assertLogs(MODEL_PATH, level='ERROR') as logs, \
                patch(POST) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 0)
        self.assertNotIn(TOKEN, '\n'.join(logs.output))
        self.env.invalidate_all()
        row = self._rows(move)
        self.assertEqual(row.state, 'failed')
        self.assertEqual(row.attempt_count, 1)
        self.assertNotIn(TOKEN, row.last_error)

    def test_nul_byte_in_body_or_exception_does_not_break_cron(self):
        move = self._moves(1)
        self._run(return_value=_response(500, text='bad\x00body'))
        self.assertEqual(self._rows(move).state, 'failed')
        self._rows(move).write({'next_attempt_at': fields.Datetime.now()})
        self._run(side_effect=requests.ConnectionError('x\x00y'))
        row = self._rows(move)
        self.assertEqual(row.state, 'failed')
        self.assertEqual(row.attempt_count, 2)
        self.assertNotIn('\x00', row.last_error)


@tagged('post_install', '-at_install')
class TestSenderConcurrency(SenderCommon):

    def test_change_during_in_flight_returns_row_to_pending(self):
        move = self._moves(1)
        config = self.Queue._get_sync_config()
        claimed = self.Queue._claim_batch(config)
        self.assertEqual(claimed.state, 'in_flight')

        def post(url, **kwargs):
            # move berubah SELAMA pengiriman (transaksi lain)
            move.product_uom_qty = 99
            self.env.flush_all()
            return ok_response()

        run = self.Queue._new_run()
        with patch(POST, side_effect=post):
            self.Queue._process_batch(claimed, config, run)
        # hasil dicatat dulu (sent), lalu cron menyerap dirty log: sent -> pending
        self._absorb()
        row = self._rows(move)
        self.assertEqual(row.state, 'pending')
        self.assertGreater(row.dirty_seq, row.claimed_seq)
        self.assertEqual(row.attempt_count, 0)
        self.assertEqual(row.last_response_code, 200)
        self.assertLessEqual(row.next_attempt_at, fields.Datetime.now())
        # run berikutnya mengirim state terbaru
        mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(json.loads(mocked.call_args.kwargs['data'])[0]['product_uom_qty'], 99)
        row = self._rows(move)
        self.assertEqual(row.state, 'sent')
        self.assertEqual(row.claimed_seq, row.dirty_seq)

    def test_change_during_flight_inside_cron_run_is_resent_in_same_run(self):
        move = self._moves(1)
        calls = []

        def post(url, **kwargs):
            calls.append(json.loads(kwargs['data'])[0]['product_uom_qty'])
            if len(calls) == 1:
                move.product_uom_qty = 99
                self.env.flush_all()
            return ok_response()

        self._run(side_effect=post)
        self.assertEqual(calls, [10, 99])
        row = self._rows(move)
        self.assertEqual(row.state, 'sent')
        self.assertEqual(row.last_payload['product_uom_qty'], 99)

    def test_failure_during_change_keeps_backoff(self):
        move = self._moves(1)

        def post(url, **kwargs):
            move.product_uom_qty = 98
            self.env.flush_all()
            return _response(503)

        self._run(side_effect=post)
        row = self._rows(move)
        self.assertEqual(row.state, 'failed')
        self.assertGreater(row.next_attempt_at, fields.Datetime.now())

    def test_stale_in_flight_is_recovered_fresh_in_flight_is_not(self):
        stale_move, fresh_move = self._moves(2)
        stale, fresh = self._rows(stale_move), self._rows(fresh_move)
        now = fields.Datetime.now()
        stale.write({'state': 'in_flight', 'claimed_seq': 1,
                     'last_attempt_at': now - timedelta(minutes=11)})
        fresh.write({'state': 'in_flight', 'claimed_seq': 1,
                     'last_attempt_at': now - timedelta(minutes=1)})
        mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(posted_ids(mocked.call_args), [stale_move.id])
        self.assertEqual(self._rows(stale_move).state, 'sent')
        self.assertEqual(self._rows(fresh_move).state, 'in_flight')

    def test_claim_marks_in_flight_with_claimed_seq_and_skips_locked(self):
        moves = self._moves(3)
        config = self.Queue._get_sync_config()
        claimed = self.Queue._claim_batch(config)
        self.assertEqual(claimed.mapped('move_id'), moves.ids)
        for row in claimed:
            self.assertEqual(row.state, 'in_flight')
            self.assertEqual(row.claimed_seq, row.dirty_seq)
        # klaim kedua tidak mengambil baris yang sudah in_flight
        self.assertFalse(self.Queue._claim_batch(config))

    def test_claim_never_exceeds_batch_size(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '2')
        moves = self._moves(5)
        config = self.Queue._get_sync_config()
        first = self.Queue._claim_batch(config)
        self.assertEqual(len(first), 2)
        second = self.Queue._claim_batch(config)
        self.assertEqual(len(second), 2)
        third = self.Queue._claim_batch(config)
        self.assertEqual(len(third), 1)
        self.assertEqual(sorted((first | second | third).mapped('move_id')), moves.ids)

    def test_finalize_ignores_rows_no_longer_in_flight(self):
        move = self._moves(1)
        config = self.Queue._get_sync_config()
        claimed = self.Queue._claim_batch(config)
        claimed.write({'state': 'pending'})  # dipulihkan worker lain
        self.Queue._finalize(claimed, {claimed.id: {
            'outcome': 'sent', 'code': 200, 'payload': {'write_date': '2026-01-01 00:00:00'}}}, config)
        self.assertEqual(self._rows(move).state, 'pending')

    # -- ketahanan terhadap serialization failure / deadlock ---------------
    def _claimed_with_results(self, n=1):
        moves = self._moves(n)
        config = self.Queue._get_sync_config()
        claimed = self.Queue._claim_batch(config)
        results = {rec.id: {
            'outcome': 'sent', 'code': 200,
            'payload': {'write_date': '2026-01-01 00:00:00'}} for rec in claimed}
        return moves, config, claimed, results

    def _fail_first_calls(self, name, times, exc_class):
        """Patch method model: lempar ``exc_class`` ``times`` kali, lalu asli."""
        original = getattr(type(self.Queue), name)
        calls = []

        def flaky(this, *args, **kwargs):
            calls.append(1)
            if len(calls) <= times:
                raise exc_class()
            return original(this, *args, **kwargs)

        return patch.object(type(self.Queue), name, flaky), calls

    def test_finalize_retries_after_serialization_failure(self):
        moves, config, claimed, results = self._claimed_with_results(2)
        flaky, calls = self._fail_first_calls(
            '_finalize_once', 1, pg_errors.SerializationFailure)
        with flaky, patch(MODEL_PATH + '.time.sleep') as sleep:
            self.Queue._finalize(claimed, results, config)
        self.assertEqual(len(calls), 2)
        sleep.assert_called_once()
        self.env.invalidate_all()
        self.assertEqual(self._rows(moves).mapped('state'), ['sent', 'sent'])
        self.assertEqual(self._rows(moves).mapped('last_response_code'), [200, 200])

    def test_finalize_retries_after_deadlock(self):
        move, config, claimed, results = self._claimed_with_results()
        flaky, calls = self._fail_first_calls('_finalize_once', 2, pg_errors.DeadlockDetected)
        with flaky, patch(MODEL_PATH + '.time.sleep') as sleep:
            self.Queue._finalize(claimed, results, config)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.call_count, 2)
        self.env.invalidate_all()
        self.assertEqual(self._rows(move).state, 'sent')

    def test_finalize_gives_up_without_raising_and_leaves_in_flight(self):
        move, config, claimed, results = self._claimed_with_results()
        flaky, calls = self._fail_first_calls(
            '_finalize_once', 99, pg_errors.SerializationFailure)
        with flaky, patch(MODEL_PATH + '.time.sleep'), \
                self.assertLogs(MODEL_PATH, 'WARNING') as logs:
            self.Queue._finalize(claimed, results, config)  # tidak melempar
        self.assertEqual(len(calls), 4)
        self.assertTrue(any('tidak tercatat' in line for line in logs.output))
        self.env.invalidate_all()
        self.assertEqual(self._rows(move).state, 'in_flight')

    def test_finalize_retries_rows_skipped_because_locked(self):
        """Baris yang dikunci transaksi user dilewati lalu dicoba lagi."""
        moves, config, claimed, results = self._claimed_with_results(2)
        original = type(self.Queue)._finalize_once
        calls = []

        def locked_first(this, ids, res, cfg):
            calls.append(list(ids))
            if len(calls) == 1:
                return set(ids)  # semua terkunci: tidak ada yang tercatat
            return original(this, ids, res, cfg)

        with patch.object(type(self.Queue), '_finalize_once', locked_first), \
                patch(MODEL_PATH + '.time.sleep'):
            self.Queue._finalize(claimed, results, config)
        self.assertEqual(calls, [claimed.ids, claimed.ids])
        self.env.invalidate_all()
        self.assertEqual(self._rows(moves).mapped('state'), ['sent', 'sent'])

    def test_finalize_only_skipped_rows_are_retried(self):
        moves, config, claimed, results = self._claimed_with_results(2)
        original = type(self.Queue)._finalize_once
        calls = []

        def partial(this, ids, res, cfg):
            calls.append(list(ids))
            if len(calls) == 1:
                done = original(this, ids[:1], res, cfg)  # hanya baris pertama
                return set(ids[1:]) | done
            return original(this, ids, res, cfg)

        with patch.object(type(self.Queue), '_finalize_once', partial), \
                patch(MODEL_PATH + '.time.sleep'):
            self.Queue._finalize(claimed, results, config)
        self.assertEqual(calls, [claimed.ids, claimed.ids[1:]])
        self.env.invalidate_all()
        self.assertEqual(self._rows(moves).mapped('state'), ['sent', 'sent'])

    def test_finalize_change_during_flight_still_pending_after_retry(self):
        move, config, claimed, results = self._claimed_with_results()
        move.product_uom_qty = 77  # move berubah selama in_flight
        self._absorb()  # dirty log diserap: in_flight hanya dirty_seq naik
        flaky, _calls = self._fail_first_calls(
            '_finalize_once', 1, pg_errors.SerializationFailure)
        with flaky, patch(MODEL_PATH + '.time.sleep'):
            self.Queue._finalize(claimed, results, config)
        self.env.invalidate_all()
        row = self._rows(move)
        self.assertEqual(row.state, 'pending')
        self.assertGreater(row.dirty_seq, row.claimed_seq)

    def test_claim_retries_after_serialization_failure(self):
        moves = self._moves(2)
        config = self.Queue._get_sync_config()
        flaky, calls = self._fail_first_calls('_claim_once', 1, pg_errors.SerializationFailure)
        with flaky, patch(MODEL_PATH + '.time.sleep'):
            claimed = self.Queue._claim_batch(config)
        self.assertEqual(len(calls), 2)
        self.assertEqual(claimed.mapped('move_id'), moves.ids)
        self.assertEqual(claimed.mapped('state'), ['in_flight', 'in_flight'])

    def test_claim_gives_up_with_empty_result_not_exception(self):
        self._moves(1)
        config = self.Queue._get_sync_config()
        flaky, _calls = self._fail_first_calls('_claim_once', 99, pg_errors.DeadlockDetected)
        with flaky, patch(MODEL_PATH + '.time.sleep'), self.assertLogs(MODEL_PATH, 'WARNING'):
            claimed = self.Queue._claim_batch(config)
        self.assertFalse(claimed)

    def test_cron_run_survives_finalize_giving_up(self):
        """Hasil tidak tercatat -> run tidak melempar; run berikutnya jalan."""
        move = self._moves(1)
        flaky, _calls = self._fail_first_calls(
            '_finalize_once', 99, pg_errors.SerializationFailure)
        with flaky, patch(MODEL_PATH + '.time.sleep'):
            self._run(return_value=ok_response())  # tidak melempar
        self.assertEqual(self._rows(move).state, 'in_flight')
        # pemulihan in_flight lama, lalu run berikutnya mengirim lagi
        self._rows(move).write({
            'last_attempt_at': fields.Datetime.now() - timedelta(minutes=11)})
        mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(self._rows(move).state, 'sent')

    def test_move_deleted_without_hook_goes_dead_with_message_and_no_http(self):
        """Dihapus lewat jalur tanpa hook (cascade SQL): tidak ada tombstone, jadi dead."""
        keep, gone = self._moves(2)
        gone_id = gone.id
        self.env.flush_all()
        self.env.cr.execute("DELETE FROM stock_move WHERE id = %s", [gone_id])
        self.env.invalidate_all()
        mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 1)
        self.assertEqual(posted_ids(mocked.call_args), [keep.id])
        row = self.Queue.search([('move_id', '=', gone_id)])
        self.assertEqual(row.state, 'dead')
        self.assertEqual(row.last_error, 'move sudah dihapus')
        self.assertEqual(self._rows(keep).state, 'sent')


@tagged('post_install', '-at_install')
class TestQueueActions(SenderCommon):

    def test_resend_and_mark_dead(self):
        move = self._moves(1)
        self._run(return_value=_response(500))
        row = self._rows(move)
        self.assertEqual(row.state, 'failed')
        row.action_mark_dead()
        self.assertEqual(row.state, 'dead')
        row.action_resend()
        self.assertEqual(row.state, 'pending')
        self.assertEqual(row.attempt_count, 0)
        self.assertLessEqual(row.next_attempt_at, fields.Datetime.now())
        mocked = self._run(return_value=ok_response())
        self.assertEqual(mocked.call_count, 1)
        row = self._rows(move)
        self.assertEqual(row.state, 'sent')
        with self.assertRaises(UserError):
            row.action_resend()
        with self.assertRaises(UserError):
            row.action_mark_dead()

    def test_mass_resend_only_touches_failed_or_dead(self):
        moves = self._moves(3)
        rows = self._rows(moves)
        rows[0].write({'state': 'failed', 'attempt_count': 4})
        rows[1].write({'state': 'dead', 'attempt_count': 1})
        rows[2].write({'state': 'sent'})
        rows.action_resend()
        self.assertEqual(rows.mapped('state'), ['pending', 'pending', 'sent'])
