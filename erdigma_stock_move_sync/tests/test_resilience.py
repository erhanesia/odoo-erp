import json
import time
from datetime import timedelta
from math import inf
from unittest.mock import patch

import requests

from odoo import fields
from odoo.tests import tagged

from .common import MODEL_PATH, POST, TOKEN, _response, ok_response
from .test_sender import SenderCommon

PAUSED = 'erdigma_stock_move_sync.paused_until'


class RunnerSim:
    """Meniru ``ir.cron._run_job`` Odoo 19: memanggil callback lagi (maks 10x,
    ``cron_end_time`` sama untuk seluruh trigger) selama ia melaporkan
    ``remaining > 0``; tanpa laporan atau ``remaining == 0`` berarti selesai.
    Sebuah batch dianggap menghabiskan jatah 10 detik (``_commit_progress``
    mengembalikan 0), seperti saat Erdigma timeout, jadi tiap callback
    memproses SATU batch lalu runner memanggil lagi.
    Mengembalikan (jumlah callback, jumlah request, remaining terakhir)."""

    def __init__(self, test):
        self.test = test

    def trigger(self, **post_kwargs):
        reported = []

        def spy(model, processed=0, remaining=None):
            reported.append(remaining)
            model.env.flush_all()
            return 0.0 if processed else inf

        cron_end = time.monotonic() + 10
        queue = self.test.Queue.with_context(cron_end_time=cron_end)
        callbacks = 0
        with patch.object(type(self.test.Queue), '_commit', spy), \
                patch(POST, **post_kwargs) as mocked:
            for _i in range(10):
                reported.clear()
                queue._cron_send_queue()
                callbacks += 1
                if not reported or reported[-1] in (0, None):
                    break
        self.test.env.invalidate_all()
        return callbacks, mocked.call_count, (reported[-1] if reported else None)


@tagged('post_install', '-at_install')
class TestCircuitBreaker(SenderCommon):

    def setUp(self):
        super().setUp()
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        self.runner = RunnerSim(self)

    def _paused_until(self):
        return self.Queue._get_sync_config()['paused_until']

    def test_timeouts_stop_runner_after_three_requests_and_pause(self):
        moves = self._moves(30)
        callbacks, made, last = self.runner.trigger(side_effect=requests.Timeout('t'))
        self.assertEqual(made, 3)       # bukan ~10 per trigger
        self.assertEqual(callbacks, 3)  # satu batch per callback; trip di callback ke-3
        self.assertEqual(last, 0)       # remaining=0 saat abort: runner berhenti
        paused = self._paused_until()
        self.assertGreater(paused, fields.Datetime.now() + timedelta(minutes=4))
        states = sorted(self._rows(moves).mapped('state'))
        self.assertEqual(states, ['failed'] * 3 + ['pending'] * 27)

    def test_failure_count_does_not_leak_into_the_next_trigger(self):
        moves = self._moves(2)
        for _i in range(2):  # dua trigger, masing-masing 2 timeout (< 3): tidak trip
            self._rows(moves).write({'state': 'pending', 'next_attempt_at': fields.Datetime.now()})
            _cb, made, _last = self.runner.trigger(side_effect=requests.Timeout('t'))
            self.assertEqual(made, 2)
            self.assertFalse(self._paused_until())

    def test_pause_holds_across_triggers_without_requests(self):
        self._moves(10)
        self.runner.trigger(side_effect=requests.ConnectionError('down'))
        for _i in range(3):
            callbacks, made, _last = self.runner.trigger(return_value=ok_response())
            self.assertEqual((callbacks, made), (1, 0))  # dijeda: tidak ada request

    def test_pause_does_not_stop_absorbing_dirty_log(self):
        self._moves(2)
        self.params.set_param(PAUSED, fields.Datetime.to_string(
            fields.Datetime.now() + timedelta(minutes=5)))
        move = self._make_picking(confirm=False).move_ids
        with patch(POST) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 0)
        self.assertEqual(self._dirty_count(move), 0)
        self.assertEqual(len(self.Queue.search([('move_id', '=', move.id)])), 1)

    def test_half_open_single_failure_trips_again(self):
        self._moves(10)
        self.params.set_param(PAUSED, fields.Datetime.to_string(
            fields.Datetime.now() - timedelta(minutes=1)))  # jeda sudah lewat
        _cb, made, _last = self.runner.trigger(side_effect=requests.Timeout('t'))
        self.assertEqual(made, 1)
        self.assertGreater(self._paused_until(), fields.Datetime.now() + timedelta(minutes=4))

    def test_expired_pause_with_empty_queue_is_cleared(self):
        self.params.set_param(PAUSED, fields.Datetime.to_string(
            fields.Datetime.now() - timedelta(minutes=1)))
        with patch(POST) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 0)
        self.assertFalse(self.params.get_param(PAUSED))
        self.assertFalse(self._paused_until())

    def test_active_pause_is_kept_when_queue_is_empty(self):
        until = fields.Datetime.to_string(fields.Datetime.now() + timedelta(minutes=3))
        self.params.set_param(PAUSED, until)
        with patch(POST):
            self.Queue._cron_send_queue()
        self.assertEqual(self.params.get_param(PAUSED), until)

    def test_recovery_clears_pause_and_resumes_normal_threshold(self):
        moves = self._moves(5)
        self.params.set_param(PAUSED, fields.Datetime.to_string(
            fields.Datetime.now() - timedelta(minutes=1)))
        _cb, made, _last = self.runner.trigger(return_value=ok_response())
        self.assertEqual(made, 5)
        self.assertFalse(self._paused_until())
        self.assertFalse(self.params.get_param(PAUSED))
        self.assertEqual(self._rows(moves).mapped('state'), ['sent'] * 5)

    def test_healthy_runs_never_write_config_parameter(self):
        self._moves(3)
        writes = []
        original = type(self.params).set_param

        def spy(model, key, value):
            writes.append(key)
            return original(model, key, value)

        with patch.object(type(self.params), 'set_param', spy):
            self.runner.trigger(return_value=ok_response())
            self.runner.trigger(return_value=ok_response())
        self.assertEqual(writes, [])

    def test_isolated_5xx_does_not_trip_breaker(self):
        self._moves(8)
        # 500 tunggal di antara respons sukses: tidak trip
        _cb, made, _last = self.runner.trigger(side_effect=[
            _response(500), ok_response(), _response(500), ok_response(), ok_response(),
            ok_response(), ok_response(), ok_response()])
        self.assertEqual(made, 8)
        self.assertFalse(self._paused_until())

    def test_consecutive_5xx_429_and_408_trip_breaker(self):
        for codes in ((503, 503, 503), (500, 502, 504), (429, 429, 408)):
            self.params.set_param(PAUSED, False)
            moves = self._moves(6)
            _cb, made, last = self.runner.trigger(side_effect=[_response(c) for c in codes] + [ok_response()] * 6)
            self.assertEqual((made, last), (3, 0), codes)
            self.assertTrue(self._paused_until(), codes)
            moves.mapped('picking_id').unlink()
            self._clear_queue()

    def test_404_reports_zero_remaining_so_runner_stops(self):
        self._moves(10)
        with self.assertLogs(MODEL_PATH, 'ERROR') as logs:
            callbacks, made, last = self.runner.trigger(return_value=_response(404, {'ok': False}))
        self.assertEqual((callbacks, made, last), (1, 1, 0))
        self.assertNotIn(TOKEN, '\n'.join(logs.output))
        # konfigurasi salah bukan pemutus: tidak ada jeda
        self.assertFalse(self._paused_until())

    def test_runner_total_requests_bounded_when_receiver_always_times_out(self):
        """Bukti temuan A1: dulu ±10 request per trigger karena `run` dibuat ulang tiap callback."""
        self._moves(40)
        total = 0
        for _i in range(5):  # 5 trigger berturut-turut dalam jendela jeda
            _cb, made, _last = self.runner.trigger(side_effect=requests.Timeout('t'))
            total += made
        self.assertEqual(total, 3)


@tagged('post_install', '-at_install')
class TestRejections(SenderCommon):

    def _bisect_post(self, bad, code):
        def post(url, **kwargs):
            ids = [item['id'] for item in json.loads(kwargs['data'])]
            if bad.id in ids:
                return _response(code, {'ok': False, 'error': 'ditolak'})
            return ok_response(len(ids))
        return post

    def test_every_4xx_bisects_a_multi_move_batch(self):
        for code in (400, 409, 410, 413, 422):
            moves = self._moves(6)
            bad = moves[4]
            mocked = self._run(side_effect=self._bisect_post(bad, code))
            self.assertGreater(mocked.call_count, 2, code)
            states = dict(zip(self._rows(moves).mapped('move_id'), self._rows(moves).mapped('state')))
            self.assertEqual(states.pop(bad.id), 'dead', code)
            self.assertEqual(set(states.values()), {'sent'}, code)
            moves.mapped('picking_id').unlink()
            self._clear_queue()

    def test_config_4xx_codes_fail_and_stop_run_like_404(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        for code in (401, 403, 405, 415):
            moves = self._moves(3)
            with self.assertLogs(MODEL_PATH, 'ERROR') as logs:
                mocked = self._run(return_value=_response(code, text='denied'))
            self.assertEqual(mocked.call_count, 1, code)
            self.assertNotIn(TOKEN, '\n'.join(logs.output))
            self.assertIn(str(code), '\n'.join(logs.output))
            rows = self._rows(moves)
            self.assertEqual(sorted(rows.mapped('state')), ['failed', 'pending', 'pending'], code)
            failed = rows.filtered(lambda r: r.state == 'failed')
            self.assertEqual(failed.last_response_code, code)
            self.assertGreater(failed.next_attempt_at, fields.Datetime.now())
            moves.mapped('picking_id').unlink()
            self._clear_queue()

    def test_dead_streak_stops_run_after_five_single_moves(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        moves = self._moves(9)
        with self.assertLogs(MODEL_PATH, 'ERROR'):
            callbacks, made, last = RunnerSim(self).trigger(return_value=_response(422, text='bad'))
        self.assertEqual((callbacks, made, last), (5, 5, 0))  # satu move per callback
        states = sorted(self._rows(moves).mapped('state'))
        self.assertEqual(states, ['dead'] * 5 + ['pending'] * 4)

    def test_isolated_dead_moves_do_not_stop_run(self):
        self.params.set_param('erdigma_stock_move_sync.batch_size', '1')
        moves = self._moves(8)
        responses = [_response(400, text='x') if i % 2 == 0 else ok_response() for i in range(8)]
        mocked = self._run(side_effect=responses)
        self.assertEqual(mocked.call_count, 8)
        self.assertEqual(
            sorted(self._rows(moves).mapped('state')), ['dead'] * 4 + ['sent'] * 4)


@tagged('post_install', '-at_install')
class TestPoisonMove(SenderCommon):

    def _poison_post(self, bad):
        def post(url, **kwargs):
            ids = [item['id'] for item in json.loads(kwargs['data'])]
            if bad.id in ids:
                return _response(500, text='boom')
            return ok_response(len(ids))
        return post

    def _make_due(self, moves):
        self._rows(moves).write({'next_attempt_at': fields.Datetime.now()})

    def _scenario(self, position):
        moves = self._moves(8)
        bad = moves[position]
        post = self._poison_post(bad)
        # dua percobaan pertama: batch utuh gagal (belum ada yang dicurigai)
        for attempt in (1, 2):
            mocked = self._run(side_effect=post)
            self.assertEqual(mocked.call_count, 1, attempt)
            self.assertEqual(set(self._rows(moves).mapped('state')), {'failed'})
            self.assertEqual(set(self._rows(moves).mapped('attempt_count')), {attempt})
            self._make_due(moves)
        # percobaan ke-3: baris sudah gagal 2x -> batch dipecah, move lain lolos
        mocked = self._run(side_effect=post)
        self.assertGreater(mocked.call_count, 1)
        states = dict(zip(self._rows(moves).mapped('move_id'), self._rows(moves).mapped('state')))
        self.assertEqual(states.pop(bad.id), 'failed')
        self.assertEqual(set(states.values()), {'sent'})
        self.assertEqual(self._rows(bad).attempt_count, 3)
        self.assertFalse(self.Queue._get_sync_config()['paused_until'])  # tidak trip

    def test_poison_move_is_isolated_wherever_it_sits(self):
        for position in (0, 3, 7):
            with self.subTest(position=position):
                self._scenario(position)
                self._clear_queue()

    def test_outage_with_500_does_not_flood_requests_when_suspects_exist(self):
        moves = self._moves(8)
        for attempt in (1, 2):
            self._run(return_value=_response(500))
            self._make_due(moves)
        mocked = self._run(return_value=_response(500))
        # pemecahan berhenti oleh pemutus (3 kegagalan berturut-turut), bukan 15 request
        self.assertEqual(mocked.call_count, 3)
        self.assertTrue(self.Queue._get_sync_config()['paused_until'])
        self.assertEqual(set(self._rows(moves).mapped('state')), {'failed', 'pending'})

    def test_backoff_has_positive_jitter_only(self):
        now = fields.Datetime.now()
        values = [self.Queue._next_attempt(now, 1, 6) for _i in range(200)]
        for value in values:
            self.assertGreaterEqual(value, now + timedelta(minutes=1))
            self.assertLessEqual(value, now + timedelta(seconds=66, microseconds=1))
        self.assertGreater(len(set(values)), 1)

    def test_failed_batch_rows_do_not_share_one_due_time(self):
        moves = self._moves(6)
        seq = iter(i * 1.5 for i in range(100))
        with patch(MODEL_PATH + '.random.uniform', lambda a, b: min(next(seq), b)):
            self._run(return_value=_response(503, text='down'))
        due = set(self._rows(moves).mapped('next_attempt_at'))
        self.assertGreater(len(due), 1)


@tagged('post_install', '-at_install')
class TestSkippedInfo(SenderCommon):

    def test_skipped_is_logged_and_visible_on_the_row(self):
        move = self._moves(1)
        body = {'ok': True, 'saved': 0, 'skipped': 1}
        with self.assertLogs(MODEL_PATH, 'INFO') as logs:
            self._run(return_value=_response(200, body))
        self.assertTrue(any('skipped' in line and '1 dari 1' in line for line in logs.output))
        self.assertNotIn(TOKEN, '\n'.join(logs.output))
        row = self._rows(move)
        self.assertEqual(row.state, 'sent')  # bukan error
        self.assertIn('skipped', row.last_info)
        self.assertFalse(row.last_error)

    def test_no_info_without_skipped_and_cleared_on_next_result(self):
        move = self._moves(1)
        self._run(return_value=_response(200, {'ok': True, 'saved': 0, 'skipped': 1}))
        self.assertTrue(self._rows(move).last_info)
        self._rows(move).write({'state': 'pending', 'next_attempt_at': fields.Datetime.now()})
        self._run(return_value=ok_response())
        self.assertFalse(self._rows(move).last_info)
