#!/usr/bin/env bash
# Reproduce the Microdia 0c45:6a18 IR streaming failure on Linux.
#
# Tries to capture a few frames from the IR node and reports how many bytes
# were received, plus any "isochronous frame lost" messages from the kernel log.
#
# Usage:
#   ./scripts/repro_ir_capture.sh [/dev/videoN] [frame_count]
#
# Expected on a working IR camera: 230,400 bytes per 640x360 GREY frame
# (about 1.1 MB for 5 frames). Observed on 0c45:6a18: 0 bytes and -71 errors.

set -u

IR_DEV="${1:-/dev/video2}"
COUNT="${2:-5}"
OUT="$(mktemp /tmp/ir-repro.XXXXXX.raw)"
trap 'rm -f "$OUT"' EXIT

need() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "Missing tool: $1 (install v4l-utils / usbutils)"
    exit 1
  }
}
need v4l2-ctl
need lsusb

echo "== USB device =="
lsusb -d 0c45:6a18 || echo "0c45:6a18 not found on the USB bus"

echo
echo "== Kernel =="
uname -r

echo
echo "== V4L2 devices =="
v4l2-ctl --list-devices || true

if [ ! -e "$IR_DEV" ]; then
  echo "IR device $IR_DEV does not exist."
  exit 1
fi

echo
echo "== $IR_DEV formats =="
v4l2-ctl -d "$IR_DEV" --list-formats-ext || true

echo
echo "== Privacy control on $IR_DEV =="
v4l2-ctl -d "$IR_DEV" --get-ctrl=privacy 2>/dev/null || echo "(no privacy control)"

START="$(date '+%Y-%m-%d %H:%M:%S')"
echo
echo "== Capturing $COUNT frames from $IR_DEV =="
timeout 10 v4l2-ctl -d "$IR_DEV" --stream-mmap=4 --stream-count="$COUNT" --stream-to="$OUT"
RC=$?
BYTES="$(stat -c %s "$OUT" 2>/dev/null || echo 0)"
echo "v4l2-ctl exit code: $RC"
echo "Bytes received: $BYTES"

echo
echo "== Kernel log since start =="
if ! journalctl -k --since "$START" --no-pager 2>/dev/null | grep -iE 'uvcvideo|isochronous'; then
  if ! dmesg 2>/dev/null | grep -iE 'uvcvideo|isochronous' | tail -n 20; then
    echo "(kernel log not readable without sudo; try: sudo dmesg | grep -i 'isochronous frame lost')"
  fi
fi

echo
if [ "$BYTES" -eq 0 ]; then
  echo "RESULT: 0 bytes from $IR_DEV - matches the known IR streaming failure."
else
  echo "RESULT: $BYTES bytes received from $IR_DEV. If this is real IR image data, please report it!"
fi
