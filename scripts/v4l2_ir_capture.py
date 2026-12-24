#!/usr/bin/env python3
"""Single-FD V4L2 + XU4 IR capture helper for Microdia 0c45:6a18.

Unlike chaining separate v4l2-ctl and XU4 helper processes, this keeps a single
file descriptor open across VIDIOC_S_FMT, XU4 FACE_AUTHENTICATION (CS6) and
METADATA (CS9) configuration, optional post-XU VIDIOC_S_FMT, buffer allocation,
and VIDIOC_STREAMON. That avoids dropping uvcvideo's PM reference and killing
Status Interrupt EP 0x86 between steps, and ensures uvc_probe_video() always
runs before VS_COMMIT_CONTROL.

Safety:
  Only Unit 4 (MS_CAMERA_CONTROL_XU), Selectors 6 and 9 are ever written, and
  only after verifying GET_LEN (9 / 4 bytes) and GET_INFO (SET bit). Selector 6
  preserves all bytes read from GET_CUR and updates only byte 2 (mode 0..3).
"""
import argparse
import ctypes
import errno
import fcntl
import glob
import mmap
import os
import platform
import select
import struct
import sys
import time
from typing import List, Optional, Tuple

VID_PID = ("0c45", "6a18")

IR_WIDTH = 640
IR_HEIGHT = 360
IR_FRAME_BYTES = IR_WIDTH * IR_HEIGHT

XU4_UNIT = 4
XU4_CS_FACE_AUTH = 6
XU4_CS_METADATA = 9

UVC_SET_CUR = 0x01
UVC_GET_CUR = 0x81
UVC_GET_MAX = 0x83
UVC_GET_LEN = 0x85
UVC_GET_INFO = 0x86
UVC_CONTROL_CAP_SET = 0x02

V4L2_BUF_TYPE_VIDEO_CAPTURE = 1
V4L2_MEMORY_MMAP = 1
V4L2_FIELD_NONE = 1
V4L2_BUF_FLAG_ERROR = 0x0040


def _fourcc(s: str) -> int:
    return ord(s[0]) | (ord(s[1]) << 8) | (ord(s[2]) << 16) | (ord(s[3]) << 24)


V4L2_PIX_FMT_GREY = _fourcc("GREY")

_IOC_WRITE = 1
_IOC_READ = 2


def _ioc(direction: int, typ: str, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(typ) << 8) | nr


def _iow(typ: str, nr: int, size: int) -> int:
    return _ioc(_IOC_WRITE, typ, nr, size)


def _iowr(typ: str, nr: int, size: int) -> int:
    return _ioc(_IOC_READ | _IOC_WRITE, typ, nr, size)


class UvcXuControlQuery(ctypes.Structure):
    _fields_ = [
        ("unit", ctypes.c_uint8),
        ("selector", ctypes.c_uint8),
        ("query", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("data", ctypes.POINTER(ctypes.c_uint8)),
    ]


class V4l2Fmtdesc(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("description", ctypes.c_uint8 * 32),
        ("pixelformat", ctypes.c_uint32),
        ("mbus_code", ctypes.c_uint32),
        ("reserved", ctypes.c_uint32 * 3),
    ]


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


class V4l2Requestbuffers(ctypes.Structure):
    _fields_ = [
        ("count", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("capabilities", ctypes.c_uint32),
        ("flags", ctypes.c_uint8),
        ("reserved", ctypes.c_uint8 * 3),
    ]


class _Timeval(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_usec", ctypes.c_long),
    ]


class _V4l2Timecode(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("frames", ctypes.c_uint8),
        ("seconds", ctypes.c_uint8),
        ("minutes", ctypes.c_uint8),
        ("hours", ctypes.c_uint8),
        ("userbits", ctypes.c_uint8 * 4),
    ]


class _V4l2BufferM(ctypes.Union):
    _fields_ = [
        ("offset", ctypes.c_uint32),
        ("userptr", ctypes.c_ulong),
        ("planes", ctypes.c_void_p),
        ("fd", ctypes.c_int32),
    ]


class V4l2Buffer(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32),
        ("type", ctypes.c_uint32),
        ("bytesused", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("field", ctypes.c_uint32),
        ("timestamp", _Timeval),
        ("timecode", _V4l2Timecode),
        ("sequence", ctypes.c_uint32),
        ("memory", ctypes.c_uint32),
        ("m", _V4l2BufferM),
        ("length", ctypes.c_uint32),
        ("reserved2", ctypes.c_uint32),
        ("request_fd", ctypes.c_int32),
    ]


UVCIOC_CTRL_QUERY = _iowr("u", 0x21, ctypes.sizeof(UvcXuControlQuery))
VIDIOC_ENUM_FMT = _iowr("V", 2, ctypes.sizeof(V4l2Fmtdesc))
VIDIOC_G_FMT = _iowr("V", 4, ctypes.sizeof(V4l2Format))
VIDIOC_S_FMT = _iowr("V", 5, ctypes.sizeof(V4l2Format))
VIDIOC_REQBUFS = _iowr("V", 8, ctypes.sizeof(V4l2Requestbuffers))
VIDIOC_QUERYBUF = _iowr("V", 9, ctypes.sizeof(V4l2Buffer))
VIDIOC_QBUF = _iowr("V", 15, ctypes.sizeof(V4l2Buffer))
VIDIOC_DQBUF = _iowr("V", 17, ctypes.sizeof(V4l2Buffer))
VIDIOC_STREAMON = _iow("V", 18, ctypes.sizeof(ctypes.c_int))
VIDIOC_STREAMOFF = _iow("V", 19, ctypes.sizeof(ctypes.c_int))

if platform.machine() == "x86_64":
    assert ctypes.sizeof(UvcXuControlQuery) == 16
    assert UVCIOC_CTRL_QUERY == 0xC0107521
    assert ctypes.sizeof(V4l2Fmtdesc) == 64
    assert ctypes.sizeof(V4l2Format) == 208
    assert ctypes.sizeof(V4l2Requestbuffers) == 20
    assert ctypes.sizeof(V4l2Buffer) == 88
    assert VIDIOC_G_FMT == 0xC0D05604
    assert VIDIOC_S_FMT == 0xC0D05605
    assert VIDIOC_REQBUFS == 0xC0145608
    assert VIDIOC_QUERYBUF == 0xC0585609
    assert VIDIOC_QBUF == 0xC058560F
    assert VIDIOC_DQBUF == 0xC0585611
    assert VIDIOC_STREAMON == 0x40045612
    assert VIDIOC_STREAMOFF == 0x40045613


def hexdump(b: bytes) -> str:
    return " ".join(f"{x:02x}" for x in b)


def frame_stats(pixels: bytes) -> Tuple[int, int, float, int]:
    if not pixels:
        return 0, 0, 0.0, 0
    return min(pixels), max(pixels), sum(pixels) / len(pixels), len(pixels) - pixels.count(0)


def write_pgm(path: str, pixels: bytes, width: int, height: int) -> None:
    expected = width * height
    if len(pixels) != expected:
        raise ValueError(f"Expected {expected} bytes for {width}x{height} PGM, got {len(pixels)}")
    with open(path, "wb") as f:
        f.write(f"P5\n{width} {height}\n255\n".encode("ascii"))
        f.write(pixels)


def _node_usb_dir(node: str) -> Optional[str]:
    name = os.path.basename(node)
    p = os.path.realpath(f"/sys/class/video4linux/{name}/device")
    for _ in range(5):
        vid_path = os.path.join(p, "idVendor")
        pid_path = os.path.join(p, "idProduct")
        if os.path.exists(vid_path) and os.path.exists(pid_path):
            return p
        p = os.path.dirname(p)
    return None


def _node_has_grey(node: str) -> bool:
    try:
        fd = os.open(node, os.O_RDWR)
    except OSError:
        return False
    try:
        idx = 0
        while True:
            desc = V4l2Fmtdesc(index=idx, type=V4L2_BUF_TYPE_VIDEO_CAPTURE)
            try:
                fcntl.ioctl(fd, VIDIOC_ENUM_FMT, desc)
            except OSError:
                return False
            if desc.pixelformat == V4L2_PIX_FMT_GREY:
                return True
            idx += 1
    finally:
        os.close(fd)


def find_ir_device() -> Tuple[str, Optional[str]]:
    """Auto-detect the GREY IR /dev/video* node belonging to 0c45:6a18."""
    candidates: List[Tuple[str, Optional[str]]] = []
    for node in sorted(glob.glob("/dev/video*")):
        usb_dir = _node_usb_dir(node)
        if not usb_dir:
            continue
        try:
            with open(os.path.join(usb_dir, "idVendor")) as f:
                vid = f.read().strip().lower()
            with open(os.path.join(usb_dir, "idProduct")) as f:
                pid = f.read().strip().lower()
        except OSError:
            continue
        if (vid, pid) == VID_PID:
            candidates.append((node, usb_dir))
    for node, usb_dir in candidates:
        if _node_has_grey(node):
            return node, usb_dir
    if candidates:
        raise RuntimeError(
            f"Found 0c45:6a18 nodes {[n for n, _ in candidates]}, but none advertised GREY capture"
        )
    raise FileNotFoundError("No /dev/video* node belonging to 0c45:6a18 found")


def xu_query(fd: int, unit: int, selector: int, req: int, data_or_len) -> bytes:
    if req == UVC_SET_CUR:
        raw = bytes(data_or_len)
        buf = (ctypes.c_uint8 * len(raw)).from_buffer_copy(raw)
        size = len(raw)
    else:
        size = int(data_or_len)
        buf = (ctypes.c_uint8 * size)()
    q = UvcXuControlQuery(
        unit=unit,
        selector=selector,
        query=req,
        size=size,
        data=ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8)),
    )
    fcntl.ioctl(fd, UVCIOC_CTRL_QUERY, q)
    return bytes(buf)


def safe_xu4_read_verified(fd: int, selector: int, expected_len: int) -> Tuple[int, bytes, Optional[bytes]]:
    if selector not in (XU4_CS_FACE_AUTH, XU4_CS_METADATA):
        raise ValueError(f"Refusing non-allowlisted XU4 selector {selector}")
    raw_len = xu_query(fd, XU4_UNIT, selector, UVC_GET_LEN, 2)
    length = raw_len[0] | (raw_len[1] << 8)
    if length != expected_len:
        raise RuntimeError(
            f"Safety abort: XU4 CS{selector} GET_LEN={length}, expected {expected_len}"
        )
    info = xu_query(fd, XU4_UNIT, selector, UVC_GET_INFO, 1)[0]
    if not (info & UVC_CONTROL_CAP_SET):
        raise RuntimeError(
            f"Safety abort: XU4 CS{selector} GET_INFO=0x{info:02x} lacks SET bit"
        )
    cur = xu_query(fd, XU4_UNIT, selector, UVC_GET_CUR, expected_len)
    max_val: Optional[bytes] = None
    try:
        max_val = xu_query(fd, XU4_UNIT, selector, UVC_GET_MAX, expected_len)
    except OSError:
        pass
    return info, cur, max_val


def safe_xu4_apply(fd: int, ir_mode: int, metadata: int) -> Tuple[bytes, bytes]:
    if not (0 <= ir_mode <= 3):
        raise ValueError(f"ir_mode must be 0..3, got {ir_mode}")
    if metadata not in (0, 1):
        raise ValueError(f"metadata must be 0 or 1, got {metadata}")

    info6, orig6, max6 = safe_xu4_read_verified(fd, XU4_CS_FACE_AUTH, 9)
    if max6 is not None and ir_mode > max6[2]:
        raise RuntimeError(f"Safety abort: ir_mode={ir_mode} > XU4 CS6 GET_MAX[2]={max6[2]}")
    new6 = bytearray(orig6)
    new6[2] = ir_mode
    print(f"XU4 CS6 (info=0x{info6:02x}): CUR=[{hexdump(orig6)}] -> SET=[{hexdump(bytes(new6))}]")
    xu_query(fd, XU4_UNIT, XU4_CS_FACE_AUTH, UVC_SET_CUR, bytes(new6))

    info9, orig9, max9 = safe_xu4_read_verified(fd, XU4_CS_METADATA, 4)
    if max9 is not None:
        max9_val = struct.unpack("<I", max9)[0]
        if metadata > max9_val:
            raise RuntimeError(f"Safety abort: metadata={metadata} > XU4 CS9 GET_MAX={max9_val}")
    new9 = struct.pack("<I", metadata)
    print(f"XU4 CS9 (info=0x{info9:02x}): CUR=[{hexdump(orig9)}] -> SET=[{hexdump(new9)}]")
    xu_query(fd, XU4_UNIT, XU4_CS_METADATA, UVC_SET_CUR, new9)
    return orig6, orig9


def set_grey_format(fd: int, width: int = IR_WIDTH, height: int = IR_HEIGHT) -> V4l2Format:
    fmt = V4l2Format()
    fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE
    fmt.fmt.pix.width = width
    fmt.fmt.pix.height = height
    fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_GREY
    fmt.fmt.pix.field = V4L2_FIELD_NONE
    fcntl.ioctl(fd, VIDIOC_S_FMT, fmt)
    print(
        f"VIDIOC_S_FMT: {fmt.fmt.pix.width}x{fmt.fmt.pix.height} "
        f"fourcc=0x{fmt.fmt.pix.pixelformat:08x} sizeimage={fmt.fmt.pix.sizeimage}"
    )
    return fmt


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("device", nargs="?", help="IR V4L2 node (auto-detected if omitted)")
    ap.add_argument("--count", type=int, default=10, help="Number of frames to capture (default: 10)")
    ap.add_argument("--buffers", type=int, default=4, help="MMAP buffer count (default: 4)")
    ap.add_argument("--ir-mode", type=int, default=2, choices=(0, 1, 2, 3), help="XU4 CS6[2] mode")
    ap.add_argument("--metadata", type=int, default=1, choices=(0, 1), help="XU4 CS9 value")
    ap.add_argument("--no-xu", action="store_true", help="Do not write XU4 controls")
    ap.add_argument("--s-fmt-after-xu", action="store_true", help="Call VIDIOC_S_FMT again after XU4 writes")
    ap.add_argument("--timeout", type=float, default=5.0, help="Capture timeout in seconds (default: 5.0)")
    ap.add_argument("--out-dir", help="Optional directory to save frame_NNNN.pgm files")
    ap.add_argument("--keep-xu", action="store_true", help="Do not restore XU4 CS6/CS9 on exit")
    ap.add_argument(
        "--force-power-on",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Write 'on' to parent USB power/control if writable (default: True)",
    )
    return ap.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.device:
        dev = args.device
        usb_dir = _node_usb_dir(dev)
    else:
        try:
            dev, usb_dir = find_ir_device()
        except (FileNotFoundError, RuntimeError) as e:
            sys.exit(str(e))

    print(f"Using IR device: {dev}" + (f" (usb: {usb_dir})" if usb_dir else ""))

    if args.force_power_on and usb_dir:
        power_path = os.path.join(usb_dir, "power", "control")
        try:
            with open(power_path, "w") as f:
                f.write("on")
            print(f"Set {power_path} = on")
        except OSError:
            pass

    if args.out_dir:
        os.makedirs(args.out_dir, exist_ok=True)

    fd = os.open(dev, os.O_RDWR)
    orig_cs6: Optional[bytes] = None
    orig_cs9: Optional[bytes] = None
    mappings: List[mmap.mmap] = []
    streaming = False
    captured = 0
    total_bytes = 0
    err_buffers = 0
    means: List[float] = []

    try:
        fmt = set_grey_format(fd, IR_WIDTH, IR_HEIGHT)
        width = fmt.fmt.pix.width
        height = fmt.fmt.pix.height

        if not args.no_xu:
            orig_cs6, orig_cs9 = safe_xu4_apply(fd, args.ir_mode, args.metadata)
            if args.s_fmt_after_xu:
                fmt = set_grey_format(fd, width, height)
                width = fmt.fmt.pix.width
                height = fmt.fmt.pix.height

        req = V4l2Requestbuffers(
            count=args.buffers,
            type=V4L2_BUF_TYPE_VIDEO_CAPTURE,
            memory=V4L2_MEMORY_MMAP,
        )
        fcntl.ioctl(fd, VIDIOC_REQBUFS, req)
        if req.count < 1:
            sys.exit("VIDIOC_REQBUFS allocated 0 buffers")

        for i in range(req.count):
            buf = V4l2Buffer(
                index=i,
                type=V4L2_BUF_TYPE_VIDEO_CAPTURE,
                memory=V4L2_MEMORY_MMAP,
            )
            fcntl.ioctl(fd, VIDIOC_QUERYBUF, buf)
            mm = mmap.mmap(
                fd,
                buf.length,
                flags=mmap.MAP_SHARED,
                prot=mmap.PROT_READ | mmap.PROT_WRITE,
                offset=buf.m.offset,
            )
            mappings.append(mm)
            fcntl.ioctl(fd, VIDIOC_QBUF, buf)

        buf_type = ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE)
        fcntl.ioctl(fd, VIDIOC_STREAMON, buf_type)
        streaming = True

        poller = select.poll()
        poller.register(fd, select.POLLIN | select.POLLERR | select.POLLHUP)
        deadline = time.monotonic() + args.timeout

        while captured < args.count:
            rem = deadline - time.monotonic()
            if rem <= 0:
                print(f"Timed out after {args.timeout:.1f}s waiting for frame {captured}")
                break
            events = poller.poll(max(1, int(rem * 1000)))
            if not events:
                continue
            dq = V4l2Buffer(
                type=V4L2_BUF_TYPE_VIDEO_CAPTURE,
                memory=V4L2_MEMORY_MMAP,
            )
            try:
                fcntl.ioctl(fd, VIDIOC_DQBUF, dq)
            except OSError as e:
                if e.errno == errno.EAGAIN:
                    continue
                raise

            is_err = bool(dq.flags & V4L2_BUF_FLAG_ERROR)
            if is_err:
                err_buffers += 1
            data = mappings[dq.index][: dq.bytesused]
            total_bytes += dq.bytesused
            if dq.bytesused > 0:
                mn, mx, avg, nz = frame_stats(data[: width * height])
                means.append(avg)
                print(
                    f"[FRAME {captured:04d}] seq={dq.sequence} bytes={dq.bytesused} "
                    f"err={int(is_err)} min={mn} max={mx} mean={avg:.2f} nonzero={nz}"
                )
                if args.out_dir and dq.bytesused >= width * height:
                    write_pgm(
                        os.path.join(args.out_dir, f"frame_{captured:04d}.pgm"),
                        data[: width * height],
                        width,
                        height,
                    )
                captured += 1
            else:
                print(f"[EMPTY BUF] seq={dq.sequence} bytes=0 err={int(is_err)}")

            fcntl.ioctl(fd, VIDIOC_QBUF, dq)
    finally:
        if streaming:
            try:
                fcntl.ioctl(fd, VIDIOC_STREAMOFF, ctypes.c_int(V4L2_BUF_TYPE_VIDEO_CAPTURE))
            except OSError:
                pass
        for mm in mappings:
            mm.close()
        if not args.keep_xu:
            if orig_cs6 is not None:
                try:
                    xu_query(fd, XU4_UNIT, XU4_CS_FACE_AUTH, UVC_SET_CUR, orig_cs6)
                except OSError as e:
                    print(f"Warning: failed to restore XU4 CS6: {e}", file=sys.stderr)
            if orig_cs9 is not None:
                try:
                    xu_query(fd, XU4_UNIT, XU4_CS_METADATA, UVC_SET_CUR, orig_cs9)
                except OSError as e:
                    print(f"Warning: failed to restore XU4 CS9: {e}", file=sys.stderr)
        os.close(fd)

    print(
        f"Summary: frames={captured} total_bytes={total_bytes} err_buffers={err_buffers}"
    )
    if means:
        even = means[0::2]
        odd = means[1::2]
        even_s = f"{sum(even) / len(even):.2f}" if even else "n/a"
        odd_s = f"{sum(odd) / len(odd):.2f}" if odd else "n/a"
        print(f"Luma means: overall={sum(means) / len(means):.2f} even={even_s} odd={odd_s}")
    return 0 if (captured > 0 and total_bytes > 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
