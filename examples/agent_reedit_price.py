#!/usr/bin/env python3
"""Safe AI-agent price re-editing example for Frehm (Section C3 & Follow-up 3).

Demonstrates best-practice agent integration without hardcoding clip IDs or revisions:
1. Queries subtitle clips via `frehm query --sections clips --track-kind subtitle --compact-json`
   to discover the target price subtitle clip ID, original text, and current `rev`.
2. Applies ONE atomic `frehm edit --expected-revision <rev> --response-mode delta --compact-json`.
3. On `FREHM_E_REVISION_CONFLICT`:
   - NEVER auto-retries relative `move_clip` (`dx`/`dy`) commands so overlays never double-shift.
   - For text-only edits, re-queries and verifies BOTH that `match_text` still uniquely identifies
     the exact same `initial_clip_id` AND that its text is still identical to `initial_text`.
   - If another editor changed the target clip's text, changed which clip matches, or changed the
     match count (0 or >1), refuses to overwrite and returns `FREHM_E_CONCURRENT_TARGET_CHANGED`
     with exit code 1, preserving the other editor's changes intact.
   - Only retries (within `max_conflict_retries`) when an unrelated clip changed while the target
     clip ID and original text remain identical.
4. Optionally renders the updated MP4 using a persistent chunk cache.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable


def _run_json(frehm_bin: str, args: list[str]) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run([frehm_bin, *args], capture_output=True, text=True)
    try:
        payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"Non-JSON output from frehm {args} (rc={proc.returncode}): {proc.stdout!r} / {proc.stderr!r}"
        ) from exc
    return proc.returncode, payload


def _query_matching_subtitles(
    frehm_bin: str, project: Path, match_text: str
) -> tuple[int, list[dict[str, Any]], list[dict[str, Any]]]:
    rc, q = _run_json(
        frehm_bin,
        [
            "query",
            str(project),
            "--sections",
            "clips",
            "--track-kind",
            "subtitle",
            "--compact-json",
        ],
    )
    if rc != 0 or not q.get("ok"):
        raise RuntimeError(f"Failed to query subtitles: {q}")
    rev = int(q["rev"])
    clips = q.get("clips", [])
    matches = [c for c in clips if match_text in str(c.get("text", ""))]
    return rev, matches, clips


def agent_reedit_price(
    *,
    frehm_bin: str,
    project: Path,
    match_text: str,
    new_text: str,
    move_clip_id: str | None = None,
    move_dx: int = 0,
    move_dy: int = 0,
    output_mp4: Path | None = None,
    cache_dir: Path | None = None,
    max_conflict_retries: int = 1,
    simulate_stale_rev: int | None = None,
    before_first_edit_hook: Callable[[], None] | None = None,
) -> dict[str, Any]:
    has_relative_move = bool(move_clip_id is not None and (move_dx != 0 or move_dy != 0))
    # Safety rule (C3): relative moves MUST NOT be automatically retried on conflict.
    effective_retries = 0 if has_relative_move else max(0, max_conflict_retries)

    attempts = 0
    conflict_seen = False
    initial_clip_id: str | None = None
    initial_text: str | None = None

    while True:
        attempts += 1
        rev, matches, all_clips = _query_matching_subtitles(frehm_bin, project, match_text)

        if attempts == 1:
            if len(matches) != 1:
                raise RuntimeError(
                    f"Expected exactly 1 subtitle matching {match_text!r}, found {len(matches)}: "
                    f"{[(c.get('id'), c.get('text')) for c in all_clips]}"
                )
            initial_clip_id = str(matches[0]["id"])
            initial_text = str(matches[0].get("text", ""))
            clip_id = initial_clip_id
            old_text = initial_text
        else:
            # Post-conflict safety check (Follow-up 3): NEVER overwrite if another editor modified
            # our target clip or altered the unique match set.
            if len(matches) != 1:
                return {
                    "ok": False,
                    "error_code": "FREHM_E_CONCURRENT_TARGET_CHANGED",
                    "reason": "match_count_changed",
                    "message": (
                        f"Refusing retry after revision conflict: expected 1 match for {match_text!r}, "
                        f"now found {len(matches)}."
                    ),
                    "initial_clip_id": initial_clip_id,
                    "initial_text": initial_text,
                    "current_rev": rev,
                    "current_match_count": len(matches),
                    "attempts": attempts - 1,
                }
            clip_id = str(matches[0]["id"])
            old_text = str(matches[0].get("text", ""))
            if clip_id != initial_clip_id or old_text != initial_text:
                return {
                    "ok": False,
                    "error_code": "FREHM_E_CONCURRENT_TARGET_CHANGED",
                    "reason": "target_modified_by_another_editor",
                    "message": (
                        "Refusing retry after revision conflict: target clip ID or text changed "
                        "since initial query."
                    ),
                    "initial_clip_id": initial_clip_id,
                    "initial_text": initial_text,
                    "current_clip_id": clip_id,
                    "current_text": old_text,
                    "current_rev": rev,
                    "attempts": attempts - 1,
                }

        if attempts == 1 and before_first_edit_hook is not None:
            before_first_edit_hook()

        expected_rev = simulate_stale_rev if (attempts == 1 and simulate_stale_rev is not None) else rev

        commands: list[dict[str, Any]] = [
            {"op": "edit_subtitle", "clip_id": clip_id, "text": new_text}
        ]
        if has_relative_move:
            commands.append(
                {"op": "move_clip", "clip_id": move_clip_id, "dx": move_dx, "dy": move_dy}
            )

        rc, edit_res = _run_json(
            frehm_bin,
            [
                "edit",
                str(project),
                "--expected-revision",
                str(expected_rev),
                "--commands",
                json.dumps(commands, ensure_ascii=False),
                "--response-mode",
                "delta",
                "--compact-json",
            ],
        )

        if rc == 0 and edit_res.get("ok"):
            result: dict[str, Any] = {
                "ok": True,
                "project": str(project),
                "discovered_clip_id": clip_id,
                "old_text": old_text,
                "new_text": new_text,
                "rev_before": rev,
                "rev_after": edit_res.get("rev", edit_res.get("revision")),
                "attempts": attempts,
                "conflict_recovered": conflict_seen,
                "relative_move_auto_retry_allowed": effective_retries > 0,
            }
            if output_mp4 is not None:
                render_args = [
                    "render",
                    str(project),
                    "--output",
                    str(output_mp4),
                    "--preset",
                    "veryfast",
                    "--crf",
                    "18",
                    "--chunk-frames",
                    "50",
                    "--concise",
                    "--compact-json",
                ]
                if cache_dir is not None:
                    render_args.extend(["--cache-dir", str(cache_dir)])
                r_rc, r_res = _run_json(frehm_bin, render_args)
                if r_rc != 0 or not r_res.get("ok"):
                    raise RuntimeError(f"Render failed after edit: {r_res}")
                result["render"] = r_res
            return result

        err_code = (edit_res.get("error") or {}).get("code", "")
        if err_code == "FREHM_E_REVISION_CONFLICT":
            conflict_seen = True
            if attempts <= effective_retries:
                # Re-query on next loop iteration and verify target clip ID & text are unchanged
                continue
            return {
                "ok": False,
                "error_code": err_code,
                "message": (edit_res.get("error") or {}).get("message", ""),
                "attempts": attempts,
                "refused_relative_move_retry": has_relative_move,
            }

        raise RuntimeError(f"Edit failed unexpectedly (rc={rc}): {edit_res}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe AI-agent price re-editing example for Frehm")
    ap.add_argument("project", type=Path, help="Path to Frehm project.json")
    ap.add_argument("--match", default="원", help="Substring to discover the target price subtitle clip")
    ap.add_argument("--new-text", required=True, help="Replacement subtitle text")
    ap.add_argument("--move-clip-id", default=None, help="Optional overlay clip ID for a one-shot relative move (never auto-retried)")
    ap.add_argument("--move-dx", type=int, default=0)
    ap.add_argument("--move-dy", type=int, default=0)
    ap.add_argument("--output", type=Path, default=None, help="Optional MP4 path to render after editing")
    ap.add_argument("--cache-dir", type=Path, default=None, help="Optional persistent chunk cache directory")
    ap.add_argument("--frehm-bin", default=shutil.which("frehm") or "frehm")
    ap.add_argument("--max-conflict-retries", type=int, default=1)
    ap.add_argument("--simulate-stale-rev", type=int, default=None, help="Test-only: force stale expected-revision on attempt 1")
    args = ap.parse_args()

    res = agent_reedit_price(
        frehm_bin=args.frehm_bin,
        project=args.project.resolve(),
        match_text=args.match,
        new_text=args.new_text,
        move_clip_id=args.move_clip_id,
        move_dx=args.move_dx,
        move_dy=args.move_dy,
        output_mp4=args.output.resolve() if args.output else None,
        cache_dir=args.cache_dir.resolve() if args.cache_dir else None,
        max_conflict_retries=args.max_conflict_retries,
        simulate_stale_rev=args.simulate_stale_rev,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
