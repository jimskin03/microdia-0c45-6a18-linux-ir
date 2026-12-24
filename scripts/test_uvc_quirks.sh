#!/usr/bin/env bash
# Sweep previously untested uvcvideo autosuspend/probe quirk masks against 0c45:6a18.
#
# Must be run as root (sudo ./scripts/test_uvc_quirks.sh). Saves and restores
# usbcore autosuspend and the camera's sysfs power/control on exit.

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
V4L2_CAPTURE="$SCRIPT_DIR/v4l2_ir_capture.py"
VID="0c45"
PID="6a18"

if [ "${EUID:-$(id -u)}" -ne 0 ]; then
  echo "Please run as root: sudo $0"
  exit 1
fi

command -v python3 >/dev/null 2>&1 || { echo "Missing python3"; exit 1; }
command -v modprobe >/dev/null 2>&1 || { echo "Missing modprobe"; exit 1; }
[ -f "$V4L2_CAPTURE" ] || { echo "Missing $V4L2_CAPTURE"; exit 1; }

find_sysfs_dev() {
  local d vid pid
  for d in /sys/bus/usb/devices/*; do
    [ -f "$d/idVendor" ] && [ -f "$d/idProduct" ] || continue
    vid="$(tr '[:upper:]' '[:lower:]' < "$d/idVendor" 2>/dev/null || true)"
    pid="$(tr '[:upper:]' '[:lower:]' < "$d/idProduct" 2>/dev/null || true)"
    if [ "$vid" = "$VID" ] && [ "$pid" = "$PID" ]; then
      echo "$d"
      return 0
    fi
  done
  return 1
}

USB_DIR="$(find_sysfs_dev)" || {
  echo "USB device ${VID}:${PID} not found in /sys/bus/usb/devices"
  exit 1
}
POWER_CTRL="$USB_DIR/power/control"
AUTOSUSPEND_PARAM="/sys/module/usbcore/parameters/autosuspend"

ORIG_POWER_CTRL=""
ORIG_AUTOSUSPEND=""
[ -r "$POWER_CTRL" ] && ORIG_POWER_CTRL="$(cat "$POWER_CTRL" 2>/dev/null || true)"
[ -r "$AUTOSUSPEND_PARAM" ] && ORIG_AUTOSUSPEND="$(cat "$AUTOSUSPEND_PARAM" 2>/dev/null || true)"

OUT_ROOT="$(mktemp -d /tmp/uvc-quirk-sweep.XXXXXX)"
cleanup() {
  if [ -n "$ORIG_POWER_CTRL" ] && [ -w "$POWER_CTRL" ]; then
    echo "$ORIG_POWER_CTRL" > "$POWER_CTRL" 2>/dev/null || true
  fi
  if [ -n "$ORIG_AUTOSUSPEND" ] && [ -w "$AUTOSUSPEND_PARAM" ]; then
    echo "$ORIG_AUTOSUSPEND" > "$AUTOSUSPEND_PARAM" 2>/dev/null || true
  fi
  if ! lsmod | grep -q '^uvcvideo '; then
    modprobe uvcvideo 2>/dev/null || true
  fi
}
trap cleanup EXIT

reset_usb_device() {
  local sys_dir="$1"
  local bus dev usbfs_path
  bus="$(cat "$sys_dir/busnum")"
  dev="$(cat "$sys_dir/devnum")"
  usbfs_path="$(printf '/dev/bus/usb/%03d/%03d' "$bus" "$dev")"
  python3 - "$usbfs_path" << 'PY'
import fcntl, os, sys
USBDEVFS_RESET = 0x00005514
fd = os.open(sys.argv[1], os.O_WRONLY)
try:
    fcntl.ioctl(fd, USBDEVFS_RESET, 0)
finally:
    os.close(fd)
PY
}

wait_for_ir_node() {
  local i
  for i in $(seq 1 30); do
    if python3 - "$VID" "$PID" << 'PY'
import glob, os, sys
target = (sys.argv[1], sys.argv[2])
for node in sorted(glob.glob("/dev/video*")):
    p = os.path.realpath(f"/sys/class/video4linux/{os.path.basename(node)}/device")
    for _ in range(5):
        if os.path.exists(os.path.join(p, "idVendor")):
            v = open(os.path.join(p, "idVendor")).read().strip().lower()
            pr = open(os.path.join(p, "idProduct")).read().strip().lower()
            if (v, pr) == target:
                sys.exit(0)
            break
        p = os.path.dirname(p)
sys.exit(1)
PY
    then
      sleep 0.5
      return 0
    fi
    sleep 0.2
  done
  return 1
}

echo "Found ${VID}:${PID} at $USB_DIR"
echo "Disabling usbcore autosuspend temporarily (was: ${ORIG_AUTOSUSPEND:-unknown})"
[ -w "$AUTOSUSPEND_PARAM" ] && echo -1 > "$AUTOSUSPEND_PARAM" || true
[ -w "$POWER_CTRL" ] && echo on > "$POWER_CTRL" || true

QUIRKS=(
  "0x8000:DISABLE_AUTOSUSPEND"
  "0xa000:DISABLE_AUTOSUSPEND|WAKE_AUTOSUSPEND"
  "0x8102:DISABLE_AUTOSUSPEND|PROBE_DEF|PROBE_MINMAX"
  "0xa182:DISABLE_AUTOSUSPEND|WAKE_AUTOSUSPEND|PROBE_DEF|PROBE_MINMAX|FIX_BANDWIDTH"
)

SUMMARY_LINES=()
WINNING_QUIRK=""
WINNING_LABEL=""

for entry in "${QUIRKS[@]}"; do
  QHEX="${entry%%:*}"
  QLABEL="${entry#*:}"
  echo
  echo "=== Testing uvcvideo quirks=$QHEX ($QLABEL) ==="

  if lsmod | grep -q '^uvcvideo '; then
    if ! modprobe -r uvcvideo; then
      echo "ERROR: Could not unload uvcvideo (close any camera apps / PipeWire / Howdy)."
      exit 1
    fi
  fi

  # trace=0x1400 enables UVC_DBG_VIDEO (0x400) | UVC_DBG_FRAME (0x1000)
  modprobe uvcvideo "quirks=$QHEX" trace=0x1400

  USB_DIR="$(find_sysfs_dev)" || { echo "Device disappeared"; exit 1; }
  POWER_CTRL="$USB_DIR/power/control"
  [ -w "$POWER_CTRL" ] && echo on > "$POWER_CTRL" || true

  echo "Issuing USBDEVFS_RESET so device initializes with autosuspend disabled..."
  reset_usb_device "$USB_DIR" || echo "Warning: USBDEVFS_RESET returned non-zero"
  sleep 0.5
  USB_DIR="$(find_sysfs_dev)" || { echo "Device disappeared after reset"; exit 1; }
  POWER_CTRL="$USB_DIR/power/control"
  [ -w "$POWER_CTRL" ] && echo on > "$POWER_CTRL" || true

  if ! wait_for_ir_node; then
    echo "ERROR: /dev/video* node for ${VID}:${PID} did not reappear"
    SUMMARY_LINES+=("$(printf '%-8s %-55s %6s %10s %8s' "$QHEX" "$QLABEL" "0" "0" "no-node")")
    continue
  fi

  START="$(date '+%Y-%m-%d %H:%M:%S')"
  ATTEMPT_DIR="$OUT_ROOT/$QHEX"
  mkdir -p "$ATTEMPT_DIR"
  LOG_FILE="$ATTEMPT_DIR/capture.log"

  python3 "$V4L2_CAPTURE" --count 10 --ir-mode 2 --metadata 1 --s-fmt-after-xu --timeout 4 --out-dir "$ATTEMPT_DIR" >"$LOG_FILE" 2>&1
  RC=$?
  cat "$LOG_FILE"

  FRAMES="$(sed -n 's/.*Summary: frames=\([0-9]*\).*/\1/p' "$LOG_FILE" | tail -n 1)"
  BYTES="$(sed -n 's/.*total_bytes=\([0-9]*\).*/\1/p' "$LOG_FILE" | tail -n 1)"
  FRAMES="${FRAMES:-0}"
  BYTES="${BYTES:-0}"

  EPROTO_CNT="$(journalctl -k --since "$START" --no-pager 2>/dev/null | grep -c 'isochronous frame lost (-71)' || true)"
  if [ "$EPROTO_CNT" = "0" ] && ! journalctl -k --since "$START" --no-pager >/dev/null 2>&1; then
    EPROTO_CNT="$(dmesg 2>/dev/null | tail -n 200 | grep -c 'isochronous frame lost (-71)' || true)"
  fi

  SUMMARY_LINES+=("$(printf '%-8s %-55s %6s %10s %8s' "$QHEX" "$QLABEL" "$FRAMES" "$BYTES" "$EPROTO_CNT")")

  if [ "$RC" -eq 0 ] && [ "$FRAMES" -gt 0 ] && [ "$BYTES" -gt 0 ]; then
    WINNING_QUIRK="$QHEX"
    WINNING_LABEL="$QLABEL"
    echo "SUCCESS with quirks=$QHEX ($QLABEL)!"
    break
  fi
done

echo
echo "=== UVC QUIRK SWEEP SUMMARY ==="
printf '%-8s %-55s %6s %10s %8s\n' "Quirks" "Flags" "Frames" "Bytes" "-71 errs"
for line in "${SUMMARY_LINES[@]}"; do
  echo "$line"
done
echo "Logs & any captured PGM frames saved in: $OUT_ROOT"

if [ -n "$WINNING_QUIRK" ]; then
  echo
  echo "=== Make this permanent ==="
  echo "1. /etc/modprobe.d/uvcvideo-0c45-6a18.conf:"
  echo "   options uvcvideo quirks=$WINNING_QUIRK"
  echo
  echo "2. /etc/udev/rules.d/99-microdia-0c45-6a18-pm.rules:"
  echo "   ACTION==\"add\", SUBSYSTEM==\"usb\", ATTR{idVendor}==\"0c45\", ATTR{idProduct}==\"6a18\", TEST==\"power/control\", ATTR{power/control}=\"on\""
  echo
  echo "Then reload udev rules:"
  echo "   sudo udevadm control --reload-rules && sudo udevadm trigger --subsystem-match=usb"
  exit 0
fi

exit 1
