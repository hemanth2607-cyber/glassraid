# GlassRAID

GlassRAID is a Python 3 standard-library-only corruption-tolerant archive for the **Code Olympics Winter Championship 2026 (SPRINT Lane)**. It deterministically packs a folder into an 8-bit grayscale PNG ("cartridge") protected by systematic Cauchy Reed-Solomon erasure coding over `GF(2^8)` (`K=178` data rows, `M=77` parity rows, `N=255` total rows) and per-row CRC32 framing, allowing exact byte-for-byte recovery even when up to 77 rows (30.2%) are damaged or blanked.

## Sprint Discipline

- **Standard library only:** No third-party packages, vendored core code, or external helper scripts.
- **Line budget:** Production code lives solely in `glassraid.py` (`<= 300` counted lines via `sprint_count.py`, targeting `<= 280`).
- **Portability & determinism:** Binary I/O only, ASCII-only console output (`ascii()`-escaped paths), and same-machine deterministic packing (do not assume cross-platform byte identity because `zlib` implementations differ across platforms).
- **Important format constraint:** cartridges must stay 8-bit grayscale (`IHDR` bit depth 8, color type 0). Re-saving or converting a cartridge to RGB/RGBA or re-indexing palettes alters or invalidates the row framing.

## Requirements

- **Python 3.9+** (standard library only; no `pip` dependencies).

## Basic Usage (Milestone 3)

Pack a folder into an 8-bit grayscale PNG cartridge:

```bash
python3 glassraid.py pack path/to/folder cartridge.png
```

Recover and verify the folder from a cartridge into a new or empty directory:

```bash
python3 glassraid.py unpack cartridge.png path/to/output_dir
```

## Running Tests

Run the full test suite:

```bash
python3 -m unittest discover -s tests -v
```

Check the Sprint line budget:

```bash
python3 sprint_count.py
```

---

*Note: Full CLI documentation (`info`, `damage`, `demo`), design decisions, honest limits, max-size (8 MB) benchmark results, and AI-usage notes will be completed in Milestone 4.*
