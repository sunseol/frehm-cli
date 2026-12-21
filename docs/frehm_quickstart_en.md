# Frehm Quickstart Guide (English · First 5 Minutes)

[한국어 빠른 시작](frehm_quickstart_ko.md) · [README](../README.md) · [Project JSON Spec](frehm_project_format.md)

<a id="install"></a>

## Install with one command

### Homebrew on Apple Silicon

With Homebrew and Xcode Command Line Tools on macOS 12 or later, run this command. The [formula](https://github.com/sunseol/homebrew-tap) installs FFmpeg for you.

```sh
brew install sunseol/tap/frehm
```

Skip ahead to [Create your first video](#first-cut). Use `brew upgrade sunseol/tap/frehm` to update or `brew uninstall sunseol/tap/frehm` to remove it. When switching from another installation, check `type -a frehm` to see which copy runs first.

### Script for Ubuntu, Debian or macOS

Use Bash or Zsh with `curl`. On macOS, start with Homebrew and Xcode Command Line Tools. On Ubuntu or Debian, use a system with `apt`. No checkout is required.

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --setup) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

The [installer](../install.sh) checks the pinned source and any [prebuilt core](https://github.com/sunseol/homebrew-tap/releases) with SHA-256. On Apple Silicon (macOS 12+) and glibc Linux (x86_64 or ARM64), a C compiler links the core with local FFmpeg libraries. You can skip installing Rust. Other hosts build from source.

- `--setup` installs missing C and FFmpeg build tools. It installs Rust 1.85+ and Cargo only for source builds. Linux may prompt for `sudo`.
- The binary lives at `~/.local/frehm/bin/frehm`. The final `export` activates it immediately. Setup adds a PATH line once for future Bash or Zsh sessions. If your shell profile is a symlink, add the printed PATH line yourself.
- To manage packages and profiles yourself, prepare the tools first and replace `--setup` with `--install`. Use `--source` to build the entire CLI with your existing Rust and Cargo installation.

<a id="first-cut"></a>

### Create your first video

In a terminal, type one word and press Enter.

```sh
frehm
```

1. Drag an MP4 or MOV into the terminal or paste its path. Press Enter. If the file cannot be found, choose it again.
2. Type your caption and press Enter, or leave the caption blank to skip it.
3. Open `final.mp4` at the full path printed on the last line. In Finder, press Command-Shift-G and paste the path.

If you only see a command list, update using your installation method and use `type -a frehm` to check which copy runs first.

### Specify a file and caption in one command

Skip this command if you already made your first edit above. Otherwise, open a terminal in the folder with your video and replace `trip.mov` with its filename.

```sh
frehm start "trip.mov" --text "Day one"
```

**Open `frehm-edit/final.mp4`.** The first five seconds get short fades and your caption. Shorter videos use the entire clip. For a cut without a caption, omit `--text "Day one"`.

- **Choose another scene.** Run `frehm start "trip.mov" --start 2.5 --duration 3` to take up to three seconds starting at 2.5 seconds. The next cut goes into `frehm-edit-2`. Your original and earlier edits stay intact.
- **Find your video.** Check `output_path` in the terminal. Output goes into the current directory. Use `--output-dir "new folder"` to name a folder that does not exist yet.
- **Keep editing.** Store `project.json` together with `clip.mov`, the working copy of the selected excerpt. The middle frame is in `preview.png`. The video is 30 fps with a long edge of up to 1280 pixels.

To change the caption from the first command, edit the new project at revision 1 and render a second file.

```sh
frehm edit frehm-edit/project.json --expected-revision 1 --response-mode delta \
  --commands '[{"op":"edit_subtitle","clip_id":"caption","text":"Seoul at night"}]'
frehm render frehm-edit/project.json --output frehm-edit/second.mp4
```

If `start` is missing, update using the same installation method and check `frehm start --help`. If you have no video handy, run `frehm demo --fast --output-dir ./frehm_demo` and continue with the subtitle query in section 1.2.

### Update or uninstall

For a script installation, repeat the install command to update to the pinned version. An intact installation skips rebuilding. The following command removes files managed by the script and preserves projects, backups and system packages.

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --uninstall)
```

You can delete the inactive line ending in `# Frehm CLI` from your shell profile after removal. Path 1 below is for users who have a separate Mac release package. Path 2 covers local development and Docker.

[License](../LICENSE) · You may sell, monetize and deliver your own media. Offering the software itself commercially requires separate permission.

---

## Path 1. For users who already have the macOS release package

Run these commands inside the folder containing the downloaded release files (`frehm-v0.1.0-beta.1-macos-arm64.tar.gz`, `frehm-v0.1.0-beta.1-product-showcase.tar.gz`, `install.sh`, `BUILD_MANIFEST.json`, `SHA256SUMS`).

### 1.1 Verify Checksums & Install (1 min)

> **Safety rule**: If any entry in `shasum -a 256 -c SHA256SUMS` fails (`FAILED`), **stop immediately** and do not run `install.sh` or proceed with corrupted/tampered files.

```sh
# 1) Verify checksums for install.sh and archives BEFORE executing anything (stop on mismatch)
shasum -a 256 -c SHA256SUMS || { echo "Checksum verification failed: aborting install." >&2; exit 1; }

# 2) Install runtime dependency (skip if already installed)
brew install ffmpeg

# 3) Install into a user-local prefix (`sh ./install.sh` works even without +x execute bit)
sh ./install.sh \
  --prefix "$HOME/.local/frehm" \
  --tarball ./frehm-v0.1.0-beta.1-macos-arm64.tar.gz \
  --checksums ./SHA256SUMS

# 4) Add to PATH and verify
export PATH="$HOME/.local/frehm/bin:$PATH"
frehm --version
frehm backends
```

### 1.2 First Edit — Built-In Demo (`demo --fast`, 2 min)

```sh
# 1) Generate a self-contained demo project (starts at revision 0)
frehm demo --output-dir ./frehm_demo --fast
frehm validate ./frehm_demo/project.json --check-assets

# 2) Query subtitle IDs and current revision (confirm `"rev":0`)
frehm query ./frehm_demo/project.json --sections clips --track-kind subtitle --compact-json

# 3) Atomically update price subtitle and move badge (rev 0 -> 1)
frehm edit ./frehm_demo/project.json \
  --expected-revision 0 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"특가 29,000원 · 로컬 100% 처리"},{"op":"move_clip","clip_id":"img_badge","dx":12,"dy":0}]'

# 4) Preview frame 115 and export with persistent chunk cache
frehm preview ./frehm_demo/project.json --frame 115 --output ./frehm_demo/check_f115.png
frehm render ./frehm_demo/project.json \
  --cache-dir ./frehm_demo/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./frehm_demo/demo_29000.mp4
```

Re-edit only the price the next day to reuse unchanged cached chunks:

```sh
frehm query ./frehm_demo/project.json --sections clips --track-kind subtitle --compact-json
frehm edit ./frehm_demo/project.json \
  --expected-revision 1 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'
frehm render ./frehm_demo/project.json \
  --cache-dir ./frehm_demo/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./frehm_demo/demo_19000.mp4
```

### 1.3 Downloaded Product Showcase Bundle (Inspect, Move & Re-Edit, 1 min)

The same-release `frehm-v0.1.0-beta.1-product-showcase.tar.gz` bundles before/after MP4s (`before_39000.mp4`, `after_29000.mp4`), visual check PNGs ([Before](images/showcase_before_39000.png) · [After](images/showcase_after_29000.png)), and a portable relative-path `project.json`:

```sh
tar -xzf ./frehm-v0.1.0-beta.1-product-showcase.tar.gz
frehm validate ./frehm-v0.1.0-beta.1-product-showcase/project.json --check-assets

# Note: the bundled showcase project starts at `"rev":3` (after initial undo back to 39,000원),
# unlike fresh `frehm demo` (`"rev":0`). Always pass the `"rev"` returned by `frehm query`.
frehm query ./frehm-v0.1.0-beta.1-product-showcase/project.json --sections clips --track-kind subtitle --compact-json

# Moving the folder to a new location preserves all relative asset links
cp -R ./frehm-v0.1.0-beta.1-product-showcase ./my_moved_showcase
frehm validate ./my_moved_showcase/project.json --check-assets

frehm edit ./my_moved_showcase/project.json \
  --expected-revision 3 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 오늘 무료배송"}]'

frehm render ./my_moved_showcase/project.json \
  --cache-dir ./my_moved_showcase/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./my_moved_showcase/after_19000.mp4
```

**Conflict & Undo Safety Rules**:
- If another user/process modified the project and your `--expected-revision` is stale, `frehm edit` exits with code `1` and `FREHM_E_REVISION_CONFLICT`, leaving `project.json` byte-for-byte unchanged.
- Re-query with `frehm query` before retrying text edits; never auto-retry relative `move_clip` (`dx`/`dy`) commands.
- Revert or reapply anytime with `frehm undo <project.json>` and `frehm redo <project.json>`.

### 1.4 Edit Your Own Local MP4 (4s Cut + Subtitle + Optional BGM · No Python/`jq`/Repo)

Use the `edit_my_video.sh` helper bundled inside `frehm-v0.1.0-beta.1-product-showcase.tar.gz`. It safely handles filenames with spaces, quotes (`"`), backslashes (`\`), and Unicode without manual JSON escaping, preserves vertical/portrait (`360x640`, `1080x1920`) or landscape video dimensions, keeps source audio when `MY_BGM=""` is empty, and never modifies your original media files.

```sh
# 1) Set input clip path and optional BGM (leave "" to keep source video audio only)
MY_CLIP='/path/to/my "spring" clip.mp4'
MY_BGM=""
# Or include BGM: MY_BGM='/path/to/bgm.wav'

# 2) Run bundled POSIX sh helper (writes to a new output folder)
SUB_TEXT='My local edited video' \
  sh ./frehm-v0.1.0-beta.1-product-showcase/edit_my_video.sh \
    "$MY_CLIP" "$MY_BGM" ./my_frehm_edit
```

- **Outputs**: `./my_frehm_edit/project.json`, `./my_frehm_edit/preview_f30.png` (1:1 input resolution), and `./my_frehm_edit/my_final.mp4` (H.264/AAC matching input portrait/landscape dimensions).
- Fails cleanly if the input is missing (`FREHM_EDIT_E_INPUT_MISSING`), shorter than 4 seconds (`FREHM_EDIT_E_TOO_SHORT`), or if the output folder already contains files (`FREHM_EDIT_E_OUTPUT_EXISTS`, preserving existing files).

### 1.5 Safe Rollback & Uninstall

```sh
sh ./install.sh --prefix "$HOME/.local/frehm" --rollback-latest
sh ./install.sh --prefix "$HOME/.local/frehm" --uninstall
```

---

## Separate Path: VFR Lossless Passthrough Limitation

```sh
frehm render ./vfr_project.json --no-cache --lossless --timing-mode vfr_passthrough --output ./vfr_trimmed.mkv
```

> **Limitation**: `--timing-mode vfr_passthrough` supports **1ms-precision lossless Matroska (`.mkv`, FFV1) video-only output** and does **not** support audio mixing (`has_audio=false`). Use default `--timing-mode cfr` for MP4 output or audio mixing.

---

## Path 2. One-Command Source Archive Preview (Developer Environment · No Git/Python/`jq`/Global Install)

Without waiting for a signed macOS binary distribution, developers can verify the clean source archive (`source_snapshot/frehm-v0.1.0-beta.1-source.tar.gz` + `SOURCE_SHA256SUMS`), extract it, and run one POSIX `sh` command to build offline and produce two MP4 versions (`before_39000.mp4` and `after_29000.mp4`) plus a re-editable project:

- **Bundle distinction & local generation**: `source_snapshot/` and `SOURCE_SHA256SUMS` are separate from the 5 binary release files (`release_files/` + `SHA256SUMS`). The binary, generated media assets, and both MP4 outputs are built locally on your machine.
- **Developer prerequisites**: `rustc`/`cargo` (≥ 1.85), C compiler, `pkg-config`, `ffmpeg`/`ffprobe`, and the 5 FFmpeg `libav*` dev headers (`libavformat`, `libavcodec`, `libavutil`, `libswscale`, `libswresample`; `libavfilter` not required). Passing `--frehm-bin /path/to/frehm` reuses an existing binary without requiring Rust/Cargo.
- This workflow builds locally. Mac binary releases have a separate verification and signing process.

```sh
# 1) Verify source archive checksum (Linux: sha256sum -c SOURCE_SHA256SUMS) and extract
shasum -a 256 -c SOURCE_SHA256SUMS || { echo "Checksum verification failed: aborting." >&2; exit 1; }
tar -xzf ./frehm-v0.1.0-beta.1-source.tar.gz
cd ./frehm-v0.1.0-beta.1-source

# 2) One-command offline source build & two-version MP4 preview (ignores any older frehm on PATH)
sh ./scripts/source_preview.sh --output-dir ../frehm_source_preview
```

- **Outputs to keep**: `../frehm_source_preview/project/before_39000.mp4`, `after_29000.mp4`, `project.json` (editable, `rev=1`), and `../frehm_source_preview/bin/frehm`.
- **Follow-up edit (`rev=1` → `2`, reusing chunk cache)**:
  ```sh
  ../frehm_source_preview/bin/frehm edit ../frehm_source_preview/project/project.json \
    --expected-revision 1 \
    --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'
  ../frehm_source_preview/bin/frehm render ../frehm_source_preview/project/project.json \
    --cache-dir ../frehm_source_preview/project/cache \
    --preset veryfast --crf 18 --chunk-frames 50 \
    --output ../frehm_source_preview/project/after_19000.mp4
  ```

### Alternative Path: Users Who Already Have Docker (Local Build Only · No Published Image)

Build from a fresh source directory with Docker. The first build downloads base images and Debian packages. Keep the resulting image local pending review of [FFmpeg distribution terms](../THIRD_PARTY_NOTICES.md).

```sh
# 1) From the extracted source root (frehm-v0.1.0-beta.1-source), stream ONLY required build files via ustar tar (avoids macOS xattr/PaxHeader)
#    (Network is required during build to fetch base images and Debian packages; final image omits Git/Rust/Python/source)
COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md \
  | docker build -t frehm-local:v0.1.0-beta.1 -

# 2) Run offline preview as non-root with read-only rootfs (mount a user-writable folder at /work; existing files are preserved)
WORK_DIR="$PWD/frehm_docker_work"
mkdir -p "$WORK_DIR"
docker run --rm --network none --read-only --tmpfs /tmp \
  --user "$(id -u):$(id -g)" -v "$WORK_DIR:/work" \
  --entrypoint /bin/sh frehm-local:v0.1.0-beta.1 \
  /usr/local/share/frehm/source_preview.sh \
    --frehm-bin /usr/local/bin/frehm --output-dir /work/result

# 3) Continue editing the generated project directly via the default CLI entrypoint (rev 1 -> 2)
docker run --rm --network none --read-only --tmpfs /tmp \
  --user "$(id -u):$(id -g)" -v "$WORK_DIR:/work" \
  frehm-local:v0.1.0-beta.1 \
  edit /work/result/project/project.json --expected-revision 1 \
    --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'
docker run --rm --network none --read-only --tmpfs /tmp \
  --user "$(id -u):$(id -g)" -v "$WORK_DIR:/work" \
  frehm-local:v0.1.0-beta.1 \
  render /work/result/project/project.json --cache-dir /work/result/project/cache \
    --preset veryfast --crf 18 --chunk-frames 50 --output /work/result/project/after_19000.mp4
```

### Source Checkout & Developer Helper Scripts (Optional · Requires Python 3)

The helper scripts under `examples/` are not bundled in the binary tarball; run them from a cloned repository root with `python3` (standard library only):

```sh
# 1) Build from source (requires rustc >= 1.85, C compiler, pkg-config, FFmpeg libav* dev headers)
(cd rust && cargo build --release --locked --workspace)
export PATH="$PWD/rust/target/release:$PATH"

# 2) Regenerate the 10s product showcase locally
python3 examples/product_showcase/build_product_showcase.py --output-dir ./frehm_showcase

# 3) Run the AI-agent conflict-safe price re-edit helper (retries only when target ID & original text are unchanged; blocks colleague overwrite and relative-move retries)
python3 examples/agent_reedit_price.py ./frehm_showcase/project.json \
  --match "원" \
  --new-text "주말특가 19,000원 · 오늘 무료배송" \
  --cache-dir ./frehm_showcase/cache \
  --output ./frehm_showcase/after_19000.mp4

# 4) Local MP4 shell helper (pure POSIX sh, no Python/jq; handles quotes, vertical video, and empty BGM)
sh ./examples/edit_my_video.sh /path/to/my_clip.mp4 "" ./my_frehm_edit
```

See [docs/public_beta_support_and_rollback.md](public_beta_support_and_rollback.md) for bug reporting/rollback/withdrawal procedures and [docs/dev_internal_migration_notes.md](dev_internal_migration_notes.md) for the internal Python verifier harness.
