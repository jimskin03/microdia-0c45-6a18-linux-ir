# Solution: IR camera of Microdia 0c45:6a18 on Linux

## Summary
| Item | Value |
|---|---|
| Device | Microdia `0c45:6a18` Integrated_Webcam_FHD, Dell Latitude 7420 |
| OS / kernels | Ubuntu 26.04, 7.0.x to 7.3.10 |
| Symptom | `/dev/video2` (IR, EP 0x82 isoc, 640x360 GREY) returns 0 bytes, `uvcvideo: USB isochronous frame lost (-71)` |
| Root cause | USB autosuspend of the camera interrupts the isochronous stream |
| Fix | `options uvcvideo quirks=0x8000` (`UVC_QUIRK_DISABLE_AUTOSUSPEND`) + udev `power/control=on` |
| Verified | 10/10 frames, 2,304,000 bytes, 0 errors, luma mean 9.34 (user-run `scripts/test_uvc_quirks.sh`) |

## Install
```
sudo scripts/install_fix.sh
cat /sys/module/uvcvideo/parameters/quirks     # 0x8000
```
This installs `config/uvcvideo-0c45-6a18.conf` to `/etc/modprobe.d/` and `config/99-microdia-0c45-6a18-pm.rules` to `/etc/udev/rules.d/`, reloads udev, rebuilds the initramfs and reloads `uvcvideo`.

Manual one-off test (no install): `sudo modprobe -r uvcvideo && sudo modprobe uvcvideo quirks=0x8000`.

## Capture / verify
```
python3 scripts/v4l2_ir_capture.py --count 10 --ir-mode 2 --metadata 1 --out-dir /tmp/ir_v4l2
convert /tmp/ir_v4l2/frame_0000.pgm -auto-level ir.png
```
Frames are dark (mean luma ~9) because mode 2 alternates lit and unlit frames; auto-level for viewing.

## Uninstall
```
sudo rm /etc/modprobe.d/uvcvideo-0c45-6a18.conf /etc/udev/rules.d/99-microdia-0c45-6a18-pm.rules
sudo update-initramfs -u && sudo reboot
```

## Toolkit
| File | Purpose |
|---|---|
| `scripts/test_uvc_quirks.sh` | Sweeps `uvcvideo` quirk values, captures frames for each (stops at first success) |
| `scripts/v4l2_ir_capture.py` | Standard V4L2 capture with XU4 emitter setup |
| `scripts/usbfs_ir_stream.py` | Userspace isoc streamer (diagnostic; REAPURBNDELAY bug fixed, not re-verified) |
| `scripts/install_fix.sh` | Persistent fix installer |
| `patches/0001-...patch` | Reference kernel patch; only the `uvc_ids` quirk entry is supported by evidence |
| `tests/test_scripts.py` | Unit tests (`python3 -m unittest discover -s tests`) |

## Kernel upstreaming
Minimal change: add a `uvc_ids` entry for `0c45:6a18` with `UVC_INFO_QUIRK(UVC_QUIRK_DISABLE_AUTOSUSPEND)` in `drivers/media/usb/uvc/uvc_driver.c`. Not yet submitted.

## Caveats
- Verified on one machine only.
- The IR emitter is enabled by an XU4 CS6 write (`01 03 02 00 ...`); it is not persistent across boots, so use `v4l2_ir_capture.py` or linux-enable-ir-emitter.
- Never brute-force undocumented XU selectors; guessed writes can brick cameras.
