"""Black-box Milestone 3 tests for pack, unpack, damage recovery, and CLI failures."""

from __future__ import annotations

import hashlib
import inspect
import io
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
from glassraid import GlassRAIDError  # noqa: E402

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _run_cli(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, GLASSRAID_PY, *args],
        capture_output=True,
        check=False,
    )


def _snapshot_tree(root_dir: str) -> tuple[set[str], dict[str, bytes]]:
    dirs: set[str] = set()
    files: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root_dir)
        prefix = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        for d in sorted(dirnames):
            full = os.path.join(dirpath, d)
            if os.path.islink(full):
                raise AssertionError(f"unexpected symlink dir: {full}")
            dirs.add(f"{prefix}/{d}" if prefix else d)
        for f in sorted(filenames):
            full = os.path.join(dirpath, f)
            if os.path.islink(full):
                raise AssertionError(f"unexpected symlink file: {full}")
            rel = f"{prefix}/{f}" if prefix else f
            with open(full, "rb") as fh:
                files[rel] = fh.read()
    return dirs, files


def _build_sample_tree(root_dir: str) -> None:
    os.makedirs(os.path.join(root_dir, "empty_top"), exist_ok=True)
    os.makedirs(os.path.join(root_dir, "nested", "empty_child"), exist_ok=True)
    os.makedirs(os.path.join(root_dir, "nested", "deep"), exist_ok=True)
    os.makedirs(os.path.join(root_dir, "dir_日本語"), exist_ok=True)

    payloads: dict[str, bytes] = {
        os.path.join("nested", "deep", "zero.bin"): b"",
        os.path.join("nested", "deep", "all_bytes.bin"): bytes(range(256)),
        "binary_blob.bin": random.Random(202603).randbytes(4096),
        "text.txt": b"GlassRAID deterministic archive test\n",
        "café_résumé.txt": "données λ 2026\n".encode("utf-8"),
        os.path.join("dir_日本語", "файл_α.bin"): (
            b"\x00\xff\x7f\x80" + bytes(range(255, -1, -1))
        ),
    }
    for rel_path, data in payloads.items():
        with open(os.path.join(root_dir, rel_path), "wb") as fh:
            fh.write(data)


def _archive_to_cartridge_png(
    archive_bytes: bytes,
    sha_override: bytes | None = None,
) -> bytes:
    digest = (
        sha_override
        if sha_override is not None
        else hashlib.sha256(archive_bytes).digest()
    )
    stream = digest + archive_bytes
    k, m = glassraid.K, glassraid.M
    shard_len = math.ceil(len(stream) / k)
    padded = stream.ljust(k * shard_len, b"\x00")
    data_shards = [
        padded[i * shard_len : (i + 1) * shard_len] for i in range(k)
    ]
    encoded = glassraid.RSCodec(k, m).encode(data_shards)
    rows = glassraid.frame_rows(encoded, k, m, len(stream))
    return glassraid.encode_png(rows)


def _blank_png_rows(png_bytes: bytes, row_indices: set[int] | list[int] | range) -> bytes:
    width, height, rows = glassraid.decode_png(png_bytes)
    blank_set = set(row_indices)
    damaged = [
        (b"\x00" * width) if idx in blank_set else row
        for idx, row in enumerate(rows)
    ]
    return glassraid.encode_png(damaged)


def _make_tar_bytes(
    entries: list[tuple[str, bytes, bytes, str]],
    fmt: int = tarfile.GNU_FORMAT,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=fmt) as tf:
        for name, ttype, data, linkname in entries:
            ti = tarfile.TarInfo(name)
            ti.type = ttype
            ti.linkname = linkname
            if ttype == tarfile.DIRTYPE:
                ti.mode = 0o755
                ti.size = 0
                tf.addfile(ti)
            elif ttype in (tarfile.REGTYPE, tarfile.AREGTYPE):
                ti.mode = 0o644
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
            else:
                ti.mode = 0o644
                ti.size = 0
                tf.addfile(ti)
    return buf.getvalue()


def _make_rgba_png(width: int = 8, height: int = 8) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return (
            struct.pack(">I", len(data))
            + ctype
            + data
            + struct.pack(">I", crc)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + (b"\x11\x22\x33\xff" * width) for _ in range(height))
    return (
        PNG_SIG
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


class _CLITestMixin(unittest.TestCase):
    def assert_ascii_output(self, proc: subprocess.CompletedProcess[bytes]) -> None:
        self.assertTrue(
            proc.stdout.isascii(),
            f"non-ASCII stdout: {proc.stdout!r}",
        )
        self.assertTrue(
            proc.stderr.isascii(),
            f"non-ASCII stderr: {proc.stderr!r}",
        )

    def assert_cli_success(self, proc: subprocess.CompletedProcess[bytes]) -> None:
        self.assert_ascii_output(proc)
        self.assertEqual(
            proc.returncode,
            0,
            f"expected exit 0, got {proc.returncode}; stderr={proc.stderr!r}",
        )

    def assert_cli_failure(
        self,
        proc: subprocess.CompletedProcess[bytes],
        absent_path: str | None = None,
    ) -> None:
        self.assertNotEqual(proc.returncode, 0)
        self.assert_ascii_output(proc)
        stderr_text = proc.stderr.decode("ascii")
        self.assertNotIn("Traceback", stderr_text)
        self.assertTrue(stderr_text.strip(), "expected non-empty error message")
        if absent_path is not None:
            self.assertFalse(
                os.path.lexists(absent_path),
                f"failure must not create {absent_path!r}",
            )


class TestPackUnpackRoundTrip(_CLITestMixin):
    """Verify API and CLI pack/unpack round-trips and same-machine determinism."""

    def test_api_pack_dir_and_unpack_bytes_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            archive = glassraid.pack_dir(src)
            self.assertIsInstance(archive, bytes)

            tar_bytes = zlib.decompress(archive)
            with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
                members = tf.getmembers()
                names = [m.name for m in members]
                self.assertEqual(names, sorted(names))
                for m in members:
                    self.assertEqual(m.mtime, 0)
                    self.assertEqual(m.uid, 0)
                    self.assertEqual(m.gid, 0)
                    self.assertEqual(m.uname, "")
                    self.assertEqual(m.gname, "")
                    self.assertFalse(m.name.startswith("/"))
                    self.assertNotIn("\\", m.name)
                    if m.isdir():
                        self.assertEqual(m.mode & 0o777, 0o755)
                    else:
                        self.assertTrue(m.isreg())
                        self.assertEqual(m.mode & 0o777, 0o644)

            dst_new = os.path.join(tmp, "dst_new")
            count = glassraid.unpack_bytes(archive, dst_new)
            self.assertGreater(count, 0)
            self.assertEqual(_snapshot_tree(dst_new), _snapshot_tree(src))

            dst_empty = os.path.join(tmp, "dst_empty")
            os.makedirs(dst_empty)
            glassraid.unpack_bytes(archive, dst_empty)
            self.assertEqual(_snapshot_tree(dst_empty), _snapshot_tree(src))

    def test_cli_pack_and_unpack_round_trip_utf8_and_ascii_console(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src_utf8_café")
            out_png = os.path.join(tmp, "cartridge_café.png")
            out_dir = os.path.join(tmp, "recovered_café")
            _build_sample_tree(src)

            pack_proc = _run_cli("pack", src, out_png)
            self.assert_cli_success(pack_proc)
            self.assertTrue(os.path.isfile(out_png))

            unpack_proc = _run_cli("unpack", out_png, out_dir)
            self.assert_cli_success(unpack_proc)
            self.assertEqual(_snapshot_tree(out_dir), _snapshot_tree(src))

    def test_same_machine_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)

            self.assertEqual(glassraid.pack_dir(src), glassraid.pack_dir(src))

            png1 = os.path.join(tmp, "one.png")
            png2 = os.path.join(tmp, "two.png")
            self.assert_cli_success(_run_cli("pack", src, png1))
            self.assert_cli_success(_run_cli("pack", src, png2))
            with open(png1, "rb") as f1, open(png2, "rb") as f2:
                self.assertEqual(f1.read(), f2.read())


class TestCartridgeDamageAndIntegrity(_CLITestMixin):
    """Verify 20% damage recovery, 35% unrecoverable failure, and SHA-256 tamper check."""

    def test_20_percent_scattered_and_contiguous_blanking_recovers_byte_for_byte(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            cart_png = os.path.join(tmp, "cart.png")
            self.assert_cli_success(_run_cli("pack", src, cart_png))
            with open(cart_png, "rb") as fh:
                cart_bytes = fh.read()

            scattered_rows = random.Random(2026).sample(range(glassraid.N), 51)
            cases = [
                ("scattered_51", scattered_rows),
                ("contiguous_51_mid", range(100, 151)),
                ("contiguous_51_boundary", range(150, 201)),
            ]
            for label, damaged_indices in cases:
                with self.subTest(case=label):
                    damaged_png = os.path.join(tmp, f"{label}.png")
                    out_dir = os.path.join(tmp, f"out_{label}")
                    with open(damaged_png, "wb") as fh:
                        fh.write(_blank_png_rows(cart_bytes, damaged_indices))
                    proc = _run_cli("unpack", damaged_png, out_dir)
                    self.assert_cli_success(proc)
                    self.assertEqual(_snapshot_tree(out_dir), _snapshot_tree(src))

    def test_35_percent_damage_90_rows_fails_cleanly_without_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            cart_png = os.path.join(tmp, "cart.png")
            self.assert_cli_success(_run_cli("pack", src, cart_png))
            with open(cart_png, "rb") as fh:
                cart_bytes = fh.read()

            cases = [
                ("scattered_90", random.Random(35).sample(range(glassraid.N), 90)),
                ("contiguous_90", range(0, 90)),
            ]
            for label, damaged_indices in cases:
                with self.subTest(case=label):
                    damaged_png = os.path.join(tmp, f"{label}.png")
                    out_dir = os.path.join(tmp, f"out_{label}")
                    with open(damaged_png, "wb") as fh:
                        fh.write(_blank_png_rows(cart_bytes, damaged_indices))
                    proc = _run_cli("unpack", damaged_png, out_dir)
                    self.assert_cli_failure(proc, absent_path=out_dir)

    def test_sha256_tamper_detection_raises_and_creates_no_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            archive = glassraid.pack_dir(src)
            real_sha = hashlib.sha256(archive).digest()
            bad_sha = bytes([real_sha[0] ^ 0x01]) + real_sha[1:]

            tampered_png = os.path.join(tmp, "tampered.png")
            with open(tampered_png, "wb") as fh:
                fh.write(_archive_to_cartridge_png(archive, sha_override=bad_sha))

            out_api = os.path.join(tmp, "out_api")
            args = glassraid.build_parser().parse_args(
                ["unpack", tampered_png, out_api]
            )
            with self.assertRaises(GlassRAIDError):
                if hasattr(args, "func"):
                    args.func(args)
                elif len(inspect.signature(glassraid.cmd_unpack).parameters) == 1:
                    glassraid.cmd_unpack(args)
                else:
                    glassraid.cmd_unpack(tampered_png, out_api)
            self.assertFalse(os.path.lexists(out_api))

            out_cli = os.path.join(tmp, "out_cli")
            proc = _run_cli("unpack", tampered_png, out_cli)
            self.assert_cli_failure(proc, absent_path=out_cli)


class TestDecompressionBombAndMemberCap(_CLITestMixin):
    """Verify decompression bomb (> 64 MB) and tar member cap (> 10000) rejection."""

    def test_decompression_bomb_over_64mb_rejected_without_output(self) -> None:
        max_raw = getattr(glassraid, "MAX_RAW_BYTES", 64 * 1024 * 1024)
        bomb_archive = zlib.compress(b"\x00" * (max_raw + 4096), level=1)

        with tempfile.TemporaryDirectory() as tmp:
            out_api = os.path.join(tmp, "out_api")
            with self.assertRaises(GlassRAIDError):
                glassraid.unpack_bytes(bomb_archive, out_api)
            self.assertFalse(os.path.lexists(out_api))

            bomb_png = os.path.join(tmp, "bomb.png")
            with open(bomb_png, "wb") as fh:
                fh.write(_archive_to_cartridge_png(bomb_archive))
            out_cli = os.path.join(tmp, "out_cli")
            proc = _run_cli("unpack", bomb_png, out_cli)
            self.assert_cli_failure(proc, absent_path=out_cli)

    def test_tar_member_cap_over_10000_rejected_without_output(self) -> None:
        max_members = getattr(glassraid, "MAX_MEMBERS", 10000)
        buf = io.BytesIO()
        with tarfile.open(
            fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT
        ) as tf:
            for idx in range(max_members + 1):
                ti = tarfile.TarInfo(f"m{idx:05d}")
                ti.type = tarfile.REGTYPE
                ti.mode = 0o644
                ti.size = 0
                tf.addfile(ti, io.BytesIO(b""))
        cap_archive = zlib.compress(buf.getvalue(), level=1)

        with tempfile.TemporaryDirectory() as tmp:
            out_api = os.path.join(tmp, "out_api")
            with self.assertRaises(GlassRAIDError):
                glassraid.unpack_bytes(cap_archive, out_api)
            self.assertFalse(os.path.lexists(out_api))

            cap_png = os.path.join(tmp, "many_members.png")
            with open(cap_png, "wb") as fh:
                fh.write(_archive_to_cartridge_png(cap_archive))
            out_cli = os.path.join(tmp, "out_cli")
            proc = _run_cli("unpack", cap_png, out_cli)
            self.assert_cli_failure(proc, absent_path=out_cli)


class TestCLIFailureCases(_CLITestMixin):
    """Verify subprocess CLI failure modes never emit tracebacks or create outputs."""

    def test_pack_empty_folder_fails_without_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = os.path.join(tmp, "empty")
            os.makedirs(empty_dir)
            out_png = os.path.join(tmp, "out.png")

            with self.assertRaises(GlassRAIDError):
                glassraid.pack_dir(empty_dir)

            proc = _run_cli("pack", empty_dir, out_png)
            self.assert_cli_failure(proc, absent_path=out_png)

    def test_missing_paths_and_non_directory_source_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = os.path.join(tmp, "missing_café_dir")
            out_png = os.path.join(tmp, "out.png")
            self.assert_cli_failure(
                _run_cli("pack", missing_dir, out_png), absent_path=out_png
            )

            not_a_dir = os.path.join(tmp, "plain_file.txt")
            with open(not_a_dir, "wb") as fh:
                fh.write(b"hello")
            self.assert_cli_failure(
                _run_cli("pack", not_a_dir, out_png), absent_path=out_png
            )

            missing_png = os.path.join(tmp, "missing_café.png")
            out_dir = os.path.join(tmp, "out_dir")
            self.assert_cli_failure(
                _run_cli("unpack", missing_png, out_dir), absent_path=out_dir
            )

    def test_pack_over_8mb_archive_fails_without_output(self) -> None:
        max_packed = getattr(glassraid, "MAX_PACKED_BYTES", 8 * 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "oversized")
            os.makedirs(src)
            incompressible = random.Random(999).randbytes(max_packed + 65536)
            with open(os.path.join(src, "rand.bin"), "wb") as fh:
                fh.write(incompressible)

            with self.assertRaises(GlassRAIDError):
                glassraid.pack_dir(src)

            out_png = os.path.join(tmp, "too_big.png")
            proc = _run_cli("pack", src, out_png)
            self.assert_cli_failure(proc, absent_path=out_png)

    def test_pack_two_40mb_zero_files_fails_at_pack_before_reading(self) -> None:
        chunk_size = 40 * 1024 * 1024
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "oversized_zeros")
            os.makedirs(src)
            first = os.path.join(src, "zeros_a.bin")
            second = os.path.join(src, "zeros_b.bin")
            for path in (first, second):
                with open(path, "wb") as fh:
                    fh.seek(chunk_size - 1)
                    fh.write(b"\x00")
                self.assertEqual(os.lstat(path).st_size, chunk_size)

            opened_paths: list[str] = []
            real_open = open

            def tracking_open(file, *args, **kwargs):
                opened_paths.append(os.path.abspath(os.fspath(file)))
                return real_open(file, *args, **kwargs)

            with mock.patch("builtins.open", side_effect=tracking_open):
                with self.assertRaises(GlassRAIDError):
                    glassraid.pack_dir(src)

            self.assertNotIn(os.path.abspath(second), opened_paths)
            self.assertLessEqual(len(opened_paths), 1)

            out_png = os.path.join(tmp, "zeros_80mb.png")
            proc = _run_cli("pack", src, out_png)
            self.assert_cli_failure(proc, absent_path=out_png)

    def test_pack_pax_long_names_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_long_name = os.path.join(tmp, "long_name")
            os.makedirs(src_long_name)
            long_name = ("a" * 101) + ".txt"
            with open(os.path.join(src_long_name, long_name), "wb") as fh:
                fh.write(b"x")

            out_png1 = os.path.join(tmp, "long_name.png")
            out_dir1 = os.path.join(tmp, "out1")
            self.assert_cli_success(_run_cli("pack", src_long_name, out_png1))
            self.assert_cli_success(_run_cli("unpack", out_png1, out_dir1))
            with open(os.path.join(out_dir1, long_name), "rb") as fh:
                self.assertEqual(fh.read(), b"x")

            src_long_path = os.path.join(tmp, "long_path")
            deep_dir = os.path.join(src_long_path, "d" * 90, "e" * 90)
            try:
                os.makedirs(deep_dir)
                long_file = os.path.join(deep_dir, ("f" * 80) + ".txt")
                with open(long_file, "wb") as fh:
                    fh.write(b"y")
            except OSError:
                return

            out_png2 = os.path.join(tmp, "long_path.png")
            out_dir2 = os.path.join(tmp, "out2")
            self.assert_cli_success(_run_cli("pack", src_long_path, out_png2))
            self.assert_cli_success(_run_cli("unpack", out_png2, out_dir2))
            with open(os.path.join(out_dir2, "d" * 90, "e" * 90, ("f" * 80) + ".txt"), "rb") as fh:
                self.assertEqual(fh.read(), b"y")

    def test_unpack_refuses_existing_non_empty_dir_and_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            with open(os.path.join(src, "new.txt"), "wb") as fh:
                fh.write(b"fresh payload")

            cart_png = os.path.join(tmp, "cart.png")
            self.assert_cli_success(_run_cli("pack", src, cart_png))

            non_empty = os.path.join(tmp, "existing_non_empty")
            os.makedirs(non_empty)
            keep_path = os.path.join(non_empty, "keep.txt")
            with open(keep_path, "wb") as fh:
                fh.write(b"do not overwrite")

            proc_dir = _run_cli("unpack", cart_png, non_empty)
            self.assert_cli_failure(proc_dir)
            self.assertEqual(os.listdir(non_empty), ["keep.txt"])
            with open(keep_path, "rb") as fh:
                self.assertEqual(fh.read(), b"do not overwrite")

            existing_file = os.path.join(tmp, "existing_file.dat")
            with open(existing_file, "wb") as fh:
                fh.write(b"file sentinel")
            proc_file = _run_cli("unpack", cart_png, existing_file)
            self.assert_cli_failure(proc_file)
            with open(existing_file, "rb") as fh:
                self.assertEqual(fh.read(), b"file sentinel")

    def test_unpack_rejects_non_glassraid_png_and_non_png(self) -> None:
        plain_gray = glassraid.encode_png([b"\x22" * 64 for _ in range(255)])
        rgba_png = _make_rgba_png()
        not_png = b"NOT_A_PNG_STREAM\x00\xff\r\n"

        with tempfile.TemporaryDirectory() as tmp:
            for label, blob in (
                ("plain_grayscale_png", plain_gray),
                ("rgba_png", rgba_png),
                ("non_png_bytes", not_png),
            ):
                with self.subTest(case=label):
                    in_file = os.path.join(tmp, f"{label}.png")
                    out_dir = os.path.join(tmp, f"out_{label}")
                    with open(in_file, "wb") as fh:
                        fh.write(blob)
                    proc = _run_cli("unpack", in_file, out_dir)
                    self.assert_cli_failure(proc, absent_path=out_dir)

    def test_unpack_rejects_unsafe_tar_entries_api_and_cli(self) -> None:
        unsafe_cases: list[tuple[str, list[tuple[str, bytes, bytes, str]]]] = [
            ("symlink", [("sym.txt", tarfile.SYMTYPE, b"", "/etc/passwd")]),
            (
                "hardlink",
                [
                    ("target.txt", tarfile.REGTYPE, b"ok", ""),
                    ("hard.txt", tarfile.LNKTYPE, b"", "target.txt"),
                ],
            ),
            ("char_device", [("chrdev", tarfile.CHRTYPE, b"", "")]),
            ("block_device", [("blkdev", tarfile.BLKTYPE, b"", "")]),
            ("fifo", [("mypipe", tarfile.FIFOTYPE, b"", "")]),
            ("absolute_path", [("/etc/passwd", tarfile.REGTYPE, b"evil", "")]),
            ("dotdot_root", [("../escape.txt", tarfile.REGTYPE, b"evil", "")]),
            (
                "dotdot_nested",
                [("sub/../../escape.txt", tarfile.REGTYPE, b"evil", "")],
            ),
            ("drive_backslash", [("C:\\evil.txt", tarfile.REGTYPE, b"evil", "")]),
            ("relative_backslash", [("a\\b.txt", tarfile.REGTYPE, b"evil", "")]),
            (
                "duplicate_entry",
                [
                    ("dup.txt", tarfile.REGTYPE, b"one", ""),
                    ("dup.txt", tarfile.REGTYPE, b"two", ""),
                ],
            ),
            (
                "file_dir_collision",
                [
                    ("node", tarfile.REGTYPE, b"file", ""),
                    ("node", tarfile.DIRTYPE, b"", ""),
                ],
            ),
            (
                "file_as_ancestor",
                [
                    ("a", tarfile.REGTYPE, b"file", ""),
                    ("a/b.txt", tarfile.REGTYPE, b"child", ""),
                ],
            ),
            (
                "child_before_file_ancestor",
                [
                    ("a/b.txt", tarfile.REGTYPE, b"child", ""),
                    ("a", tarfile.REGTYPE, b"file", ""),
                ],
            ),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            for label, entries in unsafe_cases:
                with self.subTest(case=label):
                    archive = zlib.compress(_make_tar_bytes(entries))
                    out_api = os.path.join(tmp, f"api_{label}")
                    with self.assertRaises(GlassRAIDError):
                        glassraid.unpack_bytes(archive, out_api)
                    self.assertFalse(os.path.lexists(out_api))

                    evil_png = os.path.join(tmp, f"{label}.png")
                    with open(evil_png, "wb") as fh:
                        fh.write(_archive_to_cartridge_png(archive))
                    out_cli = os.path.join(tmp, f"cli_{label}")
                    proc = _run_cli("unpack", evil_png, out_cli)
                    self.assert_cli_failure(proc, absent_path=out_cli)


if __name__ == "__main__":
    unittest.main()
