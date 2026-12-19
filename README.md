# GlassRAID

GlassRAID is a Python 3 standard-library-only, corruption-tolerant archive built for the **Code Olympics Winter Championship 2026 (SPRINT Lane)**. It deterministically packs a folder into an 8-bit grayscale PNG ("cartridge") protected by systematic Cauchy Reed-Solomon erasure coding over `GF(2^8)` (`K=178` data rows, `M=77` parity rows, `N=255` total rows) and per-row CRC32 framing, recovering every file byte-for-byte even when up to 77 rows (30.2%) are damaged or blanked.

## Discipline

- **Lane:** SPRINT (Python 3 standard library only; no third-party dependencies, no vendored core logic, no external helper scripts).
- **Line budget:** All production code resides in `glassraid.py` (`<= 300` counted lines via `sprint_count.py`, currently `299` counted lines, max line length `112` chars).
- **Portability & console safety:** Binary file I/O only (`"rb"` / `"wb"`), ASCII-only console output (`ascii()`-escaped paths), running on both Windows and Linux without assuming cross-platform `zlib` byte identity.

## Requirements

- **Python 3.9+** (uses `random.Random.randbytes` in `demo`; standard library only).

## Run Commands

Pack a folder into an 8-bit grayscale PNG cartridge (`.png` added automatically; destination defaults to current directory):

```bash
python3 glassraid.py pack path/to/folder cartridge
python3 glassraid.py pack path/to/folder cartridge path/to/dest_dir
```

Inspect a cartridge's geometry, row health bar, and recoverability (read-only):

```bash
python3 glassraid.py info cartridge.png
```

Simulate row damage (percent `0..100`, scattered or contiguous, optional RNG seed):

```bash
python3 glassraid.py damage cartridge.png damaged.png --percent 20 --seed 42
python3 glassraid.py damage cartridge.png damaged.png --percent 20 --contiguous --seed 42
```

Recover and SHA-256-verify a cartridge into a new or empty directory (defaults to `./<cartridge-stem>` in the current directory):

```bash
python3 glassraid.py unpack damaged.png
python3 glassraid.py unpack damaged.png path/to/output_dir
```

Recover a damaged cartridge and rewrite it with all 255 rows and full redundancy restored (the repaired file is identical to the original cartridge on the same machine):

```bash
python3 glassraid.py repair damaged.png fixed.png
```

Run the built-in end-to-end demo in a temporary directory:

```bash
python3 glassraid.py demo
```

Run the full unit and end-to-end test suite:

```bash
python3 -m unittest discover -s tests -v
```

Check the Sprint line budget:

```bash
python3 sprint_count.py
```

## Design Decisions

- **GF(2^8) arithmetic (`0x11D`):** Builds `EXP` (512 entries) and `LOG` (256 entries) tables from primitive polynomial `0x11D` for branch-free `gf_mul` and validated `gf_inv`.
- **Systematic Cauchy Reed-Solomon `(178, 77, 255)`:** Uses an identity `k x k` top block and a Cauchy parity block `P[r][c] = gf_inv((k + r) ^ c)`, guaranteeing every square submatrix of surviving rows is invertible.
- **Pure-Python throughput optimization:** Shard scalar multiplication uses cached 256-byte `bytes.translate` tables, and shard XOR accumulation/elimination uses big-endian `int.from_bytes` / `int.to_bytes` (with `0`-skip and `1`-passthrough).
- **`GRD1` row framing & majority geometry vote:** Each row carries a 16-byte big-endian header (`magic=b"GRD1"`, `row_idx`, `k`, `m`, `flags=0`, `stream_len`, `crc32` over header prefix + payload). Invalid magic/flags/bounds/CRC turns a row into an erasure; surviving valid rows vote on `(k, m, stream_len)`, treating dissenting rows as erasures.
- **8-bit grayscale PNG codec:** Encodes filter-0 8-bit grayscale PNGs via `struct` + `zlib` + CRC32 chunks, and decodes multi-`IDAT` 8-bit grayscale PNGs with adaptive scanline unfiltering for PNG filter types `0..4`, strict `IHDR`/chunk CRC validation, and `IHDR`-bounded `zlib` decompression.
- **Deterministic USTAR tar + zlib & pre-write verification:** Packs sorted directory trees into `tarfile.USTAR_FORMAT` with fixed metadata (`0o755`/`0o644`, `mtime=0`, `uid=0`, `gid=0`, empty `uname`/`gname`), prepends the 32-byte SHA-256 digest of the compressed archive, and verifies RS recovery, SHA-256, decompression bounds, tar member cap, path safety, and target directory emptiness in memory before creating any output.
- **Cartridge repair (`repair`):** `repair` re-seals the recovered archive with the same deterministic layout, so redundancy is restored after damage (like a RAID rebuild).

## Max-Size (~8 MB) Pack Benchmark

Measured once on a ~7.92 MiB incompressible random payload (`8,300,000` bytes packed via `build_cartridge` + binary write):

- **Machine:** Windows 11 (`Windows-11-10.0.26300-SP0`), `Intel64 Family 6 Model 181 Stepping 0, GenuineIntel`, Python `3.14.5`
- **Packed archive size:** `8,302,707` bytes (`7.92 MiB`, within the `8 MiB` / `8,388,608`-byte packed limit)
- **Cartridge PNG size & dimensions:** `11,902,465` bytes (`11.35 MiB`), `46661 x 255` (`K=178`, `M=77`)
- **Elapsed pack time:** `1.292s`

## Honest Limits

- **Capacity limits:** Maximum `8 MiB` (`8,388,608` bytes) compressed archive and `64 MiB` (`67,108,864` bytes) uncompressed tar stream (checked before reading files during `pack` and enforced via bounded `zlib.decompressobj` during `unpack`).
- **Image format sensitivity:** Cartridges must remain 8-bit grayscale (`IHDR` bit depth 8, color type 0). Lossless grayscale re-saves (including encoders using PNG adaptive filters `0..4`, such as Pillow grayscale PNG output) decode properly, whereas converting to RGB/RGBA, changing bit depth, or palettizing/re-indexing breaks decoding or row framing.
- **Pixel damage only:** Erasure recovery applies to corrupted or blanked pixel rows inside valid PNG `IDAT` scanlines. Corrupting PNG signatures, `IHDR`, chunk headers/CRCs, or `zlib` stream framing outside pixel data breaks PNG decoding.
- **Recovery ceiling:** Guaranteed recovery holds up to `m = 77` lost rows (`30.2%` of 255 rows). Losing `>= 78` rows cannot be recovered and fails cleanly without writing output.
- **Not encryption:** Data is encoded for error resilience and integrity (`SHA-256`), not confidentiality; anyone with the cartridge PNG can inspect or unpack it.
- **Same-machine determinism only:** Packing the same folder twice on the same machine produces identical PNG bytes, but `zlib` implementations and compression output can differ across OSes, architectures, and Python/zlib builds.
- **Disk-full mid-extraction:** While all archive decoding, SHA-256, and tar member checks complete in memory before creating outputs, an out-of-space or I/O failure partway through writing multiple extracted files can still leave partial files in the destination directory.
- **File name restrictions:** File names containing a backslash or colon are rejected at pack time (not extractable on Windows).
- **Member cap:** Maximum `10000` entries (files plus directories) per archive, enforced at pack and unpack.
- **`info` recoverability:** `"recoverable"` in `info` means at least `k` rows pass their CRC (and `stream_len` is within bounds); the SHA-256 is verified at unpack.
- **Case-insensitive filesystems:** On Windows and macOS, names that differ only by case overwrite each other when unpacked.
- **`repair` threshold:** `repair` needs at least `178` good rows, like `unpack`; otherwise it fails cleanly and writes nothing.
- **Very wide images at high capacity:** Very large inputs produce very wide images (about `46,000` px at `8 MB`); the data is unaffected but some image viewers may struggle to open them.
- **Trailing bytes after `IEND`:** Trailing bytes after the PNG `IEND` chunk are tolerated during decoding.

## Edge Cases Covered

- **Input & capacity errors:** Empty folders, missing/non-directory sources, unreadable directories, `> 64 MiB` raw tar size (including tar headers and 512-byte padding + 1024-byte trailer, rejected before reading file data), `> 8 MiB` packed archives, `> 64 MiB` decompression bombs, `> 10000` tar members, and USTAR filename/path length limits (`> 100` / `> 256` bytes).
- **Unsafe tar & destination protection:** Symlinks, hardlinks, FIFOs, character/block devices, absolute paths, `..` traversal (Zip-Slip), backslashes/drive prefixes, NUL bytes, duplicate keys, missing parent dirs or file-as-ancestor collisions, truncated members, and existing files, symlinks, or non-empty target directories.
- **Cartridge & CLI edge cases:** Non-PNG files, RGB/RGBA/16-bit PNGs, corrupt chunk CRCs, `IDAT` before `IHDR`, duplicate/missing `IHDR`/`IEND`, trailing bytes after `IEND` tolerated, unsupported PNG filter bytes, non-GlassRAID grayscale PNGs, majority-geometry disagreement, duplicate-row geometry vote, pack/unpack symmetry for member count and file names, row CRC failures, `> 77` row losses (`35%` = `90` rows), repair of unrecoverable and non-cartridge inputs (clean error, no output), SHA-256 tamper rejection, invalid `--percent` (`< 0`, `> 100`, `NaN`), and non-ASCII filenames/paths on Windows and Linux consoles.

## AI-Usage Notes

AI coding assistants were used to help draft the architecture, implement `glassraid.py` and the `unittest` suites under `tests/`, and iterate on line-budget and edge-case fixes. Every milestone, line-count gate (`sprint_count.py`), and test check (`unittest`) was verified directly against executed runs on the local workspace.
