<div align="center">

<h1>GlassRAID</h1>

<p>A corruption-tolerant archive: pack a folder into a PNG, lose up to 30% of its rows, get every byte back.</p>

<p>
  <img src="https://img.shields.io/badge/Python-3.9%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.9+">
  <img src="https://img.shields.io/badge/dependencies-stdlib%20only-2E7D32?style=flat-square" alt="stdlib only">
  <img src="https://img.shields.io/badge/Code%20Olympics%202026-Sprint-1565C0?style=flat-square" alt="Code Olympics 2026 Sprint">
  <img src="https://img.shields.io/badge/counted%20lines-299%2F300-2E7D32?style=flat-square" alt="counted lines 299/300">
  <img src="https://img.shields.io/badge/tests-57%20passing-2E7D32?style=flat-square" alt="tests 57 passing">
</p>

</div>

## See it

<p align="center">
  <img src="examples/cartridge.png" alt="Intact GlassRAID cartridge" width="100%">
  <br>
  <em>Intact cartridge (640x255, 161,986 bytes, 255/255 rows healthy)</em>
</p>

<p align="center">
  <img src="examples/damaged_contiguous.png" alt="Damaged GlassRAID cartridge with 20% contiguous rows wiped" width="100%">
  <br>
  <em>20% of rows destroyed: still fully recoverable (640x255, 129,900 bytes, 204/255 rows healthy)</em>
</p>

<p align="center">
  <img src="examples/damaged_scattered.png" alt="Damaged GlassRAID cartridge with 20% scattered rows wiped" width="75%">
  <br>
  <em>20% scattered row loss (640x255, 130,028 bytes, 51 rows wiped)</em>
</p>

## Why this exists

Archives stored on flaky media or passed through lossy pipelines lose blocks, and plain checksums can only tell you that a file is broken. GlassRAID adds systematic Reed-Solomon parity over `GF(2^8)` so any 77 of its 255 rows can vanish and every file still comes back byte-for-byte, verified end-to-end by SHA-256. Each cartridge is a standard 8-bit grayscale PNG you can open, share, inspect, and even re-save losslessly as grayscale.

## Quick start

```text
$ python3 glassraid.py pack <sample> examples/cartridge
packed '<sample>' -> '.\\examples/cartridge.png'

$ python3 glassraid.py info examples/cartridge.png
cartridge: 'examples/cartridge.png' (640x255, k=178, m=77, stream_len=110947)
rows: 255/255 good, 0 bad
health: [#####################################################################################] recoverable: yes

$ python3 glassraid.py damage examples/cartridge.png examples/damaged_contiguous.png --percent 20 --contiguous --seed 42
damaged 51/255 rows -> 'examples/damaged_contiguous.png'

$ python3 glassraid.py info examples/damaged_contiguous.png
cartridge: 'examples/damaged_contiguous.png' (640x255, k=178, m=77, stream_len=110947)
rows: 204/255 good, 51 bad
health: [######################################################..................#############] recoverable: yes

$ python3 glassraid.py unpack examples/damaged_contiguous.png <tmp>/recovered
unpacked 10 entries -> '<tmp>\\recovered'
# recursive byte comparison: recovered_equals_sample: True

$ python3 glassraid.py repair examples/damaged_contiguous.png <tmp>/repaired.png
repaired 'examples/damaged_contiguous.png' -> '<tmp>\\repaired.png'
# byte comparison: repaired_equals_cartridge: True
# sha256: f96f2c1fd82a78b84107054d42c034767b857dd30404ead9836d15cbff254538

$ python3 glassraid.py damage examples/cartridge.png <tmp>/too_much.png --percent 35 --contiguous --seed 42
damaged 90/255 rows -> '<tmp>\\too_much.png'

$ python3 glassraid.py unpack <tmp>/too_much.png <tmp>/should_not_exist
error: too many lost shards: need 178
# should_not_exist exists: False
```

## Commands

| Command | What it does | Example |
| --- | --- | --- |
| `pack` | Pack a folder into a cartridge PNG (`.png` added automatically; destination defaults to `.`). | `python3 glassraid.py pack myfolder cartridge` |
| `unpack` | Verify and extract a cartridge into a new or empty directory (defaults to `./<stem>`). | `python3 glassraid.py unpack damaged.png recovered` |
| `info` | Inspect geometry, row health bar, and recoverability without writing anything. | `python3 glassraid.py info damaged.png` |
| `damage` | Blank a percentage (`0..100`) of pixel rows (scattered or contiguous) and re-encode the PNG. | `python3 glassraid.py damage cartridge.png damaged.png --percent 20 --contiguous --seed 42` |
| `repair` | Recover a damaged cartridge and rewrite all 255 rows with full redundancy restored (identical on the same machine). | `python3 glassraid.py repair damaged.png fixed.png` |
| `demo` | Generate a temp sample folder, damage 20% scattered and 20% contiguous, recover, and verify SHA-256. | `python3 glassraid.py demo` |

## How it works

```mermaid
flowchart LR
  subgraph Encode
    A["Folder"] --> B["Deterministic USTAR tar"]
    B --> C["zlib compress"]
    C --> D["Prepend 32B SHA-256"]
    D --> E["Split into 178 data rows"]
    E --> F["Cauchy RS adds 77 parity rows"]
    F --> G["16B GRD1 header + CRC32 per row"]
    G --> H["8-bit grayscale PNG (255 rows)"]
  end

  subgraph Decode
    H2["8-bit grayscale PNG"] --> G2["Parse rows & check CRC32"]
    G2 -->|"bad CRC = erasure"| F2["RS recover missing data rows"]
    F2 --> D2["Verify SHA-256"]
    D2 --> C2["zlib decompress"]
    C2 --> B2["Validate tar paths & extract"]
  end
```

Each PNG scanline stores one 16-byte header followed immediately by its shard payload:

```text
+----------+---------+---+---+-------+---------------+-----------+--------------------+
|  GRD1    | row idx | k | m | flags | stream length |   CRC32   |      payload       |
| 4 bytes  | 1 byte  |1B |1B | 1B=0  |    4 bytes    |  4 bytes  |  ceil(len / k) B   |
+----------+---------+---+---+-------+---------------+-----------+--------------------+
|<-------------------- 16-byte big-endian header ---------------->|<-- shard bytes -->|
```

The CRC32 covers the first 12 header bytes plus the payload. Any row with a bad magic byte, non-zero flags, invalid bounds, or failed CRC32 is treated as an erasure.

## Guarantees and honest limits

| Guarantee | Limit |
| --- | --- |
| Recovers any combination of up to `77` lost rows (`30.2%` of `255`). | Losing `>= 78` rows fails cleanly and writes no output. |
| Protects pixel rows against blanking or corruption inside valid PNG scanlines. | Pixel damage only; corrupting raw PNG signatures, chunk headers/CRCs, or `IDAT` zlib bytes breaks PNG decoding. |
| Decodes filter-0 output and lossless grayscale PNGs using filters `0..4`. | Cartridges must stay 8-bit grayscale; RGB/RGBA/16-bit or palettized conversions break decoding. |
| Enforces `8 MiB` packed, `64 MiB` uncompressed tar, and `10000` entry caps symmetrically at pack and unpack. | Oversized folders or archives above those caps are rejected cleanly; very large inputs make very wide images (~46,000 px at 8 MB) that some viewers may struggle to open. |
| Rejects backslashes and colons in file names at both pack and unpack for Windows safety. | File names containing `\` or `:` cannot be packed. |
| Packing the same folder twice on the same machine produces identical PNG bytes. | Same-machine determinism only; `zlib` compression output can differ across OSes, architectures, and Python/zlib builds. |
| Protects integrity with SHA-256 inside the RS-protected stream. | Not encryption; anyone with the cartridge PNG can inspect or unpack its contents. |
| Validates all members, paths, and SHA-256 in memory before creating output files or directories. | If the disk fills up or an I/O error hits mid-extraction, partial files may remain in the destination directory. |
| `info` checks row CRCs and stream-length bounds without modifying files. | `recoverable: yes` in `info` means at least `k` rows pass their CRC (and `stream_len` is in range); SHA-256 is verified at `unpack`/`repair`. |
| Preserves exact case in archived tar names. | On case-insensitive filesystems (Windows, macOS), names differing only by case overwrite each other on unpack. |
| `repair` rebuilds all 255 rows and restores full 77-row redundancy. | `repair` needs at least `178` good rows, just like `unpack`; otherwise it fails cleanly and writes nothing. |

## Design decisions

- `GF(2^8)` arithmetic uses primitive polynomial `0x11D` with precomputed `EXP` (512) and `LOG` (256) tables.
- Systematic Cauchy matrix (`gf_inv((k + r) ^ c)`) guarantees every square submatrix of surviving rows is invertible.
- Cached `bytes.translate` tables and big-endian `int.from_bytes` XOR keep pure-Python RS coding fast without third-party code.
- Self-describing per-row `GRD1` headers let valid rows resolve `(k, m, stream_len)` by unique-index majority vote.
- The 32-byte SHA-256 lives inside the RS-protected stream so recovered archives are verified end-to-end before extraction.
- Decoding, decompression, path checks, and SHA-256 verification all finish in memory before touching disk.

## Testing and Sprint budget

Built for the Code Olympics Winter 2026 Sprint lane: standard library only, with `glassraid.py` within the 300 counted-line limit (max line length 112 characters).

```text
$ python3 -m unittest discover -s tests -v
...
Ran 57 tests in 20.303s

OK
```

```text
$ python3 sprint_count.py
   299  glassraid.py
   299  TOTAL of 300: inside the limit
        7 test file(s) not counted
```

<details>
<summary>Edge cases covered</summary>

- **Input & capacity:** empty folders, missing or non-directory sources, unreadable directories, pre-read `> 64 MiB` raw tar rejection (including 512-byte padding and 1024-byte EOF trailer), decompression bombs, USTAR path length limits, and pack/unpack symmetry for member count and file names.
- **Unsafe archives:** symlinks, hardlinks, FIFOs, character/block devices, absolute paths, `..` traversal (Zip-Slip), NUL bytes, duplicate keys, missing parent dirs or file/dir collisions, truncated members, and existing files, symlinks, or non-empty target directories.
- **Cartridge & CLI:** non-PNG files, corrupt chunk CRCs, `IDAT` before `IHDR`, duplicate/missing `IHDR`/`IEND`, trailing bytes after `IEND` tolerated, unsupported PNG filter bytes, non-GlassRAID grayscale PNGs, majority-geometry disagreement, duplicate-row geometry vote, row CRC failures, `35%` (`90`-row) loss failure, `repair` on unrecoverable/non-cartridge inputs, SHA-256 tamper rejection, invalid `--percent` (`< 0`, `> 100`, `NaN`), and non-ASCII paths with ASCII-only console output.

</details>

## Max-size benchmark

Packing `8,300,000` incompressible random bytes (`8,302,707` packed, `11,902,465`-byte `46661x255` PNG) took `1.292s` on Windows 11 (`Python 3.14.5`).

## AI usage

AI coding assistants were used to help draft the architecture, implement `glassraid.py` and the `unittest` suites under `tests/`, and review edge cases and documentation. Every milestone was verified by running `unittest` and `sprint_count.py` directly on the local workspace, and I can explain how each part of the code works.

---

Video demo: <VIDEO_URL>
