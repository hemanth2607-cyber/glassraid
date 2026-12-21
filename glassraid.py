"""GlassRAID: self-healing single-file PNG archive using Cauchy Reed-Solomon over GF(2^8)."""

import argparse, collections, hashlib, io, math, os, random, stat, struct, sys, tarfile, tempfile, zlib

K, M, N, MAGIC, HDR_FMT, PNG_SIG = 178, 77, 255, b"GRD1", ">4sBBBBII", b"\x89PNG\r\n\x1a\n"
MAX_RAW_BYTES, MAX_PACKED_BYTES, MAX_MEMBERS, _MT = 64 * 1024 * 1024, 8 * 1024 * 1024, 10000, {}
_WIN_RES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


class GlassRAIDError(ValueError):
    """Single custom exception for all expected GlassRAID failures."""


def _chk(cond, msg, obj=None):
    """Raise GlassRAIDError if cond is false, formatting obj with ascii() only on failure."""
    if not cond: raise GlassRAIDError(msg if obj is None else f"{msg}: {ascii(obj)}")


EXP, LOG, _x = [0] * 512, [0] * 256, 1
for _i in range(255):
    EXP[_i], EXP[_i + 255], LOG[_x] = _x, _x, _i
    _x = (_x << 1) ^ (0x11D if _x & 0x80 else 0)
EXP[510:] = EXP[:2]


def gf_mul(a, b): return 0 if a == 0 or b == 0 else EXP[LOG[a] + LOG[b]]


def gf_inv(a):
    """Return the multiplicative inverse of a nonzero GF(2^8) element."""
    _chk(type(a) is int and 0 < a < 256, f"gf_inv({a}) undefined")
    return EXP[255 - LOG[a]]


def gf_mul_table(coeff): return _MT.get(coeff) or _MT.setdefault(coeff, bytes(gf_mul(coeff, b) for b in range(256)))


def _norm_shards(shards, expected, allow_none=False):
    """Validate shard count and equal lengths among present shards."""
    _chk(len(shards) == expected and (allow_none or None not in shards), f"expected {expected} shards")
    lens = {len(s) for s in shards if s is not None}
    _chk(len(lens) <= 1, "all shards must have equal length")
    return list(shards), (lens.pop() if lens else 0)


def _dot_bytes(row, cols, shards, shard_len, base=None):
    """Accumulate XOR of row[c] * shards[c] over GF(2^8) as one integer and convert to bytes."""
    acc = int.from_bytes(base, "big") if base else 0
    for c in cols:
        if row[c]:
            acc ^= int.from_bytes(shards[c] if row[c] == 1 else shards[c].translate(gf_mul_table(row[c])), "big")
    return acc.to_bytes(shard_len, "big")


class RSCodec:
    """Systematic Cauchy Reed-Solomon erasure codec over GF(2^8)."""

    def __init__(self, k=K, m=M):
        """Initialize codec for k data shards and m parity shards (k + m <= 255)."""
        _chk(type(k) is int and type(m) is int and k > 0 and m > 0 and k + m <= 255, "invalid RS geometry")
        self.k, self.m, self.n = k, m, k + m
        self.parity = [[gf_inv((k + r) ^ c) for c in range(k)] for r in range(m)]

    def encode(self, shards):
        """Encode k equal-length data shards into k + m shards (data followed by Cauchy parity)."""
        data, slen = _norm_shards(shards, self.k)
        return data + [_dot_bytes(row, range(self.k), data, slen) for row in self.parity]

    def decode(self, shards):
        """Recover the k data shards from k + m shards where missing shards are None."""
        norm, slen = _norm_shards(shards, self.n, allow_none=True)
        miss, have = [c for c in range(self.k) if norm[c] is None], [c for c in range(self.k) if norm[c] is not None]
        used = [r for r in range(self.m) if norm[self.k + r] is not None][:len(miss)]
        _chk(len(used) >= len(miss), f"too many lost shards: need {self.k}")
        rhs = [_dot_bytes(self.parity[r], have, norm, slen, norm[self.k + r]) for r in used]
        mat = [[self.parity[r][c] for c in miss] for r in used]
        for col in range(len(miss)):
            piv = next(r for r in range(col, len(miss)) if mat[r][col])
            mat[col], mat[piv], rhs[col], rhs[piv] = mat[piv], mat[col], rhs[piv], rhs[col]
            tbl = gf_mul_table(gf_inv(mat[col][col]))
            mat[col], rhs[col] = [tbl[v] for v in mat[col]], rhs[col].translate(tbl)
            for r in range(len(miss)):
                if r != col and mat[r][col]:
                    tbl = gf_mul_table(mat[r][col])
                    rhs[r] = _dot_bytes([mat[r][col]], [0], [rhs[col]], slen, rhs[r])
                    mat[r] = [a ^ tbl[b] for a, b in zip(mat[r], mat[col])]
        return [dict(zip(miss, rhs)).get(c, norm[c]) for c in range(self.k)]


def _crc(prefix, data): return zlib.crc32(data, zlib.crc32(prefix)) & 0xFFFFFFFF


def frame_rows(shards, k=K, m=M, stream_len=0):
    """Prepend a 16-byte GRD1 header with CRC32 to each shard to produce PNG scanline rows."""
    hdrs = [struct.pack(">4sBBBBI", MAGIC, idx, k, m, 0, stream_len) for idx in range(k + m)]
    return [h + struct.pack(">I", _crc(h, p)) + p for h, p in zip(hdrs, shards)]


def unframe_rows(rows):
    """Validate GRD1 row headers/CRCs, resolve geometry by majority vote, and extract shards."""
    groups = {}
    for row in rows:
        if len(row) >= 16:
            magic, idx, rk, rm, flags, rlen, rcrc = struct.unpack_from(HDR_FMT, row)
            if magic == MAGIC and not flags and rk and rm and idx < rk + rm <= 255 and _crc(row[:12], row[16:]) == rcrc:
                groups.setdefault((rk, rm, rlen), {}).setdefault(idx, row[16:])
    _chk(groups, "no valid GlassRAID rows found")
    (k, m, slen), matched = max(groups.items(), key=lambda kv: (len(kv[1]), kv[0][:2] == (K, M)))
    exp_len = math.ceil(slen / k) if slen else collections.Counter(map(len, matched.values())).most_common(1)[0][0]
    return k, m, slen, [matched[i] if i in matched and len(matched[i]) == exp_len else None for i in range(k + m)]


def _png_chunk(ctype, data): return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", _crc(ctype, data))


def encode_png(rows):
    """Encode equal-length byte rows as an 8-bit grayscale filter-0 PNG (one stored block per row)."""
    _chk(rows and rows[0] and all(len(r) == len(rows[0]) for r in rows), "invalid PNG rows")
    ihdr = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 0, 0, 0, 0)
    co = zlib.compressobj(level=0)
    idat = b"".join(co.compress(b"\x00" + r) + co.flush(zlib.Z_FULL_FLUSH) for r in rows) + co.flush(zlib.Z_FINISH)
    return PNG_SIG + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _unfilter_row(ftype, scan, prev):
    """Reverse PNG scanline filter 0..4 for 8-bit grayscale (bpp=1)."""
    if ftype == 0: return scan
    out, a, c = bytearray(len(scan)), 0, 0
    for i, (x, b) in enumerate(zip(scan, prev)):
        p = a + b - c
        paeth = min((abs(p - a), 0, a), (abs(p - b), 1, b), (abs(p - c), 2, c))[2]
        a, c = (x + (a, b, (a + b) >> 1, paeth)[ftype - 1]) & 0xFF, b
        out[i] = a
    return bytes(out)


def decode_png(data):
    """Decode an 8-bit grayscale PNG (filters 0..4), carving intact GRD1 rows on any container/header damage."""
    _chk(len(data) <= MAX_RAW_BYTES, "PNG too large")
    pos, w, h, idats, bad_c = 8, 0, 0, [], False
    try:
        _chk(data[:8] == PNG_SIG, "not a PNG file")
        while pos + 12 <= len(data):
            length, ctype = struct.unpack_from(">I4s", data, pos)
            end = min(pos + 12 + length, len(data))
            rcrc, chunk, pos = int.from_bytes(data[end - 4 : end], "big"), data[pos + 8 : end - 4], end
            if ctype == b"IHDR":
                _chk(len(chunk) == 13 and _crc(ctype, chunk) == rcrc, "PNG chunk CRC mismatch")
                nw, nh, *fmt = struct.unpack(">IIBBBBB", chunk)
                # 4096-row cap blocks tiny-PNG row bombs. 64<<20 == MAX_RAW_BYTES.
                _chk(not w and nw and 0 < nh <= 4096 and fmt == [8, 0, 0, 0, 0] and nh*(1+nw) <= 64<<20, "bad PNG IHDR")
                w, h = nw, nh
            elif w and ctype == b"IDAT": idats.append(chunk)
            elif ctype == b"IEND": break
            elif not (ctype[0] & 0x20): bad_c = True
        _chk(w > 0 and idats and not bad_c, "incomplete PNG stream" if not w else "unsupported PNG chunk")
        raw, clean = _zdec(b"".join(idats), h * (1 + w), exact=True), True
    except GlassRAIDError as exc:
        # Carve GRD1 rows before rejecting unknown critical chunks or bad headers so sig/IHDR/IDAT wipes recover.
        carved, cpos, budget = [], data.find(MAGIC), max(65536, 4 * len(data))
        while budget > 0 and 0 <= cpos <= len(data) - 16:
            _, idx, rk, rm, flags, rlen, rcrc = struct.unpack_from(HDR_FMT, data, cpos)
            rw = w or (16 + math.ceil(rlen / rk) if rk and 32 < rlen <= MAX_PACKED_BYTES + 32 else 0)
            row = data[cpos : cpos + rw] if rw >= 16 and cpos + rw <= len(data) else b""
            hit = bool(row) and not flags and rk and rm and idx < rk + rm <= 255
            budget -= rw if hit else 0
            hit = hit and _crc(row[:12], row[16:]) == rcrc
            if hit: carved.append(row)
            cpos = data.find(MAGIC, cpos + (rw if hit else 1))
        if carved: return w or len(carved[0]), h or len(carved), carved
        if not w or not idats or bad_c or str(exc) == "bad compressed size": raise
        raw, clean = _zdec(b"".join(idats), h * (1 + w), forgive=True), False
    rows, prev, stride = [], b"\x00" * w, 1 + w
    for off in range(0, h * stride, stride):
        _chk(raw[off] <= 4 or not clean, "unsupported PNG filter")
        prev = b"\x00" * w if raw[off] > 4 else _unfilter_row(raw[off], raw[off + 1 : off + stride], prev)
        rows.append(prev)
    return w, h, rows


def _zdec(data, limit, exact=False, forgive=False):
    """Decompress zlib data up to limit. forgive=True tolerates corrupt trailer/tail on raw deflate."""
    raw = b""
    try:
        dec = zlib.decompressobj()
        raw = dec.decompress(data, limit + 1)
        if dec.eof and not dec.unconsumed_tail and not dec.unused_data:
            _chk(len(raw) == limit if exact else len(raw) <= limit, "bad compressed size")
            return raw
    except zlib.error as exc:
        _chk(forgive, f"zlib error: {ascii(str(exc))}")
    _chk(forgive and len(raw) <= limit, "bad compressed data")
    try: out = zlib.decompressobj(-15).decompress(data[2:], limit + 1)
    except zlib.error: out = raw[:limit]
    _chk(out and len(out) <= limit, "bad compressed data")
    return out.ljust(limit, b"\x00")


def _io(path, data=None, atomic=False, limit=MAX_RAW_BYTES):
    """Read or write binary file data (optionally atomic with fsync), wrapping OSError into GlassRAIDError."""
    tmp = None
    try:
        if data is None or not atomic:
            with open(path, "rb" if data is None else "wb") as fh:
                return fh.read(-1 if limit is None else limit + 1) if data is None else fh.write(data)
        mode = os.lstat(path).st_mode & 0o777 if os.path.isfile(path) and not os.path.islink(path) else None
        with tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)), delete=False, buffering=0) as fh:
            tmp = fh.name
            while data: data = data[fh.write(data):]
            os.fsync(fh.fileno())
        os.chmod(tmp, (0o644 if mode is None else mode) | (0o200 if os.name == "nt" else 0))
        os.replace(tmp, path)
    except OSError as exc:
        if tmp and os.path.lexists(tmp): os.unlink(tmp)
        raise GlassRAIDError(f"I/O error for {ascii(path)}") from exc


def _unsafe(parts):
    """True if path components could escape, collide, or hit Windows reserved/illegal-char rules."""
    return any(p in ("", ".", "..") or p.endswith((".", " ")) or any(c in '\\/:*?"<>|' or ord(c) < 32 for c in p)
               or p.rstrip(". ").split(".", 1)[0].upper() in _WIN_RES for p in parts)


def pack_dir(src_dir):
    """Deterministically pack src_dir into a zlib-compressed PAX archive."""
    _chk(os.path.isdir(src_dir), "missing directory", src_dir)
    entries, raw_total, buf, cur = [], 0, io.BytesIO(), ""
    for root, dirs, files in os.walk(src_dir, onerror=lambda e: _chk(False, "cannot read", e.filename)):
        dirs[:], files[:] = sorted(dirs), sorted(files)
        for name in dirs + files:
            full, st = os.path.join(root, name), os.lstat(os.path.join(root, name))
            is_dir, rel = stat.S_ISDIR(st.st_mode), os.path.relpath(full, src_dir).replace(os.sep, "/")
            _chk(is_dir or stat.S_ISREG(st.st_mode), "invalid entry", full)
            _chk(len(entries) < MAX_MEMBERS and not _unsafe(rel.split("/")),
                 "unsupported file name" if len(entries) < MAX_MEMBERS else "too many entries (max 10000)", full)
            raw_total += 512 if is_dir else 512 + ((st.st_size + 511) // 512) * 512
            _chk((raw_total + 11263) // 10240 * 10240 <= MAX_RAW_BYTES, "folder too large, max 64 MB")
            data = None if is_dir else _io(full, limit=st.st_size)
            _chk(is_dir or len(data) == st.st_size, "file changed while packing", full)
            entries.append((rel, data))
    _chk(entries, "cannot pack empty folder")
    try:
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
            for rel, data in sorted(entries):
                cur, ti = rel, tarfile.TarInfo(rel)
                ti.type, ti.mode, ti.size = (b"5", 0o755, 0) if data is None else (b"0", 0o644, len(data))
                tf.addfile(ti, None if data is None else io.BytesIO(data))
    except (ValueError, tarfile.TarError) as exc:
        raise GlassRAIDError(f"pack error ({ascii(cur)}): {ascii(str(exc))}") from exc
    _chk(buf.tell() <= MAX_RAW_BYTES, "folder too large, max 64 MB")
    packed = zlib.compress(buf.getvalue())
    _chk(len(packed) <= MAX_PACKED_BYTES, "packed archive exceeds 8 MB limit")
    return packed


def unpack_bytes(packed, out_dir):
    """Validate and extract a zlib-compressed tar archive into an empty directory."""
    raw = _zdec(packed, MAX_RAW_BYTES)
    try:
        _chk(out_dir and not (os.path.lexists(os.path.normpath(out_dir)) and (os.path.islink(
             os.path.normpath(out_dir)) or not os.path.isdir(out_dir) or os.listdir(out_dir))), "bad out dir")
        base_abs, plan, seen, ci, total = os.path.abspath(out_dir), [], {"": True}, {}, 0
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
            for m in tf:
                is_dir, total = m.isdir(), total + m.size
                _chk(len(plan) < MAX_MEMBERS and (is_dir or m.type in (tarfile.REGTYPE, tarfile.AREGTYPE))
                     and not m.issparse() and not any(k.startswith("GNU.sparse") for k in m.pax_headers)
                     and 0 <= m.size <= MAX_RAW_BYTES and total <= MAX_RAW_BYTES, "invalid tar member", m.name)
                parts = (m.name[:-1] if is_dir and m.name.endswith("/") else m.name).split("/")
                _chk(not _unsafe(parts), "unsafe tar path", m.name)
                dest, key = os.path.abspath(os.path.join(base_abs, *parts)), "/".join(parts)
                _chk(os.path.commonpath([base_abs, dest]) == base_abs and dest != base_abs
                     and key not in seen and seen.get("/".join(parts[:-1])) is True, "colliding tar path", m.name)
                _chk(ci.setdefault(key.lower(), is_dir) == is_dir, "case-colliding tar path", m.name)
                seen[key], data = is_dir, (None if is_dir else tf.extractfile(m).read())
                _chk(data is None or len(data) == m.size, "truncated tar member", m.name)
                plan.append((dest, data))
        _chk(plan, "empty tar archive")
        for dest, data in plan:
            os.makedirs(dest if data is None else os.path.dirname(dest), exist_ok=True)
            if data is not None: _io(dest, data)
    except (tarfile.TarError, EOFError, OSError, AttributeError) as exc:
        raise GlassRAIDError(f"unpack error: {ascii(str(exc))}") from exc
    return len(plan)


def seal(packed):
    """Wrap a packed archive in a SHA-256-verified, RS-protected 8-bit grayscale PNG cartridge."""
    stream = hashlib.sha256(packed).digest() + packed
    slen, sl = len(stream), math.ceil(len(stream) / K)
    return encode_png(frame_rows(RSCodec(K, M).encode(
        [stream[i * sl : (i + 1) * sl].ljust(sl, b"\x00") for i in range(K)]), K, M, slen))


def build_cartridge(src_dir): return seal(pack_dir(src_dir))


def open_cartridge(png_bytes):
    """Decode, RS-recover, and SHA-256-verify a GlassRAID PNG cartridge."""
    k, m, slen, shards = unframe_rows(decode_png(png_bytes)[2])
    _chk(32 < slen <= MAX_PACKED_BYTES + 32, "bad stream length")
    stream = b"".join(RSCodec(k, m).decode(shards))[:slen]
    _chk(hashlib.sha256(stream[32:]).digest() == stream[:32], "SHA-256 verification failed")
    return stream[32:]


def damage_png_bytes(png_bytes, percent, contiguous=False, seed=None):
    """Blank percent of rows (scattered or contiguous) in a GlassRAID PNG and re-encode."""
    _chk(not isinstance(percent, bool) and 0.0 <= percent <= 100.0, "percent must be 0..100")
    w, _, rows = decode_png(png_bytes)
    unframe_rows(rows)
    h, cnt, rng = len(rows), min(len(rows), math.ceil(len(rows) * percent / 100.0)), random.Random(seed)
    for idx in (lambda s: range(s, s + cnt))(rng.randint(0, h - cnt)) if contiguous else rng.sample(range(h), cnt):
        rows[idx] = b"\x00" * w
    return cnt, h, encode_png(rows)


def cmd_unpack(args):
    """Verify and unpack args.cartridge into args.out (default ./<stem>)."""
    out = os.path.splitext(os.path.basename(args.cartridge))[0] if args.out is None else args.out
    print(f"unpacked {unpack_bytes(open_cartridge(_io(args.cartridge)), out)} entries -> {ascii(out)}")


def cmd_repair(args):
    """Recover a damaged cartridge and rewrite it with all rows (and full redundancy) restored."""
    _io(args.out, seal(open_cartridge(_io(args.src))), atomic=True)
    print(f"repaired {ascii(args.src)} -> {ascii(args.out)}")


def cmd_info(args):
    """Inspect a GlassRAID PNG, print health bar & recoverability, and optionally emit a heat-strip PNG."""
    w, h, rows = decode_png(_io(args.cartridge))
    k, m, slen, shards = unframe_rows(rows)
    good = sum(s is not None for s in shards)
    bar = "".join("#" if all(s is not None for s in shards[i : i + 3]) else "." for i in range(0, len(shards), 3))
    print(f"glassraid cartridge: {ascii(args.cartridge)} ({w}x{h} px, RS({k},{m}), stream_len={slen})\n"
          f"rows: {good}/{len(shards)} good, {len(shards) - good} bad\n"
          f"plate:  [{bar}] recoverable: {'yes' if good >= k and 32 < slen <= MAX_PACKED_BYTES + 32 else 'no'}")
    if getattr(args, "map", None) is not None:
        _chk(args.map and not os.path.lexists(args.map), "invalid or existing health map", args.map)
        _io(args.map, encode_png([(b"\xff" if i < k else b"\xa0") * 64 if s is not None else b"\x00" * 64
                                  for i, s in enumerate(shards)]), atomic=True)


def cmd_demo(args):
    """Run an in-temp-dir demo: row loss, truncation, byte flips, indel, and vertical flip+crop recovery."""
    with tempfile.TemporaryDirectory() as src:
        _io(os.path.join(src, "a.bin"), random.Random(2026).randbytes(102400))
        orig = pack_dir(src)
        cart = seal(orig)
        fl, s, e = bytearray(cart), cart.index(b"IDAT") + 4, len(cart) - 16
        for p in random.Random(2026).sample(range(s, e), 20): fl[p] ^= 1
        for label, dmg in (("scattered 20%", damage_png_bytes(cart, 20, False, 42)[2]), ("20 byte flips", bytes(fl)),
            ("contiguous 20%", damage_png_bytes(cart, 20, True, 42)[2]), ("truncated 25%", cart[:len(cart) * 3 // 4]),
            ("1-byte delete", cart[:s+99]+cart[s+100:]), ("flip+crop 50", encode_png(decode_png(cart)[2][::-1][50:]))):
            _chk(open_cartridge(dmg) == orig, f"demo failed: {label}")
            print(f"demo {label}: recovered")
        print(f"demo ok: sha256={hashlib.sha256(orig).hexdigest()}")


def build_parser():
    """Build CLI argument parser for GlassRAID."""
    ap = argparse.ArgumentParser(prog="glassraid", description="GlassRAID: self-healing single-file PNG archive")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, pos in (("pack", ("src", "name", "?dest")), ("unpack", ("cartridge", "?out")), ("repair", ("src", "out")),
                      ("info", ("cartridge", "?map")), ("damage", ("src", "out")), ("demo", ())):
        sp = sub.add_parser(name)
        for arg in pos: sp.add_argument(arg.lstrip("?"), **({"nargs": "?"} if arg.startswith("?") else {}))
        if name == "damage":
            sp.add_argument("--percent", type=float, required=True)
            sp.add_argument("--contiguous", action="store_true")
            sp.add_argument("--seed", type=int, default=None)
    return ap


def main(argv=None):
    """CLI entrypoint for GlassRAID."""
    a = build_parser().parse_args(argv)
    try:
        if a.cmd == "pack":
            out = os.path.join(a.dest or ".", a.name if a.name.lower().endswith(".png") else a.name + ".png")
            _chk(not os.path.lexists(out), "output already exists", out)
            cur, parent = os.path.abspath(out), ""
            while cur != parent and os.path.exists(a.src):
                _chk(not (os.path.exists(cur) and os.path.samefile(cur, a.src)), "output inside source folder", out)
                parent, cur = cur, os.path.dirname(cur)
            _io(out, build_cartridge(a.src), atomic=True)
            print(f"packed {ascii(a.src)} -> {ascii(out)}")
        elif a.cmd == "damage":
            cnt, h, out = damage_png_bytes(_io(a.src), a.percent, a.contiguous, a.seed)
            _io(a.out, out, atomic=True)
            print(f"damaged {cnt}/{h} rows -> {ascii(a.out)}")
        else: {"unpack": cmd_unpack, "repair": cmd_repair, "info": cmd_info, "demo": cmd_demo}[a.cmd](a)
        return 0
    except (GlassRAIDError, OSError, UnicodeError) as exc:
        print(f"error: {str(exc).encode('ascii', 'replace').decode('ascii')}", file=sys.stderr)
        return 1


if __name__ == "__main__": sys.exit(main())
