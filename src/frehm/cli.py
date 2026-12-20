"""Frehm CLI — structured JSON interface for AI agents and human operators."""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from frehm import __version__
from frehm.errors import FrehmError

EXIT_OK = 0
EXIT_VALIDATION = 1
EXIT_INPUT = 2
EXIT_RUNTIME = 3


def _exit_code_for_error(code: str) -> int:
    if code in (
        "FREHM_E_SCHEMA_INVALID",
        "FREHM_E_RESOURCE_LIMIT",
        "FREHM_E_REVISION_CONFLICT",
        "FREHM_E_BATCH_ROLLED_BACK",
        "FREHM_E_DUPLICATE_ID",
        "FREHM_E_INVALID_RANGE",
        "FREHM_E_NOT_FOUND",
        "FREHM_E_HISTORY_EMPTY",
    ):
        return EXIT_VALIDATION
    if code in ("FREHM_E_MEDIA_MISSING", "FREHM_E_OVERWRITE_PROTECTED", "FREHM_E_CACHE_UNSAFE_DIR"):
        return EXIT_INPUT
    return EXIT_RUNTIME


def _emit(payload: dict[str, Any], *, compact: bool = False) -> None:
    if compact:
        print(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def _parse_rgb(text: str) -> tuple[int, int, int]:
    parts = [p.strip() for p in text.split(",")]
    if len(parts) != 3:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Expected R,G,B triple, got {text!r}")
    vals = [int(p) for p in parts]
    if any(v < 0 or v > 255 for v in vals):
        raise FrehmError("FREHM_E_INVALID_RANGE", f"RGB components must be in [0, 255], got {vals}")
    return (vals[0], vals[1], vals[2])


def _cmd_init(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import save_project
    from frehm.model import create_empty_project
    from frehm.timebase import parse_rational

    fps = parse_rational(args.fps, field_name="fps")
    bg = _parse_rgb(args.bg)
    proj = create_empty_project(
        args.project_id,
        width=args.width,
        height=args.height,
        fps_num=fps.numerator,
        fps_den=fps.denominator,
        bg_rgb=bg,
        timing_mode=args.timing_mode,
    )
    out = save_project(proj, args.project, create_only=not args.force)
    return {"ok": True, "project_path": str(out), "project_id": proj.project_id, "revision": proj.revision}


def _cmd_inspect(args: argparse.Namespace) -> dict[str, Any]:
    target = Path(args.target)
    if target.suffix.lower() == ".json":
        from frehm.commands import load_project
        from frehm.model import validate_project

        proj = load_project(target)
        val = validate_project(proj, check_assets_exist=args.check_assets)
        return {
            "ok": True,
            "kind": "project",
            "project_path": str(target.resolve()),
            "revision": proj.revision,
            "validation": val,
            "assets": list(proj.assets.values()),
            "tracks": [
                {
                    "id": t["id"],
                    "kind": t["kind"],
                    "z_index": t.get("z_index", 0),
                    "muted": t.get("muted", False),
                    "clip_ids": [c["id"] for c in t.get("clips", [])],
                    "clip_count": len(t.get("clips", [])),
                }
                for t in proj.tracks
            ],
            "history_depth": {
                "undo": len(proj.history["undo_stack"]),
                "redo": len(proj.history["redo_stack"]),
            },
        }
    from frehm.engine import FrehmEngine

    eng = FrehmEngine()
    probe = eng.inspect_media(target, collect_vfr_pts=args.vfr_pts)
    return {"ok": True, "kind": "media", "probe": probe}


def _cmd_validate(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import load_project
    from frehm.model import validate_project

    proj = load_project(args.project)
    val = validate_project(proj, check_assets_exist=args.check_assets)
    if not val["ok"]:
        raise FrehmError(
            "FREHM_E_SCHEMA_INVALID",
            f"Validation failed with {len(val['errors'])} error(s)",
            path=str(Path(args.project).resolve()),
            details={"validation_errors": val["errors"]},
        )
    return {"ok": True, "project_path": str(Path(args.project).resolve()), **val}


def _cmd_query(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.agent_api import query_project_state
    from frehm.commands import load_project

    proj = load_project(args.project)
    sections = [s.strip() for s in args.sections.split(",") if s.strip()] if args.sections else None
    clip_ids = [c.strip() for c in args.clip_ids.split(",") if c.strip()] if args.clip_ids else None
    fields = [f.strip() for f in args.fields.split(",") if f.strip()] if args.fields else None
    frame_range: tuple[int, int] | None = None
    if args.frame_range:
        parts = [p.strip() for p in args.frame_range.split(":")]
        if len(parts) != 2:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Expected --frame-range START:END, got {args.frame_range!r}")
        frame_range = (int(parts[0]), int(parts[1]))
    return query_project_state(
        proj,
        sections=sections,
        track_kind=args.track_kind,
        clip_ids=clip_ids,
        frame_range=frame_range,
        fields=fields,
        summary_only=bool(args.summary_only),
    )


def _cmd_edit(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import apply_commands, transactional_project_update

    if args.commands is not None and args.commands_file is not None:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", "Specify only one of --commands or --commands-file")
    if args.commands is None and args.commands_file is None:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", "Either --commands or --commands-file is required")

    raw_str = args.commands if args.commands is not None else Path(args.commands_file).read_text(encoding="utf-8")
    try:
        cmds = json.loads(raw_str)
    except json.JSONDecodeError as exc:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Invalid commands JSON: {exc}") from exc
    if isinstance(cmds, dict):
        cmds = [cmds]

    mode = str(getattr(args, "response_mode", "full"))

    def _apply(proj: Any) -> dict[str, Any]:
        before_snapshot = copy.deepcopy(proj.data) if mode in ("delta", "concise") else None
        res = apply_commands(proj, cmds, expected_revision=args.expected_revision)
        if before_snapshot is not None:
            from frehm.agent_api import compute_edit_delta

            return compute_edit_delta(
                before_snapshot,
                proj,
                commands_applied=int(res.get("commands_applied", len(cmds))),
                response_mode=mode,
            )
        return {"project_path": str(Path(args.project).resolve()), **res}

    return transactional_project_update(args.project, _apply)


def _cmd_undo(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import transactional_project_update, undo

    res = transactional_project_update(args.project, undo)
    return {"project_path": str(Path(args.project).resolve()), **res}


def _cmd_redo(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import redo, transactional_project_update

    res = transactional_project_update(args.project, redo)
    return {"project_path": str(Path(args.project).resolve()), **res}


def _cmd_preview(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import load_project
    from frehm.engine import FrehmEngine

    proj = load_project(args.project)
    eng = FrehmEngine()
    return eng.render_preview(
        proj,
        args.output,
        frame_index=args.frame,
        start_frame=args.start,
        end_frame=args.end,
        scale=args.scale,
        cache_dir=args.cache_dir,
        backend=args.backend,
        timeout_s=args.timeout_s,
    )


def _cmd_render(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import load_project
    from frehm.engine import FrehmEngine, RenderOptions

    proj = load_project(args.project)
    eng = FrehmEngine()
    opts = RenderOptions(
        codec=args.codec,
        preset=args.preset,
        crf=args.crf,
        lossless=args.lossless,
        pixel_format=args.pixel_format,
        bframes=args.bframes,
        gop_size=args.gop_size,
        timing_mode=args.timing_mode,
        audio_bitrate=args.audio_bitrate,
        chunk_frames=args.chunk_frames,
        anti_clip=not args.no_anti_clip,
        audio_only=args.audio_only,
        start_frame=args.start,
        end_frame=args.end,
        backend=args.backend,
        max_retries=args.max_retries,
        timeout_s=args.timeout_s,
    )
    cache_dir = None if args.no_cache else args.cache_dir
    res = eng.render(proj, args.output, cache_dir=cache_dir, chunk_frames=args.chunk_frames, options=opts)
    out = res.to_dict()
    if getattr(args, "concise", False):
        from frehm.agent_api import format_concise_render_result

        return format_concise_render_result(out)
    return out


def _cmd_backends(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.engine import FrehmEngine

    return {"ok": True, **FrehmEngine().backend_info()}


def _cmd_play(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.commands import load_project
    from frehm.preview_player import RealtimePreviewSession, create_live_preview_http_server

    proj = load_project(args.project)
    with RealtimePreviewSession(proj, scale=args.scale, backend=args.backend) as session:
        if args.web:
            srv = create_live_preview_http_server(
                session,
                host=args.host,
                port=args.port,
                allow_non_loopback=bool(args.allow_non_loopback),
            )
            addr, port = srv.server_address
            print(
                json.dumps(
                    {
                        "ok": True,
                        "mode": "web_live_preview",
                        "url": f"http://{addr}:{port}/",
                        "session_token": getattr(srv, "session_token", None),
                    }
                ),
                flush=True,
            )
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                srv.server_close()
            return session.get_state()

        if args.interactive:
            for raw_line in sys.stdin:
                line = raw_line.strip()
                if not line:
                    continue
                req = json.loads(line)
                action = str(req.get("action", "")).lower()
                if action == "quit":
                    break
                if action == "state":
                    resp = session.get_state()
                elif action == "seek":
                    pkt = session.seek(int(req.get("frame", 0)))
                    resp = {"ok": True, "frame_index": pkt.frame_index, "pts_s": pkt.pts_s, "audio_pts_s": pkt.audio_pts_s, "compose_ms": pkt.compose_ms}
                elif action == "step":
                    pkt = session.step(int(req.get("delta", 1)))
                    resp = {"ok": True, "frame_index": pkt.frame_index, "pts_s": pkt.pts_s, "compose_ms": pkt.compose_ms}
                elif action == "play":
                    resp = session.play_range(
                        start_frame=req.get("start_frame"),
                        end_frame=req.get("end_frame"),
                        realtime_pace=bool(req.get("realtime_pace", True)),
                    )
                elif action == "pause":
                    resp = session.pause()
                elif action == "cancel":
                    resp = session.cancel()
                elif action == "edit":
                    cmds = req.get("commands", [])
                    if isinstance(cmds, dict):
                        cmds = [cmds]
                    eres, pkt = session.apply_live_edit(cmds, expected_revision=req.get("expected_revision"))
                    resp = {"ok": True, "edit": eres, "frame_index": pkt.frame_index, "generation": pkt.generation}
                else:
                    resp = {"ok": False, "error": f"Unknown action: {action!r}"}
                print(json.dumps(resp, ensure_ascii=False), flush=True)
            return None

        play_res = session.play_range(
            start_frame=args.start,
            end_frame=args.end,
            realtime_pace=not args.unpaced,
        )
        return {**play_res, "session": session.get_state()}


def _cmd_cache(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.cache import ChunkCache

    cache = ChunkCache(args.cache_dir, create=False)
    if args.cache_action == "status":
        return {"ok": True, **cache.status()}
    if args.cache_action == "clear":
        return {"ok": True, **cache.clear()}
    raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unknown cache action: {args.cache_action}")


def _cmd_demo(args: argparse.Namespace) -> dict[str, Any]:
    from frehm.demo import create_korean_demo

    return create_korean_demo(args.output_dir, fast=args.fast, force=args.force)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="frehm", description="Frehm — Standalone AI-Agent Local Video Editing Engine")
    parser.add_argument("--version", action="version", version=f"frehm {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create a new empty project JSON")
    p_init.add_argument("project", help="Destination project JSON path")
    p_init.add_argument("--project-id", default="frehm-project")
    p_init.add_argument("--width", type=int, default=1280)
    p_init.add_argument("--height", type=int, default=720)
    p_init.add_argument("--fps", default="30/1")
    p_init.add_argument("--bg", default="0,0,0")
    p_init.add_argument("--timing-mode", choices=["cfr", "vfr_passthrough"], default="cfr")
    p_init.add_argument("--force", action="store_true", help="Allow overwriting an existing project file")
    p_init.set_defaults(func=_cmd_init)

    p_insp = sub.add_parser("inspect", help="Inspect a project JSON or local media file")
    p_insp.add_argument("target", help="Path to project.json or media file")
    p_insp.add_argument("--check-assets", action="store_true")
    p_insp.add_argument("--vfr-pts", action="store_true")
    p_insp.set_defaults(func=_cmd_inspect)

    p_val = sub.add_parser("validate", help="Validate project schema, semantics, and optional asset paths")
    p_val.add_argument("project")
    p_val.add_argument("--check-assets", action="store_true")
    p_val.set_defaults(func=_cmd_validate)

    p_query = sub.add_parser("query", help="Selective state query for token-efficient AI agent inspection")
    p_query.add_argument("project")
    p_query.add_argument("--sections", default=None, help="Comma-separated sections: canvas,assets,tracks,clips")
    p_query.add_argument("--track-kind", choices=["video", "image", "subtitle", "audio"], default=None)
    p_query.add_argument("--clip-ids", default=None, help="Comma-separated clip IDs to project")
    p_query.add_argument("--frame-range", default=None, help="Timeline frame range START:END")
    p_query.add_argument("--fields", default=None, help="Comma-separated clip fields to return")
    p_query.add_argument("--summary-only", action="store_true", help="Return only canvas/counts/revision/state_hash")
    p_query.add_argument("--compact-json", action="store_true", help="Emit minified single-line JSON")
    p_query.set_defaults(func=_cmd_query)

    p_edit = sub.add_parser("edit", help="Atomically apply JSON edit commands with revision guard and rollback")
    p_edit.add_argument("project")
    p_edit.add_argument("--commands", default=None, help="JSON command list (or single command object)")
    p_edit.add_argument("--commands-file", default=None, help="Path to JSON file containing commands")
    p_edit.add_argument("--expected-revision", type=int, default=None)
    p_edit.add_argument("--response-mode", choices=["full", "delta", "concise"], default="full")
    p_edit.add_argument("--compact-json", action="store_true", help="Emit minified single-line JSON")
    p_edit.set_defaults(func=_cmd_edit)

    p_undo = sub.add_parser("undo", help="Undo the last committed edit batch")
    p_undo.add_argument("project")
    p_undo.set_defaults(func=_cmd_undo)

    p_redo = sub.add_parser("redo", help="Redo the last undone edit batch")
    p_redo.add_argument("project")
    p_redo.set_defaults(func=_cmd_redo)

    p_prev = sub.add_parser("preview", help="Render a single-frame PNG or scaled partial MP4 preview")
    p_prev.add_argument("project")
    p_prev.add_argument("--output", required=True)
    p_prev.add_argument("--frame", type=int, default=None)
    p_prev.add_argument("--start", type=int, default=0)
    p_prev.add_argument("--end", type=int, default=None)
    p_prev.add_argument("--scale", type=float, default=0.5)
    p_prev.add_argument("--cache-dir", default=None)
    p_prev.add_argument("--backend", choices=["auto", "gpu", "cpu"], default="auto")
    p_prev.add_argument("--timeout-s", type=float, default=None, help="Optional enforced wall-clock timeout in seconds")
    p_prev.set_defaults(func=_cmd_preview)

    p_ren = sub.add_parser("render", help="Render final MP4/MKV with optional persistent chunk cache")
    p_ren.add_argument("project")
    p_ren.add_argument("--output", required=True)
    p_ren.add_argument("--cache-dir", default=None)
    p_ren.add_argument("--no-cache", action="store_true")
    p_ren.add_argument("--chunk-frames", type=int, default=60)
    p_ren.add_argument("--codec", default="libx264")
    p_ren.add_argument("--preset", default="medium")
    p_ren.add_argument("--crf", type=int, default=18)
    p_ren.add_argument("--lossless", action="store_true")
    p_ren.add_argument("--pixel-format", default=None)
    p_ren.add_argument("--bframes", type=int, default=0)
    p_ren.add_argument("--gop-size", type=int, default=None)
    p_ren.add_argument("--timing-mode", choices=["cfr", "vfr_passthrough"], default=None)
    p_ren.add_argument("--audio-only", action="store_true")
    p_ren.add_argument("--audio-bitrate", default="192k")
    p_ren.add_argument("--no-anti-clip", action="store_true")
    p_ren.add_argument("--start", type=int, default=0)
    p_ren.add_argument("--end", type=int, default=None)
    p_ren.add_argument("--backend", choices=["auto", "gpu", "cpu"], default="auto")
    p_ren.add_argument("--max-retries", type=int, default=1, help="Bounded retry count (0..5) on transient I/O or encode failure")
    p_ren.add_argument("--timeout-s", type=float, default=None, help="Optional enforced wall-clock timeout in seconds")
    p_ren.add_argument("--concise", action="store_true", help="Emit compact render summary JSON")
    p_ren.add_argument("--compact-json", action="store_true", help="Emit minified single-line JSON")
    p_ren.set_defaults(func=_cmd_render)

    p_be = sub.add_parser("backends", help="Inspect native CPU and macOS Metal GPU backend availability and telemetry")
    p_be.set_defaults(func=_cmd_backends)

    p_play = sub.add_parser("play", help="Live real-time timeline A/V preview playback (play/pause/seek/step/live-edit)")
    p_play.add_argument("project")
    p_play.add_argument("--scale", type=float, default=1.0)
    p_play.add_argument("--backend", choices=["auto", "gpu", "cpu"], default="auto")
    p_play.add_argument("--start", type=int, default=0)
    p_play.add_argument("--end", type=int, default=None)
    p_play.add_argument("--unpaced", action="store_true", help="Measure maximum live playback throughput without FPS sleep")
    p_play.add_argument("--interactive", action="store_true", help="Interactive JSON-lines transport mode on stdin/stdout")
    p_play.add_argument("--web", action="store_true", help="Start local live interactive HTTP preview UI server")
    p_play.add_argument("--host", default="127.0.0.1")
    p_play.add_argument("--port", type=int, default=0)
    p_play.add_argument("--allow-non-loopback", action="store_true", help="Explicitly opt-in to bind non-loopback HTTP host")
    p_play.set_defaults(func=_cmd_play)

    p_cache = sub.add_parser("cache", help="Inspect or clear a persistent chunk cache directory")
    p_cache.add_argument("cache_action", choices=["status", "clear"])
    p_cache.add_argument("--cache-dir", required=True)
    p_cache.set_defaults(func=_cmd_cache)

    p_demo = sub.add_parser("demo", help="Generate self-contained Korean demo video, previews, and editable project")
    p_demo.add_argument("--output-dir", required=True)
    p_demo.add_argument("--fast", action="store_true", help="Generate 640x360 fast demo")
    p_demo.add_argument("--force", action="store_true", help="Allow writing into a non-empty existing output directory")
    p_demo.set_defaults(func=_cmd_demo)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_INPUT

    compact = bool(getattr(args, "compact_json", False))
    try:
        payload = args.func(args)
        if payload is not None:
            _emit(payload, compact=compact)
        return EXIT_OK
    except FrehmError as exc:
        _emit({"ok": False, "error": exc.to_dict()}, compact=compact)
        return _exit_code_for_error(exc.code)
    except FileNotFoundError as exc:
        err = FrehmError("FREHM_E_MEDIA_MISSING", str(exc))
        _emit({"ok": False, "error": err.to_dict()}, compact=compact)
        return EXIT_INPUT
    except Exception as exc:
        err = FrehmError("FREHM_E_INTERNAL", str(exc))
        _emit({"ok": False, "error": err.to_dict()}, compact=compact)
        return EXIT_RUNTIME


if __name__ == "__main__":
    raise SystemExit(main())
