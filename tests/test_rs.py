"""Black-box unit and performance tests for GF(2^8) and systematic Cauchy RS."""

import itertools
import math
import os
import random
import sys
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from glassraid import (  # noqa: E402
    EXP,
    K,
    LOG,
    M,
    N,
    GlassRAIDError,
    RSCodec,
    gf_inv,
    gf_mul,
)


class TestGF256(unittest.TestCase):
    """Verify GF(2^8) tables (poly 0x11D) and scalar field operations."""

    def test_tables_structure_and_primitive_poly(self) -> None:
        self.assertEqual(len(EXP), 512)
        self.assertEqual(len(LOG), 256)
        self.assertEqual(EXP[0], 1)
        self.assertEqual(EXP[1], 2)
        self.assertEqual(EXP[8], 0x1D)
        self.assertEqual(EXP[255], 1)
        self.assertEqual(EXP[510], EXP[0])
        self.assertEqual(EXP[511], EXP[1])
        self.assertEqual(LOG[0], 0)

        for i in range(255):
            self.assertEqual(EXP[i + 255], EXP[i])
            self.assertEqual(LOG[EXP[i]], i)
            self.assertTrue(1 <= EXP[i] <= 255)

        self.assertEqual(set(EXP[:255]), set(range(1, 256)))
        for val in LOG:
            self.assertTrue(0 <= val < 255)

    def test_gf_mul_identities_and_inverse(self) -> None:
        for a in range(256):
            self.assertEqual(gf_mul(a, 0), 0)
            self.assertEqual(gf_mul(0, a), 0)
            self.assertEqual(gf_mul(a, 1), a)
            self.assertEqual(gf_mul(1, a), a)

        for a in range(1, 256):
            inv = gf_inv(a)
            self.assertTrue(1 <= inv <= 255)
            self.assertEqual(gf_mul(a, inv), 1)
            self.assertEqual(gf_inv(inv), a)

    def test_gf_mul_field_axioms(self) -> None:
        for a in range(256):
            for b in range(a, 256):
                self.assertEqual(gf_mul(a, b), gf_mul(b, a))

        rng = random.Random(2026)
        samples = [0, 1, 2, 0x1D, 127, 128, 254, 255] + [
            rng.randrange(256) for _ in range(24)
        ]
        for a in samples:
            for b in samples[:12]:
                for c in samples[12:24]:
                    self.assertEqual(
                        gf_mul(gf_mul(a, b), c),
                        gf_mul(a, gf_mul(b, c)),
                    )
                    self.assertEqual(
                        gf_mul(a, b ^ c),
                        gf_mul(a, b) ^ gf_mul(a, c),
                    )

    def test_gf_inv_invalid_inputs_raise_value_error(self) -> None:
        self.assertTrue(issubclass(GlassRAIDError, ValueError))
        invalid_inputs = [0, -1, -255, 256, 1000]
        for bad in invalid_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    gf_inv(bad)

    def test_gf_mul_table_cache_hit_does_not_recompute(self) -> None:
        from unittest import mock
        import glassraid

        first = glassraid.gf_mul_table(0x53)
        with mock.patch.object(glassraid, "gf_mul", side_effect=AssertionError("recomputed cached table")):
            second = glassraid.gf_mul_table(0x53)
        self.assertIs(first, second)


class TestRSCodec(unittest.TestCase):
    """Verify systematic Cauchy Reed-Solomon encoding, decoding, and bounds."""

    def test_default_geometry_constants(self) -> None:
        self.assertEqual(K, 178)
        self.assertEqual(M, 77)
        self.assertEqual(N, 255)
        codec = RSCodec()
        self.assertEqual(codec.k, 178)
        self.assertEqual(codec.m, 77)
        self.assertEqual(codec.n, 255)

    def test_invalid_parameters_raise_value_error(self) -> None:
        bad_params = [
            (0, 1),
            (-1, 5),
            (1, 0),
            (5, -2),
            (200, 56),
            (255, 1),
        ]
        for k, m in bad_params:
            with self.subTest(k=k, m=m):
                with self.assertRaises(ValueError):
                    RSCodec(k, m)

    def test_all_56_three_shard_losses_on_rs_5_3(self) -> None:
        codec = RSCodec(5, 3)
        rng = random.Random(101)
        shards = [rng.randbytes(64) for _ in range(5)]
        encoded = codec.encode(shards)
        self.assertEqual(len(encoded), 8)
        self.assertEqual(encoded[:5], shards)

        combos = list(itertools.combinations(range(8), 3))
        self.assertEqual(len(combos), 56)
        for erased in combos:
            with self.subTest(erased=erased):
                corrupted = [
                    None if idx in erased else encoded[idx]
                    for idx in range(8)
                ]
                recovered = codec.decode(corrupted)
                self.assertEqual(recovered, shards)

        for loss_count in (0, 1, 2):
            for erased in itertools.combinations(range(8), loss_count):
                corrupted = [
                    None if idx in erased else encoded[idx]
                    for idx in range(8)
                ]
                self.assertEqual(codec.decode(corrupted), shards)

    def test_more_than_m_losses_raise_value_error(self) -> None:
        small = RSCodec(5, 3)
        small_shards = [bytes([i] * 16) for i in range(5)]
        small_enc = small.encode(small_shards)
        for erased in ((0, 1, 2, 3), (0, 2, 5, 7), tuple(range(8))):
            with self.subTest(codec="5_3", erased=erased):
                corrupted = [
                    None if i in erased else small_enc[i] for i in range(8)
                ]
                with self.assertRaises(ValueError):
                    small.decode(corrupted)

        full = RSCodec(178, 77)
        full_shards = [bytes([i % 256] * 32) for i in range(178)]
        full_enc = full.encode(full_shards)
        for erased in (
            tuple(range(78)),
            tuple(range(177, 255)),
            tuple(range(0, 255, 3))[:78],
            tuple(range(255)),
        ):
            with self.subTest(codec="178_77", count=len(erased)):
                corrupted = [
                    None if i in erased else full_enc[i] for i in range(255)
                ]
                with self.assertRaises(ValueError):
                    full.decode(corrupted)

    def test_invalid_shard_counts_and_mismatched_lengths(self) -> None:
        codec = RSCodec(5, 3)
        valid = [b"abcd" for _ in range(5)]
        encoded = codec.encode(valid)

        for bad_encode in (
            [],
            valid[:4],
            valid + [b"abcd"],
            [b"abcd", b"abcd", b"abc", b"abcd", b"abcd"],
            [b"abcd", b"abcde", b"abcd", b"abcd", b"abcd"],
        ):
            with self.subTest(op="encode", n=len(bad_encode)):
                with self.assertRaises(ValueError):
                    codec.encode(bad_encode)

        for bad_decode in (
            [],
            encoded[:7],
            encoded + [b"abcd"],
            [b"abc"] + encoded[1:],
            encoded[:6] + [b"abcde", encoded[7]],
        ):
            with self.subTest(op="decode", n=len(bad_decode)):
                with self.assertRaises(ValueError):
                    codec.decode(bad_decode)

    def test_1mb_encode_decode_recovery_and_speed(self) -> None:
        codec = RSCodec(178, 77)
        payload_size = 1024 * 1024
        payload = random.Random(77).randbytes(payload_size)
        shard_len = math.ceil(payload_size / codec.k)
        padded = payload.ljust(codec.k * shard_len, b"\x00")
        shards = [
            padded[i * shard_len : (i + 1) * shard_len]
            for i in range(codec.k)
        ]

        t0 = time.perf_counter()
        encoded = codec.encode(shards)
        t_enc = time.perf_counter() - t0
        self.assertEqual(len(encoded), 255)

        worst_case = [None if i < 77 else encoded[i] for i in range(255)]
        t1 = time.perf_counter()
        recovered_worst = codec.decode(worst_case)
        t_dec_worst = time.perf_counter() - t1
        self.assertEqual(b"".join(recovered_worst)[:payload_size], payload)

        rng = random.Random(42)
        mixed_erased = set(rng.sample(range(178), 50)) | set(
            rng.sample(range(178, 255), 27)
        )
        self.assertEqual(len(mixed_erased), 77)
        mixed_case = [
            None if i in mixed_erased else encoded[i] for i in range(255)
        ]
        t2 = time.perf_counter()
        recovered_mixed = codec.decode(mixed_case)
        t_dec_mixed = time.perf_counter() - t2
        self.assertEqual(b"".join(recovered_mixed)[:payload_size], payload)

        worst_total = t_enc + t_dec_worst
        mixed_total = t_enc + t_dec_mixed
        print(
            f"\n1MB RS(178,77) timing: encode={t_enc:.3f}s, "
            f"decode_worst77={t_dec_worst:.3f}s (total={worst_total:.3f}s), "
            f"decode_mixed77={t_dec_mixed:.3f}s (total={mixed_total:.3f}s)",
            flush=True,
        )
        self.assertLess(worst_total, 5.0)
        self.assertLess(mixed_total, 5.0)


if __name__ == "__main__":
    unittest.main()
