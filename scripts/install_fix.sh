#!/usr/bin/env bash
# Install the persistent autosuspend fix for Microdia 0c45:6a18 (run with sudo).
set -euo pipefail
d="$(cd "$(dirname "$0")/.." && pwd)"
install -m644 "$d/config/uvcvideo-0c45-6a18.conf" /etc/modprobe.d/uvcvideo-0c45-6a18.conf
install -m644 "$d/config/99-microdia-0c45-6a18-pm.rules" /etc/udev/rules.d/99-microdia-0c45-6a18-pm.rules
udevadm control --reload-rules && udevadm trigger --subsystem-match=usb
command -v update-initramfs >/dev/null && update-initramfs -u || true
modprobe -r uvcvideo 2>/dev/null && modprobe uvcvideo || echo "Reboot to apply."
echo "quirks now: $(cat /sys/module/uvcvideo/parameters/quirks 2>/dev/null)"
