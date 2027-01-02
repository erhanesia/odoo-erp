"""Test celah hasil QA (E2E dengan server API tiruan).

Temuan QA putaran 1 sudah diperbaiki; semua test di sini aktif.
"""
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged

from .common import API_GET, inbound_row, page, response, WmsCommon


@tagged('post_install', '-at_install')
class TestQaGaps(WmsCommon):

    def test_failed_line_is_retried_hourly_without_duplicating_picking(self):
        """Baris Gagal (SKU belum ada) dicoba lagi tiap jam dan menghasilkan tepat satu picking."""
        self.configure()
        self.sync('inbound', [inbound_row('r1', sku='SKU-BELUM-ADA', received=4)])
        line = self.line('r1')
        self.assertEqual(line.state, 'failed')
        self.assertGreater(line.next_attempt_at, fields.Datetime.now() + timedelta(minutes=50))
        # belum jatuh tempo: diproses lagi pun tidak ada yang berubah
        self.process()
        self.assertEqual(self.line('r1').state, 'failed')
        self.env['product.product'].create({
            'name': 'Baru', 'default_code': 'SKU-BELUM-ADA', 'is_storable': True, 'type': 'consu'})
        self.line('r1').next_attempt_at = fields.Datetime.now() - timedelta(minutes=1)
        self.process()
        self.process()
        line = self.line('r1')
        self.assertEqual(line.state, 'done')
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', line.group_key)]), 1)
        self.assertEqual(len(line.move_ids), 1)

    def test_backorder_of_pulled_picking_keeps_the_key(self):
        """TEMUAN: backorder hasil validasi parsial user kehilangan ``erdigma_wms_key``
        (``copy=False``), jadi baris baru di order yang sama membuat picking terbuka kedua dan
        backorder tidak pernah difinalisasi/divalidasi modul."""
        self.configure()
        self.sync('inbound', [inbound_row('b1', order_no='GR-BO', received=5)])
        picking = self.line('b1').picking_id
        picking.move_ids.move_line_ids.quantity = 2
        picking.move_ids.picked = True
        picking.with_context(skip_backorder=True, picking_ids_not_to_backorder=[]).button_validate()
        backorder = self.Picking.search([('backorder_id', '=', picking.id)])
        self.assertTrue(backorder)
        key = self.line('b1').group_key
        self.assertEqual(backorder.erdigma_wms_key, key)

    def test_pending_jobs_with_config_error_do_not_starve_line_processing(self):
        """TEMUAN: tiap tick worker menarik satu job lebih dulu; saat API key salah, satu job
        gagal per tick dan baris pending (Proses ulang / coba ulang) tidak diproses sampai
        semua job antre habis."""
        self.configure()
        self.sync('inbound', [inbound_row('s1', order_no='GR-S', received=3)])
        line = self.line('s1')
        line.action_reprocess()
        self.Job._enqueue_range(
            self.Job._today_wib() - timedelta(days=14), self.Job._today_wib(), ['inbound'], 'manual')
        with patch(API_GET, return_value=response(401, {'message': 'API key invalid!'})):
            self.Job._cron_worker()
        self.assertEqual(self.line('s1').state, 'done')

    def test_deleted_pulled_picking_leaves_trace_new_line_does_not_recreate(self):
        """Picking tarikan dihapus user (setelah cancel): baris BARU di order sama tidak
        membuat picking; Proses ulang eksplisit boleh."""
        self.configure()
        self.sync('inbound', [inbound_row('x1', order_no='GR-DEL', received=3)])
        picking = self.line('x1').picking_id
        key = self.line('x1').group_key
        picking.action_cancel()
        picking.unlink()
        old = self.line('x1')
        self.assertEqual((old.state, old.attention), ('skipped', 'cancelled'))
        self.assertFalse(self.Picking.search([('erdigma_wms_key', '=', key)]))
        self.sync('inbound', [inbound_row('x2', order_no='GR-DEL', sku='WMS-002', received=2)])
        new = self.line('x2')
        self.assertEqual((new.state, new.attention), ('skipped', 'cancelled'))
        self.assertFalse(self.Picking.search([('erdigma_wms_key', '=', key)]))
        new.action_reprocess()
        self.process()
        self.assertEqual(self.line('x2').state, 'done')
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', key)]), 1)

    def test_backorder_key_is_not_copied_on_manual_duplicate(self):
        self.configure()
        self.sync('inbound', [inbound_row('d1', order_no='GR-DUP', received=2)])
        copy = self.line('d1').picking_id.copy()
        self.assertFalse(copy.erdigma_wms_key)

    def test_new_line_goes_to_open_backorder_and_ready_picking_stays_single(self):
        self.configure()
        self.sync('inbound', [inbound_row('o1', order_no='GR-OB', received=5)])
        picking = self.line('o1').picking_id
        picking.move_ids.move_line_ids.quantity = 2
        picking.move_ids.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        backorder = self.Picking.search([('backorder_id', '=', picking.id)])
        self.sync('inbound', [inbound_row('o2', order_no='GR-OB', sku='WMS-002', received=4)])
        key = self.line('o1').group_key
        open_pickings = self.Picking.search([('erdigma_wms_key', '=', key), ('state', 'not in', ('done', 'cancel'))])
        self.assertEqual(open_pickings, backorder)
        self.assertEqual(self.line('o2').picking_id, backorder)

    def test_job_backlog_does_not_starve_line_retry_and_config_error_fails_all_pending(self):
        self.configure()
        self.upsert('inbound', [inbound_row('f1', sku='NOPE', received=1)])
        self.process()
        self.env['product.product'].create({
            'name': 'NOPE', 'default_code': 'NOPE', 'is_storable': True, 'type': 'consu'})
        self.line('f1').next_attempt_at = fields.Datetime.now() - timedelta(minutes=1)
        today = self.Job._today_wib()
        self.Job._enqueue_range(today - timedelta(days=60), today, ['inbound', 'outbound'], 'backfill')
        pending = self.Job.search_count([('state', '=', 'pending')])
        self.assertGreater(pending, 2)
        with patch(API_GET, return_value=response(401, {'message': 'x'})) as mocked:
            self.Job._cron_worker()
        self.assertEqual(mocked.call_count, 1)  # satu HTTP saja; sisanya langsung Gagal
        self.assertEqual(self.line('f1').state, 'done')
        self.assertEqual(self.Job.search_count([('state', '=', 'pending')]), 0)
        self.assertEqual(self.Job.search_count([('state', '=', 'failed'), ('next_attempt_at', '=', False)]), pending)

    def test_each_worker_tick_advances_both_queues(self):
        self.configure()
        self.sync('inbound', [inbound_row('t0', received=0)])
        self.Job._enqueue_range(self.Job._today_wib(), self.Job._today_wib(), ['inbound'], 'manual')
        with patch(API_GET, return_value=page([inbound_row('t1', order_no='GR-T', received=2,
                                                           day=str(self.Job._today_wib()))])):
            self.Job._cron_worker()
        self.assertEqual(self.Job.search([]).state, 'done')   # job maju pada tick yang sama
        self.assertEqual(self.line('t1').state, 'pending')    # baris baru diproses tick berikut
        with patch(API_GET):
            self.Job._cron_worker()
        self.assertEqual(self.line('t1').state, 'done')

    def test_hourly_cron_does_not_pile_up_when_window_shifts(self):
        self.configure()
        self.Job._cron_pull_window()
        count = self.Job.search_count([])
        tomorrow = self.Job._today_wib() + timedelta(days=1)
        with patch.object(type(self.Job), '_today_wib', return_value=tomorrow):
            self.Job._cron_pull_window()
        self.assertEqual(self.Job.search_count([]), count)  # masih antre: tidak ditambah
        self.Job.search([]).write({'state': 'done'})
        with patch.object(type(self.Job), '_today_wib', return_value=tomorrow):
            self.Job._cron_pull_window()
        self.assertGreater(self.Job.search_count([]), count)

    # -- putaran 2 QA -------------------------------------------------------
    def test_mass_failed_jobs_can_be_retried_after_config_fixed(self):
        self.configure(api_key='SALAH')
        today = self.Job._today_wib()
        self.Job._enqueue_range(today - timedelta(days=60), today, ['inbound', 'outbound'], 'backfill')
        total = self.Job.search_count([])
        with patch(API_GET, return_value=response(401, {'message': 'API key invalid!'})):
            self.Job._cron_worker()
        failed = self.Job.search([('state', '=', 'failed')])
        self.assertEqual(len(failed), total)
        self.configure()
        failed.action_retry()
        self.assertEqual(self.Job.search_count([('state', '=', 'pending')]), total)
        self.assertFalse(self.Job.search([]).filtered(lambda j: j.attempts or j.error))
        with patch(API_GET, return_value=page([])):
            for _i in range(total + 1):
                self.Job._cron_worker()
        self.assertEqual(self.Job.search_count([('state', '=', 'done')]), total)

    def test_stock_user_without_wms_access_can_unlink_cancelled_pulled_picking(self):
        self.configure()
        self.sync('inbound', [inbound_row('u1', order_no='GR-USR', received=3)])
        picking = self.line('u1').picking_id
        picking.action_cancel()
        user = self.env['res.users'].with_context(no_reset_password=True).create({
            'name': 'wms stock user', 'login': 'wms_qa_stock_user',
            'group_ids': [(6, 0, [self.env.ref('base.group_user').id,
                                  self.env.ref('stock.group_stock_user').id])]})
        # ACL standar Odoo melarang user stock biasa menghapus stock.move (bukan urusan modul ini);
        # beri hak itu di test supaya yang diuji adalah hook unlink modul (baca baris WMS via sudo)
        self.env['ir.model.access'].create({
            'name': 'qa stock.move unlink', 'model_id': self.env.ref('stock.model_stock_move').id,
            'group_id': self.env.ref('stock.group_stock_user').id, 'perm_read': 1, 'perm_write': 1,
            'perm_create': 1, 'perm_unlink': 1})
        picking.with_user(user).unlink()  # tidak boleh melempar AccessError dari modul WMS
        old = self.line('u1')
        self.assertEqual((old.state, old.attention), ('skipped', 'cancelled'))
