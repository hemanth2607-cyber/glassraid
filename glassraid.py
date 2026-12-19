"""GlassRAID: corruption-tolerant archive using systematic Cauchy Reed-Solomon over GF(2^8)."""

import math, struct, zlib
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
    if coeff < 0 or coeff >= 256:
        raise GlassRAIDError(f"invalid GF(2^8) coefficient: {coeff}")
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
        norm, shard_len = _norm_shards(shards, self.n, allow_none=True)
        missing = [c for c in range(self.k) if norm[c] is None]
        if not missing:
            return norm[:self.k]
        d = len(missing)
        used_parity = [r for r in range(self.m) if norm[self.k + r] is not None][:d]
        if len(used_parity) < d:
            raise GlassRAIDError(f"too many lost shards: need {self.k}")
        present_data = [c for c in range(self.k) if norm[c] is not None]
        rhs = [_dot_bytes(self.parity[r], present_data, norm, shard_len, norm[self.k + r]) for r in used_parity]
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
                    tbl = None if factor == 1 else gf_mul_table(factor)
                    mat[r] = [a ^ (b if tbl is None else tbl[b]) for a, b in zip(mat[r], mat[col])]
                    term = rhs[col] if tbl is None else rhs[col].translate(tbl)
                    rhs[r] = (int.from_bytes(rhs[r], "big") ^ int.from_bytes(term, "big")).to_bytes(shard_len, "big")
        for c, val in zip(missing, rhs):
            norm[c] = val
        return norm[:self.k]


def _crc(prefix, data):
    """Compute unsigned 32-bit CRC over prefix followed by data."""
    return zlib.crc32(data, zlib.crc32(prefix)) & 0xFFFFFFFF


def frame_rows(shards, k=K, m=M, stream_len=0):
    """Prepend a 16-byte GRD1 header with CRC32 to each shard to produce PNG scanline rows."""
    if k < 1 or m < 1 or k + m > 255 or not (0 <= stream_len < 1 << 32) or len(shards) != k + m:
        raise GlassRAIDError("invalid framing parameters")
    hdrs = [struct.pack(">4sBBBBI", MAGIC, idx, k, m, 0, stream_len) for idx in range(k + m)]
    return [h + struct.pack(">I", _crc(h, p)) + p for h, p in zip(hdrs, shards)]


def unframe_rows(rows):
    """Validate GRD1 row headers/CRCs, resolve geometry by majority vote, and extract shards."""
    valid = []
    for row in rows:
        if len(row) >= 16:
            magic, idx, rk, rm, flags, rlen, rcrc = struct.unpack_from(HDR_FMT, row)
            payload = row[16:]
            if (magic == MAGIC and flags == 0 and 1 <= rk and 1 <= rm and rk + rm <= 255
                    and idx < rk + rm and _crc(row[:12], payload) == rcrc):
                valid.append((idx, rk, rm, rlen, payload))
    if not valid:
        raise GlassRAIDError("no valid GlassRAID rows found")
    counts = Counter((rk, rm, rlen) for _, rk, rm, rlen, _ in valid)
    k, m, stream_len = max(counts, key=lambda g: (counts[g], g[:2] == (K, M)))
    matched = [(idx, p) for idx, rk, rm, rlen, p in valid if (rk, rm, rlen) == (k, m, stream_len)]
    expected_len = math.ceil(stream_len / k) if stream_len else Counter(len(p) for _, p in matched).most_common(1)[0][0]
    shards = [None] * (k + m)
    for idx, payload in matched:
        if len(payload) == expected_len and shards[idx] is None:
            shards[idx] = payload
    return k, m, stream_len, shards


def _png_chunk(ctype, data):
    """Build a single PNG chunk with 4-byte length, 4-byte type, data, and CRC32."""
    return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", _crc(ctype, data))


def encode_png(rows):
    """Encode equal-length byte rows as an 8-bit grayscale filter-0 PNG image."""
    height = len(rows)
    if height < 1 or not rows[0] or any(len(r) != len(rows[0]) for r in rows):
        raise GlassRAIDError("PNG rows must be non-empty and equal length")
    ihdr = struct.pack(">IIBBBBB", len(rows[0]), height, 8, 0, 0, 0, 0)
    raw = b"".join(b"\x00" + r for r in rows)
    return PNG_SIG + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", zlib.compress(raw)) + _png_chunk(b"IEND", b"")


def decode_png(data):
    """Decode an 8-bit grayscale filter-0 PNG image, validating chunks, CRCs, and raw size."""
    if data[:8] != PNG_SIG:
        raise GlassRAIDError("not a PNG file")
    pos, ihdr, idats, ctype = 8, None, [], None
    try:
        while pos < len(data):
            length, ctype = struct.unpack_from(">I4s", data, pos)
            end = pos + 12 + length
            if end > len(data):
                raise GlassRAIDError("truncated PNG chunk")
            chunk, (rcrc,) = data[pos + 8 : end - 4], struct.unpack_from(">I", data, end - 4)
            pos = end
            if _crc(ctype, chunk) != rcrc:
                raise GlassRAIDError("PNG chunk CRC mismatch")
            if ihdr is None:
                if ctype != b"IHDR" or length != 13:
                    raise GlassRAIDError("missing or invalid IHDR chunk")
                w, h, *fmt = struct.unpack(">IIBBBBB", chunk)
                if w == 0 or h == 0 or fmt != [8, 0, 0, 0, 0] or h * (1 + w) > MAX_RAW_BYTES:
                    raise GlassRAIDError("unsupported or oversized PNG")
                ihdr = (w, h)
            elif ctype == b"IHDR":
                raise GlassRAIDError("duplicate IHDR chunk")
            elif ctype == b"IDAT":
                idats.append(chunk)
            elif ctype == b"IEND":
                if length:
                    raise GlassRAIDError("invalid IEND chunk")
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
    if any(raw[off] != 0 for off in range(0, expected_raw, stride)):
        raise GlassRAIDError("unsupported PNG filter")
    return width, height, [raw[off + 1 : off + stride] for off in range(0, expected_raw, stride)]
