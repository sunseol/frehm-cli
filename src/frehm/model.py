"""Versioned Frehm project/timeline data model, full rational-time normalization, and schema+semantic validator."""

from __future__ import annotations

import copy
import json
import math
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any

from frehm.errors import FrehmError
from frehm.timebase import parse_rational, round_half_away_from_zero

SCHEMA_PATH = Path(__file__).resolve().parent / "schema" / "project_v1.schema.json"

# Enforced runtime hard caps (distinct from recommended operational limits in docs/frehm_operations_and_licensing.md).
ENFORCED_RESOURCE_LIMITS: dict[str, int] = {
    "min_canvas_dim": 16,
    "max_canvas_width": 8192,
    "max_canvas_height": 8192,
    "max_canvas_pixels": 7680 * 4320,  # 8K UHD (33,177,600 px)
    "max_fps": 240,
    "min_sample_rate": 8000,
    "max_sample_rate": 192000,
    "max_audio_channels": 2,
    "max_tracks": 128,
    "max_clips": 5000,
    "max_assets": 5000,
    "max_timeline_seconds": 21600,  # 6 hours (648,000 frames @ 30fps)
}
VALID_ANCHORS = frozenset({"top_left", "top_right", "bottom_left", "bottom_right", "center"})
VALID_RESIZE_MODES = frozenset({"exact", "stretch", "cover", "contain"})
VALID_ROTATIONS = frozenset({0, 90, 180, 270})
VALID_ALIGNS = frozenset({"left", "center", "right"})
VALID_TRANSITIONS = frozenset({"none", "crossfade"})


@lru_cache(maxsize=2)
def load_project_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def time_value_to_frames(value: Any, fps: Fraction, *, field_name: str = "time", allow_none: bool = False) -> int | None:
    """Convert an integer frame count OR rational/float seconds into an exact integer frame count.

    Convention:
    - int -> already a frame count (exact integer frames)
    - [num, den] or 'num/den' or float -> rational seconds converted to frames via round_half_away_from_zero(sec * fps)
    """
    if value is None:
        if allow_none:
            return None
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} is required")
    if isinstance(value, bool):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} cannot be boolean")
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} must be finite")
        return round_half_away_from_zero(Fraction(value).limit_denominator(1_000_000) * fps)
    sec = parse_rational(value, field_name=field_name)
    return round_half_away_from_zero(sec * fps)


def normalize_source_bound(value: Any, *, field_name: str = "source_in") -> int | list[int] | None:
    """Normalize source_in / source_out cleanly without conflating source frames with timeline FPS.

    - None -> None
    - int -> exact integer source frame index (for video) or project-rate frame index (for pure audio)
    - [num, den] / 'num/den' / float -> canonical rational seconds [num, den]
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} cannot be boolean")
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} must be finite")
    frac = parse_rational(value, field_name=field_name)
    return [int(frac.numerator), int(frac.denominator)]


def parse_speed_fraction(value: Any, *, field_name: str = "speed") -> Fraction:
    """Parse clip speed (int, float, [num, den], 'num/den') into an exact positive Fraction."""
    if isinstance(value, bool):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} cannot be boolean")
    if isinstance(value, float) and not math.isfinite(value):
        raise FrehmError("FREHM_E_INVALID_RANGE", f"{field_name} must be finite")
    frac = parse_rational(value, field_name=field_name)
    if frac <= 0 or frac > Fraction(64, 1):
        raise FrehmError("FREHM_E_INVALID_RANGE", f"{field_name} must be in (0, 64], got {value!r}")
    return frac


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def normalize_project_data(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize rational time fields across a project dict in place (idempotent and lossless)."""
    if not isinstance(data, dict):
        return data
    canvas = data.get("canvas")
    if not isinstance(canvas, dict):
        return data
    try:
        fps_num = int(canvas.get("fps_num", 30))
        fps_den = int(canvas.get("fps_den", 1))
        if fps_num <= 0 or fps_den <= 0:
            return data
        fps = Fraction(fps_num, fps_den)
    except Exception:
        return data

    tracks = data.get("tracks")
    if not isinstance(tracks, list):
        return data

    for track in tracks:
        if not isinstance(track, dict):
            continue
        clips = track.get("clips")
        if not isinstance(clips, list):
            continue
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            if "timeline_start" in clip and clip["timeline_start"] is not None:
                try:
                    clip["timeline_start"] = time_value_to_frames(clip["timeline_start"], fps, field_name="timeline_start")
                except FrehmError:
                    pass
            if "duration" in clip and clip["duration"] is not None:
                try:
                    clip["duration"] = time_value_to_frames(clip["duration"], fps, field_name="duration")
                except FrehmError:
                    pass
            if "source_in" in clip and clip["source_in"] is not None:
                try:
                    clip["source_in"] = normalize_source_bound(clip["source_in"], field_name="source_in")
                except FrehmError:
                    pass
            if "source_out" in clip and clip["source_out"] is not None:
                try:
                    clip["source_out"] = normalize_source_bound(clip["source_out"], field_name="source_out")
                except FrehmError:
                    pass
            for fkey in ("fade_in_frames", "fade_out_frames", "fade_in_offset_frames", "fade_out_tail_frames"):
                if fkey in clip and clip[fkey] is not None and not isinstance(clip[fkey], bool):
                    try:
                        clip[fkey] = time_value_to_frames(clip[fkey], fps, field_name=fkey)
                    except FrehmError:
                        pass
            trans = clip.get("transition_in")
            if isinstance(trans, dict) and "duration_frames" in trans and trans["duration_frames"] is not None:
                try:
                    trans["duration_frames"] = time_value_to_frames(trans["duration_frames"], fps, field_name="transition_in.duration_frames")
                except FrehmError:
                    pass
            kfs = clip.get("keyframes")
            if isinstance(kfs, list):
                for kf in kfs:
                    if isinstance(kf, dict) and "time_offset_frames" in kf and kf["time_offset_frames"] is not None:
                        try:
                            kf["time_offset_frames"] = time_value_to_frames(kf["time_offset_frames"], fps, field_name="time_offset_frames")
                        except FrehmError:
                            pass
    return data


class Project:
    """Mutable in-memory representation of a versioned Frehm video editing project."""

    def __init__(
        self,
        data: dict[str, Any],
        *,
        base_dir: Path | None = None,
        project_path: Path | None = None,
    ) -> None:
        self.data: dict[str, Any] = data
        normalize_project_data(self.data)
        self.base_dir: Path | None = Path(base_dir).resolve() if base_dir is not None else None
        self.project_path: Path | None = Path(project_path).resolve() if project_path is not None else None

    @property
    def schema_version(self) -> str:
        return str(self.data["schema_version"])

    @property
    def project_id(self) -> str:
        return str(self.data["project_id"])

    @property
    def revision(self) -> int:
        return int(self.data["revision"])

    @revision.setter
    def revision(self, value: int) -> None:
        self.data["revision"] = int(value)

    @property
    def canvas(self) -> dict[str, Any]:
        return self.data["canvas"]

    @property
    def assets(self) -> dict[str, dict[str, Any]]:
        return self.data["assets"]

    @property
    def tracks(self) -> list[dict[str, Any]]:
        return self.data["tracks"]

    @property
    def history(self) -> dict[str, list[Any]]:
        hist = self.data.setdefault("history", {"undo_stack": [], "redo_stack": []})
        hist.setdefault("undo_stack", [])
        hist.setdefault("redo_stack", [])
        return hist

    def fps_fraction(self) -> Fraction:
        c = self.canvas
        return Fraction(int(c["fps_num"]), int(c["fps_den"]))

    def to_dict(self) -> dict[str, Any]:
        out = copy.deepcopy(self.data)
        normalize_project_data(out)
        return out

    def clone(self) -> Project:
        return Project(
            copy.deepcopy(self.data),
            base_dir=self.base_dir,
            project_path=self.project_path,
        )

    def find_track(self, track_id: str) -> dict[str, Any] | None:
        for t in self.tracks:
            if t.get("id") == track_id:
                return t
        return None

    def find_clip_with_track(self, clip_id: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        for t in self.tracks:
            for c in t.get("clips", []):
                if c.get("id") == clip_id:
                    return t, c
        return None

    def find_clip(self, clip_id: str) -> dict[str, Any] | None:
        found = self.find_clip_with_track(clip_id)
        return found[1] if found is not None else None

    def timeline_duration_frames(self) -> int:
        fps = self.fps_fraction()
        max_end = 0
        for t in self.tracks:
            for c in t.get("clips", []):
                st = time_value_to_frames(c.get("timeline_start", 0), fps, field_name="timeline_start")
                dur = time_value_to_frames(c.get("duration", 0), fps, field_name="duration")
                assert st is not None and dur is not None
                end = st + dur
                if end > max_end:
                    max_end = end
        return max_end

    def resolve_asset_path(self, raw_path: str) -> Path | str:
        """Resolve local filesystem path relative to base_dir; keep virtual schemes (e.g., mem://) intact."""
        if "://" in raw_path:
            return raw_path
        p = Path(raw_path)
        if not p.is_absolute() and self.base_dir is not None:
            return (self.base_dir / p).resolve()
        return p.resolve()

    def referenced_asset_paths(self) -> set[Path]:
        paths: set[Path] = set()
        for asset in self.assets.values():
            rp = self.resolve_asset_path(str(asset.get("path", "")))
            if isinstance(rp, Path):
                paths.add(rp)
        for t in self.tracks:
            for c in t.get("clips", []):
                fp = c.get("font_path")
                if fp:
                    rp = self.resolve_asset_path(str(fp))
                    if isinstance(rp, Path):
                        paths.add(rp)
        return paths


def create_empty_project(
    project_id: str,
    *,
    width: int = 1280,
    height: int = 720,
    fps_num: int = 30,
    fps_den: int = 1,
    bg_rgb: tuple[int, int, int] = (0, 0, 0),
    sample_rate: int = 48000,
    channels: int = 2,
    timing_mode: str = "cfr",
    base_dir: Path | None = None,
) -> Project:
    """Create a fresh empty schema v1.0 Frehm project."""
    if not isinstance(project_id, str) or not project_id.strip():
        raise FrehmError("FREHM_E_SCHEMA_INVALID", "project_id must be a non-empty string")
    if width < ENFORCED_RESOURCE_LIMITS["min_canvas_dim"] or height < ENFORCED_RESOURCE_LIMITS["min_canvas_dim"]:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Canvas dimensions too small: {width}x{height}")
    if (
        width > ENFORCED_RESOURCE_LIMITS["max_canvas_width"]
        or height > ENFORCED_RESOURCE_LIMITS["max_canvas_height"]
        or (int(width) * int(height)) > ENFORCED_RESOURCE_LIMITS["max_canvas_pixels"]
    ):
        raise FrehmError(
            "FREHM_E_RESOURCE_LIMIT",
            f"Canvas {width}x{height} exceeds enforced hard cap "
            f"(max dim {ENFORCED_RESOURCE_LIMITS['max_canvas_width']}, max pixels {ENFORCED_RESOURCE_LIMITS['max_canvas_pixels']})",
        )
    if fps_num <= 0 or fps_den <= 0:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Invalid FPS rational: {fps_num}/{fps_den}")
    if Fraction(int(fps_num), int(fps_den)) > Fraction(ENFORCED_RESOURCE_LIMITS["max_fps"], 1):
        raise FrehmError(
            "FREHM_E_RESOURCE_LIMIT",
            f"Canvas FPS {fps_num}/{fps_den} exceeds enforced hard cap ({ENFORCED_RESOURCE_LIMITS['max_fps']} fps)",
        )
    if (
        int(sample_rate) < ENFORCED_RESOURCE_LIMITS["min_sample_rate"]
        or int(sample_rate) > ENFORCED_RESOURCE_LIMITS["max_sample_rate"]
    ):
        raise FrehmError(
            "FREHM_E_RESOURCE_LIMIT",
            f"Audio sample_rate {sample_rate} outside enforced hard cap "
            f"[{ENFORCED_RESOURCE_LIMITS['min_sample_rate']}, {ENFORCED_RESOURCE_LIMITS['max_sample_rate']}]",
        )
    if int(channels) < 1 or int(channels) > ENFORCED_RESOURCE_LIMITS["max_audio_channels"]:
        raise FrehmError(
            "FREHM_E_RESOURCE_LIMIT",
            f"Audio channels {channels} outside enforced hard cap [1, {ENFORCED_RESOURCE_LIMITS['max_audio_channels']}]",
        )
    if timing_mode not in ("cfr", "vfr_passthrough"):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported timing_mode: {timing_mode!r}")
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "project_id": project_id,
        "revision": 0,
        "canvas": {
            "width": int(width),
            "height": int(height),
            "fps_num": int(fps_num),
            "fps_den": int(fps_den),
            "bg_rgb": [int(bg_rgb[0]), int(bg_rgb[1]), int(bg_rgb[2])],
            "sample_rate": int(sample_rate),
            "channels": int(channels),
            "timing_mode": timing_mode,
        },
        "assets": {},
        "tracks": [],
        "history": {"undo_stack": [], "redo_stack": []},
    }
    return Project(data, base_dir=base_dir)


def _is_int_strict(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_time_value_fast(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return True
    if isinstance(v, str):
        return len(v) >= 1
    if isinstance(v, list) and len(v) == 2:
        return _is_int_strict(v[0]) and _is_int_strict(v[1])
    return False


def _fast_schema_v1_ok(data: Any) -> bool:
    """Exact pure-Python structural check matching project_v1.schema.json (falls back to jsonschema on any failure)."""
    if not isinstance(data, dict):
        return False
    if data.get("schema_version") != "1.0":
        return False
    pid = data.get("project_id")
    if not isinstance(pid, str) or len(pid) < 1:
        return False
    rev = data.get("revision")
    if not _is_int_strict(rev) or rev < 0:
        return False

    canvas = data.get("canvas")
    if not isinstance(canvas, dict):
        return False
    cw = canvas.get("width")
    ch = canvas.get("height")
    fn = canvas.get("fps_num")
    fd = canvas.get("fps_den")
    if not (_is_int_strict(cw) and 16 <= cw <= 16384):
        return False
    if not (_is_int_strict(ch) and 16 <= ch <= 16384):
        return False
    if not (_is_int_strict(fn) and fn >= 1 and _is_int_strict(fd) and fd >= 1):
        return False
    if "bg_rgb" in canvas:
        bg = canvas["bg_rgb"]
        if not (isinstance(bg, list) and len(bg) == 3 and all(_is_int_strict(x) and 0 <= x <= 255 for x in bg)):
            return False
    if "sample_rate" in canvas:
        sr = canvas["sample_rate"]
        if not (_is_int_strict(sr) and 8000 <= sr <= 192000):
            return False
    if "channels" in canvas:
        c_n = canvas["channels"]
        if not (_is_int_strict(c_n) and c_n in (1, 2)):
            return False
    if "timing_mode" in canvas:
        if canvas["timing_mode"] not in ("cfr", "vfr_passthrough"):
            return False

    assets = data.get("assets")
    if not isinstance(assets, dict):
        return False
    for asset in assets.values():
        if not isinstance(asset, dict):
            return False
        aid = asset.get("id")
        akind = asset.get("kind")
        apath = asset.get("path")
        if not (isinstance(aid, str) and len(aid) >= 1 and akind in ("video", "image", "audio", "font") and isinstance(apath, str) and len(apath) >= 1):
            return False

    tracks = data.get("tracks")
    if not isinstance(tracks, list):
        return False
    for trk in tracks:
        if not isinstance(trk, dict):
            return False
        tid = trk.get("id")
        tkind = trk.get("kind")
        clips = trk.get("clips")
        if not (isinstance(tid, str) and len(tid) >= 1 and tkind in ("video", "image", "subtitle", "audio") and isinstance(clips, list)):
            return False
        if "z_index" in trk and not _is_int_strict(trk["z_index"]):
            return False
        if "muted" in trk and not isinstance(trk["muted"], bool):
            return False
        for clp in clips:
            if not isinstance(clp, dict):
                return False
            cid = clp.get("id")
            if not (isinstance(cid, str) and len(cid) >= 1):
                return False
            if "timeline_start" not in clp or "duration" not in clp:
                return False
            if not _is_time_value_fast(clp["timeline_start"]) or not _is_time_value_fast(clp["duration"]):
                return False

    if "history" in data:
        hist = data["history"]
        if not isinstance(hist, dict):
            return False
        if "undo_stack" in hist and not isinstance(hist["undo_stack"], list):
            return False
        if "redo_stack" in hist and not isinstance(hist["redo_stack"], list):
            return False

    return True


def validate_project(
    project: Project | dict[str, Any],
    *,
    check_assets_exist: bool = False,
) -> dict[str, Any]:
    """Validate project structure (JSON Schema) and semantic invariants."""
    proj = project if isinstance(project, Project) else Project(copy.deepcopy(project))
    errors: list[dict[str, Any]] = []
    warnings: list[str] = []

    if not _fast_schema_v1_ok(proj.data):
        import jsonschema

        schema = load_project_schema()
        validator = jsonschema.Draft202012Validator(schema)
        for err in sorted(validator.iter_errors(proj.data), key=lambda e: list(e.path)):
            errors.append({
                "code": "FREHM_E_SCHEMA_INVALID",
                "path": "/".join(str(p) for p in err.path) or "$",
                "message": err.message,
            })

        if errors:
            return {"ok": False, "errors": errors, "warnings": warnings, "summary": {}}

    normalize_project_data(proj.data)
    fps = proj.fps_fraction()
    canvas = proj.canvas
    cw, ch_h = int(canvas["width"]), int(canvas["height"])
    if (
        cw > ENFORCED_RESOURCE_LIMITS["max_canvas_width"]
        or ch_h > ENFORCED_RESOURCE_LIMITS["max_canvas_height"]
        or (cw * ch_h) > ENFORCED_RESOURCE_LIMITS["max_canvas_pixels"]
    ):
        errors.append({
            "code": "FREHM_E_RESOURCE_LIMIT",
            "path": "canvas",
            "message": f"Canvas {cw}x{ch_h} exceeds enforced hard cap ({ENFORCED_RESOURCE_LIMITS['max_canvas_pixels']} px)",
        })
    if fps > Fraction(ENFORCED_RESOURCE_LIMITS["max_fps"], 1):
        errors.append({
            "code": "FREHM_E_RESOURCE_LIMIT",
            "path": "canvas/fps_num",
            "message": f"Canvas FPS {fps} exceeds enforced hard cap ({ENFORCED_RESOURCE_LIMITS['max_fps']} fps)",
        })
    sr = int(canvas.get("sample_rate", 48000))
    if sr < ENFORCED_RESOURCE_LIMITS["min_sample_rate"] or sr > ENFORCED_RESOURCE_LIMITS["max_sample_rate"]:
        errors.append({
            "code": "FREHM_E_RESOURCE_LIMIT",
            "path": "canvas/sample_rate",
            "message": f"sample_rate {sr} outside enforced hard cap [{ENFORCED_RESOURCE_LIMITS['min_sample_rate']}, {ENFORCED_RESOURCE_LIMITS['max_sample_rate']}]",
        })
    ch_n = int(canvas.get("channels", 2))
    if ch_n < 1 or ch_n > ENFORCED_RESOURCE_LIMITS["max_audio_channels"]:
        errors.append({
            "code": "FREHM_E_RESOURCE_LIMIT",
            "path": "canvas/channels",
            "message": f"channels {ch_n} outside enforced hard cap [1, {ENFORCED_RESOURCE_LIMITS['max_audio_channels']}]",
        })
    if len(proj.assets) > ENFORCED_RESOURCE_LIMITS["max_assets"]:
        errors.append({
            "code": "FREHM_E_RESOURCE_LIMIT",
            "path": "assets",
            "message": f"Asset count {len(proj.assets)} exceeds enforced hard cap ({ENFORCED_RESOURCE_LIMITS['max_assets']})",
        })
    if len(proj.tracks) > ENFORCED_RESOURCE_LIMITS["max_tracks"]:
        errors.append({
            "code": "FREHM_E_RESOURCE_LIMIT",
            "path": "tracks",
            "message": f"Track count {len(proj.tracks)} exceeds enforced hard cap ({ENFORCED_RESOURCE_LIMITS['max_tracks']})",
        })
    if cw % 2 != 0 or ch_h % 2 != 0:
        warnings.append("Canvas dimensions are not even; H.264 yuv420p export requires even width/height")

    for key, asset in proj.assets.items():
        if asset.get("id") != key:
            errors.append({
                "code": "FREHM_E_SCHEMA_INVALID",
                "path": f"assets/{key}",
                "message": f"Asset key {key!r} does not match asset.id {asset.get('id')!r}",
            })
        if check_assets_exist:
            rp = proj.resolve_asset_path(str(asset["path"]))
            if isinstance(rp, Path) and not rp.is_file():
                errors.append({
                    "code": "FREHM_E_MEDIA_MISSING",
                    "path": f"assets/{key}/path",
                    "message": f"Asset file does not exist: {rp}",
                })

    seen_track_ids: set[str] = set()
    seen_clip_ids: set[str] = set()
    total_clips = 0

    for ti, track in enumerate(proj.tracks):
        tid = str(track["id"])
        tkind = str(track["kind"])
        if tid in seen_track_ids:
            errors.append({
                "code": "FREHM_E_DUPLICATE_ID",
                "path": f"tracks/{ti}/id",
                "message": f"Duplicate track id: {tid!r}",
            })
        seen_track_ids.add(tid)

        for ci, clip in enumerate(track.get("clips", [])):
            total_clips += 1
            cpath = f"tracks/{ti}/clips/{ci}"
            cid = str(clip["id"])
            if cid in seen_clip_ids:
                errors.append({
                    "code": "FREHM_E_DUPLICATE_ID",
                    "path": f"{cpath}/id",
                    "message": f"Duplicate clip id: {cid!r}",
                })
            seen_clip_ids.add(cid)

            try:
                st = time_value_to_frames(clip["timeline_start"], fps, field_name="timeline_start")
                dur = time_value_to_frames(clip["duration"], fps, field_name="duration")
                assert st is not None and dur is not None
                if st < 0:
                    errors.append({
                        "code": "FREHM_E_INVALID_RANGE",
                        "path": f"{cpath}/timeline_start",
                        "message": f"timeline_start must be >= 0, got {st}",
                    })
                if dur <= 0:
                    errors.append({
                        "code": "FREHM_E_INVALID_RANGE",
                        "path": f"{cpath}/duration",
                        "message": f"duration must be > 0, got {dur}",
                    })
            except FrehmError as exc:
                errors.append({"code": exc.code, "path": cpath, "message": exc.message})

            if tkind in ("video", "image", "audio"):
                aid = clip.get("asset_id")
                if not aid or aid not in proj.assets:
                    errors.append({
                        "code": "FREHM_E_NOT_FOUND",
                        "path": f"{cpath}/asset_id",
                        "message": f"Clip {cid!r} references unknown asset_id {aid!r}",
                    })
                else:
                    akind = proj.assets[aid]["kind"]
                    if tkind == "audio" and akind not in ("audio", "video"):
                        errors.append({
                            "code": "FREHM_E_SCHEMA_INVALID",
                            "path": f"{cpath}/asset_id",
                            "message": f"Audio clip {cid!r} cannot reference {akind!r} asset {aid!r}",
                        })
                    elif tkind in ("video", "image") and akind != tkind:
                        errors.append({
                            "code": "FREHM_E_SCHEMA_INVALID",
                            "path": f"{cpath}/asset_id",
                            "message": f"{tkind} clip {cid!r} cannot reference {akind!r} asset {aid!r}",
                        })

            if tkind == "subtitle":
                if not isinstance(clip.get("text"), str):
                    errors.append({
                        "code": "FREHM_E_SCHEMA_INVALID",
                        "path": f"{cpath}/text",
                        "message": f"Subtitle clip {cid!r} must have string text",
                    })
                align = clip.get("align", "left")
                if align not in VALID_ALIGNS:
                    errors.append({
                        "code": "FREHM_E_SCHEMA_INVALID",
                        "path": f"{cpath}/align",
                        "message": f"Invalid subtitle align: {align!r}",
                    })
                fs = clip.get("font_size", 24)
                if not isinstance(fs, int) or isinstance(fs, bool) or fs < 8 or fs > 400:
                    errors.append({
                        "code": "FREHM_E_INVALID_RANGE",
                        "path": f"{cpath}/font_size",
                        "message": f"font_size must be integer in [8, 400], got {fs!r}",
                    })
                if check_assets_exist and clip.get("font_path"):
                    rp = proj.resolve_asset_path(str(clip["font_path"]))
                    if isinstance(rp, Path) and not rp.is_file():
                        errors.append({
                            "code": "FREHM_E_MEDIA_MISSING",
                            "path": f"{cpath}/font_path",
                            "message": f"Font file does not exist: {rp}",
                        })

            # Speed validation (supports int, float, rational [num, den], 'num/den')
            if "speed" in clip:
                try:
                    parse_speed_fraction(clip["speed"], field_name="speed")
                except FrehmError as exc:
                    errors.append({"code": exc.code, "path": f"{cpath}/speed", "message": exc.message})

            # Source in/out validation (preserves int source frames vs rational seconds)
            if "source_in" in clip and clip["source_in"] is not None:
                try:
                    si_norm = normalize_source_bound(clip["source_in"], field_name="source_in")
                    si_val = Fraction(si_norm, 1) if isinstance(si_norm, int) else Fraction(si_norm[0], si_norm[1])  # type: ignore[index]
                    if si_val < 0:
                        errors.append({
                            "code": "FREHM_E_INVALID_RANGE",
                            "path": f"{cpath}/source_in",
                            "message": f"source_in must be >= 0, got {si_norm}",
                        })
                    if clip.get("source_out") is not None:
                        so_norm = normalize_source_bound(clip["source_out"], field_name="source_out")
                        if isinstance(si_norm, int) and isinstance(so_norm, int):
                            if so_norm <= si_norm:
                                errors.append({
                                    "code": "FREHM_E_INVALID_RANGE",
                                    "path": f"{cpath}/source_out",
                                    "message": f"source_out ({so_norm}) must be > source_in ({si_norm})",
                                })
                        elif isinstance(si_norm, list) and isinstance(so_norm, list):
                            if Fraction(so_norm[0], so_norm[1]) <= Fraction(si_norm[0], si_norm[1]):
                                errors.append({
                                    "code": "FREHM_E_INVALID_RANGE",
                                    "path": f"{cpath}/source_out",
                                    "message": f"source_out ({so_norm}) must be > source_in ({si_norm})",
                                })
                except FrehmError as exc:
                    errors.append({"code": exc.code, "path": cpath, "message": exc.message})

            tr = clip.get("transform")
            if isinstance(tr, dict):
                rot = tr.get("rotation_deg", 0)
                if not isinstance(rot, int) or isinstance(rot, bool) or (rot % 360) not in VALID_ROTATIONS:
                    errors.append({
                        "code": "FREHM_E_SCHEMA_INVALID",
                        "path": f"{cpath}/transform/rotation_deg",
                        "message": f"rotation_deg must be one of 0/90/180/270, got {rot!r}",
                    })
                rm = tr.get("resize_mode", "exact")
                if rm not in VALID_RESIZE_MODES:
                    errors.append({
                        "code": "FREHM_E_SCHEMA_INVALID",
                        "path": f"{cpath}/transform/resize_mode",
                        "message": f"Invalid resize_mode: {rm!r}",
                    })
                anc = tr.get("anchor", "top_left")
                if anc not in VALID_ANCHORS:
                    errors.append({
                        "code": "FREHM_E_SCHEMA_INVALID",
                        "path": f"{cpath}/transform/anchor",
                        "message": f"Invalid anchor: {anc!r}",
                    })
                op = tr.get("opacity", 1.0)
                if not _is_finite_number(op) or float(op) < 0.0 or float(op) > 1.0:
                    errors.append({
                        "code": "FREHM_E_INVALID_RANGE",
                        "path": f"{cpath}/transform/opacity",
                        "message": f"opacity must be in [0.0, 1.0], got {op!r}",
                    })
                crop = tr.get("crop")
                if crop is not None:
                    if not (isinstance(crop, (list, tuple)) and len(crop) == 4 and all(isinstance(v, int) and not isinstance(v, bool) for v in crop)):
                        errors.append({
                            "code": "FREHM_E_SCHEMA_INVALID",
                            "path": f"{cpath}/transform/crop",
                            "message": f"crop must be [x, y, w, h] integers, got {crop!r}",
                        })
                    elif crop[0] < 0 or crop[1] < 0 or crop[2] <= 0 or crop[3] <= 0:
                        errors.append({
                            "code": "FREHM_E_INVALID_RANGE",
                            "path": f"{cpath}/transform/crop",
                            "message": f"Invalid crop rectangle: {crop!r}",
                        })

            if "anchor" in clip and clip["anchor"] not in VALID_ANCHORS:
                errors.append({
                    "code": "FREHM_E_SCHEMA_INVALID",
                    "path": f"{cpath}/anchor",
                    "message": f"Invalid anchor: {clip['anchor']!r}",
                })
            if "opacity" in clip:
                op = clip["opacity"]
                if not _is_finite_number(op) or float(op) < 0.0 or float(op) > 1.0:
                    errors.append({
                        "code": "FREHM_E_INVALID_RANGE",
                        "path": f"{cpath}/opacity",
                        "message": f"opacity must be in [0.0, 1.0], got {op!r}",
                    })

            trans = clip.get("transition_in")
            if isinstance(trans, dict):
                tt = trans.get("type", "none")
                if tt not in VALID_TRANSITIONS:
                    errors.append({
                        "code": "FREHM_E_SCHEMA_INVALID",
                        "path": f"{cpath}/transition_in/type",
                        "message": f"Invalid transition_in type: {tt!r}",
                    })
                td = trans.get("duration_frames", 0)
                if not isinstance(td, int) or isinstance(td, bool) or td < 0:
                    errors.append({
                        "code": "FREHM_E_INVALID_RANGE",
                        "path": f"{cpath}/transition_in/duration_frames",
                        "message": f"transition_in.duration_frames must be >= 0, got {td!r}",
                    })

            kfs = clip.get("keyframes", [])
            if kfs:
                if not isinstance(kfs, list):
                    errors.append({
                        "code": "FREHM_E_SCHEMA_INVALID",
                        "path": f"{cpath}/keyframes",
                        "message": "keyframes must be a list",
                    })
                else:
                    for ki, kf in enumerate(kfs):
                        if not isinstance(kf, dict) or "time_offset_frames" not in kf:
                            errors.append({
                                "code": "FREHM_E_SCHEMA_INVALID",
                                "path": f"{cpath}/keyframes/{ki}",
                                "message": "Each keyframe must contain integer time_offset_frames",
                            })
                            continue
                        tof = kf["time_offset_frames"]
                        if not isinstance(tof, int) or isinstance(tof, bool) or tof < 0:
                            errors.append({
                                "code": "FREHM_E_INVALID_RANGE",
                                "path": f"{cpath}/keyframes/{ki}/time_offset_frames",
                                "message": f"time_offset_frames must be >= 0, got {tof!r}",
                            })
                        for kprop in ("x", "y", "opacity", "scale"):
                            if kprop in kf and kf[kprop] is not None and not _is_finite_number(kf[kprop]):
                                errors.append({
                                    "code": "FREHM_E_INVALID_RANGE",
                                    "path": f"{cpath}/keyframes/{ki}/{kprop}",
                                    "message": f"Keyframe {kprop} must be finite number",
                                })

            for gfield in ("gain_db", "audio_gain_db"):
                if gfield in clip and clip[gfield] is not None:
                    if not _is_finite_number(clip[gfield]) or float(clip[gfield]) < -120.0 or float(clip[gfield]) > 36.0:
                        errors.append({
                            "code": "FREHM_E_INVALID_RANGE",
                            "path": f"{cpath}/{gfield}",
                            "message": f"{gfield} must be in [-120, 36], got {clip[gfield]!r}",
                        })

    if total_clips > ENFORCED_RESOURCE_LIMITS["max_clips"]:
        errors.append({
            "code": "FREHM_E_RESOURCE_LIMIT",
            "path": "tracks",
            "message": f"Total clip count {total_clips} exceeds enforced hard cap ({ENFORCED_RESOURCE_LIMITS['max_clips']})",
        })

    if not errors:
        dur_f = proj.timeline_duration_frames()
        dur_sec = float(Fraction(dur_f, 1) / fps)
        if dur_sec > float(ENFORCED_RESOURCE_LIMITS["max_timeline_seconds"]):
            errors.append({
                "code": "FREHM_E_RESOURCE_LIMIT",
                "path": "tracks",
                "message": (
                    f"Timeline duration {dur_sec:.2f}s ({dur_f} frames) exceeds enforced hard cap "
                    f"({ENFORCED_RESOURCE_LIMITS['max_timeline_seconds']}s)"
                ),
            })

    summary = {}
    if not errors:
        dur_f = proj.timeline_duration_frames()
        summary = {
            "project_id": proj.project_id,
            "revision": proj.revision,
            "canvas": dict(proj.canvas),
            "asset_count": len(proj.assets),
            "track_count": len(proj.tracks),
            "clip_count": total_clips,
            "duration_frames": dur_f,
            "duration_seconds": float(Fraction(dur_f, 1) / fps),
        }

    return {"ok": len(errors) == 0, "errors": errors, "warnings": warnings, "summary": summary}
