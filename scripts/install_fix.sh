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

# IR emitter (needed for Howdy: otherwise "image too dark" after every boot)
install -m755 "$d/scripts/microdia-ir-emitter" /usr/local/sbin/microdia-ir-emitter
install -m644 "$d/config/99-microdia-0c45-6a18-ir-emitter.rules" /etc/udev/rules.d/
install -m644 "$d/config/microdia-ir-emitter@.service" /etc/systemd/system/
install -m644 "$d/config/microdia-ir-emitter-resume.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable microdia-ir-emitter-resume.service
udevadm control --reload-rules && udevadm trigger --subsystem-match=video4linux --action=add
udevadm settle --timeout=10 || true
sleep 1
echo "resume service: $(systemctl is-enabled microdia-ir-emitter-resume.service 2>&1 || true)"
echo "udev video2 systemd wiring:"
udevadm info -q property -n /dev/video2 2>/dev/null | grep -E '^(TAGS|SYSTEMD_WANTS)=' || true
echo "emitter service log:"
journalctl -b -u 'microdia-ir-emitter@*' --no-pager -n 10 || true
echo "XU4 CS6 now:"
python3 "$d/scripts/probe_xu4.py" /dev/video2 2>/dev/null | grep -A1 'Selector  6' || true
