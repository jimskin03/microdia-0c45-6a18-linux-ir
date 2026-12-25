# Troubleshooting

| Problem | Check / action |
|---|---|
| Still 0 bytes, `-71` in `dmesg` | `cat /sys/module/uvcvideo/parameters/quirks` must show `0x8000` (or include that bit). Reload: `sudo modprobe -r uvcvideo && sudo modprobe uvcvideo` |
| Quirk not applied after reboot | `uvcvideo` loaded from initramfs: `sudo update-initramfs -u`. Check `/etc/modprobe.d/uvcvideo-0c45-6a18.conf` |
| Autosuspend still on | `cat /sys/bus/usb/devices/*/power/control` for the 0c45:6a18 device should be `on` (udev rule) |
| Frames are all black | IR emitter not enabled. Run `v4l2_ir_capture.py --ir-mode 2 --metadata 1`; unlit frames in mode 2 are expected to be dark |
| Frames very dark | Use `convert f.pgm -auto-level out.png`; compare even and odd frames |
| Other quirks | `scripts/test_uvc_quirks.sh` sweeps 0x8000, 0xa000, 0x8102, 0xa182 and keeps logs |
| `usbfs_ir_stream.py` errors | Diagnostic only. Needs `sudo`, stop other camera users, run with `--help` |
| Howdy: `image too dark` after every boot, but streaming works | IR emitter is off (XU4 CS6 byte 2 must be `02`). `sudo scripts/install_fix.sh` installs `microdia-ir-emitter`, a udev rule and systemd units (boot + resume). Check `journalctl -b -u 'microdia-ir-emitter@*'`. Note: the udev rule must match via `ENV{ID_USB_*}`; combining `ATTRS{idVendor}` with `KERNELS=="*:1.2"` never matches because they sit on different parent devices |
| 0 bytes / `select() timeout` after `s2idle` suspend (no `-71` errors, RGB works) | `uvcvideo quirks=0x8000` and `power/control=on` only prevent runtime autosuspend, not system `s2idle`. On the Dell Latitude 7420 (`ACPI: PM: (supports S0 S4 S5)`, `[s2idle]` only), `s2idle` can wedge the camera's IR ISP while keeping standby power. USB resets (`USBDEVFS_RESET`, `authorized=0/1`, `usb3-port6/disable`) and warm reboots do not cut rail power — perform a full cold power-off (`sudo poweroff`, wait 15–20 s) to recover |
| Privacy shutter | Make sure it is open (`privacy=0`) |

Report results with `lsusb -v -d 0c45:6a18`, `dmesg | grep -i uvc` and kernel version in the repo issues.
