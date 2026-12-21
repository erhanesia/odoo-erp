from unittest.mock import patch

from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests import tagged

from .common import POST, SyncCommon, ok_response


@tagged('post_install', '-at_install')
class TestAccess(SyncCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        base_user = cls.env.ref('base.group_user')
        cls.stock_user = cls.env['res.users'].create({
            'name': 'Sync Stock User', 'login': 'sync_stock_user',
            'group_ids': [Command.set([base_user.id, cls.env.ref('stock.group_stock_user').id])],
        })
        cls.stock_manager = cls.env['res.users'].create({
            'name': 'Sync Stock Manager', 'login': 'sync_stock_manager',
            'group_ids': [Command.set([base_user.id, cls.env.ref('stock.group_stock_manager').id])],
        })

    def test_stock_user_can_validate_and_move_is_enqueued(self):
        picking = self._make_picking()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_user(self.stock_user).button_validate()
        self.assertEqual(picking.state, 'done')
        row = self._settle(self._row(picking.move_ids))
        self.assertEqual(len(row), 1)
        self.assertEqual(row.company_id, picking.company_id)
        self.assertEqual(row.state, 'pending')

    def test_stock_user_can_create_and_edit_moves(self):
        picking = self.env['stock.picking'].with_user(self.stock_user).create(
            self._picking_vals(self.int_type, self.stock_loc, self.sub_loc))
        self.assertEqual(len(self._row(picking.move_ids)), 1)
        picking.move_ids.with_user(self.stock_user).product_uom_qty = 3
        self.env.flush_all()

    def test_stock_user_sees_status_but_not_queue(self):
        picking = self._validate(self._make_picking())
        self._absorb()
        as_user = picking.with_user(self.stock_user)
        as_user.invalidate_recordset()
        self.assertEqual(as_user.erdigma_sync_count, 1)
        self.assertEqual(as_user.erdigma_sync_state, 'pending')
        view = as_user.get_view(view_type='form')
        self.assertIn('erdigma_sync_state', view['arch'])
        self.assertNotIn('action_view_erdigma_sync', view['arch'])
        data = as_user.web_read({'name': {}, 'erdigma_sync_state': {}, 'erdigma_sync_count': {}})
        self.assertEqual(data[0]['erdigma_sync_state'], 'pending')
        row = self._row(picking.move_ids).with_user(self.stock_user)
        with self.assertRaises(AccessError):
            row.read(['state'])
        with self.assertRaises(AccessError):
            row.action_mark_dead()

    def test_picking_status_is_worst_state(self):
        picking = self._make_picking(n_moves=3, confirm=False)  # tanpa confirm: move tidak di-merge
        rows = self._row(picking.move_ids)
        rows[0].write({'state': 'sent'})
        rows[1].write({'state': 'pending'})
        rows[2].write({'state': 'failed'})
        picking.invalidate_recordset()
        self.assertEqual(picking.erdigma_sync_state, 'failed')
        self.assertEqual(picking.erdigma_sync_count, 3)
        rows[2].write({'state': 'dead'})
        picking.invalidate_recordset()
        self.assertEqual(picking.erdigma_sync_state, 'dead')
        rows.write({'state': 'sent'})
        picking.invalidate_recordset()
        self.assertEqual(picking.erdigma_sync_state, 'sent')

    def test_manager_sees_smart_button_and_opens_queue(self):
        picking = self._make_picking()
        self._absorb()
        as_manager = picking.with_user(self.stock_manager)
        view = as_manager.get_view(view_type='form')
        self.assertIn('action_view_erdigma_sync', view['arch'])
        action = as_manager.action_view_erdigma_sync()
        records = self.env[action['res_model']].with_user(self.stock_manager).search(action['domain'])
        self.assertEqual(records, self._row(picking.move_ids))

    def test_manager_can_resend_and_mark_dead_but_not_unlink(self):
        row = self._row(self._make_picking(confirm=False).move_ids).with_user(self.stock_manager)
        row.action_mark_dead()
        self.assertEqual(row.state, 'dead')
        row.action_resend()
        self.assertEqual(row.state, 'pending')
        with self.assertRaises(AccessError):
            row.unlink()
        self.assertTrue(row.exists())

    def test_views_have_resend_and_mark_dead_buttons(self):
        Queue = self.Queue.with_user(self.stock_manager)
        form = Queue.get_view(view_type='form')['arch']
        self.assertIn('action_resend', form)
        self.assertIn('action_mark_dead', form)
        self.assertIn('last_payload_pretty', form)
        self.assertIn('action_resend', Queue.get_view(view_type='list')['arch'])
        search = Queue.get_view(view_type='search')['arch']
        for name in ('filter_failed', 'filter_dead', 'group_state'):
            self.assertIn(name, search)

    def test_multi_company_rule_and_cron_sees_all(self):
        company_b = self.env['res.company'].create({'name': 'Sync Access Co B'})
        wh_b = self.env['stock.warehouse'].search([('company_id', '=', company_b.id)], limit=1)
        self.assertTrue(wh_b)
        wh_b.int_type_id.active = True
        stock_b = wh_b.lot_stock_id
        sub_b = self.env['stock.location'].create({
            'name': 'B Shelf', 'location_id': stock_b.id, 'company_id': company_b.id})
        product = self.env['product.product'].create({
            'name': 'B Product', 'is_storable': True, 'type': 'consu', 'company_id': False})
        self.env['stock.quant']._update_available_quantity(product, stock_b, 10)
        picking = self.env['stock.picking'].with_company(company_b).create({
            'picking_type_id': wh_b.int_type_id.id,
            'location_id': stock_b.id, 'location_dest_id': sub_b.id,
            'move_ids': [Command.create({
                'product_id': product.id, 'product_uom_qty': 2,
                'product_uom': product.uom_id.id,
                'location_id': stock_b.id, 'location_dest_id': sub_b.id})],
        })
        picking.action_confirm()
        picking.action_assign()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_company(company_b).button_validate()
        row = self._settle(self._row(picking.move_ids))
        self.assertEqual(row.company_id, company_b)

        manager_group = self.env.ref('stock.group_stock_manager')
        user_a = self.env['res.users'].create({
            'name': 'Sync Mgr A', 'login': 'sync_mgr_a',
            'company_id': self.env.company.id, 'company_ids': [Command.set([self.env.company.id])],
            'group_ids': [Command.set([self.env.ref('base.group_user').id, manager_group.id])],
        })
        user_ab = user_a.copy({'name': 'Sync Mgr AB', 'login': 'sync_mgr_ab'})
        user_ab.company_ids = [Command.set([self.env.company.id, company_b.id])]
        self.assertFalse(self.Queue.with_user(user_a).search([('id', '=', row.id)]))
        self.assertEqual(
            self.Queue.with_user(user_ab).with_context(
                allowed_company_ids=[self.env.company.id, company_b.id]
            ).search([('id', '=', row.id)]), row)

        # cron (sudo) tetap mengirim baris lintas company
        self._configure()
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.assertGreaterEqual(mocked.call_count, 1)
        self.env.invalidate_all()
        self.assertEqual(row.state, 'sent')
