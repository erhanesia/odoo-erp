from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import P, WmsCommon, inbound_row, outbound_row


@tagged('post_install', '-at_install')
class TestSweep(WmsCommon):

    def test_daily_sweep_is_wide_range_outside_hourly_window(self):
        self.configure(window_days='30', sweep_days='180')
        self.Job._cron_pull_window()
        today = self.Job._today_wib()
        sweep = self.Job.search([('kind', '=', 'sweep')])
        self.assertEqual(set(sweep.mapped('direction')), {'inbound', 'outbound'})
        self.assertEqual(min(sweep.mapped('date_from')), today - timedelta(days=180))
        self.assertEqual(max(sweep.mapped('date_to')), today - timedelta(days=31))
        self.assertTrue(self.Job.search([('kind', '=', 'window')]))

    def test_sweep_does_not_pile_up_and_runs_once_a_day(self):
        self.configure(window_days='30', sweep_days='180')
        self.Job._cron_pull_window()
        count = self.Job.search_count([('kind', '=', 'sweep')])
        self.Job._cron_pull_window()                      # sapuan lama masih antre
        self.assertEqual(self.Job.search_count([('kind', '=', 'sweep')]), count)
        self.Job.search([]).write({'state': 'done'})
        self.Job._cron_pull_window()                      # selesai tetapi < 23 jam
        self.assertEqual(self.Job.search_count([('kind', '=', 'sweep')]), count)
        self.env.flush_all()
        self.env.cr.execute("UPDATE erdigma_wms_job SET create_date = create_date - interval '25 hours'")
        self.env.invalidate_all()
        self.Job._cron_pull_window()                      # sudah > sehari
        self.assertGreater(self.Job.search_count([('kind', '=', 'sweep')]), count)

    def test_no_sweep_when_sweep_days_not_wider_than_window(self):
        self.configure(window_days='30', sweep_days='30')
        self.Job._cron_pull_window()
        self.assertFalse(self.Job.search([('kind', '=', 'sweep')]))
        self.assertTrue(self.Job.search([('kind', '=', 'window')]))

    def test_hourly_window_jobs_are_claimed_before_sweep_jobs(self):
        self.configure(window_days='30', sweep_days='180')
        self.Job._enqueue_sweep()                         # id lebih kecil dari job per jam
        self.Job._enqueue_window(kind='window')
        order = []
        while True:
            job = self.Job._claim_job()
            if not job:
                break
            order.append(job.kind)
            job.state = 'done'
        self.assertIn('sweep', order)
        first_sweep = order.index('sweep')
        self.assertTrue(all(kind == 'window' for kind in order[:first_sweep]))
        self.assertNotIn('window', order[first_sweep:])

    def test_failed_sweep_is_not_auto_retried(self):
        self.configure()
        today = self.Job._today_wib()
        job = self.Job.create({'kind': 'sweep', 'direction': 'inbound',
                               'date_from': today - timedelta(days=40), 'date_to': today - timedelta(days=34)})
        job._mark_failed('x', True)
        self.assertFalse(job.next_attempt_at)

    def test_sweep_days_setting_validated_and_defaulted(self):
        self.assertEqual(self.Job._get_config()['sweep_days'], 180)
        with self.assertRaises(Exception), self.cr.savepoint():
            self.env['res.config.settings'].create({'erdigma_wms_sweep_days': 5000})


@tagged('post_install', '-at_install')
class TestValidateRetry(WmsCommon):

    def test_failed_auto_validation_is_retried_after_delay(self):
        self.configure(inbound_mode='done', opening_stock_ok='True')
        Line = type(self.Line)
        original = Line._finalize_picking
        calls = {'n': 0}

        def flaky(line, picking, mode):
            calls['n'] += 1
            if calls['n'] == 1:
                raise UserError('validasi gagal sementara')
            return original(line, picking, mode)

        with patch.object(Line, '_finalize_picking', flaky):
            self.sync('inbound', [inbound_row('v1', received=3)])
            line = self.line('v1')
            self.assertEqual((line.state, line.attention), ('done', 'validate'))
            self.assertNotEqual(line.picking_state, 'done')
            self.assertGreater(line.next_attempt_at, fields.Datetime.now() + timedelta(minutes=50))
            self.process()                                   # belum jatuh tempo
            self.assertEqual(calls['n'], 1)
            line.next_attempt_at = fields.Datetime.now() - timedelta(minutes=1)
            self.process()
        line = self.line('v1')
        self.assertEqual(calls['n'], 2)
        self.assertEqual(line.picking_state, 'done')
        self.assertFalse(line.attention)
        self.assertEqual(self.Picking.search_count([('erdigma_wms_key', '=', line.group_key)]), 1)


@tagged('post_install', '-at_install')
class TestOpeningStockDate(WmsCommon):

    def test_done_mode_needs_checkbox_and_date(self):
        self.configure(inbound_mode='done', outbound_mode='done', opening_stock_ok='True')
        self.params.search([('key', '=', P + 'opening_stock_date')]).unlink()
        self.assertEqual(self.Job._get_config()['modes'], {'inbound': 'ready', 'outbound': 'ready'})
        self.params.set_param(P + 'opening_stock_date', '2026-01-01')
        self.assertEqual(self.Job._get_config()['modes'], {'inbound': 'done', 'outbound': 'done'})
        self.configure(inbound_mode='done', opening_stock_ok='False', opening_stock_date='2026-01-01')
        self.assertEqual(self.Job._get_config()['modes']['inbound'], 'ready')

    def test_lines_before_cutoff_are_stored_but_skipped_in_ready_mode(self):
        self.configure(opening_stock_date='2026-12-01')
        self.sync('inbound', [inbound_row('c1', day='2026-11-15', createdAt='2026-11-15T05:00:00.000Z'),
                              inbound_row('c2', order_no='GR-2', day='2026-12-05')])
        old = self.line('c1')
        self.assertEqual(old.state, 'skipped')
        self.assertIn('Tanggal mulai stok', old.reason)
        self.assertFalse(old.attention)
        self.assertFalse(old.picking_id)
        self.assertFalse(self.Picking.search([('erdigma_wms_key', '=', old.group_key)]))
        self.assertEqual(self.line('c2').state, 'done')

    def test_cutoff_applies_in_done_mode_too(self):
        self.configure(inbound_mode='done', opening_stock_ok='True', opening_stock_date='2026-12-01')
        self.sync('inbound', [inbound_row('d1', day='2026-11-15', createdAt='2026-11-15T05:00:00.000Z')])
        self.assertEqual(self.line('d1').state, 'skipped')
        self.assertFalse(self.line('d1').picking_id)

    def test_without_date_uses_created_at(self):
        self.configure(opening_stock_date='2026-12-01')
        self.sync('inbound', [
            inbound_row('n1', day=None, createdAt='2026-11-20T05:00:00.000Z'),
            inbound_row('n2', order_no='GR-2', day=None, createdAt='2026-12-10T05:00:00.000Z')])
        self.assertEqual(self.line('n1').state, 'skipped')
        self.assertEqual(self.line('n2').state, 'done')

    def test_old_date_but_recent_created_at_is_flagged_for_manual_review(self):
        self.configure(opening_stock_date='2026-12-01')
        self.sync('inbound', [inbound_row('m1', day='2026-11-10', createdAt='2026-12-30T05:30:00.000Z')])
        line = self.line('m1')
        self.assertEqual((line.state, line.attention), ('skipped', 'review'))
        self.assertIn('PERLU CEK MANUAL', line.reason)
        self.assertFalse(line.picking_id)

    def test_explicit_reprocess_forces_and_choice_survives_retry_and_repull(self):
        self.configure(opening_stock_date='2026-12-01')
        self.sync('inbound', [inbound_row('f1', sku='SKU-LATER', day='2026-11-15',
                                         createdAt='2026-11-15T05:00:00.000Z')])
        self.assertEqual(self.line('f1').state, 'skipped')
        self.line('f1').action_reprocess()
        self.assertTrue(self.line('f1').cutoff_override)
        self.process()
        line = self.line('f1')
        self.assertEqual(line.state, 'failed')              # produk belum ada: gagal, bukan dilewati lagi
        self.assertIn('tidak ditemukan', line.reason)
        self.assertTrue(line.cutoff_override)               # pilihan paksa bertahan
        self.env['product.product'].create({
            'name': 'Later', 'default_code': 'SKU-LATER', 'is_storable': True, 'type': 'consu'})
        line.next_attempt_at = fields.Datetime.now() - timedelta(minutes=1)
        self.process()                                      # retry otomatis
        self.assertEqual(self.line('f1').state, 'done')
        self.assertTrue(self.line('f1').picking_id)
        # tarik ulang dengan perubahan qty: tetap diproses (tidak kembali Dilewati)
        self.sync('inbound', [inbound_row('f1', sku='SKU-LATER', received=12, day='2026-11-15',
                                         createdAt='2026-11-15T05:00:00.000Z')])
        line = self.line('f1')
        self.assertEqual((line.state, line.applied_qty), ('done', 12))

    def test_repull_of_forced_skipped_line_still_processed(self):
        self.configure(opening_stock_date='2026-12-01')
        self.sync('inbound', [inbound_row('r1', received=0, day='2026-11-15')])
        self.line('r1').action_reprocess()
        self.process()
        self.sync('inbound', [inbound_row('r1', received=4, day='2026-11-15')])
        self.assertEqual(self.line('r1').state, 'done')
        self.assertEqual(self.line('r1').picking_id.move_ids.product_uom_qty, 4)

    def test_lines_with_picking_are_not_changed_by_cutoff(self):
        self.configure()                                    # tanpa batas
        self.sync('inbound', [inbound_row('p1', received=3, day='2026-11-15')])
        picking = self.line('p1').picking_id
        self.assertTrue(picking)
        self.params.set_param(P + 'opening_stock_date', '2026-12-01')
        self.sync('inbound', [inbound_row('p1', received=7, day='2026-11-15')])
        line = self.line('p1')
        self.assertEqual((line.state, line.applied_qty, line.picking_id), ('done', 7, picking))
        self.assertEqual(picking.move_ids.product_uom_qty, 7)

    def test_cutoff_empty_means_no_limit(self):
        self.configure()
        self.sync('inbound', [inbound_row('e1', day='2000-01-01', createdAt='2000-01-01T05:00:00.000Z')])
        self.assertEqual(self.line('e1').state, 'done')

    def test_wizard_info_mentions_cutoff(self):
        self.configure()
        wizard = self.env['erdigma.wms.backfill'].new({})
        self.assertIn('belum diisi', wizard.mode_info)
        self.params.set_param(P + 'opening_stock_date', '2026-12-01')
        wizard = self.env['erdigma.wms.backfill'].new({})
        self.assertIn('2026-12-01', wizard.mode_info)
