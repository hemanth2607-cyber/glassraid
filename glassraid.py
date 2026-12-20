"""GlassRAID: corruption-tolerant archive using systematic Cauchy Reed-Solomon over GF(2^8)."""

import argparse, hashlib, io, math, os, random, stat, struct, sys, tarfile, tempfile, zlib

K, M, N, _MUL_TABLES, MAGIC, HDR_FMT, PNG_SIG = 178, 77, 255, {}, b"GRD1", ">4sBBBBII", b"\x89PNG\r\n\x1a\n"
MAX_RAW_BYTES, MAX_PACKED_BYTES, MAX_MEMBERS = 64 * 1024 * 1024, 8 * 1024 * 1024, 10000
_WIN_RES = {"CON", "PRN", "AUX", "NUL"} | {f"{p}{i}" for p in ("COM", "LPT") for i in range(1, 10)}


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
    _chk(not isinstance(a, bool) and isinstance(a, int) and 0 < a < 256, f"gf_inv({a}) undefined")
    return EXP[255 - LOG[a]]


def gf_mul_table(coeff):
    """Return a cached 256-byte translation table multiplying every byte by coeff in GF(2^8)."""
    if coeff not in _MUL_TABLES: _MUL_TABLES[coeff] = bytes(gf_mul(coeff, b) for b in range(256))
    return _MUL_TABLES[coeff]


def _norm_shards(shards, expected, allow_none=False):
    """Validate shard count and equal lengths among present shards."""
    _chk(len(shards) == expected and (allow_none or None not in shards), f"expected {expected} shards")
    _chk(len(lens := {len(s) for s in shards if s is not None}) <= 1, "all shards must have equal length")
    return list(shards), (lens.pop() if lens else 0)


def _dot_bytes(row, cols, shards, shard_len, base=None):
    """Accumulate XOR of row[c] * shards[c] over GF(2^8) as one integer and convert to bytes."""
    acc = int.from_bytes(base, "big") if base else 0
    for c in cols:
        if coeff := row[c]:
            acc ^= int.from_bytes(shards[c] if coeff == 1 else shards[c].translate(gf_mul_table(coeff)), "big")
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
        data, shard_len = _norm_shards(shards, self.k)
        return data + [_dot_bytes(row, range(self.k), data, shard_len) for row in self.parity]

    def decode(self, shards):
        """Recover the k data shards from k + m shards where missing shards are None."""
        norm, slen = _norm_shards(shards, self.n, allow_none=True)
        missing = [c for c in range(self.k) if norm[c] is None]
        d, present = len(missing), [c for c in range(self.k) if norm[c] is not None]
        used_parity = [r for r in range(self.m) if norm[self.k + r] is not None][:d]
        _chk(len(used_parity) >= d, f"too many lost shards: need {self.k}")
        rhs = [_dot_bytes(self.parity[r], present, norm, slen, norm[self.k + r]) for r in used_parity]
        mat = [[self.parity[r][c] for c in missing] for r in used_parity]
        for col in range(d):
            piv = next(r for r in range(col, d) if mat[r][col])
            mat[col], mat[piv], rhs[col], rhs[piv] = mat[piv], mat[col], rhs[piv], rhs[col]
            tbl = gf_mul_table(gf_inv(mat[col][col]))
            mat[col], rhs[col] = [tbl[v] for v in mat[col]], rhs[col].translate(tbl)
            for r in range(d):
                if r != col and (factor := mat[r][col]):
                    tbl = gf_mul_table(factor); mat[r] = [a ^ tbl[b] for a, b in zip(mat[r], mat[col])]
                    rhs[r] = _dot_bytes([factor], [0], [rhs[col]], slen, rhs[r])
        rec = dict(zip(missing, rhs)); return [rec.get(c, norm[c]) for c in range(self.k)]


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
            if (magic == MAGIC and flags == 0 and rk >= 1 and rm >= 1
                    and idx < rk + rm <= 255 and _crc(row[:12], p := row[16:]) == rcrc):
                groups.setdefault((rk, rm, rlen), {}).setdefault(idx, p)
    _chk(groups, "no valid GlassRAID rows found")
    (k, m, slen), matched = max(groups.items(), key=lambda kv: (len(kv[1]), kv[0][:2] == (K, M)))
    exp_len = math.ceil(slen / k) if slen else max(lens := [len(p) for p in matched.values()], key=lens.count)
    shards = [None] * (k + m)
    for idx, p in matched.items():
        if len(p) == exp_len: shards[idx] = p
    return k, m, slen, shards


def _png_chunk(ctype, data): return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", _crc(ctype, data))


def encode_png(rows):
    """Encode equal-length byte rows as an 8-bit grayscale filter-0 PNG image."""
    _chk(rows and rows[0] and all(len(r) == len(rows[0]) for r in rows), "invalid PNG rows")
    ihdr, co = struct.pack(">IIBBBBB", len(rows[0]), len(rows), 8, 0, 0, 0, 0), zlib.compressobj()
    idat = b"".join(co.compress(b"\x00" + r) + co.flush(zlib.Z_FULL_FLUSH) for r in rows) + co.flush(zlib.Z_FINISH)
    return PNG_SIG + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _unfilter_row(ftype, scan, prev):
    """Reverse PNG scanline filter 0..4 for 8-bit grayscale (bpp=1)."""
    if ftype == 0: return scan
    out, a, c = bytearray(len(scan)), 0, 0
    for i, (x, b) in enumerate(zip(scan, prev)):
        pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
        paeth = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
        a = out[i] = (x + (a, b, (a + b) >> 1, paeth)[ftype - 1]) & 0xFF; c = b
    return bytes(out)


def decode_png(data):
    """Decode an 8-bit grayscale PNG (filters 0..4), validating IHDR CRC and raw size.

    Tolerates truncated/length-corrupted IDAT/IEND chunks and missing IEND for RS recovery.
    """
    _chk(data[:8] == PNG_SIG, "not a PNG file")
    pos, w, h, idats = 8, 0, 0, []
    try:
        while pos + 8 <= len(data):
            length, ctype = struct.unpack_from(">I4s", data, pos)
            end = max(pos + 12, min(pos + 12 + length, len(data)))
            rcrc, chunk = int.from_bytes(data[end - 4 : end], "big"), data[pos + 8 : end - 4]
            if ctype == b"IHDR":
                _chk(_crc(ctype, chunk) == rcrc, "PNG chunk CRC mismatch")
                nw, nh, *fmt = struct.unpack(">IIBBBBB", chunk)
                _chk(not w and nw and nh and fmt == [8, 0, 0, 0, 0] and nh * (1 + nw) <= MAX_RAW_BYTES,
                     "cartridge must be an 8-bit grayscale PNG")
                w, h = nw, nh
            elif w == 0: raise GlassRAIDError("missing IHDR chunk")
            elif sum(a != b for a, b in zip(ctype, b"IDAT")) <= 1: idats.append(chunk)
            elif ctype == b"IEND": break
            elif idats and not (ctype.isascii() and ctype.isalpha()):
                iend = data.rfind(b"\x00\x00\x00\x00IEND", pos)
                idats.append(data[pos - 4 : len(data) if iend < 0 else iend]); break
            pos = end
        _chk(w and idats, "incomplete PNG stream")
    except struct.error as exc: raise GlassRAIDError(f"PNG error: {exc}") from exc
    s, rows, prev = 1 + w, [], b"\x00" * w; raw, clean = _zdec(b"".join(idats), h * s, exact=True, step=s)
    for o in range(0, len(raw) - len(raw) % s, s):
        _chk(raw[o] <= 4 or not clean, "unsupported PNG filter")
        rows.append(prev := b"\x00" * w if raw[o] > 4 else _unfilter_row(raw[o], raw[o + 1 : o + s], prev))
    return w, h, rows + [b"\x00" * w] * (h - len(rows))


def _zdec(data, limit, exact=False, step=0):
    """Decompress zlib data up to limit; when step > 0, resync across Z_FULL_FLUSH markers."""
    try:
        raw = (dec := zlib.decompressobj()).decompress(data, limit + 1)
    except zlib.error as exc:
        _chk(step, f"zlib error: {ascii(str(exc))}"); raw = b""
    else:
        if dec.eof and not dec.unconsumed_tail and not dec.unused_data:
            _chk(len(raw) == limit if exact else len(raw) <= limit, "bad compressed data")
            return (raw, True) if step else raw
        _chk(step, "bad compressed data")
        # Fast-path guard: drain oversized streams up to MAX_RAW_BYTES so bombs cannot bypass the cap.
        if len(raw) > limit:
            total = len(raw)
            try:
                while not dec.eof and dec.unconsumed_tail and total <= MAX_RAW_BYTES:
                    total += len(dec.decompress(dec.unconsumed_tail, 65536))
                _chk(total <= MAX_RAW_BYTES and not (dec.eof and not dec.unused_data), "bad compressed data")
            except zlib.error: pass
    # Resync path (step = 1 + width): skip the 2-byte zlib header and inflate raw deflate
    # blocks (wbits=-15) separated by Z_FULL_FLUSH markers (00 00 FF FF).
    # - buf: bytes decoded by the current inflater since the last emit or reset.
    # - pos: offset where the next slice starts; end: offset right after the next marker.
    # - retry: offset right after the *first* marker seen while len(buf) < step. If payload
    #   bytes contain literal 00 00 FF FF, keep feeding dec while saving retry. Once
    #   len(buf) >= step, emit complete rows, clear retry/fails, and advance to end. On
    #   zlib.error, dec.eof, or final slice, rewind to retry at most 3 consecutive times
    #   (resetting fails on emit) so adversarial sub-step marker runs stay O(len(data)).
    out, buf, pos, dec, retry, fails = bytearray(), bytearray(), 2, zlib.decompressobj(-15), None, 0
    while pos < len(data) and len(out) < limit:
        idx = data.find(b"\x00\x00\xff\xff", pos); end = len(data) if idx < 0 else idx + 4
        try:
            buf += dec.decompress(data[pos:end], limit - len(out) + 1)
            if len(buf) < step and not dec.eof and idx >= 0: retry, pos = end if retry is None else retry, end; continue
            if len(buf) >= step:
                out += buf[:min(len(buf) - len(buf) % step, limit - len(out))]; retry, fails = None, 0
        except zlib.error: pass
        use_retry = retry is not None and fails < 3; fails += use_retry
        buf.clear(); dec, pos, retry = zlib.decompressobj(-15), retry if use_retry else end, None
    _chk(out, "bad compressed data")
    return bytes(out), False


def _io(path, data=None, atomic=False, limit=None):
    """Read or write binary file data (optionally atomic), wrapping OSError into GlassRAIDError."""
    tmp, flags = None, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        if data is None or not atomic:
            with open(path, "rb" if data is None else "wb") as fh:
                return fh.read(-1 if limit is None else limit + 1) if data is None else fh.write(data)
        try: mode = stat.S_IMODE(st.st_mode) & 0o777 if stat.S_ISREG((st := os.lstat(path)).st_mode) else None
        except FileNotFoundError: mode = None
        while tmp is None:
            cand = os.path.join(os.path.dirname(os.path.abspath(path)), f".gr_{os.urandom(6).hex()}")
            try: fd = os.open(cand, flags, 0o666 if mode is None else mode | 0o200); tmp = cand
            except FileExistsError: pass
        with os.fdopen(fd, "wb") as fh: fh.write(data)
        if mode is not None: os.chmod(tmp, mode | (0o200 if os.name == "nt" else 0))
        os.replace(tmp, path)
    except OSError as exc:
        if tmp and os.path.lexists(tmp): os.unlink(tmp)
        raise GlassRAIDError(f"I/O error for {ascii(path)}") from exc


def _unsafe(parts):
    """True if path components could escape, collide, or hit Windows reserved/trailing-char rules."""
    return any(p in ("", ".", "..") or p.endswith((".", " ")) or any(c in p for c in "\x00\\:")
               or p.rstrip(". ").split(".", 1)[0].upper() in _WIN_RES for p in parts)


def pack_dir(src_dir):
    """Deterministically pack src_dir into a zlib-compressed USTAR archive."""
    _chk(os.path.isdir(src_dir), "missing directory", src_dir)
    entries, raw_total, buf = [], 0, io.BytesIO()
    for root, dirs, files in os.walk(src_dir, onerror=lambda e: _chk(False, "cannot read", e.filename)):
        dirs[:], files[:] = sorted(dirs), sorted(files)
        for name in dirs + files:
            full = os.path.join(root, name)
            rel, st = os.path.relpath(full, src_dir).replace(os.sep, "/"), os.lstat(full)
            _chk((is_dir := stat.S_ISDIR(st.st_mode)) or stat.S_ISREG(st.st_mode), "invalid entry", full)
            _chk(len(entries) < MAX_MEMBERS, f"too many entries, max {MAX_MEMBERS}")
            _chk(not _unsafe(rel.split("/")), "unsupported file name", full)
            raw_total += 512 if is_dir else 512 + ((st.st_size + 511) // 512) * 512
            _chk((raw_total + 11263) // 10240 * 10240 <= MAX_RAW_BYTES, "folder too large, max 64 MB")
            entries.append((rel, data := None if is_dir else _io(full, limit=st.st_size)))
            _chk(is_dir or len(data) == st.st_size, "file changed while packing", full)
    _chk(entries, "cannot pack empty folder")
    try:
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            for rel, data in sorted(entries):
                ti = tarfile.TarInfo(rel)
                ti.type, ti.mode = (tarfile.DIRTYPE, 0o755) if data is None else (tarfile.REGTYPE, 0o644)
                ti.size = len(data) if data else 0; tf.addfile(ti, None if data is None else io.BytesIO(data))
    except (ValueError, tarfile.TarError) as exc: raise GlassRAIDError(f"pack error: {ascii(str(exc))}") from exc
    packed = zlib.compress(buf.getvalue()); _chk(len(packed) <= MAX_PACKED_BYTES, "packed archive exceeds 8 MB limit")
    return packed


def unpack_bytes(packed, out_dir):
    """Validate and extract a zlib-compressed tar archive into an empty directory."""
    raw = _zdec(packed, MAX_RAW_BYTES)
    try:
        _chk(out_dir and not (os.path.lexists(out_dir) and (os.path.islink(out_dir) or not os.path.isdir(out_dir)
             or os.listdir(out_dir))), "output dir must be new or empty", out_dir)
        base_abs, plan, seen, total = os.path.abspath(out_dir), [], {"": True}, 0
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
            for m in tf:
                is_dir = m.isdir()
                _chk(len(plan) < MAX_MEMBERS and (is_dir or m.type in (tarfile.REGTYPE, tarfile.AREGTYPE))
                     and not m.issparse() and not any(k.startswith("GNU.sparse") for k in m.pax_headers)
                     and 0 <= m.size <= MAX_RAW_BYTES and (total := total + m.size) <= MAX_RAW_BYTES,
                     "invalid tar member", m.name)
                parts = (m.name[:-1] if is_dir and m.name.endswith("/") else m.name).split("/")
                _chk(not _unsafe(parts), "unsafe tar path", m.name)
                dest = os.path.abspath(os.path.join(base_abs, *parts))
                key, parent = "/".join(parts), "/".join(parts[:-1])
                _chk(os.path.commonpath([base_abs, dest]) == base_abs and dest != base_abs
                     and key not in seen and seen.get(parent) is True, "colliding tar path", m.name)
                seen[key] = is_dir
                data = None if is_dir else tf.extractfile(m).read()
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
    stream = hashlib.sha256(packed).digest() + packed; slen, sl = len(stream), math.ceil(len(stream) / K)
    shards = [stream[i * sl : (i + 1) * sl].ljust(sl, b"\x00") for i in range(K)]
    return encode_png(frame_rows(RSCodec(K, M).encode(shards), K, M, slen))


def build_cartridge(src_dir): return seal(pack_dir(src_dir))


def open_cartridge(png_bytes):
    """Decode, RS-recover, and SHA-256-verify a GlassRAID PNG cartridge."""
    k, m, slen, shards = unframe_rows(decode_png(png_bytes)[2])
    decoded = RSCodec(k, m).decode(shards)
    _chk(32 <= slen and len(decoded[0]) == math.ceil(slen / k) and slen - 32 <= MAX_PACKED_BYTES, "bad stream length")
    stream = b"".join(decoded)[:slen]
    _chk(hashlib.sha256(stream[32:]).digest() == stream[:32], "SHA-256 verification failed")
    return stream[32:]


def damage_png_bytes(png_bytes, percent, contiguous=False, seed=None):
    """Blank percent of rows (scattered or contiguous) in a GlassRAID PNG and re-encode."""
    _chk(not isinstance(percent, bool) and 0.0 <= percent <= 100.0, "percent must be 0..100")
    w, h, rows = decode_png(png_bytes); unframe_rows(rows)
    cnt, rng = min(h, math.ceil(h * percent / 100.0)), random.Random(seed)
    start = rng.randint(0, h - cnt) if contiguous else 0
    for idx in range(start, start + cnt) if contiguous else rng.sample(range(h), cnt): rows[idx] = b"\x00" * w
    return cnt, h, encode_png(rows)


def cmd_pack(args):
    """Pack args.src into args.name(.png) inside args.dest (default current dir)."""
    out = os.path.join(args.dest or ".", args.name if args.name.lower().endswith(".png") else args.name + ".png")
    _io(out, build_cartridge(args.src), atomic=True); print(f"packed {ascii(args.src)} -> {ascii(out)}")


def cmd_unpack(args):
    """Verify and unpack args.cartridge into args.out (default ./<stem>)."""
    out = args.out or os.path.splitext(os.path.basename(args.cartridge))[0]
    n = unpack_bytes(open_cartridge(_io(args.cartridge)), out); print(f"unpacked {n} entries -> {ascii(out)}")


def cmd_repair(args):
    """Recover a damaged cartridge and rewrite it with all rows (and full redundancy) restored."""
    _io(args.out, seal(open_cartridge(_io(args.src))), atomic=True)
    print(f"repaired {ascii(args.src)} -> {ascii(args.out)}")


def cmd_damage(args):
    """Blank a percentage of rows in args.src and write the damaged PNG to args.out."""
    cnt, h, out = damage_png_bytes(_io(args.src), args.percent, args.contiguous, args.seed)
    _io(args.out, out, atomic=True); print(f"damaged {cnt}/{h} rows -> {ascii(args.out)}")


def cmd_info(args):
    """Inspect a GlassRAID PNG, print health bar & recoverability, and optionally emit a heat-strip PNG."""
    w, h, rows = decode_png(_io(args.cartridge)); k, m, slen, shards = unframe_rows(rows)
    good = sum(s is not None for s in shards)
    bar = "".join("#" if all(s is not None for s in shards[i : i + 3]) else "." for i in range(0, len(shards), 3))
    print(f"glassraid cartridge: {ascii(args.cartridge)} ({w}x{h} px, RS({k},{m}), stream_len={slen})")
    print(f"rows: {good}/{len(shards)} good, {len(shards) - good} bad\nplate:  [{bar}] recoverable: "
          + ("yes" if good >= k and 32 <= slen <= MAX_PACKED_BYTES + 32 else "no"))
    if getattr(args, "map", None):
        _chk(not os.path.lexists(args.map), "health map output already exists", args.map)
        _io(args.map, encode_png([(b"\xff" if i < k else b"\xa0") * 64 if s is not None else b"\x00" * 64
                                  for i, s in enumerate(shards)]), atomic=True)


def cmd_demo(args):
    """Run an in-temp-dir demo: row loss, truncation, byte flips, indel, and vertical flip+crop recovery."""
    with tempfile.TemporaryDirectory() as src:
        rng = random.Random(2026); r = os.path.join
        _io(r(src, "a.bin"), rng.randbytes(60000)); _io(r(src, "b.bin"), rng.randbytes(42400))
        orig, cart = pack_dir(src), build_cartridge(src); s, e = cart.index(b"IDAT") + 4, len(cart) - 16
        mid, flipped = (s + e) // 2, bytearray(cart)
        for p in rng.sample(range(s, e), 20): flipped[p] ^= 1
        for label, damaged in (
            ("scattered 20%", damage_png_bytes(cart, 20, seed=42)[2]), ("truncated 25%", cart[:len(cart) * 3 // 4]),
            ("contiguous 20%", damage_png_bytes(cart, 20, True, 42)[2]), ("20 byte flips", bytes(flipped)),
            ("1-byte delete", cart[:mid] + cart[mid+1:]), ("flip+crop 50", encode_png(decode_png(cart)[2][::-1][50:])),
        ):
            _chk(open_cartridge(damaged) == orig, f"demo failed: {label}"); print(f"demo {label}: recovered")
        print(f"demo ok: sha256={hashlib.sha256(orig).hexdigest()}")


def build_parser():
    """Build CLI argument parser for GlassRAID."""
    ap = argparse.ArgumentParser(prog="glassraid", description="GlassRAID: self-healing single-file PNG archive")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, func, pos in (
        ("pack", cmd_pack, ("src", "name", "?dest")), ("unpack", cmd_unpack, ("cartridge", "?out")),
        ("repair", cmd_repair, ("src", "out")), ("info", cmd_info, ("cartridge", "?map")),
        ("damage", cmd_damage, ("src", "out")), ("demo", cmd_demo, ()),
    ):
        sp = sub.add_parser(name); sp.set_defaults(func=func)
        for arg in pos:
            sp.add_argument(arg.lstrip("?"), **({"nargs": "?"} if arg[:1] == "?" else {}))
        if name == "damage":
            for f, kw in (("--percent", {"type": float, "required": True}),
                          ("--contiguous", {"action": "store_true"}), ("--seed", {"type": int, "default": None})):
                sp.add_argument(f, **kw)
    return ap


def main(argv=None):
    """CLI entrypoint for GlassRAID."""
    args = build_parser().parse_args(argv)
    try: args.func(args); return 0
    except (GlassRAIDError, OSError) as exc:
        print(f"error: {str(exc).encode('ascii', 'replace').decode('ascii')}", file=sys.stderr); return 1


if __name__ == "__main__": sys.exit(main())
