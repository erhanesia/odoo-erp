import json
import re

from odoo.tests import tagged

from .common import SyncCommon

DT_RE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$')
CONTRACT_KEYS = {
    'id', 'write_date', 'date', 'reference', 'state', 'picking_id', 'picking_type_id',
    'product_id', 'product_uom', 'product_uom_qty', 'quantity', 'location_id',
    'location_dest_id',
}
EXTRA_KEYS = {'company_id', 'origin', 'picked', 'product_default_code',
              'picking_type_code', 'location_usage', 'location_dest_usage'}
MANY2ONE = ('picking_id', 'picking_type_id', 'product_id', 'product_uom',
            'location_id', 'location_dest_id')


@tagged('post_install', '-at_install')
class TestPayloadContract(SyncCommon):

    def _payload(self, move):
        return self.Queue._build_payloads(move.ids)[move.id]

    def test_keys_are_contract_plus_safe_extras(self):
        picking = self._validate(self._make_picking(self.in_type, self.supplier_loc, self.stock_loc, 7))
        payload = self._payload(picking.move_ids)
        self.assertEqual(set(payload), CONTRACT_KEYS | EXTRA_KEYS)

    def test_format_matches_contract(self):
        picking = self._validate(self._make_picking(self.in_type, self.supplier_loc, self.stock_loc, 7))
        move = picking.move_ids
        payload = self._payload(move)
        self.assertIsInstance(payload['id'], int)
        self.assertEqual(payload['id'], move.id)
        self.assertEqual(payload['reference'], picking.name)
        self.assertEqual(payload['state'], 'done')
        self.assertEqual(payload['product_uom_qty'], 7)
        self.assertEqual(payload['quantity'], 7)
        for key in MANY2ONE:
            value = payload[key]
            self.assertIsInstance(value, list, key)  # bukan tuple
            self.assertEqual(len(value), 2, key)
            self.assertIsInstance(value[0], int, key)
            self.assertIsInstance(value[1], str, key)
        self.assertEqual(payload['picking_id'], [picking.id, picking.name])
        self.assertEqual(payload['picking_type_id'][0], self.in_type.id)
        self.assertEqual(payload['product_id'], [self.product.id, '[SYN-001] Sync Product'])
        self.assertEqual(payload['product_default_code'], 'SYN-001')
        self.assertEqual(payload['product_uom'], [self.product.uom_id.id, self.product.uom_id.name])
        self.assertEqual(payload['location_id'][0], self.supplier_loc.id)
        self.assertEqual(payload['location_dest_id'][0], self.stock_loc.id)
        self.assertEqual(payload['company_id'][0], move.company_id.id)
        self.assertEqual(payload['origin'], move.origin or False)
        self.assertIs(payload['picked'], True)
        # datetime UTC "YYYY-MM-DD HH:MM:SS" (tanpa T/Z), sama dengan nilai DB
        for key in ('date', 'write_date'):
            self.assertRegex(payload[key], DT_RE, key)
        self.env.cr.execute("SELECT date, write_date FROM stock_move WHERE id = %s", [move.id])
        db_date, db_write_date = self.env.cr.fetchone()
        self.assertEqual(payload['date'], db_date.strftime('%Y-%m-%d %H:%M:%S'))
        self.assertEqual(payload['write_date'], db_write_date.strftime('%Y-%m-%d %H:%M:%S'))
        # JSON murni, tidak ada T/Z pada tanggal
        for key in ('date', 'write_date'):
            self.assertNotIn('T', payload[key])
            self.assertNotIn('Z', payload[key])
        self.assertEqual(json.loads(json.dumps(payload)), payload)

    def test_missing_relations_are_false(self):
        move = self.Move.create({
            'product_id': self.product.id, 'product_uom_qty': 1,
            'product_uom': self.product.uom_id.id,
            'location_id': self.stock_loc.id, 'location_dest_id': self.sub_loc.id,
        })
        payload = self._payload(move)
        self.assertIs(payload['picking_id'], False)
        self.assertIs(payload['picking_type_id'], False)
        self.assertIs(payload['origin'], False)
        self.assertEqual(json.loads(json.dumps(payload))['picking_id'], False)

    def test_payload_is_latest_state_not_snapshot(self):
        picking = self._make_picking(confirm=False)
        move = picking.move_ids
        self.assertEqual(self._payload(move)['product_uom_qty'], 10)
        move.product_uom_qty = 25
        self.assertEqual(self._payload(move)['product_uom_qty'], 25)
        self.assertEqual(self._payload(move)['state'], 'draft')

    def test_names_do_not_depend_on_user_language(self):
        move = self._make_picking(confirm=False).move_ids
        base = self._payload(move)
        fr = self.Queue.with_context(lang='fr_FR')._build_payloads(move.ids)[move.id]
        self.assertEqual(base, fr)

    def test_deleted_move_has_no_payload(self):
        move = self._make_picking(confirm=False).move_ids
        move_id = move.id
        move.unlink()
        self.assertEqual(self.Queue._build_payloads([move_id]), {})

    def test_archived_product_still_has_display_name(self):
        move = self._make_picking(confirm=False).move_ids
        move.product_id.active = False
        payload = self._payload(move)
        self.assertEqual(payload['product_id'][1], '[SYN-001] Sync Product')

    def _usage(self, move):
        payload = self._payload(move)
        return (payload['picking_type_code'], payload['location_usage'],
                payload['location_dest_usage'])

    def test_receipt_delivery_internal_codes(self):
        customer = self.env.ref('stock.stock_location_customers')
        out_type = self.env.ref('stock.picking_type_out', raise_if_not_found=False) \
            or self.env['stock.picking.type'].search([('code', '=', 'outgoing')], limit=1)
        receipt = self._make_picking(self.in_type, self.supplier_loc, self.stock_loc, 3).move_ids
        delivery = self._make_picking(out_type, self.stock_loc, customer, 3).move_ids
        internal = self._make_picking(self.int_type, self.stock_loc, self.sub_loc, 3).move_ids
        self.assertEqual(self._usage(receipt), ('incoming', 'supplier', 'internal'))
        self.assertEqual(self._usage(delivery), ('outgoing', 'internal', 'customer'))
        self.assertEqual(self._usage(internal), ('internal', 'internal', 'internal'))

    def test_move_without_picking_type_has_false_code(self):
        inventory = self.env['stock.location'].search([('usage', '=', 'inventory')], limit=1)
        move = self.Move.create({
            'product_id': self.product.id, 'product_uom_qty': 1,
            'product_uom': self.product.uom_id.id,
            'location_id': inventory.id, 'location_dest_id': self.stock_loc.id,
        })
        self.assertEqual(self._usage(move), (False, 'inventory', 'internal'))

    def test_picking_type_code_comes_from_move_not_picking(self):
        move = self.Move.create({
            'product_id': self.product.id, 'product_uom_qty': 1,
            'product_uom': self.product.uom_id.id, 'picking_type_id': self.in_type.id,
            'location_id': self.supplier_loc.id, 'location_dest_id': self.stock_loc.id,
        })
        self.assertIs(move.picking_id.id, False)
        self.assertEqual(self._payload(move)['picking_type_code'], 'incoming')

    def test_usage_values_are_raw_not_translated(self):
        move = self._make_picking(self.in_type, self.supplier_loc, self.stock_loc, 1,
                                  confirm=False).move_ids
        fr = self.Queue.with_context(lang='fr_FR')._build_payloads(move.ids)[move.id]
        self.assertEqual(fr['location_usage'], 'supplier')
