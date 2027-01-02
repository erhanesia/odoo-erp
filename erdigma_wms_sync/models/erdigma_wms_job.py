import logging
import time
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.fields import Domain
from odoo.tools import SQL
from odoo.tools.misc import str2bool

from odoo.addons.erdigma_stock_move_sync.models.erdigma_stock_move_queue import endpoint_allowed

from . import erdigma_wms_api as api_client
from .common import TXN_RETRY_DELAYS, commit, commit_progress, try_txn
from .erdigma_wms_api import WmsApiError, scrub
from .erdigma_wms_line import GROUP_BATCH

_logger = logging.getLogger(__name__)

PARAM_PREFIX = 'erdigma_wms_sync.'
DEFAULT_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 365
DEFAULT_SWEEP_DAYS = 180
MAX_SWEEP_DAYS = 1095
SWEEP_INTERVAL_HOURS = 23   # sapuan lebar maksimal sekali sehari
CHUNK_DAYS = 7          # rentang tanggal dipecah per potongan ini
MAX_PULLS = 3           # tarik penuh per job: 1 + 2 tarik ulang bila id tersimpan < totalElements
MAX_JOB_ATTEMPTS = 5
RETRY_MINUTES = 10      # jeda coba ulang job manual/backfill = RETRY_MINUTES * percobaan
STALE_RUNNING_MINUTES = 30
MAX_PAGES = 2000
WIB = timedelta(hours=7)
MAX_BACKFILL_DAYS = 3650


class ErdigmaWmsJob(models.Model):
    """Satu potongan tarikan (arah + rentang tanggal) yang diproses worker cron.

    Tombol "Tarik Sekarang", wizard backfill, dan cron per jam hanya MEMBUAT baris
    job (cepat); penarikan HTTP dilakukan worker cron per halaman dengan commit
    per halaman, sehingga rentang besar tidak membuat request UI timeout.
    """
    _name = 'erdigma.wms.job'
    _description = 'Job Tarik Erdigma WMS'
    _order = 'id desc'

    kind = fields.Selection(
        [('window', 'Terjadwal (cron)'), ('manual', 'Tarik Sekarang'), ('backfill', 'Backfill'),
         ('sweep', 'Sapuan Harian')],
        string='Jenis', required=True, readonly=True, index=True)
    direction = fields.Selection(
        [('inbound', 'Masuk (Inbound)'), ('outbound', 'Keluar (Outbound)')],
        string='Arah', required=True, readonly=True)
    date_from = fields.Date(string='Dari Tanggal', required=True, readonly=True)
    date_to = fields.Date(string='Sampai Tanggal', required=True, readonly=True)
    state = fields.Selection(
        [('pending', 'Antre'), ('running', 'Berjalan'), ('done', 'Selesai'), ('failed', 'Gagal')],
        string='Status', required=True, default='pending', readonly=True, index=True)
    attempts = fields.Integer(string='Percobaan Gagal', readonly=True)
    next_attempt_at = fields.Datetime(string='Coba Lagi Setelah', readonly=True)
    started_at = fields.Datetime(string='Mulai', readonly=True)
    finished_at = fields.Datetime(string='Selesai Pada', readonly=True)
    next_page = fields.Integer(string='Halaman Berikutnya', default=1, readonly=True)
    pull_count = fields.Integer(string='Tarik Penuh Ke-', default=1, readonly=True)
    total_elements = fields.Integer(string='totalElements API', readonly=True)
    rows_fetched = fields.Integer(string='Baris Diambil', readonly=True)
    rows_created = fields.Integer(string='Baris Baru', readonly=True)
    rows_updated = fields.Integer(string='Baris Berubah', readonly=True)
    rows_invalid = fields.Integer(string='Baris Tidak Valid', readonly=True)
    error = fields.Text(string='Error', readonly=True)

    @api.depends('direction', 'date_from', 'date_to', 'kind')
    def _compute_display_name(self):
        for rec in self:
            rec.display_name = '%s %s..%s' % (rec.direction or '', rec.date_from or '', rec.date_to or '')

    # ------------------------------------------------------------------
    # Konfigurasi (ir.config_parameter). API key jangan pernah di-log.
    # ------------------------------------------------------------------
    @api.model
    def _get_config(self):
        params = self.env['ir.config_parameter'].sudo()

        def _mode(key):
            value = params.get_param(PARAM_PREFIX + key)
            return value if value in ('ready', 'done') else 'done'

        try:
            window_days = int(params.get_param(PARAM_PREFIX + 'window_days') or DEFAULT_WINDOW_DAYS)
        except (TypeError, ValueError):
            window_days = DEFAULT_WINDOW_DAYS
        if not 1 <= window_days <= MAX_WINDOW_DAYS:
            window_days = DEFAULT_WINDOW_DAYS
        try:
            sweep_days = int(params.get_param(PARAM_PREFIX + 'sweep_days') or DEFAULT_SWEEP_DAYS)
        except (TypeError, ValueError):
            sweep_days = DEFAULT_SWEEP_DAYS
        if not 1 <= sweep_days <= MAX_SWEEP_DAYS:
            sweep_days = DEFAULT_SWEEP_DAYS
        confirmed = str2bool(params.get_param(PARAM_PREFIX + 'opening_stock_ok'), False)
        try:
            cutoff = fields.Date.to_date(params.get_param(PARAM_PREFIX + 'opening_stock_date') or False) or False
        except (TypeError, ValueError):
            cutoff = False
        inbound, outbound = _mode('inbound_mode'), _mode('outbound_mode')

        def _effective(mode):
            # Done hanya berlaku bila stok awal dikonfirmasi benar DAN tanggal mulai stok terisi
            return 'done' if mode == 'done' and confirmed and cutoff else 'ready'

        return {
            'active': str2bool(params.get_param(PARAM_PREFIX + 'active'), False),
            'base_url': (params.get_param(PARAM_PREFIX + 'base_url') or '').strip(),
            'api_key': (params.get_param(PARAM_PREFIX + 'api_key') or '').strip(),
            'window_days': window_days,
            'sweep_days': sweep_days,
            'opening_stock_date': cutoff,
            'inbound_mode': inbound,
            'outbound_mode': outbound,
            'opening_stock_ok': confirmed,
            'modes': {'inbound': _effective(inbound), 'outbound': _effective(outbound)},
        }

    @api.model
    def _config_problem(self, cfg):
        """Pesan masalah konfigurasi untuk tarik/backfill, atau ``False``."""
        if not cfg['base_url']:
            return _("Base URL Erdigma belum diisi (Inventory > Configuration > Settings > Erdigma WMS Sync).")
        if not endpoint_allowed(cfg['base_url']):
            return _("Base URL harus https:// (http:// hanya untuk localhost/127.0.0.1).")
        if not cfg['api_key']:
            return _("API key Erdigma belum diisi (Inventory > Configuration > Settings > Erdigma WMS Sync).")
        return False

    # ------------------------------------------------------------------
    # Membuat job
    # ------------------------------------------------------------------
    @api.model
    def _today_wib(self):
        return (fields.Datetime.now() + WIB).date()

    @api.model
    def _enqueue_range(self, date_from, date_to, directions, kind):
        """Pecah ``[date_from, date_to]`` per ``CHUNK_DAYS`` hari dan buat job antre
        untuk tiap arah. Job identik yang masih antre/berjalan tidak digandakan."""
        if date_from > date_to:
            raise UserError(_("Tanggal 'Dari' tidak boleh setelah tanggal 'Sampai'."))
        jobs = self.browse()
        day = date_from
        while day <= date_to:
            end = min(day + timedelta(days=CHUNK_DAYS - 1), date_to)
            for direction in directions:
                domain = [('kind', '=', kind), ('direction', '=', direction), ('date_from', '=', day),
                          ('date_to', '=', end), ('state', 'in', ('pending', 'running'))]
                if not self.sudo().search_count(domain, limit=1):
                    jobs |= self.sudo().create({
                        'kind': kind, 'direction': direction, 'date_from': day, 'date_to': end})
            day = end + timedelta(days=1)
        return jobs

    @api.model
    def _enqueue_window(self, kind='window', directions=('inbound', 'outbound')):
        """Antrekan jendela mundur. Untuk kind ``window`` (cron per jam), arah yang masih
        punya job terjadwal antre/berjalan dilewati: rentang bergeser tiap hari sehingga
        pembandingan rentang persis tidak cukup, dan antrean tidak boleh menumpuk."""
        cfg = self._get_config()
        today = self._today_wib()
        if kind == 'window':
            busy = {j.direction for j in self.sudo().search(
                [('kind', '=', 'window'), ('state', 'in', ('pending', 'running'))])}
            directions = [d for d in directions if d not in busy]
        return self._enqueue_range(today - timedelta(days=cfg['window_days']), today, directions, kind)

    @api.model
    def _enqueue_sweep(self):
        """Sapuan lebar harian: ``[hari ini - sweep_days, hari ini - window_days - 1]`` untuk
        kedua arah, supaya order lama yang baru muncul di API tidak terlewat. Tidak
        menumpuk: dilewati selama sapuan sebelumnya masih antre/berjalan, dan maksimal
        sekali per ``SWEEP_INTERVAL_HOURS`` jam. Job sapuan diklaim paling akhir (lihat
        ``_claim_job``) sehingga tidak menahan tarikan per jam."""
        cfg = self._get_config()
        if cfg['sweep_days'] <= cfg['window_days']:
            return self.browse()
        Job = self.sudo()
        if Job.search_count([('kind', '=', 'sweep'), ('state', 'in', ('pending', 'running'))], limit=1):
            return self.browse()
        last = Job.search([('kind', '=', 'sweep')], order='id desc', limit=1)
        if last and last.create_date > fields.Datetime.now() - timedelta(hours=SWEEP_INTERVAL_HOURS):
            return self.browse()
        today = self._today_wib()
        return self._enqueue_range(
            today - timedelta(days=cfg['sweep_days']), today - timedelta(days=cfg['window_days'] + 1),
            ('inbound', 'outbound'), 'sweep')

    @api.model
    def _trigger_worker(self):
        cron = self.env.ref('erdigma_wms_sync.ir_cron_wms_worker', raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    @api.model
    def action_pull_now(self):
        """Menu "Tarik Sekarang": antrekan jendela mundur (semua arah) lalu picu worker."""
        self.env['erdigma.wms.line']._check_manager()
        cfg = self._get_config()
        problem = self._config_problem(cfg)
        if problem:
            raise UserError(problem)
        jobs = self._enqueue_window(kind='manual')
        self._trigger_worker()
        return {
            'type': 'ir.actions.client', 'tag': 'display_notification',
            'params': {'title': _("Tarik Sekarang"), 'type': 'success', 'sticky': False,
                       'message': _("%s job tarikan diantrekan (jendela %s hari terakhir); diproses worker cron.",
                                    len(jobs), cfg['window_days'])},
        }

    def action_retry(self):
        self.env['erdigma.wms.line']._check_manager()
        jobs = self.sudo().filtered(lambda j: j.state == 'failed')
        jobs.write({'state': 'pending', 'attempts': 0, 'next_attempt_at': False, 'error': False,
                    'next_page': 1, 'pull_count': 1})
        self._trigger_worker()
        return True

    # ------------------------------------------------------------------
    # Cron
    # ------------------------------------------------------------------
    @api.model
    def _cron_pull_window(self):
        """Cron per jam: antrekan tarikan jendela mundur ``window_days`` (berdasarkan
        ``date``; API tidak punya filter "berubah sejak") lalu picu worker. No-op bila
        tarik otomatis nonaktif atau Base URL/API key belum diisi."""
        self = self.sudo()
        cfg = self._get_config()
        if not cfg['active']:
            _logger.debug("Erdigma WMS sync nonaktif; tarikan terjadwal dilewati.")
            return
        problem = self._config_problem(cfg)
        if problem:
            _logger.warning("Erdigma WMS sync aktif tetapi konfigurasi belum lengkap; cron dilewati: %s", problem)
            return
        jobs = self._enqueue_window(kind='window')
        sweep = self._enqueue_sweep()
        if jobs or sweep:
            _logger.info("Erdigma WMS sync: %d job jendela + %d job sapuan diantrekan.", len(jobs), len(sweep))
        self._trigger_worker()

    @api.model
    def _cron_worker(self):
        """Worker (cron + dipicu tombol). Tiap panggilan memajukan DUA antrean sekaligus
        supaya tidak saling melaparkan: (1) satu batch pemrosesan baris staging, lalu
        (2) paling banyak satu job tarikan. Runner Odoo 19 memanggil ulang selama ada
        sisa kerja."""
        self = self.sudo()
        cron_end = self.env.context.get('cron_end_time')
        self._recover_stale_running()
        processed, _remaining = self.env['erdigma.wms.line']._cron_process_lines(GROUP_BATCH)
        config_error = False
        job = self._claim_job()
        if job:
            outcome = job._run(cron_end)
            processed += 1
            if outcome == 'config_error':
                config_error = True
                self._fail_pending_after_config_error(job.error)
        remaining = 0 if config_error or not processed else self._count_pending_work()
        commit_progress(self.env, processed, remaining)

    @api.model
    def _fail_pending_after_config_error(self, error):
        """Salah konfigurasi (URL/API key): job antre lain pasti gagal juga. Tandai Gagal
        sekaligus (tanpa HTTP, tanpa coba otomatis) supaya tidak menghabiskan tick worker;
        "Coba Lagi" setelah Settings diperbaiki."""
        jobs = self.search([('state', '=', 'pending')])
        if jobs:
            jobs.write({'state': 'failed', 'error': error, 'next_attempt_at': False,
                        'finished_at': fields.Datetime.now()})
            commit(self.env)

    @api.model
    def _count_pending_work(self):
        self.env.flush_all()
        now = fields.Datetime.now()
        jobs = self.search_count(self._claimable_domain(now))
        return jobs + len(self.env['erdigma.wms.line']._due_group_keys())

    @api.model
    def _claimable_domain(self, now):
        return Domain.OR([
            [('state', '=', 'pending')],
            Domain('state', '=', 'failed') & Domain('attempts', '<', MAX_JOB_ATTEMPTS)
            & Domain('next_attempt_at', '!=', False) & Domain('next_attempt_at', '<=', now),
        ])

    @api.model
    def _recover_stale_running(self):
        threshold = fields.Datetime.now() - timedelta(minutes=STALE_RUNNING_MINUTES)
        self.env.flush_all()
        self.env.cr.execute(SQL(
            "UPDATE %s SET state = 'pending' WHERE state = 'running' AND started_at < %s",
            SQL.identifier(self._table), threshold))
        if self.env.cr.rowcount:
            _logger.warning("Erdigma WMS sync: %d job 'running' lama dipulihkan ke antre.", self.env.cr.rowcount)
            self.invalidate_model()

    @api.model
    def _claim_job(self):
        """Klaim satu job (``FOR UPDATE SKIP LOCKED``) dan tandai running + commit."""
        self.env.flush_all()
        now = fields.Datetime.now()
        rows = self.env.execute_query(SQL(
            """
            UPDATE %(table)s AS j
               SET state = 'running', started_at = %(now)s, error = NULL
             WHERE j.id = (
                   SELECT id FROM %(table)s
                    WHERE state = 'pending'
                       OR (state = 'failed' AND attempts < %(max)s
                           AND next_attempt_at IS NOT NULL AND next_attempt_at <= %(now)s)
                    ORDER BY (CASE kind WHEN 'window' THEN 0 WHEN 'manual' THEN 1
                                       WHEN 'backfill' THEN 2 ELSE 3 END),
                             (CASE state WHEN 'pending' THEN 0 ELSE 1 END), id
                    LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING j.id
            """,
            table=SQL.identifier(self._table), now=now, max=MAX_JOB_ATTEMPTS))
        self.invalidate_model()
        job = self.browse([row[0] for row in rows])
        if job:
            commit(self.env)
        return job

    # ------------------------------------------------------------------
    # Menjalankan satu job
    # ------------------------------------------------------------------
    def _run(self, deadline=None):
        """Tarik halaman demi halaman (commit per halaman). Kembalian: 'done',
        'paused' (jatah waktu habis; lanjut di panggilan berikut), 'failed',
        'config_error'. Tidak melempar kecuali error tak terduga."""
        self.ensure_one()
        cfg = self._get_config()
        try:
            problem = self._config_problem(cfg)
            if problem:
                raise WmsApiError(problem, retryable=False, config=True)
            return self._pull(cfg, deadline)
        except WmsApiError as exc:
            self._mark_failed(scrub(exc, cfg['api_key']), exc.retryable and not exc.config)
            return 'config_error' if exc.config else 'failed'
        except Exception as exc:  # noqa: BLE001 - isolasi per job
            _logger.exception("Erdigma WMS sync: job %s gagal tak terduga", self.id)
            self.env.invalidate_all()
            self._mark_failed(scrub('%s: %s' % (type(exc).__name__, exc), cfg['api_key']), True)
            return 'failed'

    def _mark_failed(self, error, retryable):
        self.ensure_one()
        now = fields.Datetime.now()
        attempts = self.attempts + 1
        auto = retryable and self.kind not in ('window', 'sweep') and attempts < MAX_JOB_ATTEMPTS
        self.write({
            'state': 'failed', 'error': error, 'finished_at': now, 'attempts': attempts,
            'next_attempt_at': now + timedelta(minutes=RETRY_MINUTES * attempts) if auto else False,
        })
        commit(self.env)
        _logger.warning("Erdigma WMS sync: job %s (%s %s..%s) gagal: %s", self.id, self.direction,
                        self.date_from, self.date_to, error[:300])

    def _store_page(self, rows):
        Line = self.env['erdigma.wms.line']
        for delay in (0,) + TXN_RETRY_DELAYS:
            if delay:
                time.sleep(delay)
            ok, stats = try_txn(self.env, lambda: Line._upsert_rows(self.direction, rows))
            if ok:
                return stats
        raise WmsApiError("Gagal menyimpan halaman: konflik transaksi berulang.", retryable=True)

    def _stored_count(self):
        return self.env['erdigma.wms.line'].search_count([
            ('direction', '=', self.direction), ('date', '>=', self.date_from), ('date', '<=', self.date_to)])

    def _pull(self, cfg, deadline):
        while True:
            page = self.next_page
            commit(self.env)  # tidak menahan snapshot/transaksi selama HTTP
            data = api_client.fetch_page(cfg['base_url'], cfg['api_key'], self.direction, {
                'start': fields.Date.to_string(self.date_from), 'end': fields.Date.to_string(self.date_to),
                'page': page, 'size': api_client.PAGE_SIZE, 'paged': 'true'})
            rows = data['content']
            stats = self._store_page(rows)
            self.write({
                'total_elements': data['totalElements'],
                'rows_fetched': self.rows_fetched + len(rows),
                'rows_created': self.rows_created + stats['created'],
                'rows_updated': self.rows_updated + stats['updated'],
                'rows_invalid': self.rows_invalid + stats['invalid'],
            })
            if rows and page < data['totalPages']:
                if page >= MAX_PAGES:
                    raise WmsApiError("Jumlah halaman melebihi batas %s; persempit rentang." % MAX_PAGES,
                                      retryable=False)
                self.next_page = page + 1
                commit(self.env)
                if deadline and time.monotonic() >= deadline:
                    self.write({'state': 'pending'})
                    commit(self.env)
                    return 'paused'
                continue
            # satu putaran selesai: cocokkan id unik tersimpan dengan totalElements
            self.env.flush_all()
            stored = self._stored_count()
            if stored >= data['totalElements']:
                if self.rows_invalid:
                    _logger.warning("Erdigma WMS sync: job %s: %d baris API tidak valid dilewati.",
                                    self.id, self.rows_invalid)
                self.write({'state': 'done', 'finished_at': fields.Datetime.now(), 'error': False})
                commit(self.env)
                return 'done'
            if self.pull_count >= MAX_PULLS:
                raise WmsApiError(
                    "Jumlah id tersimpan (%s) < totalElements (%s) setelah %s kali tarik penuh; "
                    "coba lagi nanti." % (stored, data['totalElements'], self.pull_count), retryable=True)
            self.write({'pull_count': self.pull_count + 1, 'next_page': 1})
            commit(self.env)
            if deadline and time.monotonic() >= deadline:
                self.write({'state': 'pending'})
                commit(self.env)
                return 'paused'
