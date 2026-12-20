# Frehm third-party notices

The Frehm Source-Available License in the accompanying LICENSE covers Frehm's own software and embedded resources. Third-party components remain under their own terms.

## 1. Frehm Standalone Rust Binary (`rust/crates/frehm-core`, `rust/crates/frehm-cli`)

- **Rust crate dependencies**: None (`0` external crates in `rust/Cargo.lock`; uses Rust `std` only).
- **First-party embedded assets**:
  - `rust/crates/frehm-core/assets/frehm_hangul_sans_v1.json` — self-authored compositional Hangul/ASCII bitmap font.
  - `rust/crates/frehm-core/assets/frehm_metal.metal` — self-authored Apple Metal shader source.
  - `rust/crates/frehm-core/assets/web_player.html` — self-authored local HTTP preview UI.
  - `rust/crates/frehm-core/src/libav_shim.c` — self-authored C media I/O bridge (no `libavfilter`).

### System Runtime Media Libraries (Dynamic Linking — Important)

The Frehm `v0.1.0-beta.1` standalone binary dynamically links host-installed FFmpeg libraries at runtime and invokes host `ffmpeg`/`ffprobe` binaries for container/codec I/O:

- Linked libraries: `libavformat`, `libavcodec`, `libavutil`, `libswscale`, `libswresample` (`libavfilter` is **never** linked or used).
- **Important licensing notice for distribution**:
  - Frehm release archives do **not** bundle FFmpeg binaries or `libav*` shared libraries. Users install FFmpeg separately (e.g., Homebrew on macOS or APT on Linux).
  - Review the actual build configuration before distributing a binary or container. The Docker recipe installs FFmpeg inside the image. FFmpeg can be built under different terms depending on its components. In particular, review `--enable-gpl`, `--enable-nonfree` and the selected codecs. See [FFmpeg's license guidance](https://ffmpeg.org/legal.html). Local build instructions do not establish permission to redistribute a linked binary or image.

## 2. Repository Verification & Benchmark Assets (Not Bundled in Standalone Rust Binary)

- `assets/fonts/veb_hangul_gothic_v1.json`, `assets/fonts/veb_hangul_serif_alt_v1.json`:
  - Declared `CC0-1.0` (VEB deterministic Hangul compositional bitmap fonts).
- `src/frehm/assets/frehm_hangul_sans_v1.json`:
  - Self-authored bitmap font (same origin as Rust embedded font).
- Python verification harness dependencies (`requirements.lock`, `pyproject.toml`, `tests/`, `scripts/` — verification only):
  - `jsonschema` (MIT)
  - `numpy` (BSD-3-Clause)
  - `psutil` (BSD-3-Clause)
  - `pytest` (MIT, dev/test only)
  - See `requirements.lock` for exact pinned versions.

## 3. Sample & Demo Media (Product Showcase Bundle)

- All demo videos, product showcase graphics, subtitles, and audio tracks are **100% procedurally generated locally** by Frehm or accompanying first-party scripts. Zero third-party copyrighted videos, stock photos, music, or external TTF/OTF font files are included in the repository or release archive.
- Section 3 of LICENSE permits commercial reuse of Frehm's generated sample media. The accompanying software, including the editing helper, remains subject to the software terms. Third-party material supplied by users requires its own permissions.
