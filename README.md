# Microdia `0c45:6a18` IR camera on Linux: known unsolved issue

> [!IMPORTANT]
> **Status: known, unsolved issue. Looking for a solution.**
> The IR camera of the Microdia `Integrated_Webcam_FHD` (`0c45:6a18`) on the Dell Latitude 7420 does not deliver any frames on Linux. It always returns **0 bytes**, and the kernel logs `uvcvideo: USB isochronous frame lost (-71)` (`-EPROTO`) for every packet.
> **The most useful thing anyone can contribute is a bare-metal Windows USBPcap/Wireshark capture** from a machine with this camera where Windows Hello shows a working IR preview. A `uvcvideo` / `xhci_hcd` fix or quirk that resolves the `-71` errors would also be very welcome. See [How you can help](#how-you-can-help).

The RGB camera of the same USB device works fine on Linux, and RGB face unlock with Howdy works. Only the IR stream fails.

---

## Hardware and environment

| Item | Value |
| --- | --- |
| Laptop | Dell Latitude 7420 |
| USB ID | `0c45:6a18` (Microdia) |
| Product string | `Integrated_Webcam_FHD` |
| `bcdDevice` | `14.81` |
| USB speed / host controller | USB 2.0 High-Speed on `xhci_hcd` |
| OS | Ubuntu 26.04.1 LTS |
| BIOS | Dell `1.54.0` (latest), Integrated Camera enabled, Secure Boot disabled |

## Exact symptom

- **`/dev/video0` (RGB, Interface 0/1, endpoint `0x81`)** works cleanly.
- **`/dev/video2` (IR, Interface 2/3, endpoint `0x82` Isochronous IN)**:
  - Format: `640x360`, 8-bit `GREY` @ 30 fps (`230,400` bytes per frame).
  - The device opens cleanly (`privacy=0`).
  - Streaming is negotiated with `bandwidth=1280` (`auto_alt=4`).
  - **Every isochronous packet fails** with `uvcvideo: USB isochronous frame lost (-71)` (`-EPROTO`), and the capture returns **0 bytes**.

Interface 3 exposes 6 alternate settings:

| Alt setting | Packets x size | Payload per interval |
| --- | --- | --- |
| 1 | `1x128` B | 128 B |
| 2 | `1x256` B | 256 B |
| 3 | `1x800` B | 800 B |
| 4 | `2x640` B | 1280 B |
| 5 | `3x800` B | 2400 B |
| 6 | `3x1024` B | 3072 B |

## Reproduce

```bash
git clone https://github.com/jimskin03/microdia-0c45-6a18-linux-ir.git
cd microdia-0c45-6a18-linux-ir
./scripts/repro_ir_capture.sh            # defaults to /dev/video2
python3 scripts/probe_xu4.py             # read-only inspection of Extension Unit 4
```

Manual check:

```bash
timeout 5 v4l2-ctl -d /dev/video2 --stream-mmap=4 --stream-count=5 --stream-to=/tmp/ir.raw
ls -l /tmp/ir.raw
sudo dmesg | grep -i 'isochronous frame lost'
```

Expected on a working IR camera: about 1.1 MB for 5 frames. Observed on `0c45:6a18`: 0 bytes and repeated `-71` errors.

## Everything tested and ruled out

| Test | Result |
| --- | --- |
| Privacy shutter (`privacy=0`), competing processes, ACL permissions | Not the cause |
| `uvcvideo` module reload, full reboot | No change, 0 bytes |
| BIOS camera toggle / BIOS update to `1.54.0` | No change, 0 bytes |
| Kernel `7.0.0-14-generic` | 0 bytes |
| Kernel `7.0.0-48-generic` | 0 bytes |
| Mainline kernel `7.3.10-070310-generic` | 0 bytes |
| `uvcvideo quirks=0x80` (`UVC_QUIRK_FIX_BANDWIDTH`) | No change, 0 bytes |
| Patched `uvcvideo.ko` sweeping all 6 alternate settings (`1..6`), without an interface reset | All 6 modes: 0 bytes |
| Same sweep **with** an Alt-0 + 20 ms interface reset before each attempt | All 6 modes: 0 bytes |
| Extension Unit 4, all bounded value combinations | All wrote and read back cleanly, all 0 bytes |
| Windows 11 sequence replayed natively (IR solo and RGB + IR simultaneously) | IR: 0 bytes |

### Extension Unit 4 (Microsoft Camera Control XU)

- GUID: `{0f3f95dc-2632-4c4e-92c9-a04782f43bc8}` (`MS_CAMERA_CONTROL_XU`)
- **Selector 6** (`LEN=9`, `RW`, `FACE_AUTHENTICATION`):
  - `CUR = DEF = 01 03 01 00 00 00 00 00 00`
  - `MIN = 00 00 00 00 00 00 00 00 00`
  - `MAX = 01 03 03 00 00 00 00 00 00`
- **Selector 9** (`LEN=4`, `RW`, `METADATA`):
  - `CUR = 01 00 00 00`
  - `DEF = 00 00 00 00`
  - `MIN = 0`, `MAX = 1`, `RES = 1`
- Tested all bounded combinations: `CS9` in `{0, 1}` x `CS6[2]` in `{0x00, 0x01, 0x02, 0x03}`. Every combination wrote and read back cleanly, and every one returned 0 bytes from the IR stream.

### Windows 11 VM USB capture

A temporary Windows 11 (26H2) VM was run under QEMU/KVM with the camera passed through over USB, and the USB traffic was captured on the Linux host with `usbmon` (`usbmon3`, 29,333 packets, 117 control pairs).

- **Confirmed: zero proprietary vendor USB requests.** Windows did not send any vendor-specific commands.
- Windows Hello made the red IR LED blink using only the standard Extension Unit 4 controls:
  1. XU4 `CS6 = 01 03 02 00 00 00 00 00 00`
  2. XU4 `CS9 = 01 00 00 00`
  3. COMMIT on Interface 3 (`640x360`, 30 fps, `maxPayload = 1280`)
  4. `SET_INTERFACE` Interface 3, Alt 4
- 14 ms later, Windows also started the RGB stream (Interface 1, Alt 6).
- **Inside the QEMU VM, both RGB and IR returned only 12-byte UVC error headers (`0c 8c`)**, with zero `-71` errors. Because RGB is known to work natively on Linux, this most likely means QEMU's USB passthrough could not carry isochronous video, so the VM capture cannot show whether the IR sensor produces an image on real hardware.
- Replaying that sequence natively on Linux (same XU4 values, Interface 3 Alt 4, IR solo and RGB + IR streaming simultaneously, in both start orders) returned **0 bytes** on IR. In the simultaneous tests both streams returned 0 bytes (USB 2.0 bandwidth contention). RGB on its own afterwards immediately returned 3 frames (`469 KB`), so the RGB camera is unaffected.

### What is still unknown

From Ubuntu alone it is not possible to tell which of these is true:

1. The IR sensor hardware itself does not output frames, even on bare-metal Windows.
2. Bare-metal Windows does something (at the USB or timing level, or through a driver path) that the VM capture could not show.

A bare-metal Windows test or USBPcap trace would settle this.

## Safety warning

> [!WARNING]
> **Do not blindly brute-force undocumented Extension Unit selectors.** Community reports in [linux-enable-ir-emitter #301](https://github.com/EmixamPP/linux-enable-ir-emitter/issues/301) and [irlume #159](https://github.com/archledger/irlume/issues/159) show that guessed XU writes can **permanently brick** cameras. On this device the RGB and IR cameras share one USB device, so a bad write could take down the working RGB camera as well. The included `scripts/probe_xu4.py` is read-only on purpose.

## How you can help

1. **Bare-metal Windows USBPcap/Wireshark trace** from a machine with `0c45:6a18` where Windows Hello (or the Windows Camera app in IR mode) shows a **working IR preview**. Booting a temporary Windows-to-Go USB stick is enough; the Linux installation does not need to be touched. Please also say whether the IR preview actually showed an image.
2. **Any `uvcvideo` / `xhci_hcd` quirk, patch, or workaround** that resolves the `-71` (`-EPROTO`) errors on endpoint `0x82`.
3. Confirmation from other `0c45:6a18` owners of whether the IR camera works or fails for them, on Linux or Windows.

Please open an issue or pull request here with findings.

## Current workaround

Use RGB face unlock on `/dev/video0` with [Howdy](https://github.com/boltgolt/howdy), which works on this laptop.

## Related upstream links

- linux-enable-ir-emitter [#301](https://github.com/EmixamPP/linux-enable-ir-emitter/issues/301), [#307](https://github.com/EmixamPP/linux-enable-ir-emitter/issues/307), [#308](https://github.com/EmixamPP/linux-enable-ir-emitter/issues/308)
- irlume [PR #171](https://github.com/archledger/irlume/pull/171)
- Linux Hardware Database: [usb:0c45-6a18](https://linux-hardware.org/?id=usb:0c45-6a18)

## License

[MIT](LICENSE)
