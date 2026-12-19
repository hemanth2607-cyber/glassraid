"""GlassRAID: corruption-tolerant archive using systematic Cauchy Reed-Solomon over GF(2^8)."""

import math
import struct
import zlib
from collections import Counter

K, M, N = 178, 77, 255
MAGIC, HDR_FMT, PNG_SIG = b"GRD1", ">4sBBBBII", b"\x89PNG\r\n\x1a\n"
MAX_RAW_BYTES = 64 * 1024 * 1024
_MUL_TABLES = {}


class GlassRAIDError(ValueError):
    """Single custom exception for all expected GlassRAID failures."""


EXP, LOG, _x = [0] * 512, [0] * 256, 1
for _i in range(255):
    EXP[_i] = EXP[_i + 255] = _x
    LOG[_x] = _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)
EXP[510:] = EXP[:2]


def gf_mul(a, b):
    """Multiply two elements in GF(2^8) using EXP and LOG lookup tables."""
    return 0 if a == 0 or b == 0 else EXP[LOG[a] + LOG[b]]


def gf_inv(a):
    """Return the multiplicative inverse of a nonzero GF(2^8) element."""
    if a <= 0 or a >= 256:
        raise GlassRAIDError(f"gf_inv({a}) undefined")
    return EXP[255 - LOG[a]]


def gf_mul_table(coeff):
    """Return a cached 256-byte translation table multiplying every byte by coeff in GF(2^8)."""
    if coeff not in _MUL_TABLES:
        _MUL_TABLES[coeff] = bytes(gf_mul(coeff, b) for b in range(256))
    return _MUL_TABLES[coeff]


def _norm_shards(shards, expected, allow_none=False):
    """Validate shard count and equal lengths among present shards."""
    if len(shards) != expected or (not allow_none and any(s is None for s in shards)):
        raise GlassRAIDError(f"expected {expected} shards")
    lens = {len(s) for s in shards if s is not None}
    if len(lens) > 1:
        raise GlassRAIDError("all shards must have equal length")
    return list(shards), (lens.pop() if lens else 0)


def _dot_bytes(row, cols, shards, shard_len, base=None):
    """Accumulate XOR of row[c] * shards[c] over GF(2^8) as one integer and convert to bytes."""
    acc = int.from_bytes(base, "big") if base else 0
    for c in cols:
        if coeff := row[c]:
            term = shards[c] if coeff == 1 else shards[c].translate(gf_mul_table(coeff))
            acc ^= int.from_bytes(term, "big")
    return acc.to_bytes(shard_len, "big")


class RSCodec:
    """Systematic Cauchy Reed-Solomon erasure codec over GF(2^8)."""

    def __init__(self, k=K, m=M):
        """Initialize codec for k data shards and m parity shards (k + m <= 255)."""
        if k < 1 or m < 1 or k + m > 255:
            raise GlassRAIDError(f"invalid RS geometry: k={k}, m={m}")
        self.k, self.m, self.n = k, m, k + m
        self.parity = [[gf_inv((k + r) ^ c) for c in range(k)] for r in range(m)]

    def encode(self, shards):
        """Encode k equal-length data shards into k + m shards (data followed by Cauchy parity)."""
        data, shard_len = _norm_shards(shards, self.k)
        return data + [_dot_bytes(row, range(self.k), data, shard_len) for row in self.parity]

    def decode(self, shards):
        """Recover the k data shards from k + m shards where missing shards are None."""
        norm, slen = _norm_shards(shards, self.n, allow_none=True)
        missing = [c for c in range(self.k) if norm[c] is None]
        d = len(missing)
        used_parity = [r for r in range(self.m) if norm[self.k + r] is not None][:d]
        if len(used_parity) < d:
            raise GlassRAIDError(f"too many lost shards: need {self.k}")
        present = [c for c in range(self.k) if norm[c] is not None]
        rhs = [_dot_bytes(self.parity[r], present, norm, slen, norm[self.k + r]) for r in used_parity]
        mat = [[self.parity[r][c] for c in missing] for r in used_parity]
        for col in range(d):
            piv = next((r for r in range(col, d) if mat[r][col]), -1)
            if piv < 0:
                raise GlassRAIDError("singular decoding matrix")
            mat[col], mat[piv], rhs[col], rhs[piv] = mat[piv], mat[col], rhs[piv], rhs[col]
            if mat[col][col] != 1:
                tbl = gf_mul_table(gf_inv(mat[col][col]))
                mat[col], rhs[col] = [tbl[v] for v in mat[col]], rhs[col].translate(tbl)
            for r in range(d):
                if r != col and (factor := mat[r][col]):
                    tbl = gf_mul_table(factor)
                    mat[r] = [a ^ tbl[b] for a, b in zip(mat[r], mat[col])]
                    rhs[r] = _dot_bytes([factor], [0], [rhs[col]], slen, rhs[r])
        rec = dict(zip(missing, rhs))
        return [rec.get(c, norm[c]) for c in range(self.k)]


def _crc(prefix, data):
    """Compute unsigned 32-bit CRC over prefix followed by data."""
    return zlib.crc32(data, zlib.crc32(prefix)) & 0xFFFFFFFF


def frame_rows(shards, k=K, m=M, stream_len=0):
    """Prepend a 16-byte GRD1 header with CRC32 to each shard to produce PNG scanline rows."""
    hdrs = [struct.pack(">4sBBBBI", MAGIC, idx, k, m, 0, stream_len) for idx in range(k + m)]
    return [h + struct.pack(">I", _crc(h, p)) + p for h, p in zip(hdrs, shards)]


def unframe_rows(rows):
    """Validate GRD1 row headers/CRCs, resolve geometry by majority vote, and extract shards."""
    valid = []
    for row in rows:
        if len(row) >= 16:
            magic, idx, rk, rm, flags, rlen, rcrc = struct.unpack_from(HDR_FMT, row)
            p = row[16:]
            if (magic == MAGIC and flags == 0 and rk >= 1 <= rm
                    and idx < rk + rm <= 255 and _crc(row[:12], p) == rcrc):
                valid.append((idx, rk, rm, rlen, p))
    if not valid:
        raise GlassRAIDError("no valid GlassRAID rows found")
    counts = Counter((rk, rm, rlen) for _, rk, rm, rlen, _ in valid)
    k, m, slen = max(counts, key=lambda g: (counts[g], g[:2] == (K, M)))
    matched = [(idx, p) for idx, rk, rm, rlen, p in valid if (rk, rm, rlen) == (k, m, slen)]
    exp_len = math.ceil(slen / k) if slen else Counter(len(p) for _, p in matched).most_common(1)[0][0]
    shards = [None] * (k + m)
    for idx, payload in matched:
        if len(payload) == exp_len and shards[idx] is None:
            shards[idx] = payload
    return k, m, slen, shards


def _png_chunk(ctype, data):
    """Build a single PNG chunk with 4-byte length, 4-byte type, data, and CRC32."""
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", _crc(ctype, data))


def encode_png(rows):
    """Encode equal-length byte rows as an 8-bit grayscale filter-0 PNG image."""
    if not rows or not rows[0] or any(len(r) != len(rows[0]) for r in rows):
        raise GlassRAIDError("PNG rows must be non-empty and equal length")
    ihdr = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 0, 0, 0, 0)
    idat = zlib.compress(b"".join(b"\x00" + r for r in rows))
    return PNG_SIG + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _unfilter_row(ftype, scan, prev):
    """Reverse PNG scanline filter 0..4 for 8-bit grayscale (bpp=1)."""
    if ftype == 0:
        return scan
    if ftype > 4:
        raise GlassRAIDError("unsupported PNG filter")
    out, a, c = bytearray(len(scan)), 0, 0
    for i, (x, b) in enumerate(zip(scan, prev)):
        if ftype == 4:
            pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
            pred = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
        else:
            pred = a if ftype == 1 else (b if ftype == 2 else (a + b) >> 1)
        a = out[i] = (x + pred) & 0xFF
        c = b
    return bytes(out)


def decode_png(data):
    """Decode an 8-bit grayscale PNG (filters 0..4), validating chunks, CRCs, and raw size."""
    if data[:8] != PNG_SIG:
        raise GlassRAIDError("not a PNG file")
    pos, ihdr, idats, ctype = 8, None, [], None
    try:
        while pos < len(data):
            length, ctype = struct.unpack_from(">I4s", data, pos)
            end = pos + 12 + length
            (rcrc,), chunk, pos = struct.unpack_from(">I", data, end - 4), data[pos + 8 : end - 4], end
            if _crc(ctype, chunk) != rcrc:
                raise GlassRAIDError("PNG chunk CRC mismatch")
            if ctype == b"IHDR":
                w, h, *fmt = struct.unpack(">IIBBBBB", chunk)
                if ihdr or w == 0 or h == 0 or fmt != [8, 0, 0, 0, 0] or h * (1 + w) > MAX_RAW_BYTES:
                    raise GlassRAIDError("invalid or unsupported IHDR")
                ihdr = (w, h)
            elif ihdr is None:
                raise GlassRAIDError("missing IHDR chunk")
            elif ctype == b"IDAT":
                idats.append(chunk)
            elif ctype == b"IEND":
                break
        if ihdr is None or ctype != b"IEND" or not idats:
            raise GlassRAIDError("incomplete PNG stream")
        width, height = ihdr
        stride, expected_raw = 1 + width, height * (1 + width)
        dec = zlib.decompressobj()
        raw = dec.decompress(b"".join(idats), expected_raw + 1)
    except (struct.error, zlib.error) as exc:
        raise GlassRAIDError(f"PNG error: {exc}") from exc
    if len(raw) != expected_raw or not dec.eof or dec.unconsumed_tail or dec.unused_data:
        raise GlassRAIDError("corrupt PNG image data")
    rows, prev = [], b"\x00" * width
    for off in range(0, expected_raw, stride):
        prev = _unfilter_row(raw[off], raw[off + 1 : off + stride], prev)
        rows.append(prev)
    return width, height, rows
