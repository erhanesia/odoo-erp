from unittest.mock import patch

from odoo import Command
from odoo.modules import neutralize
from odoo.tests import tagged

from .common import ENDPOINT, POST, TOKEN, SyncCommon, ok_response

P = 'erdigma_stock_move_sync.'


@tagged('post_install', '-at_install')
class TestSettings(SyncCommon):

    def test_defaults_are_inactive(self):
        self.params.search([('key', '=like', P + '%')]).unlink()
        config = self.Queue._get_sync_config()
        self.assertFalse(config['active'])
        self.assertEqual(config['endpoint'], '')
        self.assertEqual(config['token'], '')
        self.assertEqual(config['batch_size'], 50)
        self.assertEqual(config['max_payload_kb'], 200)
        self.assertEqual(config['max_attempts'], 6)
        self.assertEqual(config['company_ids'], [])
        settings = self.env['res.config.settings'].create({})
        self.assertFalse(settings.erdigma_sync_active)
        self.assertEqual(settings.erdigma_sync_batch_size, 50)
        self.assertEqual(settings.erdigma_sync_max_payload_kb, 200)

    def test_settings_roundtrip_including_many2many(self):
        company_b = self.env['res.company'].create({'name': 'Settings Co B'})
        settings = self.env['res.config.settings'].create({
            'erdigma_sync_active': True,
            'erdigma_sync_endpoint_url': ENDPOINT,
            'erdigma_sync_token': TOKEN,
            'erdigma_sync_batch_size': 20,
            'erdigma_sync_max_payload_kb': 100,
            'erdigma_sync_max_attempts': 4,
            'erdigma_sync_company_ids': [Command.set([self.env.company.id, company_b.id])],
        })
        settings.execute()
        config = self.Queue._get_sync_config()
        self.assertTrue(config['active'])
        self.assertEqual(config['endpoint'], ENDPOINT)
        self.assertEqual(config['token'], TOKEN)
        self.assertEqual(config['batch_size'], 20)
        self.assertEqual(config['max_payload_kb'], 100)
        self.assertEqual(config['max_attempts'], 4)
        self.assertEqual(sorted(config['company_ids']), sorted([self.env.company.id, company_b.id]))
        values = self.env['res.config.settings'].default_get(
            ['erdigma_sync_company_ids', 'erdigma_sync_active'])
        reopened = self.env['res.config.settings'].create(values)
        self.assertEqual(
            sorted(reopened.erdigma_sync_company_ids.ids), sorted([self.env.company.id, company_b.id]))
        reopened.erdigma_sync_company_ids = [Command.clear()]
        reopened.execute()
        self.assertEqual(self.Queue._get_sync_config()['company_ids'], [])

    def test_settings_and_wizard_views_render(self):
        arch = self.env['res.config.settings'].get_view(view_type='form')['arch']
        for name in ('erdigma_sync_active', 'erdigma_sync_endpoint_url', 'erdigma_sync_token',
                     'erdigma_sync_batch_size', 'erdigma_sync_max_payload_kb',
                     'erdigma_sync_max_attempts', 'erdigma_sync_company_ids'):
            self.assertIn(name, arch)
        self.assertIn('password', arch)
        wizard = self.env['erdigma.stock.move.backfill'].get_view(view_type='form')['arch']
        self.assertIn('action_backfill', wizard)

    def test_invalid_settings_rejected(self):
        Settings = self.env['res.config.settings']
        for vals in ({'erdigma_sync_endpoint_url': 'ftp://x'},
                     {'erdigma_sync_endpoint_url': 'http://receiver.example.com/x'},
                     {'erdigma_sync_endpoint_url': 'http://localhost.evil.com/x'},
                     {'erdigma_sync_endpoint_url': 'https://'},
                     {'erdigma_sync_batch_size': 0},
                     {'erdigma_sync_max_attempts': 0},
                     {'erdigma_sync_max_payload_kb': 0},
                     {'erdigma_sync_max_payload_kb': 256}):
            with self.assertRaises(Exception, msg=str(vals)), self.cr.savepoint():
                Settings.create(vals)

    def test_https_and_local_http_endpoints_accepted(self):
        Settings = self.env['res.config.settings']
        for url in (ENDPOINT, 'http://localhost:8069/x', 'http://127.0.0.1:9100/x', ''):
            Settings.create({'erdigma_sync_endpoint_url': url})

    def _settings_user(self, companies):
        return self.env['res.users'].create({
            'name': 'Sync Settings Admin', 'login': 'sync_settings_admin',
            'company_id': companies[0].id,
            'company_ids': [Command.set(companies.ids)],
            'group_ids': [Command.set([
                self.env.ref('base.group_user').id,
                self.env.ref('base.group_system').id,
                self.env.ref('stock.group_stock_manager').id])],
        })

    def _save_settings(self, user, active_company_ids):
        Settings = self.env['res.config.settings'].with_user(user).with_context(
            allowed_company_ids=active_company_ids)
        values = Settings.default_get(['erdigma_sync_company_ids'])
        Settings.create(values).execute()
        return values

    def test_company_filter_keeps_invisible_company_on_save(self):
        company_b = self.env['res.company'].create({'name': 'Settings Co Hidden'})
        self.params.set_param(P + 'company_ids', '%s,%s' % (self.env.company.id, company_b.id))
        user = self._settings_user(self.env.company)  # tidak punya akses company_b
        values = self._save_settings(user, [self.env.company.id])
        self.assertEqual(values['erdigma_sync_company_ids'], [Command.set([self.env.company.id])])
        self.assertEqual(
            sorted(self.Queue._get_sync_config()['company_ids']),
            sorted([self.env.company.id, company_b.id]))

    def test_user_can_still_deselect_visible_company(self):
        company_b = self.env['res.company'].create({'name': 'Settings Co B2'})
        self.params.set_param(P + 'company_ids', '%s,%s' % (self.env.company.id, company_b.id))
        user = self._settings_user(self.env.company | company_b)
        Settings = self.env['res.config.settings'].with_user(user).with_context(
            allowed_company_ids=[self.env.company.id, company_b.id])
        Settings.create({'erdigma_sync_company_ids': [Command.clear()]}).execute()
        self.assertEqual(self.Queue._get_sync_config()['company_ids'], [])

    def test_neutralize_disables_and_clears(self):
        self._configure()
        queries = list(neutralize.get_neutralization_queries(['erdigma_stock_move_sync']))
        self.assertEqual(len(queries), 1)
        self.params.set_param(P + 'paused_until', '2099-01-01 00:00:00')
        for query in queries:
            self.env.cr.execute(query)
        self.env.invalidate_all()
        config = self.Queue._get_sync_config()
        self.assertFalse(config['active'])
        self.assertEqual(config['endpoint'], '')
        self.assertEqual(config['token'], '')
        self.assertIsNone(config['paused_until'])
        # cron menjadi no-op setelah neutralize
        move = self._make_picking(confirm=False).move_ids
        with patch(POST, return_value=ok_response()) as mocked:
            self.Queue._cron_send_queue()
        self.assertEqual(mocked.call_count, 0)
        self.assertEqual(self._row(move).state, 'pending')
