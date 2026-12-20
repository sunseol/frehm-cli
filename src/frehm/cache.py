"""Persistent content-addressed chunk cache with ownership marker, path safety, byte hashing, and corruption recovery."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from frehm.core.text import DEFAULT_FONT_PATH
from frehm.errors import FrehmError
from frehm.model import Project

CACHE_SCHEMA_VERSION = "frehm-chunk-cache-v1"
CACHE_MARKER_NAME = ".frehm_cache_marker.json"

# Strict ownership patterns: ONLY files matching these exact Frehm-generated patterns may ever be removed.
_OWNED_FILE_PATTERNS = (
    re.compile(r"^chunk_\d{4}_[0-9a-f]{16}\.(mp4|mkv)$"),
    re.compile(r"^chunk_\d{4}_[0-9a-f]{16}\.meta\.json$"),
    re.compile(r"^(chunk|meta)_\d{4}\.tmp\.\d+\.[0-9a-f]{8}\.(mp4|mkv|json)$"),
)
_TEMP_FILE_PATTERN = re.compile(r"^(chunk|meta)_\d{4}\.tmp\.(\d+)\.[0-9a-f]{8}\.(mp4|mkv|json)$")


def pid_is_alive(pid: int) -> bool:
    """Return True if a process with the given POSIX PID currently exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


_SHA_CACHE: dict[tuple[str, int, int], str] = {}


def sha256_file_streaming(path: Path) -> str:
    """Compute SHA-256 of a file using bounded 1 MiB streaming reads (memoized by path+size+mtime_ns)."""
    rp = path.resolve()
    try:
        st = rp.stat()
        ck = (str(rp), int(st.st_size), int(st.st_mtime_ns))
        cached = _SHA_CACHE.get(ck)
        if cached is not None:
            return cached
    except OSError:
        ck = None
    h = hashlib.sha256()
    with rp.open("rb") as fh:
        while True:
            buf = fh.read(1024 * 1024)
            if not buf:
                break
            h.update(buf)
    digest = h.hexdigest()
    if ck is not None:
        if len(_SHA_CACHE) >= 256:
            _SHA_CACHE.clear()
        _SHA_CACHE[ck] = digest
    return digest


def _is_owned_cache_filename(name: str) -> bool:
    return any(p.match(name) is not None for p in _OWNED_FILE_PATTERNS)


def _validate_safe_cache_dir_path(raw_dir: str | Path) -> Path:
    """Reject symlinks, root/system/home directories, or files masquerading as cache dirs."""
    p = Path(raw_dir)
    if p.is_symlink():
        raise FrehmError(
            "FREHM_E_CACHE_UNSAFE_DIR",
            f"Refusing to operate on symlinked cache directory: {p}",
            path=str(p),
        )
    if p.exists() and not p.is_dir():
        raise FrehmError(
            "FREHM_E_CACHE_UNSAFE_DIR",
            f"Cache path exists and is not a directory: {p}",
            path=str(p),
        )
    resolved = p.resolve()
    forbidden: set[Path] = {
        Path("/"),
        Path("/tmp").resolve(),
        Path("/var").resolve(),
        Path("/etc").resolve(),
        Path("/usr").resolve(),
        Path("/bin").resolve(),
        Path("/System").resolve() if Path("/System").exists() else Path("/"),
        Path.home().resolve(),
    }
    if resolved in forbidden or len(resolved.parts) <= 2:
        raise FrehmError(
            "FREHM_E_CACHE_UNSAFE_DIR",
            f"Refusing to use dangerous or top-level system directory as cache: {resolved}",
            path=str(resolved),
        )
    # Also forbid any ancestor symlink? No, /var -> /private/var on macOS is normal; only reject target symlink itself.
    return resolved


def _has_valid_marker(cache_dir: Path) -> bool:
    marker = cache_dir / CACHE_MARKER_NAME
    if marker.is_symlink() or not marker.is_file():
        return False
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
        return data.get("owner") == "frehm" and data.get("schema") == CACHE_SCHEMA_VERSION
    except Exception:
        return False


def _write_marker(cache_dir: Path) -> None:
    marker = cache_dir / CACHE_MARKER_NAME
    if marker.is_symlink():
        raise FrehmError("FREHM_E_CACHE_UNSAFE_DIR", f"Refusing symlinked marker: {marker}", path=str(marker))
    payload = json.dumps({"owner": "frehm", "schema": CACHE_SCHEMA_VERSION}, indent=2) + "\n"
    tmp = cache_dir / f".marker.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, marker)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


class ChunkCache:
    """Disk-backed content-addressed video chunk cache with strict ownership guards and corruption recovery."""

    def __init__(self, cache_dir: str | Path, *, create: bool = True) -> None:
        self.cache_dir = _validate_safe_cache_dir_path(cache_dir)
        if not self.cache_dir.exists():
            if not create:
                raise FrehmError(
                    "FREHM_E_CACHE_UNSAFE_DIR",
                    f"Cache directory does not exist: {self.cache_dir}",
                    path=str(self.cache_dir),
                )
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            _write_marker(self.cache_dir)
        else:
            if not _has_valid_marker(self.cache_dir):
                # Allow initializing marker ONLY if the existing directory is completely empty and create=True
                entries = list(self.cache_dir.iterdir())
                if create and len(entries) == 0:
                    _write_marker(self.cache_dir)
                else:
                    raise FrehmError(
                        "FREHM_E_CACHE_UNSAFE_DIR",
                        f"Directory is not a Frehm-owned cache (missing {CACHE_MARKER_NAME}): {self.cache_dir}",
                        path=str(self.cache_dir),
                    )
        self.corrupt_quarantined: int = 0
        self.stale_temps_cleaned: int = self.cleanup_temp_files()

    def _safe_unlink_owned(self, p: Path) -> bool:
        if p.is_symlink() or not p.is_file():
            return False
        if not _is_owned_cache_filename(p.name):
            return False
        try:
            p.unlink()
            return True
        except OSError:
            return False

    def cleanup_temp_files(self, *, include_self: bool = False) -> int:
        """Remove orphaned staging temp files left by dead processes (never touch live sibling PIDs)."""
        if not _has_valid_marker(self.cache_dir):
            return 0
        my_pid = os.getpid()
        removed = 0
        for p in self.cache_dir.iterdir():
            if p.is_symlink() or not p.is_file():
                continue
            m = _TEMP_FILE_PATTERN.match(p.name)
            if not m:
                continue
            owner_pid = int(m.group(2))
            if owner_pid == my_pid and not include_self:
                continue
            if owner_pid != my_pid and pid_is_alive(owner_pid):
                continue
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def compute_chunk_key(
        self,
        *,
        project: Project,
        chunk_index: int,
        start_frame: int,
        end_frame: int,
        encode_params: dict[str, Any],
        file_digest_cache: dict[str, str],
    ) -> str:
        """Hash chunk range, canvas, encode params, active visual clips, and actual file bytes of all deps."""
        active_specs: list[dict[str, Any]] = []
        dep_digests: dict[str, str] = {}

        def _digest_path(p: Path) -> str:
            key = str(p.resolve())
            if key not in file_digest_cache:
                file_digest_cache[key] = sha256_file_streaming(p) if p.is_file() else "MISSING"
            return file_digest_cache[key]

        for ti, track in enumerate(project.tracks):
            tkind = track.get("kind")
            if tkind == "audio" or track.get("muted", False):
                continue
            for ci, clip in enumerate(track.get("clips", [])):
                c_start = int(clip["timeline_start"])
                c_end = c_start + int(clip["duration"])
                if c_end <= start_frame or c_start >= end_frame:
                    continue
                active_specs.append({
                    "track_index": ti,
                    "track_id": track["id"],
                    "track_kind": tkind,
                    "track_z": int(track.get("z_index", 0)),
                    "clip_index": ci,
                    "clip": clip,
                })
                if "asset_id" in clip and clip["asset_id"] in project.assets:
                    raw_path = str(project.assets[clip["asset_id"]]["path"])
                    rp = project.resolve_asset_path(raw_path)
                    if isinstance(rp, Path):
                        dep_digests[f"asset:{clip['asset_id']}"] = _digest_path(rp)
                    else:
                        dep_digests[f"asset:{clip['asset_id']}"] = raw_path
                if tkind == "subtitle":
                    fp_raw = clip.get("font_path")
                    if fp_raw:
                        rp = project.resolve_asset_path(str(fp_raw))
                        fp = rp if isinstance(rp, Path) else DEFAULT_FONT_PATH
                    else:
                        fp = DEFAULT_FONT_PATH
                    dep_digests[f"font:{fp.name}"] = _digest_path(fp)

        payload = {
            "cache_schema": CACHE_SCHEMA_VERSION,
            "chunk_index": int(chunk_index),
            "start_frame": int(start_frame),
            "end_frame": int(end_frame),
            "canvas": {
                "width": int(project.canvas["width"]),
                "height": int(project.canvas["height"]),
                "fps_num": int(project.canvas["fps_num"]),
                "fps_den": int(project.canvas["fps_den"]),
                "bg_rgb": list(project.canvas.get("bg_rgb", [0, 0, 0])),
            },
            "encode": encode_params,
            "active_clips": active_specs,
            "dep_digests": dep_digests,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def chunk_paths(self, chunk_index: int, key: str, ext: str = "mp4") -> tuple[Path, Path]:
        stem = f"chunk_{chunk_index:04d}_{key[:16]}"
        return self.cache_dir / f"{stem}.{ext}", self.cache_dir / f"{stem}.meta.json"

    def lookup(self, chunk_index: int, key: str, expected_frames: int, ext: str = "mp4") -> Path | None:
        """Return verified cached chunk path, or quarantine corrupt owned files and return None."""
        cpath, mpath = self.chunk_paths(chunk_index, key, ext=ext)
        if cpath.is_symlink() or mpath.is_symlink():
            return None
        if not cpath.is_file() or not mpath.is_file():
            return None
        try:
            meta = json.loads(mpath.read_text(encoding="utf-8"))
            if meta.get("schema") != CACHE_SCHEMA_VERSION:
                raise ValueError("schema mismatch")
            if meta.get("key") != key:
                raise ValueError("key mismatch")
            if int(meta.get("frame_count", -1)) != int(expected_frames):
                raise ValueError("frame_count mismatch")
            actual_size = cpath.stat().st_size
            if actual_size <= 0 or actual_size != int(meta.get("size_bytes", -1)):
                raise ValueError("size mismatch")
            actual_sha = sha256_file_streaming(cpath)
            if actual_sha != str(meta.get("sha256", "")):
                raise ValueError("sha256 mismatch")
            return cpath
        except Exception:
            self._safe_unlink_owned(cpath)
            self._safe_unlink_owned(mpath)
            self.corrupt_quarantined += 1
            return None

    def staging_path(self, chunk_index: int, ext: str = "mp4") -> Path:
        return self.cache_dir / f"chunk_{chunk_index:04d}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.{ext}"

    def commit(self, chunk_index: int, key: str, staged_file: Path, frame_count: int, ext: str = "mp4") -> Path:
        cpath, mpath = self.chunk_paths(chunk_index, key, ext=ext)
        if cpath.is_symlink() or mpath.is_symlink():
            raise FrehmError("FREHM_E_CACHE_UNSAFE_DIR", f"Refusing to commit over symlink in cache: {cpath}", path=str(cpath))
        size_bytes = staged_file.stat().st_size
        sha = sha256_file_streaming(staged_file)
        meta = {
            "schema": CACHE_SCHEMA_VERSION,
            "chunk_index": int(chunk_index),
            "key": key,
            "frame_count": int(frame_count),
            "size_bytes": int(size_bytes),
            "sha256": sha,
        }
        tmp_meta = self.cache_dir / f"meta_{chunk_index:04d}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.json"
        try:
            os.replace(staged_file, cpath)
            tmp_meta.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_meta, mpath)
        finally:
            for p in (staged_file, tmp_meta):
                if p.exists() and not p.is_symlink():
                    try:
                        p.unlink()
                    except OSError:
                        pass
        return cpath

    def status(self) -> dict[str, Any]:
        if not _has_valid_marker(self.cache_dir):
            raise FrehmError("FREHM_E_CACHE_UNSAFE_DIR", f"Missing valid Frehm cache marker: {self.cache_dir}")
        valid = 0
        corrupt = 0
        total_bytes = 0
        for mp in sorted(self.cache_dir.iterdir()):
            if mp.is_symlink() or not mp.is_file() or not mp.name.endswith(".meta.json"):
                continue
            if not _is_owned_cache_filename(mp.name):
                continue
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
                stem = mp.name[: -len(".meta.json")]
                cp_mkv = mp.parent / f"{stem}.mkv"
                cp = cp_mkv if (cp_mkv.is_file() and not cp_mkv.is_symlink()) else (mp.parent / f"{stem}.mp4")
                if (
                    cp.is_file()
                    and not cp.is_symlink()
                    and cp.stat().st_size == int(meta.get("size_bytes", -1))
                    and sha256_file_streaming(cp) == meta.get("sha256")
                ):
                    valid += 1
                    total_bytes += cp.stat().st_size
                else:
                    corrupt += 1
            except Exception:
                corrupt += 1
        return {
            "cache_dir": str(self.cache_dir),
            "valid_chunks": valid,
            "corrupt_chunks": corrupt,
            "total_bytes": total_bytes,
        }

    def clear(self) -> dict[str, Any]:
        """Remove strictly verified Frehm-owned chunk/meta/temp files; never touch arbitrary user files or symlinks."""
        if not _has_valid_marker(self.cache_dir):
            raise FrehmError(
                "FREHM_E_CACHE_UNSAFE_DIR",
                f"Refusing to clear directory without valid Frehm cache marker: {self.cache_dir}",
                path=str(self.cache_dir),
            )
        removed = 0
        skipped = 0
        for p in sorted(self.cache_dir.iterdir()):
            if p.name == CACHE_MARKER_NAME:
                continue
            if self._safe_unlink_owned(p):
                removed += 1
            else:
                skipped += 1
        return {"cache_dir": str(self.cache_dir), "removed_files": removed, "skipped_non_owned": skipped}
