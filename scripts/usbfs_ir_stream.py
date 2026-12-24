#!/usr/bin/env python3
"""Native Linux usbfs isochronous IR streamer and diagnostic tool for 0c45:6a18.

Drives the Microdia Integrated_Webcam_FHD (0c45:6a18) directly through Linux
usbfs (/dev/bus/usb/BBB/DDD) with uvcvideo detached from all four interfaces
(0..3), matching the kernel USB transport path where Endpoint 0x82 armed with
zero -71 (-EPROTO) errors during the usbmon3 capture, while avoiding QEMU's
1-packet-per-frame isochronous bottleneck.

Safety:
  Never writes to undocumented Extension Units or selectors. Only Unit 4
  (MS_CAMERA_CONTROL_XU) on Interface 2, Selectors 6 (FACE_AUTHENTICATION) and
  9 (METADATA) are ever written, and only after verifying GET_LEN and GET_INFO
  (SET bit). Selector 6 preserves all bytes from GET_CUR and modifies only
  byte 2 (mode 0..3).

Examples:
  sudo python3 scripts/usbfs_ir_stream.py --sweep
  sudo python3 scripts/usbfs_ir_stream.py --out-dir /tmp/ir_frames
  sudo python3 scripts/usbfs_ir_stream.py --with-rgb-lowbw --out-dir /tmp/ir_frames
  sudo python3 scripts/usbfs_ir_stream.py --v4l2loopback /dev/video10 --duration 0
"""
import argparse
import ctypes
from dataclasses import dataclass, field
import errno
import fcntl
import glob
import os
import platform
import select
import struct
import sys
import time
from typing import Dict, List, Optional, Tuple

VID = "0c45"
PID = "6a18"

IR_WIDTH = 640
IR_HEIGHT = 360
IR_FRAME_BYTES = IR_WIDTH * IR_HEIGHT  # 230,400 bytes (8-bit GREY)
DEFAULT_FRAME_INTERVAL = 333333  # 30 fps (100 ns units)

RGB_VC_INTF = 0
RGB_VS_INTF = 1
RGB_EP_INT = 0x83
RGB_EP_ISOC = 0x81

IR_VC_INTF = 2
IR_VS_INTF = 3
IR_EP_INT = 0x86
IR_EP_ISOC = 0x82

XU4_UNIT = 4
XU4_CS_FACE_AUTH = 6
XU4_CS_METADATA = 9

ALT_MPS = {
    1: 128,
    2: 256,
    3: 800,
    4: 1280,
    5: 2400,
    6: 3072,
}

# USB / UVC constants
USB_DIR_OUT = 0x00
USB_DIR_IN = 0x80
USB_TYPE_CLASS = 0x20
USB_RECIP_INTERFACE = 0x01

UVC_SET_CUR = 0x01
UVC_GET_CUR = 0x81
UVC_GET_MIN = 0x82
UVC_GET_MAX = 0x83
UVC_GET_RES = 0x84
UVC_GET_LEN = 0x85
UVC_GET_INFO = 0x86
UVC_GET_DEF = 0x87

UVC_VS_PROBE_CONTROL = 0x01
UVC_VS_COMMIT_CONTROL = 0x02

UVC_CONTROL_CAP_SET = 0x02

UVC_STREAM_FID = 0x01
UVC_STREAM_EOF = 0x02
UVC_STREAM_PTS = 0x04
UVC_STREAM_SCR = 0x08
UVC_STREAM_RES = 0x10
UVC_STREAM_STI = 0x20
UVC_STREAM_ERR = 0x40
UVC_STREAM_EOH = 0x80

# usbfs constants
USBDEVFS_URB_ISO_ASAP = 0x02
USBDEVFS_URB_TYPE_ISO = 0
USBDEVFS_URB_TYPE_INTERRUPT = 1

# V4L2 constants (for optional --v4l2loopback output)
V4L2_BUF_TYPE_VIDEO_OUTPUT = 2
V4L2_FIELD_NONE = 1


def _fourcc(s: str) -> int:
    return ord(s[0]) | (ord(s[1]) << 8) | (ord(s[2]) << 16) | (ord(s[3]) << 24)


V4L2_PIX_FMT_GREY = _fourcc("GREY")


# ioctl helpers matching <asm-generic/ioctl.h>
_IOC_NONE = 0
_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, typ: str, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(typ) << 8) | nr


def _io(typ: str, nr: int) -> int:
    return _ioc(_IOC_NONE, typ, nr, 0)


def _ior(typ: str, nr: int, size: int) -> int:
    return _ioc(_IOC_READ, typ, nr, size)


def _iow(typ: str, nr: int, size: int) -> int:
    return _ioc(_IOC_WRITE, typ, nr, size)


def _iowr(typ: str, nr: int, size: int) -> int:
    return _ioc(_IOC_READ | _IOC_WRITE, typ, nr, size)


class UsbdevfsCtrlTransfer(ctypes.Structure):
    _fields_ = [
        ("bRequestType", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
        ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


class UsbdevfsSetInterface(ctypes.Structure):
    _fields_ = [
        ("interface", ctypes.c_uint32),
        ("altsetting", ctypes.c_uint32),
    ]


class UsbdevfsIoctl(ctypes.Structure):
    _fields_ = [
        ("ifno", ctypes.c_int32),
        ("ioctl_code", ctypes.c_int32),
        ("data", ctypes.c_void_p),
    ]


class UsbdevfsIsoPacketDesc(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("actual_length", ctypes.c_uint32),
        ("status", ctypes.c_int32),
    ]


class UsbdevfsUrbHeader(ctypes.Structure):
    """Fixed-size prefix of struct usbdevfs_urb (no flexible array member)."""

    _fields_ = [
        ("type", ctypes.c_uint8),
        ("endpoint", ctypes.c_uint8),
        ("status", ctypes.c_int32),
        ("flags", ctypes.c_uint32),
        ("buffer", ctypes.c_void_p),
        ("buffer_length", ctypes.c_int32),
        ("actual_length", ctypes.c_int32),
        ("start_frame", ctypes.c_int32),
        ("number_of_packets", ctypes.c_int32),
        ("error_count", ctypes.c_int32),
        ("signr", ctypes.c_uint32),
        ("usercontext", ctypes.c_void_p),
    ]


_ISO_URB_TYPE_CACHE: Dict[int, type] = {}


def make_iso_urb_type(num_packets: int) -> type:
    """Return a ctypes.Structure matching struct usbdevfs_urb with N iso descs."""
    cls = _ISO_URB_TYPE_CACHE.get(num_packets)
    if cls is None:

        class UsbdevfsIsoUrb(ctypes.Structure):
            _fields_ = [
                ("hdr", UsbdevfsUrbHeader),
                ("iso_frame_desc", UsbdevfsIsoPacketDesc * num_packets),
            ]

        cls = UsbdevfsIsoUrb
        _ISO_URB_TYPE_CACHE[num_packets] = cls
    return cls


class V4l2PixFormat(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_uint32),
        ("height", ctypes.c_uint32),
        ("pixelformat", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("bytesperline", ctypes.c_uint32),
        ("sizeimage", ctypes.c_uint32),
        ("colorspace", ctypes.c_uint32),
        ("priv", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("ycbcr_enc", ctypes.c_uint32),
        ("quantization", ctypes.c_uint32),
        ("xfer_func", ctypes.c_uint32),
    ]


class _V4l2FormatUnion(ctypes.Union):
    _fields_ = [
        ("pix", V4l2PixFormat),
        ("raw_data", ctypes.c_uint8 * 200),
        ("_align", ctypes.c_void_p),
    ]


class V4l2Format(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("fmt", _V4l2FormatUnion),
    ]


# Verified Linux usbdevice_fs.h ioctl numbers.
# Note: USBDEVFS_SUBMITURB uses sizeof(UsbdevfsUrbHeader) (56 on x86_64),
# NOT the size of a struct containing iso_frame_desc[N].
USBDEVFS_CONTROL = _iowr("U", 0, ctypes.sizeof(UsbdevfsCtrlTransfer))
USBDEVFS_SETINTERFACE = _ior("U", 4, ctypes.sizeof(UsbdevfsSetInterface))
USBDEVFS_SUBMITURB = _ior("U", 10, ctypes.sizeof(UsbdevfsUrbHeader))
USBDEVFS_DISCARDURB = _io("U", 11)
USBDEVFS_REAPURB = _iow("U", 12, ctypes.sizeof(ctypes.c_void_p))
USBDEVFS_REAPURBNDELAY = _iow("U", 13, ctypes.sizeof(ctypes.c_void_p))
USBDEVFS_CLAIMINTERFACE = _ior("U", 15, ctypes.sizeof(ctypes.c_uint32))
USBDEVFS_RELEASEINTERFACE = _ior("U", 16, ctypes.sizeof(ctypes.c_uint32))
USBDEVFS_IOCTL = _iowr("U", 18, ctypes.sizeof(UsbdevfsIoctl))
USBDEVFS_RESET = _io("U", 20)
USBDEVFS_DISCONNECT = _io("U", 22)
USBDEVFS_CONNECT = _io("U", 23)
USBDEVFS_FORBID_SUSPEND = _io("U", 33)

VIDIOC_S_FMT = _iowr("V", 5, ctypes.sizeof(V4l2Format))

if platform.machine() == "x86_64":
    assert ctypes.sizeof(UsbdevfsCtrlTransfer) == 24
    assert ctypes.sizeof(UsbdevfsSetInterface) == 8
    assert ctypes.sizeof(UsbdevfsIoctl) == 16
    assert ctypes.sizeof(UsbdevfsIsoPacketDesc) == 12
    assert ctypes.sizeof(UsbdevfsUrbHeader) == 56
    assert USBDEVFS_CONTROL == 0xC0185500
    assert USBDEVFS_SETINTERFACE == 0x80085504
    assert USBDEVFS_SUBMITURB == 0x8038550A
    assert USBDEVFS_DISCARDURB == 0x0000550B
    assert USBDEVFS_REAPURB == 0x4008550C
    assert USBDEVFS_REAPURBNDELAY == 0x4008550D
    assert USBDEVFS_CLAIMINTERFACE == 0x8004550F
    assert USBDEVFS_RELEASEINTERFACE == 0x80045510
    assert USBDEVFS_IOCTL == 0xC0105512
    assert USBDEVFS_RESET == 0x00005514
    assert USBDEVFS_DISCONNECT == 0x00005516
    assert USBDEVFS_CONNECT == 0x00005517
    assert USBDEVFS_FORBID_SUSPEND == 0x00005521
    assert ctypes.sizeof(V4l2Format) == 208
    assert VIDIOC_S_FMT == 0xC0D05605


# UVC 1.0 Streaming Control (Probe/Commit): 26 bytes little-endian
UVC_CTRL_STRUCT = struct.Struct("<HBBIHHHHHII")
assert UVC_CTRL_STRUCT.size == 26


@dataclass
class UvcStreamingControl:
    bmHint: int = 1
    bFormatIndex: int = 1
    bFrameIndex: int = 1
    dwFrameInterval: int = DEFAULT_FRAME_INTERVAL
    wKeyFrameRate: int = 0
    wPFrameRate: int = 0
    wCompQuality: int = 0
    wCompWindowSize: int = 0
    wDelay: int = 0
    dwMaxVideoFrameSize: int = 0
    dwMaxPayloadTransferSize: int = 0

    def pack(self) -> bytes:
        return UVC_CTRL_STRUCT.pack(
            self.bmHint,
            self.bFormatIndex,
            self.bFrameIndex,
            self.dwFrameInterval,
            self.wKeyFrameRate,
            self.wPFrameRate,
            self.wCompQuality,
            self.wCompWindowSize,
            self.wDelay,
            self.dwMaxVideoFrameSize,
            self.dwMaxPayloadTransferSize,
        )

    @classmethod
    def unpack(cls, data: bytes) -> "UvcStreamingControl":
        if len(data) != UVC_CTRL_STRUCT.size:
            raise ValueError(f"Expected {UVC_CTRL_STRUCT.size} bytes, got {len(data)}")
        return cls(*UVC_CTRL_STRUCT.unpack(data))

    def summary(self) -> str:
        return (
            f"hint={self.bmHint} fmt={self.bFormatIndex} frm={self.bFrameIndex} "
            f"ival={self.dwFrameInterval} delay={self.wDelay} "
            f"maxFrame={self.dwMaxVideoFrameSize} "
            f"maxPayload={self.dwMaxPayloadTransferSize}"
        )


def hexdump(data: bytes) -> str:
    return " ".join(f"{b:02x}" for b in data)


def frame_stats(pixels: bytes) -> Dict[str, float]:
    if not pixels:
        return {"min": 0, "max": 0, "mean": 0.0, "nonzero": 0}
    total = sum(pixels)
    nonzero = len(pixels) - pixels.count(0)
    return {
        "min": min(pixels),
        "max": max(pixels),
        "mean": total / len(pixels),
        "nonzero": nonzero,
    }


def write_pgm(path: str, pixels: bytes, width: int = IR_WIDTH, height: int = IR_HEIGHT) -> None:
    expected = width * height
    if len(pixels) != expected:
        raise ValueError(f"Expected {expected} pixels for {width}x{height} PGM, got {len(pixels)}")
    header = f"P5\n{width} {height}\n255\n".encode("ascii")
    with open(path, "wb") as f:
        f.write(header)
        f.write(pixels)


@dataclass
class AssembledFrame:
    index: int
    pixels: bytes
    metadata: bytes
    fid: int
    stats: Dict[str, float]


@dataclass
class UvcFrameAssembler:
    """Decodes UVC isochronous packets into 640x360 GREY frames and telemetry."""

    expected_frame_size: int = IR_FRAME_BYTES
    max_meta_tail: int = 2048
    max_sample_headers: int = 8

    total_packets: int = 0
    ok_packets: int = 0
    eproto_packets: int = 0
    other_err_packets: Dict[int, int] = field(default_factory=dict)
    zlp_packets: int = 0
    short_invalid_packets: int = 0
    header_only_packets: int = 0
    uvc_err_header_packets: int = 0
    payload_packets: int = 0
    payload_bytes: int = 0
    partial_frames: int = 0
    oversized_frames: int = 0
    sample_headers: List[bytes] = field(default_factory=list)
    frame_means: List[float] = field(default_factory=list)
    completed_frame_count: int = 0

    _current_fid: Optional[int] = field(default=None, init=False, repr=False)
    _frame_buf: bytearray = field(default_factory=bytearray, init=False, repr=False)
    _frame_error: bool = field(default=False, init=False, repr=False)

    def _record_sample_header(self, header: bytes) -> None:
        if len(self.sample_headers) < self.max_sample_headers and header not in self.sample_headers:
            self.sample_headers.append(header)

    def _finalize_current(self, fid: int) -> Optional[AssembledFrame]:
        out: Optional[AssembledFrame] = None
        length = len(self._frame_buf)
        if length > 0:
            if (
                not self._frame_error
                and self.expected_frame_size
                <= length
                <= self.expected_frame_size + self.max_meta_tail
            ):
                pixels = bytes(self._frame_buf[: self.expected_frame_size])
                metadata = bytes(self._frame_buf[self.expected_frame_size :])
                stats = frame_stats(pixels)
                idx = self.completed_frame_count
                self.completed_frame_count += 1
                self.frame_means.append(stats["mean"])
                out = AssembledFrame(
                    index=idx,
                    pixels=pixels,
                    metadata=metadata,
                    fid=fid,
                    stats=stats,
                )
            elif length > self.expected_frame_size + self.max_meta_tail:
                self.oversized_frames += 1
            else:
                self.partial_frames += 1
        self._frame_buf.clear()
        self._frame_error = False
        return out

    def feed_packet(self, status: int, data: bytes) -> Optional[AssembledFrame]:
        """Process one isochronous packet descriptor + slice of packet data."""
        self.total_packets += 1
        if status < 0:
            if status == -errno.EPROTO:
                self.eproto_packets += 1
            else:
                self.other_err_packets[status] = self.other_err_packets.get(status, 0) + 1
            if len(self._frame_buf) > 0:
                self._frame_error = True
            return None

        self.ok_packets += 1
        actual_length = len(data)
        if actual_length == 0:
            self.zlp_packets += 1
            return None

        if actual_length < 2:
            self.short_invalid_packets += 1
            return None

        header_len = data[0]
        header_info = data[1]
        if header_len < 2 or header_len > actual_length:
            self.short_invalid_packets += 1
            return None

        self._record_sample_header(bytes(data[:header_len]))

        if header_info & UVC_STREAM_ERR:
            self.uvc_err_header_packets += 1
            if len(self._frame_buf) > 0:
                self._frame_error = True
            return None

        fid = header_info & UVC_STREAM_FID
        eof = bool(header_info & UVC_STREAM_EOF)
        completed: Optional[AssembledFrame] = None

        if self._current_fid is not None and fid != self._current_fid:
            completed = self._finalize_current(self._current_fid)
        self._current_fid = fid

        if actual_length == header_len:
            self.header_only_packets += 1
        else:
            self.payload_packets += 1
            payload = data[header_len:actual_length]
            self.payload_bytes += len(payload)
            self._frame_buf.extend(payload)

        if eof and len(self._frame_buf) > 0:
            eof_frame = self._finalize_current(fid)
            if eof_frame is not None:
                completed = eof_frame

        return completed

    def parity_means(self) -> Tuple[Optional[float], Optional[float]]:
        even = self.frame_means[0::2]
        odd = self.frame_means[1::2]
        even_mean = (sum(even) / len(even)) if even else None
        odd_mean = (sum(odd) / len(odd)) if odd else None
        return even_mean, odd_mean

    def format_summary(self) -> str:
        lines = [
            f"packets: total={self.total_packets} ok={self.ok_packets} "
            f"eproto(-71)={self.eproto_packets} other_err={self.other_err_packets}",
            f"uvc: zlp={self.zlp_packets} short_invalid={self.short_invalid_packets} "
            f"header_only={self.header_only_packets} err_header={self.uvc_err_header_packets} "
            f"payload_pkts={self.payload_packets} payload_bytes={self.payload_bytes}",
            f"frames: completed={self.completed_frame_count} partial={self.partial_frames} "
            f"oversized={self.oversized_frames}",
        ]
        if self.sample_headers:
            hdrs = ", ".join(hexdump(h) for h in self.sample_headers)
            lines.append(f"sample_headers: [{hdrs}]")
        if self.frame_means:
            even_mean, odd_mean = self.parity_means()
            overall = sum(self.frame_means) / len(self.frame_means)
            even_s = f"{even_mean:.2f}" if even_mean is not None else "n/a"
            odd_s = f"{odd_mean:.2f}" if odd_mean is not None else "n/a"
            lines.append(f"luma_means: overall={overall:.2f} even={even_s} odd={odd_s}")
        return "\n".join(lines)


def find_usb_device() -> Tuple[str, str]:
    """Return (sysfs_dir, /dev/bus/usb/BBB/DDD) for 0c45:6a18."""
    for entry in sorted(glob.glob("/sys/bus/usb/devices/*")):
        try:
            with open(os.path.join(entry, "idVendor")) as f:
                vid = f.read().strip().lower()
            with open(os.path.join(entry, "idProduct")) as f:
                pid = f.read().strip().lower()
        except OSError:
            continue
        if vid == VID and pid == PID:
            with open(os.path.join(entry, "busnum")) as f:
                busnum = int(f.read().strip())
            with open(os.path.join(entry, "devnum")) as f:
                devnum = int(f.read().strip())
            return entry, f"/dev/bus/usb/{busnum:03d}/{devnum:03d}"
    raise FileNotFoundError(f"USB device {VID}:{PID} not found in /sys/bus/usb/devices")


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _write_text(path: str, value: str) -> bool:
    try:
        with open(path, "w") as f:
            f.write(value)
        return True
    except OSError:
        return False


def usb_control(
    fd: int,
    b_request_type: int,
    b_request: int,
    w_value: int,
    w_index: int,
    data_or_len,
    timeout_ms: int = 1000,
) -> bytes:
    is_in = bool(b_request_type & USB_DIR_IN)
    if is_in:
        length = int(data_or_len)
        buf = (ctypes.c_uint8 * max(length, 1))()
        w_length = length
    else:
        raw = bytes(data_or_len)
        length = len(raw)
        buf = (ctypes.c_uint8 * max(length, 1)).from_buffer_copy(raw if length else b"\x00")
        w_length = length

    ctrl = UsbdevfsCtrlTransfer(
        bRequestType=b_request_type,
        bRequest=b_request,
        wValue=w_value,
        wIndex=w_index,
        wLength=w_length,
        timeout=timeout_ms,
        data=ctypes.addressof(buf) if w_length > 0 else 0,
    )
    fcntl.ioctl(fd, USBDEVFS_CONTROL, ctrl)
    return bytes(buf[:w_length]) if is_in else b""


def uvc_get_ctrl(fd: int, unit: int, intf: int, cs: int, req: int, length: int) -> bytes:
    return usb_control(
        fd,
        USB_DIR_IN | USB_TYPE_CLASS | USB_RECIP_INTERFACE,
        req,
        cs << 8,
        (unit << 8) | intf,
        length,
    )


def uvc_set_ctrl(fd: int, unit: int, intf: int, cs: int, data: bytes) -> None:
    usb_control(
        fd,
        USB_DIR_OUT | USB_TYPE_CLASS | USB_RECIP_INTERFACE,
        UVC_SET_CUR,
        cs << 8,
        (unit << 8) | intf,
        data,
    )


def usb_set_interface(fd: int, intf: int, alt: int) -> None:
    arg = UsbdevfsSetInterface(interface=intf, altsetting=alt)
    fcntl.ioctl(fd, USBDEVFS_SETINTERFACE, arg)


def usb_claim_interface(fd: int, intf: int) -> None:
    arg = ctypes.c_uint32(intf)
    fcntl.ioctl(fd, USBDEVFS_CLAIMINTERFACE, arg)


def usb_release_interface(fd: int, intf: int) -> None:
    arg = ctypes.c_uint32(intf)
    fcntl.ioctl(fd, USBDEVFS_RELEASEINTERFACE, arg)


def usb_driver_ioctl(fd: int, intf: int, cmd: int) -> None:
    arg = UsbdevfsIoctl(ifno=intf, ioctl_code=cmd, data=0)
    fcntl.ioctl(fd, USBDEVFS_IOCTL, arg)


def detach_interfaces(fd: int, interfaces: Tuple[int, ...]) -> None:
    for intf in interfaces:
        try:
            usb_driver_ioctl(fd, intf, USBDEVFS_DISCONNECT)
        except OSError as e:
            if e.errno not in (errno.ENODATA, errno.EINVAL, errno.ENOENT):
                raise


def reattach_interfaces(fd: int, interfaces: Tuple[int, ...]) -> None:
    for intf in interfaces:
        try:
            usb_driver_ioctl(fd, intf, USBDEVFS_CONNECT)
        except OSError as e:
            if e.errno not in (errno.ENODATA, errno.EBUSY, errno.EINVAL, errno.ENOENT):
                print(f"Warning: USBDEVFS_CONNECT intf {intf} failed: {e}", file=sys.stderr)


def safe_xu4_verify_and_read(fd: int, selector: int, expected_len: int) -> Tuple[int, bytes, Optional[bytes]]:
    """Verify XU4 selector matches expected length and SET capability before writes."""
    if selector not in (XU4_CS_FACE_AUTH, XU4_CS_METADATA):
        raise ValueError(f"Refusing to touch non-allowlisted XU4 selector {selector}")

    raw_len = uvc_get_ctrl(fd, XU4_UNIT, IR_VC_INTF, selector, UVC_GET_LEN, 2)
    length = raw_len[0] | (raw_len[1] << 8)
    if length != expected_len:
        raise RuntimeError(
            f"Safety abort: XU4 CS{selector} GET_LEN returned {length}, expected {expected_len}"
        )

    info = uvc_get_ctrl(fd, XU4_UNIT, IR_VC_INTF, selector, UVC_GET_INFO, 1)[0]
    if not (info & UVC_CONTROL_CAP_SET):
        raise RuntimeError(
            f"Safety abort: XU4 CS{selector} GET_INFO=0x{info:02x} does not advertise SET"
        )

    cur = uvc_get_ctrl(fd, XU4_UNIT, IR_VC_INTF, selector, UVC_GET_CUR, expected_len)
    max_val: Optional[bytes] = None
    try:
        max_val = uvc_get_ctrl(fd, XU4_UNIT, IR_VC_INTF, selector, UVC_GET_MAX, expected_len)
    except OSError:
        pass
    return info, cur, max_val


def safe_xu4_apply(
    fd: int, ir_mode: int, metadata: int
) -> Tuple[Optional[bytes], Optional[bytes]]:
    """Safely configure XU4 CS6 (FACE_AUTHENTICATION) and CS9 (METADATA).

    Returns (orig_cs6, orig_cs9) for optional restoration on exit.
    """
    if not (0 <= ir_mode <= 3):
        raise ValueError(f"ir_mode must be 0..3, got {ir_mode}")
    if metadata not in (0, 1):
        raise ValueError(f"metadata must be 0 or 1, got {metadata}")

    info6, orig6, max6 = safe_xu4_verify_and_read(fd, XU4_CS_FACE_AUTH, 9)
    if max6 is not None and ir_mode > max6[2]:
        raise RuntimeError(
            f"Safety abort: ir_mode={ir_mode} exceeds XU4 CS6 GET_MAX[2]={max6[2]}"
        )
    new6 = bytearray(orig6)
    new6[2] = ir_mode
    print(
        f"XU4 CS6 (info=0x{info6:02x}): CUR=[{hexdump(orig6)}] -> SET=[{hexdump(bytes(new6))}]"
    )
    uvc_set_ctrl(fd, XU4_UNIT, IR_VC_INTF, XU4_CS_FACE_AUTH, bytes(new6))

    info9, orig9, max9 = safe_xu4_verify_and_read(fd, XU4_CS_METADATA, 4)
    if max9 is not None:
        max9_val = struct.unpack("<I", max9)[0]
        if metadata > max9_val:
            raise RuntimeError(
                f"Safety abort: metadata={metadata} exceeds XU4 CS9 GET_MAX={max9_val}"
            )
    new9 = struct.pack("<I", metadata)
    print(
        f"XU4 CS9 (info=0x{info9:02x}): CUR=[{hexdump(orig9)}] -> SET=[{hexdump(new9)}]"
    )
    uvc_set_ctrl(fd, XU4_UNIT, IR_VC_INTF, XU4_CS_METADATA, new9)
    return orig6, orig9


def negotiate_vs(
    fd: int,
    intf: int,
    fmt_idx: int,
    frame_idx: int,
    interval: int = DEFAULT_FRAME_INTERVAL,
    label: str = "IR",
    commit: bool = False,
    force_frame_size: Optional[int] = None,
    force_payload_size: Optional[int] = None,
) -> UvcStreamingControl:
    try:
        cur_raw = uvc_get_ctrl(fd, 0, intf, UVC_VS_PROBE_CONTROL, UVC_GET_CUR, 26)
        cur = UvcStreamingControl.unpack(cur_raw)
        print(f"[{label}] GET_CUR(PROBE) before: {cur.summary()}")
    except OSError as e:
        print(f"[{label}] GET_CUR(PROBE) before failed: {e}")

    req = UvcStreamingControl(
        bmHint=1,
        bFormatIndex=fmt_idx,
        bFrameIndex=frame_idx,
        dwFrameInterval=interval,
    )
    uvc_set_ctrl(fd, 0, intf, UVC_VS_PROBE_CONTROL, req.pack())
    probed_raw = uvc_get_ctrl(fd, 0, intf, UVC_VS_PROBE_CONTROL, UVC_GET_CUR, 26)
    probed = UvcStreamingControl.unpack(probed_raw)
    print(f"[{label}] GET_CUR(PROBE) after:  {probed.summary()}")

    if commit:
        commit_ctrl = UvcStreamingControl.unpack(probed_raw)
        if force_frame_size is not None:
            commit_ctrl.dwMaxVideoFrameSize = force_frame_size
        if force_payload_size is not None:
            commit_ctrl.dwMaxPayloadTransferSize = force_payload_size
        commit_raw = commit_ctrl.pack()
        print(f"[{label}] SET_CUR(COMMIT):       {commit_ctrl.summary()}")
        uvc_set_ctrl(fd, 0, intf, UVC_VS_COMMIT_CONTROL, commit_raw)
        return commit_ctrl
    return probed


def open_v4l2loopback(path: str, width: int = IR_WIDTH, height: int = IR_HEIGHT) -> int:
    fd = os.open(path, os.O_RDWR)
    fmt = V4l2Format()
    fmt.type = V4L2_BUF_TYPE_VIDEO_OUTPUT
    fmt.fmt.pix.width = width
    fmt.fmt.pix.height = height
    fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_GREY
    fmt.fmt.pix.field = V4L2_FIELD_NONE
    fmt.fmt.pix.bytesperline = width
    fmt.fmt.pix.sizeimage = width * height
    try:
        fcntl.ioctl(fd, VIDIOC_S_FMT, fmt)
    except OSError:
        os.close(fd)
        raise
    return fd


class ManagedUrb:
    def __init__(self, urb, buf, kind: str, ep: int, mps: int = 0):
        self.urb = urb
        self.buf = buf
        self.kind = kind  # "ir_iso", "rgb_iso", "int"
        self.ep = ep
        self.mps = mps
        self.addr = ctypes.addressof(urb)
        self.inflight = False


def alloc_iso_urb(ep: int, num_packets: int, mps: int, kind: str) -> ManagedUrb:
    urb_cls = make_iso_urb_type(num_packets)
    urb = urb_cls()
    total_len = num_packets * mps
    buf = (ctypes.c_uint8 * total_len)()
    urb.hdr.type = USBDEVFS_URB_TYPE_ISO
    urb.hdr.endpoint = ep
    urb.hdr.flags = USBDEVFS_URB_ISO_ASAP
    urb.hdr.buffer = ctypes.addressof(buf)
    urb.hdr.buffer_length = total_len
    urb.hdr.number_of_packets = num_packets
    urb.hdr.usercontext = ctypes.addressof(urb)
    for i in range(num_packets):
        urb.iso_frame_desc[i].length = mps
        urb.iso_frame_desc[i].actual_length = 0
        urb.iso_frame_desc[i].status = 0
    return ManagedUrb(urb, buf, kind, ep, mps)


def alloc_int_urb(ep: int, length: int = 64) -> ManagedUrb:
    urb = UsbdevfsUrbHeader()
    buf = (ctypes.c_uint8 * length)()
    urb.type = USBDEVFS_URB_TYPE_INTERRUPT
    urb.endpoint = ep
    urb.flags = 0
    urb.buffer = ctypes.addressof(buf)
    urb.buffer_length = length
    urb.usercontext = ctypes.addressof(urb)
    return ManagedUrb(urb, buf, "int", ep, length)


def submit_urb(fd: int, m: ManagedUrb) -> None:
    if m.kind in ("ir_iso", "rgb_iso"):
        m.urb.hdr.status = 0
        m.urb.hdr.actual_length = 0
        m.urb.hdr.error_count = 0
        for i in range(m.urb.hdr.number_of_packets):
            m.urb.iso_frame_desc[i].length = m.mps
            m.urb.iso_frame_desc[i].actual_length = 0
            m.urb.iso_frame_desc[i].status = 0
    else:
        m.urb.status = 0
        m.urb.actual_length = 0
    fcntl.ioctl(fd, USBDEVFS_SUBMITURB, m.urb)
    m.inflight = True


def discard_urb(fd: int, m: ManagedUrb) -> None:
    if not m.inflight:
        return
    try:
        fcntl.ioctl(fd, USBDEVFS_DISCARDURB, m.urb)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.ENOENT, errno.ENODEV):
            raise


def reap_one_ndelay(fd: int) -> Optional[int]:
    buf = bytearray(ctypes.sizeof(ctypes.c_void_p))
    try:
        fcntl.ioctl(fd, USBDEVFS_REAPURBNDELAY, buf, True)
        return struct.unpack("P", bytes(buf))[0] or None
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EINTR):
            return None
        if e.errno == errno.ENODEV:
            raise
        raise


@dataclass
class RunConfig:
    name: str = "custom"
    xu_order: str = "windows"  # "windows" or "before-probe"
    reprobe_after_xu: bool = False
    ir_mode: int = 2
    metadata: int = 1
    alt: int = 4
    with_rgb_lowbw: bool = False
    force_frame_size: Optional[int] = None
    force_payload_size: Optional[int] = None
    duration: float = 3.0
    max_frames: int = 0
    num_urbs: int = 8
    packets_per_urb: int = 32
    poll_status: bool = True
    out_dir: Optional[str] = None
    v4l2loopback_fd: Optional[int] = None


def run_capture(fd: int, cfg: RunConfig) -> UvcFrameAssembler:
    mps = ALT_MPS[cfg.alt]
    assembler = UvcFrameAssembler(expected_frame_size=IR_FRAME_BYTES)
    rgb_bytes = 0
    rgb_eproto = 0
    status_events = 0
    managed: List[ManagedUrb] = []
    by_addr: Dict[int, ManagedUrb] = {}

    if cfg.out_dir:
        os.makedirs(cfg.out_dir, exist_ok=True)

    try:
        usb_set_interface(fd, RGB_VS_INTF, 0)
        usb_set_interface(fd, IR_VS_INTF, 0)

        if cfg.poll_status:
            for ep in (RGB_EP_INT, IR_EP_INT):
                m = alloc_int_urb(ep, 64)
                managed.append(m)
                by_addr[m.addr] = m
                try:
                    submit_urb(fd, m)
                except OSError as e:
                    print(f"Warning: status URB submit EP 0x{ep:02x} failed: {e}", file=sys.stderr)

        if cfg.xu_order == "before-probe":
            safe_xu4_apply(fd, cfg.ir_mode, cfg.metadata)
            probed = negotiate_vs(
                fd,
                IR_VS_INTF,
                fmt_idx=1,
                frame_idx=1,
                interval=DEFAULT_FRAME_INTERVAL,
                label="IR",
                commit=True,
                force_frame_size=cfg.force_frame_size,
                force_payload_size=cfg.force_payload_size,
            )
        else:
            probed_before = negotiate_vs(
                fd,
                IR_VS_INTF,
                fmt_idx=1,
                frame_idx=1,
                interval=DEFAULT_FRAME_INTERVAL,
                label="IR-preXU",
                commit=False,
            )
            safe_xu4_apply(fd, cfg.ir_mode, cfg.metadata)
            if cfg.reprobe_after_xu:
                probed_after = negotiate_vs(
                    fd,
                    IR_VS_INTF,
                    fmt_idx=1,
                    frame_idx=1,
                    interval=DEFAULT_FRAME_INTERVAL,
                    label="IR-postXU",
                    commit=True,
                    force_frame_size=cfg.force_frame_size,
                    force_payload_size=cfg.force_payload_size,
                )
                if (
                    probed_after.dwMaxVideoFrameSize != probed_before.dwMaxVideoFrameSize
                    or probed_after.dwMaxPayloadTransferSize != probed_before.dwMaxPayloadTransferSize
                ):
                    print(
                        "[IR] NOTE: PROBE response changed after XU4! "
                        f"frame {probed_before.dwMaxVideoFrameSize}->{probed_after.dwMaxVideoFrameSize}, "
                        f"payload {probed_before.dwMaxPayloadTransferSize}->{probed_after.dwMaxPayloadTransferSize}"
                    )
                probed = probed_after
            else:
                commit_ctrl = UvcStreamingControl(
                    bmHint=probed_before.bmHint,
                    bFormatIndex=probed_before.bFormatIndex,
                    bFrameIndex=probed_before.bFrameIndex,
                    dwFrameInterval=probed_before.dwFrameInterval,
                    wKeyFrameRate=probed_before.wKeyFrameRate,
                    wPFrameRate=probed_before.wPFrameRate,
                    wCompQuality=probed_before.wCompQuality,
                    wCompWindowSize=probed_before.wCompWindowSize,
                    wDelay=probed_before.wDelay,
                    dwMaxVideoFrameSize=(
                        cfg.force_frame_size
                        if cfg.force_frame_size is not None
                        else probed_before.dwMaxVideoFrameSize
                    ),
                    dwMaxPayloadTransferSize=(
                        cfg.force_payload_size
                        if cfg.force_payload_size is not None
                        else probed_before.dwMaxPayloadTransferSize
                    ),
                )
                print(f"[IR] SET_CUR(COMMIT):       {commit_ctrl.summary()}")
                uvc_set_ctrl(fd, 0, IR_VS_INTF, UVC_VS_COMMIT_CONTROL, commit_ctrl.pack())
                probed = commit_ctrl

        if probed.dwMaxPayloadTransferSize > mps:
            print(
                f"Warning: committed maxPayload={probed.dwMaxPayloadTransferSize} "
                f"> selected alt {cfg.alt} MPS={mps}"
            )

        print(f"[IR] SET_INTERFACE(intf={IR_VS_INTF}, alt={cfg.alt}, mps={mps})")
        usb_set_interface(fd, IR_VS_INTF, cfg.alt)

        if cfg.with_rgb_lowbw:
            # Uncompressed 160x120 @ 30fps (bFormatIndex=2, bFrameIndex=7) on Alt 2 (256 B/uframe)
            negotiate_vs(
                fd,
                RGB_VS_INTF,
                fmt_idx=2,
                frame_idx=7,
                interval=DEFAULT_FRAME_INTERVAL,
                label="RGB-lowbw",
                commit=True,
            )
            print(f"[RGB-lowbw] SET_INTERFACE(intf={RGB_VS_INTF}, alt=2, mps=256)")
            usb_set_interface(fd, RGB_VS_INTF, 2)

        for _ in range(cfg.num_urbs):
            m = alloc_iso_urb(IR_EP_ISOC, cfg.packets_per_urb, mps, "ir_iso")
            managed.append(m)
            by_addr[m.addr] = m
            submit_urb(fd, m)

        if cfg.with_rgb_lowbw:
            for _ in range(4):
                m = alloc_iso_urb(RGB_EP_ISOC, cfg.packets_per_urb, 256, "rgb_iso")
                managed.append(m)
                by_addr[m.addr] = m
                submit_urb(fd, m)

        # Critical: drivers/usb/core/devio.c usbdev_poll() signals EPOLLOUT (not EPOLLIN)
        # when completed async URBs are ready to reap.
        poller = select.poll()
        poller.register(fd, select.POLLOUT | select.POLLERR | select.POLLHUP)

        deadline = None if cfg.duration <= 0 else (time.monotonic() + cfg.duration)
        stop = False
        while not stop:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                timeout_ms = max(1, min(100, int(remaining * 1000)))
            else:
                timeout_ms = 100

            events = poller.poll(timeout_ms)
            if not events:
                continue
            for _, ev in events:
                if ev & (select.POLLERR | select.POLLHUP):
                    stop = True
                    break

            while True:
                addr = reap_one_ndelay(fd)
                if addr is None:
                    break
                m = by_addr.get(addr)
                if m is None:
                    continue
                m.inflight = False

                if m.kind == "ir_iso":
                    raw_all = memoryview(m.buf)
                    n_pkts = m.urb.hdr.number_of_packets
                    for i in range(n_pkts):
                        desc = m.urb.iso_frame_desc[i]
                        # devio.c copy_urb_data_to_user() copies the full uncompacted
                        # transfer_buffer_length for isochronous URBs.
                        offset = i * m.mps
                        pkt = raw_all[offset : offset + desc.actual_length]
                        frame = assembler.feed_packet(desc.status, pkt)
                        if frame is not None:
                            print(
                                f"[FRAME {frame.index:04d}] fid={frame.fid} "
                                f"min={frame.stats['min']} max={frame.stats['max']} "
                                f"mean={frame.stats['mean']:.2f} "
                                f"nonzero={frame.stats['nonzero']} "
                                f"meta={len(frame.metadata)}B"
                            )
                            if cfg.out_dir:
                                out_path = os.path.join(cfg.out_dir, f"frame_{frame.index:04d}.pgm")
                                write_pgm(out_path, frame.pixels)
                            if cfg.v4l2loopback_fd is not None:
                                os.write(cfg.v4l2loopback_fd, frame.pixels)
                            if cfg.max_frames > 0 and assembler.completed_frame_count >= cfg.max_frames:
                                stop = True
                                break
                elif m.kind == "rgb_iso":
                    n_pkts = m.urb.hdr.number_of_packets
                    for i in range(n_pkts):
                        desc = m.urb.iso_frame_desc[i]
                        if desc.status == -errno.EPROTO:
                            rgb_eproto += 1
                        elif desc.status == 0:
                            rgb_bytes += desc.actual_length
                elif m.kind == "int":
                    status_events += 1
                    if m.urb.status == 0 and m.urb.actual_length > 0:
                        data = bytes(m.buf[: m.urb.actual_length])
                        print(f"[STATUS EP 0x{m.ep:02x}] {hexdump(data)}")

                if not stop:
                    try:
                        submit_urb(fd, m)
                    except OSError as e:
                        if e.errno not in (errno.ENODEV, errno.ESHUTDOWN):
                            print(f"Warning: URB resubmit failed on EP 0x{m.ep:02x}: {e}", file=sys.stderr)
                        stop = True
    except KeyboardInterrupt:
        print("\nInterrupted by user.")
    finally:
        for m in managed:
            discard_urb(fd, m)
        drain_end = time.monotonic() + 0.5
        while any(m.inflight for m in managed) and time.monotonic() < drain_end:
            addr = reap_one_ndelay(fd)
            if addr is None:
                time.sleep(0.005)
                continue
            m = by_addr.get(addr)
            if m is not None:
                m.inflight = False
        try:
            usb_set_interface(fd, IR_VS_INTF, 0)
        except OSError:
            pass
        if cfg.with_rgb_lowbw:
            try:
                usb_set_interface(fd, RGB_VS_INTF, 0)
            except OSError:
                pass

    print(f"--- Summary [{cfg.name}] ---")
    print(assembler.format_summary())
    if status_events:
        print(f"status_events: {status_events}")
    if cfg.with_rgb_lowbw:
        print(f"rgb_lowbw: bytes={rgb_bytes} eproto(-71)={rgb_eproto}")
    return assembler


def run_sweep(fd: int, args: argparse.Namespace) -> int:
    configs = [
        RunConfig(
            name="windows_meta1_mode2_alt4",
            xu_order="windows",
            reprobe_after_xu=args.reprobe_after_xu,
            ir_mode=2,
            metadata=1,
            alt=4,
            duration=2.0,
            num_urbs=args.urbs,
            packets_per_urb=args.packets_per_urb,
            poll_status=args.poll_status,
            out_dir=args.out_dir,
        ),
        RunConfig(
            name="before-probe_meta1_mode2_alt4",
            xu_order="before-probe",
            ir_mode=2,
            metadata=1,
            alt=4,
            duration=2.0,
            num_urbs=args.urbs,
            packets_per_urb=args.packets_per_urb,
            poll_status=args.poll_status,
            out_dir=args.out_dir,
        ),
        RunConfig(
            name="windows_meta0_mode2_alt4",
            xu_order="windows",
            reprobe_after_xu=args.reprobe_after_xu,
            ir_mode=2,
            metadata=0,
            alt=4,
            duration=2.0,
            num_urbs=args.urbs,
            packets_per_urb=args.packets_per_urb,
            poll_status=args.poll_status,
            out_dir=args.out_dir,
        ),
        RunConfig(
            name="windows_meta0_mode1_alt4",
            xu_order="windows",
            reprobe_after_xu=args.reprobe_after_xu,
            ir_mode=1,
            metadata=0,
            alt=4,
            duration=2.0,
            num_urbs=args.urbs,
            packets_per_urb=args.packets_per_urb,
            poll_status=args.poll_status,
            out_dir=args.out_dir,
        ),
        RunConfig(
            name="windows_rgb-lowbw_meta1_mode2_alt4",
            xu_order="windows",
            reprobe_after_xu=args.reprobe_after_xu,
            ir_mode=2,
            metadata=1,
            alt=4,
            with_rgb_lowbw=True,
            duration=2.0,
            num_urbs=args.urbs,
            packets_per_urb=args.packets_per_urb,
            poll_status=args.poll_status,
            out_dir=args.out_dir,
        ),
    ]

    results: List[Tuple[RunConfig, UvcFrameAssembler]] = []
    for cfg in configs:
        print(f"\n=== SWEEP: {cfg.name} ===")
        asm = run_capture(fd, cfg)
        results.append((cfg, asm))
        if asm.completed_frame_count > 0 or (
            asm.ok_packets > 0 and asm.eproto_packets == 0 and asm.payload_bytes > 0
        ):
            print(f"\nSTOPPING SWEEP EARLY: {cfg.name} received payload/frames!")
            break

    print("\n=== SWEEP TABLE ===")
    print(f"{'Config':36s} {'Total':>7s} {'OK':>7s} {'-71':>7s} {'HdrOnly':>7s} {'PayB':>10s} {'Frames':>6s}")
    for cfg, asm in results:
        print(
            f"{cfg.name:36s} {asm.total_packets:7d} {asm.ok_packets:7d} "
            f"{asm.eproto_packets:7d} {asm.header_only_packets:7d} "
            f"{asm.payload_bytes:10d} {asm.completed_frame_count:6d}"
        )

    return 0 if any(a.completed_frame_count > 0 for _, a in results) else 1


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--device", help="Explicit /dev/bus/usb/BBB/DDD path (auto-detected if omitted)")
    ap.add_argument("--sweep", action="store_true", help="Run automated 2s sweep across key modes")
    ap.add_argument(
        "--xu-order",
        choices=("windows", "before-probe"),
        default="windows",
        help="Order of XU4 writes relative to VS_PROBE_CONTROL (default: windows)",
    )
    ap.add_argument(
        "--reprobe-after-xu",
        action="store_true",
        help="Re-run VS_PROBE_CONTROL after writing XU4 and log changes",
    )
    ap.add_argument("--ir-mode", type=int, default=2, choices=(0, 1, 2, 3), help="XU4 CS6[2] mode")
    ap.add_argument("--metadata", type=int, default=1, choices=(0, 1), help="XU4 CS9 value")
    ap.add_argument("--alt", type=int, default=4, choices=sorted(ALT_MPS.keys()), help="Interface 3 alt setting")
    ap.add_argument(
        "--with-rgb-lowbw",
        action="store_true",
        help="Also stream RGB 160x120 YUYV on IF1 Alt 2 (256 B/uframe)",
    )
    ap.add_argument("--force-frame-size", type=int, help="Override dwMaxVideoFrameSize in COMMIT")
    ap.add_argument("--force-payload-size", type=int, help="Override dwMaxPayloadTransferSize in COMMIT")
    ap.add_argument("--urbs", type=int, default=8, help="Number of pipelined IR isoc URBs (default: 8)")
    ap.add_argument(
        "--packets-per-urb",
        type=int,
        default=32,
        help="Isochronous packets per URB, 1..128 (default: 32)",
    )
    ap.add_argument(
        "--duration",
        type=float,
        default=3.0,
        help="Capture duration in seconds; 0 = run until Ctrl-C or --max-frames (default: 3.0)",
    )
    ap.add_argument("--max-frames", type=int, default=0, help="Stop after N completed frames (0 = unlimited)")
    ap.add_argument("--out-dir", help="Directory to write frame_NNNN.pgm images")
    ap.add_argument("--v4l2loopback", help="Optional v4l2loopback device (e.g. /dev/video10)")
    ap.add_argument("--reset", action=argparse.BooleanOptionalAction, default=True, help="Issue USBDEVFS_RESET first")
    ap.add_argument(
        "--poll-status",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Poll interrupt status endpoints 0x83 and 0x86",
    )
    ap.add_argument(
        "--restore-xu",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Restore original XU4 CS6/CS9 on exit (default: True unless --keep-xu)",
    )
    ap.add_argument("--keep-xu", action="store_true", help="Do not restore XU4 CS6/CS9 on exit")
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.packets_per_urb < 1 or args.packets_per_urb > 128:
        sys.exit("--packets-per-urb must be between 1 and 128")
    if args.restore_xu is None:
        args.restore_xu = not args.keep_xu

    if args.device:
        dev_path = args.device
        sysfs_dir: Optional[str] = None
    else:
        try:
            sysfs_dir, dev_path = find_usb_device()
        except FileNotFoundError as e:
            sys.exit(str(e))

    print(f"Using USB device: {dev_path}" + (f" ({sysfs_dir})" if sysfs_dir else ""))

    orig_power_ctrl: Optional[str] = None
    power_ctrl_path: Optional[str] = None
    if sysfs_dir:
        power_ctrl_path = os.path.join(sysfs_dir, "power", "control")
        orig_power_ctrl = _read_text(power_ctrl_path)
        if orig_power_ctrl is not None and orig_power_ctrl != "on":
            if _write_text(power_ctrl_path, "on"):
                print(f"Disabled USB autosuspend: {power_ctrl_path} ({orig_power_ctrl} -> on)")

    loopback_fd: Optional[int] = None
    if args.v4l2loopback:
        loopback_fd = open_v4l2loopback(args.v4l2loopback)
        print(f"Opened v4l2loopback output: {args.v4l2loopback} (640x360 GREY)")

    fd = os.open(dev_path, os.O_RDWR)
    interfaces = (0, 1, 2, 3)
    claimed: List[int] = []
    orig_cs6: Optional[bytes] = None
    orig_cs9: Optional[bytes] = None

    try:
        try:
            fcntl.ioctl(fd, USBDEVFS_FORBID_SUSPEND)
        except OSError as e:
            if e.errno not in (errno.ENOTTY, errno.EINVAL):
                raise

        detach_interfaces(fd, interfaces)

        if args.reset:
            print("Issuing USBDEVFS_RESET...")
            fcntl.ioctl(fd, USBDEVFS_RESET)
            time.sleep(0.15)
            detach_interfaces(fd, interfaces)

        for intf in interfaces:
            usb_claim_interface(fd, intf)
            claimed.append(intf)

        # Snapshot original XU4 values safely before modifying anything.
        _, orig_cs6, _ = safe_xu4_verify_and_read(fd, XU4_CS_FACE_AUTH, 9)
        _, orig_cs9, _ = safe_xu4_verify_and_read(fd, XU4_CS_METADATA, 4)

        if args.sweep:
            return run_sweep(fd, args)

        cfg = RunConfig(
            name=f"{args.xu_order}_meta{args.metadata}_mode{args.ir_mode}_alt{args.alt}",
            xu_order=args.xu_order,
            reprobe_after_xu=args.reprobe_after_xu,
            ir_mode=args.ir_mode,
            metadata=args.metadata,
            alt=args.alt,
            with_rgb_lowbw=args.with_rgb_lowbw,
            force_frame_size=args.force_frame_size,
            force_payload_size=args.force_payload_size,
            duration=args.duration,
            max_frames=args.max_frames,
            num_urbs=args.urbs,
            packets_per_urb=args.packets_per_urb,
            poll_status=args.poll_status,
            out_dir=args.out_dir,
            v4l2loopback_fd=loopback_fd,
        )
        asm = run_capture(fd, cfg)
        return 0 if asm.completed_frame_count > 0 else 1
    finally:
        if args.restore_xu:
            if orig_cs6 is not None:
                try:
                    uvc_set_ctrl(fd, XU4_UNIT, IR_VC_INTF, XU4_CS_FACE_AUTH, orig_cs6)
                except OSError as e:
                    print(f"Warning: failed to restore XU4 CS6: {e}", file=sys.stderr)
            if orig_cs9 is not None:
                try:
                    uvc_set_ctrl(fd, XU4_UNIT, IR_VC_INTF, XU4_CS_METADATA, orig_cs9)
                except OSError as e:
                    print(f"Warning: failed to restore XU4 CS9: {e}", file=sys.stderr)
        for intf in reversed(claimed):
            try:
                usb_release_interface(fd, intf)
            except OSError:
                pass
        reattach_interfaces(fd, interfaces)
        os.close(fd)
        if loopback_fd is not None:
            os.close(loopback_fd)
        if power_ctrl_path and orig_power_ctrl is not None and orig_power_ctrl != "on":
            _write_text(power_ctrl_path, orig_power_ctrl)


if __name__ == "__main__":
    raise SystemExit(main())
