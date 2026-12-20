"""Tests for the repair command: a damaged cartridge is rebuilt with every row (and all redundancy) restored."""

import inspect
import os
import random
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GLASSRAID_PY = os.path.join(REPO_ROOT, "glassraid.py")
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import glassraid  # noqa: E402


def _cli(*args):
    return subprocess.run([sys.executable, GLASSRAID_PY, *args], capture_output=True, check=False)


def _bad_rows(png_bytes):
    shards = glassraid.unframe_rows(glassraid.decode_png(png_bytes)[2])[3]
    return sum(s is None for s in shards)


class TestRepair(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = os.path.join(self.tmp.name, "src")
        os.makedirs(os.path.join(self.src, "sub"))
        with open(os.path.join(self.src, "a.bin"), "wb") as fh:
            fh.write(random.Random(5).randbytes(40000))
        with open(os.path.join(self.src, "sub", "b.txt"), "wb") as fh:
            fh.write(b"hello " * 300)
        self.cart = os.path.join(self.tmp.name, "cart.png")
        self.assertEqual(_cli("pack", self.src, self.cart).returncode, 0)

    def _read(self, path):
        with open(path, "rb") as fh:
            return fh.read()

    def test_repair_restores_a_damaged_cartridge_bit_for_bit(self):
        for flags in ([], ["--contiguous"]):
            with self.subTest(flags=flags):
                damaged = os.path.join(self.tmp.name, "damaged.png")
                fixed = os.path.join(self.tmp.name, "fixed.png")
                self.assertEqual(_cli("damage", self.cart, damaged, "--percent", "30", "--seed", "3", *flags).returncode, 0)
                self.assertEqual(_bad_rows(self._read(damaged)), 77)
                proc = _cli("repair", damaged, fixed)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(_bad_rows(self._read(fixed)), 0)
                self.assertEqual(self._read(fixed), self._read(self.cart))
                os.remove(fixed)

    def test_repair_of_unrecoverable_cartridge_fails_cleanly_and_writes_nothing(self):
        damaged = os.path.join(self.tmp.name, "damaged.png")
        fixed = os.path.join(self.tmp.name, "fixed.png")
        self.assertEqual(_cli("damage", self.cart, damaged, "--percent", "35", "--seed", "3").returncode, 0)
        proc = _cli("repair", damaged, fixed)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(b"Traceback", proc.stderr)
        self.assertFalse(os.path.lexists(fixed))

    def test_repair_rejects_non_cartridge_input_without_output(self):
        fixed = os.path.join(self.tmp.name, "fixed.png")
        for bad in (os.path.join(self.tmp.name, "missing.png"), self.src):
            with self.subTest(bad=bad):
                proc = _cli("repair", bad, fixed)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn(b"Traceback", proc.stderr)
                self.assertFalse(os.path.lexists(fixed))

    def test_repaired_cartridge_survives_a_second_round_of_damage(self):
        damaged, fixed, again = (os.path.join(self.tmp.name, n) for n in ("d1.png", "f.png", "d2.png"))
        _cli("damage", self.cart, damaged, "--percent", "30", "--seed", "1")
        _cli("repair", damaged, fixed)
        _cli("damage", fixed, again, "--percent", "30", "--seed", "2")
        out = os.path.join(self.tmp.name, "out")
        self.assertEqual(_cli("unpack", again, out).returncode, 0)
        self.assertEqual(self._read(os.path.join(out, "sub", "b.txt")), b"hello " * 300)

    def test_repair_in_place_restores_damaged_cartridge_without_temp_files(self):
        target_dir = os.path.join(self.tmp.name, "inplace_dir")
        os.makedirs(target_dir)
        target = os.path.join(target_dir, "cart.png")
        self.assertEqual(_cli("damage", self.cart, target, "--percent", "30", "--seed", "4").returncode, 0)
        self.assertEqual(_bad_rows(self._read(target)), 77)

        before = set(os.listdir(target_dir))
        proc = _cli("repair", target, target)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        self.assertEqual(_bad_rows(self._read(target)), 0)
        self.assertEqual(self._read(target), self._read(self.cart))
        self.assertEqual(set(os.listdir(target_dir)), before)

    def test_repair_failure_preserves_existing_destination_and_cleans_temp_files(self):
        dst_dir = os.path.join(self.tmp.name, "dst_dir")
        os.makedirs(dst_dir)
        existing = os.path.join(dst_dir, "existing.png")
        sentinel = b"KEEP_EXISTING_BYTES_INTACT" * 16
        with open(existing, "wb") as fh:
            fh.write(sentinel)

        damaged35 = os.path.join(self.tmp.name, "damaged35.png")
        self.assertEqual(_cli("damage", self.cart, damaged35, "--percent", "35", "--seed", "3").returncode, 0)
        before = set(os.listdir(dst_dir))
        proc = _cli("repair", damaged35, existing)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn(b"Traceback", proc.stderr)
        self.assertEqual(self._read(existing), sentinel)
        self.assertEqual(set(os.listdir(dst_dir)), before)

        damaged20 = os.path.join(self.tmp.name, "damaged20.png")
        self.assertEqual(_cli("damage", self.cart, damaged20, "--percent", "20", "--seed", "5").returncode, 0)
        args = glassraid.build_parser().parse_args(["repair", damaged20, existing])
        before = set(os.listdir(dst_dir))
        with mock.patch("os.replace", side_effect=OSError("simulated disk full")):
            with self.assertRaises(glassraid.GlassRAIDError):
                if hasattr(args, "func"):
                    args.func(args)
                elif len(inspect.signature(glassraid.cmd_repair).parameters) == 1:
                    glassraid.cmd_repair(args)
                else:
                    glassraid.cmd_repair(damaged20, existing)
        self.assertEqual(self._read(existing), sentinel)
        self.assertEqual(set(os.listdir(dst_dir)), before)

    def test_atomic_write_permissions_and_readonly_cleanup(self):
        dst_dir = os.path.join(self.tmp.name, "perm_dir")
        os.makedirs(dst_dir)
        out_png = os.path.join(dst_dir, "new.png")
        self.assertEqual(_cli("pack", self.src, out_png).returncode, 0)
        if os.name == "nt":
            # Verify replacing a read-only target fails cleanly with no leftover temp file.
            ro_target = os.path.join(dst_dir, "readonly.png")
            damaged = os.path.join(dst_dir, "damaged.png")
            self.assertEqual(_cli("damage", self.cart, damaged, "--percent", "10", "--seed", "1").returncode, 0)
            with open(ro_target, "wb") as fh:
                fh.write(b"KEEP")
            os.chmod(ro_target, stat.S_IREAD)
            before = set(os.listdir(dst_dir))
            try:
                proc = _cli("repair", damaged, ro_target)
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn(b"Traceback", proc.stderr)
                self.assertEqual(self._read(ro_target), b"KEEP")
                self.assertEqual(set(os.listdir(dst_dir)), before)
            finally:
                os.chmod(ro_target, stat.S_IREAD | stat.S_IWRITE)
        else:
            # POSIX: new files explicitly receive 0644 (regardless of umask), never mutating os.umask.
            umask_script = (
                "import os, subprocess, sys\n"
                "os.umask(0o022)\n"
                "subprocess.check_call([sys.executable, sys.argv[1], 'pack', sys.argv[2], sys.argv[3]])\n"
                "os.umask(0o077)\n"
                "subprocess.check_call([sys.executable, sys.argv[1], 'pack', sys.argv[2], sys.argv[4]])\n"
            )
            p_022 = os.path.join(dst_dir, "u022.png")
            p_077 = os.path.join(dst_dir, "u077.png")
            subprocess.check_call([sys.executable, "-c", umask_script, GLASSRAID_PY, self.src, p_022, p_077])
            self.assertEqual(stat.S_IMODE(os.stat(p_022).st_mode), 0o644)
            self.assertEqual(stat.S_IMODE(os.stat(p_077).st_mode), 0o644)

            for mode in (0o644, 0o640, 0o600):
                with self.subTest(preserve_mode=oct(mode)):
                    tgt = os.path.join(dst_dir, f"m_{mode:o}.png")
                    self.assertEqual(_cli("damage", self.cart, tgt, "--percent", "10", "--seed", "1").returncode, 0)
                    os.chmod(tgt, mode)
                    self.assertEqual(_cli("repair", tgt, tgt).returncode, 0)
                    self.assertEqual(stat.S_IMODE(os.stat(tgt).st_mode), mode)

    def test_atomic_io_mode_contract_without_umask_mutation(self):
        dst_dir = os.path.join(self.tmp.name, "io_contract")
        os.makedirs(dst_dir)
        target = os.path.join(dst_dir, "t.png")
        real_open = os.open
        cases = [
            ("new_file", None, 0o600, [0o644]),
            ("existing_0600", 0o100600, 0o600, [0o600]),
            ("existing_0664", 0o100664, 0o600, [0o664]),
            ("existing_0444", 0o100444, 0o600, [0o444]),
            ("existing_setuid_04644", 0o104644, 0o600, [0o644]),
            ("existing_setgid_sticky_03755", 0o103755, 0o600, [0o755]),
            ("symlink_0777", 0o120777, 0o600, [0o644]),
        ]
        for label, fake_mode, exp_open, exp_chmod in cases:
            with self.subTest(case=label):
                open_modes, chmod_modes = [], []

                def _spy_open(cand, fl, mode=0o777):
                    open_modes.append(mode)
                    return real_open(cand, fl, mode)

                def _spy_chmod(cand, mode):
                    chmod_modes.append(mode)

                st_res = (
                    FileNotFoundError("vanished")
                    if fake_mode is None
                    else os.stat_result((fake_mode, 0, 0, 1, 0, 0, 10, 0, 0, 0))
                )
                lstat_kw = (
                    {"side_effect": st_res}
                    if isinstance(st_res, Exception)
                    else {"return_value": st_res}
                )
                isfile_val = fake_mode is not None and (fake_mode & 0o170000) == 0o100000
                islink_val = fake_mode is not None and (fake_mode & 0o170000) == 0o120000
                with mock.patch("os.umask", side_effect=AssertionError("os.umask must not be called")), \
                        mock.patch("os.path.isfile", return_value=isfile_val), \
                        mock.patch("os.path.islink", return_value=islink_val), \
                        mock.patch("os.lstat", **lstat_kw), \
                        mock.patch("os.name", "posix"), \
                        mock.patch("os.open", side_effect=_spy_open), \
                        mock.patch("os.chmod", side_effect=_spy_chmod):
                    glassraid._io(target, b"line1\nline2", atomic=True)
                self.assertEqual(open_modes, [exp_open])
                self.assertEqual(chmod_modes, exp_chmod)
                self.assertEqual(self._read(target), b"line1\nline2")
                self.assertEqual(os.listdir(dst_dir), ["t.png"])


if __name__ == "__main__":
    unittest.main()
