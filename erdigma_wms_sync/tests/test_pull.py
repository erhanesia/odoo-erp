import logging
from datetime import date, timedelta
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import API_GET, API_KEY, BASE_URL, WmsCommon, inbound_row, outbound_row, page, response


@tagged('post_install', '-at_install')
class TestPull(WmsCommon):

    def _job(self, direction='inbound', kind='manual', days=3, **kw):
        today = self.Job._today_wib()
        vals = {'kind': kind, 'direction': direction,
                'date_from': today - timedelta(days=days), 'date_to': today}
        vals.update(kw)
        return self.Job.create(vals)

    def _run(self, job, deadline=None):
        job.state = 'running'
        return job._run(deadline)

    def test_upsert_is_idempotent_by_id_and_direction(self):
        rows = [inbound_row('a1'), inbound_row('a2', order_no='GR-2')]
        stats = self.upsert('inbound', rows)
        self.assertEqual(stats['created'], 2)
        stats = self.upsert('inbound', rows)
        self.assertEqual((stats['created'], stats['unchanged']), (0, 2))
        # id yang sama di arah lain = baris lain
        self.upsert('outbound', [outbound_row('a1')])
        self.assertEqual(self.Line.search_count([('api_id', '=', 'a1')]), 2)
        self.assertEqual(self.Mapping.search_count([('warehouse_uuid', '=', 'c2a4b7d0-5e13-4a7b-8f55-6d1f3b2e9c02')]), 1)

    def test_new_warehouse_appears_in_mapping_with_empty_target(self):
        other = '11111111-2222-3333-4444-555555555555'
        self.upsert('inbound', [inbound_row('n1', warehouse=other)])
        mapping = self.Mapping.search([('warehouse_uuid', '=', other)])
        self.assertTrue(mapping)
        self.assertFalse(mapping.warehouse_id)
        self.assertEqual(mapping.name, 'Gudang Uji')

    def test_changed_row_returns_to_pending_and_invalid_rows_counted(self):
        self.upsert('inbound', [inbound_row('c1', received=0)])
        line = self.line('c1')
        line.write({'state': 'done'})
        stats = self.upsert('inbound', [inbound_row('c1', received=5), {'foo': 'bar'}, inbound_row('c2', received='x')])
        self.assertEqual((stats['updated'], stats['invalid'], stats['created']), (1, 1, 1))
        self.assertEqual((line.state, line.qty), ('pending', 5))
        self.assertEqual(self.line('c2').state, 'failed')

    def test_pagination_fetches_all_pages_and_matches_total(self):
        pages = {1: page([inbound_row('p1'), inbound_row('p2')], 1, 2, total=3),
                 2: page([inbound_row('p3')], 2, 2, total=3)}
        calls = []

        def fake_get(url, params=None, headers=None, **kw):
            calls.append((url, dict(params), dict(headers)))
            return pages[params['page']]

        self.configure()
        job = self._job()
        with patch(API_GET, side_effect=fake_get):
            self.assertEqual(self._run(job), 'done')
        self.assertEqual(job.state, 'done')
        self.assertEqual((job.rows_fetched, job.rows_created, job.total_elements), (3, 3, 3))
        self.assertEqual([c[1]['page'] for c in calls], [1, 2])
        url, params, headers = calls[0]
        self.assertEqual(url, BASE_URL + '/stock-history/inbound')
        self.assertEqual(params['size'], 100)
        self.assertEqual(params['paged'], 'true')
        self.assertEqual(params['start'], str(job.date_from))
        self.assertEqual(headers['x-api-key'], API_KEY)
        self.assertNotIn(API_KEY, url + str(params))

    def test_repull_when_stored_below_total_elements_then_fail_after_limit(self):
        self.configure()
        job = self._job()
        # API mengaku 5 baris tetapi hanya 2 yang pernah dikirim: tarik ulang sampai batas
        with patch(API_GET, return_value=page([inbound_row('m1'), inbound_row('m2')], 1, 1, total=5)) as mocked:
            self.assertEqual(self._run(job), 'failed')
        self.assertEqual(mocked.call_count, 3)  # MAX_PULLS
        self.assertEqual(job.state, 'failed')
        self.assertIn('totalElements', job.error)
        self.assertTrue(job.next_attempt_at)  # job manual: dicoba lagi

    def test_repull_recovers_missing_row(self):
        self.configure()
        job = self._job()
        seq = iter([page([inbound_row('r1')], 1, 1, total=2),
                    page([inbound_row('r1'), inbound_row('r2')], 1, 1, total=2)])
        with patch(API_GET, side_effect=lambda *a, **k: next(seq)):
            self.assertEqual(self._run(job), 'done')
        self.assertEqual(job.pull_count, 2)
        self.assertEqual(self.Line.search_count([('api_id', 'in', ['r1', 'r2'])]), 2)

    def test_stored_more_than_total_does_not_repull(self):
        self.configure()
        today = self.Job._today_wib()
        self.upsert('inbound', [inbound_row('old', day=str(today))])
        job = self._job()
        with patch(API_GET, return_value=page([inbound_row('new', day=str(today))], 1, 1, total=1)) as mocked:
            self.assertEqual(self._run(job), 'done')
        self.assertEqual(mocked.call_count, 1)

    def test_network_and_5xx_errors_are_retryable_and_never_leak_key(self):
        import requests
        self.configure()
        for side in (requests.ConnectionError('boom %s' % API_KEY), None):
            job = self._job()
            kwargs = {'side_effect': side} if side else {'return_value': response(503, text='down ' + API_KEY)}
            with patch(API_GET, **kwargs):
                self.assertEqual(self._run(job), 'failed')
            self.assertEqual(job.state, 'failed')
            self.assertTrue(job.next_attempt_at)
            self.assertNotIn(API_KEY, job.error)

    def test_window_job_is_not_retried_but_manual_is(self):
        self.configure()
        job = self._job(kind='window')
        with patch(API_GET, return_value=response(500, text='x')):
            self._run(job)
        self.assertFalse(job.next_attempt_at)

    def test_401_is_config_error_without_retry_and_stops_worker(self):
        self.configure()
        job = self._job()
        with patch(API_GET, return_value=response(401, {'message': 'API key invalid!'})):
            self.assertEqual(self._run(job), 'config_error')
        self.assertEqual(job.state, 'failed')
        self.assertFalse(job.next_attempt_at)
        self.assertIn('401', job.error)

    def test_empty_base_url_is_rejected_with_clear_message(self):
        self.configure(base_url='')
        self.params.search([('key', '=', P_BASE)]).unlink()
        with self.assertRaises(UserError) as ctx:
            self.Job.action_pull_now()
        self.assertIn('Base URL', str(ctx.exception))
        wizard = self.env['erdigma.wms.backfill'].create({'date_from': date(2026, 12, 1)})
        with self.assertRaises(UserError):
            wizard.action_backfill()
        job = self._job()
        with patch(API_GET) as mocked:
            self.assertEqual(self._run(job), 'config_error')
        mocked.assert_not_called()

    def test_cron_pull_window_noop_when_inactive_or_unconfigured(self):
        self.configure(active='False')
        self.Job._cron_pull_window()
        self.assertFalse(self.Job.search([]))
        self.configure(api_key='')
        self.params.set_param(P_ACTIVE, 'True')
        self.Job._cron_pull_window()
        self.assertFalse(self.Job.search([]))

    def test_cron_pull_window_enqueues_chunks_per_direction_without_duplicates(self):
        self.configure(window_days='30')
        self.Job._cron_pull_window()
        jobs = self.Job.search([('kind', '=', 'window')])
        self.assertEqual(set(jobs.mapped('direction')), {'inbound', 'outbound'})
        inbound = jobs.filtered(lambda j: j.direction == 'inbound').sorted('date_from')
        self.assertEqual(len(inbound), 5)  # 31 hari / 7
        self.assertEqual(inbound[0].date_from, self.Job._today_wib() - timedelta(days=30))
        self.assertEqual(inbound[-1].date_to, self.Job._today_wib())
        self.assertTrue(all((j.date_to - j.date_from).days < 7 for j in jobs))
        total = self.Job.search_count([])
        self.Job._cron_pull_window()
        self.assertEqual(self.Job.search_count([]), total)

    def test_worker_pulls_job_then_processes_lines(self):
        self.configure()
        self.Job._enqueue_range(date(2026, 12, 30), date(2026, 12, 31), ['inbound'], 'backfill')
        with patch(API_GET, return_value=page([inbound_row('w1', day='2026-12-30')])):
            self.Job._cron_worker()
            job = self.Job.search([])
            self.assertEqual(job.state, 'done')
            self.assertEqual(self.line('w1').state, 'pending')
            self.Job._cron_worker()  # tidak ada job: proses baris
        self.assertEqual(self.line('w1').state, 'done')
        self.assertTrue(self.line('w1').picking_id)

    def test_job_pauses_on_deadline_and_resumes(self):
        self.configure()
        pages = {1: page([inbound_row('d1')], 1, 2, total=2), 2: page([inbound_row('d2')], 2, 2, total=2)}
        job = self._job()
        with patch(API_GET, side_effect=lambda url, params=None, **k: pages[params['page']]):
            self.assertEqual(self._run(job, deadline=0.001), 'paused')  # waktu sudah lewat
            self.assertEqual((job.state, job.next_page), ('pending', 2))
            self.assertEqual(self._run(job), 'done')
        self.assertEqual(self.Line.search_count([('api_id', 'in', ['d1', 'd2'])]), 2)

    def test_backfill_wizard_chunks_range_and_validates(self):
        self.configure()
        Wizard = self.env['erdigma.wms.backfill']
        wizard = Wizard.create({'date_from': date(2026, 1, 1), 'date_to': date(2026, 3, 31), 'direction': 'both'})
        self.assertEqual(wizard.job_count, 13 * 2)  # 90 hari / 7 = 13 potongan
        wizard.action_backfill()
        self.assertEqual(self.Job.search_count([('kind', '=', 'backfill')]), 26)
        jobs = self.Job.search([('direction', '=', 'inbound')], order='date_from')
        self.assertEqual(jobs[0].date_from, date(2026, 1, 1))
        self.assertEqual(jobs[-1].date_to, date(2026, 3, 31))
        for earlier, later in zip(jobs, jobs[1:]):
            self.assertEqual(later.date_from, earlier.date_to + timedelta(days=1))
        bad = Wizard.create({'date_from': date(2026, 3, 2), 'date_to': date(2026, 3, 1)})
        with self.assertRaises(UserError):
            bad.action_backfill()

    def test_logs_do_not_contain_api_key(self):
        self.configure()
        job = self._job()
        with self.assertLogs('odoo.addons.erdigma_wms_sync', level=logging.DEBUG) as logs, \
                patch(API_GET, return_value=response(503, text='k=' + API_KEY)):
            self._run(job)
        self.assertNotIn(API_KEY, '\n'.join(logs.output))


P_BASE = 'erdigma_wms_sync.base_url'
P_ACTIVE = 'erdigma_wms_sync.active'
