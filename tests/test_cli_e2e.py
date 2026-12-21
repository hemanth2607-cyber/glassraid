"""Black-box Milestone 4 end-to-end CLI tests for pack, damage, info, unpack, and demo."""

from __future__ import annotations

import os
import random
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GLASSRAID_PY = os.path.join(REPO_ROOT, "glassraid.py")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import glassraid  # noqa: E402

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _run_cli(*args: str, cwd: str | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, GLASSRAID_PY, *args],
        cwd=cwd,
        capture_output=True,
        check=False,
    )


def _build_sample_tree(root_dir: str) -> None:
    os.makedirs(os.path.join(root_dir, "empty_dir"), exist_ok=True)
    os.makedirs(os.path.join(root_dir, "nested", "deep"), exist_ok=True)
    os.makedirs(os.path.join(root_dir, "dir_日本語"), exist_ok=True)
    payloads = {
        "hello.txt": b"GlassRAID Milestone 4 E2E test\n",
        "café_résumé.txt": "données λ 2026\n".encode("utf-8"),
        os.path.join("nested", "empty.bin"): b"",
        os.path.join("nested", "deep", "random.bin"): random.Random(404).randbytes(8192),
        os.path.join("dir_日本語", "файл_α.bin"): bytes(range(256)) * 4,
    }
    for rel, data in payloads.items():
        with open(os.path.join(root_dir, rel), "wb") as fh:
            fh.write(data)


def _snapshot_tree(root_dir: str) -> tuple[set[str], dict[str, bytes]]:
    dirs: set[str] = set()
    files: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root_dir, followlinks=False):
        rel_dir = os.path.relpath(dirpath, root_dir)
        prefix = "" if rel_dir == "." else rel_dir.replace(os.sep, "/")
        for d in sorted(dirnames):
            dirs.add(f"{prefix}/{d}" if prefix else d)
        for f in sorted(filenames):
            rel = f"{prefix}/{f}" if prefix else f
            with open(os.path.join(dirpath, f), "rb") as fh:
                files[rel] = fh.read()
    return dirs, files


def _make_png(width: int, height: int, color_type: int, raw_rows: list[bytes]) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(b"".join(b"\x00" + r for r in raw_rows))
    return PNG_SIG + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _lost_row_indices(png_path: str) -> list[int]:
    with open(png_path, "rb") as fh:
        data = fh.read()
    _, _, rows = glassraid.decode_png(data)
    _, _, _, shards = glassraid.unframe_rows(rows)
    return [idx for idx, s in enumerate(shards) if s is None]


class TestCLIEndToEnd(unittest.TestCase):
    """End-to-end CLI tests for pack, damage, info, unpack, demo, and error handling."""

    def _assert_ascii(self, proc: subprocess.CompletedProcess[bytes]) -> tuple[str, str]:
        out = proc.stdout.decode("ascii")
        err = proc.stderr.decode("ascii")
        return out, err

    def _assert_success(self, proc: subprocess.CompletedProcess[bytes]) -> str:
        out, err = self._assert_ascii(proc)
        self.assertEqual(proc.returncode, 0, f"rc={proc.returncode}, stderr={err!r}")
        return out

    def _assert_failure(
        self,
        proc: subprocess.CompletedProcess[bytes],
        absent_path: str | None = None,
    ) -> str:
        _, err = self._assert_ascii(proc)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("Traceback", err)
        self.assertTrue(err.strip(), "expected non-empty error output on stderr")
        if absent_path is not None:
            self.assertFalse(
                os.path.lexists(absent_path),
                f"failure must not create {absent_path!r}",
            )
        return err

    def _assert_info_bar(self, info_stdout: str, has_good: bool, has_bad: bool) -> None:
        bars = re.findall(r"[#.]{10,}", info_stdout)
        self.assertTrue(bars, f"expected ASCII status bar in info output: {info_stdout!r}")
        bar = "".join(bars)
        if has_good:
            self.assertIn("#", bar)
        if has_bad:
            self.assertIn(".", bar)

    def test_pack_damage_info_unpack_20_percent_scattered_and_contiguous(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src_utf8_café")
            _build_sample_tree(src)
            cart_png = os.path.join(tmp, "cartridge.png")
            self._assert_success(_run_cli("pack", src, cart_png))

            cases = [
                ("scattered", []),
                ("contiguous", ["--contiguous"]),
            ]
            for label, extra_flags in cases:
                with self.subTest(mode=label):
                    dmg_png = os.path.join(tmp, f"damaged_{label}.png")
                    self._assert_success(
                        _run_cli(
                            "damage", cart_png, dmg_png,
                            "--percent", "20", "--seed", "123", *extra_flags,
                        )
                    )
                    lost = _lost_row_indices(dmg_png)
                    self.assertEqual(len(lost), 51)
                    if extra_flags:
                        self.assertEqual(max(lost) - min(lost) + 1, 51)

                    with open(dmg_png, "rb") as fh:
                        before_bytes = fh.read()
                    before_stat = os.stat(dmg_png)

                    info_out = self._assert_success(_run_cli("info", dmg_png))
                    info_low = info_out.lower()
                    self.assertIn("204/255 good, 51 bad", info_low)
                    self.assertIn("recoverable: yes", info_low)
                    self._assert_info_bar(info_out, has_good=True, has_bad=True)

                    with open(dmg_png, "rb") as fh:
                        self.assertEqual(fh.read(), before_bytes)
                    after_stat = os.stat(dmg_png)
                    self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)

                    out_dir = os.path.join(tmp, f"recovered_{label}")
                    self._assert_success(_run_cli("unpack", dmg_png, out_dir))
                    self.assertEqual(_snapshot_tree(out_dir), _snapshot_tree(src))

    def test_boundary_damage_30_recovers_and_35_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            cart_png = os.path.join(tmp, "cartridge.png")
            self._assert_success(_run_cli("pack", src, cart_png))

            for label, extra_flags in (("scattered", []), ("contiguous", ["--contiguous"])):
                with self.subTest(mode=label, percent=30):
                    dmg30 = os.path.join(tmp, f"dmg30_{label}.png")
                    self._assert_success(
                        _run_cli(
                            "damage", cart_png, dmg30,
                            "--percent", "30", "--seed", "7", *extra_flags,
                        )
                    )
                    lost30 = _lost_row_indices(dmg30)
                    self.assertEqual(len(lost30), 77)
                    if extra_flags:
                        self.assertEqual(max(lost30) - min(lost30) + 1, 77)

                    info30 = self._assert_success(_run_cli("info", dmg30))
                    self.assertIn("178/255 good, 77 bad", info30.lower())
                    self.assertIn("recoverable: yes", info30.lower())
                    self._assert_info_bar(info30, has_good=True, has_bad=True)

                    out30 = os.path.join(tmp, f"out30_{label}")
                    self._assert_success(_run_cli("unpack", dmg30, out30))
                    self.assertEqual(_snapshot_tree(out30), _snapshot_tree(src))

                with self.subTest(mode=label, percent=35):
                    dmg35 = os.path.join(tmp, f"dmg35_{label}.png")
                    self._assert_success(
                        _run_cli(
                            "damage", cart_png, dmg35,
                            "--percent", "35", "--seed", "7", *extra_flags,
                        )
                    )
                    lost35 = _lost_row_indices(dmg35)
                    self.assertEqual(len(lost35), 90)
                    self.assertGreaterEqual(len(lost35), 90)
                    if extra_flags:
                        self.assertEqual(max(lost35) - min(lost35) + 1, 90)

                    info35 = self._assert_success(_run_cli("info", dmg35))
                    self.assertIn("165/255 good, 90 bad", info35.lower())
                    self.assertIn("recoverable: no", info35.lower())
                    self._assert_info_bar(info35, has_good=True, has_bad=True)

                    out35 = os.path.join(tmp, f"out35_{label}")
                    unpack_proc = _run_cli("unpack", dmg35, out35)
                    self._assert_failure(unpack_proc, absent_path=out35)

    def test_invalid_damage_and_info_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            valid_png = os.path.join(tmp, "valid.png")
            self._assert_success(_run_cli("pack", src, valid_png))

            for bad_pct in ("-1", "101", "nan"):
                with self.subTest(bad_percent=bad_pct):
                    bad_out = os.path.join(tmp, f"bad_pct_{bad_pct}.png")
                    proc = _run_cli("damage", valid_png, bad_out, "--percent", bad_pct)
                    self._assert_failure(proc, absent_path=bad_out)

            missing_png = os.path.join(tmp, "missing_café.png")
            non_glass_gray = os.path.join(tmp, "plain_gray.png")
            with open(non_glass_gray, "wb") as fh:
                fh.write(_make_png(64, 255, 0, [b"\x22" * 64 for _ in range(255)]))
            non_glass_rgba = os.path.join(tmp, "rgba.png")
            with open(non_glass_rgba, "wb") as fh:
                fh.write(_make_png(8, 8, 6, [b"\x11\x22\x33\xff" * 8 for _ in range(8)]))
            not_a_png = os.path.join(tmp, "not_png.bin")
            with open(not_a_png, "wb") as fh:
                fh.write(b"NOT_A_PNG_STREAM\x00\xff")

            for label, in_path in (
                ("missing", missing_png),
                ("plain_grayscale_png", non_glass_gray),
                ("rgba_png", non_glass_rgba),
                ("non_png_bytes", not_a_png),
            ):
                with self.subTest(bad_input=label):
                    self._assert_failure(_run_cli("info", in_path))
                    dmg_out = os.path.join(tmp, f"dmg_{label}.png")
                    self._assert_failure(
                        _run_cli("damage", in_path, dmg_out, "--percent", "20"),
                        absent_path=dmg_out,
                    )

    def test_demo_subcommand_and_no_leftover_files(self) -> None:
        before = set(os.listdir(REPO_ROOT))
        proc = _run_cli("demo", cwd=REPO_ROOT)
        after = set(os.listdir(REPO_ROOT))
        stdout_text = self._assert_success(proc)
        for label in ("scattered 20%", "contiguous 20%", "truncated 25%", "20 byte flips", "1-byte delete", "flip+crop 50"):
            self.assertIn(label, stdout_text)
        self.assertIn("sha256=", stdout_text.lower())
        self.assertEqual(after, before, f"demo left files in repo root: {after - before}")

    def test_info_emits_health_map_png_and_geometry_transforms_recover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            cart_png = os.path.join(tmp, "cart.png")
            dmg_png = os.path.join(tmp, "dmg.png")
            map_png = os.path.join(tmp, "health.png")
            self._assert_success(_run_cli("pack", src, cart_png))
            self._assert_success(_run_cli("damage", cart_png, dmg_png, "--percent", "20", "--contiguous", "--seed", "42"))
            self._assert_success(_run_cli("info", dmg_png, map_png))
            with open(map_png, "rb") as fh:
                mw, mh, mrows = glassraid.decode_png(fh.read())
            self.assertEqual((mw, mh), (64, 255))
            self.assertEqual({r[0] for r in mrows}, {0, 160, 255})
            self.assertEqual(sum(r[0] == 0 for r in mrows), 51)

            with open(cart_png, "rb") as fh:
                cart_bytes = fh.read()
            orig = glassraid.open_cartridge(cart_bytes)
            _, _, rows = glassraid.decode_png(cart_bytes)
            shuffled = rows[:]
            random.Random(99).shuffle(shuffled)
            for transformed in (rows[::-1], rows[50:], rows[:-77], rows[::-1][30:-40], shuffled):
                self.assertEqual(glassraid.open_cartridge(glassraid.encode_png(transformed)), orig)

    def test_info_health_map_refuses_to_overwrite_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            cart_png = os.path.join(tmp, "c.png")
            other_png = os.path.join(tmp, "existing.png")
            new_map = os.path.join(tmp, "new_map.png")
            self._assert_success(_run_cli("pack", src, cart_png))
            self._assert_success(_run_cli("pack", src, other_png))
            with open(cart_png, "rb") as fh:
                cart_bytes = fh.read()
            with open(other_png, "rb") as fh:
                other_bytes = fh.read()

            self._assert_failure(_run_cli("info", cart_png, cart_png))
            with open(cart_png, "rb") as fh:
                self.assertEqual(fh.read(), cart_bytes)

            self._assert_failure(_run_cli("info", cart_png, other_png))
            with open(other_png, "rb") as fh:
                self.assertEqual(fh.read(), other_bytes)

            self._assert_success(_run_cli("info", cart_png, new_map))
            with open(new_map, "rb") as fh:
                mw, mh, _ = glassraid.decode_png(fh.read())
            self.assertEqual((mw, mh), (64, 255))

    def test_overwrite_contract_for_pack_damage_repair_and_info(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            _build_sample_tree(src)
            target = os.path.join(tmp, "target.png")
            with open(target, "wb") as fh:
                fh.write(b"old-sentinel")

            self._assert_failure(_run_cli("pack", src, target))
            with open(target, "rb") as fh:
                self.assertEqual(fh.read(), b"old-sentinel")

            os.remove(target)
            self._assert_success(_run_cli("pack", src, target))
            with open(target, "rb") as fh:
                packed_bytes = fh.read()
            orig = glassraid.open_cartridge(packed_bytes)

            self._assert_success(_run_cli("damage", target, target, "--percent", "20", "--seed", "42"))
            with open(target, "rb") as fh:
                dmg_bytes = fh.read()
            self.assertEqual(glassraid.open_cartridge(dmg_bytes), orig)

            self._assert_success(_run_cli("repair", target, target))
            with open(target, "rb") as fh:
                repaired_bytes = fh.read()
            self.assertEqual(repaired_bytes, packed_bytes)

            self._assert_failure(_run_cli("info", target, target))
            with open(target, "rb") as fh:
                self.assertEqual(fh.read(), repaired_bytes)

    def test_cli_pack_3arg_and_unpack_default_stem_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src")
            dest = os.path.join(tmp, "dest")
            os.makedirs(dest)
            _build_sample_tree(src)
            self._assert_success(_run_cli("pack", src, "my_archive", dest))
            cart_path = os.path.join(dest, "my_archive.png")
            self.assertTrue(os.path.isfile(cart_path))

            run_cwd = os.path.join(tmp, "cwd")
            os.makedirs(run_cwd)
            self._assert_success(_run_cli("unpack", cart_path, cwd=run_cwd))
            extracted = os.path.join(run_cwd, "my_archive")
            self.assertEqual(_snapshot_tree(extracted), _snapshot_tree(src))

    def test_ascii_only_console_output_with_non_ascii_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = os.path.join(tmp, "src_日本語_café")
            _build_sample_tree(src)
            cart_png = os.path.join(tmp, "cart_résumé_α.png")
            dmg_png = os.path.join(tmp, "dmg_λ_β.png")
            out_dir = os.path.join(tmp, "out_π_δ")

            self._assert_success(_run_cli("pack", src, cart_png))
            self._assert_success(
                _run_cli("damage", cart_png, dmg_png, "--percent", "10", "--seed", "5")
            )
            self._assert_success(_run_cli("info", dmg_png))
            self._assert_success(_run_cli("unpack", dmg_png, out_dir))
            self.assertEqual(_snapshot_tree(out_dir), _snapshot_tree(src))

            missing_non_ascii = os.path.join(tmp, "missing_café_日本語.png")
            self._assert_failure(_run_cli("info", missing_non_ascii))


if __name__ == "__main__":
    unittest.main()
