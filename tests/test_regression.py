"""Regression tests for boundary bugs uncovered during adversarial Gate 2 review."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import glassraid

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GLASSRAID_PY = os.path.join(REPO_ROOT, "glassraid.py")


def _run_cli(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, GLASSRAID_PY, *args],
        capture_output=True,
        check=False,
    )


class TestNear64MBTarPaddingRegression(unittest.TestCase):
    """Ensure tar 10 KiB record padding near 64 MiB never produces an unpackable cartridge."""

    def test_tar_record_padding_near_64mb_never_creates_unpackable_cartridge(self) -> None:
        # 512 (tar header) + 67101696 (file) + 1024 (EOF) = 67103232 <= 64 MiB (67108864),
        # but tarfile pads to RECORDSIZE (10240): 6554 * 10240 = 67112960 > 64 MiB.
        # Either pack must reject cleanly without creating the PNG, or unpack must succeed.
        file_size = 67101696
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src_64mb_pad")
            os.makedirs(src)
            fpath = os.path.join(src, "zeros.bin")
            with open(fpath, "wb") as fh:
                fh.seek(file_size - 1)
                fh.write(b"\x00")

            cart_png = os.path.join(tmp, "cart.png")
            pack_proc = _run_cli("pack", src, cart_png)
            self.assertTrue(pack_proc.stderr.isascii())
            self.assertNotIn(b"Traceback", pack_proc.stderr)

            if pack_proc.returncode != 0:
                self.assertFalse(
                    os.path.lexists(cart_png),
                    "rejected pack must not create output PNG",
                )
            else:
                out_dir = os.path.join(tmp, "out")
                unpack_proc = _run_cli("unpack", cart_png, out_dir)
                self.assertEqual(
                    unpack_proc.returncode,
                    0,
                    f"pack succeeded for {file_size}-byte file, but unpack failed: "
                    f"{unpack_proc.stderr.decode('ascii', 'replace')}",
                )
                self.assertEqual(os.path.getsize(os.path.join(out_dir, "zeros.bin")), file_size)

    def test_67101184_bytes_exact_10k_record_boundary_round_trips(self) -> None:
        # 512 + 67101184 + 1024 = 67102720 == 6553 * 10240 <= 67108864 (64 MiB).
        file_size = 67101184
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src_64mb_fit")
            os.makedirs(src)
            fpath = os.path.join(src, "zeros.bin")
            with open(fpath, "wb") as fh:
                fh.seek(file_size - 1)
                fh.write(b"\x00")

            cart_png = os.path.join(tmp, "cart.png")
            pack_proc = _run_cli("pack", src, cart_png)
            self.assertEqual(pack_proc.returncode, 0, pack_proc.stderr)

            out_dir = os.path.join(tmp, "out")
            unpack_proc = _run_cli("unpack", cart_png, out_dir)
            self.assertEqual(unpack_proc.returncode, 0, unpack_proc.stderr)
            self.assertEqual(os.path.getsize(os.path.join(out_dir, "zeros.bin")), file_size)


class TestAuditFixesRegression(unittest.TestCase):
    """Regression tests for pack/unpack symmetry, duplicate-idx voting, info, and IEND checks."""

    def test_pack_rejects_more_than_max_members(self) -> None:
        fake_names = [f"f{i}.txt" for i in range(glassraid.MAX_MEMBERS + 1)]
        fake_st = os.stat_result((0o100644, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch("os.walk", return_value=[(tmp, [], fake_names)]),
                mock.patch("os.lstat", return_value=fake_st),
                mock.patch("glassraid._io", return_value=b""),
            ):
                with self.assertRaisesRegex(glassraid.GlassRAIDError, "too many entries"):
                    glassraid.pack_dir(tmp)

    def test_pack_rejects_top_level_colon_name(self) -> None:
        fake_st = os.stat_result((0o100644, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch("os.walk", return_value=[(tmp, [], ["foo:bar.txt"])]),
                mock.patch("os.lstat", return_value=fake_st),
                mock.patch("glassraid._io", return_value=b"x"),
            ):
                with self.assertRaisesRegex(glassraid.GlassRAIDError, "unsupported file name"):
                    glassraid.pack_dir(tmp)

    def test_unframe_rows_duplicate_idx_cannot_skew_majority_vote(self) -> None:
        good_payload = [bytes([i]) * 16 for i in range(glassraid.N)]
        good_rows = glassraid.frame_rows(good_payload, glassraid.K, glassraid.M, 16 * glassraid.K)
        bogus_row = glassraid.frame_rows([b"Z" * 16] * 10, 5, 5, 80)[0]
        k, m, slen, shards = glassraid.unframe_rows(good_rows + [bogus_row] * 300)
        self.assertEqual((k, m, slen), (glassraid.K, glassraid.M, 16 * glassraid.K))
        self.assertEqual(shards, good_payload)

    def test_info_reports_unrecoverable_when_stream_len_out_of_bounds(self) -> None:
        for bad_slen in (10, glassraid.MAX_PACKED_BYTES + 33):
            payload = [b"\x00" * max(1, (bad_slen + glassraid.K - 1) // glassraid.K)] * glassraid.N
            png = glassraid.encode_png(glassraid.frame_rows(payload, glassraid.K, glassraid.M, bad_slen))
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "bad_slen.png")
                with open(path, "wb") as fh:
                    fh.write(png)
                proc = _run_cli("info", path)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(b"recoverable: no", proc.stdout)

    def test_decode_png_rejects_trailing_bytes_and_nonempty_iend(self) -> None:
        png = glassraid.encode_png([b"\x01\x02\x03"])
        with self.assertRaisesRegex(glassraid.GlassRAIDError, "invalid IEND chunk"):
            glassraid.decode_png(png + b"\x00")
        nonempty_iend = png[:-12] + glassraid._png_chunk(b"IEND", b"x")
        with self.assertRaisesRegex(glassraid.GlassRAIDError, "invalid IEND chunk"):
            glassraid.decode_png(nonempty_iend)


if __name__ == "__main__":
    unittest.main()
