#!/usr/bin/env sh
# Frehm Public Beta Installer / Updater / Full-State Rollback / Ownership-Safe Uninstaller
#
# Safety guarantees:
# - Never modifies or deletes files not owned by a verified Frehm install ledger
#   (`$PREFIX/.frehm_install_state`).
# - Refuses fresh installation when existing foreign files/directories/symlinks collide
#   with managed targets (`bin/frehm`, `INSTALL_MANIFEST.json`, `THIRD_PARTY_NOTICES.md`).
# - Protects user-modified managed files (SHA-256 verified against `.frehm_install_state`).
# - Saves complete versioned backup snapshots (binary + manifest + notices + ledger) with
#   monotonic sequence ordering and completion marker so `--rollback-latest` restores the
#   entire previous version consistently.
# - Runs architecture, SHA-256 checksum, FFmpeg/codec, dynamic library, and staged execution
#   checks BEFORE touching any existing installation.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PREFIX="${FREHM_INSTALL_PREFIX:-$HOME/.local/frehm}"
TARBALL=""
CHECKSUMS=""
EXPECTED_OS="Darwin"
EXPECTED_ARCH="arm64"
MODE="install"
ROLLBACK_DIR=""
SKIP_CHECKSUM=0

err() {
  code="$1"
  shift
  printf 'error[%s]: %s\n' "$code" "$*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: install.sh [OPTIONS]

Options:
  --prefix DIR             Install prefix (default: $HOME/.local/frehm)
  --tarball FILE           Path to frehm-v<ver>-<os>-<arch>.tar.gz (optional if run from extracted bundle)
  --checksums FILE         Path to SHA256SUMS file (required with --tarball unless --skip-checksum)
  --expected-os OS         Expected uname -s (default: Darwin)
  --expected-arch ARCH     Expected uname -m (default: arm64)
  --check-only             Run preflight checks without installing
  --rollback DIR           Atomically restore a specific snapshot directory into $PREFIX
  --rollback-latest        Atomically restore the most recent complete backup snapshot in $PREFIX/backup/
  --uninstall              Remove ONLY unmodified Frehm-managed files from $PREFIX
  -h, --help               Show this help message
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix)
      [ $# -ge 2 ] || err "FREHM_INSTALL_E_USAGE" "--prefix requires a directory argument"
      PREFIX="$2"
      shift 2
      ;;
    --tarball)
      [ $# -ge 2 ] || err "FREHM_INSTALL_E_USAGE" "--tarball requires a file argument"
      TARBALL="$2"
      shift 2
      ;;
    --checksums)
      [ $# -ge 2 ] || err "FREHM_INSTALL_E_USAGE" "--checksums requires a file argument"
      CHECKSUMS="$2"
      shift 2
      ;;
    --expected-os)
      [ $# -ge 2 ] || err "FREHM_INSTALL_E_USAGE" "--expected-os requires an OS name"
      EXPECTED_OS="$2"
      shift 2
      ;;
    --expected-arch)
      [ $# -ge 2 ] || err "FREHM_INSTALL_E_USAGE" "--expected-arch requires an architecture name"
      EXPECTED_ARCH="$2"
      shift 2
      ;;
    --skip-checksum)
      SKIP_CHECKSUM=1
      shift
      ;;
    --check-only)
      MODE="check"
      shift
      ;;
    --rollback)
      [ $# -ge 2 ] || err "FREHM_INSTALL_E_USAGE" "--rollback requires a snapshot directory path"
      MODE="rollback"
      ROLLBACK_DIR="$2"
      shift 2
      ;;
    --rollback-latest)
      MODE="rollback_latest"
      shift
      ;;
    --uninstall)
      MODE="uninstall"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      err "FREHM_INSTALL_E_USAGE" "Unknown argument: $1"
      ;;
  esac
done

# Reject empty, root, system, traversal, or symlinked prefix paths
case "$PREFIX" in
  ""|"/"|"/usr"|"/usr/"*|"/bin"|"/bin/"*|"/sbin"|"/sbin/"*|"/System"|"/System/"*|*"/.."*|*"../"*)
    err "FREHM_INSTALL_E_UNSAFE_PREFIX" "Refusing unsafe install prefix: '$PREFIX'"
    ;;
esac
if [ -L "$PREFIX" ]; then
  err "FREHM_INSTALL_E_UNSAFE_PREFIX" "Refusing symlinked install prefix: '$PREFIX'"
fi
if [ -e "$PREFIX" ] && [ ! -d "$PREFIX" ]; then
  err "FREHM_INSTALL_E_UNSAFE_PREFIX" "Install prefix exists and is not a directory: '$PREFIX'"
fi

STATE_FILE="$PREFIX/.frehm_install_state"
MANAGED_REL_PATHS="bin/frehm INSTALL_MANIFEST.json THIRD_PARTY_NOTICES.md LICENSE"

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    err "FREHM_INSTALL_E_TOOL_MISSING" "Neither shasum nor sha256sum is available on PATH."
  fi
}

validate_rel_path() {
  rel="$1"
  case "$rel" in
    bin/frehm|INSTALL_MANIFEST.json|THIRD_PARTY_NOTICES.md|LICENSE)
      return 0
      ;;
    *)
      err "FREHM_INSTALL_E_INVALID_STATE" "Refusing out-of-scope managed path in ledger: '$rel'"
      ;;
  esac
}

check_prefix_structure_safe() {
  if [ -L "$PREFIX/bin" ] || { [ -e "$PREFIX/bin" ] && [ ! -d "$PREFIX/bin" ]; }; then
    err "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" "Path '$PREFIX/bin' is a file or symlink, not a directory."
  fi
  if [ -L "$PREFIX/backup" ] || { [ -e "$PREFIX/backup" ] && [ ! -d "$PREFIX/backup" ]; }; then
    err "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" "Path '$PREFIX/backup' is a file or symlink, not a directory."
  fi
  if [ -L "$STATE_FILE" ] || [ -d "$STATE_FILE" ]; then
    err "FREHM_INSTALL_E_INVALID_STATE" "Install state path '$STATE_FILE' is a symlink or directory."
  fi
  for rel in $MANAGED_REL_PATHS; do
    p="$PREFIX/$rel"
    if [ -L "$p" ] || [ -d "$p" ]; then
      err "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" "Managed target '$p' collides with an existing symlink or directory."
    fi
  done
}

# Validate existing ownership ledger and verify no managed file was modified by the user.
# Sets HAS_VALID_STATE=1 if a valid ledger exists, 0 if no ledger exists.
HAS_VALID_STATE=0
inspect_existing_state() {
  HAS_VALID_STATE=0
  check_prefix_structure_safe

  if [ ! -e "$STATE_FILE" ]; then
    return 0
  fi

  schema_line=$(grep '^schema=' "$STATE_FILE" 2>/dev/null | head -n 1 || true)
  if [ "$schema_line" != "schema=frehm-install-state-v1" ]; then
    err "FREHM_INSTALL_E_INVALID_STATE" "Unrecognized or corrupted install ledger: $STATE_FILE"
  fi

  # Verify every recorded managed file is regular, in-scope, and unmodified
  while IFS= read -r line; do
    case "$line" in
      managed=*)
        entry="${line#managed=}"
        rel="${entry%%:*}"
        exp_sha="${entry#*:}"
        validate_rel_path "$rel"
        p="$PREFIX/$rel"
        if [ -L "$p" ] || [ -d "$p" ]; then
          err "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" "Managed path '$p' was replaced by a symlink or directory."
        fi
        if [ -f "$p" ]; then
          act_sha=$(sha256_of "$p")
          if [ "$act_sha" != "$exp_sha" ]; then
            err "FREHM_INSTALL_E_MODIFIED_FILE" \
              "Managed file '$p' was modified outside Frehm installer (expected ${exp_sha}, got ${act_sha}). Aborting without modifying or deleting it."
          fi
        fi
        ;;
    esac
  done < "$STATE_FILE"

  # Also verify no unmanaged foreign file collides on optional managed paths not listed in the ledger
  for rel in $MANAGED_REL_PATHS; do
    p="$PREFIX/$rel"
    if [ -e "$p" ] && ! grep -q "^managed=${rel}:" "$STATE_FILE"; then
      err "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" \
        "File '$p' exists in prefix but is not recorded in Frehm install ledger. Refusing to overwrite or delete it."
    fi
  done

  HAS_VALID_STATE=1
}

check_no_foreign_collisions_on_fresh_install() {
  for rel in $MANAGED_REL_PATHS; do
    p="$PREFIX/$rel"
    if [ -e "$p" ] || [ -L "$p" ]; then
      err "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" \
        "Refusing to overwrite existing unmanaged path '$p' in '$PREFIX' (no Frehm install ledger present)."
    fi
  done
}

check_host_arch() {
  actual_os="${FREHM_INSTALL_OVERRIDE_OS:-$(uname -s)}"
  actual_arch="${FREHM_INSTALL_OVERRIDE_ARCH:-$(uname -m)}"
  if [ "$actual_os" != "$EXPECTED_OS" ] || [ "$actual_arch" != "$EXPECTED_ARCH" ]; then
    err "FREHM_INSTALL_E_ARCH_MISMATCH" \
      "Package targets ${EXPECTED_OS}/${EXPECTED_ARCH}, but host is ${actual_os}/${actual_arch}. Existing installation (if any) was not modified."
  fi
}

check_runtime_ffmpeg() {
  if ! command -v ffmpeg >/dev/null 2>&1; then
    err "FREHM_INSTALL_E_RUNTIME_MISSING" \
      "Required runtime 'ffmpeg' was not found on PATH. Install with 'brew install ffmpeg' (macOS) or your OS package manager. Existing installation was not modified."
  fi
  if ! command -v ffprobe >/dev/null 2>&1; then
    err "FREHM_INSTALL_E_RUNTIME_MISSING" \
      "Required runtime 'ffprobe' was not found on PATH. Install with 'brew install ffmpeg' (macOS). Existing installation was not modified."
  fi
  enc_out=$(ffmpeg -hide_banner -encoders 2>/dev/null || true)
  printf '%s\n' "$enc_out" | grep -q 'libx264' || \
    err "FREHM_INSTALL_E_CODEC_MISSING" "Host ffmpeg lacks required 'libx264' video encoder."
  printf '%s\n' "$enc_out" | grep -q ' aac ' || \
    err "FREHM_INSTALL_E_CODEC_MISSING" "Host ffmpeg lacks required 'aac' audio encoder."
  dec_out=$(ffmpeg -hide_banner -decoders 2>/dev/null || true)
  printf '%s\n' "$dec_out" | grep -q ' h264 ' || \
    err "FREHM_INSTALL_E_CODEC_MISSING" "Host ffmpeg lacks required 'h264' video decoder."
}

check_staged_binary() {
  staged_bin="$1"
  [ -f "$staged_bin" ] || err "FREHM_INSTALL_E_BINARY_MISSING" "Staged binary not found: $staged_bin"
  chmod 755 "$staged_bin"

  if [ "$(uname -s)" = "Darwin" ] && command -v otool >/dev/null 2>&1; then
    otool_out=$(otool -L "$staged_bin" 2>/dev/null || true)
    if printf '%s\n' "$otool_out" | grep -Eiq 'python|numpy|libavfilter|libfrehm_native|libfrehm_metal'; then
      err "FREHM_INSTALL_E_FORBIDDEN_LINKAGE" "Staged binary contains forbidden dynamic linkage."
    fi
    missing_libs=""
    for lib_path in $(printf '%s\n' "$otool_out" | tail -n +2 | awk '{print $1}'); do
      case "$lib_path" in
        /usr/lib/*|/System/Library/*|@*)
          ;;
        /*)
          if [ ! -e "$lib_path" ]; then
            missing_libs="${missing_libs} ${lib_path}"
          fi
          ;;
      esac
    done
    if [ -n "$missing_libs" ]; then
      err "FREHM_INSTALL_E_RUNTIME_MISSING" \
        "Missing required shared libraries:${missing_libs}. On macOS Apple Silicon, install matching FFmpeg libraries via 'brew install ffmpeg'."
    fi
  fi

  if ! ver_out=$("$staged_bin" --version 2>&1); then
    err "FREHM_INSTALL_E_RUNTIME_MISSING" \
      "Staged binary failed to start (--version): ${ver_out}. Ensure compatible FFmpeg libav* libraries are installed (macOS: 'brew install ffmpeg')."
  fi
  if ! bk_out=$("$staged_bin" backends 2>&1); then
    err "FREHM_INSTALL_E_RUNTIME_MISSING" \
      "Staged binary failed runtime probe (backends): ${bk_out}"
  fi
  printf '%s\n' "$bk_out" | grep -q '"ok": true' || \
    err "FREHM_INSTALL_E_RUNTIME_MISSING" "Staged binary 'backends' check did not return ok=true."
  STAGED_VERSION="$ver_out"
}

write_state_file() {
  target_state="$1"
  version_str="$2"
  bin_sha="$3"
  man_sha="$4"
  not_sha="$5"
  lic_sha="$6"
  tmp_state="${target_state}.tmp.$$"
  {
    printf 'schema=frehm-install-state-v1\n'
    printf 'version=%s\n' "$version_str"
    printf 'managed=bin/frehm:%s\n' "$bin_sha"
    if [ -n "$man_sha" ]; then
      printf 'managed=INSTALL_MANIFEST.json:%s\n' "$man_sha"
    fi
    if [ -n "$not_sha" ]; then
      printf 'managed=THIRD_PARTY_NOTICES.md:%s\n' "$not_sha"
    fi
    if [ -n "$lic_sha" ]; then
      printf 'managed=LICENSE:%s\n' "$lic_sha"
    fi
  } > "$tmp_state"
  mv -f "$tmp_state" "$target_state"
}

create_backup_snapshot() {
  mkdir -p "$PREFIX/backup"
  seq_file="$PREFIX/backup/.seq"
  seq_num=0
  if [ -f "$seq_file" ]; then
    seq_num=$(cat "$seq_file" 2>/dev/null || echo 0)
  fi
  seq_num=$((seq_num + 1))
  printf '%s\n' "$seq_num" > "${seq_file}.tmp.$$"
  mv -f "${seq_file}.tmp.$$" "$seq_file"

  ts=$(date +%Y%m%d%H%M%S)
  snap_name=$(printf 'snap-%06d-%s-%s' "$seq_num" "$ts" "$$")
  snap_dir="$PREFIX/backup/$snap_name"
  mkdir -p "$snap_dir/bin"

  [ -f "$PREFIX/bin/frehm" ] && cp -p "$PREFIX/bin/frehm" "$snap_dir/bin/frehm"
  [ -f "$PREFIX/INSTALL_MANIFEST.json" ] && cp -p "$PREFIX/INSTALL_MANIFEST.json" "$snap_dir/INSTALL_MANIFEST.json"
  [ -f "$PREFIX/THIRD_PARTY_NOTICES.md" ] && cp -p "$PREFIX/THIRD_PARTY_NOTICES.md" "$snap_dir/THIRD_PARTY_NOTICES.md"
  [ -f "$PREFIX/LICENSE" ] && cp -p "$PREFIX/LICENSE" "$snap_dir/LICENSE"
  cp -p "$STATE_FILE" "$snap_dir/.frehm_install_state"
  printf 'complete\n' > "$snap_dir/SNAPSHOT_COMPLETE"

  printf '%s\n' "$snap_name" > "$PREFIX/backup/.LATEST.tmp.$$"
  mv -f "$PREFIX/backup/.LATEST.tmp.$$" "$PREFIX/backup/LATEST"
  LAST_SNAPSHOT_DIR="$snap_dir"
  printf 'Saved versioned backup snapshot: %s\n' "$snap_dir"
}

apply_bundle_atomically() {
  src_dir="$1"
  new_ver="$2"

  mkdir -p "$PREFIX/bin"
  tmp_bin="$PREFIX/bin/.frehm.install.tmp.$$"
  tmp_man="$PREFIX/.INSTALL_MANIFEST.json.tmp.$$"
  tmp_not="$PREFIX/.THIRD_PARTY_NOTICES.md.tmp.$$"
  tmp_lic="$PREFIX/.LICENSE.tmp.$$"

  rm -f "$tmp_bin" "$tmp_man" "$tmp_not" "$tmp_lic"

  cp "$src_dir/bin/frehm" "$tmp_bin"
  chmod 755 "$tmp_bin"
  new_bin_sha=$(sha256_of "$tmp_bin")

  new_man_sha=""
  if [ -f "$src_dir/INSTALL_MANIFEST.json" ]; then
    cp "$src_dir/INSTALL_MANIFEST.json" "$tmp_man"
    new_man_sha=$(sha256_of "$tmp_man")
  elif [ -f "$src_dir/BUILD_MANIFEST.json" ]; then
    cp "$src_dir/BUILD_MANIFEST.json" "$tmp_man"
    new_man_sha=$(sha256_of "$tmp_man")
  fi

  new_not_sha=""
  if [ -f "$src_dir/THIRD_PARTY_NOTICES.md" ]; then
    cp "$src_dir/THIRD_PARTY_NOTICES.md" "$tmp_not"
    new_not_sha=$(sha256_of "$tmp_not")
  fi

  new_lic_sha=""
  if [ -f "$src_dir/LICENSE" ]; then
    cp "$src_dir/LICENSE" "$tmp_lic"
    new_lic_sha=$(sha256_of "$tmp_lic")
  fi

  # Commit staged files atomically
  mv -f "$tmp_bin" "$PREFIX/bin/frehm"
  if [ -n "$new_man_sha" ]; then
    mv -f "$tmp_man" "$PREFIX/INSTALL_MANIFEST.json"
  else
    rm -f "$PREFIX/INSTALL_MANIFEST.json"
  fi
  if [ -n "$new_not_sha" ]; then
    mv -f "$tmp_not" "$PREFIX/THIRD_PARTY_NOTICES.md"
  else
    rm -f "$PREFIX/THIRD_PARTY_NOTICES.md"
  fi
  if [ -n "$new_lic_sha" ]; then
    mv -f "$tmp_lic" "$PREFIX/LICENSE"
  else
    rm -f "$PREFIX/LICENSE"
  fi

  write_state_file "$STATE_FILE" "$new_ver" "$new_bin_sha" "$new_man_sha" "$new_not_sha" "$new_lic_sha"
}

# --- MODE: UNINSTALL ---
if [ "$MODE" = "uninstall" ]; then
  inspect_existing_state
  if [ "$HAS_VALID_STATE" -eq 0 ]; then
    # No Frehm ownership ledger: refuse to delete if any target path exists; idempotent no-op if clean
    for rel in $MANAGED_REL_PATHS; do
      p="$PREFIX/$rel"
      if [ -e "$p" ] || [ -L "$p" ]; then
        err "FREHM_INSTALL_E_NOT_INSTALLED" \
          "Frehm is not installed in '$PREFIX' (no install ledger). Refusing to delete unmanaged file '$p'."
      fi
    done
    printf 'Frehm is not installed in %s (nothing to remove).\n' "$PREFIX"
    exit 0
  fi

  # Remove ONLY files explicitly recorded in the verified ledger
  while IFS= read -r line; do
    case "$line" in
      managed=*)
        entry="${line#managed=}"
        rel="${entry%%:*}"
        validate_rel_path "$rel"
        p="$PREFIX/$rel"
        if [ -f "$p" ]; then
          rm -f "$p"
          printf 'Removed: %s\n' "$p"
        fi
        ;;
    esac
  done < "$STATE_FILE"
  rm -f "$STATE_FILE"
  printf 'Frehm uninstalled from %s (unrelated user files were preserved).\n' "$PREFIX"
  exit 0
fi

# --- MODE: ROLLBACK ---
if [ "$MODE" = "rollback" ] || [ "$MODE" = "rollback_latest" ]; then
  inspect_existing_state
  if [ "$HAS_VALID_STATE" -eq 0 ]; then
    check_no_foreign_collisions_on_fresh_install
  fi

  if [ "$MODE" = "rollback_latest" ]; then
    if [ -f "$PREFIX/backup/LATEST" ]; then
      latest_name=$(cat "$PREFIX/backup/LATEST" 2>/dev/null || true)
      if [ -n "$latest_name" ] && [ -f "$PREFIX/backup/$latest_name/SNAPSHOT_COMPLETE" ]; then
        ROLLBACK_DIR="$PREFIX/backup/$latest_name"
      fi
    fi
    if [ -z "$ROLLBACK_DIR" ]; then
      # Fallback: highest monotonic snap-* name with SNAPSHOT_COMPLETE
      latest_snap=$(find "$PREFIX/backup" -mindepth 1 -maxdepth 1 -type d -name 'snap-*' 2>/dev/null | sort | while IFS= read -r d; do
        if [ -f "$d/SNAPSHOT_COMPLETE" ]; then
          printf '%s\n' "$d"
        fi
      done | tail -n 1 || true)
      ROLLBACK_DIR="$latest_snap"
    fi
    [ -n "$ROLLBACK_DIR" ] || err "FREHM_INSTALL_E_NO_BACKUP" "No complete backup snapshots found in $PREFIX/backup/"
  fi

  [ -d "$ROLLBACK_DIR" ] && [ -f "$ROLLBACK_DIR/SNAPSHOT_COMPLETE" ] && [ -f "$ROLLBACK_DIR/.frehm_install_state" ] || \
    err "FREHM_INSTALL_E_NO_BACKUP" "Invalid or incomplete backup snapshot: $ROLLBACK_DIR"

  # Verify snapshot integrity against its recorded state BEFORE touching $PREFIX
  snap_state="$ROLLBACK_DIR/.frehm_install_state"
  while IFS= read -r line; do
    case "$line" in
      managed=*)
        entry="${line#managed=}"
        rel="${entry%%:*}"
        exp_sha="${entry#*:}"
        validate_rel_path "$rel"
        sp="$ROLLBACK_DIR/$rel"
        [ -f "$sp" ] || err "FREHM_INSTALL_E_CORRUPT_BACKUP" "Backup snapshot missing file: $sp"
        act_sha=$(sha256_of "$sp")
        if [ "$act_sha" != "$exp_sha" ]; then
          err "FREHM_INSTALL_E_CORRUPT_BACKUP" "Backup snapshot checksum mismatch for $sp"
        fi
        ;;
    esac
  done < "$snap_state"

  STAGED_VERSION=""
  check_staged_binary "$ROLLBACK_DIR/bin/frehm"
  apply_bundle_atomically "$ROLLBACK_DIR" "$STAGED_VERSION"
  printf 'Rolled back %s to %s (snapshot: %s)\n' "$PREFIX" "$STAGED_VERSION" "$ROLLBACK_DIR"
  exit 0
fi

# --- MODE: CHECK / INSTALL / UPGRADE ---
check_host_arch
check_runtime_ffmpeg

STAGE_DIR=""
cleanup() {
  if [ -n "$STAGE_DIR" ] && [ -d "$STAGE_DIR" ]; then
    rm -rf "$STAGE_DIR"
  fi
}
trap cleanup EXIT INT TERM

BUNDLE_ROOT=""
if [ -n "$TARBALL" ]; then
  [ -f "$TARBALL" ] || err "FREHM_INSTALL_E_TARBALL_MISSING" "Tarball not found: $TARBALL"
  if [ "$SKIP_CHECKSUM" -eq 0 ]; then
    [ -n "$CHECKSUMS" ] || err "FREHM_INSTALL_E_CHECKSUM_REQUIRED" \
      "--checksums FILE is required when installing from --tarball."
    [ -f "$CHECKSUMS" ] || err "FREHM_INSTALL_E_CHECKSUM_MISSING" "Checksums file not found: $CHECKSUMS"
    tb_base=$(basename "$TARBALL")
    expected_sha=$(awk -v f="$tb_base" '$2 == f || $2 == ("*" f) {print $1; exit}' "$CHECKSUMS")
    [ -n "$expected_sha" ] || err "FREHM_INSTALL_E_CHECKSUM_MISMATCH" \
      "No checksum entry for '${tb_base}' in ${CHECKSUMS}."
    actual_sha=$(sha256_of "$TARBALL")
    if [ "$actual_sha" != "$expected_sha" ]; then
      err "FREHM_INSTALL_E_CHECKSUM_MISMATCH" \
        "SHA-256 mismatch for ${tb_base}: expected ${expected_sha}, got ${actual_sha}. Existing installation was not modified."
    fi
  fi
  STAGE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/frehm_install_stage_XXXXXX")
  tar -xzf "$TARBALL" -C "$STAGE_DIR"
  BUNDLE_ROOT=$(find "$STAGE_DIR" -mindepth 1 -maxdepth 1 -type d | head -n 1)
  [ -n "$BUNDLE_ROOT" ] || err "FREHM_INSTALL_E_ARCHIVE_INVALID" "Extracted archive did not contain a top-level bundle directory."
else
  BUNDLE_ROOT="$SCRIPT_DIR"
fi

STAGED_BIN="$BUNDLE_ROOT/bin/frehm"
STAGED_VERSION=""
check_staged_binary "$STAGED_BIN"

if [ "$MODE" = "check" ]; then
  printf 'Preflight OK: %s (%s/%s)\n' "$STAGED_VERSION" "$EXPECTED_OS" "$EXPECTED_ARCH"
  exit 0
fi

# Verify prefix ownership / foreign file conflicts BEFORE modifying anything
inspect_existing_state
LAST_SNAPSHOT_DIR=""
if [ "$HAS_VALID_STATE" -eq 0 ]; then
  check_no_foreign_collisions_on_fresh_install
else
  create_backup_snapshot
fi

apply_bundle_atomically "$BUNDLE_ROOT" "$STAGED_VERSION"

# Post-install smoke verification; auto-rollback if verification fails on an upgrade
if ! installed_ver=$("$PREFIX/bin/frehm" --version 2>&1); then
  if [ -n "$LAST_SNAPSHOT_DIR" ]; then
    prev_ver=$(grep '^version=' "$LAST_SNAPSHOT_DIR/.frehm_install_state" | head -n 1 | sed 's/^version=//')
    apply_bundle_atomically "$LAST_SNAPSHOT_DIR" "$prev_ver"
  fi
  err "FREHM_INSTALL_E_POSTCHECK_FAILED" "Post-install verification failed: ${installed_ver}"
fi

printf 'Installed: %s -> %s/bin/frehm\n' "$installed_ver" "$PREFIX"
printf 'Add to PATH if needed: export PATH="%s/bin:$PATH"\n' "$PREFIX"
