#!/bin/sh
# Frehm One-Command Source Archive Preview (POSIX sh — no Git, Python, jq, or global install)
#
# Builds Frehm offline from a verified source snapshot (`cargo build --release --locked --offline`)
# or reuses an explicitly specified binary (`--frehm-bin <path>`, requiring no Rust/Cargo/cc/pkg-config),
# then reuses `frehm demo --fast`, `validate`, `query`, `edit`, `preview`, and `render` to generate
# two MP4 versions with different price subtitles (`before_39000.mp4` and `after_29000.mp4`) and leave
# an editable `project.json` for follow-up edits.
#
# Safety guarantees:
# - Never relies on an older `frehm` in PATH during default native source build.
# - Never performs global installs, privilege escalation, settings changes, or arbitrary `rm -rf`.
# - Refuses to overwrite existing non-empty directories, regular files, or symlinks.

set -eu

usage() {
  cat <<'EOF'
Usage: sh ./scripts/source_preview.sh [options]

Options:
  --output-dir DIR   Empty or non-existent output directory (default: fresh temp dir)
  --frehm-bin PATH   Explicitly reuse an existing frehm executable (skips Rust/Cargo build)
  --target-dir DIR   Cargo target directory for source build (default: CARGO_TARGET_DIR or temp dir)
  -h, --help         Show this help message

Developer prerequisites (default native source-build mode):
  rustc, cargo, C compiler (cc/gcc/clang), pkg-config, ffmpeg, ffprobe,
  and FFmpeg libav* dev headers (libavformat, libavcodec, libavutil, libswscale, libswresample).

Prebuilt binary mode (--frehm-bin):
  ffmpeg, ffprobe, and the executable passed to --frehm-bin (Rust/Cargo not required).
EOF
}

OUT_DIR=""
EXPLICIT_BIN=""
TARGET_DIR="${CARGO_TARGET_DIR:-}"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --output-dir)
      if [ "$#" -lt 2 ]; then
        echo "error[FREHM_PREVIEW_E_ARG]: --output-dir requires a directory path." >&2
        exit 2
      fi
      OUT_DIR="$2"
      shift 2
      ;;
    --frehm-bin)
      if [ "$#" -lt 2 ]; then
        echo "error[FREHM_PREVIEW_E_ARG]: --frehm-bin requires an executable path." >&2
        exit 2
      fi
      EXPLICIT_BIN="$2"
      shift 2
      ;;
    --target-dir)
      if [ "$#" -lt 2 ]; then
        echo "error[FREHM_PREVIEW_E_ARG]: --target-dir requires a directory path." >&2
        exit 2
      fi
      TARGET_DIR="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "error[FREHM_PREVIEW_E_ARG]: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

sha256_file() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    echo "error[FREHM_PREVIEW_E_TOOL_MISSING]: neither shasum nor sha256sum found on PATH." >&2
    return 1
  fi
}

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "error[FREHM_PREVIEW_E_TOOL_MISSING]: required tool '$1' not found on PATH ($2)." >&2
    exit 1
  fi
}

probe_mp4_streams() {
  _mp4="$1"
  _v_codec="$(ffprobe -v error -select_streams v:0 -show_entries stream=codec_name -of default=noprint_wrappers=1:nokey=1 "$_mp4")"
  _a_codec="$(ffprobe -v error -select_streams a:0 -show_entries stream=codec_name -of default=noprint_wrappers=1:nokey=1 "$_mp4")"
  if [ -z "$_v_codec" ] || [ -z "$_a_codec" ]; then
    echo "error[FREHM_PREVIEW_E_INVALID_MP4]: expected video and audio streams in $_mp4 (video='${_v_codec:-missing}', audio='${_a_codec:-missing}')." >&2
    exit 1
  fi
}

# 1) Validate runtime tools needed in all modes
require_cmd ffmpeg "install FFmpeg runtime (e.g. brew install ffmpeg or apt-get install ffmpeg)"
require_cmd ffprobe "install FFmpeg runtime (includes ffprobe)"

# 2) Validate output directory protection BEFORE creating/building anything
if [ -n "$OUT_DIR" ]; then
  if [ "$OUT_DIR" = "/" ]; then
    echo "error[FREHM_PREVIEW_E_OUTPUT_EXISTS]: refusing root '/' as --output-dir." >&2
    exit 1
  fi
  if [ -L "$OUT_DIR" ]; then
    echo "error[FREHM_PREVIEW_E_OUTPUT_EXISTS]: refusing symlinked --output-dir (existing target preserved): $OUT_DIR" >&2
    exit 1
  fi
  if [ -f "$OUT_DIR" ]; then
    echo "error[FREHM_PREVIEW_E_OUTPUT_EXISTS]: --output-dir is an existing file (preserved untouched): $OUT_DIR" >&2
    exit 1
  fi
  if [ -d "$OUT_DIR" ]; then
    if [ -n "$(ls -A "$OUT_DIR" 2>/dev/null)" ]; then
      echo "error[FREHM_PREVIEW_E_OUTPUT_EXISTS]: --output-dir is not empty (existing user files preserved untouched): $OUT_DIR" >&2
      echo "hint: choose a new directory path or omit --output-dir to use a disposable directory." >&2
      exit 1
    fi
  fi
fi

# 3) Validate mode-specific prerequisites BEFORE touching output directory
SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
SOURCE_ROOT="$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)"
FREHM_BIN=""
BUILD_MODE=""

if [ -n "$EXPLICIT_BIN" ]; then
  if [ ! -f "$EXPLICIT_BIN" ] || [ ! -x "$EXPLICIT_BIN" ]; then
    echo "error[FREHM_PREVIEW_E_BIN_INVALID]: --frehm-bin must be an existing executable file: $EXPLICIT_BIN" >&2
    exit 1
  fi
  _bin_dir="$(CDPATH= cd -- "$(dirname -- "$EXPLICIT_BIN")" && pwd)"
  FREHM_BIN="$_bin_dir/$(basename -- "$EXPLICIT_BIN")"
  BUILD_MODE="explicit_prebuilt_bin"
else
  # Default native source-build mode: NEVER falls back to an older `frehm` in PATH
  if [ ! -f "$SOURCE_ROOT/rust/Cargo.toml" ] || [ ! -f "$SOURCE_ROOT/rust/Cargo.lock" ]; then
    echo "error[FREHM_PREVIEW_E_SOURCE_MISSING]: expected rust/Cargo.toml and rust/Cargo.lock under $SOURCE_ROOT." >&2
    exit 1
  fi
  require_cmd cargo "install Rust toolchain (>= 1.85) or pass --frehm-bin <path>"
  require_cmd rustc "install Rust toolchain (>= 1.85) or pass --frehm-bin <path>"
  require_cmd pkg-config "install pkg-config (e.g. brew install pkg-config or apt-get install pkg-config)"

  _cc_ok=0
  if [ -n "${CC:-}" ] && command -v "$CC" >/dev/null 2>&1; then
    _cc_ok=1
  elif command -v cc >/dev/null 2>&1 || command -v gcc >/dev/null 2>&1 || command -v clang >/dev/null 2>&1; then
    _cc_ok=1
  fi
  if [ "$_cc_ok" -ne 1 ]; then
    echo "error[FREHM_PREVIEW_E_TOOL_MISSING]: no C compiler (cc/gcc/clang) found on PATH." >&2
    exit 1
  fi

  if ! pkg-config --exists libavformat libavcodec libavutil libswscale libswresample; then
    echo "error[FREHM_PREVIEW_E_LIBAV_MISSING]: FFmpeg libav* dev headers (libavformat/libavcodec/libavutil/libswscale/libswresample) not found via pkg-config." >&2
    echo "hint (macOS): brew install ffmpeg pkg-config" >&2
    echo "hint (Debian/Ubuntu): sudo apt-get install -y ffmpeg pkg-config gcc libc6-dev libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev" >&2
    exit 1
  fi
  BUILD_MODE="native_offline_source_build"
fi

# 4) Create output directory (fresh disposable temp dir if --output-dir omitted)
if [ -z "$OUT_DIR" ]; then
  OUT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/frehm_preview_XXXXXX")"
else
  mkdir -p "$OUT_DIR"
fi
OUT_DIR="$(CDPATH= cd -- "$OUT_DIR" && pwd)"

# 5) Build offline from local source when in default mode
if [ "$BUILD_MODE" = "native_offline_source_build" ]; then
  if [ -z "$TARGET_DIR" ]; then
    TARGET_DIR="$(mktemp -d "${TMPDIR:-/tmp}/frehm_cargo_target_XXXXXX")"
  else
    mkdir -p "$TARGET_DIR"
  fi
  TARGET_DIR="$(CDPATH= cd -- "$TARGET_DIR" && pwd)"

  printf '[1/5] Building frehm offline from local source (cargo build --release --locked --offline)...\n'
  CARGO_TARGET_DIR="$TARGET_DIR" cargo build \
    --manifest-path "$SOURCE_ROOT/rust/Cargo.toml" \
    --release \
    --locked \
    --offline \
    --bin frehm

  _built_bin="$TARGET_DIR/release/frehm"
  if [ ! -f "$_built_bin" ] || [ ! -x "$_built_bin" ]; then
    echo "error[FREHM_PREVIEW_E_BUILD_FAILED]: expected built binary missing at $_built_bin" >&2
    exit 1
  fi
  mkdir -p "$OUT_DIR/bin"
  cp "$_built_bin" "$OUT_DIR/bin/frehm"
  chmod 755 "$OUT_DIR/bin/frehm"
  FREHM_BIN="$OUT_DIR/bin/frehm"
else
  printf '[1/5] Reusing explicitly specified frehm binary: %s\n' "$FREHM_BIN"
fi

# 6) Verify CLI version & backend health
CLI_VERSION="$("$FREHM_BIN" --version)"
if ! "$FREHM_BIN" backends | grep -Eq '"ok":[[:space:]]*true'; then
  echo "error[FREHM_PREVIEW_E_CLI_HEALTH]: '$FREHM_BIN backends' did not report ok=true." >&2
  exit 1
fi

# 7) Generate Version 1 (39,000원) using existing `frehm demo --fast`
PROJ_DIR="$OUT_DIR/project"
PROJ_JSON="$PROJ_DIR/project.json"
CACHE_DIR="$PROJ_DIR/cache"
BEFORE_MP4="$PROJ_DIR/before_39000.mp4"
AFTER_MP4="$PROJ_DIR/after_29000.mp4"
PREVIEW_BEFORE="$PROJ_DIR/preview_before_f115.png"
PREVIEW_AFTER="$PROJ_DIR/preview_after_f115.png"

printf '[2/5] Generating editable project and Version 1 (39,000원) via frehm demo --fast...\n'
"$FREHM_BIN" demo --output-dir "$PROJ_DIR" --fast >/dev/null
cp "$PROJ_DIR/demo_final.mp4" "$BEFORE_MP4"
cp "$PROJ_DIR/preview_frame.png" "$PREVIEW_BEFORE"

if ! "$FREHM_BIN" validate "$PROJ_JSON" --check-assets | grep -Eq '"ok":[[:space:]]*true'; then
  echo "error[FREHM_PREVIEW_E_VALIDATE]: generated project failed validation." >&2
  exit 1
fi

# 8) Query rev=0 and apply structured JSON subtitle edit (39,000원 -> 29,000원)
printf '[3/5] Querying project revision and editing price subtitle (39,000원 -> 29,000원)...\n'
QUERY_V1="$("$FREHM_BIN" query "$PROJ_JSON" --sections clips --track-kind subtitle --compact-json)"
if ! printf '%s\n' "$QUERY_V1" | grep -q '"rev":0'; then
  echo "error[FREHM_PREVIEW_E_REV]: expected initial demo revision 0, got: $QUERY_V1" >&2
  exit 1
fi

if ! "$FREHM_BIN" edit "$PROJ_JSON" \
  --expected-revision 0 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"특가 29,000원 · 로컬 100% 처리"}]' \
  | grep -Eq '"ok":[[:space:]]*true'; then
  echo "error[FREHM_PREVIEW_E_EDIT]: failed to apply price subtitle edit." >&2
  exit 1
fi

QUERY_V2="$("$FREHM_BIN" query "$PROJ_JSON" --sections clips --track-kind subtitle --compact-json)"
if ! printf '%s\n' "$QUERY_V2" | grep -q '"rev":1'; then
  echo "error[FREHM_PREVIEW_E_REV]: expected revision 1 after edit, got: $QUERY_V2" >&2
  exit 1
fi

# 9) Render updated frame preview (1:1 scale matching demo's 640x360) and Version 2 MP4 reusing chunk cache
printf '[4/5] Rendering Version 2 (29,000원) MP4 and 640x360 preview frame with chunk cache reuse...\n'
"$FREHM_BIN" preview "$PROJ_JSON" --frame 115 --scale 1.0 --output "$PREVIEW_AFTER" >/dev/null
if ! "$FREHM_BIN" render "$PROJ_JSON" \
  --cache-dir "$CACHE_DIR" \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output "$AFTER_MP4" | grep -Eq '"ok":[[:space:]]*true'; then
  echo "error[FREHM_PREVIEW_E_RENDER]: failed to render after_29000.mp4." >&2
  exit 1
fi

# 10) Verify both MP4s (video + audio + distinct SHA-256) and matching 640x360 preview PNG sizes
printf '[5/5] Verifying both MP4 streams, 640x360 preview PNG dimensions, and SHA-256 digests...\n'
probe_mp4_streams "$BEFORE_MP4"
probe_mp4_streams "$AFTER_MP4"
BEFORE_DIMS="$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0:s=x "$PREVIEW_BEFORE")"
AFTER_DIMS="$(ffprobe -v error -select_streams v:0 -show_entries stream=width,height -of csv=p=0:s=x "$PREVIEW_AFTER")"
if [ "$BEFORE_DIMS" != "640x360" ] || [ "$AFTER_DIMS" != "640x360" ]; then
  echo "error[FREHM_PREVIEW_E_PREVIEW_SIZE]: expected both preview PNGs to be 640x360, got before='${BEFORE_DIMS:-unknown}', after='${AFTER_DIMS:-unknown}'." >&2
  exit 1
fi
BEFORE_SHA="$(sha256_file "$BEFORE_MP4")"
AFTER_SHA="$(sha256_file "$AFTER_MP4")"
if [ "$BEFORE_SHA" = "$AFTER_SHA" ]; then
  echo "error[FREHM_PREVIEW_E_NO_CHANGE]: before_39000.mp4 and after_29000.mp4 have identical SHA-256." >&2
  exit 1
fi

cat <<EOF

=== Frehm Source Preview Complete ===
Mode:            $BUILD_MODE
CLI:             $CLI_VERSION ($FREHM_BIN)
Output dir:      $OUT_DIR
Project JSON:    $PROJ_JSON (editable, current rev=1)
Version 1 MP4:   $BEFORE_MP4 (SHA-256: $BEFORE_SHA)
Version 2 MP4:   $AFTER_MP4 (SHA-256: $AFTER_SHA)
Preview frames:  $PREVIEW_BEFORE / $PREVIEW_AFTER

Next edit example (rev 1 -> 2, reusing cache):
  "$FREHM_BIN" edit "$PROJ_JSON" --expected-revision 1 \\
    --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'
  "$FREHM_BIN" render "$PROJ_JSON" --cache-dir "$CACHE_DIR" \\
    --preset veryfast --crf 18 --chunk-frames 50 --output "$PROJ_DIR/after_19000.mp4"
EOF
