#!/usr/bin/env bash
# Buat vbmeta.img dengan verifikasi AVB dimatikan (--flags 2).
#
# Kenapa perlu: boot/vendor_boot hasil rakitan sendiri tidak punya footer AVB
# dan tidak mungkin ditandatangani tanpa private key Infinix. Stock vbmeta_a
# memakai chain partition untuk boot (key sha1 9d808b09…), flag 0. Jadi
# verifikasi harus dimatikan di level vbmeta supaya image rakitan diterima.
#
# Kebutuhan: python3, openssl, avbtool.py
#   curl -sS 'https://android.googlesource.com/platform/external/avb/+/refs/heads/main/avbtool.py?format=TEXT' \
#     | base64 -d > avbtool.py
#
# Pakai:
#   ./make_vbmeta.sh signing_keys-16/platform.pk8 vbmeta_disabled.img
#
# signing_keys-16 = key AOSP (platform.pk8 + platform.x509.pem). Key ini cuma
# dipakai menandatangani vbmeta kita sendiri; tidak ada hubungannya dengan key
# Infinix dan bukan rahasia.
set -euo pipefail

KEY_DER=${1:?platform.pk8}
OUT=${2:-vbmeta_disabled.img}
ROLLBACK=${3:-3}
AVBTOOL=${AVBTOOL:-avbtool.py}
HERE=$(cd "$(dirname "$0")" && pwd)

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

if [ ! -f "$AVBTOOL" ]; then
  curl -sS 'https://android.googlesource.com/platform/external/avb/+/refs/heads/main/avbtool.py?format=TEXT' \
    | base64 -d > "$TMP/avbtool.py"
  AVBTOOL="$TMP/avbtool.py"
fi

openssl pkcs8 -inform DER -in "$KEY_DER" -out "$TMP/key.pem" -nocrypt
python3 "$AVBTOOL" make_vbmeta_image \
  --flags 2 \
  --rollback_index "$ROLLBACK" \
  --padding_size 4096 \
  --key "$TMP/key.pem" \
  --algorithm SHA256_RSA2048 \
  --output "$OUT"

python3 "$AVBTOOL" info_image --image "$OUT" | sed -n '1,14p'
echo "OK: $OUT"
