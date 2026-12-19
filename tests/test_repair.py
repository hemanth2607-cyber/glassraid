"""Tests for the repair command: a damaged cartridge is rebuilt with every row (and all redundancy) restored."""

import os
import random
import subprocess
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main()
