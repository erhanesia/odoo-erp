from odoo import Command
from odoo.exceptions import AccessError
from odoo.modules import neutralize
from odoo.tests import TransactionCase, tagged

from .common import API_KEY, BASE_URL, P, WH_UUID, WmsCommon, inbound_row


@tagged('post_install', '-at_install')
class TestSettingsAccess(WmsCommon):

    def test_defaults_after_install(self):
        cfg = self.Job._get_config()
        self.assertFalse(cfg['active'])
        self.assertEqual(cfg['window_days'], 30)
        self.assertEqual((cfg['inbound_mode'], cfg['outbound_mode']), ('done', 'done'))
        self.assertFalse(cfg['opening_stock_ok'])
        self.assertEqual(cfg['modes'], {'inbound': 'ready', 'outbound': 'ready'})
        self.assertEqual(cfg['api_key'], '')

    def test_settings_roundtrip_and_validation(self):
        settings = self.env['res.config.settings'].create({
            'erdigma_wms_active': True, 'erdigma_wms_base_url': BASE_URL, 'erdigma_wms_api_key': API_KEY,
            'erdigma_wms_window_days': 14, 'erdigma_wms_inbound_mode': 'ready',
            'erdigma_wms_outbound_mode': 'done', 'erdigma_wms_opening_stock_ok': True,
            'erdigma_wms_opening_stock_date': '2026-01-01', 'erdigma_wms_sweep_days': 90})
        settings.execute()
        cfg = self.Job._get_config()
        self.assertTrue(cfg['active'])
        self.assertEqual((cfg['base_url'], cfg['api_key'], cfg['window_days']), (BASE_URL, API_KEY, 14))
        self.assertEqual(cfg['modes'], {'inbound': 'ready', 'outbound': 'done'})
        self.assertEqual((str(cfg['opening_stock_date']), cfg['sweep_days']), ('2026-01-01', 90))
        reopened = self.env['res.config.settings'].create(self.env['res.config.settings'].default_get(
            ['erdigma_wms_effective_info', 'erdigma_wms_outbound_mode', 'erdigma_wms_opening_stock_date']))
        self.assertEqual(reopened.erdigma_wms_outbound_mode, 'done')
        self.assertEqual(str(reopened.erdigma_wms_opening_stock_date), '2026-01-01')
        for vals in ({'erdigma_wms_base_url': 'http://evil.example.com'},
                     {'erdigma_wms_base_url': 'ftp://x'}, {'erdigma_wms_window_days': 0},
                     {'erdigma_wms_window_days': 9999}, {'erdigma_wms_sweep_days': 0}):
            with self.assertRaises(Exception, msg=str(vals)), self.cr.savepoint():
                self.env['res.config.settings'].create(vals)

    def test_effective_mode_is_visible_in_settings_and_warning_in_view(self):
        s = self.env['res.config.settings'].new({
            'erdigma_wms_inbound_mode': 'done', 'erdigma_wms_outbound_mode': 'done',
            'erdigma_wms_opening_stock_ok': False})
        self.assertIn('Ready', s.erdigma_wms_effective_info)
        self.assertNotIn('Done', s.erdigma_wms_effective_info)
        s.erdigma_wms_opening_stock_ok = True
        self.assertNotIn('Done', s.erdigma_wms_effective_info)  # tanggal mulai stok masih kosong
        self.assertIn('Tanggal mulai stok', s.erdigma_wms_effective_info)
        s.erdigma_wms_opening_stock_date = '2026-01-01'
        self.assertIn('Done', s.erdigma_wms_effective_info)
        arch = self.env['res.config.settings'].get_view(view_type='form')['arch']
        for name in ('erdigma_wms_active', 'erdigma_wms_base_url', 'erdigma_wms_api_key',
                     'erdigma_wms_window_days', 'erdigma_wms_sweep_days', 'erdigma_wms_opening_stock_date',
                     'erdigma_wms_inbound_mode', 'erdigma_wms_outbound_mode',
                     'erdigma_wms_opening_stock_ok', 'Peringatan'):
            self.assertIn(name, arch)
        self.assertIn('password', arch)

    def test_neutralize_disables_pull_and_clears_credentials(self):
        self.configure()
        self.Job._enqueue_window(kind='manual')
        queries = list(neutralize.get_neutralization_queries(['erdigma_wms_sync']))
        self.assertEqual(len(queries), 1)
        self.env.flush_all()
        for query in queries:
            self.env.cr.execute(query)
        self.env.invalidate_all()
        self.env.registry.clear_all_caches()  # neutralize memakai SQL langsung; get_param ter-cache
        cfg = self.Job._get_config()
        self.assertFalse(cfg['active'])
        self.assertEqual((cfg['base_url'], cfg['api_key']), ('', ''))
        self.assertFalse(self.Job.search([('state', 'in', ('pending', 'running'))]))

    def _user(self, login, xmlids):
        return self.env['res.users'].create({
            'name': login, 'login': login,
            'group_ids': [Command.set([self.env.ref(x).id for x in xmlids])]})

    def test_access_only_inventory_manager_or_admin(self):
        self.configure()
        self.upsert('inbound', [inbound_row('ac1')])
        stock_user = self._user('wms_user', ['base.group_user', 'stock.group_stock_user'])
        manager = self._user('wms_manager', ['base.group_user', 'stock.group_stock_manager'])
        admin = self._user('wms_admin', ['base.group_user', 'base.group_system'])
        line = self.line('ac1')
        for model in ('erdigma.wms.line', 'erdigma.wms.warehouse', 'erdigma.wms.job'):
            with self.assertRaises(AccessError):
                self.env[model].with_user(stock_user).search([])
        with self.assertRaises(AccessError):
            line.with_user(stock_user).action_reprocess()
        with self.assertRaises(AccessError):
            self.Job.with_user(stock_user).action_pull_now()
        for user in (manager, admin):
            self.assertEqual(self.Line.with_user(user).search([('api_id', '=', 'ac1')]), line)
            self.assertTrue(self.Mapping.with_user(user).search([]))
            line.with_user(user).action_reprocess()
            self.Job.with_user(user).action_pull_now()
        with self.assertRaises(AccessError):
            line.with_user(manager).unlink()
        # menu & view dirender untuk manager
        self.Line.with_user(manager).get_view(view_type='list')
        self.Line.with_user(manager).get_view(view_type='form')
        self.Job.with_user(manager).get_view(view_type='list')
        self.Mapping.with_user(manager).get_view(view_type='list')
        self.env['erdigma.wms.backfill'].with_user(manager).get_view(view_type='form')

    def test_multi_company_rule(self):
        self.configure()
        company_b = self.env['res.company'].create({'name': 'WMS Co B'})
        wh_b = self.env['stock.warehouse'].search([('company_id', '=', company_b.id)], limit=1)
        other = '33333333-0000-0000-0000-000000000003'
        self.map_warehouse(other, wh_b)
        self.upsert('inbound', [inbound_row('mc1', warehouse=other), inbound_row('mc2')])
        manager_group = self.env.ref('stock.group_stock_manager')
        user_a = self.env['res.users'].create({
            'name': 'WMS Mgr A', 'login': 'wms_mgr_a', 'company_id': self.env.company.id,
            'company_ids': [Command.set([self.env.company.id])],
            'group_ids': [Command.set([self.env.ref('base.group_user').id, manager_group.id])]})
        seen = self.Line.with_user(user_a).search([]).mapped('api_id')
        self.assertIn('mc2', seen)
        self.assertNotIn('mc1', seen)
        # worker (sudo) memproses lintas company dan picking mengikuti company gudang
        self.process()
        self.assertEqual(self.line('mc1').picking_id.company_id, company_b)
        self.assertEqual(self.line('mc2').picking_id.company_id, self.env.company)


@tagged('post_install', '-at_install')
class TestInstallDefaults(TransactionCase):

    def test_default_base_url_set_on_install(self):
        value = self.env['ir.config_parameter'].sudo().get_param('erdigma_wms_sync.base_url')
        self.assertEqual(value, 'https://erdigma-api.zcode.id')

    def test_clearing_base_url_makes_pull_refuse(self):
        params = self.env['ir.config_parameter'].sudo()
        params.set_param('erdigma_wms_sync.base_url', False)
        cfg = self.env['erdigma.wms.job']._get_config()
        self.assertEqual(cfg['base_url'], '')
        self.assertIn('Base URL', self.env['erdigma.wms.job']._config_problem(cfg))
