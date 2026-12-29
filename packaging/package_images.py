#!/usr/bin/env python3
"""Rakit image boot/vendor_boot/dtbo X6882 kernel 6.12 dari artifact CI + dump stock.

Stdlib only. Kompresi LZ4 legacy memakai CLI `lz4` bila ada
(Termux: `pkg install lz4`); tanpa CLI, dekompresi tetap jalan (pure python)
tapi rekompresi jatuh ke encoder literal-only yang hasilnya besar dan
kemungkinan tidak muat di partisi -- script akan melaporkannya.

Script ini TIDAK pernah menulis ke block device. Output hanya file biasa
di --out-dir, untuk diperiksa dulu sebelum keputusan flash apa pun.
vendor_dlkm dan vbmeta SENGAJA belum ditangani di tahap ini.
"""
import argparse
import gzip
import hashlib
import io
import os
import shutil
import struct
import subprocess
import sys
import zipfile

LZ4_LEGACY_MAGIC = b"\x02\x21\x4c\x18"
LZ4_FRAME_MAGIC = b"\x04\x22\x4d\x18"
GZIP_MAGIC = b"\x1f\x8b"
XZ_MAGIC = b"\xfd7zXZ\x00"
MTK_MAGIC = 0x58881688  # header MediaTek di depan kernel/ramdisk sebagian device


def align(x, page):
    return (x + page - 1) // page * page


def norm(name):
    """Nama modul dinormalisasi untuk pencocokan hyphen/underscore."""
    return name.replace("-", "_")


# ---------------------------------------------------------------- LZ4 legacy
def lz4_legacy_decompress_pure(data):
    if data[:4] != LZ4_LEGACY_MAGIC:
        raise ValueError("bukan LZ4 legacy frame")
    out = bytearray()
    pos = 4
    while pos + 4 <= len(data):
        (bsize,) = struct.unpack_from("<I", data, pos)
        pos += 4
        if bsize == 0:
            break
        block = data[pos:pos + bsize]
        if len(block) != bsize:
            raise ValueError("LZ4 legacy block terpotong")
        pos += bsize
        out += _lz4_block_decompress(block)
    return bytes(out)


def _lz4_block_decompress(src):
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        out += src[i:i + lit_len]
        i += lit_len
        if i >= n:
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0:
            raise ValueError("LZ4 offset 0")
        match_len = token & 0x0F
        if match_len == 15:
            while True:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        match_len += 4
        start = len(out) - offset
        if start < 0:
            raise ValueError("LZ4 offset melewati awal output")
        for j in range(match_len):
            out.append(out[start + j])
    return bytes(out)


def lz4_legacy_compress_literal(data):
    """Encoder LZ4 legacy valid tapi tanpa kompresi (fallback darurat)."""
    out = bytearray(LZ4_LEGACY_MAGIC)
    chunk = 4 * 1024 * 1024
    for off in range(0, len(data), chunk):
        part = data[off:off + chunk]
        block = bytearray()
        lit = len(part)
        if lit < 15:
            block.append(lit << 4)
        else:
            block.append(0xF0)
            rem = lit - 15
            while rem >= 255:
                block.append(255)
                rem -= 255
            block.append(rem)
        block += part
        out += struct.pack("<I", len(block)) + block
    return bytes(out)


def lz4_legacy_decompress(data, warnings):
    exe = shutil.which("lz4")
    if exe:
        p = subprocess.run([exe, "-d", "-f", "-q", "-c"], input=data,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode == 0:
            return p.stdout
        warnings.append("CLI lz4 gagal dekompresi (%s), fallback pure python"
                        % p.stderr.decode(errors="replace").strip())
    return lz4_legacy_decompress_pure(data)


def lz4_legacy_compress(data, warnings):
    exe = shutil.which("lz4")
    if exe:
        p = subprocess.run([exe, "-l", "-9", "-f", "-q", "-c"], input=data,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode == 0 and p.stdout[:4] == LZ4_LEGACY_MAGIC:
            return p.stdout
        warnings.append("CLI lz4 gagal kompresi legacy (%s), fallback literal-only"
                        % p.stderr.decode(errors="replace").strip())
    else:
        warnings.append(
            "CLI `lz4` tidak ditemukan: rekompresi ramdisk memakai encoder "
            "literal-only (hasil besar, mungkin tidak muat). Di Termux jalankan "
            "`pkg install lz4` lalu ulangi packaging.")
    return lz4_legacy_compress_literal(data)


# ---------------------------------------------------------------- cpio newc
class CpioEntry:
    __slots__ = ("name", "data", "mode", "uid", "gid", "nlink", "mtime",
                 "devmajor", "devminor", "rdevmajor", "rdevminor", "ino")

    def __init__(self, name, data=b"", mode=0o100644, uid=0, gid=0, nlink=1,
                 mtime=0, devmajor=0, devminor=0, rdevmajor=0, rdevminor=0, ino=0):
        self.name, self.data, self.mode = name, data, mode
        self.uid, self.gid, self.nlink, self.mtime = uid, gid, nlink, mtime
        self.devmajor, self.devminor = devmajor, devminor
        self.rdevmajor, self.rdevminor = rdevmajor, rdevminor
        self.ino = ino


def cpio_parse(data):
    entries = []
    pos = 0
    while pos + 110 <= len(data):
        hdr = data[pos:pos + 110]
        if hdr[:6] not in (b"070701", b"070702"):
            # padding nol di akhir arsip
            if hdr.strip(b"\x00") == b"":
                break
            raise ValueError("cpio: magic tidak dikenal di offset %d: %r" % (pos, hdr[:6]))
        fields = [int(hdr[6 + i * 8:14 + i * 8], 16) for i in range(13)]
        (ino, mode, uid, gid, nlink, mtime, filesize, devmajor, devminor,
         rdevmajor, rdevminor, namesize, _check) = fields
        name = data[pos + 110:pos + 110 + namesize - 1].decode(errors="replace")
        dstart = align(pos + 110 + namesize, 4)
        body = data[dstart:dstart + filesize]
        pos = align(dstart + filesize, 4)
        if name == "TRAILER!!!":
            break
        entries.append(CpioEntry(name, body, mode, uid, gid, nlink, mtime,
                                 devmajor, devminor, rdevmajor, rdevminor, ino))
    return entries


def cpio_build(entries):
    out = bytearray()
    for idx, e in enumerate(entries):
        name_b = e.name.encode() + b"\x00"
        fields = [e.ino or (idx + 1), e.mode, e.uid, e.gid, e.nlink, e.mtime,
                  len(e.data), e.devmajor, e.devminor, e.rdevmajor,
                  e.rdevminor, len(name_b), 0]
        out += b"070701" + b"".join(b"%08x" % (f & 0xFFFFFFFF) for f in fields)
        out += name_b
        out += b"\x00" * (align(len(out), 4) - len(out))
        out += e.data
        out += b"\x00" * (align(len(out), 4) - len(out))
    trailer = CpioEntry("TRAILER!!!", b"", mode=0, nlink=1)
    name_b = b"TRAILER!!!\x00"
    fields = [0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, len(name_b), 0]
    out += b"070701" + b"".join(b"%08x" % f for f in fields) + name_b
    out += b"\x00" * (align(len(out), 4) - len(out))
    out += b"\x00" * (align(len(out), 512) - len(out))
    return bytes(out)


# ---------------------------------------------------------------- artifact
class Artifact:
    def __init__(self, path):
        self.files = {}  # basename -> bytes (hanya file kecil/ko dibaca saat perlu)
        self._zip = None
        self._dir = None
        if os.path.isdir(path):
            self._dir = path
            for root, _dirs, names in os.walk(path):
                for n in names:
                    self.files.setdefault(n, os.path.join(root, n))
        elif zipfile.is_zipfile(path):
            self._zip = zipfile.ZipFile(path)
            for info in self._zip.infolist():
                if not info.is_dir():
                    self.files.setdefault(os.path.basename(info.filename), info.filename)
        else:
            raise ValueError("--artifact harus zip atau direktori: %s" % path)

    def has(self, name):
        return name in self.files

    def read(self, name):
        ref = self.files[name]
        if self._zip:
            return self._zip.read(ref)
        with open(ref, "rb") as f:
            return f.read()

    def ko_names(self):
        return sorted(n for n in self.files if n.endswith(".ko"))


def read_list(path):
    with open(path) as f:
        return [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]


def find_stock(stock_dir, candidates):
    for c in candidates:
        p = os.path.join(stock_dir, c)
        if os.path.isfile(p):
            return p
    return None


# ---------------------------------------------------------------- boot.img
def detect_kernel_kind(data):
    if data[:2] == GZIP_MAGIC:
        return "gzip"
    if data[:4] in (LZ4_LEGACY_MAGIC, LZ4_FRAME_MAGIC):
        return "lz4"
    if data[:6] == XZ_MAGIC:
        return "xz"
    if len(data) > 60 and data[56:60] == b"ARM\x64":
        return "raw"
    return "unknown"


def parse_boot(data):
    if data[:8] != b"ANDROID!":
        raise ValueError("boot.img: magic ANDROID! tidak ditemukan")
    version, = struct.unpack_from("<I", data, 40)
    info = {"version": version}
    if version >= 3:
        kernel_size, ramdisk_size = struct.unpack_from("<II", data, 8)
        header_size, = struct.unpack_from("<I", data, 20)
        page = 4096
        sig_size = 0
        if version >= 4:
            sig_size, = struct.unpack_from("<I", data, 1580)
        koff = page
        roff = align(koff + kernel_size, page)
        soff = align(roff + ramdisk_size, page)
        info.update(page=page, header_size=header_size, kernel_size=kernel_size,
                    ramdisk_size=ramdisk_size, kernel_off=koff, ramdisk_off=roff,
                    sig_size=sig_size, sig_off=soff,
                    cmdline=data[44:44 + 1536].split(b"\x00")[0].decode(errors="replace"))
    else:
        (kernel_size, _ka, ramdisk_size, _ra, second_size, _sa, _tags,
         page) = struct.unpack_from("<IIIIIIII", data, 8)
        info.update(page=page, kernel_size=kernel_size, ramdisk_size=ramdisk_size,
                    second_size=second_size,
                    cmdline=(data[64:64 + 512].split(b"\x00")[0] + b" " +
                             data[608:608 + 1024].split(b"\x00")[0]).decode(errors="replace").strip())
        off = page
        info["kernel_off"] = off
        off = align(off + kernel_size, page)
        info["ramdisk_off"] = off
        off = align(off + ramdisk_size, page)
        info["second_off"] = off
        off = align(off + second_size, page)
        if version >= 1:
            rd_size, = struct.unpack_from("<I", data, 1632)
            rd_off, = struct.unpack_from("<Q", data, 1636)
            info.update(recovery_dtbo_size=rd_size, recovery_dtbo_off=rd_off)
            off = align(off + rd_size, page)
        if version >= 2:
            dtb_size, = struct.unpack_from("<I", data, 1648)
            info.update(dtb_size=dtb_size, dtb_off=off)
    info["kernel"] = data[info["kernel_off"]:info["kernel_off"] + info["kernel_size"]]
    info["ramdisk"] = data[info["ramdisk_off"]:info["ramdisk_off"] + info["ramdisk_size"]]
    return info


KSU_FILES = ("kernelsu.ko", "ksu_config", "stock_image.sha1")


def _cpio_norm_name(name):
    return name[2:] if name.startswith("./") else name


def process_boot_ramdisk(blob, keep_ksu, report, warnings):
    """Deteksi ramdisk KernelSU; default strip ke bentuk stock-like.

    Mengembalikan (blob_baru, info). Ramdisk tanpa KSU atau --keep-ksu
    dikembalikan byte-identik (tidak direkompresi).
    """
    info = {"detected": False, "stripped": False, "removed": [],
            "size_before": len(blob), "size_after": len(blob)}
    try:
        kind, cpio = decompress_ramdisk(blob, warnings)
        entries = cpio_parse(cpio)
    except Exception as exc:
        warnings.append("ramdisk boot tidak bisa diperiksa untuk KernelSU (%s); "
                        "ramdisk dipertahankan apa adanya" % exc)
        report.append("ramdisk boot: format tidak dikenali, pemeriksaan "
                      "KernelSU dilewati, ramdisk tidak diubah")
        return blob, info
    names = {_cpio_norm_name(e.name) for e in entries}
    detected = "kernelsu.ko" in names or ("init.real" in names and "ksu_config" in names)
    info["detected"] = detected
    info["format"] = kind
    if not detected:
        report.append("ramdisk boot: format %s, %d byte, KernelSU tidak terdeteksi"
                      % (kind, len(blob)))
        return blob, info
    found = sorted(n for n in ("kernelsu.ko", "ksu_config", "stock_image.sha1",
                               "init.real") if n in names)
    report.append("ramdisk boot: format %s, %d byte, KernelSU TERDETEKSI (%s) -- "
                  "dump boot_a adalah template custom kernel/KernelSU, bukan stock murni"
                  % (kind, len(blob), ", ".join(found)))
    if keep_ksu:
        report.append("KernelSU DIPERTAHANKAN (--keep-ksu): ramdisk tidak diubah, "
                      "%d byte" % len(blob))
        return blob, info

    init_real = next((e for e in entries if _cpio_norm_name(e.name) == "init.real"), None)
    removed = []
    new_entries = []
    init_written = False
    for e in entries:
        name = _cpio_norm_name(e.name)
        if name in KSU_FILES:
            removed.append(name)
            continue
        if name == "init.real":
            # sudah dicatat sebagai "menjadi init" saat entri init diproses;
            # bila init belum ketemu, ditangani di entri init / setelah loop
            continue
        if name == "init" and init_real is not None:
            # init wrapper diganti isi+metadata init.real, di posisi init
            replacement = CpioEntry(
                e.name, init_real.data, init_real.mode, init_real.uid,
                init_real.gid, init_real.nlink, init_real.mtime,
                init_real.devmajor, init_real.devminor, init_real.rdevmajor,
                init_real.rdevminor, init_real.ino)
            new_entries.append(replacement)
            init_written = True
            removed.append("init (wrapper KernelSU, diganti init.real)")
            removed.append("init.real (menjadi init)")
            continue
        new_entries.append(e)
    if init_real is not None and not init_written:
        # tidak ada entri init: init.real menjadi init di akhir daftar
        init_real.name = "init"
        new_entries.append(init_real)
        removed.append("init.real (menjadi init)")
    if init_real is None:
        warnings.append("KernelSU terdeteksi tapi init.real tidak ada; entri init "
                        "TIDAK dihapus/diganti (tidak menebak), hanya file "
                        "kernelsu.ko/ksu_config/stock_image.sha1 yang dibuang. "
                        "Periksa manual apakah init masih wrapper KernelSU.")
        report.append("WARNING: init.real tidak ditemukan; init dipertahankan apa adanya")
    new_blob = compress_ramdisk(kind, cpio_build(new_entries), warnings)
    info.update(stripped=True, removed=removed, size_after=len(new_blob))
    report.append("KernelSU DI-STRIP: dibuang %s" % ", ".join(removed))
    report.append("ramdisk boot sesudah strip: %d -> %d byte (format %s dipertahankan)"
                  % (len(blob), len(new_blob), kind))
    return new_blob, info


def build_boot(stock, info, new_kernel, warnings, new_ramdisk=None):
    page = info["page"]
    version = info["version"]
    ramdisk = info["ramdisk"] if new_ramdisk is None else new_ramdisk
    hdr = bytearray(stock[:page])
    struct.pack_into("<I", hdr, 8, len(new_kernel))
    if version >= 3:
        struct.pack_into("<I", hdr, 12, len(ramdisk))
        out = bytearray(hdr)
        out += new_kernel
        out += b"\x00" * (align(len(out), page) - len(out))
        out += ramdisk
        out += b"\x00" * (align(len(out), page) - len(out))
        if version >= 4 and info["sig_size"]:
            warnings.append("boot v4 signature stock (%d byte) dibuang; "
                            "image hasil rakitan tidak punya AVB signature" % info["sig_size"])
            struct.pack_into("<I", out, 1580, 0)
        return bytes(out)
    # v0-v2
    struct.pack_into("<I", hdr, 16, len(ramdisk))
    second = stock[info["second_off"]:info["second_off"] + info["second_size"]]
    rec_dtbo = b""
    dtb = b""
    if version >= 1 and info.get("recovery_dtbo_size"):
        rec_dtbo = stock[info["recovery_dtbo_off"]:
                         info["recovery_dtbo_off"] + info["recovery_dtbo_size"]]
    if version >= 2 and info.get("dtb_size"):
        dtb = stock[info["dtb_off"]:info["dtb_off"] + info["dtb_size"]]
    out = bytearray(hdr)
    for blob in (new_kernel, ramdisk, second, rec_dtbo, dtb):
        if blob:
            out += blob
            out += b"\x00" * (align(len(out), page) - len(out))
    if version >= 1 and rec_dtbo:
        rd_off = align(page + align(len(new_kernel), page) +
                       align(len(ramdisk), page) +
                       align(len(second), page), page)
        struct.pack_into("<Q", out, 1636, rd_off)
    # id = sha1(kernel|size|ramdisk|size|second|size[|rec_dtbo|size[|dtb|size]])
    h = hashlib.sha1()
    for blob in (new_kernel, ramdisk, second):
        h.update(blob)
        h.update(struct.pack("<I", len(blob)))
    if version >= 1:
        h.update(rec_dtbo)
        h.update(struct.pack("<I", len(rec_dtbo)))
    if version >= 2:
        h.update(dtb)
        h.update(struct.pack("<I", len(dtb)))
    out[576:576 + 32] = h.digest() + b"\x00" * 12
    return bytes(out)


def choose_kernel(artifact, stock_kernel, warnings):
    """Pilih Image* artifact yang kompresinya sama dengan kernel stock."""
    mtk = None
    payload = stock_kernel
    if len(stock_kernel) >= 512 and struct.unpack_from("<I", stock_kernel, 0)[0] == MTK_MAGIC:
        mtk = bytearray(stock_kernel[:512])
        payload = stock_kernel[512:]
        warnings.append("kernel stock punya header MediaTek 512 byte; "
                        "header yang sama dipakai ulang untuk kernel baru")
    kind = detect_kernel_kind(payload)
    want = {"gzip": "Image.gz", "lz4": "Image.lz4", "raw": "Image",
            "xz": "Image.xz"}.get(kind)
    if want is None:
        raise ValueError("kompresi kernel stock tidak dikenali (magic %s); "
                         "kirim info ini sebelum lanjut" % payload[:8].hex())
    if not artifact.has(want):
        raise ValueError("kernel stock terkompresi %s tapi artifact tidak punya %s"
                         % (kind, want))
    new_payload = artifact.read(want)
    if kind == "lz4" and payload[:4] != new_payload[:4]:
        warnings.append("sub-format LZ4 kernel stock (%s) beda dengan %s artifact "
                        "(%s); bootloader MediaTek umumnya menerima legacy, "
                        "tapi ini perlu dicatat sebelum boot test"
                        % (payload[:4].hex(), want, new_payload[:4].hex()))
    if mtk is not None:
        struct.pack_into("<I", mtk, 4, len(new_payload))
        return want, kind, bytes(mtk) + new_payload
    return want, kind, new_payload


# ---------------------------------------------------------------- vendor_boot
def parse_vendor_boot(data):
    if data[:8] != b"VNDRBOOT":
        raise ValueError("vendor_boot: magic VNDRBOOT tidak ditemukan")
    version, page = struct.unpack_from("<II", data, 8)
    ramdisk_size, = struct.unpack_from("<I", data, 24)
    header_size, dtb_size = struct.unpack_from("<II", data, 2096)
    info = {"version": version, "page": page, "ramdisk_size": ramdisk_size,
            "header_size": header_size, "dtb_size": dtb_size,
            "cmdline": data[28:28 + 2048].split(b"\x00")[0].decode(errors="replace")}
    off = align(header_size, page)
    info["ramdisk_off"] = off
    info["ramdisk"] = data[off:off + ramdisk_size]
    off = align(off + ramdisk_size, page)
    info["dtb_off"] = off
    info["dtb"] = data[off:off + dtb_size]
    off = align(off + dtb_size, page)
    info["fragments"] = []
    info["bootconfig"] = b""
    if version >= 4:
        table_size, entry_num, entry_size, bootconfig_size = \
            struct.unpack_from("<IIII", data, 2112)
        info.update(table_size=table_size, entry_size=entry_size,
                    bootconfig_size=bootconfig_size, table_off=off)
        for i in range(entry_num):
            e = data[off + i * entry_size:off + (i + 1) * entry_size]
            size, offset, rtype = struct.unpack_from("<III", e, 0)
            name = e[12:44].split(b"\x00")[0].decode(errors="replace")
            info["fragments"].append({
                "size": size, "offset": offset, "type": rtype, "name": name,
                "raw_entry": bytearray(e),
                "data": info["ramdisk"][offset:offset + size]})
        boff = align(off + table_size, page)
        info["bootconfig"] = data[boff:boff + bootconfig_size]
    else:
        info["fragments"] = [{"size": ramdisk_size, "offset": 0, "type": 1,
                              "name": "", "raw_entry": None, "data": info["ramdisk"]}]
    return info


def decompress_ramdisk(blob, warnings):
    if blob[:4] == LZ4_LEGACY_MAGIC:
        return "lz4-legacy", lz4_legacy_decompress(blob, warnings)
    if blob[:2] == GZIP_MAGIC:
        return "gzip", gzip.decompress(blob)
    if blob[:6] in (b"070701", b"070702"):
        return "cpio", blob
    raise ValueError("format ramdisk tidak dikenali (magic %s)" % blob[:8].hex())


def compress_ramdisk(kind, cpio, warnings):
    if kind == "lz4-legacy":
        return lz4_legacy_compress(cpio, warnings)
    if kind == "gzip":
        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as g:
            g.write(cpio)
        return buf.getvalue()
    return cpio


# ---------------------------------------------------------------- strip .ko
# Modul dari artifact CI belum di-strip (debug symbol masih ada, ukurannya
# berkali lipat modul stock). Tanpa strip, recovery ramdisk tidak muat di
# partisi vendor_boot 64 MB. Stripper pure-python ini membuang section
# debug/symtab/strtab/comment, mempertahankan semua section SHF_ALLOC,
# relokasi (.rela*), dan .modinfo yang dibutuhkan module loader kernel.
_STRIP_DROP_PREFIX = (".debug", ".zdebug", ".gnu.debuglink")
_STRIP_DROP = {".comment", ".note.GNU-stack",
               ".llvm_addrsig", ".BTF", ".BTF.ext"}


def strip_ko(data):
    """Strip ELF64 relocatable (.ko). Kembalikan data baru, atau data asli
    bila formatnya tidak dikenali / tidak ada yang bisa dibuang."""
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return data
    (e_shoff,) = struct.unpack_from("<Q", data, 0x28)
    e_shentsize, e_shnum, e_shstrndx = struct.unpack_from("<HHH", data, 0x3A)
    if e_shoff == 0 or e_shentsize < 64 or e_shnum == 0:
        return data
    secs = []
    for i in range(e_shnum):
        off = e_shoff + i * e_shentsize
        name, typ, flags, addr, offset, size, link, info, addralign, entsize = \
            struct.unpack_from("<IIQQQQIIQQ", data, off)
        secs.append([name, typ, flags, addr, offset, size, link, info,
                     addralign, entsize])
    if e_shstrndx >= e_shnum:
        return data
    shstr = secs[e_shstrndx]
    shstr_data = data[shstr[4]:shstr[4] + shstr[5]]

    def sec_name(s):
        end = shstr_data.find(b"\x00", s[0])
        return shstr_data[s[0]:end].decode(errors="replace")

    keep = []
    for i, s in enumerate(secs):
        nm = sec_name(s)
        if i == 0:
            keep.append(i)
            continue
        if i == e_shstrndx:
            continue  # dibangun ulang di akhir
        if nm in _STRIP_DROP or nm.startswith(_STRIP_DROP_PREFIX):
            continue
        keep.append(i)
    # relokasi yang targetnya ikut dibuang (mis. .rela.debug_*) juga dibuang
    keep_set = set(keep)
    keep = [i for i in keep
            if not (secs[i][1] in (4, 9) and secs[i][7] not in keep_set)]
    if len(keep) == e_shnum - 1:
        return data  # tidak ada yang dibuang selain shstrtab
    remap = {old: new for new, old in enumerate(keep)}
    # shstrtab baru
    new_shstr = bytearray(b"\x00")
    name_off = {}
    for i in keep:
        nm = sec_name(secs[i])
        name_off[i] = len(new_shstr)
        new_shstr += nm.encode() + b"\x00"
    shstr_name_off = len(new_shstr)
    new_shstr += b".shstrtab\x00"

    out = bytearray(data[:64])  # ELF header, e_shoff diperbarui nanti
    new_secs = []
    for i in keep:
        s = list(secs[i])
        s[0] = name_off[i]
        if s[1] == 8:  # SHT_NOBITS: tidak ada data di file
            s[4] = len(out)
        elif s[5] > 0:
            a = max(1, s[8])
            pad = (-len(out)) % a
            out += b"\x00" * pad
            s[4] = len(out)
            out += data[secs[i][4]:secs[i][4] + s[5]]
        else:
            s[4] = len(out)
        # remap sh_link / sh_info (info hanya indeks section utk relokasi)
        if s[6] in remap:
            s[6] = remap[s[6]]
        elif s[6] != 0:
            s[6] = 0
        if s[1] in (4, 9) and s[7] in remap:  # RELA / REL
            s[7] = remap[s[7]]
        new_secs.append(s)
    # section .shstrtab di akhir
    shstr_idx = len(new_secs)
    out += bytes(new_shstr)
    new_secs.append([shstr_name_off, 3, 0, 0, len(out) - len(new_shstr),
                     len(new_shstr), 0, 0, 1, 0])
    pad = (-len(out)) % 8
    out += b"\x00" * pad
    e_shoff_new = len(out)
    for s in new_secs:
        out += struct.pack("<IIQQQQIIQQ", *s)
    struct.pack_into("<Q", out, 0x28, e_shoff_new)
    struct.pack_into("<HHH", out, 0x3A, 64, len(new_secs), shstr_idx)
    return bytes(out)


STALE_MODULE_META = ("modules.dep", "modules.dep.bin", "modules.alias",
                     "modules.alias.bin", "modules.symbols", "modules.symbols.bin",
                     "modules.devname", "modules.softdep", "modules.builtin",
                     "modules.builtin.modinfo", "modules.order")


def elf_info(data):
    """(ekspor, impor, modinfo) dari .ko ELF64."""
    shoff, = struct.unpack_from("<Q", data, 0x28)
    entsize, num, strndx = struct.unpack_from("<HHH", data, 0x3A)
    secs = [struct.unpack_from("<IIQQQQIIQQ", data, shoff + i * entsize)
            for i in range(num)]

    def cstr(off):
        return data[off:data.index(b"\x00", off)].decode(errors="replace")

    exports, imports, modinfo = set(), set(), []
    has_symtab = False
    for s in secs:
        if cstr(secs[strndx][4] + s[0]) == ".modinfo":
            modinfo = [x.decode(errors="replace") for x in
                       data[s[4]:s[4] + s[5]].split(b"\x00") if x]
        if s[1] != 2:  # SHT_SYMTAB
            continue
        has_symtab = True
        strtab = secs[s[6]][4]
        for off in range(s[4] + 24, s[4] + s[5], 24):
            name_off, info, _other, shndx = struct.unpack_from("<IBBH", data, off)
            name = cstr(strtab + name_off)
            if name.startswith("__ksymtab_"):
                exports.add(name[len("__ksymtab_"):])
            elif shndx == 0 and name and info >> 4 == 1:  # undefined, global
                imports.add(name)
    if not has_symtab:
        raise SystemExit("modul tanpa .symtab, tidak bisa dimuat kernel")
    return exports, imports, modinfo


def run_depmod(mods):
    """Pengganti depmod (pure python). mods: {nama: bytes}."""
    mods = {n: b for n, b in mods.items() if b[:4] == b"\x7fELF"}
    info = {n: elf_info(b) for n, b in mods.items()}
    owner = {sym: n for n, i in info.items() for sym in i[0]}
    direct = {n: sorted({owner[x] for x in i[1] if x in owner} - {n})
              for n, i in info.items()}
    dep, alias, soft = [], [], []
    for n in mods:
        seen, order, stack = {n}, [], list(direct[n])
        while stack:  # dependensi langsung dulu, lalu yang lebih dalam
            d = stack.pop(0)
            if d not in seen:
                seen.add(d)
                order.append(d)
                stack += direct[d]
        dep.append("%s:%s" % (n, "".join(" " + d for d in order)))
        mod = norm(n[:-3])
        for line in info[n][2]:
            if line.startswith("alias="):
                alias.append("alias %s %s" % (line[6:], mod))
            elif line.startswith("softdep="):
                soft.append("softdep %s %s" % (mod, line[8:]))
    return {k: ("".join(x + "\n" for x in v)).encode() for k, v in
            (("modules.dep", dep), ("modules.alias", alias), ("modules.softdep", soft))}


def parse_dep(blob):
    deps = {}
    for line in blob.decode().splitlines():
        k, _, v = line.partition(":")
        deps[os.path.basename(k)] = [os.path.basename(x) for x in v.split()]
    return deps


def rebuild_recovery_ramdisk(blob, artifact, load_list, recovery_list, dlkm_list,
                             report, warnings):
    kind, cpio = decompress_ramdisk(blob, warnings)
    entries = cpio_parse(cpio)
    report.append("recovery ramdisk: format %s, cpio %d byte, %d entri"
                  % (kind, len(cpio), len(entries)))

    # indeks modul artifact dengan nama ternormalisasi; nama persis menang
    art_by_norm = {}
    for n in artifact.ko_names():
        art_by_norm.setdefault(norm(n), n)
    for n in artifact.ko_names():
        art_by_norm[norm(n)] = n if norm(n) == n else art_by_norm[norm(n)]

    wanted = []
    for n in load_list + recovery_list:
        if n not in wanted:
            wanted.append(n)
    included = {}   # nama stock (yang dirujuk modules.load) -> nama file artifact
    missing = []
    for n in wanted:
        src = n if artifact.has(n) else art_by_norm.get(norm(n))
        if src:
            included[n] = src
        else:
            missing.append(n)

    kept = []
    removed_ko = removed_meta = 0
    module_dir = "lib/modules"
    for e in entries:
        base = os.path.basename(e.name)
        if e.name.startswith("lib/modules/") and base.endswith(".ko"):
            removed_ko += 1
            module_dir = os.path.dirname(e.name)
            if e.nlink > 1:
                warnings.append("modul stock %s hardlink (nlink=%d), diganti file biasa"
                                % (e.name, e.nlink))
            continue
        if e.name.startswith("lib/modules/") and base in STALE_MODULE_META:
            removed_meta += 1
            continue
        if e.name in ("lib/modules/modules.load", "lib/modules/modules.load.recovery"):
            continue  # ditulis ulang di bawah
        kept.append(e)

    load_out = [n for n in load_list if n in included]
    dlkm_norm = {norm(n) for n in dlkm_list}
    recovery_out = [n for n in recovery_list
                    if n in included or norm(n) in dlkm_norm]
    recovery_dropped = [n for n in recovery_list if n not in recovery_out]

    # tambahkan dependensi yang tidak tertulis di modules.load
    every = {n: strip_ko(artifact.read(n)) for n in artifact.ko_names()}
    deps = parse_dep(run_depmod(every)["modules.dep"])
    need, stack = set(), [included[n] for n in load_out]
    while stack:
        n = stack.pop()
        if n not in need:
            need.add(n)
            stack += deps.get(n, [])
    extra_deps = sorted(need - {included[n] for n in load_out})
    for n in extra_deps:
        included[n] = n
    report.append("dependensi tambahan: %s" % (", ".join(extra_deps) or "-"))

    new_entries = list(kept)
    # urutan modul mengikuti modules.load lalu sisa modules.load.recovery
    ordered = load_out + [n for n in recovery_out if n in included and n not in load_out]
    ordered += [n for n in extra_deps if n not in ordered]
    ko_before = ko_after = 0
    for n in ordered:
        raw = artifact.read(included[n])
        stripped = strip_ko(raw)
        ko_before += len(raw)
        ko_after += len(stripped)
        new_entries.append(CpioEntry("%s/%s" % (module_dir, n),
                                     stripped, mode=0o100644))
    meta = run_depmod({n: every[included[n]] for n in ordered})
    dep_text = "".join(
        "/lib/modules/%s:%s\n" % (k, "".join(" /lib/modules/" + x for x in v))
        for k, v in parse_dep(meta["modules.dep"]).items())
    meta["modules.dep"] = dep_text.encode()
    for n, b in meta.items():
        new_entries.append(CpioEntry("%s/%s" % (module_dir, n), b))
    new_entries.append(CpioEntry("lib/modules/modules.load",
                                 ("\n".join(load_out) + "\n").encode()))
    new_entries.append(CpioEntry("lib/modules/modules.load.recovery",
                                 ("\n".join(recovery_out) + "\n").encode()))

    report.append("modul stock lama dibuang: %d .ko, %d file metadata basi "
                  "(modules.dep/alias/softdep dibuat ulang dengan depmod)" % (removed_ko, removed_meta))
    report.append("modul 6.12 dimasukkan ke recovery ramdisk: %d" % len(ordered))
    report.append("strip modul: %d -> %d byte (debug/symtab dibuang)"
                  % (ko_before, ko_after))
    report.append("modules.load: %d/%d tersedia" % (len(load_out), len(load_list)))
    report.append("modules.load.recovery: %d/%d dipertahankan "
                  "(termasuk yang dimuat dari vendor_dlkm), %d dibuang"
                  % (len(recovery_out), len(recovery_list), len(recovery_dropped)))
    report.append("modul stock yang TIDAK ada versi 6.12-nya (%d), sengaja "
                  "ditinggal untuk boot test pertama:" % len(missing))
    for n in missing:
        report.append("  - %s" % n)
    if recovery_dropped:
        report.append("entri modules.load.recovery yang dibuang: %s"
                      % ", ".join(recovery_dropped))
    unused = [n for n in artifact.ko_names() if n not in set(included.values())]
    report.append("modul artifact yang tidak dirujuk daftar stock: %d (tidak dimasukkan)"
                  % len(unused))

    new_cpio = cpio_build(new_entries)
    return compress_ramdisk(kind, new_cpio, warnings), {
        "included": ordered, "missing": missing, "load_out": load_out}


def build_vendor_boot(stock, info, new_dtb, artifact, lists, report, warnings):
    fragments = []
    stats = None
    for frag in info["fragments"]:
        if frag["type"] == 2 or (info["version"] < 4 and frag is info["fragments"][0]):
            new_blob, stats = rebuild_recovery_ramdisk(
                frag["data"], artifact, lists[0], lists[1], lists[2], report, warnings)
            report.append("fragment ramdisk type=%d name=%r: %d -> %d byte"
                          % (frag["type"], frag["name"], frag["size"], len(new_blob)))
            fragments.append((frag, new_blob))
        else:
            report.append("fragment ramdisk type=%d name=%r: %d byte, tidak diubah"
                          % (frag["type"], frag["name"], frag["size"]))
            fragments.append((frag, frag["data"]))
    ramdisk = b"".join(b for _f, b in fragments)
    page = info["page"]
    hdr = bytearray(stock[:page])
    struct.pack_into("<I", hdr, 24, len(ramdisk))
    struct.pack_into("<I", hdr, 2100, len(new_dtb))
    out = bytearray(hdr)
    out += ramdisk
    out += b"\x00" * (align(len(out), page) - len(out))
    out += new_dtb
    out += b"\x00" * (align(len(out), page) - len(out))
    if info["version"] >= 4:
        offset = 0
        table = bytearray()
        for frag, blob in fragments:
            entry = bytearray(frag["raw_entry"])
            struct.pack_into("<III", entry, 0, len(blob), offset, frag["type"])
            table += entry
            offset += len(blob)
        struct.pack_into("<I", out, 2112, len(table))
        out += table
        out += b"\x00" * (align(len(out), page) - len(out))
        if info["bootconfig"]:
            out += info["bootconfig"]
            out += b"\x00" * (align(len(out), page) - len(out))
    return bytes(out), stats


# ---------------------------------------------------------------- dtbo.img
def wrap_dtbo(stock, overlay, report, warnings):
    if len(stock) < 64:
        raise ValueError("dtbo stock terlalu kecil")
    magic, total, header_size, entry_size, count, entries_off, page, _res = \
        struct.unpack_from(">8I", stock, 0)
    if magic != 0xD7B7AB1E:
        raise ValueError("dtbo: magic %08x bukan d7b7ab1e" % magic)
    if count != 1:
        warnings.append("dtbo stock punya %d entri; hanya entri pertama yang "
                        "diganti overlay baru, sisanya dibuang" % count)
    e_size, e_off, e_id, e_rev, e_c0, e_c1, e_c2, e_c3 = \
        struct.unpack_from(">8I", stock, entries_off)
    report.append("dtbo stock: total=%d header=%d entry_size=%d count=%d "
                  "entries_off=%d page=%d | entri: size=%d off=%d id=%d rev=%d "
                  "custom=(%d,%d,%d,%d)"
                  % (total, header_size, entry_size, count, entries_off, page,
                     e_size, e_off, e_id, e_rev, e_c0, e_c1, e_c2, e_c3))
    new_total = e_off + len(overlay)
    out = bytearray()
    out += struct.pack(">8I", magic, new_total, header_size, entry_size, 1,
                       entries_off, page, 0)
    out += b"\x00" * (entries_off - len(out))
    out += struct.pack(">8I", len(overlay), e_off, e_id, e_rev,
                       e_c0, e_c1, e_c2, e_c3)
    out += b"\x00" * (e_off - len(out))
    out += overlay
    return bytes(out)


# ---------------------------------------------------------------- vendor_dlkm
def _debugfs_ls(img, path):
    """Daftar nama entri di direktori ext4 lewat debugfs. [] bila gagal."""
    exe = shutil.which("debugfs")
    if not exe:
        return []
    p = subprocess.run([exe, "-R", "ls -p %s" % path, img],
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    names = []
    for line in p.stdout.decode(errors="replace").splitlines():
        parts = line.split("/")
        if len(parts) >= 6 and parts[5] not in (".", "..", ""):
            names.append(parts[5])
    return names


def _debugfs_dump(img, src, dst):
    exe = shutil.which("debugfs")
    if not exe:
        return False
    p = subprocess.run([exe, "-R", "dump %s %s" % (src, dst), img],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return p.returncode == 0 and os.path.exists(dst)


def build_vendor_dlkm(stock_path, artifact, dlkm_list, report, warnings):
    """Rebuild vendor_dlkm ext4: modul 6.12 yang tersedia (di-strip),
    modules.load difilter, file etc/ stock dipertahankan.
    Kembalikan bytes image seukuran stock, atau None bila tidak bisa."""
    import tempfile
    stock_size = os.path.getsize(stock_path)
    if not shutil.which("mke2fs"):
        warnings.append("mke2fs tidak ditemukan (Termux: pkg install "
                        "e2fsprogs); vendor_dlkm dilewati")
        return None
    stock_kos = [n for n in _debugfs_ls(stock_path, "/lib/modules")
                 if n.endswith(".ko")]
    art_by_norm = {}
    for n in artifact.ko_names():
        art_by_norm.setdefault(norm(n), n)
    included, missing = {}, []
    for n in dlkm_list:
        src = n if artifact.has(n) else art_by_norm.get(norm(n))
        if src:
            included[n] = src
        else:
            missing.append(n)
    # modul stock di luar modules.load (dimuat init vendor) ikut bila ada 6.12-nya
    extra = {}
    for n in stock_kos:
        if n in included or n in dlkm_list:
            continue
        src = n if artifact.has(n) else art_by_norm.get(norm(n))
        if src:
            extra[n] = src
    report.append("vendor_dlkm stock: %d byte, %d .ko di image" % (stock_size, len(stock_kos)))
    report.append("vendor_dlkm modules.load: %d/%d tersedia, %d hilang; "
                  "modul ekstra di luar daftar yang ikut: %d"
                  % (len(included), len(dlkm_list), len(missing), len(extra)))
    for n in missing:
        report.append("  - hilang: %s" % n)

    with tempfile.TemporaryDirectory() as td:
        stage = os.path.join(td, "root")
        moddir = os.path.join(stage, "lib", "modules")
        os.makedirs(moddir)
        os.makedirs(os.path.join(stage, "etc"))
        # pertahankan isi etc/ stock apa adanya
        etc_kept = 0
        for name in _debugfs_ls(stock_path, "/etc"):
            if _debugfs_dump(stock_path, "/etc/" + name,
                             os.path.join(stage, "etc", name)):
                etc_kept += 1
        report.append("vendor_dlkm etc/: %d file stock dipertahankan" % etc_kept)
        before = after = 0
        for n, src in list(included.items()) + list(extra.items()):
            raw = artifact.read(src)
            stripped = strip_ko(raw)
            before += len(raw)
            after += len(stripped)
            with open(os.path.join(moddir, n), "wb") as f:
                f.write(stripped)
        report.append("vendor_dlkm strip modul: %d -> %d byte" % (before, after))
        for root, dirs, files in os.walk(stage):
            os.chmod(root, 0o755)
            for fn in files:
                os.chmod(os.path.join(root, fn), 0o644)
        load_out = [n for n in dlkm_list if n in included]
        with open(os.path.join(moddir, "modules.load"), "w") as f:
            f.write("\n".join(load_out) + "\n")
        # metadata basi tidak dibawa; dep/alias tidak dibuat ulang (tanpa depmod)
        out_img = os.path.join(td, "vendor_dlkm.img")
        blocks = stock_size // 4096
        p = subprocess.run(
            ["mke2fs", "-q", "-t", "ext4", "-b", "4096", "-d", stage,
             "-L", "vendor_dlkm", "-O", "^has_journal,^metadata_csum",
             out_img, str(blocks)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if p.returncode != 0:
            warnings.append("mke2fs vendor_dlkm gagal: %s"
                            % p.stderr.decode(errors="replace").strip()[-300:])
            return None
        data = open(out_img, "rb").read()
    if len(data) < stock_size:
        data = pad_to(data, stock_size)
    report.append("vendor_dlkm.img: rakitan %d byte, stock %d byte -> %s"
                  % (len(data), stock_size,
                     "MUAT" if len(data) <= stock_size else "TIDAK MUAT"))
    return data


# ---------------------------------------------------------------- main
def pad_to(data, size):
    if len(data) < size:
        return data + b"\x00" * (size - len(data))
    return data


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--artifact", required=True, help="zip artifact run #4 atau direktori hasil ekstrak")
    ap.add_argument("--stock-dir", required=True,
                    help="direktori dump stock: boot_a.img, vendor_boot_a.img, dtbo_a.img")
    ap.add_argument("--out-dir", default="out", help="direktori output (default: out)")
    ap.add_argument("--inspect-only", action="store_true",
                    help="hanya periksa dan laporkan, tidak menulis image")
    ap.add_argument("--keep-ksu", action="store_true",
                    help="pertahankan ramdisk KernelSU apa adanya (default: "
                         "strip kernelsu.ko/ksu_config/stock_image.sha1 dan "
                         "kembalikan init dari init.real)")
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--modules-load", default=os.path.join(here, "modules-load-vendor-boot.txt"))
    ap.add_argument("--modules-load-recovery", default=os.path.join(here, "modules-load-recovery.txt"))
    ap.add_argument("--modules-load-vendor-dlkm", default=os.path.join(here, "modules-load-vendor-dlkm.txt"))
    args = ap.parse_args(argv)

    report = []
    warnings = []
    report.append("=== X6882 packaging step-3 ===")
    report.append("PERINGATAN: hasil rakitan ini BELUM untuk di-flash. "
                  "vendor_dlkm dan vbmeta belum ditangani; tanpa keduanya set "
                  "image ini belum koheren untuk boot test.")
    if not shutil.which("lz4"):
        warnings.append("CLI `lz4` tidak ditemukan di PATH. Di Termux: pkg install lz4")

    artifact = Artifact(args.artifact)
    report.append("artifact: %d file, %d modul .ko"
                  % (len(artifact.files), len(artifact.ko_names())))
    for need in ("x6882.dtb", "x6882-overlay.dtbo"):
        if not artifact.has(need):
            raise SystemExit("artifact tidak punya %s -- ini bukan artifact run overlay?" % need)

    boot_path = find_stock(args.stock_dir, ["boot_a.img", "boot.img"])
    vb_path = find_stock(args.stock_dir, ["vendor_boot_a.img", "vendor_boot.img"])
    dtbo_path = find_stock(args.stock_dir, ["dtbo_a.img", "dtbo.img"])
    for label, p in (("boot", boot_path), ("vendor_boot", vb_path), ("dtbo", dtbo_path)):
        if not p:
            raise SystemExit("dump stock %s tidak ditemukan di %s" % (label, args.stock_dir))
    stock_boot = open(boot_path, "rb").read()
    stock_vb = open(vb_path, "rb").read()
    stock_dtbo = open(dtbo_path, "rb").read()
    report.append("stock: %s (%d byte), %s (%d byte), %s (%d byte)"
                  % (os.path.basename(boot_path), len(stock_boot),
                     os.path.basename(vb_path), len(stock_vb),
                     os.path.basename(dtbo_path), len(stock_dtbo)))

    lists = (read_list(args.modules_load), read_list(args.modules_load_recovery),
             read_list(args.modules_load_vendor_dlkm))
    report.append("daftar modul: vendor_boot=%d recovery=%d vendor_dlkm=%d"
                  % tuple(len(x) for x in lists))

    # --- boot
    binfo = parse_boot(stock_boot)
    kname, kkind, new_kernel = choose_kernel(artifact, binfo["kernel"], warnings)
    report.append("boot stock: header v%d page=%d kernel=%d byte (%s) ramdisk=%d byte"
                  % (binfo["version"], binfo["page"], binfo["kernel_size"], kkind,
                     binfo["ramdisk_size"]))
    report.append("kernel baru: %s dari artifact, %d byte" % (kname, len(new_kernel)))
    report.append("cmdline stock dipertahankan: %s" % binfo["cmdline"][:200])
    new_ramdisk, ksu_info = process_boot_ramdisk(
        binfo["ramdisk"], args.keep_ksu, report, warnings)
    new_boot = build_boot(stock_boot, binfo, new_kernel, warnings,
                          new_ramdisk=new_ramdisk)

    # --- vendor_boot
    vinfo = parse_vendor_boot(stock_vb)
    report.append("vendor_boot stock: header v%d page=%d ramdisk=%d byte dtb=%d byte, %d fragment"
                  % (vinfo["version"], vinfo["page"], vinfo["ramdisk_size"],
                     vinfo["dtb_size"], len(vinfo["fragments"])))
    new_dtb = artifact.read("x6882.dtb")
    report.append("dtb baru: x6882.dtb %d byte (stock %d byte)"
                  % (len(new_dtb), vinfo["dtb_size"]))
    new_vb, _stats = build_vendor_boot(stock_vb, vinfo, new_dtb, artifact,
                                       lists, report, warnings)

    # --- dtbo
    overlay = artifact.read("x6882-overlay.dtbo")
    new_dtbo = wrap_dtbo(stock_dtbo, overlay, report, warnings)
    report.append("overlay baru: x6882-overlay.dtbo %d byte" % len(overlay))

    outputs = [("boot.img", new_boot, stock_boot),
               ("vendor_boot.img", new_vb, stock_vb),
               ("dtbo.img", new_dtbo, stock_dtbo)]

    # --- vendor_dlkm (bila cetakan ext4 ada di stock-dir)
    dlkm_path = find_stock(args.stock_dir,
                           ["vendor_dlkm.img", "vendor_dlkm_a.img"])
    dlkm_done = False
    if dlkm_path:
        new_dlkm = build_vendor_dlkm(dlkm_path, artifact, lists[2],
                                     report, warnings)
        if new_dlkm:
            outputs.append(("vendor_dlkm.img", new_dlkm,
                            open(dlkm_path, "rb").read()))
            dlkm_done = True
    else:
        warnings.append("vendor_dlkm.img tidak ada di stock-dir; "
                        "vendor_dlkm dilewati")
    ok = True
    for name, data, stock in outputs:
        fits = len(data) <= len(stock)
        ok = ok and fits
        report.append("%s: rakitan %d byte, stock %d byte -> %s"
                      % (name, len(data), len(stock),
                         "MUAT" if fits else "TIDAK MUAT (melebihi ukuran dump stock)"))

    # --- verifikasi dengan parse ulang
    rb = parse_boot(pad_to(new_boot, len(stock_boot)))
    assert rb["kernel"] == new_kernel and rb["ramdisk"] == new_ramdisk
    rv = parse_vendor_boot(pad_to(new_vb, len(stock_vb)))
    assert rv["dtb"] == new_dtb
    rec = [f for f in rv["fragments"] if f["type"] == 2]
    if rec:
        _k, cpio = decompress_ramdisk(rec[0]["data"], warnings)
        names = [e.name for e in cpio_parse(cpio)]
        load_names = [n for n in names if n.startswith("lib/modules/") and n.endswith(".ko")]
        report.append("verifikasi vendor_boot: dtb cocok, recovery ramdisk "
                      "terdekompresi ulang, %d modul .ko di dalamnya" % len(load_names))
    magic, total = struct.unpack_from(">II", new_dtbo, 0)
    assert magic == 0xD7B7AB1E and total == len(new_dtbo)
    report.append("verifikasi boot/dtbo: parse ulang OK, kernel & ramdisk boot sesuai rencana (KernelSU terdeteksi=%s, di-strip=%s)" % (ksu_info["detected"], ksu_info["stripped"]))
    report.append("BELUM ditangani: vbmeta/AVB%s. Wajib beres sebelum boot test."
                  % ("" if dlkm_done else " dan vendor_dlkm"))
    for w in warnings:
        report.append("WARNING: " + w)
    report.append("HASIL: %s" % ("semua image muat di ukuran stock" if ok
                                 else "ADA IMAGE YANG TIDAK MUAT, jangan lanjut"))

    text = "\n".join(report) + "\n"
    print(text)
    if not args.inspect_only:
        os.makedirs(args.out_dir, exist_ok=True)
        for name, data, stock in outputs:
            with open(os.path.join(args.out_dir, name), "wb") as f:
                f.write(pad_to(data, len(stock)))
        with open(os.path.join(args.out_dir, "report.txt"), "w") as f:
            f.write(text)
        print("image ditulis ke %s (dipad ke ukuran stock). JANGAN di-flash dulu."
              % args.out_dir)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
