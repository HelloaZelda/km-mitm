#!/usr/bin/env bash
set -euo pipefail

G=/sys/kernel/config/usb_gadget/km_mitm
CFG="$G/configs/c.1"

if [[ ! -d "$G" ]]; then
  echo "No gadget to clean: $G"
  exit 0
fi

if [[ -e "$G/UDC" ]] && [[ -n "$(cat "$G/UDC" 2>/dev/null || true)" ]]; then
  echo "" > "$G/UDC"
fi

rm -f "$CFG/hid.keyboard" || true
rm -f "$CFG/hid.mouse" || true

rmdir "$G/functions/hid.keyboard" 2>/dev/null || true
rmdir "$G/functions/hid.mouse" 2>/dev/null || true

rmdir "$CFG/strings/0x409" 2>/dev/null || true
rmdir "$CFG" 2>/dev/null || true
rmdir "$G/strings/0x409" 2>/dev/null || true
rmdir "$G" 2>/dev/null || true

echo "Gadget cleaned: $G"
