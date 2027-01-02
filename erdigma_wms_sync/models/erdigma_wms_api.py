"""Klien HTTP untuk API Stock History Erdigma (baca-saja).

API key hanya dikirim lewat header ``x-api-key``; tidak pernah ke query string
maupun log. Semua pesan error disaring (``scrub``) sebelum disimpan/di-log.
"""
import json
import logging

import requests

_logger = logging.getLogger(__name__)

# (connect, read). API membatasi request ~30 detik.
REQUEST_TIMEOUT = (10, 35)
PAGE_SIZE = 100
MAX_ERROR_LENGTH = 1000


class WmsApiError(Exception):
    """Kegagalan tarik data. ``retryable``: layak dicoba lagi di jadwal berikutnya
    (jaringan/5xx). ``config``: salah konfigurasi (URL/key); hentikan run."""

    def __init__(self, message, retryable=True, config=False):
        super().__init__(message)
        self.retryable = retryable
        self.config = config


def scrub(text, secret=None, limit=MAX_ERROR_LENGTH):
    """Bersihkan teks sebelum disimpan/di-log: buang NUL, tutup secret, potong."""
    try:
        text = str(text)
    except Exception:  # noqa: BLE001 - __str__ buatan yang melempar
        text = '<tidak bisa ditampilkan>'
    text = text.replace('\x00', '')
    text = text.encode('utf-8', 'replace').decode('utf-8')
    if secret:
        text = text.replace(secret, '***')
    return text if limit is None else text[:limit]


def fetch_page(base_url, api_key, direction, params):
    """GET satu halaman ``/stock-history/<direction>``; kembalikan dict respons
    yang sudah divalidasi bentuknya. Melempar ``WmsApiError``."""
    url = '%s/stock-history/%s' % (base_url.rstrip('/'), direction)
    try:
        # allow_redirects=False: jangan teruskan header key ke host lain
        response = requests.get(
            url, params=params, headers={'x-api-key': api_key, 'Accept': 'application/json'},
            timeout=REQUEST_TIMEOUT, allow_redirects=False)
    except requests.RequestException as exc:
        raise WmsApiError('Gagal terhubung ke Erdigma: %s: %s' % (
            type(exc).__name__, scrub(exc, api_key, 300)), retryable=True) from None
    code = response.status_code
    try:
        body = scrub(response.text or '', api_key, 300)
    except Exception:  # noqa: BLE001 - body tidak terbaca
        body = ''
    if code in (401, 403):
        raise WmsApiError('API key ditolak (HTTP %s): %s' % (code, body), retryable=False, config=True)
    if code in (404, 405):
        raise WmsApiError('Endpoint tidak ditemukan (HTTP %s); periksa Base URL.' % code,
                          retryable=False, config=True)
    if code >= 500 or code in (408, 429):
        raise WmsApiError('Erdigma error sementara (HTTP %s): %s' % (code, body), retryable=True)
    if code != 200:
        raise WmsApiError('Respons tak terduga (HTTP %s): %s' % (code, body), retryable=False)
    try:
        data = json.loads(response.text)
    except Exception:  # noqa: BLE001 - bukan JSON
        raise WmsApiError('Respons bukan JSON valid: %s' % body, retryable=True) from None
    if (not isinstance(data, dict) or not isinstance(data.get('content'), list)
            or not isinstance(data.get('totalElements'), int)
            or isinstance(data.get('totalElements'), bool)):
        raise WmsApiError('Bentuk respons tidak sesuai dokumentasi: %s' % body, retryable=True)
    pages = data.get('totalPages')
    data['totalPages'] = pages if isinstance(pages, int) and not isinstance(pages, bool) else 1
    return data
