import json
import logging
import random
import time
import traceback
from contextlib import nullcontext
from datetime import datetime, timedelta
from urllib.parse import urlparse

import requests
from psycopg2 import errors as pg_errors

from odoo import _, api, fields, models, modules
from odoo.exceptions import UserError
from odoo.tools import SQL
from odoo.tools.misc import str2bool

_logger = logging.getLogger(__name__)

# Selalu pasang timeout; tanpa ini endpoint yang menggantung menahan worker cron.
REQUEST_TIMEOUT = 10

# Menit tunggu setelah kegagalan ke-1, ke-2, dst. Kegagalan di luar panjang
# list memakai nilai terakhir (mentok 240 menit).
BACKOFF_MINUTES = [1, 5, 15, 60, 240]
# Jitter positif (fraksi dari jeda backoff) supaya baris satu batch tidak
# jatuh tempo pada detik yang sama dan terklaim bersama lagi.
BACKOFF_JITTER = 0.1

PARAM_PREFIX = 'erdigma_stock_move_sync.'
DEFAULT_BATCH_SIZE = 50
DEFAULT_MAX_PAYLOAD_KB = 200
DEFAULT_MAX_ATTEMPTS = 6
MAX_ERROR_LENGTH = 1000
# Pemutus: setelah sekian kegagalan server berturut-turut (timeout, connection
# error, 5xx, 408, 429) run dihentikan dan pengiriman dijeda
# ``BREAKER_PAUSE_MINUTES`` (param ``paused_until``, ditulis hanya saat trip
# dan saat pulih). Sesudah jeda habis (half-open) SATU kegagalan langsung trip lagi.
MAX_CONSECUTIVE_NETWORK_FAILURES = 3
BREAKER_PAUSE_MINUTES = 5
# Hitungan berturut-turut (kegagalan server, move tunggal dead) yang dibawa antar
# callback dalam SATU trigger cron ({dbname: (cron_end_time, gagal, dead)}); runner Odoo 19 memanggil callback
# berkali-kali per trigger dan `run` dibuat ulang tiap callback. Di memori
# (bukan DB) supaya run yang sehat tidak menulis apa pun; trigger baru (nilai
# ``cron_end_time`` lain) mulai dari nol. Status trip yang harus bertahan lintas
# trigger ada di param ``paused_until``.
_CARRIED_FAILURES = {}
# Move tunggal yang berturut-turut menjadi dead dalam satu run: hentikan run
# (kemungkinan besar kontrak/payload ditolak sistemik, bukan data satu move).
MAX_CONSECUTIVE_DEAD = 5
# Baris dengan attempt_count sebanyak ini (sudah gagal berulang) dikirim dipecah
# bila batch-nya gagal 5xx lagi, supaya satu move peracun ketemu.
SUSPECT_ATTEMPTS = 2
# Kode 4xx yang berarti konfigurasi salah (token/URL/metode/content-type),
# bukan salah satu move: baris failed + backoff, run dihentikan, tidak pernah dead.
CONFIG_ERROR_CODES = (401, 403, 404, 405, 415)
# Baris in_flight yang tertinggal (worker mati) dipulihkan ke pending sesudah ini.
IN_FLIGHT_TIMEOUT_MINUTES = 10
# Transaksi klaim dan pencatatan hasil diulang bila PostgreSQL membatalkannya
# (serialization failure / deadlock) atau baris sedang dikunci transaksi user.
# Jeda (detik) sebelum percobaan ke-2, ke-3, dst; total 1 + len(...) percobaan.
TXN_RETRY_DELAYS = (0.5, 1.0, 2.0)
# Baris dirty log yang diserap ke antrean per transaksi (backfill besar tidak
# menjadi satu transaksi raksasa).
ABSORB_CHUNK_SIZE = 5000

# Field stock.move yang dikirim (format read() Odoo). `product_default_code`
# dan `picking_type_code` ditambahkan terpisah (lihat _build_payloads).
READ_FIELDS = [
    'write_date', 'date', 'reference', 'state',
    'picking_id', 'picking_type_id', 'product_id', 'product_uom',
    'product_uom_qty', 'quantity', 'location_id', 'location_dest_id',
    'company_id', 'origin', 'picked',
    'location_usage', 'location_dest_usage',
]


def endpoint_allowed(url):
    """Endpoint harus ``https://``; ``http://`` hanya untuk ``localhost`` dan
    ``127.0.0.1`` (uji lokal). Token ada di header, jadi tidak boleh lewat
    jaringan tanpa TLS."""
    try:
        parsed = urlparse((url or '').strip())
        host = parsed.hostname
    except ValueError:
        return False
    if not host:
        return False
    if parsed.scheme == 'https':
        return True
    return parsed.scheme == 'http' and host in ('localhost', '127.0.0.1')


class ErdigmaStockMoveQueue(models.Model):
    """Antrean "dirty move": satu baris per stock.move.

    Hook stock.move TIDAK menulis tabel ini: hook hanya menambah baris ke dirty
    log (``erdigma.stock.move.dirty``, append-only). Cron menyerap log itu ke
    sini (``_absorb_dirty``) sehingga hanya cron dan aksi manager yang menulis
    antrean. Tidak ada FK dari tabel ini ke ``stock_move`` (menghapus move tidak
    menyentuh antrean).

    Alur status::

        pending --klaim--> in_flight --200 ok--> sent
           ^                   |  \\--5xx/timeout/dll--> failed --jatuh tempo--> (klaim lagi)
           |                   \\--error permanen------> dead
           +--move berubah lagi saat in_flight / setelah sent

    ``max_attempts`` hanya membatasi KENAIKAN tingkat backoff (1/5/15/60/240
    menit; tidak pernah lebih dari tingkat ke-``max_attempts``). Error
    sementara (5xx, 408, 429, timeout, connection error, 3xx, 200 tanpa
    ``ok:true``, juga 401/403/404/405/415 karena salah konfigurasi) TIDAK pernah
    menjadikan baris ``dead``, berapa kali pun gagal: tetap ``failed`` dan
    dicoba lagi sesuai backoff. ``dead`` hanya untuk error permanen: 4xx lain
    (termasuk 400/413) pada move tunggal setelah batch dipecah (bisect), atau
    move sudah dihapus tanpa tombstone. Baris ``dead`` hanya dikirim lagi lewat
    tombol Kirim Ulang atau wizard backfill.

    Move yang dihapus: hook ``stock.move.unlink`` menyimpan tombstone (payload
    terakhir dengan ``state=cancel``) di dirty log; penyerapan meneruskannya ke
    ``tombstone_payload`` dan pengirim mengirimnya sebagai upsert biasa. Move
    yang dihapus sebelum pernah dikirim/dicoba tidak dikirim: barisnya dibuang
    (``drop``) oleh pengirim.
    """
    _name = 'erdigma.stock.move.queue'
    _description = 'Erdigma Stock Move Sync Queue'
    _order = 'id desc'

    # Sengaja Integer biasa (bukan FK) supaya baris tetap ada walau move dihapus
    # dan unlink stock.move tidak pernah menyentuh tabel ini. Field relasional
    # di bawah hanya untuk tampilan (compute, tidak disimpan).
    move_id = fields.Integer(string='Move ID', required=True, readonly=True, copy=False)
    stock_move_id = fields.Many2one(
        'stock.move', string='Stock Move', compute='_compute_stock_move_info',
        search='_search_stock_move_id', readonly=True)
    picking_id = fields.Many2one(
        'stock.picking', string='Transfer', compute='_compute_stock_move_info',
        search='_search_picking_id', readonly=True)
    picking_type_id = fields.Many2one(
        'stock.picking.type', string='Operation Type', compute='_compute_stock_move_info',
        search='_search_picking_type_id', readonly=True)
    product_id = fields.Many2one(
        'product.product', string='Product', compute='_compute_stock_move_info',
        search='_search_product_id', readonly=True)
    company_id = fields.Many2one(
        'res.company', string='Company', required=True, index=True, readonly=True)
    state = fields.Selection(
        [('pending', 'Pending'), ('in_flight', 'In Flight'), ('sent', 'Sent'),
         ('failed', 'Failed'), ('dead', 'Dead')],
        string='Status', required=True, default='pending', index=True,
        copy=False, readonly=True)
    dirty_seq = fields.Integer(
        string='Dirty Seq', default=1, copy=False, readonly=True,
        help="Naik setiap move berubah. Dibanding claimed_seq saat hasil kirim dicatat.")
    claimed_seq = fields.Integer(
        string='Claimed Seq', default=0, copy=False, readonly=True,
        help="Nilai dirty_seq saat baris diklaim untuk dikirim.")
    attempt_count = fields.Integer(string='Attempts', default=0, copy=False, readonly=True)
    next_attempt_at = fields.Datetime(
        string='Next Attempt', default=fields.Datetime.now, copy=False, readonly=True)
    last_attempt_at = fields.Datetime(string='Last Attempt', copy=False, readonly=True)
    sent_at = fields.Datetime(string='Sent At', copy=False, readonly=True)
    last_response_code = fields.Integer(string='Last HTTP Code', copy=False, readonly=True)
    last_error = fields.Text(string='Last Error', copy=False, readonly=True)
    send_attempted = fields.Boolean(
        string='Send Attempted', default=False, copy=False, readonly=True,
        help="True sesudah baris (payload move atau tombstone) pernah masuk pengiriman HTTP; "
             "diset dan di-commit SEBELUM POST. Penanda bahwa Erdigma mungkin sudah menyimpan "
             "move ini (hasil bisa ambigu: worker mati, exception sesudah POST). Beda dengan "
             "claimed_seq yang juga terisi saat klaim baris yang move-nya sudah hilang.")
    last_payload = fields.Json(
        string='Last Payload', readonly=True, copy=False,
        help="Objek move yang terakhir dikirim (bukan snapshot saat perubahan).")
    last_sent_write_date = fields.Datetime(
        string='Last Sent write_date', copy=False, readonly=True,
        help="write_date move pada payload yang terakhir diterima Erdigma.")
    last_info = fields.Char(
        string='Last Info', copy=False, readonly=True,
        help="Catatan hasil kirim yang bukan error, mis. Erdigma melewati (skipped) sebagian "
             "isi batch karena versi tersimpan lebih baru. Berlaku untuk seluruh batch.")
    tombstone_payload = fields.Json(
        string='Tombstone Payload', copy=False, readonly=True,
        help="Payload move yang dihapus (state cancel). Diisi saat penyerapan dirty log; "
             "dikirim bila move sudah tidak ada.")
    display_reference = fields.Char(
        string='Reference', compute='_compute_display_reference',
        help="Referensi transfer/move. Untuk move yang sudah dihapus diambil dari payload.")
    last_payload_pretty = fields.Text(
        string='Last Payload (JSON)', compute='_compute_last_payload_pretty')

    _move_id_uniq = models.Constraint(
        'UNIQUE (move_id)',
        'Move ini sudah ada di antrean.',
    )
    _state_due_idx = models.Index('(state, next_attempt_at)')

    @api.depends('last_payload')
    def _compute_last_payload_pretty(self):
        for rec in self:
            rec.last_payload_pretty = (
                json.dumps(rec.last_payload, indent=2, ensure_ascii=False)
                if rec.last_payload else False)

    @api.depends('move_id', 'last_payload', 'tombstone_payload')
    def _compute_display_reference(self):
        moves = self.env['stock.move'].sudo().browse(self.mapped('move_id')).exists()
        by_id = {move.id: move for move in moves}
        for rec in self:
            move = by_id.get(rec.move_id)
            ref = move.reference if move else False
            if not ref:
                for payload in (rec.tombstone_payload, rec.last_payload):
                    value = payload.get('reference') if isinstance(payload, dict) else False
                    if value and isinstance(value, str):
                        ref = value
                        break
            rec.display_reference = ref or False

    @api.depends('move_id')
    def _compute_stock_move_info(self):
        """Info tampilan dari move (kosong bila move sudah dihapus). Tanpa FK:
        baca langsung dari ``stock.move`` dalam satu browse + exists."""
        moves = self.env['stock.move'].sudo().browse(self.mapped('move_id')).exists()
        by_id = {move.id: move for move in moves}
        for rec in self:
            move = by_id.get(rec.move_id)
            rec.stock_move_id = move
            rec.picking_id = move.picking_id if move else False
            rec.picking_type_id = move.picking_type_id if move else False
            rec.product_id = move.product_id if move else False

    def _search_via_move(self, move_domain):
        """Domain antrean untuk baris yang move-nya cocok dengan ``move_domain``
        (subquery, bukan daftar id)."""
        moves = self.env['stock.move'].sudo().with_context(active_test=False)._search(move_domain)
        return [('move_id', 'in', moves)]

    def _search_stock_move_id(self, operator, value):
        if operator == 'any':
            return self._search_via_move(value)
        if operator in ('in', '='):
            values = [value] if operator == '=' else list(value)
            domain = [('move_id', 'in', [i for i in values if i])]
            if not all(values):
                # False = baris yang move-nya sudah tidak ada
                domain = ['|'] + domain + ['!'] + self._search_via_move([])
            return domain
        if operator in ('ilike', 'like', '=ilike', '=like'):
            return self._search_via_move([('display_name', operator, value)])
        return NotImplemented  # operator negatif: ORM memakai kebalikannya

    def _search_picking_id(self, operator, value):
        return self._search_move_field('picking_id', operator, value)

    def _search_picking_type_id(self, operator, value):
        return self._search_move_field('picking_type_id', operator, value)

    def _search_product_id(self, operator, value):
        return self._search_move_field('product_id', operator, value)

    def _search_move_field(self, fname, operator, value):
        if operator in ('not in', '!=', 'not ilike', 'not like', 'not any'):
            return NotImplemented  # operator negatif: ORM memakai kebalikannya
        return self._search_via_move([(fname, operator, value)])

    @api.depends('move_id')
    def _compute_display_name(self):
        moves = self.env['stock.move'].sudo().browse(self.mapped('move_id')).exists()
        by_id = {move.id: move for move in moves}
        for rec in self:
            move = by_id.get(rec.move_id)
            if move:
                rec.display_name = '%s (#%s)' % (move.reference or _('Move'), rec.move_id)
            else:
                rec.display_name = _('Move #%s (dihapus)', rec.move_id)

    # ------------------------------------------------------------------
    # Konfigurasi (ir.config_parameter)
    # ------------------------------------------------------------------
    @api.model
    def _get_sync_config(self):
        """Baca konfigurasi dari ir.config_parameter. Token hanya lewat sini,
        jangan pernah di-log."""
        params = self.env['ir.config_parameter'].sudo()

        def _int(key, default):
            try:
                value = int(params.get_param(PARAM_PREFIX + key) or default)
            except (TypeError, ValueError):
                value = default
            return value if value >= 1 else default

        raw_ids = params.get_param(PARAM_PREFIX + 'company_ids') or ''
        company_ids = [int(x) for x in raw_ids.split(',') if x.strip().isdigit()]
        try:
            paused_until = fields.Datetime.to_datetime(
                params.get_param(PARAM_PREFIX + 'paused_until') or False) or None
        except (TypeError, ValueError):
            paused_until = None
        return {
            # ada (walau sudah lewat) = pemutus sedang trip / half-open
            'paused_until': paused_until,
            'active': str2bool(params.get_param(PARAM_PREFIX + 'active'), False),
            'endpoint': (params.get_param(PARAM_PREFIX + 'endpoint_url') or '').strip(),
            'token': (params.get_param(PARAM_PREFIX + 'token') or '').strip(),
            'batch_size': _int('batch_size', DEFAULT_BATCH_SIZE),
            'max_payload_kb': _int('max_payload_kb', DEFAULT_MAX_PAYLOAD_KB),
            'max_attempts': _int('max_attempts', DEFAULT_MAX_ATTEMPTS),
            'company_ids': company_ids,
        }

    # ------------------------------------------------------------------
    # Enqueue (hook stock.move / stock.move.line): append-only ke dirty log
    # ------------------------------------------------------------------
    @api.model
    def _enqueue_moves(self, move_ids):
        """Tandai move "kotor" di transaksi pemanggil dengan SATU statement
        ``INSERT ... SELECT`` ke ``erdigma_stock_move_dirty`` (tanpa ORM create).

        Jalur panas transaksi user: HANYA menambah baris baru, tidak pernah
        UPDATE/DELETE, tidak mengunci apa pun (juga tidak ``stock_move``), dan
        tidak menyentuh tabel antrean yang ditulis cron. Maka tidak ada
        serialization failure atau deadlock yang disebabkan modul ini.
        Cron menyerap log ke antrean (``_absorb_dirty``).

        Move yang tidak ada di ``stock_move`` dilewati. Id ganda boleh (hanya
        menambah ``dirty_seq`` saat diserap). Tidak membaca payload.
        """
        ids = sorted({i for i in move_ids if isinstance(i, int) and not isinstance(i, bool) and i})
        if not ids:
            return
        self.env.cr.execute(SQL(
            """
            INSERT INTO %(dirty)s (move_id, company_id, create_date)
            SELECT m.id, m.company_id, (NOW() AT TIME ZONE 'UTC')
              FROM stock_move m
             WHERE m.id = ANY(%(ids)s)
            """,
            dirty=SQL.identifier(self.env['erdigma.stock.move.dirty']._table), ids=ids,
        ))

    @api.model
    def _build_tombstones(self, move_ids):
        """{move_id: payload tombstone} untuk move yang masih ada. Dipanggil
        SEBELUM unlink (payload dibaca dari move yang masih ada).

        Tombstone = payload biasa dengan ``state = 'cancel'`` dan
        ``deleted = true``; kontrak Erdigma tidak punya operasi hapus, jadi
        dikirim sebagai upsert biasa. ``write_date`` harus LEBIH BARU (dalam
        detik) daripada versi mana pun yang pernah terkirim, kalau tidak
        Erdigma melewatinya (``skipped``): ``max(sekarang, write_date move + 1
        detik)`` setelah keduanya dipotong ke detik. ``_action_cancel`` di
        transaksi yang sama bisa membuat write_date move = sekarang, dan versi
        terkirim sebelumnya bisa berada di detik yang sama.
        """
        ids = [i for i in move_ids if isinstance(i, int) and not isinstance(i, bool) and i]
        if not ids:
            return {}
        payloads = self._build_payloads(ids)
        now = self.env.cr.now().replace(microsecond=0)
        for payload in payloads.values():
            last = fields.Datetime.to_datetime(payload.get('write_date') or now)
            payload.update(
                state='cancel', deleted=True,
                write_date=fields.Datetime.to_string(max(now, last + timedelta(seconds=1))))
        return payloads

    @api.model
    def _enqueue_tombstones(self, payloads):
        """Satu ``INSERT`` ke dirty log untuk semua tombstone ({move_id: payload}),
        sesudah ``super().unlink()`` berhasil, di transaksi yang sama (rollback
        ikut membatalkan). Hanya INSERT; tidak ada UPDATE/DELETE/lock tabel modul."""
        if not payloads:
            return
        rows = sorted(payloads.items())
        self.env.cr.execute(SQL(
            """
            INSERT INTO %(dirty)s (move_id, company_id, tombstone_payload, create_date)
            SELECT t.move_id, t.company_id, t.payload::jsonb, (NOW() AT TIME ZONE 'UTC')
              FROM unnest(%(ids)s::int[], %(companies)s::int[], %(payloads)s::text[])
                   AS t(move_id, company_id, payload)
            """,
            dirty=SQL.identifier(self.env['erdigma.stock.move.dirty']._table),
            ids=[move_id for move_id, _p in rows],
            companies=[(p.get('company_id') or [None])[0] for _id, p in rows],
            payloads=[json.dumps(p, ensure_ascii=False) for _id, p in rows],
        ))

    # ------------------------------------------------------------------
    # Upsert ke antrean: hanya cron (penyerapan) dan aksi manager (backfill)
    # ------------------------------------------------------------------
    def _upsert_sql(self, source, force):
        """SQL ``INSERT ... ON CONFLICT`` ke antrean dari ``source`` (SQL dengan
        kolom ``move_id, company_id, cnt, tombstone``; ``cnt`` = berapa kali move
        kotor, ``tombstone`` = payload tombstone atau NULL).

        * baris baru: ``pending``, ``dirty_seq = cnt``, jatuh tempo sekarang.
        * baris ``sent`` kembali ``pending`` (jatuh tempo sekarang, attempt 0).
        * baris ``failed`` TIDAK di-reset backoff-nya: hanya ``dirty_seq`` naik,
          supaya Erdigma yang sedang down tidak dibanjiri request.
        * baris ``dead`` tetap ``dead`` (hanya ``dirty_seq`` naik); kirim ulang
          manual atau lewat wizard backfill.
        * baris ``in_flight``: hanya ``dirty_seq`` naik; saat hasil kirim dicatat
          baris kembali ``pending`` karena ``dirty_seq != claimed_seq``.
        * ``force=True`` (wizard backfill): semua baris selain ``in_flight``
          dipaksa ``pending`` dan jatuh tempo sekarang.
        * tombstone: disimpan di ``tombstone_payload``; baris ``sent`` atau
          ``dead`` dihidupkan lagi (``pending``) karena ada yang harus dikirim.
          Baris yang tidak pernah terkirim dibuang pengirim (bukan di sini).

        Id diurutkan naik (ORDER BY) supaya urutan kunci antrean sama di semua
        jalur. Tidak menyentuh ``stock_move`` (tanpa FK maupun join).
        """
        reset = SQL("q.state NOT IN ('in_flight')") if force else SQL("q.state = 'sent'")
        reset = SQL(
            "(%s OR (EXCLUDED.tombstone_payload IS NOT NULL AND q.state IN ('sent', 'dead')))",
            reset)
        now = fields.Datetime.now()
        uid = self.env.uid
        return SQL(
            """
            %(source)s
            INSERT INTO %(table)s AS q
                   (move_id, company_id, state, dirty_seq, claimed_seq, attempt_count,
                    next_attempt_at, tombstone_payload,
                    create_uid, create_date, write_uid, write_date)
            SELECT s.move_id, s.company_id, 'pending', s.cnt, 0, 0,
                   %(now)s, s.tombstone, %(uid)s, %(now)s, %(uid)s, %(now)s
              FROM src s
             ORDER BY s.move_id
            ON CONFLICT (move_id) DO UPDATE SET
                   dirty_seq = q.dirty_seq + EXCLUDED.dirty_seq,
                   state = CASE WHEN %(reset)s THEN 'pending' ELSE q.state END,
                   attempt_count = CASE WHEN %(reset)s THEN 0 ELSE q.attempt_count END,
                   next_attempt_at = CASE WHEN %(reset)s THEN EXCLUDED.next_attempt_at
                                          ELSE q.next_attempt_at END,
                   tombstone_payload = COALESCE(EXCLUDED.tombstone_payload, q.tombstone_payload),
                   write_uid = EXCLUDED.write_uid,
                   write_date = EXCLUDED.write_date
            """,
            source=source, table=SQL.identifier(self._table),
            now=now, uid=uid, reset=reset,
        )

    @api.model
    def _force_enqueue_moves(self, move_ids):
        """Wizard backfill (manager, bukan jalur panas): tulis langsung ke antrean,
        semua baris selain ``in_flight`` dipaksa ``pending``. Move yang tidak ada
        di ``stock_move`` dilewati."""
        ids = sorted({i for i in move_ids if isinstance(i, int) and not isinstance(i, bool) and i})
        if not ids:
            return
        self.env.flush_all()
        self.env.cr.execute(self._upsert_sql(SQL(
            """
            WITH src AS (
                 SELECT id AS move_id, company_id, 1 AS cnt, NULL::jsonb AS tombstone
                   FROM stock_move WHERE id = ANY(%s))
            """, ids), force=True))
        self.invalidate_model(flush=False)

    @api.model
    def _absorb_once(self, limit):
        """Satu chunk penyerapan = satu transaksi pendek: ``DELETE ... RETURNING``
        paling banyak ``limit`` baris dirty log (``FOR UPDATE SKIP LOCKED``,
        urut id), digabung per move, lalu upsert ke antrean, lalu commit.
        Mengembalikan jumlah move yang diupsert (0 = log kosong). User hanya
        meng-INSERT baris baru, jadi DELETE ini tidak pernah bentrok dengan
        transaksi user."""
        self.env.flush_all()
        dirty = SQL.identifier(self.env['erdigma.stock.move.dirty']._table)
        self.env.cr.execute(self._upsert_sql(SQL(
            """
            WITH picked AS MATERIALIZED (
                 SELECT id FROM %(dirty)s ORDER BY id LIMIT %(limit)s
                   FOR UPDATE SKIP LOCKED),
            taken AS (
                 DELETE FROM %(dirty)s
                  WHERE id IN (SELECT id FROM picked)
                 RETURNING id, move_id, company_id, tombstone_payload),
            src AS (
                 SELECT move_id, COUNT(*) AS cnt,
                        (ARRAY_AGG(company_id ORDER BY id DESC))[1] AS company_id,
                        (ARRAY_AGG(tombstone_payload ORDER BY id DESC)
                            FILTER (WHERE tombstone_payload IS NOT NULL))[1] AS tombstone
                   FROM taken GROUP BY move_id)
            """, dirty=dirty, limit=limit), force=False))
        absorbed = self.env.cr.rowcount
        self.invalidate_model(flush=False)
        self._commit_txn()
        return absorbed

    @api.model
    def _absorb_dirty(self, deadline=None):
        """Serap dirty log ke antrean, per chunk ``ABSORB_CHUNK_SIZE`` (satu
        transaksi per chunk), sampai log kosong atau ``deadline``
        (``time.monotonic``) lewat. Serialization failure/deadlock (hanya
        mungkin lawan manager) diulang; bila tetap gagal, log WARNING dan
        berhenti tanpa melempar (diserap run berikutnya). Mengembalikan jumlah
        move yang diupsert."""
        total = 0
        # tutup transaksi pemanggil: snapshot REPEATABLE READ yang lama tidak
        # melihat baris dirty yang baru committed
        self._commit_txn()
        while deadline is None or time.monotonic() < deadline:
            absorbed = None
            for delay in (0,) + TXN_RETRY_DELAYS:
                if delay:
                    time.sleep(delay)
                ok, absorbed = self._try_txn(lambda: self._absorb_once(ABSORB_CHUNK_SIZE))
                if ok:
                    break
            else:
                _logger.warning(
                    "Erdigma stock move sync: penyerapan dirty log gagal %d kali "
                    "(serialization/deadlock); dicoba lagi di run berikutnya.",
                    len(TXN_RETRY_DELAYS) + 1)
                return total
            if not absorbed:
                break
            total += absorbed
        return total

    # ------------------------------------------------------------------
    # Payload (dibangun saat kirim: state terbaru wins)
    # ------------------------------------------------------------------
    @staticmethod
    def _normalize_read_value(value):
        if isinstance(value, tuple):
            return list(value)
        if isinstance(value, datetime):
            return fields.Datetime.to_string(value)
        return value

    @api.model
    def _build_payloads(self, move_ids):
        """{move_id: payload dict} untuk move yang masih ada. Nama dalam en_US
        supaya tidak bergantung bahasa user. Field many2one -> ``[id, name]``
        atau ``false``; datetime -> ``"YYYY-MM-DD HH:MM:SS"`` UTC."""
        moves = self.env['stock.move'].sudo().with_context(
            lang='en_US', active_test=False, display_default_code=True,
            formatted_display_name=False, partner_id=False,
        ).browse(move_ids).exists()
        payloads = {}
        for vals in moves.read(READ_FIELDS):
            payloads[vals['id']] = {
                key: self._normalize_read_value(value) for key, value in vals.items()}
        for move in moves:
            payloads[move.id]['product_default_code'] = move.product_id.default_code or False
            # Dari picking_type_id milik MOVE (bukan picking_code, yang lewat picking_id).
            payloads[move.id]['picking_type_code'] = move.picking_type_id.code or False
        return payloads

    @staticmethod
    def _dump(obj):
        return json.dumps(obj, ensure_ascii=False, separators=(',', ':')).encode('utf-8')

    @api.model
    def _split_by_size(self, items, batch_size, max_bytes):
        """items: list of (record, payload). Kelompokkan menjadi chunk yang
        masing-masing <= batch_size move dan <= max_bytes byte JSON. Move yang
        sendirian melebihi batas tetap dikirim sendiri (akan 413 -> dead)."""
        chunks, current, current_size = [], [], 2  # '[' dan ']'
        for item in items:
            size = len(self._dump(item[1]))
            extra = size + (1 if current else 0)  # koma pemisah
            if current and (len(current) >= batch_size or current_size + extra > max_bytes):
                chunks.append(current)
                current, current_size = [], 2
                extra = size
            current.append(item)
            current_size += extra
        if current:
            chunks.append(current)
        return chunks

    # ------------------------------------------------------------------
    # Pengiriman (cron)
    # ------------------------------------------------------------------
    @api.model
    def _commit(self, processed=0, remaining=None):
        """Commit. Di test (TransactionCase) cr.commit() dilarang Odoo, jadi
        cukup flush. Di luar test, ``ir.cron._commit_progress`` meng-commit
        sekaligus melaporkan progress ke ir.cron; mengembalikan sisa waktu
        cron (detik, ``inf`` bila dipanggil di luar cron)."""
        if modules.module.current_test:
            self.env.flush_all()
            return float('inf')
        return self.env['ir.cron']._commit_progress(processed, remaining=remaining)

    def _company_clause(self, config):
        if config['company_ids']:
            return SQL("AND company_id IN %s", tuple(config['company_ids']))
        return SQL("")

    @api.model
    def _recover_stale_in_flight(self):
        """Baris in_flight yang tertinggal (worker mati) kembali pending."""
        threshold = fields.Datetime.now() - timedelta(minutes=IN_FLIGHT_TIMEOUT_MINUTES)
        self.env.flush_all()
        self.env.cr.execute(SQL(
            """
            UPDATE %s SET state = 'pending', next_attempt_at = %s
             WHERE state = 'in_flight' AND last_attempt_at < %s
            """,
            SQL.identifier(self._table), fields.Datetime.now(), threshold,
        ))
        if self.env.cr.rowcount:
            _logger.warning(
                "Erdigma stock move sync: %d baris in_flight lama dipulihkan ke pending.",
                self.env.cr.rowcount)
            self.invalidate_model()

    @api.model
    def _commit_txn(self):
        """Akhiri transaksi percobaan: commit (di test cukup flush, lihat ``_commit``)."""
        if modules.module.current_test:
            self.env.flush_all()
        else:
            self.env.cr.commit()

    def _try_txn(self, func):
        """Jalankan ``func()`` sebagai satu transaksi. Mengembalikan
        ``(True, hasil)``; bila PostgreSQL membatalkan transaksi (serialization
        failure atau deadlock) transaksi di-rollback dan hasilnya
        ``(False, None)`` supaya pemanggil bisa mengulang dengan snapshot baru.
        Error lain dilempar seperti biasa.

        Di luar test rollback memang harus rollback penuh: savepoint tidak
        cukup karena di REPEATABLE READ snapshot lama tetap dipakai. Di
        TransactionCase ``cr.rollback()`` dilarang, jadi percobaan dibungkus
        savepoint."""
        in_test = bool(modules.module.current_test)
        try:
            with self.env.cr.savepoint() if in_test else nullcontext():
                return True, func()
        except (pg_errors.SerializationFailure, pg_errors.DeadlockDetected) as exc:
            if not in_test:
                self.env.cr.rollback()
            self.env.invalidate_all()
            _logger.info(
                "Erdigma stock move sync: transaksi dibatalkan PostgreSQL (%s); diulang.",
                type(exc).__name__)
            return False, None

    @api.model
    def _claim_batch(self, config):
        """Klaim sampai ``batch_size`` baris jatuh tempo dengan SATU statement
        (``FOR UPDATE SKIP LOCKED``), ubah ke in_flight dan catat
        ``claimed_seq``. Pemanggil commit sesudahnya sehingga lock dilepas
        sebelum HTTP berjalan. Bila transaksi dibatalkan PostgreSQL (baris
        berubah setelah snapshot) diulang; bila tetap gagal hasilnya kosong dan
        run berakhir tanpa exception (baris diambil run berikutnya)."""
        for delay in (0,) + TXN_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            ok, claimed = self._try_txn(lambda: self._claim_once(config))
            if ok:
                return claimed
        _logger.warning(
            "Erdigma stock move sync: klaim batch gagal %d kali (serialization/deadlock); "
            "dicoba lagi di run berikutnya.", len(TXN_RETRY_DELAYS) + 1)
        return self.browse()

    @api.model
    def _claim_once(self, config):
        self.env.flush_all()
        now = fields.Datetime.now()
        rows = self.env.execute_query(SQL(
            """
            WITH due AS MATERIALIZED (
                 SELECT id FROM %(table)s
                  WHERE state IN ('pending', 'failed')
                    AND next_attempt_at <= %(now)s
                    %(company)s
                  ORDER BY next_attempt_at, id
                  LIMIT %(limit)s
                    FOR UPDATE SKIP LOCKED)
            UPDATE %(table)s AS q
               SET state = 'in_flight', claimed_seq = q.dirty_seq,
                   last_attempt_at = %(now)s, write_date = %(now)s
              FROM due
             WHERE q.id = due.id
            RETURNING q.id
            """,
            table=SQL.identifier(self._table), now=now, limit=config['batch_size'],
            company=self._company_clause(config),
        ))
        self.invalidate_model()
        return self.browse(sorted(row[0] for row in rows)).sorted('move_id')

    @api.model
    def _count_due(self, config):
        self.env.flush_all()
        rows = self.env.execute_query(SQL(
            """
            SELECT COUNT(*) FROM %s
             WHERE state IN ('pending', 'failed') AND next_attempt_at <= %s %s
            """,
            SQL.identifier(self._table), fields.Datetime.now(), self._company_clause(config),
        ))
        return rows[0][0] if rows else 0

    @staticmethod
    def _new_run(half_open=False, paused=False, failures=0, dead_streak=0):
        """State satu panggilan callback cron. ``half_open``: pemutus baru lepas
        dari jeda, jadi SATU kegagalan server langsung trip lagi. ``paused``:
        param ``paused_until`` sedang ada (perlu dihapus saat pulih).
        ``failures``, ``dead_streak``: hitungan berturut-turut yang dibawa dari
        callback sebelumnya dalam trigger yang sama."""
        return {
            'net_failures': failures,
            'breaker_limit': 1 if half_open else MAX_CONSECUTIVE_NETWORK_FAILURES,
            'abort': False, 'reason': '', 'trip': False,
            'recovered': False, 'paused': paused,
            'dead_streak': dead_streak,
        }

    def _set_paused_until(self, until):
        """Tulis/hapus param ``paused_until`` dan commit. Hanya dipanggil saat trip
        dan saat pulih (menulis ``ir.config_parameter`` membersihkan cache
        registry, jadi tidak boleh tiap run)."""
        self.env['ir.config_parameter'].sudo().set_param(
            PARAM_PREFIX + 'paused_until', fields.Datetime.to_string(until) if until else False)
        self._commit_txn()

    def _after_batch(self, run, cron_end=None):
        """Terapkan hasil pemutus sesudah satu batch: trip -> jeda, pulih -> hapus
        jeda; bawa hitungan kegagalan ke callback berikutnya dalam trigger ini."""
        dbname = self.env.cr.dbname
        if cron_end is not None and not run['trip'] and (run['net_failures'] or run['dead_streak']):
            _CARRIED_FAILURES[dbname] = (cron_end, run['net_failures'], run['dead_streak'])
        else:
            _CARRIED_FAILURES.pop(dbname, None)
        if run['trip']:
            run['trip'] = False
            run['paused'] = True
            run['recovered'] = False
            run['net_failures'] = 0
            until = fields.Datetime.now() + timedelta(minutes=BREAKER_PAUSE_MINUTES)
            self._set_paused_until(until)
            _logger.warning(
                "Erdigma stock move sync: %s; pengiriman dijeda %d menit (sampai %s UTC).",
                run['reason'], BREAKER_PAUSE_MINUTES, fields.Datetime.to_string(until))
        elif run['recovered'] and run['paused']:
            run['paused'] = False
            self._set_paused_until(False)
            _logger.info("Erdigma stock move sync: Erdigma merespons lagi; jeda pengiriman dicabut.")

    @api.model
    def _cron_send_queue(self):
        """Entry point ir.cron. Langkah pertama SELALU menyerap dirty log ke
        antrean (juga bila pengiriman nonaktif/belum dikonfigurasi, supaya
        tabel dirty tidak tumbuh tanpa batas; antrean tetap satu baris per
        move). Pengiriman no-op bila nonaktif, endpoint kosong/bukan https, token
        kosong, atau pemutus sedang menjeda (``paused_until``).

        Odoo 19 (``ir.cron._run_job``) memanggil callback ini lagi sampai 10x
        selama ``done > 0`` dan ``remaining > 0``, dengan jatah waktu 10 detik
        yang dilaporkan ``_commit_progress``. Karena itu: (1) run berhenti
        sesudah batch bila jatah itu habis; (2) saat run dihentikan (breaker,
        konfigurasi salah, banyak move ditolak) dilaporkan ``remaining=0``
        supaya runner TIDAK memanggil callback lagi; (3) hitungan kegagalan
        dibawa antar callback dalam satu trigger (``_CARRIED_FAILURES``, di
        memori, dikenali dari ``cron_end_time``) dan status trip disimpan di
        param ``paused_until`` (bertahan lintas trigger dan proses)."""
        self = self.sudo()
        # batas waktu absolut (time.monotonic) dari runner cron; None di luar cron
        cron_end = self.env.context.get('cron_end_time')
        absorbed = self._absorb_dirty(cron_end)
        if absorbed:
            _logger.info("Erdigma stock move sync: %d move diserap dari dirty log.", absorbed)
        config = self._get_sync_config()
        if not config['active']:
            _logger.debug("Erdigma stock move sync nonaktif; pengiriman dilewati.")
            return
        if not config['endpoint']:
            _logger.warning("Erdigma stock move sync aktif tetapi endpoint kosong; cron dilewati.")
            return
        if not endpoint_allowed(config['endpoint']):
            _logger.warning(
                "Endpoint Erdigma stock move sync harus https:// (http:// hanya untuk "
                "localhost/127.0.0.1); cron dilewati.")
            return
        if not config['token']:
            _logger.warning("Erdigma stock move sync aktif tetapi token kosong; cron dilewati.")
            return
        paused_until = config['paused_until']
        if paused_until and paused_until > fields.Datetime.now():
            _logger.info(
                "Erdigma stock move sync: pengiriman dijeda pemutus sampai %s UTC.",
                fields.Datetime.to_string(paused_until))
            return

        self._recover_stale_in_flight()
        carried = _CARRIED_FAILURES.get(self.env.cr.dbname)
        if not carried or cron_end is None or carried[0] != cron_end:
            carried = (None, 0, 0)  # trigger baru atau dipanggil di luar cron
        run = self._new_run(
            half_open=bool(paused_until), paused=bool(paused_until),
            failures=carried[1], dead_streak=carried[2])
        total = 0
        while True:
            claimed = self._claim_batch(config)
            if not claimed:
                break
            # lepas lock klaim sebelum HTTP; sampai transaksi hasil, baris
            # dilindungi state in_flight (bukan lock database)
            self._commit()
            self._process_batch(claimed, config, run)
            total += len(claimed)
            self._after_batch(run, cron_end)
            # perubahan selama pengiriman (dirty log) masuk antrean sebelum klaim berikutnya
            self._absorb_dirty(cron_end)
            # run dihentikan -> remaining=0: runner tidak memanggil callback lagi
            left = self._commit(len(claimed), remaining=0 if run['abort'] else self._count_due(config))
            if run['abort']:
                _logger.warning(
                    "Erdigma stock move sync: run dihentikan (%s); sisa baris diproses di "
                    "trigger berikutnya.", run['reason'])
                break
            if left <= 0:
                _logger.info("Waktu cron habis; sisa baris diproses di run berikutnya.")
                break
        if total:
            _logger.info("Erdigma stock move sync: %d baris diproses.", total)
        elif paused_until and run['paused'] and not self._count_due(config):
            # jeda sudah lewat dan tidak ada yang perlu dikirim: hapus param supaya
            # run berikutnya tidak half-open selamanya
            self._set_paused_until(False)

    @staticmethod
    def _scrub(text, token, limit=MAX_ERROR_LENGTH):
        """Bersihkan teks sebelum disimpan/di-log: buang NUL (PostgreSQL menolak
        \\x00 di kolom text), ganti karakter yang tidak bisa di-encode UTF-8
        (mis. surrogate sendirian), tutup token, lalu potong panjang."""
        try:
            text = str(text)
        except Exception:  # noqa: BLE001 - __str__ buatan yang melempar
            text = '<tidak bisa ditampilkan>'
        # NUL dibuang dulu agar tidak menyelipkan karakter di tengah token
        text = text.replace('\x00', '')
        text = text.encode('utf-8', 'replace').decode('utf-8')
        if token:
            text = text.replace(token, '***')
        return text if limit is None else text[:limit]

    @staticmethod
    def _backoff_minutes(attempt, max_attempts):
        """Menit tunggu setelah kegagalan ke-``attempt``. Tingkat backoff
        berhenti naik di ``max_attempts`` (atau di 240 menit)."""
        level = max(min(attempt, max_attempts, len(BACKOFF_MINUTES)), 1)
        return BACKOFF_MINUTES[level - 1]

    @classmethod
    def _next_attempt(cls, now, attempt, max_attempts):
        """Waktu percobaan berikut: backoff + jitter positif (maks ``BACKOFF_JITTER``
        dari jeda) supaya satu batch yang gagal bersama tidak jatuh tempo pada
        detik yang sama dan terklaim bersama lagi."""
        seconds = cls._backoff_minutes(attempt, max_attempts) * 60
        return now + timedelta(seconds=seconds + random.uniform(0, seconds * BACKOFF_JITTER))

    # -- pengiriman satu batch ------------------------------------------
    def _process_batch(self, claimed, config, run):
        """Bangun payload, kirim, lalu catat hasil di transaksi baru. Tidak
        pernah melempar: kegagalan tak terduga menjadikan baris ``failed``."""
        token = config['token']
        try:
            results = self._prepare_and_send(claimed, config, run)
        except Exception as exc:  # noqa: BLE001 - isolasi per batch
            trace = self._scrub(traceback.format_exc(), token, limit=None)
            _logger.error("Erdigma stock move sync: exception tak terduga saat kirim:\n%s", trace)
            error = self._scrub('%s: %s' % (type(exc).__name__, self._scrub(exc, token, limit=None)), token)
            results = {rec.id: {'outcome': 'failed', 'code': 0, 'error': error} for rec in claimed}
        self._finalize(claimed, results, config)

    def _prepare_and_send(self, claimed, config, run):
        # transaksi baru sesudah commit klaim -> baca state terbaru
        self.env.invalidate_all()
        payloads = self._build_payloads(claimed.mapped('move_id'))
        results = {}
        items = []
        gone = claimed.filtered(lambda rec: rec.move_id not in payloads)
        # tombstone yang sudah di dirty log tetapi belum diserap ke baris ini;
        # dibaca dalam snapshot yang sama dengan pengecekan move di atas
        awaiting = self._tombstones_in_dirty_log(
            [rec.move_id for rec in gone if not rec.tombstone_payload])
        for rec in claimed:
            payload = payloads.get(rec.move_id)
            if payload is not None:
                items.append((rec, payload))
            elif rec.tombstone_payload:
                if rec.send_attempted or rec.last_sent_write_date or rec.last_payload:
                    # pernah terkirim atau dicoba (hasil bisa ambigu): kirim tombstone.
                    # send_attempted menutup kasus tanpa last_payload (worker mati saat
                    # HTTP lalu dipulihkan, exception sesudah POST); dua kondisi lain
                    # untuk baris lama sebelum kolom itu ada
                    items.append((rec, rec.tombstone_payload))
                else:
                    # dibuat lalu dihapus sebelum pernah dikirim: tidak ada yang perlu
                    # dikabarkan ke Erdigma; barisnya dibuang (bukan dead)
                    results[rec.id] = {'outcome': 'drop'}
            elif rec.move_id in awaiting:
                # tombstone sudah ada di dirty log: tunggu diserap (tepat sesudah batch ini)
                results[rec.id] = {'outcome': 'release'}
            else:
                # dihapus lewat jalur tanpa hook (mis. cascade SQL): tidak bisa dikabarkan
                results[rec.id] = {
                    'outcome': 'dead', 'code': 0, 'error': 'move sudah dihapus', 'payload': None}
        # tandai SEBELUM HTTP (ikut commit di bawah): dari sini Erdigma mungkin
        # sudah menyimpan move, apa pun hasil kirimnya
        marked = self.browse([rec.id for rec, _p in items if not rec.send_attempted])
        if marked:
            marked.write({'send_attempted': True})
        # tutup transaksi baca supaya tidak ada snapshot/koneksi menggantung
        # selama HTTP dan hasil dicatat dengan snapshot baru
        self._commit()
        chunks = self._split_by_size(items, config['batch_size'], config['max_payload_kb'] * 1024)
        pending = list(chunks)
        while pending:
            chunk = pending.pop(0)
            if run['abort']:
                for rec, _payload in chunk:
                    results[rec.id] = {'outcome': 'release'}
                continue
            outcome = self._send_chunk(chunk, config, run, results)
            if outcome == 'split':
                # breadth-first: dua separuh dikirim berurutan, jadi sebuah sukses
                # (bukti server hidup) menyusul tepat setelah separuh yang gagal
                mid = len(chunk) // 2
                pending.extend([chunk[:mid], chunk[mid:]])
        return results

    def _tombstones_in_dirty_log(self, move_ids):
        if not move_ids:
            return set()
        self.env.cr.execute(SQL(
            "SELECT DISTINCT move_id FROM %s WHERE move_id = ANY(%s) AND tombstone_payload IS NOT NULL",
            SQL.identifier(self.env['erdigma.stock.move.dirty']._table), list(move_ids)))
        return {row[0] for row in self.env.cr.fetchall()}

    def _post(self, config, payloads):
        # allow_redirects=False: jangan teruskan header token ke host lain.
        # Body diserialisasi sendiri agar ukuran yang diukur = ukuran terkirim.
        return requests.post(
            config['endpoint'], data=self._dump(payloads),
            headers={'Content-Type': 'application/json', 'X-Odoo-Token': config['token']},
            timeout=REQUEST_TIMEOUT, allow_redirects=False)

    @staticmethod
    def _server_failure(run, reason):
        """Catat satu kegagalan server (timeout, connection error, 5xx, 408, 429);
        trip pemutus bila sudah berturut-turut sebanyak ``breaker_limit``."""
        run['net_failures'] += 1
        if run['net_failures'] >= run['breaker_limit'] and not run['abort']:
            run['abort'] = run['trip'] = True
            run['reason'] = '%d kegagalan server berturut-turut (%s)' % (run['net_failures'], reason)

    @staticmethod
    def _server_responded(run):
        """Server menjawab dengan sesuatu selain kegagalan server: pemutus pulih."""
        run['net_failures'] = 0
        run['recovered'] = True

    def _send_chunk(self, chunk, config, run, results):
        """Kirim satu chunk dan isi ``results``. Mengembalikan 'split' bila
        chunk harus dipecah dua (4xx selain konfigurasi pada lebih dari satu
        move; 5xx pada batch yang berisi baris yang sudah gagal berulang)."""
        token = config['token']
        payloads = [payload for _rec, payload in chunk]

        def settle(outcome, code, error=False, info=False):
            for rec, payload in chunk:
                results[rec.id] = {
                    'outcome': outcome, 'code': code, 'error': error, 'info': info,
                    'payload': payload}

        try:
            response = self._post(config, payloads)
        except Exception as exc:  # noqa: BLE001 - timeout, koneksi, URL/header tidak valid
            if isinstance(exc, (requests.Timeout, requests.ConnectionError)):
                self._server_failure(run, type(exc).__name__)
            else:
                run['net_failures'] = 0
            _logger.warning("Erdigma stock move sync: gagal kirim %d move: %s", len(chunk), type(exc).__name__)
            settle('failed', 0, self._scrub('%s: %s' % (type(exc).__name__, exc), token))
            return 'failed'

        code = response.status_code
        try:
            body = self._scrub(response.text or '', token, limit=500)
        except Exception:  # noqa: BLE001 - body tidak terbaca
            body = ''
        error = 'HTTP %s: %s' % (code, body)

        if code >= 500 or code in (408, 429):
            # sementara: failed + backoff; dihitung pemutus
            self._server_failure(run, 'HTTP %s' % code)
            _logger.warning("Erdigma stock move sync: %d move ditolak sementara: HTTP %s", len(chunk), code)
            if (code >= 500 and len(chunk) > 1 and not run['abort']
                    and any(rec.attempt_count >= SUSPECT_ATTEMPTS for rec, _p in chunk)):
                # satu move peracun menahan seluruh batch: pecah supaya ketemu
                return 'split'
            settle('failed', code, error)
            return 'failed'

        self._server_responded(run)
        if code == 200:
            run['dead_streak'] = 0
            if self._is_ok_body(response, token):
                info = self._skipped_info(response, len(chunk))
                settle('sent', code, info=info)
                return 'sent'
            settle('failed', code, 'HTTP 200 tanpa ok:true: %s' % body)
            return 'failed'
        if code in CONFIG_ERROR_CODES:
            _logger.error(
                "Erdigma stock move sync: HTTP %s dari endpoint (token, URL, atau metode salah); "
                "periksa konfigurasi di Settings. Run dihentikan.", code)
            run['abort'] = True
            run['reason'] = 'HTTP %s (konfigurasi endpoint/token salah)' % code
            settle('failed', code, error)
            return 'failed'
        if 400 <= code < 500:
            # 400, 413, 409, 422, dst: salah satu move yang ditolak; cari lewat bisect
            if len(chunk) > 1:
                return 'split'
            settle('dead', code, error)
            run['dead_streak'] += 1
            if run['dead_streak'] >= MAX_CONSECUTIVE_DEAD and not run['abort']:
                run['abort'] = True
                run['reason'] = '%d move tunggal berturut-turut ditolak permanen (HTTP %s)' % (
                    run['dead_streak'], code)
                _logger.error(
                    "Erdigma stock move sync: %d move tunggal berturut-turut ditolak permanen "
                    "(terakhir HTTP %s). Kemungkinan kontrak/payload ditolak sistemik; periksa "
                    "dengan tim Erdigma. Run dihentikan.", run['dead_streak'], code)
            return 'dead'
        # 3xx (redirect tidak diikuti), 2xx selain 200, 1xx, dll: sementara
        _logger.warning("Erdigma stock move sync: %d move ditolak sementara: HTTP %s", len(chunk), code)
        settle('failed', code, error)
        return 'failed'

    def _skipped_info(self, response, count):
        """Respons 200 dengan ``skipped > 0``: Erdigma melewati kiriman yang lebih
        lama dari versi tersimpannya. Dicatat (log INFO tanpa token + info ringkas
        di baris) supaya terlihat; bukan error."""
        try:
            skipped = json.loads(response.text).get('skipped')
        except Exception:  # noqa: BLE001 - sudah lolos _is_ok_body; jaga-jaga
            return False
        if isinstance(skipped, bool) or not isinstance(skipped, int) or skipped <= 0:
            return False
        _logger.info(
            "Erdigma stock move sync: Erdigma melewati (skipped) %d dari %d move dalam satu batch "
            "(versi tersimpan lebih baru).", skipped, count)
        return 'Erdigma melewati (skipped) %d dari %d move dalam batch ini (versi tersimpan lebih baru).' % (
            skipped, count)

    @staticmethod
    def _is_ok_body(response, token):
        try:
            data = json.loads(response.text)
        except Exception:  # noqa: BLE001 - bukan JSON
            return False
        return isinstance(data, dict) and data.get('ok') is True

    # -- pencatatan hasil -----------------------------------------------
    def _finalize(self, claimed, results, config):
        """Catat hasil kirim, tahan serialization failure dan deadlock.

        Baris dikunci (``FOR UPDATE SKIP LOCKED``) lalu ``sent`` hanya bila
        ``dirty_seq == claimed_seq``; kalau move berubah lagi selama
        pengiriman, baris kembali ``pending``.

        * SKIP LOCKED: baris yang sedang dikunci transaksi user (yang menaikkan
          ``dirty_seq``-nya) TIDAK ditunggu. Menunggu di REPEATABLE READ selalu
          berakhir serialization failure begitu transaksi itu commit, dan
          menunggu sambil memegang kunci baris lain bisa deadlock. Baris yang
          dilewati dicoba lagi sesudah jeda singkat.
        * Setiap percobaan satu transaksi yang di-commit sendiri; bila
          dibatalkan PostgreSQL, rollback lalu ulang dengan snapshot baru.
        * Bila habis percobaan: log WARNING, tidak melempar. Baris tersisa
          tetap ``in_flight`` dan dipulihkan ``_recover_stale_in_flight``;
          batch/run berikutnya tidak terganggu.
        """
        todo = set(claimed.ids)
        for delay in (0,) + TXN_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            ok, left = self._try_txn(lambda: self._finalize_once(sorted(todo), results, config))
            if ok:
                todo = left
            if not todo:
                return
            if ok:
                _logger.info(
                    "Erdigma stock move sync: %d baris sedang dikunci transaksi lain; diulang.",
                    len(todo))
        _logger.warning(
            "Erdigma stock move sync: hasil kirim %d baris (id antrean %s) tidak tercatat "
            "setelah %d percobaan; baris tetap in_flight dan dipulihkan otomatis sesudah %d menit.",
            len(todo), sorted(todo)[:20], len(TXN_RETRY_DELAYS) + 1, IN_FLIGHT_TIMEOUT_MINUTES)

    def _finalize_once(self, ids, results, config):
        """Satu percobaan: kunci baris tak terkunci (urut move_id) yang masih
        in_flight, catat hasil, commit. Mengembalikan set id yang masih
        in_flight (dilewati karena terkunci) untuk dicoba lagi."""
        token = config['token']
        self.env.invalidate_all()
        rows = self.env.execute_query(SQL(
            # urut move_id = urutan kunci yang sama dengan _upsert_sql (absorb/backfill)
            "SELECT id FROM %s WHERE id IN %s AND state = 'in_flight' "
            "ORDER BY move_id FOR UPDATE SKIP LOCKED",
            SQL.identifier(self._table), tuple(ids) or (0,),
        ))
        records = self.browse([row[0] for row in rows])
        records.invalidate_recordset()
        now = fields.Datetime.now()
        for rec in records:
            result = results.get(rec.id) or {'outcome': 'release'}
            try:
                with self.env.cr.savepoint():
                    if result['outcome'] == 'drop':
                        # move dihapus sebelum pernah dikirim: baris tidak berguna.
                        # Tanpa cek dirty_seq == claimed_seq: aman karena id move tidak
                        # dipakai ulang (sequence PostgreSQL), jadi tidak ada move baru
                        # yang bisa mewarisi baris ini.
                        rec.unlink()
                    else:
                        rec.write(rec._result_vals(result, now, config))
            except (pg_errors.SerializationFailure, pg_errors.DeadlockDetected):
                raise  # batalkan percobaan, bukan tandai failed
            except Exception as exc:  # noqa: BLE001 - isolasi per baris
                rec._mark_unexpected_failure(config, exc, token)
        self.env.flush_all()
        left = {row[0] for row in self.env.execute_query(SQL(
            "SELECT id FROM %s WHERE id IN %s AND state = 'in_flight'",
            SQL.identifier(self._table), tuple(ids) or (0,),
        ))}
        self._commit_txn()
        return left

    def _result_vals(self, result, now, config):
        self.ensure_one()
        outcome = result['outcome']
        if outcome == 'release':
            # tidak sempat dikirim (run dihentikan): kembali pending tanpa attempt
            return {'state': 'pending'}
        attempt = self.attempt_count + 1
        vals = {
            'attempt_count': attempt,
            'last_attempt_at': now,
            'last_response_code': result.get('code') or 0,
            'last_error': result.get('error') or False,
            'last_info': result.get('info') or False,
        }
        payload = result.get('payload')
        if payload is not None:
            vals['last_payload'] = payload
        if outcome == 'sent':
            vals.update(sent_at=now, last_sent_write_date=(payload or {}).get('write_date') or False)
            if self.dirty_seq == self.claimed_seq:
                vals['state'] = 'sent'
            else:
                # move berubah lagi selama pengiriman: kirim state terbaru
                vals.update(state='pending', next_attempt_at=now, attempt_count=0)
        elif outcome == 'dead':
            vals['state'] = 'dead'
        else:
            vals.update(
                state='failed',
                next_attempt_at=self._next_attempt(now, attempt, config['max_attempts']))
        return vals

    def _mark_unexpected_failure(self, config, exc, token):
        trace = self._scrub(traceback.format_exc(), token, limit=None)
        _logger.error("Erdigma stock move sync %s: exception tak terduga saat simpan hasil:\n%s", self.id, trace)
        try:
            with self.env.cr.savepoint():
                self.invalidate_recordset()
                now = fields.Datetime.now()
                attempt = self.attempt_count + 1
                self.write({
                    'state': 'failed',
                    'attempt_count': attempt,
                    'last_attempt_at': now,
                    'last_response_code': 0,
                    'last_error': self._scrub(
                        '%s: %s' % (type(exc).__name__, self._scrub(exc, token, limit=None)), token),
                    'next_attempt_at': self._next_attempt(now, attempt, config['max_attempts']),
                })
        except Exception:  # noqa: BLE001 - jangan hentikan batch
            _logger.error(
                "Erdigma stock move sync %s: gagal menandai failed; dipulihkan oleh timeout in_flight:\n%s",
                self.id, self._scrub(traceback.format_exc(), token, limit=None))

    # ------------------------------------------------------------------
    # Aksi manual (tombol)
    # ------------------------------------------------------------------
    def action_resend(self):
        records = self.filtered(lambda r: r.state in ('failed', 'dead'))
        if not records:
            raise UserError(_("Hanya baris berstatus Failed atau Dead yang bisa dikirim ulang."))
        records.lock_for_update()
        records.write({
            'state': 'pending',
            'attempt_count': 0,
            'next_attempt_at': fields.Datetime.now(),
        })
        return True

    def action_mark_dead(self):
        records = self.filtered(lambda r: r.state in ('pending', 'failed'))
        if len(records) != len(self):
            raise UserError(_("Hanya baris berstatus Pending atau Failed yang bisa ditandai Dead."))
        records.lock_for_update()
        records.write({'state': 'dead'})
        return True
