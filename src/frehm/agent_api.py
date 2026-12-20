"""Phase 5 AI-agent efficiency API: selective state projection, delta/concise responses,
dirty frame range tracking, and local deterministic subword tokenizer (zero paid external APIs).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from typing import Any, Sequence

from frehm.model import Project

# Deterministic local subword regex calibrated to GPT/Claude BPE pre-tokenization patterns:
# Splits ASCII words (~4 chars/token), numbers (1-3 digits), punctuation, and Hangul syllables (~1.5 tokens/char).
_TOKEN_RE = re.compile(
    r"[A-Za-z]+|\d{1,3}|[\uAC00-\uD7A3]|[\u3130-\u318F]|[^\s\w]|\s+",
    re.UNICODE,
)


def count_local_tokens(text: str) -> dict[str, Any]:
    """Count tokens using a deterministic local regex/subword tokenizer (zero external APIs).

    Method: `local_bpe_approx_v1` — ASCII identifiers/words split at 4-char subword chunks,
    1-3 digit numeric groups = 1 token, Hangul syllables weighted at 1.5 tokens (matching
    typical cl100k_base/o200k_base UTF-8 BPE expansion on Korean text), single punctuation = 1 token.
    Also reports exact raw UTF-8 characters and bytes for full transparency.
    """
    raw_bytes = len(text.encode("utf-8"))
    raw_chars = len(text)
    tok_f = 0.0
    for m in _TOKEN_RE.finditer(text):
        seg = m.group(0)
        if seg.isspace():
            if "\n" in seg:
                tok_f += seg.count("\n") * 0.5
            continue
        ch0 = seg[0]
        if "\uac00" <= ch0 <= "\ud7a3" or "\u3130" <= ch0 <= "\u318f":
            tok_f += 1.5
        elif ch0.isascii() and ch0.isalpha():
            tok_f += max(1.0, math.ceil(len(seg) / 4.0))
        else:
            tok_f += 1.0
    return {
        "tokenizer": "local_bpe_approx_v1",
        "is_official_model_tokenizer": False,
        "tokens": int(math.ceil(tok_f)),
        "chars": raw_chars,
        "utf8_bytes": raw_bytes,
    }


def _project_state_hash(proj: Project) -> str:
    payload = json.dumps(
        {"canvas": proj.canvas, "assets": proj.assets, "tracks": proj.tracks},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def query_project_state(
    project: Project,
    *,
    sections: Sequence[str] | None = None,
    track_kind: str | None = None,
    clip_ids: Sequence[str] | None = None,
    frame_range: tuple[int, int] | None = None,
    fields: Sequence[str] | None = None,
    summary_only: bool = False,
) -> dict[str, Any]:
    """Return a minimal, selectively projected view of project state to drastically reduce agent context tokens."""
    out: dict[str, Any] = {
        "ok": True,
        "project_id": project.project_id,
        "rev": project.revision,
        "state_hash": _project_state_hash(project),
        "duration_frames": project.timeline_duration_frames(),
    }
    if summary_only:
        out["canvas"] = {
            "w": project.canvas["width"],
            "h": project.canvas["height"],
            "fps": f"{project.canvas['fps_num']}/{project.canvas['fps_den']}",
        }
        out["counts"] = {
            "assets": len(project.assets),
            "tracks": len(project.tracks),
            "clips": sum(len(t.get("clips", [])) for t in project.tracks),
        }
        return out

    sec_set = set(sections) if sections else {"clips"}
    cid_set = set(clip_ids) if clip_ids else None
    field_list = list(fields) if fields else None

    if "canvas" in sec_set:
        out["canvas"] = project.canvas
    if "assets" in sec_set:
        out["assets"] = {aid: {"kind": a.get("kind"), "path": a.get("path")} for aid, a in project.assets.items()}
    if "tracks" in sec_set:
        out["tracks"] = [
            {"id": t["id"], "kind": t["kind"], "z": t.get("z_index", 0), "muted": bool(t.get("muted", False)), "n_clips": len(t.get("clips", []))}
            for t in project.tracks
            if track_kind is None or t.get("kind") == track_kind
        ]
    if "clips" in sec_set:
        matched: list[dict[str, Any]] = []
        for t in project.tracks:
            if track_kind is not None and t.get("kind") != track_kind:
                continue
            for c in t.get("clips", []):
                cid = str(c.get("id", ""))
                if cid_set is not None and cid not in cid_set:
                    continue
                cs = int(c.get("timeline_start", 0))
                cd = int(c.get("duration", 0))
                ce = cs + cd
                if frame_range is not None:
                    rs, re_f = int(frame_range[0]), int(frame_range[1])
                    if ce <= rs or cs >= re_f:
                        continue
                if field_list is not None:
                    row = {"track_id": t["id"], "track_kind": t["kind"]}
                    for f in field_list:
                        if f in c:
                            row[f] = c[f]
                    if "id" not in row:
                        row["id"] = cid
                else:
                    row = {"track_id": t["id"], "track_kind": t["kind"], **c}
                matched.append(row)
        out["clips"] = matched
    return out


def _index_clips(data: dict[str, Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    idx: dict[str, tuple[str, dict[str, Any]]] = {}
    for t in data.get("tracks", []):
        tid = str(t.get("id", ""))
        for c in t.get("clips", []):
            idx[str(c.get("id", ""))] = (tid, c)
    return idx


def _merge_ranges(ranges: list[tuple[int, int]]) -> list[list[int]]:
    clean = sorted((max(0, s), max(0, e)) for s, e in ranges if e > s)
    if not clean:
        return []
    merged: list[list[int]] = [[clean[0][0], clean[0][1]]]
    for s, e in clean[1:]:
        if s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


def compute_edit_delta(
    before_data: dict[str, Any],
    after_project: Project,
    *,
    commands_applied: int,
    response_mode: str = "delta",
) -> dict[str, Any]:
    """Compute exact changed clips, changed fields, and dirty timeline frame ranges for concise agent replies."""
    before_clips = _index_clips(before_data)
    after_clips = _index_clips(after_project.data)

    changed_clips: list[dict[str, Any]] = []
    dirty_ranges: list[tuple[int, int]] = []

    if before_data.get("canvas") != after_project.canvas:
        dirty_ranges.append((0, max(1, after_project.timeline_duration_frames())))

    all_ids = sorted(set(before_clips.keys()) | set(after_clips.keys()))
    for cid in all_ids:
        b = before_clips.get(cid)
        a = after_clips.get(cid)
        if b is None and a is not None:
            _tid, ac = a
            cs, cd = int(ac.get("timeline_start", 0)), int(ac.get("duration", 0))
            dirty_ranges.append((cs, cs + cd))
            changed_clips.append({"id": cid, "change": "added", "range": [cs, cs + cd]})
        elif a is None and b is not None:
            _tid, bc = b
            cs, cd = int(bc.get("timeline_start", 0)), int(bc.get("duration", 0))
            dirty_ranges.append((cs, cs + cd))
            changed_clips.append({"id": cid, "change": "removed", "range": [cs, cs + cd]})
        elif a is not None and b is not None and a[1] != b[1]:
            _btid, bc = b
            _atid, ac = a
            bs, bd = int(bc.get("timeline_start", 0)), int(bc.get("duration", 0))
            as_, ad = int(ac.get("timeline_start", 0)), int(ac.get("duration", 0))
            dirty_ranges.append((bs, bs + bd))
            dirty_ranges.append((as_, as_ + ad))
            diff_fields = sorted(k for k in (set(bc.keys()) | set(ac.keys())) if bc.get(k) != ac.get(k))
            changed_clips.append({"id": cid, "change": "modified", "fields": diff_fields})

    merged_dirty = _merge_ranges(dirty_ranges)
    if response_mode == "concise":
        return {
            "ok": True,
            "rev": after_project.revision,
            "n": int(commands_applied),
            "dirty": merged_dirty,
            "hash": _project_state_hash(after_project),
        }
    return {
        "ok": True,
        "revision": after_project.revision,
        "commands_applied": int(commands_applied),
        "state_hash": _project_state_hash(after_project),
        "changed_clips": changed_clips,
        "dirty_frame_ranges": merged_dirty,
    }


def format_concise_render_result(res_dict: dict[str, Any]) -> dict[str, Any]:
    """Compact render response omitting verbose stage/metadata keys for token-efficient agent loops."""
    return {
        "ok": bool(res_dict.get("ok")),
        "out": res_dict.get("output_path"),
        "frames": res_dict.get("total_frames"),
        "reused": res_dict.get("chunks_reused"),
        "rendered": res_dict.get("chunks_rendered"),
        "wall_s": res_dict.get("wall_s"),
        "rss_mb": res_dict.get("peak_rss_mb"),
        "backend": res_dict.get("backend_used"),
        "sha256_16": str(res_dict.get("sha256", ""))[:16],
    }
