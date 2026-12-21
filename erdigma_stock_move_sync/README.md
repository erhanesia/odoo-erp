# Erdigma Stock Move Sync (`erdigma_stock_move_sync`)

Mengirim setiap `stock.move` (dibuat, berubah, atau dihapus; semua jenis operasi, semua state) dari
Odoo 19 ke Erdigma lewat `POST <host>/api/open/odoo/v1/stock-move`. Hanya bergantung pada modul
`stock` (Community), lisensi LGPL-3. Erdigma yang memilah data sesuai kebutuhan; Odoo tidak menyaring
jenis operasi.

## Cara kerja singkat

1. **Enqueue (transactional, append-only).** Setiap create/perubahan `stock.move` menambah satu baris
   ke dirty log `erdigma_stock_move_dirty` (model `erdigma.stock.move.dirty`: `id`, `move_id`,
   `company_id`, `create_date`; tanpa UNIQUE/FK) dengan satu `INSERT ... SELECT` di transaksi yang sama
   dengan perubahan move. Transaksi user **hanya INSERT**: tidak pernah UPDATE/DELETE, tidak mengunci
   baris apa pun (tidak `FOR UPDATE` pada `stock_move`), dan tidak menyentuh tabel antrean (tabel
   antrean tidak punya FK ke `stock_move`, jadi `unlink` move juga tidak menjalankan UPDATE ke antrean),
   sehingga tidak bisa bentrok dengan cron pengirim (tidak ada serialization failure/deadlock karena
   modul ini). Rollback validasi ikut membatalkan baris dirty.
   - Pemicu: penulisan kolom `stock.move` (hook `_write_multi`, termasuk recompute field stored
     seperti `quantity`, `reference`, `product_uom`, `location_dest_id`), create `stock.move`, dan
     create/write/unlink `stock.move.line` (quantity move dihitung dari move line).
   - Hapus `stock.move` (hook `unlink`): menyimpan **tombstone** di dirty log (lihat bagian Tombstone).
   - Enqueue **tetap berjalan walau flag nonaktif**.
2. **Serap (cron tiap 1 menit, langkah pertama).** Cron "menyerap" dirty log ke antrean
   `erdigma.stock.move.queue` (UNIQUE per `move_id`, hanya cron dan aksi manager yang menulisnya):
   per chunk 5000 baris, satu transaksi pendek: `DELETE ... WHERE id IN (SELECT ... ORDER BY id LIMIT
   5000 FOR UPDATE SKIP LOCKED) RETURNING`, digabung per move (`dirty_seq` naik sebanyak baris dirty),
   upsert terurut `move_id`, commit. Semantik antrean: `sent` kembali `pending`; `failed` tidak
   di-reset backoff-nya; `dead` tetap `dead`; `in_flight` hanya `dirty_seq` naik. Baris dirty yang
   membawa tombstone disimpan di `tombstone_payload` antrean dan menghidupkan lagi baris `sent`/`dead`.
   Penyerapan memakai CTE `MATERIALIZED` untuk memilih baris (`LIMIT` + `FOR UPDATE SKIP LOCKED`), lalu diulang
   setelah tiap batch kirim (perubahan selama pengiriman masuk sebelum klaim berikutnya) dan **tetap
   berjalan walau flag nonaktif / endpoint atau token kosong**, supaya tabel dirty tidak tumbuh tanpa
   batas (antrean tetap satu baris per move). Bila cron mati, dirty log menumpuk sampai cron jalan.
   Karena itu status/badge di picking (dihitung dari antrean) bisa tertinggal sampai satu run cron
   (maks ~1 menit) dari perubahan terakhir.
3. **Kirim.** Cron mengklaim batch dengan `FOR UPDATE SKIP LOCKED`, menandai
   `in_flight`, commit (lock dilepas), baru kirim HTTP. Hasil dicatat di transaksi baru; `sent`
   hanya bila move tidak berubah lagi selama pengiriman (`dirty_seq == claimed_seq`), kalau berubah
   baris kembali `pending`. Satu callback cron mengulang batch sampai antrean habis atau jatah waktu
   habis. Jatah waktu dan pengulangan diatur runner Odoo 19 (`ir.cron._run_job`), bukan modul ini:
   runner memanggil callback lagi sampai 10 kali selama callback melaporkan `done > 0` dan
   `remaining > 0` (`_commit_progress`), dengan jatah 10 detik per trigger yang dikembalikan
   `_commit_progress`. Modul berhenti sesudah batch bila jatah itu habis. Saat run dihentikan
   (pemutus, konfigurasi salah, banyak move ditolak) modul melaporkan `remaining = 0` supaya runner
   tidak memanggil callback lagi. Satu trigger bisa memakai lebih dari 10 detik (satu batch HTTP yang
   sedang jalan tidak dipotong; timeout request 10 detik).
4. **Payload dibangun saat kirim** dari state terbaru (`read()` Odoo, nama dalam `en_US`, many2one
   `[id, "nama"]`, datetime UTC `YYYY-MM-DD HH:MM:SS`). Erdigma upsert per `id` dengan urutan
   `write_date`, jadi kirim ulang aman. Field tambahan: `company_id`, `origin`, `picked`,
   `product_default_code`, serta penanda jenis transfer supaya Erdigma tidak bergantung pada nama operation
   type: `picking_type_code` (`picking_type_id.code` milik move: `incoming`/`outgoing`/`internal`/dst., `false`
   bila tanpa operation type), `location_usage` dan `location_dest_usage` (`usage` lokasi asal/tujuan, nilai
   mentah seperti `supplier`/`internal`/`customer`/`inventory`, bukan label). Tombstone membawa field yang sama.
   Perubahan master data (nama produk/lokasi, `usage` lokasi, `code` operation type) tidak memicu kirim
   ulang move lama; nilainya ikut terbarui saat move berubah lagi atau lewat Backfill / Resync.

Header: `X-Odoo-Token` dan `Content-Type: application/json`, timeout 10 detik, redirect tidak diikuti.
Token tidak pernah dikirim lewat query string. Endpoint wajib `https://` (`http://` hanya untuk
`localhost` dan `127.0.0.1`); divalidasi di Settings dan dicek lagi saat kirim (cron dilewati bila
tidak memenuhi).

## Konfigurasi dan urutan aktivasi

1. Pasang modul. Flag **nonaktif** secara default; dirty log sudah mulai terisi dan diserap cron
   ke antrean.
2. Inventory > Configuration > Settings > **Erdigma Sync**: isi Endpoint URL
   (mis. `https://<host>/api/open/odoo/v1/stock-move`) dan Token. Token hanya diisi lewat Settings
   (tersimpan di `ir.config_parameter`); jangan menulisnya di repo, test, atau log.
   Host dev/prod harus dikonfirmasi tim Erdigma.
3. Opsional: Batch Size (default 50), Max Payload KB (default 200; batas Erdigma 256 KB), Max
   Attempts, Filter Company (kosong = semua).
4. Centang **Kirim Stock Move ke Erdigma**, Save. Cron mulai mengirim pada run berikutnya.

> **Penting:** karena enqueue berjalan sebelum flag diaktifkan, saat flag dinyalakan **semua move
> yang dibuat atau berubah sejak modul dipasang akan terkirim** (bisa ribuan). Aktifkan di jam sepi,
> atau pantau antrean di Inventory > Configuration > Erdigma Sync > Antrean Sync.

## Penanganan respons

| Respons | Hasil |
|---|---|
| 200 + `{"ok":true}` | `sent`; bila `skipped > 0` dicatat di log INFO dan di field *Last Info* baris (berlaku untuk seluruh batch; bukan error) |
| 200 tanpa `ok:true`, 2xx selain 200, 3xx | `failed` + backoff |
| 400 / 413 / 4xx lain (409, 422, ...) pada batch > 1 move | batch dipecah dua (bisect) sampai ketemu penyebab |
| 4xx pada move tunggal | `dead` (pesan error dari body); 5 move tunggal berturut-turut `dead` dalam satu run menghentikan run (log ERROR) |
| 401 / 403 / 404 / 405 / 415 (token, URL, atau metode salah) | `failed` + backoff, **run dihentikan**, log ERROR tanpa token; tidak pernah `dead` |
| timeout, connection error, 5xx, 408, 429 | `failed` + backoff; 3 kegagalan server berturut-turut = pemutus trip (lihat di bawah) |
| 5xx pada batch > 1 move yang berisi baris sudah gagal >= 2 kali | batch dipecah (bisect, breadth-first) supaya satu move peracun terisolasi; pemecahan berhenti oleh pemutus bila server memang down |
| move sudah dihapus, ada tombstone | tombstone dikirim (lihat bagian Tombstone) |
| move sudah dihapus tanpa tombstone (cascade SQL) | `dead`, `last_error` = "move sudah dihapus" |

Backoff 1/5/15/60/240 menit ditambah jitter positif sampai 10% supaya baris satu batch tidak jatuh
tempo bersamaan. **Error sementara tidak pernah menjadi `dead`**, berapa kali pun gagal: `Max Attempts`
hanya membatasi kenaikan tingkat backoff (mentok 240 menit). Baris `dead` hanya dikirim ulang lewat
tombol **Kirim Ulang** atau wizard backfill. Baris `in_flight` yang tertinggal (worker mati)
dipulihkan ke `pending` setelah 10 menit.

### Pemutus (circuit breaker)

Status pemutus disimpan di `ir.config_parameter` `erdigma_stock_move_sync.paused_until` sehingga
bertahan lintas callback dan lintas trigger. Parameter hanya ditulis saat trip dan saat pulih
(menulis `ir.config_parameter` membersihkan cache registry), tidak pada run yang sehat.

- Trip: 3 kegagalan server berturut-turut (timeout, connection error, 5xx, 408, 429) menghentikan run
  dan menjeda pengiriman 5 menit. Selama jeda cron tetap menyerap dirty log tetapi tidak mengirim.
- Half-open: sesudah jeda habis, satu kegagalan server langsung trip lagi; respons selain kegagalan
  server mencabut jeda.
- Salah konfigurasi (401/403/404/405/415) dan banyaknya move ditolak permanen menghentikan run tanpa
  jeda; baris yang dilepas tetap `pending`, dicoba lagi di trigger berikutnya.
- Tombol cepat: hapus parameter `erdigma_stock_move_sync.paused_until` (Settings > Technical >
  Parameters > System Parameters) untuk mencabut jeda segera.

## Tombstone (move yang dihapus)

Move yang dihapus (unlink picking draft, baris operasi dihapus dari picking Ready, atau digabung
`_merge_moves` saat confirm) tidak akan berubah lagi, sehingga Erdigma memegang snapshot lama dan
menghitung dobel. Kontrak Erdigma tidak punya operasi hapus, jadi modul mengirim **upsert biasa**
dengan payload terakhir move itu, `"state": "cancel"`, `"deleted": true`, dan `write_date` =
`max(sekarang, write_date move + 1 detik)` (dalam detik, supaya selalu lebih baru dari versi mana pun
yang pernah terkirim; `_action_cancel` di transaksi yang sama bisa membuat write_date = sekarang).

- Hook `stock.move.unlink` membangun payload (bulk: satu `read()`) sebelum `super().unlink()`, dan
  menyimpannya sesudahnya dengan satu `INSERT` append-only ke dirty log (kolom `tombstone_payload`).
  Bila unlink ditolak atau transaksi rollback, tombstone ikut hilang.
- Penyerapan meneruskannya ke `tombstone_payload` antrean; pengirim mengirimnya bila move sudah tidak ada.
- **Erdigma perlu mengecualikan `state = cancel` dari hitungan stok/pergerakan** (move cancel dari
  `_action_cancel` biasa juga terkirim dengan state itu). Field `deleted: true` hanya tambahan.
- Move yang dibuat lalu dihapus sebelum **pernah dikirim atau dicoba** (merge saat confirm adalah
  kasus umum) tidak dikirim dan tidak menjadi `dead`: pengirim membuang barisnya tanpa HTTP. Bila
  percobaan sebelumnya pernah dilakukan (mis. timeout, hasil ambigu) tombstone tetap dikirim.
- Batasan: penghapusan di luar ORM (cascade SQL, `DELETE` langsung) tidak tertangkap hook; barisnya
  `dead` dengan "move sudah dihapus" dan Erdigma tetap memegang snapshot terakhir. Bila Erdigma membalas
  `skipped` untuk tombstone (versi tersimpan lebih baru dari yang diperkirakan) terlihat di *Last Info*.

## Monitoring

- **Cron dinonaktifkan Odoo.** Odoo 19 menonaktifkan cron yang gagal terus (di source ini
  `MIN_FAILURE_COUNT_BEFORE_DEACTIVATION = 5` kegagalan berturut-turut dan rentang sejak kegagalan
  pertama `MIN_DELTA_BEFORE_DEACTIVATION` = 7 hari; `ir_cron.py`). Cron yang nonaktif berarti dirty log
  menumpuk dan tidak ada yang terkirim. Cek rutin: Settings > Technical > Scheduled Actions, cron
  "Erdigma Stock Move Sync" harus **Active**; baca juga log server.
- **Dirty log menumpuk.** Sehat: hampir kosong (diserap tiap menit).
  `SELECT count(*), min(create_date) FROM erdigma_stock_move_dirty;` menunjukkan jumlah dan umur baris
  tertua; umur > beberapa menit berarti cron tidak berjalan atau penyerapan gagal (cari WARNING
  "penyerapan dirty log gagal").
- **Antrean.** Inventory > Configuration > Erdigma Sync > Antrean Sync, filter *Perlu Perhatian*
  (`failed`/`dead`) dan *In Flight* lama. Ringkasan SQL:
  `SELECT state, count(*) FROM erdigma_stock_move_queue GROUP BY 1;`
- **Pemutus.** Parameter `erdigma_stock_move_sync.paused_until` ada = pemutus trip atau half-open; log
  WARNING "pengiriman dijeda".
- **Log ERROR** muncul untuk salah konfigurasi (401/403/404/405/415) dan untuk move yang ditolak
  permanen berturut-turut; tidak pernah memuat token.

### Pemulihan mass-dead

Bila banyak baris `dead` (mis. kontrak berubah atau Erdigma sempat menolak sistemik): perbaiki
penyebabnya dulu (konfirmasi dengan tim Erdigma), lalu di list antrean pakai filter **Dead**, pilih
semua baris, aksi **Kirim Ulang**. Untuk rentang waktu tertentu atau baris `sent` yang perlu dikirim
ulang pakai wizard **Backfill / Resync**. Pantau antrean sampai kembali bersih.

## Neutralize

`data/neutralize.sql` menonaktifkan flag dan menghapus endpoint serta token, sehingga database
staging/dev (Odoo.sh, hasil neutralize) tidak pernah mengirim ke Erdigma. Dirty log dan antrean
tetap terisi (cron tetap menyerap; tidak ada yang perlu dihapus).

## Backfill / resync

Inventory > Configuration > Erdigma Sync > **Backfill / Resync**: pilih rentang tanggal (`date` atau
`write_date`; minimal satu batas), company, dan state. Semua move yang cocok (selain `in_flight`)
dipaksa `pending` lewat `INSERT ... SELECT ... ON CONFLICT` langsung ke antrean per chunk 5000
(dijalankan manager, bukan jalur panas; tidak lewat dirty log). Dipakai untuk pemuatan
awal data lama dan pemulihan. Di list antrean tersedia aksi massal **Kirim Ulang** untuk baris
`failed`/`dead`. Jangan backfill massal ke Erdigma tanpa koordinasi.

Catatan rentang besar: wizard berjalan dalam **satu transaksi HTTP** (satu request web; tunduk pada
`limit_time_real` worker dan timeout proxy), walau INSERT-nya per chunk 5000. Batasi rentang (mis.
per hari atau per minggu) dan jalankan berulang; jangan satu rentang berjuta move. Baris yang
sudah masuk antrean dikirim cron secara bertahap (batch 50, jeda sesuai jatah cron), bukan sekaligus.

## Risiko dan batasan

- **At-least-once.** Move bisa terkirim lebih dari sekali (timeout setelah Erdigma menyimpan,
  perubahan saat in_flight). Aman karena Erdigma upsert per `id` + `write_date`.
- **Dirty log.** Tabel append-only; baris dihapus saat diserap. Bila cron tidak berjalan lama tabel
  membesar (tiap perubahan move = satu baris); pastikan cron aktif. Autovacuum PostgreSQL cukup.
- **Volume.** Satu baris antrean per move, dan satu move yang sering berubah tetap satu baris
  (latest state wins). Transfer besar menghasilkan banyak baris sekaligus; pengiriman dibatasi
  batch 50 move / 200 KB per request.
- **Move yang dihapus** dikirim sebagai tombstone (lihat bagian Tombstone); Erdigma perlu mengecualikan
  `state = cancel` dari hitungan. Pertanyaan terbuka ke tim Erdigma: apakah mereka ingin operasi hapus
  eksplisit di kontrak.
- **Retensi.** Baris antrean `sent` lama belum dibersihkan (satu baris per move, tumbuh sesuai jumlah
  move). Rencana: cron retensi untuk baris `sent` yang lama. Belum dikerjakan.
- Perubahan pada produk atau lokasi (nama) tidak mengubah `write_date` move, jadi tidak memicu kirim
  ulang; move baru terkirim dengan nama terbaru saat berubah lagi.
- Perubahan lewat SQL langsung ke `stock_move` (di luar ORM) tidak terdeteksi; gunakan backfill.
- Modul Enterprise (mis. `stock_barcode`, `quality`) belum diverifikasi; semua penulisan lewat ORM
  tertangkap oleh hook `_write_multi`.

## Pengujian

```
odoo-bin -d <db> -i erdigma_stock_move_sync --test-tags /erdigma_stock_move_sync --stop-after-init
```

Di Git Bash tambahkan `MSYS_NO_PATHCONV=1` di depan perintah. `requests.post` di-mock dan token
yang dipakai test hanya token dummy.
