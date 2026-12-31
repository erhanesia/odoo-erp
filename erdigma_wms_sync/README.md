# Erdigma WMS Sync (`erdigma_wms_sync`)

Menarik data barang masuk (**inbound**) dan keluar (**outbound**) dari API stock history Erdigma
(`GET /stock-history/inbound|outbound`, header `x-api-key`) dan memasukkannya ke Odoo 19 sebagai
transfer (`stock.picking`). Cron per jam + backfill manual. Default **nonaktif**. Depends:
`stock`, `erdigma_stock_move_sync` (modul pengirim; lihat "Tidak dikirim balik").

- Dev: `https://erdigma-api.zcode.id` (default Base URL, diisi saat install, bisa diubah).
- Production: `https://api-erdigma.zcode.id`.
- Base URL dikosongkan di Settings = tarik/backfill ditolak dengan pesan jelas, cron no-op.

## Aktivasi

1. Pasang modul. Inventory > Configuration > Settings > **Erdigma WMS Sync**: Base URL, API Key
   (tersimpan di `ir.config_parameter`; tidak pernah di-log), Jendela Mundur (default 30 hari), mode
   Inbound/Outbound (`Ready`/`Done`, default Done), **Hari Sapuan Harian** (default 180),
   centang **Stok awal sudah benar** dan isi **Tanggal mulai stok** (lihat bawah).
2. Jalankan **Tarik Sekarang** (Inventory > Configuration > Erdigma WMS Sync) sekali. Gudang Erdigma
   yang ditemukan muncul di **Pemetaan Gudang** dengan target kosong; isi gudang Odoo-nya. Baris
   gudang itu otomatis dikembalikan ke Menunggu dan diproses.
3. **Sebelum mencentang "Stok awal sudah benar" dan mengisi Tanggal mulai stok** (mode Done): validasi atau batalkan semua
   picking tarikan berstatus Ready/Waiting yang dibuat sebelumnya. Reservasinya memblokir stok
   untuk outbound Done (picking baru jadi "Stok tidak cukup"). Pastikan juga stok awal Odoo sudah
   selaras dengan WMS.
4. Centang **Tarik Otomatis dari Erdigma WMS** untuk menyalakan cron per jam.

Settings hanya bisa diubah administrator (grup `base.group_system`); manager Inventory dapat
melihat data, memetakan gudang, menjalankan Tarik Sekarang/Backfill/Proses ulang, tetapi tidak
mengubah Settings.

## Alur

```
cron per jam / Tarik Sekarang / Backfill  ->  erdigma.wms.job (potongan 7 hari per arah)
worker cron (10 menit + dipicu)           ->  tiap panggilan: satu batch proses baris + paling banyak satu job
                                              (dua antrean maju bersamaan; saling tidak melaparkan)
                                              tarik per halaman (size 100, paged=true), commit per halaman
                                              upsert ke erdigma.wms.line (unik per arah + id API)
                                          ->  proses per grup (arah, source, orderNo, warehouseId)
                                              menjadi satu stock.picking, commit per grup
```

* **Jendela mundur.** API tidak punya filter "berubah sejak"; cron menarik `date` dari hari ini
  dikurangi N hari. Untuk Shipper/Ethix `date` = tanggal order. Inbound tanpa `date` tidak ikut
  muncul bila `start/end` diisi (batasan API).
* **Sapuan harian.** Order lama bisa baru muncul di API (mis. Shipper/Ethix `date` = tanggal order),
  jadi selain jendela per jam, sekali sehari (maks. satu kali per 23 jam) diantrekan sapuan lebar
  `[hari ini - Hari Sapuan, hari ini - jendela - 1]` untuk inbound dan outbound (default 180 hari;
  dilewati bila <= jendela). Sapuan tidak menumpuk (tidak diantrekan lagi selama sapuan sebelumnya
  masih antre/berjalan) dan tidak dicoba otomatis bila gagal (diulang esok hari). Urutan klaim job:
  per jam, lalu Tarik Sekarang, lalu Backfill, paling akhir sapuan, jadi sapuan tidak menahan
  tarikan per jam.
* **Kelengkapan.** Selesai satu putaran halaman, jumlah id unik tersimpan pada rentang dibanding
  `totalElements`; bila lebih kecil, rentang ditarik ulang (maks 3 tarik penuh), lalu job Gagal.
* **Error.** Jaringan/5xx/timeout: job Gagal dan dicoba lagi (job terjadwal: pada jam berikutnya;
  manual/backfill: 10 menit x percobaan, maks 5). 401/403/404: salah konfigurasi, worker berhenti,
  tidak dicoba otomatis (perbaiki Settings lalu "Coba Lagi" di Riwayat Tarikan).
* **Antrean tidak menumpuk.** Cron per jam tidak mengantrekan jendela baru untuk arah yang masih
  punya job terjadwal antre/berjalan. Salah konfigurasi (URL/API key): semua job antre ditandai
  Gagal sekaligus tanpa HTTP berulang (pakai "Coba Lagi" setelah Settings diperbaiki), sementara
  pemrosesan baris tetap berjalan.
* **Backfill** (Wizard): rentang tanggal bebas, inbound/outbound/keduanya; hanya mengantrekan job
  sehingga tidak ada request web panjang. Pantau di Riwayat Tarikan.

## Aturan pemrosesan

| Hal | Aturan |
|---|---|
| Produk | `sku` == `default_code` persis (case-sensitive). Tidak ketemu, ambigu, bukan barang, atau tracking lot/serial = **Gagal**. Tidak membuat produk/partner. |
| Gudang | Lewat Pemetaan Gudang; belum dipetakan = **Gagal** (otomatis Menunggu saat dipetakan). |
| Outbound | `SHIPPER/SO`, `ETHIX/Delivery Order`, `POWERBIZ/external_web` -> picking keluar (operation type Delivery Orders gudang) dari Stock ke lokasi Customers, tanpa partner. `ETHIX/RE-Inbound INT`, orderType kosong/tak dikenal = **Dilewati** + alasan. |
| Inbound | `CG`, `Purchase Order`, `GOOD_RECEIVE` -> receipt dari Vendors; `RT`, `Return`, `RETURN` -> receipt dari lokasi Customers. Tak dikenal = Dilewati. Receipt langsung ke lokasi stok gudang (bukan Input bila multi-step). |
| Picking | Satu picking terbuka per (arah, source, orderNo, warehouseId); move per baris API. Move hasil tarikan tidak digabung. |
| Tanggal | Tanggal API (WIB) disimpan 12:00 WIB (05:00 UTC). Odoo menimpa `date` saat validasi; modul menulis ulang `date_done`, `date` move, dan `date` move line sesudah validasi. |
| Qty inbound | `receivedQty`. 0/null = Menunggu (tidak ada picking). |

**Idempotensi.** Tiap baris menyimpan `applied_qty`; hanya selisih terhadap qty API yang diterapkan.
Tarik ulang tidak pernah menggandakan. Picking belum done: qty move diperbarui (naik/turun). Sudah
done dan receivedQty naik: receipt tambahan untuk selisih. Turun di bawah yang sudah divalidasi:
baris ditandai **Perlu cek manual** (tidak ada perubahan otomatis). Baris baru untuk order yang
pickingnya sudah done: picking baru.

**Dibatalkan/dihapus user.** Move hasil tarikan yang dibatalkan, dan picking tarikan yang dihapus,
tidak dibuat ulang otomatis: baris menjadi Dilewati (perhatian "Dibatalkan/dihapus user"). Penghapusan
picking langsung menandai baris-barisnya (hook `stock.picking.unlink`), sehingga baris BARU pada order
yang sama juga tidak membuat picking baru. **Proses ulang** membuatnya ulang secara eksplisit.
Backorder dari validasi parsial user mewarisi kunci picking (tetap satu kelompok order).

## Mode Ready / Done

* **Ready**: picking dikonfirmasi dan direservasi, divalidasi manual.
* **Done**: picking langsung divalidasi (stok Odoo berubah). Picking Ready lama yang masih
  mereservasi stok memblokir outbound Done: validasi/batalkan dulu sebelum mencentang. **Hanya berlaku bila "Stok awal
  sudah benar" dicentang DAN "Tanggal mulai stok" terisi**; selama belum, semua tarikan diproses sebagai Ready dan itu terlihat di
  Settings (teks mode efektif + peringatan), wizard backfill, dan kolom "Mode Proses" tiap baris.
  Alasan: mode Done menggeser stok nyata, jadi stok awal harus selaras dengan WMS pada tanggal awal
  tarikan. Mengubah mode tidak memvalidasi ulang picking Ready lama kecuali baris diproses ulang.
* **Tanggal mulai stok** (batas stok awal): baris dengan `date` sebelum tanggal ini (tanpa `date`:
  `createdAt`) tetap disimpan di staging tetapi **Dilewati** dengan alasan jelas, tanpa picking
  (stok awal sudah mencakupnya), di mode Ready maupun Done. Bila `createdAt` baris itu >= tanggal batas
  padahal `date` lama (mis. order Ethix/Shipper lama yang baru dikirim) baris diberi perhatian
  **Perlu cek manual**. **Proses ulang** eksplisit memaksa baris diproses (flag
  `Abaikan Tanggal Mulai Stok`, bertahan pada retry otomatis dan tarik ulang). Baris yang sudah
  punya picking tidak berubah oleh tanggal batas. Tanggal kosong = tanpa batas (dan mode Done tidak
  berlaku). Mengubah tanggal batas tidak mengubah baris yang sudah Dilewati sampai diproses ulang.
* Validasi otomatis gagal (perhatian "Gagal validasi") dicoba lagi tiap jam, sama seperti "Stok tidak
  cukup", selama baris belum diproses ulang manual.
* Outbound Done dengan stok tidak cukup: picking tidak divalidasi (tetap Ready/Waiting, tidak ada
  stok minus), baris ditandai **Stok tidak cukup**, dicoba lagi tiap jam atau lewat Proses ulang.
  Inbound diproses lebih dulu daripada outbound dalam satu putaran.

## Konkurensi

* Upsert staging unik `(arah, id API)`; konflik antar-proses diulang dengan snapshot baru.
* Pemrosesan mengunci seluruh baris satu grup dengan `FOR UPDATE SKIP LOCKED`; bila ada yang
  terkunci (cron, tombol, backfill bersamaan) grup dilewati dan diambil putaran berikut. Job diklaim
  dengan `FOR UPDATE SKIP LOCKED`; job `running` yang menggantung (>30 menit) dipulihkan.
* Satu baris gagal tidak membatalkan yang lain (savepoint per baris dan per picking).
* "Proses ulang" dan "Tarik Sekarang" hanya menjadwalkan, lalu memicu worker (`ir.cron._trigger`).

## Tidak dikirim balik ke Erdigma

`erdigma_stock_move_sync` mengirim semua `stock.move`. Move hasil tarikan (`erdigma_wms_pulled`,
diwariskan HANYA ke split/backorder lewat `_prepare_move_split_vals`; field `copy=False`, jadi wizard Return
standar dan duplikasi picking menghasilkan gerakan buatan user yang tetap dikirim) disaring modul ini dengan meng-override
`erdigma.stock.move.queue._enqueue_moves`, `_build_tombstones` (unlink), dan `_force_enqueue_moves`
(backfill). Modul pengirim tidak diubah. Move yang dibuat user (mis. retur manual, move tambahan
di picking tarikan) tetap dikirim.

## Akses, multi-company, neutralize

* Hanya Inventory Manager (`stock.group_stock_manager`) dan administrator; user stock biasa tidak
  bisa membaca model modul ini maupun menjalankan aksinya.
* Baris tarikan dan pemetaan terikat company gudang target (record rule); picking dibuat di company
  gudang. Konfigurasi (URL/key) berlaku untuk seluruh database.
* `data/neutralize.sql`: nonaktifkan tarik, hapus Base URL dan API key, batalkan job antre.

## Batasan / belum dikerjakan

* UoM selain UoM produk tidak dikonversi pada penyesuaian qty move.
* Produk tracking lot/serial tidak didukung (Gagal).
* Tidak ada retensi/pembersihan staging dan job lama.
* Kunci picking dihitung dari `source`, jadi order yang sama dari source berbeda = picking berbeda.
* Quant `in_date` (FIFO/FEFO) mengikuti waktu validasi, bukan tanggal API.

## Pengujian

```
odoo-bin -d <db> -i erdigma_wms_sync --test-tags /erdigma_wms_sync,/erdigma_stock_move_sync --stop-after-init
```

HTTP di-mock (`requests.get`); tidak ada panggilan jaringan dan API key hanya dummy.
