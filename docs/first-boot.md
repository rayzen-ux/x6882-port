# X6882 first boot test — set image 6.12.92

Status: image set assembled offline (29 Des 2026), **belum pernah di-flash**.
Tujuan tahap ini: kernel 6.12 berhasil masuk sampai init, bukan Android penuh.

## Isi set

| File | Asal | Catatan |
|---|---|---|
| `boot.img` | artifact CI `Image.gz` + header boot stock | unsigned (sig_size 0) |
| `vendor_boot.img` | vendor_boot stock + DTB X6882 + recovery ramdisk 26 modul 6.12 | DTB identik `dts/x6882.dts` |
| `vendor_dlkm.img` | ext4 stock ukuran sama + modul 6.12 yang tersedia | 121/186 modul |
| `dtbo.img` | overlay `dts/x6882-overlay.dtbo` dalam header dtbo stock | 1 entri |
| `vbmeta_disabled.img` | avbtool, testkey RSA2048, `--flags 2` | wajib karena boot unsigned |

Kernel: `6.12.92-android16-6-maybe-dirty-4k`.
Vermagic modul: `6.12.92-android16-6-maybe-dirty-4k SMP preempt mod_unload modversions aarch64`.
Verifikasi DTS: `dts/x6882.dts` + `dts/x6882-overlay.dtso` di-round-trip ulang,
hasil merge-nya **identik baris-per-baris** dengan DTB+DTBO stock (8281 baris, `diff` kosong).

## Kenapa vbmeta harus di-flash

Stock `vbmeta_a` memakai chain partition untuk `boot` (key sha1 `9d808b09…`), flag 0.
Boot hasil rakitan tidak punya footer AVB dan tidak mungkin ditandatangani tanpa
private key Infinix, jadi verifikasi harus dimatikan di level vbmeta
(`--flags 2`). Verity partisi lain tidak diubah.

## Bagian yang belum ada di 6.12 (diharapkan gagal / kosong)

- Panel: `ft8725_*_x6882.ko`, `td4376_*_x6882.ko`, `tran_drm_panel_i2c.ko`
  → layar kemungkinan tetap gelap walaupun kernel hidup.
- Touch: `gt9886.ko`, `gt9896s.ko`, `focaltech_noflash_common.ko`, `omnivision_td4376.ko`
- Charger/USB: `sc8950.ko`, `sgm41516d.ko`, `tran_chg.ko`, `tcpc_upm7610.ko`,
  `mtk_pep*.ko`, `mtk_chg_type_det.ko`, `rt5133-regulator.ko`
- Audio: `mt6789-mt6366.ko`, `aw87xxx_main.ko`, `snd-soc-tfa98xx.ko`
- NFC/fingerprint: `nfc_i2c_tms.ko`, `tms_device_modules.ko`, `tran_fp.ko`
- Modem: `ccci_auxadc/md_clk/rtc`, `c2k_usb*`
- Transsion perf/thermal: `transsion_cooler.ko`, `tran_perf_util.ko`, dll.
- First-stage (`vendor_boot`): 26/26 modul tersedia, jadi UFS/PMIC/pinctrl/clk cukup
  untuk kernel naik ke init.

Daftar lengkap ada di `report.txt` hasil `packaging/package_images.py`.

## Urutan flashing (uji di slot B, slot A tetap stock)

Prasyarat: PC dengan `fastboot`/`adb`, kabel USB, bootloader unlocked,
backup `boot_a`, `vendor_boot_a`, `dtbo_a`, `vbmeta_a` sudah ada
(`stock-backup/`), dan `super` tidak disentuh.

Langkah (semua di PC; ganti `$SET` dengan folder set ini):

1. Backup ulang kalau perlu, lalu cek slot aktif:
   `fastboot getvar current-slot`
   Kalau hasilnya `b`, pakai slot A sebagai korban dan tukar semua huruf `_b`/`_a` di bawah.
2. Pindah ke slot uji:
   `fastboot --set-active=b`
3. Flash komponen yang bukan logical partition:
   `fastboot flash boot_b $SET/boot.img`
   `fastboot flash vendor_boot_b $SET/vendor_boot.img`
   `fastboot flash dtbo_b $SET/dtbo.img`
   `fastboot flash vbmeta_b $SET/vbmeta_disabled.img`
4. Masuk fastbootd untuk partisi logical:
   `fastboot reboot fastboot`
   `fastboot flash vendor_dlkm $SET/vendor_dlkm.img`
5. Boot:
   `fastboot reboot`
6. Amati: apakah logo/bootloader hilang, apakah kernel sampai init (`adb devices`).

## Kalau gagal (prosedur balik)

1. Tahan Vol+/Vol- saat colok USB untuk masuk fastboot.
2. `fastboot --set-active=a` lalu `fastboot reboot`. Slot A tidak disentuh,
   jadi kembali ke sistem sekarang.
3. Kalau bootloop karena mencoba slot A: restore
   `fastboot flash boot_a stock-backup/boot_a.img`,
   `fastboot flash vendor_boot_a stock-backup/vendor_boot_a.img`,
   `fastboot flash dtbo_a stock-backup/dtbo_a.img`,
   `fastboot flash vbmeta_a stock-backup/vbmeta_stock_a.img`.
4. Ambil bukti sebelum restore: `adb shell cat /sys/fs/pstore/console-ramoops*`
   atau dump `expdb`/`pstore` seperti sebelumnya.

## Yang dicari dari test pertama

1. Kernel 6.12 benar-benar start (bukan panic LK `g_boot_info.hdr_loaded`).
2. Titik berhenti pertama: mount root, UFS, atau init.
3. Pesan `Unknown symbol` / `disagrees about version of symbol module_layout`
   kalau modul first-stage ditolak (berarti vermagic/CRC tidak cocok).
4. Apakah `adb` hidup (menentukan langkah berikutnya: display vs storage).

Jangan lanjut ke panel/touch sebelum kernel terbukti sampai init.
