"""Helper transaksi bersama (commit aman test, retry konflik PostgreSQL)."""
import logging
from contextlib import nullcontext

from psycopg2 import errors as pg_errors

from odoo import modules

_logger = logging.getLogger(__name__)

# Konflik yang aman diulang dengan transaksi/snapshot baru.
RETRYABLE_DB_ERRORS = (
    pg_errors.SerializationFailure,
    pg_errors.DeadlockDetected,
    pg_errors.UniqueViolation,
)
TXN_RETRY_DELAYS = (0.5, 1.0, 2.0)


def in_test():
    return bool(modules.module.current_test)


def commit(env):
    """Commit. Di test (TransactionCase) ``cr.commit()`` dilarang: cukup flush."""
    if in_test():
        env.flush_all()
    else:
        env.cr.commit()


def commit_progress(env, processed=0, remaining=None):
    """Commit + lapor progres ke runner cron Odoo 19; mengembalikan sisa waktu
    (detik; ``inf`` di luar cron/test)."""
    if in_test():
        env.flush_all()
        return float('inf')
    return env['ir.cron']._commit_progress(processed, remaining=remaining)


def try_txn(env, func):
    """Jalankan ``func()`` sebagai satu transaksi; ``(True, hasil)`` bila sukses.
    Bila PostgreSQL membatalkannya (serialization failure, deadlock, unique
    violation akibat proses lain) transaksi di-rollback dan hasilnya
    ``(False, None)`` agar pemanggil mengulang dengan snapshot baru. Error lain
    dilempar. Di test, percobaan dibungkus savepoint (``rollback`` dilarang)."""
    test = in_test()
    try:
        with env.cr.savepoint() if test else nullcontext():
            return True, func()
    except RETRYABLE_DB_ERRORS as exc:
        if not test:
            env.cr.rollback()
        env.invalidate_all()
        _logger.info("Erdigma WMS sync: transaksi dibatalkan PostgreSQL (%s); diulang.", type(exc).__name__)
        return False, None
