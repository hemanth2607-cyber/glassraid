"""Black-box acceptance tests for PNG codec and GRD1 row framing."""

import math
import os
import random
import struct
import sys
import unittest
import zlib

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import glassraid  # noqa: E402
from glassraid import (  # noqa: E402
    GlassRAIDError,
    RSCodec,
    decode_png,
    encode_png,
    frame_rows,
    unframe_rows,
)

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MAX_RAW_BYTES = getattr(glassraid, "MAX_RAW_BYTES", 64 * 1024 * 1024)


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
    return (
        struct.pack(">I", len(payload))
        + ctype
        + payload
        + struct.pack(">I", crc)
    )


def _build_png(chunks: list[tuple[bytes, bytes]]) -> bytes:
    return PNG_SIG + b"".join(_png_chunk(ct, pl) for ct, pl in chunks)


def _ihdr_payload(
    width: int,
    height: int,
    bit_depth: int = 8,
    color_type: int = 0,
    comp: int = 0,
    flt: int = 0,
    interlace: int = 0,
) -> bytes:
    return struct.pack(
        ">IIBBBBB", width, height, bit_depth, color_type, comp, flt, interlace
    )


def _build_grd_row(
    row_idx: int,
    k: int,
    m: int,
    stream_len: int,
    payload: bytes,
    magic: bytes = b"GRD1",
    flags: int = 0,
) -> bytes:
    hdr12 = struct.pack(">4sBBBBI", magic, row_idx, k, m, flags, stream_len)
    crc = zlib.crc32(payload, zlib.crc32(hdr12)) & 0xFFFFFFFF
    return hdr12 + struct.pack(">I", crc) + payload


class TestPNGCodec(unittest.TestCase):
    """Verify 8-bit grayscale PNG encoding, decoding, and malformed input rejection."""

    def test_png_round_trip_various_sizes_and_bytes(self) -> None:
        rng = random.Random(2026)
        cases = [
            ("1x1", [b"\x42"]),
            ("all_byte_values", [bytes(range(256)), bytes(reversed(range(256)))]),
            ("255x200", [rng.randbytes(200) for _ in range(255)]),
        ]
        for label, rows in cases:
            with self.subTest(case=label):
                png = encode_png(rows)
                self.assertTrue(png.startswith(PNG_SIG))
                width, height, decoded_rows = decode_png(png)
                self.assertEqual(height, len(rows))
                self.assertEqual(width, len(rows[0]))
                self.assertEqual(decoded_rows, rows)

    def test_multi_idat_png_decoding(self) -> None:
        rng = random.Random(99)
        width, height = 37, 19
        rows = [rng.randbytes(width) for _ in range(height)]
        raw = b"".join(b"\x00" + r for r in rows)
        compressed = zlib.compress(raw)
        self.assertGreater(len(compressed), 10)

        parts = [
            compressed[:1],
            compressed[1:7],
            compressed[7 : len(compressed) // 2],
            compressed[len(compressed) // 2 :],
        ]
        chunks = [
            (b"IHDR", _ihdr_payload(width, height)),
            *[(b"IDAT", p) for p in parts if p],
            (b"IEND", b""),
        ]
        png = _build_png(chunks)

        dec_w, dec_h, dec_rows = decode_png(png)
        self.assertEqual((dec_w, dec_h), (width, height))
        self.assertEqual(dec_rows, rows)

    def test_png_adaptive_filters_0_through_4_and_invalid_filter_rejection(self) -> None:
        def encode_scanline(ftype: int, row: bytes, prev: bytes) -> bytes:
            out = bytearray(len(row))
            for x, orig in enumerate(row):
                a = row[x - 1] if x > 0 else 0
                b = prev[x]
                c = prev[x - 1] if x > 0 else 0
                if ftype == 0:
                    pred = 0
                elif ftype == 1:
                    pred = a
                elif ftype == 2:
                    pred = b
                elif ftype == 3:
                    pred = (a + b) // 2
                elif ftype == 4:
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    if pa <= pb and pa <= pc:
                        pred = a
                    elif pb <= pc:
                        pred = b
                    else:
                        pred = c
                else:
                    raise ValueError(f"unexpected filter type {ftype}")
                out[x] = (orig - pred) & 0xFF
            return bytes([ftype]) + bytes(out)

        rng = random.Random(4242)
        width = 12
        rows = [
            bytes([0, 255, 128, 1, 250, 5, 10, 255, 0, 128, 127, 255]),
            bytes([255, 0, 128, 200, 10, 255, 0, 128, 254, 1, 255, 0]),
            bytes([0, 128, 255, 127, 255, 0, 128, 129, 1, 254, 0, 255]),
            bytes([128, 0, 255, 100, 200, 150, 50, 255, 0, 128, 10, 240]),
            bytes([200, 255, 128, 64, 192, 1, 254, 127, 129, 0, 255, 42]),
            # Column-0 boundary with non-zero b (200) and a=c=0, plus Paeth c/b/a branches
            bytes([0, 255, 200, 128, 5, 250, 128, 0, 255, 10, 200, 255]),
            bytes([255, 0, 128, 255, 0, 128, 64, 192, 1, 254, 0, 128]),
            *[rng.randbytes(width) for _ in range(5)],
        ]
        filters = [1, 2, 3, 4, 0, 4, 3, 0, 1, 2, 3, 4]
        self.assertEqual(len(rows), len(filters))
        self.assertEqual(set(filters), {0, 1, 2, 3, 4})
        for ftype in range(5):
            self.assertGreaterEqual(filters.count(ftype), 2)

        raw_parts = []
        prev = b"\x00" * width
        for ftype, row in zip(filters, rows):
            raw_parts.append(encode_scanline(ftype, row, prev))
            prev = row

        ihdr = _ihdr_payload(width, len(rows))
        png = _build_png(
            [
                (b"IHDR", ihdr),
                (b"IDAT", zlib.compress(b"".join(raw_parts))),
                (b"IEND", b""),
            ]
        )

        dec_w, dec_h, dec_rows = decode_png(png)
        self.assertEqual((dec_w, dec_h), (width, len(rows)))
        self.assertEqual(dec_rows, rows)

        for bad_ftype in (5, 255):
            with self.subTest(bad_filter=bad_ftype):
                bad_raw = b"".join(
                    [
                        encode_scanline(0, rows[0], b"\x00" * width),
                        bytes([bad_ftype]) + rows[1],
                    ]
                )
                bad_png = _build_png(
                    [
                        (b"IHDR", _ihdr_payload(width, 2)),
                        (b"IDAT", zlib.compress(bad_raw)),
                        (b"IEND", b""),
                    ]
                )
                with self.assertRaises(GlassRAIDError):
                    decode_png(bad_png)

    def test_png_rejection_cases(self) -> None:
        valid_rows = [bytes(range(16)), bytes(range(16, 32))]
        valid_png = encode_png(valid_rows)
        valid_raw = b"".join(b"\x00" + r for r in valid_rows)
        valid_comp = zlib.compress(valid_raw)
        ihdr = _ihdr_payload(16, 2)

        bad_crc_ihdr = bytearray(
            _build_png([(b"IHDR", ihdr), (b"IDAT", valid_comp), (b"IEND", b"")])
        )
        bad_crc_ihdr[8 + 4 + 4 + 13] ^= 0x01

        bad_crc_idat = bytearray(valid_png)
        bad_crc_idat[-13] ^= 0x80

        bad_filter_raw = b"\x05" + valid_rows[0] + b"\x00" + valid_rows[1]
        corrupt_zlib = bytearray(valid_comp)
        corrupt_zlib[len(corrupt_zlib) // 2] ^= 0xFF

        overflow_height = (MAX_RAW_BYTES // (1 + 65536)) + 2

        bad_inputs: list[tuple[str, bytes]] = [
            ("empty", b""),
            ("short_sig", b"\x89PNG\r\n"),
            ("bad_signature", b"NOTAPNG!" + valid_png[8:]),
            ("truncated_chunk_len", valid_png[:10]),
            ("truncated_chunk_body", valid_png[:20]),
            ("truncated_chunk_crc", valid_png[:-2]),
            ("bad_ihdr_crc", bytes(bad_crc_ihdr)),
            ("bad_idat_crc", bytes(bad_crc_idat)),
            (
                "idat_before_ihdr",
                _build_png(
                    [(b"IDAT", valid_comp), (b"IHDR", ihdr), (b"IEND", b"")]
                ),
            ),
            (
                "duplicate_ihdr",
                _build_png(
                    [
                        (b"IHDR", ihdr),
                        (b"IHDR", ihdr),
                        (b"IDAT", valid_comp),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "missing_ihdr",
                _build_png([(b"IDAT", valid_comp), (b"IEND", b"")]),
            ),
            (
                "missing_idat",
                _build_png([(b"IHDR", ihdr), (b"IEND", b"")]),
            ),
            (
                "missing_iend",
                _build_png([(b"IHDR", ihdr), (b"IDAT", valid_comp)]),
            ),
            (
                "rgba_color_type",
                _build_png(
                    [
                        (b"IHDR", _ihdr_payload(4, 2, bit_depth=8, color_type=6)),
                        (b"IDAT", zlib.compress(b"\x00" * 34)),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "bit_depth_16",
                _build_png(
                    [
                        (b"IHDR", _ihdr_payload(4, 2, bit_depth=16, color_type=0)),
                        (b"IDAT", zlib.compress(b"\x00" * 18)),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "zero_width",
                _build_png(
                    [
                        (b"IHDR", _ihdr_payload(0, 2)),
                        (b"IDAT", zlib.compress(b"\x00\x00")),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "zero_height",
                _build_png(
                    [
                        (b"IHDR", _ihdr_payload(2, 0)),
                        (b"IDAT", zlib.compress(b"")),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "unsupported_filter_byte",
                _build_png(
                    [
                        (b"IHDR", ihdr),
                        (b"IDAT", zlib.compress(bad_filter_raw)),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "corrupted_zlib",
                _build_png(
                    [
                        (b"IHDR", ihdr),
                        (b"IDAT", bytes(corrupt_zlib)),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "truncated_zlib_stream",
                _build_png(
                    [
                        (b"IHDR", ihdr),
                        (b"IDAT", valid_comp[:-4]),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "trailing_unused_data",
                _build_png(
                    [
                        (b"IHDR", ihdr),
                        (b"IDAT", valid_comp + b"\x00"),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "decompression_bomb_dimensions",
                _build_png(
                    [
                        (b"IHDR", _ihdr_payload(65536, overflow_height)),
                        (b"IDAT", zlib.compress(b"\x00")),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "decompression_bomb_payload_exceeds_ihdr",
                _build_png(
                    [
                        (b"IHDR", _ihdr_payload(8, 2)),
                        (b"IDAT", zlib.compress(b"\x00" * 512)),
                        (b"IEND", b""),
                    ]
                ),
            ),
            (
                "decompression_payload_shorter_than_ihdr",
                _build_png(
                    [
                        (b"IHDR", ihdr),
                        (b"IDAT", zlib.compress(valid_raw[:-5])),
                        (b"IEND", b""),
                    ]
                ),
            ),
        ]

        for label, payload in bad_inputs:
            with self.subTest(case=label):
                with self.assertRaises(GlassRAIDError):
                    decode_png(payload)


class TestRowFraming(unittest.TestCase):
    """Verify GRD1 row framing, erasure detection, and majority geometry vote."""

    def test_frame_unframe_round_trip_geometries(self) -> None:
        rng = random.Random(1234)
        for k, m, stream_len, shard_len in [
            (178, 77, 5000, math.ceil(5000 / 178)),
            (5, 3, 123, math.ceil(123 / 5)),
            (5, 3, 0, 16),
        ]:
            with self.subTest(k=k, m=m, stream_len=stream_len):
                shards = [rng.randbytes(shard_len) for _ in range(k + m)]
                rows = frame_rows(shards, k, m, stream_len)
                self.assertEqual(len(rows), k + m)
                for idx, row in enumerate(rows):
                    self.assertEqual(len(row), 16 + shard_len)
                    self.assertEqual(row[:4], b"GRD1")
                    self.assertEqual(row[4], idx)
                    self.assertEqual(row[5], k)
                    self.assertEqual(row[6], m)
                    self.assertEqual(row[7], 0)
                    self.assertEqual(
                        struct.unpack(">I", row[8:12])[0], stream_len
                    )
                    expected_crc = zlib.crc32(row[:12] + row[16:]) & 0xFFFFFFFF
                    self.assertEqual(
                        struct.unpack(">I", row[12:16])[0], expected_crc
                    )

                out_k, out_m, out_len, out_shards = unframe_rows(rows)
                self.assertEqual((out_k, out_m, out_len), (k, m, stream_len))
                self.assertEqual(out_shards, shards)

    def test_erasure_handling_for_corrupt_and_malformed_rows(self) -> None:
        k, m, stream_len = 5, 3, 100
        shard_len = math.ceil(stream_len / k)
        rng = random.Random(55)
        shards = [rng.randbytes(shard_len) for _ in range(k + m)]
        base_rows = frame_rows(shards, k, m, stream_len)

        def flip_byte(data: bytes, offset: int) -> bytes:
            buf = bytearray(data)
            buf[offset] ^= 0x01
            return bytes(buf)

        # Single-row corruption scenarios must erase only the affected row.
        single_cases: list[tuple[str, int, bytes]] = [
            ("wrong_magic_raw", 0, b"BAD!" + base_rows[0][4:]),
            (
                "wrong_magic_valid_crc",
                1,
                _build_grd_row(
                    1, k, m, stream_len, shards[1], magic=b"BAD1"
                ),
            ),
            (
                "nonzero_flags_valid_crc",
                2,
                _build_grd_row(2, k, m, stream_len, shards[2], flags=1),
            ),
            ("bad_crc_header_bitflip", 3, flip_byte(base_rows[3], 8)),
            ("bad_crc_payload_bitflip", 4, flip_byte(base_rows[4], 16)),
            ("truncated_row_under_16", 5, base_rows[5][:15]),
            ("empty_row", 6, b""),
            (
                "out_of_range_row_idx",
                7,
                _build_grd_row(k + m, k, m, stream_len, shards[7]),
            ),
            (
                "mismatched_payload_shorter",
                2,
                _build_grd_row(2, k, m, stream_len, shards[2][:-1]),
            ),
            (
                "mismatched_payload_longer",
                2,
                _build_grd_row(2, k, m, stream_len, shards[2] + b"\x00"),
            ),
        ]

        for label, idx, bad_row in single_cases:
            with self.subTest(case=label):
                rows = list(base_rows)
                rows[idx] = bad_row
                out_k, out_m, out_len, out_shards = unframe_rows(rows)
                self.assertEqual((out_k, out_m, out_len), (k, m, stream_len))
                expected = [
                    None if i == idx else shards[i] for i in range(k + m)
                ]
                self.assertEqual(out_shards, expected)

    def test_duplicate_valid_row_idx_keeps_first(self) -> None:
        k, m, stream_len = 5, 3, 100
        shard_len = math.ceil(stream_len / k)
        shards = [bytes([i + 10] * shard_len) for i in range(k + m)]
        rows = frame_rows(shards, k, m, stream_len)

        # Replace row 6 with a second valid row claiming row_idx=0 and distinct payload.
        dup_row_0 = _build_grd_row(0, k, m, stream_len, b"\xfe" * shard_len)
        rows[6] = dup_row_0

        out_k, out_m, out_len, out_shards = unframe_rows(rows)
        self.assertEqual((out_k, out_m, out_len), (k, m, stream_len))
        self.assertEqual(out_shards[0], shards[0])
        self.assertIsNone(out_shards[6])
        for i in range(k + m):
            if i != 6:
                self.assertEqual(out_shards[i], shards[i])

    def test_majority_geometry_disagreement_stream_len_positive_and_zero(self) -> None:
        rng = random.Random(777)

        # stream_len > 0: 6 rows agree on (5, 3, 100), 2 rows claim (4, 2, 40)
        shards_pos = [rng.randbytes(20) for _ in range(8)]
        rows_pos = frame_rows(shards_pos, 5, 3, 100)
        rows_pos[0] = _build_grd_row(0, 4, 2, 40, rng.randbytes(10))
        rows_pos[5] = _build_grd_row(1, 4, 2, 40, rng.randbytes(10))

        out_k, out_m, out_len, out_shards = unframe_rows(rows_pos)
        self.assertEqual((out_k, out_m, out_len), (5, 3, 100))
        self.assertEqual(
            out_shards,
            [
                None if i in (0, 5) else shards_pos[i]
                for i in range(8)
            ],
        )

        # stream_len == 0: 6 rows agree on (5, 3, 0), 2 rows claim (4, 2, 0)
        shards_zero = [rng.randbytes(16) for _ in range(8)]
        rows_zero = frame_rows(shards_zero, 5, 3, 0)
        rows_zero[1] = _build_grd_row(1, 4, 2, 0, rng.randbytes(16))
        rows_zero[7] = _build_grd_row(2, 4, 2, 0, rng.randbytes(16))

        out_k, out_m, out_len, out_shards = unframe_rows(rows_zero)
        self.assertEqual((out_k, out_m, out_len), (5, 3, 0))
        self.assertEqual(
            out_shards,
            [
                None if i in (1, 7) else shards_zero[i]
                for i in range(8)
            ],
        )

    def test_zero_valid_rows_raises_glassraid_error(self) -> None:
        bad_sets: list[tuple[str, list[bytes]]] = [
            ("empty_list", []),
            ("all_zero_rows", [b"\x00" * 32 for _ in range(8)]),
            ("all_truncated", [b"GRD1\x00\x05" for _ in range(8)]),
            (
                "all_bad_flags",
                [_build_grd_row(i, 5, 3, 80, b"a" * 16, flags=2) for i in range(8)],
            ),
            (
                "all_invalid_geometry_k0",
                [_build_grd_row(i, 0, 3, 80, b"a" * 16) for i in range(8)],
            ),
            (
                "all_invalid_geometry_sum_gt_255",
                [_build_grd_row(i, 200, 56, 80, b"a" * 16) for i in range(8)],
            ),
        ]
        for label, rows in bad_sets:
            with self.subTest(case=label):
                with self.assertRaises(GlassRAIDError):
                    unframe_rows(rows)


class TestRSFramingPNGIntegration(unittest.TestCase):
    """End-to-end RS + row framing + PNG round trip under 77 damaged rows."""

    def test_full_rs_framing_png_recovery_with_77_damaged_rows(self) -> None:
        codec = RSCodec(178, 77)
        stream_len = 8192
        rng = random.Random(202602)
        payload = rng.randbytes(stream_len)
        shard_len = math.ceil(stream_len / codec.k)
        padded = payload.ljust(codec.k * shard_len, b"\x00")
        data_shards = [
            padded[i * shard_len : (i + 1) * shard_len]
            for i in range(codec.k)
        ]

        encoded_shards = codec.encode(data_shards)
        framed_rows = frame_rows(encoded_shards, codec.k, codec.m, stream_len)
        png_bytes = encode_png(framed_rows)

        width, height, png_rows = decode_png(png_bytes)
        self.assertEqual(width, 16 + shard_len)
        self.assertEqual(height, 255)

        # Blank/corrupt 77 rows (mix of data and parity rows) and re-encode PNG.
        damaged_indices = set(rng.sample(range(178), 52)) | set(
            rng.sample(range(178, 255), 25)
        )
        self.assertEqual(len(damaged_indices), 77)
        damaged_rows = []
        for idx, row in enumerate(png_rows):
            if idx in damaged_indices:
                damaged_rows.append(b"\x00" * width if idx % 2 == 0 else bytes(b ^ 0x55 for b in row))
            else:
                damaged_rows.append(row)

        damaged_png = encode_png(damaged_rows)
        _, _, dec_rows = decode_png(damaged_png)
        rec_k, rec_m, rec_len, rec_shards = unframe_rows(dec_rows)
        self.assertEqual((rec_k, rec_m, rec_len), (codec.k, codec.m, stream_len))
        self.assertEqual(sum(s is None for s in rec_shards), 77)

        recovered_shards = codec.decode(rec_shards)
        self.assertEqual(recovered_shards, data_shards)
        self.assertEqual(b"".join(recovered_shards)[:stream_len], payload)


if __name__ == "__main__":
    unittest.main()
