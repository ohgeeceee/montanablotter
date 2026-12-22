#!/usr/bin/env bash
# enable-swap.sh — create and enable a swapfile (requires root).
#
# Usage (as root):
#   sudo /path/to/enable-swap.sh
#
# Idempotent: skips if /swapfile is already active. Creates a 2 GiB file by
# default (SWAP_SIZE_GIB to override), falls back from fallocate to dd if the
# kernel rejects the fallocate layout, adds an /etc/fstab entry if missing.
set -euo pipefail

SIZE_GIB=${SWAP_SIZE_GIB:-2}
SWAPFILE=${SWAPFILE:-/swapfile}

if [ "$(id -u)" -ne 0 ]; then
  echo "enable-swap: must run as root (try: sudo $0)" >&2
  exit 1
fi

if swapon --show=NAME --noheadings 2>/dev/null | grep -qx "$SWAPFILE"; then
  echo "enable-swap: $SWAPFILE already active"
  swapon --show
  exit 0
fi

if [ ! -f "$SWAPFILE" ] || [ ! -s "$SWAPFILE" ]; then
  fallocate -l "${SIZE_GIB}G" "$SWAPFILE" 2>/dev/null || true
fi

if [ -f "$SWAPFILE" ] && [ -s "$SWAPFILE" ]; then
  chmod 600 "$SWAPFILE"
  if mkswap "$SWAPFILE" >/dev/null 2>&1 && swapon "$SWAPFILE" 2>/dev/null; then
    echo "enable-swap: activated $SWAPFILE (${SIZE_GIB} GiB)"
  else
    swapoff "$SWAPFILE" 2>/dev/null || true
    echo "enable-swap: fallocate layout rejected; rewriting with dd" >&2
    dd if=/dev/zero of="$SWAPFILE" bs=1M count=$((SIZE_GIB * 1024)) status=none
    chmod 600 "$SWAPFILE"
    mkswap "$SWAPFILE" >/dev/null
    swapon "$SWAPFILE"
    echo "enable-swap: activated $SWAPFILE (${SIZE_GIB} GiB, dd layout)"
  fi
else
  echo "enable-swap: fallocate failed; rewriting with dd" >&2
  dd if=/dev/zero of="$SWAPFILE" bs=1M count=$((SIZE_GIB * 1024)) status=none
  chmod 600 "$SWAPFILE"
  mkswap "$SWAPFILE" >/dev/null
  swapon "$SWAPFILE"
  echo "enable-swap: activated $SWAPFILE (${SIZE_GIB} GiB, dd layout)"
fi

if ! grep -qE "^[^#].*[[:space:]]${SWAPFILE//\//\\/}[[:space:]]+swap[[:space:]]" /etc/fstab; then
  echo "$SWAPFILE none swap sw 0 0" >>/etc/fstab
  echo "enable-swap: added $SWAPFILE to /etc/fstab"
fi

swapon --show
free -h