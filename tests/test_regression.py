"""Regression tests for boundary bugs uncovered during adversarial Gate 2 review."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
