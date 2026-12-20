#!/bin/sh
# Edit a user-owned local MP4 (4s cut + split + subtitle + optional BGM) with Frehm.
# Pure POSIX sh — zero Python, zero jq, zero Git, zero Rust toolchain required.
# Never modifies, renames, or deletes the original source media files or existing output files.
#
# Usage:
#   sh ./edit_my_video.sh <my_clip.mp4> [bgm.wav] [output_dir]
#
# Environment:
#   FREHM_BIN   Optional path to `frehm` binary (default: `frehm` on PATH)
#   SUB_TEXT    Optional subtitle text (default: "내 로컬 영상 4초 편집")

set -eu

if [ "$#" -lt 1 ] || [ "$1" = "-h" ] || [ "$1" = "--help" ]; then
  cat <<'EOF'
Usage: sh ./edit_my_video.sh <my_clip.mp4> [bgm.wav] [output_dir]

Creates a new Frehm project from your local MP4 without modifying the source file:
  - Safely handles filenames with Hangul, spaces, quotes ("), and backslashes (\)
  - Preserves vertical/portrait or landscape input video resolution (e.g. 360x640, 1280x720)
  - Cuts a 4-second segment (0s..4s), splits it at 2s, adds a responsive subtitle
  - Mixes optional BGM at -12 dB when [bgm.wav] is given (omit or pass "" to keep source audio only)
  - Exports a 1:1 scale preview PNG (preview_f30.png) and cached H.264/AAC MP4 (my_final.mp4)

Environment variables:
  FREHM_BIN   Path to frehm CLI (default: frehm on PATH)
  SUB_TEXT    Subtitle text (default: 내 로컬 영상 4초 편집)
EOF
  exit 0
fi

FREHM_BIN="${FREHM_BIN:-frehm}"
SRC_VIDEO="$1"
SRC_BGM="${2:-}"
OUT_DIR="${3:-./my_frehm_edit}"
SUB_TEXT="${SUB_TEXT:-내 로컬 영상 4초 편집}"

require_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    echo "error[FREHM_EDIT_E_TOOL_MISSING]: required tool '$1' not found on PATH." >&2
    exit 1
  fi
}

abs_file_path() {
  _dir="$(CDPATH= cd -- "$(dirname -- "$1")" && pwd)"
  _base="$(basename -- "$1")"
  if [ "$_dir" = "/" ]; then
    printf '/%s\n' "$_base"
  else
    printf '%s/%s\n' "$_dir" "$_base"
  fi
}

json_escape() {
  # Escape backslash, double quote, and tab cleanly via POSIX sed (preserves UTF-8/Hangul verbatim).
  _tab="$(printf '\t')"
  printf '%s\n' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e "s/$_tab/\\\\t/g"
}

require_cmd "$FREHM_BIN"
require_cmd ffprobe

if [ ! -f "$SRC_VIDEO" ]; then
  echo "error[FREHM_EDIT_E_INPUT_MISSING]: input video file not found: $SRC_VIDEO" >&2
  exit 2
fi
if [ -n "$SRC_BGM" ] && [ ! -f "$SRC_BGM" ]; then
  echo "error[FREHM_EDIT_E_BGM_MISSING]: optional BGM file not found: $SRC_BGM" >&2
  exit 2
fi

# Protect existing files/directories before touching anything
if [ -z "$OUT_DIR" ] || [ "$OUT_DIR" = "/" ]; then
  echo "error[FREHM_EDIT_E_OUTPUT_EXISTS]: refusing empty or root '/' output directory." >&2
  exit 1
fi
if [ -L "$OUT_DIR" ]; then
  echo "error[FREHM_EDIT_E_OUTPUT_EXISTS]: refusing symlinked output directory: $OUT_DIR" >&2
  exit 1
fi
if [ -f "$OUT_DIR" ]; then
  echo "error[FREHM_EDIT_E_OUTPUT_EXISTS]: output path is an existing file (preserved): $OUT_DIR" >&2
  exit 1
fi
if [ -d "$OUT_DIR" ] && [ -n "$(ls -A "$OUT_DIR" 2>/dev/null)" ]; then
  echo "error[FREHM_EDIT_E_OUTPUT_EXISTS]: output directory is not empty (existing files preserved): $OUT_DIR" >&2
  exit 1
fi

ABS_VIDEO="$(abs_file_path "$SRC_VIDEO")"
ABS_BGM=""
if [ -n "$SRC_BGM" ]; then
  ABS_BGM="$(abs_file_path "$SRC_BGM")"
fi

# 1) Inspect input media (original file is read-only)
"$FREHM_BIN" inspect "$ABS_VIDEO" >/dev/null

VID_W="$(ffprobe -v error -select_streams v:0 -show_entries stream=width -of default=noprint_wrappers=1:nokey=1 "$ABS_VIDEO" | head -n 1)"
VID_H="$(ffprobe -v error -select_streams v:0 -show_entries stream=height -of default=noprint_wrappers=1:nokey=1 "$ABS_VIDEO" | head -n 1)"
VID_DUR="$(ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 "$ABS_VIDEO" | head -n 1)"

case "${VID_W:-}:${VID_H:-}" in
  *[!0-9:]*|:|*:|:* )
    echo "error[FREHM_EDIT_E_NO_VIDEO]: could not detect valid video dimensions in $SRC_VIDEO" >&2
    exit 1
    ;;
esac

if ! awk -v d="${VID_DUR:-0}" 'BEGIN { if ((d + 0) < 4.0) exit 1 }'; then
  echo "error[FREHM_EDIT_E_TOO_SHORT]: input video must be at least 4.0 seconds long (got ${VID_DUR:-unknown}s): $SRC_VIDEO" >&2
  exit 1
fi

# Preserve portrait/landscape resolution (even dimensions for H.264 yuv420p)
OUT_W=$((VID_W - (VID_W % 2)))
OUT_H=$((VID_H - (VID_H % 2)))
if [ "$OUT_W" -lt 64 ] || [ "$OUT_H" -lt 64 ]; then
  echo "error[FREHM_EDIT_E_NO_VIDEO]: video dimensions too small (${OUT_W}x${OUT_H}): $SRC_VIDEO" >&2
  exit 1
fi

# Responsive subtitle placement & font size for vertical (e.g. 360x640) and horizontal (e.g. 1280x720)
SUB_X=$((OUT_W / 2))
SUB_Y=$((OUT_H * 86 / 100))
SUB_MAX_W=$((OUT_W * 88 / 100))
MIN_DIM="$OUT_W"
if [ "$OUT_H" -lt "$MIN_DIM" ]; then
  MIN_DIM="$OUT_H"
fi
SUB_FONT=$((MIN_DIM / 20))
if [ "$SUB_FONT" -lt 18 ]; then
  SUB_FONT=18
elif [ "$SUB_FONT" -gt 34 ]; then
  SUB_FONT=34
fi

mkdir -p "$OUT_DIR"
OUT_DIR_ABS="$(CDPATH= cd -- "$OUT_DIR" && pwd)"
PROJ="$OUT_DIR_ABS/project.json"
CACHE_DIR="$OUT_DIR_ABS/cache"
PREVIEW_PNG="$OUT_DIR_ABS/preview_f30.png"
FINAL_MP4="$OUT_DIR_ABS/my_final.mp4"

# 2) Initialize project matching input dimensions (refuses to overwrite existing project.json)
"$FREHM_BIN" init "$PROJ" --project-id my-local-edit --width "$OUT_W" --height "$OUT_H" --fps 30/1 >/dev/null

# 3) Build JSON commands safely using POSIX printf '%s' (no Python, no jq, no shell unescaping)
ESC_VIDEO="$(json_escape "$ABS_VIDEO")"
ESC_SUB="$(json_escape "$SUB_TEXT")"

BASE_CMDS="$(printf '{"op":"add_asset","id":"src_v","kind":"video","path":"%s"},{"op":"add_track","id":"v0","kind":"video","z_index":0},{"op":"add_track","id":"t0","kind":"subtitle","z_index":5},{"op":"add_clip","track_id":"v0","clip":{"id":"c1","asset_id":"src_v","timeline_start":[0,1],"duration":[4,1],"source_in":[0,1],"source_out":[4,1],"fade_in_frames":8,"fade_out_frames":8}},{"op":"split_clip","clip_id":"c1","at_timeline_frame":[2,1],"new_clip_id":"c2"},{"op":"add_subtitle","track_id":"t0","clip":{"id":"sub1","text":"%s","timeline_start":[0,1],"duration":[4,1],"x":%d,"y":%d,"max_width":%d,"anchor":"center","align":"center","font_size":%d,"fg_rgb":[255,255,255],"bg_rgba":[12,18,30,215],"stroke_px":1}}' "$ESC_VIDEO" "$ESC_SUB" "$SUB_X" "$SUB_Y" "$SUB_MAX_W" "$SUB_FONT")"

if [ -n "$ABS_BGM" ]; then
  ESC_BGM="$(json_escape "$ABS_BGM")"
  BGM_CMDS="$(printf ',{"op":"add_asset","id":"src_bgm","kind":"audio","path":"%s"},{"op":"add_track","id":"a0","kind":"audio","z_index":0},{"op":"add_audio","track_id":"a0","clip":{"id":"bgm1","asset_id":"src_bgm","timeline_start":[0,1],"duration":[4,1],"gain_db":-12.0,"fade_in_ms":200.0,"fade_out_ms":300.0}}' "$ESC_BGM")"
  CMDS="$(printf '[%s%s]' "$BASE_CMDS" "$BGM_CMDS")"
else
  CMDS="$(printf '[%s]' "$BASE_CMDS")"
fi

"$FREHM_BIN" edit "$PROJ" --expected-revision 0 --commands "$CMDS" >/dev/null
"$FREHM_BIN" validate "$PROJ" --check-assets >/dev/null
"$FREHM_BIN" preview "$PROJ" --frame 30 --scale 1.0 --output "$PREVIEW_PNG" >/dev/null
"$FREHM_BIN" render "$PROJ" --cache-dir "$CACHE_DIR" --output "$FINAL_MP4" >/dev/null

printf 'Done!\n  Canvas:  %sx%s\n  Project: %s\n  Preview: %s\n  Output:  %s\n' "$OUT_W" "$OUT_H" "$PROJ" "$PREVIEW_PNG" "$FINAL_MP4"
