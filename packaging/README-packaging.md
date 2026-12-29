# Packaging step-3 X6882 — rakit image offline

Script ini merakit `boot.img`, `vendor_boot.img`, dan `dtbo.img` kernel 6.12
dari artifact GitHub Actions (run overlay) + dump partisi dari HP kamu.

> **Catatan penting:** dump `boot_a` dari HP kamu saat ini **bukan stock
> murni** — isinya custom kernel (5.10.276-Scalar-Interstellar) dan
> ramdisk-nya terpatch KernelSU (`init` wrapper + `init.real`,
> `kernelsu.ko`, `ksu_config`, `stock_image.sha1`). Script mendeteksi
> ini dan secara default **men-strip KernelSU** kembali ke bentuk
> stock-like: `kernelsu.ko`/`ksu_config`/`stock_image.sha1` dibuang,
> `init` dikembalikan dari `init.real` (isi + mode/uid/gid-nya),
> entri lain (`debug_ramdisk`, `first_stage_ramdisk`, dll) dipertahankan,
> ramdisk direkompresi dengan format yang sama (LZ4 legacy). Tambahkan
> `--keep-ksu` kalau ramdisk KernelSU mau dipertahankan apa adanya.
> Template stock yang sebenarnya tetap harus diambil dari firmware
> stock nanti; dump sekarang hanya cetakan kondisi saat ini + backup
> jalan pulang.
**Hasilnya belum untuk di-flash.** `vendor_dlkm` dan `vbmeta`/AVB belum
ditangani, jadi set image ini belum koheren untuk boot test. Tujuan tahap
ini: membuktikan image bisa dirakit, muat di ukuran partisi stock, dan
melihat modul first-stage mana saja yang belum ada versi 6.12-nya.

Script tidak pernah menulis ke partisi/block device. Output hanya file di
folder `out/`.

## Isi paket

- `package_images.py` — script utama (Python stdlib; kompresi LZ4 memakai
  CLI `lz4` bila ada)
- `modules-load-vendor-boot.txt` — urutan modul first-stage stock (172)
- `modules-load-recovery.txt` — daftar modul recovery stock (201)
- `modules-load-vendor-dlkm.txt` — daftar modul vendor_dlkm stock (186,
  dipakai untuk mempertahankan entri recovery yang dimuat dari vendor_dlkm)
- `test_packaging.py` — test sintetis, tidak wajib dijalankan di HP

## Yang dibutuhkan

1. Artifact zip dari run overlay (isinya `Image`/`Image.gz`/`Image.lz4`,
   file `.ko`, `x6882.dtb`, `x6882-overlay.dtbo`), taruh di
   `~/storage/downloads/`.
2. Dump stock slot aktif (`_a`) di `~/storage/downloads/x6882/`:
   `boot_a.img`, `vendor_boot_a.img` (sudah ada), `dtbo_a.img`.
3. Termux: `pkg install python lz4`

## Dump boot_a dan dtbo_a (read-only)

```bash
mkdir -p ~/storage/downloads/x6882
su -c 'dd if=/dev/block/by-name/boot_a of=/sdcard/Download/x6882/boot_a.img bs=1M'
su -c 'dd if=/dev/block/by-name/dtbo_a of=/sdcard/Download/x6882/dtbo_a.img bs=1M'
ls -lh ~/storage/downloads/x6882/
```

`dd` di atas hanya membaca partisi, tidak menulis apa pun ke HP.
Kalau nama partisinya beda, cek dulu: `ls /dev/block/by-name/ | grep -E 'boot|dtbo'`.

## Jalankan

Unzip paket ini, lalu dari folder hasil unzip:

```bash
cd ~/storage/downloads
unzip -o x6882-packaging-package.zip
cd packaging
python3 package_images.py \
  --artifact ~/storage/downloads/x6882-dtb-overlay-step2.zip \
  --stock-dir ~/storage/downloads/x6882 \
  --out-dir ~/storage/downloads/x6882/out
```

Nama zip artifact sesuaikan dengan hasil download kamu. `--artifact` juga
bisa folder hasil ekstrak artifact. Tambahkan `--inspect-only` kalau mau
lihat laporan dulu tanpa menulis image (deteksi KernelSU tetap dilaporkan).
Tambahkan `--keep-ksu` hanya kalau memang mau ramdisk KernelSU dipertahankan.

## Yang dilakukan script

- **boot.img** — header stock (v3/v4, juga v0–v2) dipertahankan, kernel
  diganti dari artifact dengan kompresi yang sama seperti kernel stock
  (gzip → `Image.gz`, lz4 → `Image.lz4`, raw → `Image`). Cmdline
  dipertahankan; ramdisk dipertahankan kecuali strip KernelSU di atas
  (default aktif, `--keep-ksu` untuk mematikan). Kalau kernel stock
  punya header MediaTek,
  header itu dipakai ulang.
- **vendor_boot.img** — DTB diganti `x6882.dtb`. Platform ramdisk tidak
  diubah sama sekali. Recovery ramdisk dibongkar: file non-modul
  dipertahankan, semua `.ko` 5.10 dibuang, diganti modul 6.12 dari
  artifact mengikuti urutan `modules.load` stock. Pencocokan nama modul
  menormalisasi hyphen/underscore; file ditulis dengan nama stock yang
  dirujuk `modules.load`. Modul yang belum ada versi 6.12-nya (panel
  ft8725, charger sgm41516d, tran_*, dll) sengaja ditinggal dan didaftar
  di laporan. Metadata modul basi (`modules.dep`, `modules.alias`, dll)
  dibuang karena tidak ada depmod untuk membuat ulang; first-stage init
  membaca `modules.load`.
- **dtbo.img** — `x6882-overlay.dtbo` dibungkus header dtbo stock
  (page size, id, rev, custom dipertahankan).
- Semua output dipad nol sampai seukuran dump stock, lalu diverifikasi
  dengan parse ulang. Kalau rakitan melebihi ukuran stock, laporan
  menandainya TIDAK MUAT dan script keluar dengan kode 2.

## Setelah jalan

Kirim balik isi `~/storage/downloads/x6882/out/report.txt` (atau tempel
output terminalnya). Dari situ kita lihat: deteksi/strip KernelSU dan
ukuran ramdisk sebelum/sesudah, versi header boot kamu,
kompresi kernel stock, berapa modul first-stage yang tersedia, daftar yang
hilang, dan apakah semua image muat.

**Jangan flash apa pun dari folder `out/` dulu.** Berikutnya masih ada
vendor_dlkm, vbmeta/AVB, dan recovery gate (firmware stock + backup
nvram/nvdata/protect) sebelum boot test pertama.

## Status tahap 4 (29 Des 2026)

- `vendor_dlkm.img` sudah ikut dirakit oleh `package_images.py`
  (ext4 stock, ukuran sama, modul 6.12 + `modules.{load,dep,alias,softdep}`
  yang dibuat ulang di script, tanpa butuh `depmod` asli).
- `vbmeta` ditangani terpisah oleh `make_vbmeta.sh`: `avbtool` + key
  `signing_keys-16/platform.pk8`, hasilnya `vbmeta_disabled.img`
  (`--flags 2`, rollback index 3 supaya tidak kena rollback protection).
  Verifikasi harus dimatikan karena boot/vendor_boot rakitan sendiri tidak
  punya footer AVB dan tidak bisa ditandatangani dengan key Infinix.
- Set image lengkap untuk uji boot pertama + urutan flashing + prosedur balik
  ada di `docs/first-boot.md`.
- `run_depmod` sekarang melewati file yang bukan ELF (fixture test / file asing)
  alih-alih crash.
