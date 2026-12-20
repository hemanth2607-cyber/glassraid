"""Black-box acceptance tests for PNG codec and GRD1 row framing."""

import io
import math
import os
import random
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
from glassraid import (  # noqa: E402
    GlassRAIDError,
    RSCodec,
    build_cartridge,
    decode_png,
    encode_png,
    frame_rows,
    open_cartridge,
    pack_dir,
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
        bad_crc_iend = bytearray(valid_png)
        bad_crc_iend[-1] ^= 0x80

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
            ("truncated_ihdr_crc", valid_png[:32]),
            ("bad_ihdr_crc", bytes(bad_crc_ihdr)),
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
                "malformed_deflate_zero_recoverable_bytes",
                _build_png(
                    [
                        (b"IHDR", ihdr),
                        (b"IDAT", b"\x78\x9c\x06\x00\x00"),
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

        # R1 resilient-decoding checks: IDAT/IEND CRC mismatches, missing/truncated IEND,
        # missing Adler-32, trailing unused data, and mid-block deflate flips decode without failing.
        resilient_exact: list[tuple[str, bytes]] = [
            ("bad_idat_crc", bytes(bad_crc_idat)),
            ("bad_iend_crc", bytes(bad_crc_iend)),
            ("truncated_chunk_crc", valid_png[:-2]),
            (
                "missing_iend",
                _build_png([(b"IHDR", ihdr), (b"IDAT", valid_comp)]),
            ),
            (
                "truncated_multi_idat_header",
                _build_png([(b"IHDR", ihdr), (b"IDAT", valid_comp)]) + b"\x00\x00\x00\x04ID",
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
        ]
        for label, payload in resilient_exact:
            with self.subTest(resilient_case=label):
                self.assertEqual(decode_png(payload), (16, 2, valid_rows))

        with self.subTest(resilient_case="corrupted_zlib"):
            corrupt_png = _build_png(
                [(b"IHDR", ihdr), (b"IDAT", bytes(corrupt_zlib)), (b"IEND", b"")]
            )
            dec_w, dec_h, dec_rows = decode_png(corrupt_png)
            self.assertEqual((dec_w, dec_h), (16, 2))
            self.assertEqual(len(dec_rows), 2)
            self.assertTrue(all(len(r) == 16 for r in dec_rows))
            self.assertEqual(dec_rows[0], valid_rows[0])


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


class TestPNGBodyFaultInjection(unittest.TestCase):
    """R1 fault-injection checks: PNG body/CRC byte flips recover or fail cleanly via RS/SHA."""

    @staticmethod
    def _find_idat_span(png_bytes: bytes) -> tuple[int, int]:
        pos = 8
        while pos + 12 <= len(png_bytes):
            length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
            ctype = png_bytes[pos + 4 : pos + 8]
            body_start = pos + 8
            body_end = body_start + length
            if ctype == b"IDAT":
                return body_start, body_end
            pos = body_end + 4
        raise AssertionError("IDAT chunk not found")

    @staticmethod
    def _flip_offsets(data: bytes, offsets: list[int], mask: int = 0x5A) -> bytes:
        buf = bytearray(data)
        for off in offsets:
            buf[off] ^= mask
        return bytes(buf)

    def _build_fixture(self, tmp: str, kind: str) -> tuple[bytes, bytes, dict[str, bytes]]:
        src = os.path.join(tmp, f"src_{kind}")
        os.makedirs(src, exist_ok=True)
        if kind == "incompressible":
            files = {"random.bin": random.Random(101).randbytes(40000)}
        elif kind == "compressible_mixed":
            files = {
                "notes.txt": b"GlassRAID fault-injection text line.\n" * 600,
                "blob.bin": random.Random(202).randbytes(8000),
            }
        else:
            raise ValueError(f"unknown fixture kind {kind}")
        for name, content in files.items():
            with open(os.path.join(src, name), "wb") as fh:
                fh.write(content)
        return build_cartridge(src), pack_dir(src), files

    def _verify_cli_unpack(self, tmp: str, tag: str, png_bytes: bytes, files: dict[str, bytes]) -> None:
        png_path = os.path.join(tmp, f"{tag}.png")
        out_dir = os.path.join(tmp, f"out_{tag}")
        with open(png_path, "wb") as fh:
            fh.write(png_bytes)
        proc = subprocess.run(
            [sys.executable, GLASSRAID_PY, "unpack", png_path, out_dir],
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        for name, expected in files.items():
            with open(os.path.join(out_dir, name), "rb") as fh:
                self.assertEqual(fh.read(), expected)

    def test_random_idat_body_and_crc_flips_recover_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for kind in ("incompressible", "compressible_mixed"):
                cart, packed, files = self._build_fixture(tmp, kind)
                body_start, body_end = self._find_idat_span(cart)
                # Cover both IDAT body and its 4-byte chunk CRC.
                region = range(body_start, body_end + 4)

                for flip_count, seeds in ((1, (11, 12)), (10, (21, 22)), (25, (31, 32))):
                    for seed in seeds:
                        with self.subTest(kind=kind, flips=flip_count, seed=seed):
                            rng = random.Random(seed)
                            offsets = rng.sample(region, flip_count)
                            corrupted = self._flip_offsets(cart, offsets)
                            self.assertEqual(open_cartridge(corrupted), packed)
                            if seed in (11, 21, 31):
                                self._verify_cli_unpack(
                                    tmp, f"{kind}_{flip_count}_{seed}", corrupted, files
                                )

                # Extreme byte-flip burst: either recovers or fails cleanly on RS/SHA, never CRC/zlib.
                with self.subTest(kind=kind, flips=120):
                    offsets = random.Random(999).sample(region, 120)
                    corrupted = self._flip_offsets(cart, offsets)
                    try:
                        self.assertEqual(open_cartridge(corrupted), packed)
                    except GlassRAIDError as exc:
                        msg = str(exc).lower()
                        self.assertNotIn("chunk crc", msg)
                        self.assertNotIn("zlib", msg)
                        bad_png = os.path.join(tmp, f"{kind}_120.png")
                        bad_out = os.path.join(tmp, f"{kind}_120_out")
                        with open(bad_png, "wb") as fh:
                            fh.write(corrupted)
                        proc = subprocess.run(
                            [sys.executable, GLASSRAID_PY, "unpack", bad_png, bad_out],
                            capture_output=True,
                            check=False,
                        )
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertNotIn(b"Traceback", proc.stderr)
                        self.assertFalse(os.path.lexists(bad_out))

    def test_targeted_flips_filter_byte_bfinal_adler32_and_crc_recover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cart, packed, files = self._build_fixture(tmp, "incompressible")
            body_start, body_end = self._find_idat_span(cart)
            # In an incompressible stored-block Z_FULL_FLUSH stream:
            # body_start + 0..1: zlib header; +2: block0 header (BFINAL=0); +7: row0 filter byte (0x00)
            # body_end - 6: Z_FINISH BFINAL=1 empty block; body_end - 4..body_end: Adler-32 trailer
            self.assertEqual(cart[body_start + 2] & 0x06, 0x00)
            self.assertEqual(cart[body_start + 7], 0x00)

            cases = [
                ("idat_crc", body_end + 2, 0x80),
                ("iend_crc", len(cart) - 1, 0x80),
                ("adler32_trailer", body_end - 2, 0xFF),
                ("bfinal_z_finish", body_end - 6, 0x01),
                ("bfinal_interior_block", body_start + 2, 0x01),
                ("row_filter_byte", body_start + 7, 0x05),
            ]
            for label, offset, mask in cases:
                with self.subTest(target=label):
                    corrupted = self._flip_offsets(cart, [offset], mask=mask)
                    self.assertEqual(open_cartridge(corrupted), packed)
                    self._verify_cli_unpack(tmp, f"targeted_{label}", corrupted, files)

    def test_truncation_length_corruption_and_indels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for kind in ("incompressible", "compressible_mixed"):
                cart, packed, files = self._build_fixture(tmp, kind)
                body_start, body_end = self._find_idat_span(cart)
                len_pos = body_start - 8

                for pct in (99, 80, 75, 70):
                    with self.subTest(kind=kind, trunc_pct=pct):
                        cut = cart[: len(cart) * pct // 100]
                        self.assertEqual(open_cartridge(cut), packed)
                        if pct == 70:
                            self._verify_cli_unpack(tmp, f"{kind}_trunc70", cut, files)

                with self.subTest(kind=kind, trunc_pct=60):
                    cut60 = cart[: len(cart) * 60 // 100]
                    with self.assertRaises(GlassRAIDError):
                        open_cartridge(cut60)
                    bad_png = os.path.join(tmp, f"{kind}_trunc60.png")
                    bad_out = os.path.join(tmp, f"{kind}_trunc60_out")
                    with open(bad_png, "wb") as fh:
                        fh.write(cut60)
                    proc = subprocess.run(
                        [sys.executable, GLASSRAID_PY, "unpack", bad_png, bad_out],
                        capture_output=True,
                        check=False,
                    )
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertNotIn(b"Traceback", proc.stderr)
                    self.assertFalse(os.path.lexists(bad_out))

                # Inflated AND shrunk IDAT length bytes recover all rows (including length=0).
                for b_idx, mask in ((0, 0x80), (1, 0x01), (3, 0x01)):
                    with self.subTest(kind=kind, len_byte=b_idx, mask=mask):
                        mut = bytearray(cart)
                        mut[len_pos + b_idx] ^= mask
                        self.assertEqual(open_cartridge(bytes(mut)), packed)
                with self.subTest(kind=kind, len_zero=True):
                    mut0 = bytearray(cart)
                    struct.pack_into(">I", mut0, len_pos, 0)
                    self.assertEqual(open_cartridge(bytes(mut0)), packed)

                # Multi-IDAT with shrunk 1st chunk or corrupted 2nd chunk type, plus tEXt after IDAT.
                ihdr = cart[16:29]
                idat_bytes = cart[body_start:body_end]
                mid_idat = len(idat_bytes) // 2
                c1 = _png_chunk(b"IDAT", idat_bytes[:mid_idat])
                c2 = _png_chunk(b"IDAT", idat_bytes[mid_idat:])
                with self.subTest(kind=kind, multi_idat_shrunk=True):
                    m_png = bytearray(_build_png([(b"IHDR", ihdr)]) + c1 + c2 + _png_chunk(b"IEND", b""))
                    struct.pack_into(">I", m_png, 33, max(0, mid_idat - 2000))
                    self.assertEqual(open_cartridge(bytes(m_png)), packed)
                with self.subTest(kind=kind, multi_idat_bad_ctype=True):
                    m_png2 = bytearray(_build_png([(b"IHDR", ihdr)]) + c1 + c2 + _png_chunk(b"IEND", b""))
                    m_png2[33 + len(c1) + 6] = 0x00
                    self.assertEqual(open_cartridge(bytes(m_png2)), packed)
                with self.subTest(kind=kind, text_after_idat=True):
                    t_png = _build_png([
                        (b"IHDR", ihdr),
                        (b"IDAT", idat_bytes),
                        (b"tEXt", b"Comment\x00glassraid"),
                        (b"IEND", b""),
                    ])
                    self.assertEqual(open_cartridge(t_png), packed)

                # Single-byte deletions and insertions inside IDAT stay isolated to 1-2 rows.
                offsets = sorted({
                    body_start,
                    body_start + (body_end - body_start) // 4,
                    body_start + (body_end - body_start) // 2,
                    body_start + 3 * (body_end - body_start) // 4,
                    body_end - 5,
                })
                for off in offsets:
                    with self.subTest(kind=kind, indel_offset=off - body_start):
                        self.assertEqual(open_cartridge(cart[:off] + cart[off + 1 :]), packed)
                        self.assertEqual(open_cartridge(cart[:off] + b"\x42" + cart[off:]), packed)
                for span in (2, 5, 20):
                    with self.subTest(kind=kind, multi_indel=span):
                        mid = body_start + (body_end - body_start) // 2
                        self.assertEqual(open_cartridge(cart[:mid] + cart[mid + span :]), packed)
                        self.assertEqual(open_cartridge(cart[:mid] + b"X" * span + cart[mid:]), packed)

            # Truncating a small PNG at every byte offset only succeeds or raises GlassRAIDError.
            tiny_png = encode_png([bytes(range(16)), bytes(range(16, 32))])
            for cut_len in range(len(tiny_png) + 1):
                with self.subTest(tiny_cut=cut_len):
                    try:
                        w, h, rows = decode_png(tiny_png[:cut_len])
                        self.assertEqual((w, h), (16, 2))
                        self.assertEqual(len(rows), 2)
                    except GlassRAIDError:
                        pass

    def test_zdec_adversarial_marker_runs_stay_linear(self) -> None:
        import time

        ihdr = _ihdr_payload(2047, 255)
        cases = [
            ("empty_stored_blocks", b"\x78\x9c" + (b"\x00\x00\x00\xff\xff" * 2000) + b"\xff"),
            ("one_byte_stored_blocks", b"\x78\x9c" + (b"\x00\x01\x00\xfe\xffA\x00\x00\x00\xff\xff" * 2000) + b"\xff"),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                png = _build_png([(b"IHDR", ihdr), (b"IDAT", payload), (b"IEND", b"")])
                t0 = time.perf_counter()
                with self.assertRaises(GlassRAIDError):
                    decode_png(png)
                self.assertLess(time.perf_counter() - t0, 1.0)

    def test_idat_chunk_type_single_bit_flips_recover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cart, packed, _ = self._build_fixture(tmp, "incompressible")
            pos = cart.index(b"IDAT")
            for bi in range(4):
                for bit in range(8):
                    mutated = bytearray(cart)
                    mutated[pos + bi] ^= 1 << bit
                    with self.subTest(byte=bi, bit=bit):
                        self.assertEqual(open_cartridge(bytes(mutated)), packed)

    def test_tiny_corrupt_png_with_grd1_bytes_raises_glassraid_error(self) -> None:
        ihdr = _ihdr_payload(8, 8)
        corrupt_idat = b"\x78\x9cBAD" + b"GRD1" * 10
        png = _build_png([(b"IHDR", ihdr), (b"IDAT", corrupt_idat), (b"IEND", b"")])
        with self.assertRaises(GlassRAIDError):
            decode_png(png)

    def test_idat_four_byte_type_wipe_upper_and_lower_recover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cart, packed, _ = self._build_fixture(tmp, "incompressible")
            pos = cart.index(b"IDAT")
            for replacement in (b"XXXX", b"xxxx", b"PLTE"):
                mutated = bytearray(cart)
                mutated[pos : pos + 4] = replacement
                with self.subTest(replacement=replacement):
                    self.assertEqual(open_cartridge(bytes(mutated)), packed)

    def test_unknown_critical_chunks_rejected_while_ancillary_skipped(self) -> None:
        rows = [bytes(range(16)), bytes(range(16, 32))]
        ihdr = _ihdr_payload(16, 2)
        idat = zlib.compress(b"".join(b"\x00" + r for r in rows))
        for ctype, payload in ((b"PLTE", b"\x00\x00\x00"), (b"FOOB", b"data")):
            with self.subTest(critical=ctype):
                bad_png = _build_png([(b"IHDR", ihdr), (ctype, payload), (b"IDAT", idat), (b"IEND", b"")])
                with self.assertRaises(GlassRAIDError):
                    decode_png(bad_png)
        for ctype, payload in ((b"tEXt", b"k\x00v"), (b"pHYs", b"\x00\x00\x0b\x13\x00\x00\x0b\x13\x01")):
            with self.subTest(ancillary=ctype):
                ok_png = _build_png([(b"IHDR", ihdr), (ctype, payload), (b"IDAT", idat), (b"IEND", b"")])
                self.assertEqual(decode_png(ok_png), (16, 2, rows))

    def test_carver_grd1_marker_flood_stays_linear(self) -> None:
        import time

        ihdr = _ihdr_payload(50000, 10)
        flood = b"\x78\x9c" + b"GRD1\x00\x01\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00" * 40000
        png = _build_png([(b"IHDR", ihdr), (b"IDAT", flood), (b"IEND", b"")])
        t0 = time.perf_counter()
        with self.assertRaises(GlassRAIDError):
            decode_png(png)
        self.assertLess(time.perf_counter() - t0, 1.0)

    def test_zdec_forgive_rejects_oversized_raw_deflate(self) -> None:
        # Build a raw-deflate stream (> limit) wrapped with a corrupted 2-byte zlib header so the
        # primary zlib decompressor raises zlib.error and hits the forgive raw-deflate fallback.
        co = zlib.compressobj(wbits=-15)
        raw_stream = co.compress(b"A" * 200) + co.flush()
        corrupt_zlib = b"\x00\x00" + raw_stream
        with self.assertRaises(GlassRAIDError):
            glassraid._zdec(corrupt_zlib, limit=100, forgive=True)


if __name__ == "__main__":
    unittest.main()
