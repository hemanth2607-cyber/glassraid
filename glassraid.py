"""GlassRAID: corruption-tolerant archive using systematic Cauchy Reed-Solomon over GF(2^8)."""

K, M, N = 178, 77, 255
_MUL_TABLES = {}


class GlassRAIDError(ValueError):
    """Single custom exception for all expected GlassRAID failures."""


EXP, LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    EXP[_i] = EXP[_i + 255] = _x
    LOG[_x] = _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)
EXP[510], EXP[511] = EXP[0], EXP[1]
EXP, LOG = tuple(EXP), tuple(LOG)


def gf_mul(a, b):
    """Multiply two elements in GF(2^8) using EXP and LOG lookup tables."""
    return 0 if a == 0 or b == 0 else EXP[LOG[a] + LOG[b]]


def gf_inv(a):
    """Return the multiplicative inverse of a nonzero GF(2^8) element."""
    if isinstance(a, bool) or not isinstance(a, int) or not (0 < a < 256):
        raise GlassRAIDError("gf_inv(0) undefined")
    return EXP[255 - LOG[a]]


def gf_mul_table(coeff):
    """Return a cached 256-byte translation table multiplying every byte by coeff in GF(2^8)."""
    if isinstance(coeff, bool) or not isinstance(coeff, int) or not (0 <= coeff < 256):
        raise GlassRAIDError(f"invalid GF(2^8) coefficient: {coeff!r}")
    if coeff not in _MUL_TABLES:
        _MUL_TABLES[coeff] = bytes(gf_mul(coeff, b) for b in range(256))
    return _MUL_TABLES[coeff]


def _to_bytes(shard):
    """Validate that shard is bytes-like and return an immutable bytes object."""
    if not isinstance(shard, (bytes, bytearray, memoryview)):
        raise GlassRAIDError("shard must be bytes, bytearray, or memoryview")
    return shard if isinstance(shard, bytes) else bytes(shard)


def _norm_shards(shards, expected_count, allow_none=False):
    """Validate shard count, bytes-like types, and equal lengths."""
    if len(shards) != expected_count:
        raise GlassRAIDError(f"expected {expected_count} shards, got {len(shards)}")
    norm = [None if (allow_none and s is None) else _to_bytes(s) for s in shards]
    present = [s for s in norm if s is not None]
    if present and any(len(s) != len(present[0]) for s in present):
        raise GlassRAIDError("all shards must have equal length")
    return norm, (len(present[0]) if present else 0)


def _dot_bytes(row, cols, shards, shard_len, base=None):
    """Accumulate XOR of row[c] * shards[c] over GF(2^8) as one integer and convert to bytes."""
    acc = 0 if base is None else int.from_bytes(base, "big")
    for c in cols:
        coeff = row[c]
        if coeff:
            term = shards[c] if coeff == 1 else shards[c].translate(gf_mul_table(coeff))
            acc ^= int.from_bytes(term, "big")
    return acc.to_bytes(shard_len, "big")


class RSCodec:
    """Systematic Cauchy Reed-Solomon erasure codec over GF(2^8)."""

    def __init__(self, k=K, m=M):
        """Initialize codec for k data shards and m parity shards (k + m <= 255)."""
        if any(isinstance(v, bool) or not isinstance(v, int) for v in (k, m)) or k < 1 or m < 1 or k + m > 255:
            raise GlassRAIDError(f"invalid RS geometry: k={k}, m={m}")
        self.k, self.m, self.n = k, m, k + m
        self.parity = [[gf_inv((k + r) ^ c) for c in range(k)] for r in range(m)]

    def encode(self, shards):
        """Encode k equal-length data shards into k + m shards (data followed by Cauchy parity)."""
        data, shard_len = _norm_shards(shards, self.k)
        cols = range(self.k)
        return data + [_dot_bytes(self.parity[r], cols, data, shard_len) for r in range(self.m)]

    def decode(self, shards):
        """Recover the k data shards from k + m shards where missing shards are None."""
        norm, shard_len = _norm_shards(shards, self.n, allow_none=True)
        surviving = sum(s is not None for s in norm)
        if surviving < self.k:
            raise GlassRAIDError(f"too many lost shards: need {self.k}, got {surviving}")
        missing = [c for c in range(self.k) if norm[c] is None]
        if not missing:
            return norm[:self.k]
        present_data = [c for c in range(self.k) if norm[c] is not None]
        d = len(missing)
        used_parity = [r for r in range(self.m) if norm[self.k + r] is not None][:d]
        rhs_vec = [_dot_bytes(self.parity[r], present_data, norm, shard_len, norm[self.k + r]) for r in used_parity]
        mat = [[self.parity[r][c] for c in missing] for r in used_parity]
        for col in range(d):
            piv = next((r for r in range(col, d) if mat[r][col] != 0), -1)
            if piv < 0:
                raise GlassRAIDError("singular decoding matrix")
            if piv != col:
                mat[col], mat[piv] = mat[piv], mat[col]
                rhs_vec[col], rhs_vec[piv] = rhs_vec[piv], rhs_vec[col]
            if mat[col][col] != 1:
                tbl = gf_mul_table(gf_inv(mat[col][col]))
                mat[col] = [tbl[v] for v in mat[col]]
                rhs_vec[col] = rhs_vec[col].translate(tbl)
            for r in range(d):
                factor = mat[r][col]
                if r == col or factor == 0:
                    continue
                tbl = None if factor == 1 else gf_mul_table(factor)
                mat[r] = [a ^ (b if tbl is None else tbl[b]) for a, b in zip(mat[r], mat[col])]
                term = rhs_vec[col] if tbl is None else rhs_vec[col].translate(tbl)
                rhs_vec[r] = (int.from_bytes(rhs_vec[r], "big") ^ int.from_bytes(term, "big")).to_bytes(
                    shard_len, "big")
        out = norm[:self.k]
        for j, c in enumerate(missing):
            out[c] = rhs_vec[j]
        return out
