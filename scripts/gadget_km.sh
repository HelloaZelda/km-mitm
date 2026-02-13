#!/usr/bin/env bash
set -euo pipefail

G=/sys/kernel/config/usb_gadget/km_mitm
CFG="$G/configs/c.1"
STR="$G/strings/0x409"
CFGSTR="$CFG/strings/0x409"
KBD="$G/functions/hid.keyboard"
MOUSE="$G/functions/hid.mouse"

ENV_FILE="/etc/km-mitm-usb-gadget.env"
ENV_FILE_FALLBACK="/var/lib/km-mitm/km-mitm-usb-gadget.env"

ensure_configfs() {
  if ! mountpoint -q /sys/kernel/config; then
    mount -t configfs none /sys/kernel/config
  fi
}

load_usb_id_env() {
  # Optional overrides for non-impersonating deployments. Keep defaults safe/obvious.
  #
  # Format (shell):
  #   USB_ID_VENDOR=0x1d6b
  #   USB_ID_PRODUCT=0x0104
  #   USB_MANUFACTURER="OrangePi"
  #   USB_PRODUCT="KM MITM HID Bridge"
  #   USB_SERIAL="..."
  if [[ -r "$ENV_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$ENV_FILE"
  elif [[ -r "$ENV_FILE_FALLBACK" ]]; then
    # shellcheck disable=SC1090
    source "$ENV_FILE_FALLBACK"
  fi
}

pick_stable_serial() {
  # Prefer stable board identity. Fall back to persisted random.
  local s=""
  if [[ -r /etc/machine-id ]]; then
    s="$(tr -d '\n' </etc/machine-id | head -c 16 || true)"
  fi
  if [[ -z "$s" && -r /proc/device-tree/serial-number ]]; then
    s="$(tr -d '\n\0' </proc/device-tree/serial-number | head -c 16 || true)"
  fi
  if [[ -z "$s" && -r /sys/firmware/devicetree/base/serial-number ]]; then
    s="$(tr -d '\n\0' </sys/firmware/devicetree/base/serial-number | head -c 16 || true)"
  fi
  if [[ -z "$s" ]]; then
    local cache="/var/lib/km-mitm/usb-serial"
    mkdir -p /var/lib/km-mitm
    if [[ -r "$cache" ]]; then
      s="$(tr -d '\n' <"$cache" | head -c 16 || true)"
    fi
    if [[ -z "$s" ]]; then
      s="$(hexdump -n 8 -e '8/1 \"%02x\"' /dev/urandom 2>/dev/null || true)"
      echo "$s" >"$cache"
    fi
  fi
  echo "$s"
}

ensure_hid_function_support() {
  local cfg=""
  if [[ -r /proc/config.gz ]]; then
    cfg="$(zcat /proc/config.gz 2>/dev/null || true)"
    if ! grep -Eq '^CONFIG_USB_CONFIGFS_F_HID=(y|m)$' <<<"$cfg"; then
      echo "ERROR: kernel lacks CONFIG_USB_CONFIGFS_F_HID; cannot create HID gadget function." >&2
      exit 2
    fi
  elif [[ -r /boot/config-$(uname -r) ]]; then
    if ! grep -Eq '^CONFIG_USB_CONFIGFS_F_HID=(y|m)$' "/boot/config-$(uname -r)"; then
      echo "ERROR: kernel lacks CONFIG_USB_CONFIGFS_F_HID; cannot create HID gadget function." >&2
      exit 2
    fi
  fi
}

pick_udc() {
  local udc
  udc="$(ls /sys/class/udc 2>/dev/null | head -n1 || true)"
  if [[ -z "$udc" ]]; then
    echo "ERROR: no UDC found under /sys/class/udc" >&2
    exit 1
  fi
  echo "$udc"
}

try_force_peripheral_mode() {
  # Board-specific fallback for some RK3588 builds where OTG defaults to host.
  local dbg="/sys/kernel/debug/usb/fc000000.usb/mode"
  if [[ -w "$dbg" ]]; then
    echo "device" > "$dbg" || true
    sleep 1
  fi
}

write_report_desc_keyboard() {
  # Boot keyboard report descriptor, report length 8.
  printf '\x05\x01\x09\x06\xA1\x01\x05\x07\x19\xE0\x29\xE7\x15\x00\x25\x01\x75\x01\x95\x08\x81\x02\x95\x01\x75\x08\x81\x01\x95\x05\x75\x01\x05\x08\x19\x01\x29\x05\x91\x02\x95\x01\x75\x03\x91\x01\x95\x06\x75\x08\x15\x00\x25\x65\x05\x07\x19\x00\x29\x65\x81\x00\xC0' > "$KBD/report_desc"
}

write_report_desc_mouse() {
  # Boot mouse report descriptor, report length 4.
  printf '\x05\x01\x09\x02\xA1\x01\x09\x01\xA1\x00\x05\x09\x19\x01\x29\x03\x15\x00\x25\x01\x95\x03\x75\x01\x81\x02\x95\x01\x75\x05\x81\x01\x05\x01\x09\x30\x09\x31\x09\x38\x15\x81\x25\x7F\x75\x08\x95\x03\x81\x06\xC0\xC0' > "$MOUSE/report_desc"
}

unbind_if_bound() {
  if [[ -e "$G/UDC" ]] && [[ -n "$(cat "$G/UDC" 2>/dev/null || true)" ]]; then
    echo "" > "$G/UDC"
  fi
}

unbind_other_gadgets_on_udc() {
  local target_udc="$1"
  local gg udc_file inuse
  for gg in /sys/kernel/config/usb_gadget/*; do
    [[ -d "$gg" ]] || continue
    [[ "$gg" == "$G" ]] && continue
    udc_file="$gg/UDC"
    [[ -e "$udc_file" ]] || continue
    inuse="$(cat "$udc_file" 2>/dev/null || true)"
    if [[ "$inuse" == "$target_udc" ]]; then
      echo "Unbinding competing gadget: $gg from UDC $target_udc"
      echo "" > "$udc_file" || true
    fi
  done
}

link_function() {
  local src="$1"
  local dst="$2"
  if [[ -L "$dst" || -e "$dst" ]]; then
    rm -f "$dst"
  fi
  ln -s "$src" "$dst"
}

clear_own_function_layout() {
  # Clear old symlinks/config links first.
  rm -f "$CFG/hid.keyboard" "$CFG/hid.mouse" 2>/dev/null || true
  # Remove old functions if present.
  rmdir "$KBD" 2>/dev/null || true
  rmdir "$MOUSE" 2>/dev/null || true
}

main() {
  ensure_configfs
  ensure_hid_function_support
  modprobe libcomposite
  try_force_peripheral_mode
  load_usb_id_env

  mkdir -p "$G"
  mkdir -p "$G/functions"
  mkdir -p "$G/configs"
  mkdir -p "$G/strings"

  # Unbind before changing function layout to keep idempotent.
  unbind_if_bound
  clear_own_function_layout

  # Default to Linux Foundation gadget IDs. Do not impersonate third-party devices.
  echo "${USB_ID_VENDOR:-0x1d6b}" > "$G/idVendor"
  echo "${USB_ID_PRODUCT:-0x0104}" > "$G/idProduct"
  echo 0x0200 > "$G/bcdUSB"
  echo 0x0100 > "$G/bcdDevice"

  mkdir -p "$STR"
  echo "${USB_SERIAL:-$(pick_stable_serial)}" > "$STR/serialnumber"
  echo "${USB_MANUFACTURER:-OrangePi}" > "$STR/manufacturer"
  echo "${USB_PRODUCT:-KM MITM HID Bridge}" > "$STR/product"

  mkdir -p "$CFG"
  mkdir -p "$CFGSTR"
  echo "Config 1: HID keyboard+mouse" > "$CFGSTR/configuration"
  echo 120 > "$CFG/MaxPower"

  mkdir -p "$KBD"
  echo 1 > "$KBD/protocol"      # Keyboard
  echo 1 > "$KBD/subclass"      # Boot Interface
  echo 8 > "$KBD/report_length"
  [[ -w "$KBD/interval" ]] && echo 1 > "$KBD/interval" || true
  write_report_desc_keyboard

  mkdir -p "$MOUSE"
  echo 2 > "$MOUSE/protocol"    # Mouse
  echo 1 > "$MOUSE/subclass"    # Boot Interface
  echo 4 > "$MOUSE/report_length"
  [[ -w "$MOUSE/interval" ]] && echo 1 > "$MOUSE/interval" || true
  write_report_desc_mouse

  link_function "$KBD" "$CFG/hid.keyboard"
  link_function "$MOUSE" "$CFG/hid.mouse"

  local udc
  udc="$(pick_udc)"
  unbind_other_gadgets_on_udc "$udc"
  echo "$udc" > "$G/UDC"

  echo "Gadget ready: $G"
  echo "Bound UDC: $udc"
  ls -l /dev/hidg* 2>/dev/null || true
}

main "$@"
