"""Regression tests for boundary bugs uncovered during adversarial Gate 2 review."""

from __future__ import annotations

import hashlib
import io
import math
import os
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zlib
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
            with mock.patch("os.walk", return_value=[(tmp, [], fake_names)]), \
                    mock.patch("os.lstat", return_value=fake_st), \
                    mock.patch("glassraid._io", return_value=b""):
                with self.assertRaisesRegex(glassraid.GlassRAIDError, "too many entries"):
                    glassraid.pack_dir(tmp)

    def test_pack_rejects_top_level_colon_name(self) -> None:
        fake_st = os.stat_result((0o100644, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("os.walk", return_value=[(tmp, [], ["foo:bar.txt"])]), \
                    mock.patch("os.lstat", return_value=fake_st), \
                    mock.patch("glassraid._io", return_value=b"x"):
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

    def test_decode_png_tolerates_trailing_bytes_after_iend(self) -> None:
        png = glassraid.encode_png([b"\x01\x02\x03"])
        for blob in (png + b"\n", png + bytes(16), png[:-12] + glassraid._png_chunk(b"IEND", b"x")):
            self.assertEqual(glassraid.decode_png(blob), glassraid.decode_png(png))

    def test_pack_rejects_file_changing_size_mid_pack(self) -> None:
        fake_st = os.stat_result((0o100644, 0, 0, 1, 0, 0, 4, 0, 0, 0))
        with tempfile.TemporaryDirectory() as tmp:
            for data in (b"12345", b"123"):
                with self.subTest(read_len=len(data)):
                    with mock.patch("os.walk", return_value=[(tmp, [], ["changed.bin"])]), \
                            mock.patch("os.lstat", return_value=fake_st), \
                            mock.patch("glassraid._io", return_value=data):
                        with self.assertRaisesRegex(glassraid.GlassRAIDError, "file changed while packing"):
                            glassraid.pack_dir(tmp)

            # Real file growing from 4 bytes to 100 KB must be read bounded to st_size + 1 bytes.
            grow = os.path.join(tmp, "grow.bin")
            with open(grow, "wb") as fh:
                fh.write(b"A" * 100000)
            real_lstat = os.lstat
            real_open = open
            read_args: list[tuple[int, int]] = []

            def _fake_lstat(path: str) -> os.stat_result:
                st = real_lstat(path)
                if path == grow:
                    return os.stat_result(
                        (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid,
                         4, st.st_atime, st.st_mtime, st.st_ctime)
                    )
                return st

            class _SpyFile:
                def __init__(self, fh):
                    self._fh = fh

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return self._fh.__exit__(*exc)

                def read(self, n: int = -1) -> bytes:
                    chunk = self._fh.read(n)
                    read_args.append((n, len(chunk)))
                    return chunk

            with mock.patch("os.lstat", side_effect=_fake_lstat), \
                    mock.patch("builtins.open", side_effect=lambda p, *a, **kw: _SpyFile(real_open(p, *a, **kw))):
                with self.assertRaisesRegex(glassraid.GlassRAIDError, "file changed while packing"):
                    glassraid.pack_dir(tmp)
            self.assertEqual(read_args, [(5, 5)])

    def test_cmd_info_counts_empty_payload_shards_in_health_bar(self) -> None:
        rows = []
        for idx in (0, 1):
            hdr = struct.pack(">4sBBBBI", glassraid.MAGIC, idx, 1, 1, 0, 0)
            rows.append(hdr + struct.pack(">I", glassraid._crc(hdr, b"")))
        png = glassraid.encode_png(rows)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "empty_shard.png")
            with open(path, "wb") as fh:
                fh.write(png)
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                glassraid.cmd_info(type("Args", (), {"cartridge": path})())
            self.assertIn("rows: 2/2 good, 0 bad", out.getvalue())
            self.assertIn("plate:  [#]", out.getvalue())

    def test_forged_bad_slen_rejected_before_rs_decode_and_in_info(self) -> None:
        for bad_slen in (32, glassraid.MAX_PACKED_BYTES + 33):
            with self.subTest(slen=bad_slen):
                shard_len = math.ceil(bad_slen / glassraid.K)
                shards = [b"\x00" * shard_len for _ in range(glassraid.N)]
                png = glassraid.encode_png(glassraid.frame_rows(shards, glassraid.K, glassraid.M, bad_slen))
                with mock.patch.object(glassraid.RSCodec, "decode", side_effect=AssertionError("RS decode called")):
                    with self.assertRaisesRegex(glassraid.GlassRAIDError, "bad stream length"):
                        glassraid.open_cartridge(png)
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, "forged.png")
                    with open(path, "wb") as fh:
                        fh.write(png)
                    proc = _run_cli("info", path)
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn(b"recoverable: no", proc.stdout)


class TestGNUSparseCapRegression(unittest.TestCase):
    """Ensure GNU and PAX sparse tar members declaring >64 MiB are rejected without allocation."""

    @staticmethod
    def _wrap_cartridge(archive_bytes: bytes) -> bytes:
        stream = hashlib.sha256(archive_bytes).digest() + archive_bytes
        k, m = glassraid.K, glassraid.M
        shard_len = math.ceil(len(stream) / k)
        padded = stream.ljust(k * shard_len, b"\x00")
        shards = [padded[i * shard_len : (i + 1) * shard_len] for i in range(k)]
        encoded = glassraid.RSCodec(k, m).encode(shards)
        return glassraid.encode_png(glassraid.frame_rows(encoded, k, m, len(stream)))

    @staticmethod
    def _make_gnu_sparse_tar(declared_size: int) -> bytes:
        ti = tarfile.TarInfo("sparse_gnu.bin")
        ti.type = tarfile.GNUTYPE_SPARSE
        ti.mode = 0o644
        ti.size = 0
        hdr = bytearray(ti.tobuf(tarfile.GNU_FORMAT))
        hdr[386:398] = b"%011o\x00" % declared_size
        hdr[398:410] = b"%011o\x00" % 0
        hdr[483:495] = b"%011o\x00" % declared_size
        hdr[148:156] = b"        "
        hdr[148:156] = b"%06o\x00 " % sum(hdr)
        return bytes(hdr) + b"\x00" * 1024

    @staticmethod
    def _make_pax_sparse_tar(headers: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            ti = tarfile.TarInfo("sparse_pax.bin")
            ti.type = tarfile.REGTYPE
            ti.mode = 0o644
            ti.size = 0
            ti.pax_headers = headers
            tf.addfile(ti, io.BytesIO(b""))
        return buf.getvalue()

    def test_sparse_members_over_64mb_rejected_in_api_and_cli_without_output(self) -> None:
        oversized = glassraid.MAX_RAW_BYTES + 64 * 1024 * 1024
        huge_4gb = 4 * 1024 * 1024 * 1024
        cases = [
            ("gnu_sparse_128mb", self._make_gnu_sparse_tar(oversized)),
            ("gnu_sparse_4gb", self._make_gnu_sparse_tar(huge_4gb)),
            (
                "pax_sparse_realsize_map",
                self._make_pax_sparse_tar(
                    {
                        "GNU.sparse.major": "0",
                        "GNU.sparse.minor": "1",
                        "GNU.sparse.name": "sparse_pax.bin",
                        "GNU.sparse.realsize": str(oversized),
                        "GNU.sparse.map": f"{oversized},0",
                    }
                ),
            ),
            (
                "pax_sparse_size_0_0",
                self._make_pax_sparse_tar(
                    {
                        "GNU.sparse.size": str(oversized),
                        "GNU.sparse.offset": str(oversized),
                        "GNU.sparse.numbytes": "0",
                    }
                ),
            ),
        ]
        buf = io.BytesIO()
        with tarfile.open(
            fileobj=buf,
            mode="w",
            format=tarfile.PAX_FORMAT,
            pax_headers={"GNU.sparse.realsize": str(oversized)},
        ) as tf:
            ti = tarfile.TarInfo("global_sparse.bin")
            ti.type = tarfile.REGTYPE
            ti.mode = 0o644
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
        cases.append(("pax_global_sparse_realsize", buf.getvalue()))
        with tempfile.TemporaryDirectory() as tmp:
            for label, tar_bytes in cases:
                with self.subTest(case=label):
                    self.assertLess(len(tar_bytes), glassraid.MAX_RAW_BYTES)
                    archive = zlib.compress(tar_bytes, level=1)
                    self.assertLess(len(archive), glassraid.MAX_PACKED_BYTES)

                    out_api = os.path.join(tmp, f"api_{label}")
                    with self.assertRaises(glassraid.GlassRAIDError):
                        glassraid.unpack_bytes(archive, out_api)
                    self.assertFalse(os.path.lexists(out_api))

                    cart_png = os.path.join(tmp, f"{label}.png")
                    with open(cart_png, "wb") as fh:
                        fh.write(self._wrap_cartridge(archive))
                    out_cli = os.path.join(tmp, f"cli_{label}")
                    proc = _run_cli("unpack", cart_png, out_cli)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertTrue(proc.stderr.isascii())
                    self.assertNotIn(b"Traceback", proc.stderr)
                    self.assertFalse(os.path.lexists(out_cli))


class TestZdecTrailingBombHangRegression(unittest.TestCase):
    """Ensure _zdec bomb-drain loop terminates when zlib reaches EOF with trailing bytes."""

    def test_excess_idat_with_trailing_byte_does_not_hang(self) -> None:
        script = (
            "import struct, sys, zlib\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import glassraid\n"
            "ihdr = struct.pack('>IIBBBBB', 16, 2, 8, 0, 0, 0, 0)\n"
            "def ch(t, d):\n"
            "    return struct.pack('>I', len(d)) + t + d + struct.pack('>I', zlib.crc32(t + d) & 0xffffffff)\n"
            "for size in (512, 2 * 1024 * 1024):\n"
            "    idat = zlib.compress(b'\\x00' * size, 1) + b'\\x00'\n"
            "    png = glassraid.PNG_SIG + ch(b'IHDR', ihdr) + ch(b'IDAT', idat) + ch(b'IEND', b'')\n"
            "    try:\n"
            "        w, h, rows = glassraid.decode_png(png)\n"
            "        assert (w, h) == (16, 2) and len(rows) == 2\n"
            "    except glassraid.GlassRAIDError:\n"
            "        pass\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", script, REPO_ROOT],
                capture_output=True,
                timeout=5.0,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.fail("decode_png hung (>5s) on excess IDAT stream with trailing byte")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("ascii", "replace"))


if __name__ == "__main__":
    unittest.main()
