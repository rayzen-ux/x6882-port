#!/usr/bin/env python3
"""Test sintetis package_images.py: boot v4 + boot v2, vendor_boot v4, dtbo, filter modul."""
import gzip
import io
import os
import struct
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import package_images as P

HERE = os.path.dirname(os.path.abspath(__file__))
FAIL = []


def check(cond, label):
    print(("PASS " if cond else "FAIL ") + label)
    if not cond:
        FAIL.append(label)


def gz(data):
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        g.write(data)
    return buf.getvalue()


def make_boot_v4(kernel, ramdisk):
    page = 4096
    hdr = bytearray(page)
    hdr[:8] = b"ANDROID!"
    struct.pack_into("<II", hdr, 8, len(kernel), len(ramdisk))
    struct.pack_into("<I", hdr, 20, 1584)   # header_size
    struct.pack_into("<I", hdr, 40, 4)      # header_version
    hdr[44:44 + 11] = b"console=tty"
    out = bytearray(hdr) + kernel
    out += b"\x00" * (P.align(len(out), page) - len(out)) + ramdisk
    out += b"\x00" * (P.align(len(out), page) - len(out))
    return P.pad_to(bytes(out), 8 * 1024 * 1024)


def make_boot_v2(kernel, ramdisk, dtb):
    page = 2048
    hdr = bytearray(page)
    hdr[:8] = b"ANDROID!"
    struct.pack_into("<IIIIIIII", hdr, 8, len(kernel), 0x40080000,
                     len(ramdisk), 0x44000000, 0, 0, 0x4C000000, page)
    struct.pack_into("<I", hdr, 40, 2)
    hdr[64:64 + 7] = b"cmdline"
    struct.pack_into("<I", hdr, 1648, len(dtb))
    out = bytearray(hdr)
    for blob in (kernel, ramdisk, dtb):
        out += blob
        out += b"\x00" * (P.align(len(out), page) - len(out))
    return P.pad_to(bytes(out), 4 * 1024 * 1024)


def make_vendor_boot(platform_blob, recovery_blob, dtb):
    page = 4096
    ramdisk = platform_blob + recovery_blob
    hdr = bytearray(page)
    hdr[:8] = b"VNDRBOOT"
    struct.pack_into("<II", hdr, 8, 4, page)
    struct.pack_into("<I", hdr, 24, len(ramdisk))
    struct.pack_into("<II", hdr, 2096, 2128, len(dtb))
    struct.pack_into("<IIII", hdr, 2112, 216, 2, 108, 0)
    out = bytearray(hdr) + ramdisk
    out += b"\x00" * (P.align(len(out), page) - len(out)) + dtb
    out += b"\x00" * (P.align(len(out), page) - len(out))
    offset = 0
    for blob, rtype, name in ((platform_blob, 1, "first_stage_ramdisk"),
                              (recovery_blob, 2, "recovery")):
        entry = bytearray(108)
        struct.pack_into("<III", entry, 0, len(blob), offset, rtype)
        entry[12:12 + len(name)] = name.encode()
        out += entry
        offset += len(blob)
    out += b"\x00" * (P.align(len(out), page) - len(out))
    return P.pad_to(bytes(out), 16 * 1024 * 1024)


def make_dtbo(overlay, total_size=8 * 1024 * 1024):
    out = bytearray()
    out += struct.pack(">8I", 0xD7B7AB1E, 64 + len(overlay), 32, 32, 1, 32, 2048, 0)
    out += struct.pack(">8I", len(overlay), 64, 0, 0, 0, 0, 0, 0)
    out += overlay
    return P.pad_to(bytes(out), total_size)


def main():
    tmp = tempfile.mkdtemp(prefix="x6882-pack-test-")
    art = os.path.join(tmp, "artifact")
    stock = os.path.join(tmp, "stock")
    out = os.path.join(tmp, "out")
    os.makedirs(art)
    os.makedirs(stock)

    # artifact: kernel gzip + lz4 + raw, dtb, overlay, modul sebagian dari daftar
    fake_image = b"\x00" * 56 + b"ARM\x64" + b"K" * 5000
    open(os.path.join(art, "Image"), "wb").write(fake_image)
    open(os.path.join(art, "Image.gz"), "wb").write(gz(fake_image))
    open(os.path.join(art, "Image.lz4"), "wb").write(
        P.lz4_legacy_compress_literal(fake_image))
    open(os.path.join(art, "x6882.dtb"), "wb").write(b"\xd0\x0d\xfe\xed" + b"D" * 1000)
    open(os.path.join(art, "x6882-overlay.dtbo"), "wb").write(
        b"\xd0\x0d\xfe\xed" + b"O" * 2000)
    load_list = P.read_list(os.path.join(HERE, "modules-load-vendor-boot.txt"))
    # sediakan 10 modul pertama dari daftar (satu dengan underscore dibalik)
    provided = load_list[:10]
    for n in provided:
        name = n.replace("-", "_") if "-" in n else n
        open(os.path.join(art, name), "wb").write(b"KO612:" + n.encode())
    open(os.path.join(art, "modul-tidak-dirujuk.ko"), "wb").write(b"X")

    # stock boot v4 kernel gzip
    stock_kernel = gz(b"\x00" * 56 + b"ARM\x64" + b"S" * 3000)
    stock_ramdisk = gz(P.cpio_build([P.CpioEntry("init", b"#!/bin/sh\n", 0o100755)]))
    open(os.path.join(stock, "boot_a.img"), "wb").write(
        make_boot_v4(stock_kernel, stock_ramdisk))

    # stock vendor_boot: platform utuh, recovery berisi modul 5.10 lama
    platform_cpio = P.cpio_build([P.CpioEntry("first_stage_ramdisk/fstab", b"fstab")])
    platform_blob = P.lz4_legacy_compress_literal(platform_cpio)
    rec_entries = [P.CpioEntry("init", b"recovery-init", 0o100755),
                   P.CpioEntry("lib/modules/modules.load",
                               ("\n".join(load_list) + "\n").encode()),
                   P.CpioEntry("lib/modules/modules.dep", b"stale")]
    for n in load_list:
        rec_entries.append(P.CpioEntry("lib/modules/" + n, b"KO510"))
    recovery_blob = P.lz4_legacy_compress_literal(P.cpio_build(rec_entries))
    open(os.path.join(stock, "vendor_boot_a.img"), "wb").write(
        make_vendor_boot(platform_blob, recovery_blob, b"\xd0\x0d\xfe\xed" + b"old"))

    # stock dtbo: pakai header persis dump asli bila ada, else sintetis
    real_dtbo = os.path.join(HERE, "..", "dtbo-jvaswb.img")
    if os.path.isfile(real_dtbo):
        stock_dtbo = open(real_dtbo, "rb").read()
        print("dtbo fixture: dump asli %d byte" % len(stock_dtbo))
    else:
        stock_dtbo = make_dtbo(b"\xd0\x0d\xfe\xed" + b"old-overlay")
    open(os.path.join(stock, "dtbo_a.img"), "wb").write(stock_dtbo)

    # unit: LZ4 legacy roundtrip pure python
    blob = os.urandom(100000) + b"A" * 100000
    check(P.lz4_legacy_decompress_pure(P.lz4_legacy_compress_literal(blob)) == blob,
          "lz4 legacy literal roundtrip")
    # unit: cpio roundtrip
    entries = P.cpio_parse(P.cpio_build(rec_entries))
    check([e.name for e in entries] == [e.name for e in rec_entries], "cpio roundtrip nama")
    # unit: boot v2 parse/build
    b2 = make_boot_v2(gz(fake_image), stock_ramdisk, b"DTB2")
    info2 = P.parse_boot(b2)
    check(info2["version"] == 2 and info2["dtb_size"] == 4, "boot v2 parse")
    rebuilt2 = P.parse_boot(P.build_boot(b2, info2, gz(fake_image + b"baru"), []))
    check(rebuilt2["ramdisk"] == stock_ramdisk, "boot v2 rebuild ramdisk utuh")

    # e2e inspect-only lalu packaging penuh
    cmd = [sys.executable, os.path.join(HERE, "package_images.py"),
           "--artifact", art, "--stock-dir", stock, "--out-dir", out]
    r = subprocess.run(cmd + ["--inspect-only"], capture_output=True, text=True)
    check(r.returncode == 0, "inspect-only exit 0")
    check(not os.path.exists(os.path.join(out, "boot.img")), "inspect-only tidak menulis image")
    r = subprocess.run(cmd, capture_output=True, text=True)
    print(r.stdout)
    if r.returncode != 0:
        print(r.stderr)
    check(r.returncode == 0, "packaging exit 0")

    for name, stock_name in (("boot.img", "boot_a.img"),
                             ("vendor_boot.img", "vendor_boot_a.img"),
                             ("dtbo.img", "dtbo_a.img")):
        p = os.path.join(out, name)
        check(os.path.isfile(p) and
              os.path.getsize(p) == os.path.getsize(os.path.join(stock, stock_name)),
              "%s ada dan seukuran stock" % name)

    nb = P.parse_boot(open(os.path.join(out, "boot.img"), "rb").read())
    check(nb["kernel"] == gz(fake_image), "boot kernel = Image.gz artifact")
    check(nb["ramdisk"] == stock_ramdisk, "boot ramdisk stock dipertahankan")
    check("console=tty" in nb["cmdline"], "boot cmdline dipertahankan")

    nv = P.parse_vendor_boot(open(os.path.join(out, "vendor_boot.img"), "rb").read())
    check(nv["dtb"] == b"\xd0\x0d\xfe\xed" + b"D" * 1000, "vendor_boot dtb diganti")
    plat, rec = nv["fragments"][0], nv["fragments"][1]
    check(plat["data"] == platform_blob, "platform ramdisk tidak diubah")
    _k, cpio = P.decompress_ramdisk(rec["data"], [])
    names = [e.name for e in P.cpio_parse(cpio)]
    kos = [n for n in names if n.endswith(".ko")]
    check(sorted(os.path.basename(k) for k in kos) == sorted(provided),
          "recovery ramdisk hanya berisi 10 modul 6.12 yang tersedia")
    check("init" in names, "file non-modul recovery dipertahankan")
    dep = [e for e in P.cpio_parse(cpio)
           if e.name == "lib/modules/modules.dep"]
    check(not dep or b"stale" not in dep[0].data,
          "metadata modul basi dibuang/dibuat ulang")
    load_entry = [e for e in P.cpio_parse(cpio)
                  if e.name == "lib/modules/modules.load"][0]
    check(load_entry.data.decode().split() == provided,
          "modules.load terfilter sesuai urutan stock")

    nd = open(os.path.join(out, "dtbo.img"), "rb").read()
    magic, total, hs, es, count, eoff, page, _ = struct.unpack_from(">8I", nd, 0)
    e_size, e_off = struct.unpack_from(">II", nd, eoff)
    check(magic == 0xD7B7AB1E and count == 1 and page == 2048, "dtbo header dipertahankan")
    check(nd[e_off:e_off + e_size] == b"\xd0\x0d\xfe\xed" + b"O" * 2000,
          "dtbo entri = overlay baru")
    check(total == e_off + e_size, "dtbo total size benar")

    report = open(os.path.join(out, "report.txt")).read()
    check("vendor_dlkm" in report and "vbmeta" in report, "report menyebut vendor_dlkm/vbmeta pending")
    check(load_list[10] in report, "report mendaftar modul yang hilang")
    check("Image.gz" in report, "report menyebut pilihan kernel")

    # --- KernelSU ramdisk: boot v4 gzip + ramdisk LZ4 legacy terpatch KSU
    ksu_entries = [
        P.CpioEntry("debug_ramdisk", b"", 0o040755),
        P.CpioEntry("first_stage_ramdisk/fstab", b"fstab-ksu-test"),
        P.CpioEntry("init", b"KSU-WRAPPER-INIT", 0o100755, uid=0, gid=0),
        P.CpioEntry("init.real", b"STOCK-INIT-REAL", 0o100750, uid=0, gid=2000),
        P.CpioEntry("kernelsu.ko", b"KSU-KO" * 100, 0o100644),
        P.CpioEntry("ksu_config", b"config", 0o100600),
        P.CpioEntry("stock_image.sha1", b"abc123", 0o100644),
        P.CpioEntry("system/etc/ramdisk/build.prop", b"ro.x=1\n", 0o100644),
    ]
    ksu_ramdisk = P.lz4_legacy_compress_literal(P.cpio_build(ksu_entries))
    stock2 = os.path.join(tmp, "stock-ksu")
    out2 = os.path.join(tmp, "out-ksu")
    out3 = os.path.join(tmp, "out-keep-ksu")
    os.makedirs(stock2)
    open(os.path.join(stock2, "boot_a.img"), "wb").write(
        make_boot_v4(stock_kernel, ksu_ramdisk))
    for fn in ("vendor_boot_a.img", "dtbo_a.img"):
        open(os.path.join(stock2, fn), "wb").write(
            open(os.path.join(stock, fn), "rb").read())
    cmd2 = [sys.executable, os.path.join(HERE, "package_images.py"),
            "--artifact", art, "--stock-dir", stock2, "--out-dir", out2]
    r = subprocess.run(cmd2 + ["--inspect-only"], capture_output=True, text=True)
    check(r.returncode == 0, "KSU inspect-only exit 0")
    check("KernelSU TERDETEKSI" in r.stdout, "KSU inspect melaporkan deteksi")
    check(not os.path.exists(os.path.join(out2, "boot.img")),
          "KSU inspect-only tidak menulis image")
    r = subprocess.run(cmd2, capture_output=True, text=True)
    print(r.stdout)
    if r.returncode != 0:
        print(r.stderr)
    check(r.returncode == 0, "KSU packaging exit 0")
    nb2 = P.parse_boot(open(os.path.join(out2, "boot.img"), "rb").read())
    _k, cpio2 = P.decompress_ramdisk(nb2["ramdisk"], [])
    entries2 = {e.name: e for e in P.cpio_parse(cpio2)}
    check(entries2["init"].data == b"STOCK-INIT-REAL",
          "KSU strip: init = isi init.real")
    check(entries2["init"].mode == 0o100750 and entries2["init"].gid == 2000,
          "KSU strip: mode/gid init dari init.real")
    check(not any(n in entries2 for n in
                  ("kernelsu.ko", "ksu_config", "stock_image.sha1", "init.real")),
          "KSU strip: kernelsu.ko/ksu_config/stock_image.sha1/init.real hilang")
    check(entries2["first_stage_ramdisk/fstab"].data == b"fstab-ksu-test"
          and "debug_ramdisk" in entries2
          and entries2["system/etc/ramdisk/build.prop"].data == b"ro.x=1\n",
          "KSU strip: entri lain dipertahankan")
    report2 = open(os.path.join(out2, "report.txt")).read()
    check("KernelSU DI-STRIP" in report2 and "kernelsu.ko" in report2,
          "KSU report menyebut strip + file dibuang")
    # --keep-ksu: ramdisk byte-identik
    cmd3 = [sys.executable, os.path.join(HERE, "package_images.py"),
            "--artifact", art, "--stock-dir", stock2, "--out-dir", out3,
            "--keep-ksu"]
    r = subprocess.run(cmd3, capture_output=True, text=True)
    check(r.returncode == 0, "--keep-ksu exit 0")
    nb3 = P.parse_boot(open(os.path.join(out3, "boot.img"), "rb").read())
    check(nb3["ramdisk"] == ksu_ramdisk, "--keep-ksu ramdisk tidak diubah")
    check("DIPERTAHANKAN" in open(os.path.join(out3, "report.txt")).read(),
          "--keep-ksu report menyebut dipertahankan")
    # unit: kernelsu.ko tanpa init.real -> init tidak ditebak-hapus
    rep, warn = [], []
    odd = P.lz4_legacy_compress_literal(P.cpio_build([
        P.CpioEntry("init", b"MAYBE-WRAPPER", 0o100755),
        P.CpioEntry("kernelsu.ko", b"KO", 0o100644)]))
    new_odd, odd_info = P.process_boot_ramdisk(odd, False, rep, warn)
    _k, cpio_odd = P.decompress_ramdisk(new_odd, [])
    names_odd = [e.name for e in P.cpio_parse(cpio_odd)]
    check(names_odd == ["init"] and any("init.real" in w for w in warn),
          "KSU tanpa init.real: init dipertahankan + warning")


    print("\n%d FAIL" % len(FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
