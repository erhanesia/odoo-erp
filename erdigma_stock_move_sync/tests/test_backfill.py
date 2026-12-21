from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import tagged

from .common import SyncCommon

WIZARD_PATH = 'odoo.addons.erdigma_stock_move_sync.wizard.erdigma_stock_move_backfill'


@tagged('post_install', '-at_install')
class TestBackfill(SyncCommon):

    def _wizard(self, **vals):
        vals.setdefault('company_ids', [(6, 0, self.env.company.ids)])
        return self.env['erdigma.stock.move.backfill'].create(vals)

    def _old_moves(self, n=3):
        """Move 'lama': belum ada di antrean (seolah dibuat sebelum modul dipasang)."""
        picking = self._make_picking(n_moves=n, confirm=False)
        moves = picking.move_ids.sorted('id')
        self._clear_queue()
        return moves

    def test_requires_a_date_bound(self):
        with self.assertRaises(UserError):
            self._wizard().action_backfill()

    def test_backfill_by_date_enqueues_matching_moves_only(self):
        moves = self._old_moves(3)
        old, recent = moves[0], moves[1:]
        old.date = fields.Datetime.now() - timedelta(days=400)
        self._clear_queue()
        wizard = self._wizard(date_from=fields.Datetime.now() - timedelta(days=10))
        self.assertGreaterEqual(wizard.match_count, 2)
        result = wizard.action_backfill()
        self.assertEqual(result['tag'], 'display_notification')
        queued = self.Queue.search([('move_id', 'in', moves.ids)])
        self.assertEqual(sorted(queued.mapped('move_id')), recent.ids)
        self.assertEqual(set(queued.mapped('state')), {'pending'})

    def test_backfill_by_write_date_and_state_filter(self):
        picking = self._make_picking(confirm=False)
        draft_move = picking.move_ids
        other = self._make_picking(confirm=True).move_ids
        self._clear_queue()
        wizard = self._wizard(
            date_field='write_date', date_to=fields.Datetime.now() + timedelta(minutes=5),
            state='draft')
        wizard.action_backfill()
        queued = self.Queue.search([('move_id', 'in', (draft_move | other).ids)])
        self.assertEqual(queued.mapped('move_id'), draft_move.ids)

    def test_company_filter(self):
        company_b = self.env['res.company'].create({'name': 'Backfill Co B'})
        moves = self._old_moves(2)
        wizard = self._wizard(
            date_from=fields.Datetime.now() - timedelta(days=10),
            company_ids=[(6, 0, company_b.ids)])
        wizard.action_backfill()
        self.assertFalse(self.Queue.search([('move_id', 'in', moves.ids)]))

    def test_force_revives_sent_failed_dead_but_not_in_flight(self):
        moves = self._old_moves(4)
        self.Queue._enqueue_moves(moves.ids)
        self._absorb()
        rows = self.Queue.search([('move_id', 'in', moves.ids)], order='move_id')
        later = fields.Datetime.now() + timedelta(days=1)
        rows[0].write({'state': 'sent', 'attempt_count': 1})
        rows[1].write({'state': 'failed', 'attempt_count': 3, 'next_attempt_at': later})
        rows[2].write({'state': 'dead', 'attempt_count': 1})
        rows[3].write({'state': 'in_flight', 'claimed_seq': 1})
        self.env.flush_all()
        self._wizard(date_from=fields.Datetime.now() - timedelta(days=10)).action_backfill()
        rows.invalidate_recordset()
        self.assertEqual(rows.mapped('state'), ['pending', 'pending', 'pending', 'in_flight'])
        for row in rows[:3]:
            self.assertEqual(row.attempt_count, 0)
            self.assertLessEqual(row.next_attempt_at, fields.Datetime.now())
        self.assertEqual(len(self.Queue.search([('move_id', 'in', moves.ids)])), 4)

    def test_chunked_enqueue_covers_all_moves(self):
        moves = self._old_moves(5)
        with patch(WIZARD_PATH + '.CHUNK_SIZE', 2):
            self._wizard(date_from=fields.Datetime.now() - timedelta(days=10)).action_backfill()
        self.assertEqual(
            sorted(self.Queue.search([('move_id', 'in', moves.ids)]).mapped('move_id')), moves.ids)
