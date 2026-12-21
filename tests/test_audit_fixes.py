"""Targeted reproduction & regression tests for the audit bug-fix pass."""

from __future__ import annotations

import hashlib
import math
import os
import random
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GLASSRAID_PY = os.path.join(REPO_ROOT, "glassraid.py")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import glassraid  # noqa: E402


def _cli(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, GLASSRAID_PY, *args],
        capture_output=True,
        check=False,
    )


class TestBug1PaxLongNames(unittest.TestCase):
    """Bug 1 & 4: long filenames (>100 bytes) pack and unpack cleanly via PAX_FORMAT."""

    def test_long_filename_and_nested_path_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            long_name = ("a" * 120) + ".txt"
            with open(os.path.join(src, long_name), "wb") as fh:
                fh.write(b"long-name-payload")

            nested = os.path.join(src, "d" * 60, "e" * 60)
            os.makedirs(nested)
            nested_name = ("f" * 60) + ".bin"
            with open(os.path.join(nested, nested_name), "wb") as fh:
                fh.write(b"nested-payload")

            packed = glassraid.pack_dir(src)
            out = os.path.join(tmp, "out")
            glassraid.unpack_bytes(packed, out)
            with open(os.path.join(out, long_name), "rb") as fh:
                self.assertEqual(fh.read(), b"long-name-payload")
            with open(os.path.join(out, "d" * 60, "e" * 60, nested_name), "rb") as fh:
                self.assertEqual(fh.read(), b"nested-payload")

    def test_long_name_near_64mb_never_creates_unpackable_archive(self) -> None:
        # 512 (PAX hdr) + 512 (PAX data) + 512 (file hdr) + 67101184 (file) + 1024 (EOF)
        # = 67103744 -> padded to 10240-byte records = 67112960 > 64 MiB (67108864).
        file_size = 67101184
        long_name = ("z" * 120) + ".bin"
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            fpath = os.path.join(src, long_name)
            with open(fpath, "wb") as fh:
                fh.seek(file_size - 1)
                fh.write(b"\x00")
            try:
                packed = glassraid.pack_dir(src)
            except glassraid.GlassRAIDError:
                return
            out = os.path.join(tmp, "out")
            glassraid.unpack_bytes(packed, out)
            self.assertEqual(os.path.getsize(os.path.join(out, long_name)), file_size)

    def test_tar_error_reports_failing_filename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            bad = "problem_entry.txt"
            with open(os.path.join(src, bad), "wb") as fh:
                fh.write(b"x")
            with mock.patch.object(tarfile.TarFile, "addfile", side_effect=ValueError("boom")):
                with self.assertRaises(glassraid.GlassRAIDError) as ctx:
                    glassraid.pack_dir(src)
            self.assertIn(bad, str(ctx.exception))


class TestBug2And3PackTargetGuards(unittest.TestCase):
    """Bug 2: pack refuses existing output. Bug 3: pack refuses writing inside src_dir."""

    def test_pack_refuses_to_overwrite_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            with open(os.path.join(src, "a.txt"), "wb") as fh:
                fh.write(b"hello")
            target = os.path.join(tmp, "exists.png")
            with open(target, "wb") as fh:
                fh.write(b"KEEP_ME")
            proc = _cli("pack", src, target)
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotIn(b"Traceback", proc.stderr)
            with open(target, "rb") as fh:
                self.assertEqual(fh.read(), b"KEEP_ME")

    def test_pack_refuses_output_inside_source_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(os.path.join(src, "sub"))
            with open(os.path.join(src, "a.txt"), "wb") as fh:
                fh.write(b"hello")
            for name, dest in (("out.png", src), ("out2", os.path.join(src, "sub"))):
                with self.subTest(name=name, dest=dest):
                    proc = _cli("pack", src, name, dest)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertNotIn(b"Traceback", proc.stderr)
                    self.assertFalse(os.path.lexists(os.path.join(dest, name if name.endswith(".png") else name + ".png")))


class TestBug5PngHeightCap(unittest.TestCase):
    """Bug 5: tiny PNG declaring millions of rows is rejected in IHDR before allocation."""

    def test_tiny_png_with_huge_height_rejected_immediately(self) -> None:
        ihdr = struct.pack(">IIBBBBB", 1, 10_000_000, 8, 0, 0, 0, 0)
        idat = zlib.compress(b"\x00" * 32)
        png = (
            glassraid.PNG_SIG
            + glassraid._png_chunk(b"IHDR", ihdr)
            + glassraid._png_chunk(b"IDAT", idat)
            + glassraid._png_chunk(b"IEND", b"")
        )
        with self.assertRaisesRegex(glassraid.GlassRAIDError, "bad PNG IHDR"):
            glassraid.decode_png(png)


class TestHeaderFlipFsyncAndSamefile(unittest.TestCase):
    """Bug 6 (fsync), Bug 7 (sig/IHDR recovery), and case/symlink-safe pack guard."""

    def test_every_single_byte_flip_in_cartridge_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            with open(os.path.join(src, "a.bin"), "wb") as fh:
                fh.write(random.Random(7).randbytes(4000))
            orig = glassraid.pack_dir(src)
            cart = glassraid.seal(orig)
            for idx in range(len(cart)):
                mut = bytearray(cart)
                mut[idx] ^= 0x01
                with self.subTest(byte_index=idx):
                    self.assertEqual(glassraid.open_cartridge(bytes(mut)), orig)
            # Stripping the entire PNG signature + IHDR + IDAT header (first 40 bytes) still recovers.
            self.assertEqual(glassraid.open_cartridge(cart[40:]), orig)

    def test_forged_header_flood_stays_linear(self) -> None:
        import time

        fake_hdr = struct.pack(">4sBBBBI", b"GRD1", 0, 178, 77, 0, 8_000_000) + b"\x00\x00\x00\x00"
        flood = b"BADPNG!!" + fake_hdr * 40000
        t0 = time.perf_counter()
        with self.assertRaises(glassraid.GlassRAIDError):
            glassraid.decode_png(flood)
        self.assertLess(time.perf_counter() - t0, 1.0)

    def test_atomic_io_calls_fsync_before_replace(self) -> None:
        events: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace

        def _spy_fsync(fd: int) -> None:
            events.append("fsync")
            real_fsync(fd)

        def _spy_replace(src: str, dst: str) -> None:
            events.append("replace")
            real_replace(src, dst)

        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "durable.bin")
            with mock.patch("os.fsync", side_effect=_spy_fsync), \
                    mock.patch("os.replace", side_effect=_spy_replace):
                glassraid._io(target, b"x" * 100000, atomic=True)
            self.assertEqual(events, ["fsync", "replace"])
            with open(target, "rb") as fh:
                self.assertEqual(fh.read(), b"x" * 100000)

    def test_pack_refuses_nested_missing_subdir_and_samefile_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            with open(os.path.join(src, "a.txt"), "wb") as fh:
                fh.write(b"hello")
            nested_missing = os.path.join(src, "newdir", "out.png")
            proc = _cli("pack", src, nested_missing)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b"output inside source folder", proc.stderr)
            self.assertFalse(os.path.lexists(nested_missing))

            # Simulate APFS/NTFS case difference by mocking os.path.samefile on the matching dir.
            real_samefile = os.path.samefile

            def _case_samefile(a: str, b: str) -> bool:
                return a.lower() == b.lower() or real_samefile(a, b)

            import io as _io_mod

            buf = _io_mod.StringIO()
            case_out = os.path.join(tmp, "SRC", "out.png")
            with mock.patch("os.path.samefile", side_effect=_case_samefile), \
                    mock.patch("os.path.exists", side_effect=lambda p: True if p.endswith(("SRC", "src")) else os.path.lexists(p)), \
                    mock.patch("sys.stderr", buf):
                self.assertEqual(glassraid.main(["pack", src, case_out]), 1)
            self.assertIn("output inside source folder", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
