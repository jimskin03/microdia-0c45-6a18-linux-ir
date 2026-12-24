import ctypes
import errno
import importlib.util
import os
import platform
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
PATCH_PATH = os.path.join(
    REPO_ROOT, "patches", "0001-media-uvcvideo-0c45-6a18-ir-quirks-and-probe.patch"
)


def _load_script(name: str):
    path = os.path.join(SCRIPTS_DIR, f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


usbfs_mod = _load_script("usbfs_ir_stream")
v4l2_mod = _load_script("v4l2_ir_capture")


class TestKernelAbiAlignment(unittest.TestCase):
    """Compile against system kernel headers and compare sizes/ioctls bit-for-bit."""

    def test_usbdevfs_and_v4l2_abi(self):
        c_src = r"""
#include <stdio.h>
#include <stddef.h>
#include <linux/usbdevice_fs.h>
#include <linux/uvcvideo.h>
#include <linux/videodev2.h>

int main(void) {
    printf("sizeof_ctrl=%zu\n", sizeof(struct usbdevfs_ctrltransfer));
    printf("sizeof_setintf=%zu\n", sizeof(struct usbdevfs_setinterface));
    printf("sizeof_ioctl=%zu\n", sizeof(struct usbdevfs_ioctl));
    printf("sizeof_isopkt=%zu\n", sizeof(struct usbdevfs_iso_packet_desc));
    printf("sizeof_urb_hdr=%zu\n", sizeof(struct usbdevfs_urb));
    printf("offset_iso_desc=%zu\n", offsetof(struct usbdevfs_urb, iso_frame_desc));
    printf("USBDEVFS_CONTROL=0x%lx\n", (unsigned long)USBDEVFS_CONTROL);
    printf("USBDEVFS_SETINTERFACE=0x%lx\n", (unsigned long)USBDEVFS_SETINTERFACE);
    printf("USBDEVFS_SUBMITURB=0x%lx\n", (unsigned long)USBDEVFS_SUBMITURB);
    printf("USBDEVFS_DISCARDURB=0x%lx\n", (unsigned long)USBDEVFS_DISCARDURB);
    printf("USBDEVFS_REAPURB=0x%lx\n", (unsigned long)USBDEVFS_REAPURB);
    printf("USBDEVFS_REAPURBNDELAY=0x%lx\n", (unsigned long)USBDEVFS_REAPURBNDELAY);
    printf("USBDEVFS_CLAIMINTERFACE=0x%lx\n", (unsigned long)USBDEVFS_CLAIMINTERFACE);
    printf("USBDEVFS_RELEASEINTERFACE=0x%lx\n", (unsigned long)USBDEVFS_RELEASEINTERFACE);
    printf("USBDEVFS_IOCTL=0x%lx\n", (unsigned long)USBDEVFS_IOCTL);
    printf("USBDEVFS_RESET=0x%lx\n", (unsigned long)USBDEVFS_RESET);
    printf("USBDEVFS_DISCONNECT=0x%lx\n", (unsigned long)USBDEVFS_DISCONNECT);
    printf("USBDEVFS_CONNECT=0x%lx\n", (unsigned long)USBDEVFS_CONNECT);
    printf("USBDEVFS_FORBID_SUSPEND=0x%lx\n", (unsigned long)USBDEVFS_FORBID_SUSPEND);
    printf("sizeof_xu=%zu\n", sizeof(struct uvc_xu_control_query));
    printf("UVCIOC_CTRL_QUERY=0x%lx\n", (unsigned long)UVCIOC_CTRL_QUERY);
    printf("sizeof_fmtdesc=%zu\n", sizeof(struct v4l2_fmtdesc));
    printf("sizeof_pixfmt=%zu\n", sizeof(struct v4l2_pix_format));
    printf("sizeof_fmt=%zu\n", sizeof(struct v4l2_format));
    printf("offset_fmt=%zu\n", offsetof(struct v4l2_format, fmt));
    printf("sizeof_reqbufs=%zu\n", sizeof(struct v4l2_requestbuffers));
    printf("sizeof_buf=%zu\n", sizeof(struct v4l2_buffer));
    printf("offset_buf_m=%zu\n", offsetof(struct v4l2_buffer, m));
    printf("offset_buf_ts=%zu\n", offsetof(struct v4l2_buffer, timestamp));
    printf("VIDIOC_ENUM_FMT=0x%lx\n", (unsigned long)VIDIOC_ENUM_FMT);
    printf("VIDIOC_G_FMT=0x%lx\n", (unsigned long)VIDIOC_G_FMT);
    printf("VIDIOC_S_FMT=0x%lx\n", (unsigned long)VIDIOC_S_FMT);
    printf("VIDIOC_REQBUFS=0x%lx\n", (unsigned long)VIDIOC_REQBUFS);
    printf("VIDIOC_QUERYBUF=0x%lx\n", (unsigned long)VIDIOC_QUERYBUF);
    printf("VIDIOC_QBUF=0x%lx\n", (unsigned long)VIDIOC_QBUF);
    printf("VIDIOC_DQBUF=0x%lx\n", (unsigned long)VIDIOC_DQBUF);
    printf("VIDIOC_STREAMON=0x%lx\n", (unsigned long)VIDIOC_STREAMON);
    printf("VIDIOC_STREAMOFF=0x%lx\n", (unsigned long)VIDIOC_STREAMOFF);
    return 0;
}
"""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "abi.c")
            exe = os.path.join(td, "abi")
            with open(src, "w") as f:
                f.write(c_src)
            subprocess.run(["gcc", "-Wall", "-Wextra", src, "-o", exe], check=True)
            out = subprocess.check_output([exe], text=True)

        kv = {}
        for line in out.strip().splitlines():
            k, v = line.split("=", 1)
            kv[k] = int(v, 0)

        self.assertEqual(ctypes.sizeof(usbfs_mod.UsbdevfsCtrlTransfer), kv["sizeof_ctrl"])
        self.assertEqual(ctypes.sizeof(usbfs_mod.UsbdevfsSetInterface), kv["sizeof_setintf"])
        self.assertEqual(ctypes.sizeof(usbfs_mod.UsbdevfsIoctl), kv["sizeof_ioctl"])
        self.assertEqual(ctypes.sizeof(usbfs_mod.UsbdevfsIsoPacketDesc), kv["sizeof_isopkt"])
        self.assertEqual(ctypes.sizeof(usbfs_mod.UsbdevfsUrbHeader), kv["sizeof_urb_hdr"])
        urb32 = usbfs_mod.make_iso_urb_type(32)
        self.assertEqual(urb32.iso_frame_desc.offset, kv["offset_iso_desc"])
        self.assertEqual(ctypes.sizeof(urb32), kv["sizeof_urb_hdr"] + 32 * kv["sizeof_isopkt"])

        self.assertEqual(usbfs_mod.USBDEVFS_CONTROL, kv["USBDEVFS_CONTROL"])
        self.assertEqual(usbfs_mod.USBDEVFS_SETINTERFACE, kv["USBDEVFS_SETINTERFACE"])
        self.assertEqual(usbfs_mod.USBDEVFS_SUBMITURB, kv["USBDEVFS_SUBMITURB"])
        if platform.machine() == "x86_64":
            self.assertEqual(usbfs_mod.USBDEVFS_SUBMITURB, 0x8038550A)
        self.assertEqual(usbfs_mod.USBDEVFS_DISCARDURB, kv["USBDEVFS_DISCARDURB"])
        self.assertEqual(usbfs_mod.USBDEVFS_REAPURB, kv["USBDEVFS_REAPURB"])
        self.assertEqual(usbfs_mod.USBDEVFS_REAPURBNDELAY, kv["USBDEVFS_REAPURBNDELAY"])
        self.assertEqual(usbfs_mod.USBDEVFS_CLAIMINTERFACE, kv["USBDEVFS_CLAIMINTERFACE"])
        self.assertEqual(usbfs_mod.USBDEVFS_RELEASEINTERFACE, kv["USBDEVFS_RELEASEINTERFACE"])
        self.assertEqual(usbfs_mod.USBDEVFS_IOCTL, kv["USBDEVFS_IOCTL"])
        self.assertEqual(usbfs_mod.USBDEVFS_RESET, kv["USBDEVFS_RESET"])
        self.assertEqual(usbfs_mod.USBDEVFS_DISCONNECT, kv["USBDEVFS_DISCONNECT"])
        self.assertEqual(usbfs_mod.USBDEVFS_CONNECT, kv["USBDEVFS_CONNECT"])
        self.assertEqual(usbfs_mod.USBDEVFS_FORBID_SUSPEND, kv["USBDEVFS_FORBID_SUSPEND"])

        self.assertEqual(ctypes.sizeof(v4l2_mod.UvcXuControlQuery), kv["sizeof_xu"])
        self.assertEqual(v4l2_mod.UVCIOC_CTRL_QUERY, kv["UVCIOC_CTRL_QUERY"])
        self.assertEqual(ctypes.sizeof(v4l2_mod.V4l2Fmtdesc), kv["sizeof_fmtdesc"])
        self.assertEqual(ctypes.sizeof(v4l2_mod.V4l2PixFormat), kv["sizeof_pixfmt"])
        self.assertEqual(ctypes.sizeof(v4l2_mod.V4l2Format), kv["sizeof_fmt"])
        self.assertEqual(v4l2_mod.V4l2Format.fmt.offset, kv["offset_fmt"])
        self.assertEqual(ctypes.sizeof(usbfs_mod.V4l2Format), kv["sizeof_fmt"])
        self.assertEqual(usbfs_mod.V4l2Format.fmt.offset, kv["offset_fmt"])
        self.assertEqual(ctypes.sizeof(v4l2_mod.V4l2Requestbuffers), kv["sizeof_reqbufs"])
        self.assertEqual(ctypes.sizeof(v4l2_mod.V4l2Buffer), kv["sizeof_buf"])
        self.assertEqual(v4l2_mod.V4l2Buffer.timestamp.offset, kv["offset_buf_ts"])
        self.assertEqual(v4l2_mod.V4l2Buffer.m.offset, kv["offset_buf_m"])
        self.assertEqual(v4l2_mod.VIDIOC_ENUM_FMT, kv["VIDIOC_ENUM_FMT"])
        self.assertEqual(v4l2_mod.VIDIOC_G_FMT, kv["VIDIOC_G_FMT"])
        self.assertEqual(v4l2_mod.VIDIOC_S_FMT, kv["VIDIOC_S_FMT"])
        self.assertEqual(usbfs_mod.VIDIOC_S_FMT, kv["VIDIOC_S_FMT"])
        self.assertEqual(v4l2_mod.VIDIOC_REQBUFS, kv["VIDIOC_REQBUFS"])
        self.assertEqual(v4l2_mod.VIDIOC_QUERYBUF, kv["VIDIOC_QUERYBUF"])
        self.assertEqual(v4l2_mod.VIDIOC_QBUF, kv["VIDIOC_QBUF"])
        self.assertEqual(v4l2_mod.VIDIOC_DQBUF, kv["VIDIOC_DQBUF"])
        self.assertEqual(v4l2_mod.VIDIOC_STREAMON, kv["VIDIOC_STREAMON"])
        self.assertEqual(v4l2_mod.VIDIOC_STREAMOFF, kv["VIDIOC_STREAMOFF"])


class TestUvcStreamingControl(unittest.TestCase):
    def test_pack_unpack_roundtrip(self):
        ctrl = usbfs_mod.UvcStreamingControl(
            bmHint=1,
            bFormatIndex=1,
            bFrameIndex=1,
            dwFrameInterval=333333,
            wKeyFrameRate=0,
            wPFrameRate=0,
            wCompQuality=0,
            wCompWindowSize=0,
            wDelay=12,
            dwMaxVideoFrameSize=230400,
            dwMaxPayloadTransferSize=1280,
        )
        raw = ctrl.pack()
        self.assertEqual(len(raw), 26)
        unpacked = usbfs_mod.UvcStreamingControl.unpack(raw)
        self.assertEqual(unpacked, ctrl)

    def test_unpack_rejects_bad_length(self):
        with self.assertRaises(ValueError):
            usbfs_mod.UvcStreamingControl.unpack(b"\x00" * 25)


class TestUvcFrameAssembler(unittest.TestCase):
    def _hdr(self, info: int) -> bytes:
        return bytes([12, info]) + b"\x00" * 10

    def test_all_eproto_packets(self):
        asm = usbfs_mod.UvcFrameAssembler()
        for _ in range(100):
            self.assertIsNone(asm.feed_packet(-errno.EPROTO, b""))
        self.assertEqual(asm.total_packets, 100)
        self.assertEqual(asm.eproto_packets, 100)
        self.assertEqual(asm.ok_packets, 0)
        self.assertEqual(asm.completed_frame_count, 0)

    def test_idle_0c8c_0c8d_headers_are_not_errors(self):
        asm = usbfs_mod.UvcFrameAssembler()
        for i in range(50):
            hdr = self._hdr(0x8C if i % 2 == 0 else 0x8D)
            self.assertIsNone(asm.feed_packet(0, hdr))
        self.assertEqual(asm.ok_packets, 50)
        self.assertEqual(asm.header_only_packets, 50)
        self.assertEqual(asm.uvc_err_header_packets, 0)
        self.assertEqual(asm.payload_bytes, 0)
        self.assertEqual(asm.completed_frame_count, 0)
        self.assertIn(self._hdr(0x8C), asm.sample_headers)
        self.assertIn(self._hdr(0x8D), asm.sample_headers)

    def test_uvc_err_header_0ccc_counted_and_taints_frame(self):
        asm = usbfs_mod.UvcFrameAssembler()
        # Start valid frame with 1000 bytes
        self.assertIsNone(asm.feed_packet(0, self._hdr(0x8C) + b"\x55" * 1000))
        # Error header mid-frame
        self.assertIsNone(asm.feed_packet(0, self._hdr(0xCC)))
        # Fill rest up to 230,400 bytes and send EOF — must not emit tainted frame
        self.assertIsNone(asm.feed_packet(0, self._hdr(0x8E) + b"\x55" * (230400 - 1000)))
        self.assertEqual(asm.uvc_err_header_packets, 1)
        self.assertEqual(asm.completed_frame_count, 0)
        self.assertEqual(asm.partial_frames, 1)

    def test_alternating_lit_unlit_frames_and_pgm_output(self):
        asm = usbfs_mod.UvcFrameAssembler()
        frames = []
        values = [100, 10, 120, 20]
        for idx, val in enumerate(values):
            fid = idx & 1
            payload = bytes([val]) * usbfs_mod.IR_FRAME_BYTES
            chunk_size = 1268  # 1280 - 12-byte header
            pos = 0
            while pos < len(payload):
                end = min(pos + chunk_size, len(payload))
                is_last = end == len(payload)
                info = 0x8C | fid | (0x02 if is_last else 0x00)
                f = asm.feed_packet(0, self._hdr(info) + payload[pos:end])
                if f is not None:
                    frames.append(f)
                pos = end

        self.assertEqual(len(frames), 4)
        self.assertEqual(asm.completed_frame_count, 4)
        even_mean, odd_mean = asm.parity_means()
        self.assertAlmostEqual(even_mean, 110.0)
        self.assertAlmostEqual(odd_mean, 15.0)

        with tempfile.TemporaryDirectory() as td:
            pgm = os.path.join(td, "frame_0000.pgm")
            usbfs_mod.write_pgm(pgm, frames[0].pixels)
            with open(pgm, "rb") as f:
                data = f.read()
            expected_hdr = b"P5\n640 360\n255\n"
            self.assertTrue(data.startswith(expected_hdr))
            self.assertEqual(len(data), len(expected_hdr) + usbfs_mod.IR_FRAME_BYTES)

    def test_frame_with_trailing_msxu_metadata(self):
        asm = usbfs_mod.UvcFrameAssembler()
        pixels = bytes([42]) * usbfs_mod.IR_FRAME_BYTES
        meta = bytes([0xAA]) * 1024
        full = pixels + meta
        chunk = 1268
        emitted = []
        pos = 0
        while pos < len(full):
            end = min(pos + chunk, len(full))
            info = 0x8C | (0x02 if end == len(full) else 0x00)
            f = asm.feed_packet(0, self._hdr(info) + full[pos:end])
            if f is not None:
                emitted.append(f)
            pos = end

        self.assertEqual(len(emitted), 1)
        self.assertEqual(len(emitted[0].pixels), usbfs_mod.IR_FRAME_BYTES)
        self.assertEqual(emitted[0].pixels, pixels)
        self.assertEqual(emitted[0].metadata, meta)


class TestRepoArtifacts(unittest.TestCase):
    def test_shell_scripts_syntax(self):
        for rel in ("scripts/repro_ir_capture.sh", "scripts/test_uvc_quirks.sh"):
            subprocess.run(["bash", "-n", os.path.join(REPO_ROOT, rel)], check=True)

    def test_python_cli_help(self):
        for rel in (
            "scripts/probe_xu4.py",
            "scripts/usbfs_ir_stream.py",
            "scripts/v4l2_ir_capture.py",
        ):
            res = subprocess.run(
                [sys.executable, os.path.join(REPO_ROOT, rel), "--help"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("usage:", res.stdout.lower())

    def test_reference_patch_format_and_hunks(self):
        self.assertTrue(os.path.isfile(PATCH_PATH))
        with open(PATCH_PATH, "r") as f:
            text = f.read()
        self.assertIn("0x0c45, 0x6a18", text)
        self.assertIn("UVC_QUIRK_DISABLE_AUTOSUSPEND", text)
        self.assertIn("UVC_QUIRK_PROBE_DEF", text)
        self.assertIn("UVC_QUIRK_PROBE_MINMAX", text)
        self.assertIn("UVC_QUIRK_MSXU_META", text)
        self.assertIn("uvc_probe_video", text)
        # Verify git apply parses the patch cleanly with exact hunk counts.
        res = subprocess.run(
            ["git", "apply", "--stat", PATCH_PATH],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("uvc_driver.c", res.stdout)
        self.assertIn("uvc_video.c", res.stdout)


if __name__ == "__main__":
    unittest.main()
