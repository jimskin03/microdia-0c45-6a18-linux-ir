#!/usr/bin/env python3
"""Read-only inspection of UVC Extension Unit 4 on the Microdia 0c45:6a18 camera.

This script only issues GET_* requests (GET_LEN, GET_INFO, GET_CUR, GET_MIN,
GET_MAX, GET_RES, GET_DEF). It never sends SET_CUR, so it cannot change any
camera state.

Usage:
    python3 scripts/probe_xu4.py                 # auto-detect a /dev/video* node of 0c45:6a18
    python3 scripts/probe_xu4.py /dev/video2
    python3 scripts/probe_xu4.py --unit 4 --selectors 1-16
"""
import argparse
import ctypes
import fcntl
import glob
import os
import sys

VID_PID = ("0c45", "6a18")

UVC_GET_CUR = 0x81
UVC_GET_MIN = 0x82
UVC_GET_MAX = 0x83
UVC_GET_RES = 0x84
UVC_GET_LEN = 0x85
UVC_GET_INFO = 0x86
UVC_GET_DEF = 0x87


class UvcXuControlQuery(ctypes.Structure):
    _fields_ = [
        ("unit", ctypes.c_uint8),
        ("selector", ctypes.c_uint8),
        ("query", ctypes.c_uint8),
        ("size", ctypes.c_uint16),
        ("data", ctypes.POINTER(ctypes.c_uint8)),
    ]


def _ioc(direction, typ, nr, size):
    return (direction << 30) | (size << 16) | (ord(typ) << 8) | nr


# UVCIOC_CTRL_QUERY = _IOWR('u', 0x21, struct uvc_xu_control_query)
UVCIOC_CTRL_QUERY = _ioc(3, "u", 0x21, ctypes.sizeof(UvcXuControlQuery))


def query(fd, unit, selector, req, size):
    buf = (ctypes.c_uint8 * size)()
    q = UvcXuControlQuery(unit, selector, req, size,
                          ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8)))
    fcntl.ioctl(fd, UVCIOC_CTRL_QUERY, q)
    return bytes(buf)


def find_devices():
    found = []
    for node in sorted(glob.glob("/dev/video*")):
        name = os.path.basename(node)
        p = os.path.realpath(f"/sys/class/video4linux/{name}/device")
        for _ in range(5):
            try:
                with open(os.path.join(p, "idVendor")) as f:
                    vid = f.read().strip()
                with open(os.path.join(p, "idProduct")) as f:
                    pid = f.read().strip()
                if (vid, pid) == VID_PID:
                    found.append(node)
                break
            except OSError:
                p = os.path.dirname(p)
    return found


def hexdump(b):
    return " ".join(f"{x:02x}" for x in b)


def parse_selectors(spec):
    out = []
    for part in spec.split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("device", nargs="?",
                    help="V4L2 node (default: first node of 0c45:6a18)")
    ap.add_argument("--unit", type=int, default=4,
                    help="Extension Unit ID (default: 4)")
    ap.add_argument("--selectors", default="1-16",
                    help="Selectors to probe, e.g. 1-16 or 6,9")
    args = ap.parse_args()

    dev = args.device
    if not dev:
        devs = find_devices()
        if not devs:
            sys.exit("No /dev/video* node belonging to 0c45:6a18 found; pass a device path.")
        dev = devs[0]
        print(f"Using {dev} (0c45:6a18 nodes: {', '.join(devs)})")

    print("Read-only probe: only GET_* requests are sent, no SET_CUR.")
    fd = os.open(dev, os.O_RDWR)
    try:
        for sel in parse_selectors(args.selectors):
            try:
                raw = query(fd, args.unit, sel, UVC_GET_LEN, 2)
            except OSError as e:
                print(f"Unit {args.unit} Selector {sel:2d}: not present / GET_LEN failed ({e.strerror})")
                continue
            length = raw[0] | (raw[1] << 8)
            if length == 0 or length > 1024:
                print(f"Unit {args.unit} Selector {sel:2d}: unexpected LEN={length}")
                continue
            line = [f"Unit {args.unit} Selector {sel:2d}: LEN={length}"]
            try:
                info = query(fd, args.unit, sel, UVC_GET_INFO, 1)[0]
                caps = []
                if info & 0x01:
                    caps.append("GET")
                if info & 0x02:
                    caps.append("SET")
                line.append(f"INFO=0x{info:02x} ({'/'.join(caps) or 'none'}"
                            f"{', disabled' if info & 0x04 else ''})")
            except OSError:
                line.append("INFO=?")
            print("  ".join(line))
            for label, req in (("CUR", UVC_GET_CUR), ("MIN", UVC_GET_MIN),
                               ("MAX", UVC_GET_MAX), ("RES", UVC_GET_RES),
                               ("DEF", UVC_GET_DEF)):
                try:
                    print(f"    {label} = {hexdump(query(fd, args.unit, sel, req, length))}")
                except OSError as e:
                    print(f"    {label} = <{e.strerror}>")
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
