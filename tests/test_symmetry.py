"""Symmetry regression tests ensuring pack_dir and unpack_bytes enforce the same rules."""

from __future__ import annotations

import io
import os
import random
import struct
import tarfile
import tempfile
import unittest
import zlib
from unittest import mock

import glassraid


def _make_ustar_bytes(names: list[str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name in names:
            ti = tarfile.TarInfo(name)
            ti.type = tarfile.REGTYPE
            ti.mode = 0o644
            ti.size = 1
            tf.addfile(ti, io.BytesIO(b"x"))
    return zlib.compress(buf.getvalue())


class TestPackUnpackSymmetry(unittest.TestCase):
    """Tests that pack_dir, unpack_bytes, and unframe_rows stay symmetric and safe."""

    def test_1_member_cap_10000_round_trips_and_10001_fails_at_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_ok = os.path.join(tmp, "ok")
            os.makedirs(src_ok)
            for i in range(glassraid.MAX_MEMBERS):
                with open(os.path.join(src_ok, f"f{i:05d}"), "wb") as fh:
                    pass
            packed = glassraid.pack_dir(src_ok)
            out_dir = os.path.join(tmp, "out")
            self.assertEqual(glassraid.unpack_bytes(packed, out_dir), glassraid.MAX_MEMBERS)

            src_bad = os.path.join(tmp, "bad")
            os.makedirs(src_bad)
            names = [f"f{i:05d}" for i in range(glassraid.MAX_MEMBERS + 1)]
            fake_st = os.stat_result((0o100644, 0, 0, 1, 0, 0, 0, 0, 0, 0))
            with mock.patch("os.walk", return_value=[(src_bad, [], names)]), \
                    mock.patch("os.lstat", return_value=fake_st), \
                    mock.patch("glassraid._io", return_value=b""):
                with self.assertRaisesRegex(glassraid.GlassRAIDError, "too many entries"):
                    glassraid.pack_dir(src_bad)

    def test_2_pack_rejects_colon_and_backslash_names_anywhere(self) -> None:
        cases = [
            ("foo:bar.txt", None),
            ("foo:bar.txt", "sub"),
            ("f", "a:b"),
            ("a\\b.txt", None),
            ("a\\b.txt", "sub"),
        ]
        fake_st_file = os.stat_result((0o100644, 0, 0, 1, 0, 0, 1, 0, 0, 0))
        fake_st_dir = os.stat_result((0o040755, 0, 0, 1, 0, 0, 0, 0, 0, 0))

        def _fake_lstat(path: str) -> os.stat_result:
            return fake_st_dir if path.endswith(("sub", "a:b")) else fake_st_file

        with tempfile.TemporaryDirectory() as tmp:
            for fname, sub in cases:
                with self.subTest(fname=fname, sub=sub):
                    walk_rows = (
                        [(tmp, [], [fname])]
                        if sub is None
                        else [(tmp, [sub], []), (os.path.join(tmp, sub), [], [fname])]
                    )
                    rel = fname if sub is None else f"{sub}/{fname}"
                    # Simulate POSIX relpath so Windows ntpath doesn't treat '\\' as sep or 'a:' as drive.
                    with mock.patch("os.walk", return_value=walk_rows), \
                            mock.patch("os.lstat", side_effect=_fake_lstat), \
                            mock.patch("os.path.relpath", return_value=rel), \
                            mock.patch("os.sep", "/"), \
                            mock.patch("glassraid._io", return_value=b"x"):
                        with self.assertRaisesRegex(
                            glassraid.GlassRAIDError, "unsupported file name"
                        ):
                            glassraid.pack_dir(tmp)

    def test_3_portable_odd_names_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            files = {
                "my file.txt": b"space",
                "-rf": b"dash",
                ".hidden": b"dot",
                "..foo": b"twodots",
                "cafe\u0301-with-accent": b"accent",
                os.path.join("\u4e2d\u6587", "\u03b1\u03b2.txt"): b"cjk-greek",
                os.path.join("a b", "c d.txt"): b"nested-space",
            }
            for rel, data in files.items():
                full = os.path.join(src, rel)
                os.makedirs(os.path.dirname(full), exist_ok=True)
                with open(full, "wb") as fh:
                    fh.write(data)
            packed = glassraid.pack_dir(src)
            out = os.path.join(tmp, "out")
            glassraid.unpack_bytes(packed, out)
            for rel, expected in files.items():
                with open(os.path.join(out, rel), "rb") as fh:
                    self.assertEqual(fh.read(), expected, f"mismatch for {ascii(rel)}")

    def test_4_unpack_rejects_crafted_unsafe_tar_names_without_output(self) -> None:
        bad_names = [
            "a:b",
            "sub/a:b",
            "a\\b",
            "sub/a\\b",
            "../x",
            "/abs",
            "a//b",
            "a/./b",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for name in bad_names:
                with self.subTest(name=name):
                    packed = _make_ustar_bytes([name])
                    out = os.path.join(tmp, f"out_{len(name)}_{hash(name) & 0xFFFF}")
                    with self.assertRaises(glassraid.GlassRAIDError):
                        glassraid.unpack_bytes(packed, out)
                    self.assertFalse(os.path.lexists(out))

    def test_5_duplicate_bogus_rows_cannot_win_geometry_vote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            os.makedirs(src)
            rng = random.Random(1234)
            with open(os.path.join(src, "data.bin"), "wb") as fh:
                fh.write(rng.randbytes(20000))
            orig_packed = glassraid.pack_dir(src)
            cart = glassraid.build_cartridge(src)
            w, _h, rows = glassraid.decode_png(cart)
            payload = b"\x00" * (w - 16)
            hdr = struct.pack(">4sBBBBI", b"GRD1", 0, 3, 2, 0, 99)
            bogus_row = hdr + struct.pack(">I", glassraid._crc(hdr, payload)) + payload
            polluted = glassraid.encode_png(rows + [bogus_row] * 300)
            self.assertEqual(glassraid.open_cartridge(polluted), orig_packed)

    def test_6_pack_and_unpack_symmetrically_reject_windows_reserved_and_trailing(self) -> None:
        bad_rels = [
            "CON",
            "PRN",
            "AUX",
            "NUL",
            "COM1",
            "LPT1",
            "COM9",
            "LPT9",
            "con.txt",
            "sub/aux.dat",
            "sub/NUL/file.txt",
            "bad.",
            "bad ",
            "sub/dir./file.txt",
            "sub/file ",
        ]
        fake_st_file = os.stat_result((0o100644, 0, 0, 1, 0, 0, 1, 0, 0, 0))
        fake_st_dir = os.stat_result((0o040755, 0, 0, 1, 0, 0, 0, 0, 0, 0))

        with tempfile.TemporaryDirectory() as tmp:
            for idx, rel in enumerate(bad_rels):
                parts = rel.split("/")
                if len(parts) == 1:
                    walk_rows = [(tmp, [], [parts[0]])]
                elif len(parts) == 2:
                    walk_rows = [
                        (tmp, [parts[0]], []),
                        (os.path.join(tmp, parts[0]), [], [parts[1]]),
                    ]
                else:
                    walk_rows = [
                        (tmp, [parts[0]], []),
                        (os.path.join(tmp, parts[0]), [parts[1]], []),
                        (os.path.join(tmp, parts[0], parts[1]), [], [parts[2]]),
                    ]
                dir_paths = {os.path.join(tmp, *parts[:i]) for i in range(1, len(parts))}

                def _fake_lstat(path: str, dset: set[str] = dir_paths) -> os.stat_result:
                    return fake_st_dir if path in dset else fake_st_file

                with self.subTest(side="pack", rel=rel):
                    with mock.patch("os.walk", return_value=walk_rows), \
                            mock.patch("os.lstat", side_effect=_fake_lstat), \
                            mock.patch("os.path.relpath", return_value=rel), \
                            mock.patch("os.sep", "/"), \
                            mock.patch("glassraid._io", return_value=b"x"):
                        with self.assertRaisesRegex(
                            glassraid.GlassRAIDError, "unsupported file name"
                        ):
                            glassraid.pack_dir(tmp)

                with self.subTest(side="unpack", rel=rel):
                    packed = _make_ustar_bytes([rel])
                    out = os.path.join(tmp, f"out_win_{idx}")
                    with self.assertRaises(glassraid.GlassRAIDError):
                        glassraid.unpack_bytes(packed, out)
                    self.assertFalse(os.path.lexists(out))

    def test_7_unsafe_rejects_windows_illegal_and_control_chars(self) -> None:
        bad_rels = ["a*b", "a?b", 'a"b', "a<b", "a>b", "a|b", "a\x01b", "a\nb"]
        fake_st_file = os.stat_result((0o100644, 0, 0, 1, 0, 0, 1, 0, 0, 0))
        with tempfile.TemporaryDirectory() as tmp:
            for idx, rel in enumerate(bad_rels):
                with self.subTest(side="pack", rel=rel):
                    with mock.patch("os.walk", return_value=[(tmp, [], [rel])]), \
                            mock.patch("os.lstat", return_value=fake_st_file), \
                            mock.patch("os.path.relpath", return_value=rel), \
                            mock.patch("os.sep", "/"), \
                            mock.patch("glassraid._io", return_value=b"x"):
                        with self.assertRaisesRegex(glassraid.GlassRAIDError, "unsupported file name"):
                            glassraid.pack_dir(tmp)
                with self.subTest(side="unpack", rel=rel):
                    packed = _make_ustar_bytes([rel])
                    out = os.path.join(tmp, f"out_ctrl_{idx}")
                    with self.assertRaises(glassraid.GlassRAIDError):
                        glassraid.unpack_bytes(packed, out)
                    self.assertFalse(os.path.lexists(out))

    def test_8_unpack_rejects_trailing_slash_symlink_outdir(self) -> None:
        packed = _make_ustar_bytes(["ok.txt"])
        with tempfile.TemporaryDirectory() as tmp:
            real_empty = os.path.join(tmp, "empty_dir")
            os.makedirs(real_empty)
            sym = os.path.join(tmp, "sym")
            try:
                os.symlink(real_empty, sym, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            with self.assertRaises(glassraid.GlassRAIDError):
                glassraid.unpack_bytes(packed, sym + "/")
            self.assertEqual(os.listdir(real_empty), [])

    def test_9_unpack_rejects_trailing_slash_broken_symlink(self) -> None:
        packed = _make_ustar_bytes(["ok.txt"])
        with tempfile.TemporaryDirectory() as tmp:
            missing_target = os.path.join(tmp, "does_not_exist")
            broken_sym = os.path.join(tmp, "broken_sym")
            try:
                os.symlink(missing_target, broken_sym, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                self.skipTest(f"symlinks unavailable: {exc}")
            with self.assertRaises(glassraid.GlassRAIDError):
                glassraid.unpack_bytes(packed, broken_sym + "/")
            self.assertFalse(os.path.lexists(missing_target))


if __name__ == "__main__":
    unittest.main()
