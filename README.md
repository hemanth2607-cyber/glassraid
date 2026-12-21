<div align="center">

<h1>GlassRAID</h1>

<p><strong>A self-healing single-file archive, repairable in place.</strong><br>
178 data rows + 77 Cauchy Reed-Solomon parity rows packed into one standard 8-bit grayscale <code>GRD1</code> PNG &mdash; survive up to 77 lost rows, single-byte flips anywhere in the file (including the PNG signature and <code>IHDR</code>), truncation, byte deletions, vertical flips, row shuffles, and top/bottom crops, verified by SHA-256.</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-stdlib%20only-2E7D32?style=flat-square" alt="stdlib only">
  <img src="https://img.shields.io/badge/Code%20Olympics%202026-Sprint-1565C0?style=flat-square" alt="Code Olympics 2026 Sprint">
  <img src="https://img.shields.io/badge/counted%20lines-300%2F300-2E7D32?style=flat-square" alt="counted lines 300/300">
  <img src="https://img.shields.io/badge/tests-99%20passing-2E7D32?style=flat-square" alt="tests 99 passing">
</p>

<p>
  <a href="https://youtu.be/QX_0h9vPDRA"><strong>Watch the 95-second explainer on YouTube ▶</strong></a>
  &nbsp;·&nbsp;
  <a href="https://codespaces.new/hemanth2607-cyber/glassraid"><strong>Open in Codespaces ↗</strong></a>
</p>

</div>

## Visual health & examples (`examples/`)

Every GlassRAID cartridge is a self-describing 255-row (`N = 255`) 8-bit grayscale PNG: a 16-pixel `GRD1` header along the left edge, **178 data rows** (`0..177`), and **77 Cauchy Reed-Solomon parity rows** (`178..254`). Each scanline carries its own row index and sits verbatim in its own `level=0` stored deflate block, protected by an independent CRC32. `info <plate> <map.png>` emits a visual heat-strip PNG (`white` = good data, `gray` = good parity, `black` = damaged/erased), written only to a new path (it never overwrites an existing file).

<p align="center">
  <img src="examples/cartridge.png" alt="Intact GlassRAID optical plate" width="100%">
  <br>
  <em>Intact cartridge — <code>631x255 px</code>, <code>163,778</code> bytes, <code>255/255</code> rows healthy (<code>stream_len=109470</code>)</em>
</p>

<p align="center">
  <img src="examples/damaged_contiguous.png" alt="Damaged GlassRAID plate with 20% contiguous rows wiped" width="100%">
  <br>
  <em>20% contiguous wipe (<code>--percent 20 --contiguous --seed 42</code>) — <code>631x255 px</code>, <code>163,778</code> bytes, <code>204/255</code> rows healthy, fully recoverable</em>
</p>

<p align="center">
  <img src="examples/damaged_scattered.png" alt="Damaged GlassRAID plate with 20% scattered rows wiped" width="100%">
  <br>
  <em>20% scattered wipe (<code>--percent 20 --seed 42</code>) — <code>631x255 px</code>, <code>163,778</code> bytes, <code>51</code> rows wiped, fully recoverable</em>
</p>

<p align="center">
  <img src="examples/health_contiguous.png" alt="Row health heat-strip emitted by info" width="120">
  <br>
  <em>Heat-strip emitted by <code>info examples/damaged_contiguous.png examples/health_contiguous.png</code> (<code>64x255 px</code>, <code>19,193</code> B: <code>163</code> white data, <code>41</code> gray parity, <code>51</code> black lost)</em>
</p>

## Why a single-file PNG archive?

Conventional archives fail catastrophically on partial media decay: one bad sector or flipped deflate byte breaks the whole stream, and plain checksums only report the loss. GlassRAID encodes a folder into a deterministic `GRD1` grayscale PNG plate over `GF(2^8)` so any **77 of 255 strata** can be wiped—or struck by random byte flips, single- or multi-byte insertions/deletions, inflated or shrunk `IDAT` chunk lengths, truncated `IDAT`/`IEND` chunks, or bad `IDAT`/`IEND` CRCs—and still recover **contents-only** (exact file bytes, directory tree, and UTF-8 relative paths, verified end-to-end by SHA-256).

**What it does that `.par2` sidecars don't:** A `.par2` archive splits data and recovery into multiple files (`.tar` + `.par2` + `.vol*.par2`) that must stay together and offer no visual health cue. GlassRAID keeps payload, parity, self-describing row geometry, and SHA-256 integrity inside one lossless PNG: no sidecars to lose, `repair plate.png plate.png` rebuilds all 255 rows in place, `info` exports a visual heat-strip, and position-independent row headers survive vertical flips, row shuffles, and top/bottom crops (up to 77 rows on filter-0 PNGs). For multi-GB backups with metadata preservation and tunable redundancy, `tar` + `.par2` is the better tool.

**Transport & recovery scope:** GlassRAID targets **image-only lossless 8-bit grayscale PNG transport** and **contents-only recovery** (extracted permissions normalize to `0644` for files and `0755` for directories; mtimes, ownership, and symlinks are dropped). It survives vertical flips, row shuffles, and top/bottom crops up to 77 rows (on filter-0 PNGs), but does **not** survive lossy JPEG or social-media recompression, resizing, horizontal cropping, or color-mode conversion. Re-compressing or re-saving a GlassRAID PNG with external tools (`optipng`, `pngcrush`, Pillow `level=6`, etc.) removes the `level=0` stored-block layout and therefore disables raw-carving recovery for byte indels and signature/`IHDR` damage.

## Quick start

Run any of these commands verbatim from the repository root (`examples/*.png` remain untouched):

```bash
python3 glassraid.py demo

python3 glassraid.py pack tests my_plate.png
python3 glassraid.py info my_plate.png
python3 glassraid.py damage my_plate.png my_damaged.png --percent 20 --contiguous --seed 42
python3 glassraid.py info my_damaged.png
python3 glassraid.py unpack my_damaged.png my_recovered
python3 glassraid.py repair my_damaged.png my_repaired.png
```

Example output from inspecting `examples/cartridge.png` and `examples/damaged_contiguous.png`:

```text
glassraid cartridge: 'examples/cartridge.png' (631x255 px, RS(178,77), stream_len=109470)
rows: 255/255 good, 0 bad
plate:  [#####################################################################################] recoverable: yes

glassraid cartridge: 'examples/damaged_contiguous.png' (631x255 px, RS(178,77), stream_len=109470)
rows: 204/255 good, 51 bad
plate:  [######################################################..................#############] recoverable: yes
```

## Commands

| Command | What it does | Example |
| --- | --- | --- |
| `pack` | Pack a folder into a `GRD1` PNG plate (`.png` added automatically; `dest` defaults to `.`; refuses to overwrite existing files or write inside `src`). | `python3 glassraid.py pack myfolder plate` |
| `unpack` | RS-recover, SHA-256-verify, and extract contents into a new or empty directory (defaults to `./<stem>`). | `python3 glassraid.py unpack damaged.png recovered` |
| `info` | Inspect geometry, ASCII health bar, and recoverability (read-only; optional `map.png` heat-strip is written only to a new path and never overwrites an existing file). | `python3 glassraid.py info damaged.png health.png` |
| `damage` | Blank a percentage (`0..100`) of whole pixel rows (scattered or contiguous) and re-encode the PNG. | `python3 glassraid.py damage plate.png damaged.png --percent 20 --contiguous --seed 42` |
| `repair` | Recover a damaged plate and atomically rewrite all 255 rows with full 77-row redundancy restored. | `python3 glassraid.py repair damaged.png fixed.png` |
| `demo` | Prove recovery live across 6 modes: scattered 20%, contiguous 20%, truncated 25%, 20 byte flips, 1-byte delete, and flip+crop 50. | `python3 glassraid.py demo` |

## How it works

```mermaid
flowchart LR
  subgraph Etch["Etch (Encode)"]
    A["Folder"] --> B["Deterministic PAX tar"]
    B --> C["zlib compress"]
    C --> D["Prepend 32B SHA-256"]
    D --> E["Split into 178 data strata"]
    E --> F["Cauchy RS adds 77 parity strata"]
    F --> G["16B GRD1 header + CRC32 per row"]
    G --> H["8-bit grayscale PNG (255 rows, level=0 stored blocks)"]
  end

  subgraph Read["Read (Decode)"]
    H2["8-bit grayscale PNG"] --> G2["Unzip or O(N) GRD1 row carve & check CRC32"]
    G2 -->|"bad CRC / filter / deflate = erasure"| F2["RS recover missing data strata"]
    F2 --> D2["Verify SHA-256"]
    D2 --> C2["zlib decompress"]
    C2 --> B2["Validate tar paths, caps & extract"]
  end
```

Each PNG scanline stores a 16-byte big-endian `GRD1` header spine followed immediately by its shard payload:

```text
+----------+---------+---+---+-------+---------------+-----------+--------------------+
|  GRD1    | row idx | k | m | flags | stream length |   CRC32   |      payload       |
| 4 bytes  | 1 byte  |1B |1B | 1B=0  |    4 bytes    |  4 bytes  |  ceil(len / k) B   |
+----------+---------+---+---+-------+---------------+-----------+--------------------+
|<-------------------- 16-byte big-endian header ---------------->|<-- shard bytes -->|
```

The CRC32 covers the first 12 header bytes plus the payload. Any row with a bad magic word, non-zero flags, invalid bounds, failed row CRC32, or corrupted deflate/filter scanline becomes an erasure handled by `RS(178, 77)`.

## Guarantees and honest limits

| Guarantee | Limit |
| --- | --- |
| Recovers any combination of up to `77` lost rows (`77/255 ≈ 30.196%`; highest passing CLI value is `damage --percent 30.1`). | Losing `>= 78` rows fails cleanly and writes no output. Because `damage` rounds up with `math.ceil(255 * percent / 100)`, `--percent 30.2` blanks `78` rows and is unrecoverable. |
| **Image-only lossless 8-bit grayscale PNG transport** with R1 container resilience: pixel row loss, single-byte flips in the 8-byte PNG signature or `IHDR` chunk/CRC (even stripping the first 40 bytes), `IDAT`/`IEND` CRC mismatches, corrupted `IDAT` chunk-type bytes (even all 4 bytes wiped, upper or lower case), `IDAT` deflate/Adler-32 byte flips, corrupted scanline filter bytes, single/multi-byte `IDAT` insertions/deletions, inflated or shrunk `IDAT` chunk lengths (including `len=0`), missing `IEND`, and truncated `IDAT`/`IEND` chunks all fall back to an `O(N)` byte-budgeted raw `GRD1` row carver that infers row width (`16 + ceil(rlen / rk)`) when `IHDR` is missing or damaged. Lowercase ancillary chunks (`tEXt`, `pHYs`) are skipped. | `IHDR` height is capped at `4096` rows (`0 < nh <= 4096`). On non-`GRD1` PNGs, missing/bad signatures, bad `IHDR` CRCs, unknown uppercase critical chunks (`PLTE`, `FOOB`), and `IDAT` before `IHDR` are rejected with `GlassRAIDError`, while valid `GRD1` cartridges still recover via the carver (intentional R1 design so signature/`IHDR`/`IDAT` damage remains recoverable). Truncation cutting more than `77` rows (e.g. `60%`) fails cleanly. Because `decode_png` carves around damaged framing, damaged plates may be rejected by strict decoders such as `libpng`/Pillow until `repair` rewrites a spec-compliant PNG. Does **not** survive lossy JPEG/social-media recompression, resizing, horizontal cropping, or RGB/RGBA/16-bit/palettized conversion. |
| **Contents-only recovery:** recovers file bytes, directory tree, and UTF-8 relative paths verified end-to-end by SHA-256. | Extracted permissions are normalized to `0644` (files) and `0755` (directories); **mtimes, ownership, and symlinks are dropped** (symlinks/non-regular files cannot be packed). On POSIX, non-UTF-8 filename bytes follow Python's filesystem encoding (surrogate escapes). |
| Enforces `8 MiB` packed, `64 MiB` uncompressed tar, and `10,000` entry caps symmetrically at pack and unpack (files growing mid-pack are read bounded to `st_size + 1` bytes and rejected); rejects **GNU and PAX sparse tar members** (including global PAX headers; `64 MiB` cap enforced on all members). | Oversized archives, mid-pack size changes, or sparse members are rejected before extraction; max-size plates are very wide (`~47,145x255 px` at `8 MiB` packed), which some viewers struggle to render. Rows are stored uncompressed (`level=0`), so the PNG is about `255/178 ≈ 1.43×` the zlib-compressed archive plus 16-byte row headers and PNG chunk overhead (no extra compression). |
| Rejects Windows-illegal characters (`\`, `/`, `:`, `*`, `?`, `"`, `<`, `>`, `\|`), ASCII control characters (`ord < 32`, incl. NUL/`\n`), trailing dots/spaces, and Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1`–`COM9`, `LPT1`–`LPT9`, `CONIN$`, `CONOUT$`) at both pack and unpack. | Files or directories using those characters/names (including valid Linux names like timestamps with `:` or `aux.c`) cannot be packed or unpacked. |
| `pack`, `damage`, and `repair` write atomically via a sibling temp file (`NamedTemporaryFile(..., buffering=0)`) with a full-write loop (`while data: data = data[fh.write(data):]`) + `os.fsync(fh.fileno())` + `os.chmod` + `os.replace`, without mutating `os.umask`, setting new files to `0644` and preserving an existing regular file's `0777` permission bits on overwrite (setuid/setgid/sticky stripped; symlinks not followed; including in-place `repair plate.png plate.png`), leaving targets intact on failure. Reads default to `limit=MAX_RAW_BYTES` (`64 MiB`) and `decode_png` rejects inputs `> MAX_RAW_BYTES` before entering the carver. | `pack` refuses to overwrite an existing file or write inside the source folder (checked via `os.path.samefile` walking parent dirs, safe across symlinks, NTFS, and case-insensitive macOS APFS); `unpack` requires a new/empty directory; `info <map.png>` rejects an empty path or existing file; `damage` and `repair` atomically overwrite an existing target path. File contents are `fsync`ed before `os.replace`, though parent-directory `fsync` is not called on POSIX. On Windows, replacing a read-only target still fails cleanly (`os.replace` raises `PermissionError`, leaving the target intact and temp cleaned up). On POSIX, `0644` is applied explicitly for new files rather than inheriting a restrictive `0077` umask. `unpack` validates all members, paths, and SHA-256 in memory first, but writes extracted files directly; a disk-full or I/O error mid-extraction may leave partial files in `out_dir`. A retry into the same folder then fails with `bad out dir` until you delete the partial output. |
| Packing the same folder twice on the same machine produces identical PNG bytes (`repair` restores identical bytes on the same machine). | Same-machine determinism only; `zlib` output can differ across OSes, architectures, and Python/`zlib` builds. |
| Protects integrity with a 32-byte SHA-256 digest inside the RS-protected stream. | Integrity verification, not encryption; anyone with the PNG plate can inspect or unpack its contents. |
| Per-row CRC32 detects damage and marks a row as an erasure. | CRC32 is not authentication: a crafted plate can carry valid CRCs and custom geometry. SHA-256 still rejects any wrong payload before extraction, so hostile plates only cause clean errors, never wrong output. |
| `info` inspects row CRCs and `stream_len` bounds without modifying files. | `recoverable: yes` confirms at least `k` valid rows and valid `stream_len` bounds; SHA-256 is verified during `unpack` and `repair`. |
| Preserves exact case in archived tar names and rejects dir-vs-file case collisions before extraction. | On case-insensitive filesystems (Windows, macOS), same-type files whose names differ only by case overwrite each other silently on unpack (no error, and SHA-256 still passes because it checks the packed stream, not the extracted tree). |

## Design decisions

- `GF(2^8)` arithmetic uses primitive polynomial `0x11D` with precomputed `EXP` (512) and `LOG` (256) lookup tables.
- Systematic Cauchy parity matrix (`gf_inv((k + r) ^ c)`) guarantees every square submatrix of surviving rows is invertible.
- Cached `bytes.translate` tables and big-endian `int.from_bytes` XOR keep pure-Python RS coding fast without third-party dependencies.
- Each scanline is written as its own `level=0` uncompressed stored deflate block (`<= 47,145` bytes even at 8 MiB max capacity, fitting inside a single 65,535-byte block). On any signature, `IHDR`, chunk, CRC, or zlib damage, `decode_png` falls back to an `O(N)` byte-budgeted raw `GRD1` row carver (`max(65536, 4 * len(data))` CRC bytes) that infers row width (`16 + ceil(rlen / rk)`) when `IHDR` is unavailable — recovering single-byte flips anywhere from byte 0 to EOF, missing first 40 bytes, 4-byte `IDAT` type wipes, and shrunk `IDAT` lengths with zero heuristic guesswork (CLI geometry is fixed at `RS(178,77)`, while `RSCodec` and `unframe_rows` are parameterized).
- Self-describing per-row `GRD1` headers resolve `(k, m, stream_len)` by unique-index majority vote (blocking naive duplicate-index flooding; CRC32 checks integrity, not cryptographic authentication).
- The 32-byte SHA-256 digest lives inside the RS-protected stream, and decoding, decompression, path/sparse checks, and SHA-256 verification all finish before writing extracted files.

## Testing and Sprint budget

Built for the Code Olympics Winter 2026 Sprint lane: Python 3.9+ standard library only, with `glassraid.py` at **`300 / 300`** counted lines, **0 semicolons**, **0 walrus operators**, and max line length **`120`** characters.

```text
$ python3 -m unittest discover -s tests -v
...
Ran 99 tests in 45.888s   # Linux (WSL Ubuntu, Python 3.14.4)
Ran 99 tests in 114.208s  # Windows 11 (Python 3.14.5)

OK
```

```text
$ python3 sprint_count.py
   300  glassraid.py
   300  TOTAL of 300: inside the limit
        8 test file(s) not counted
```

<details>
<summary>Edge cases covered (99 tests across 8 modules)</summary>

- **Input & capacity:** empty folders, missing or non-directory sources, unreadable directories, pre-read `> 64 MiB` raw tar rejection (including 10 KiB record rounding), post-tar `buf.tell() <= 64 MiB` cap for PAX headers, mid-pack file size change rejection (bounded read to `st_size + 1` bytes), default `limit=MAX_RAW_BYTES` (`64 MiB`) cartridge read bound and pre-carver `PNG too large` check in `decode_png`, decompression bombs, GNU/PAX sparse tar (including global PAX headers) `> 64 MiB` bypass rejection, **long filenames (`> 100` bytes) and nested long paths via `PAX_FORMAT`**, tar error messages naming the failing file, `pack` refusing to overwrite existing files or write inside the source folder (via `os.path.samefile`, incl. missing nested subdirs and case-insensitive aliases), and pack/unpack symmetry for the `10,000`-member cap.
- **Unsafe archives & Windows safety:** symlinks, hardlinks, FIFOs, device nodes, absolute paths, `..` traversal (Zip-Slip), ASCII control bytes (`ord < 32`, incl. NUL/`\n`), Windows-illegal chars (`\`, `:`, `*`, `?`, `"`, `<`, `>`, `|`), trailing dots/spaces, Windows reserved names (`CON`..`LPT9`), console device names (`CONIN$`, `CONOUT$`), duplicate keys, dir-vs-file case collisions (`case-colliding tar path`, both orders), missing parents, file/dir collisions, truncated members, and non-empty/file/symlink targets (including normalized trailing-slash and dot symlinks like `sym/`, `sym/.`, and `broken_sym/`).
- **PNG R1 resilience & CLI:** exhaustive single-byte flip test across every byte (`0..len-1`, incl. signature and `IHDR`), stripping the first 40 bytes (signature + `IHDR` + `IDAT` header), 640 KB forged-header marker flood (`O(N)` byte budget), unbuffered short-write loop in `_io`, `os.fsync` ordering before `os.replace`, `gf_mul_table` lazy cache hit verification, random single/multi-byte `IDAT` body/CRC flips, targeted `IDAT`/`IEND` CRC, Adler-32, `BFINAL`, and row-filter byte flips recovering cleanly; truncation (`70%`–`99%` recovers, `60%` fails cleanly, every byte offset of a tiny PNG handled without crash), missing/truncated `IEND`, truncated trailing chunk headers, `tEXt` after `IDAT`, inflated and shrunk `IDAT` lengths (including `len=0` and multi-IDAT shrunk/corrupt-ctype chunks), 4-byte `IDAT` type wipes (upper and lower case), unknown critical PNG chunks (`PLTE`, `FOOB`) and `IDAT` before `IHDR` rejected on non-`GRD1` PNGs while ancillary chunks (`tEXt`, `pHYs`) are skipped, tiny `w < 16` corrupt PNGs containing `GRD1` bytes, CRC-budget-bounded `GRD1` marker-flood test (`w = 50000`), single- and multi-byte `IDAT` insertions/deletions, and linear-time rejection of adversarial marker runs; strict rejection of `bad_ihdr_crc`, `truncated_ihdr_crc`, malformed zero-recoverable-bytes deflate, duplicate/missing `IHDR`, non-8-bit-grayscale PNGs, `35%` (`90`-row) loss, 3-arg `pack` and default-stem 1-arg `unpack`, atomic in-place `repair` + `os.replace` failure safety + `NamedTemporaryFile`/`os.chmod` mode contract (`0644` for new files regardless of umask, no `os.umask` mutation, setuid/setgid stripping, symlink handling) + read-only target cleanup, empty-payload `cmd_info` health bar, `info` rejecting empty (`""`) or existing map paths without overwriting, forged `stream_len == 32` or oversized `stream_len` rejected before RS decode (`info` reports `recoverable: no`), `_zdec(..., forgive=True)` rejecting oversized raw-deflate streams, SHA-256 tamper rejection, and ASCII-only console output on non-ASCII paths.

</details>

## Max-size benchmark

- **Packing & encoding `8,300,000` incompressible random bytes (`11,901,428`-byte `46661x255` PNG):** `1.65 s` on Windows 11 (`Python 3.14.5`, after `gf_mul_table` lazy-cache fix; `1.33 s` prior idle run on Python 3.13.14).
- **Worst-case 77-row erasure recovery (`~8 MiB` max-size cartridge):** `2.04 s` on Windows 11 (`Python 3.14.5`; `1.58 s` prior idle run on Python 3.13.14). On `1 MB RS(178,77)`, fixing `gf_mul_table` caching cut encode + worst-77-row decode from `0.949 s` to `0.443 s` on Windows (`0.212 s` on Linux WSL Ubuntu, Python 3.14.4).

## AI usage

AI coding assistants were used to help draft the architecture, implement `glassraid.py` and the `unittest` suites under `tests/`, and review edge cases and documentation. Every milestone was verified by running `unittest` and `sprint_count.py` directly on the local workspace, and I can explain how each part of the code works.
