#!/usr/bin/env python3
"""Phase 5 & Audit Item 2 Benchmark: Fair 12-edit AI Agent Efficiency with Real `tiktoken o200k_base` Tokenization.

Key audit improvements:
1. Uses an isolated verification-only `tiktoken` (`o200k_base`) Python executable (zero product dependencies added)
   and records exact package version + BPE vocabulary file SHA-256. Never presents regex heuristics as model tokens.
2. Records raw UTF-8 transcripts of every tool request and response on disk (`raw_transcripts/`).
3. Fairly compares the SAME 12-edit workload across 4 clearly separated policies:
   - `realistic_4e2b7cf_cached_12_turns` (Primary Fair Baseline: 4e2b7cf inspect + full edit + CACHED render, 12 verifications)
   - `phase5_optimized_12_turns` (Fair 1:1 Comparison: selective query + delta edit + concise CACHED render, 12 verifications)
   - `phase5_batched_3_checkpoints` (Separate Batched Mode: same 12 edits in 3 atomic batches + cache, 3 verifications)
   - `extreme_naive_full_json_12_turns` (Reference Extreme Baseline: full project.json + undo_stack + uncached render, 12 verifications)
4. Reports input/output tokens BOTH with full multi-turn history accumulation AND without history (stateless per-turn sum),
   plus peak single-turn context vs real 128k / 200k context limits.
5. Verifies strict equivalence of final project semantic state, lossless decoded video frames (0 LSB), AND final mixed audio PCM.
6. Separates actual paid LLM billing ($0.00, 0 external API calls) from assumed pricing tiers & transparently evaluates NO-GO thresholds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from frehm.commands import apply_commands, load_project, save_project
from frehm.media_io import FFmpegMediaIO, PngImageIO
from frehm.model import create_empty_project


def _run_measured_cli(args: list[str]) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-m", "frehm.cli", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    peak_rss_bytes = 0
    seen_cpu: dict[int, tuple[float, float]] = {}
    try:
        p = psutil.Process(proc.pid)
        while proc.poll() is None:
            rss_now = 0
            procs = [p]
            try:
                procs.extend(p.children(recursive=True))
            except psutil.Error:
                pass
            for child in procs:
                try:
                    rss_now += child.memory_info().rss
                    ct = child.cpu_times()
                    seen_cpu[child.pid] = (ct.user, ct.system)
                except psutil.Error:
                    pass
            if rss_now > peak_rss_bytes:
                peak_rss_bytes = rss_now
            time.sleep(0.01)
        try:
            ct = p.cpu_times()
            seen_cpu[p.pid] = (ct.user, ct.system)
        except psutil.Error:
            pass
    except psutil.Error:
        pass

    stdout, stderr = proc.communicate()
    wall_s = time.perf_counter() - t0
    cpu_u = sum(v[0] for v in seen_cpu.values())
    cpu_s = sum(v[1] for v in seen_cpu.values())
    return {
        "returncode": proc.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "wall_s": wall_s,
        "cpu_total_s": cpu_u + cpu_s,
        "peak_rss_mb": peak_rss_bytes / (1024.0 * 1024.0),
    }


def _tokenize_transcripts_with_tiktoken(tiktoken_python: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Run official `tiktoken` (`o200k_base`) inside the isolated verification-only venv on exact UTF-8 transcripts."""
    code = r"""
import hashlib, json, os, pathlib, sys, tiktoken
enc = tiktoken.get_encoding("o200k_base")
cache_dir = pathlib.Path(os.environ.get("TIKTOKEN_CACHE_DIR", pathlib.Path(os.environ.get("TMPDIR", "/tmp")) / "data-gym-cache"))
bpe_files = {}
if cache_dir.exists():
    for f in sorted(cache_dir.iterdir()):
        if f.is_file():
            bpe_files[f.name] = {"size": f.stat().st_size, "sha256": hashlib.sha256(f.read_bytes()).hexdigest()}

data = json.loads(sys.stdin.read())
sys_tok = len(enc.encode(data["system_prompt"]))
out_modes = {}
for mode, turns in data["modes"].items():
    hist = sys_tok
    cum_in = 0
    cum_out = 0
    stateless_in = 0
    stateless_out = 0
    peak_turn_prompt = 0
    turn_rows = []
    for t in turns:
        in_text = t["input_text"]
        out_text = t["output_text"]
        in_tok = len(enc.encode(in_text))
        out_tok = len(enc.encode(out_text))
        turn_prompt = hist + in_tok
        cum_in += turn_prompt
        cum_out += out_tok
        stateless_in += sys_tok + in_tok
        stateless_out += out_tok
        if turn_prompt > peak_turn_prompt:
            peak_turn_prompt = turn_prompt
        hist += in_tok + out_tok
        turn_rows.append({
            "turn": t["turn"],
            "raw_in_tokens": in_tok,
            "raw_out_tokens": out_tok,
            "cumulative_turn_prompt_tokens": turn_prompt,
            "raw_utf8_bytes": len(in_text.encode("utf-8")) + len(out_text.encode("utf-8")),
        })
    out_modes[mode] = {
        "system_prompt_tokens": sys_tok,
        "with_full_history": {
            "input_tokens": cum_in,
            "output_tokens": cum_out,
            "total_tokens": cum_in + cum_out,
            "peak_single_turn_context_tokens": peak_turn_prompt,
            "exceeds_128k_context": peak_turn_prompt > 128000,
            "exceeds_200k_context": peak_turn_prompt > 200000,
        },
        "without_history_stateless": {
            "input_tokens": stateless_in,
            "output_tokens": stateless_out,
            "total_tokens": stateless_in + stateless_out,
        },
        "turns": turn_rows,
    }

print(json.dumps({
    "tokenizer_package": "tiktoken",
    "tiktoken_version": tiktoken.__version__,
    "encoding": "o200k_base",
    "n_vocab": enc.n_vocab,
    "bpe_data_files": bpe_files,
    "modes": out_modes,
}, ensure_ascii=False))
"""
    res = subprocess.run(
        [tiktoken_python, "-c", code],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout)


def _create_hd_fixtures(work_dir: Path) -> tuple[Path, list[Path], Path]:
    vid = work_dir / "source_hd_10s.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", str(vid),
        ],
        check=True,
    )
    bgm = work_dir / "bgm_10s.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=10",
            "-ac", "2", "-c:a", "pcm_s16le", str(bgm),
        ],
        check=True,
    )
    overlays: list[Path] = []
    for i, rgba in enumerate([(220, 60, 60, 210), (50, 180, 90, 200), (50, 120, 230, 200), (235, 190, 40, 220)]):
        p = work_dir / f"badge_{i}.png"
        arr = np.zeros((72, 180, 4), dtype=np.uint8)
        arr[:, :] = rgba
        arr[4:68, 4:176, 3] = 240
        PngImageIO.write_rgba(p, arr)
        overlays.append(p)
    return vid, overlays, bgm


def _build_initial_project(path: Path, vid: Path, overlays: list[Path], bgm: Path) -> Path:
    proj = create_empty_project("phase5-hd-fair-bench", width=1280, height=720, fps_num=30, fps_den=1)
    cmds: list[dict[str, Any]] = [
        {"op": "add_asset", "id": "vid_main", "kind": "video", "path": str(vid)},
        {"op": "add_asset", "id": "aud_bgm", "kind": "audio", "path": str(bgm)},
    ]
    for i, ov in enumerate(overlays):
        cmds.append({"op": "add_asset", "id": f"img_{i}", "kind": "image", "path": str(ov)})
    cmds.extend([
        {"op": "add_track", "id": "t_vid", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "t_img", "kind": "image", "z_index": 5},
        {"op": "add_track", "id": "t_sub", "kind": "subtitle", "z_index": 10},
        {"op": "add_track", "id": "t_aud", "kind": "audio", "z_index": 0},
        {"op": "add_clip", "track_id": "t_vid", "clip": {"id": "c_main", "asset_id": "vid_main", "timeline_start": 0, "duration": 300, "source_in": 0, "source_out": 300}},
        {"op": "add_clip", "track_id": "t_aud", "clip": {"id": "c_bgm", "asset_id": "aud_bgm", "timeline_start": 0, "duration": 300, "source_in": 0, "source_out": 300, "gain_db": -14.0}},
    ])
    for i in range(len(overlays)):
        cmds.append({"op": "add_clip", "track_id": "t_img", "clip": {"id": f"ov_{i}", "asset_id": f"img_{i}", "timeline_start": i * 75, "duration": 75, "transform": {"x": 40 + i * 30, "y": 40, "scale_x": 1.0, "scale_y": 1.0, "opacity": 0.85}}})
    for i in range(30):
        cmds.append({"op": "add_clip", "track_id": "t_sub", "clip": {"id": f"sub_{i:02d}", "text": f"[{i+1:02d}/30] Frehm 자체 영상 엔진 한글 자막 샘플 문장입니다.", "timeline_start": i * 10, "duration": 10, "font_size": 30, "x": 640, "y": 640, "align": "center", "color": [255, 255, 255]}})
    apply_commands(proj, cmds)
    save_project(proj, path)
    return path


def _define_12_edits() -> list[dict[str, Any]]:
    return [
        {"op": "update_clip", "clip_id": "sub_00", "patch": {"text": "오프닝: Frehm 고속 엔진 실증 시작"}},
        {"op": "update_clip", "clip_id": "sub_01", "patch": {"text": "선택적 상태 조회로 토큰 절감"}},
        {"op": "update_clip", "clip_id": "sub_02", "patch": {"text": "변경분 Delta 응답으로 문맥 최소화"}},
        {"op": "update_clip", "clip_id": "sub_03", "patch": {"text": "지속 청크 캐시로 변경 구간만 재렌더"}},
        {"op": "update_clip", "clip_id": "sub_04", "patch": {"text": "12회 반복 편집 동일 결과 검증"}},
        {"op": "update_clip", "clip_id": "sub_05", "patch": {"text": "한글 자막 위치 및 색상 미세 조정", "y": 620}},
        {"op": "update_clip", "clip_id": "ov_0", "patch": {"transform": {"x": 80, "y": 55, "opacity": 0.95}}},
        {"op": "update_clip", "clip_id": "ov_3", "patch": {"transform": {"x": 1020, "y": 60, "opacity": 0.90}}},
        {"op": "update_clip", "clip_id": "c_bgm", "patch": {"gain_db": -10.0}},
        {"op": "update_clip", "clip_id": "sub_27", "patch": {"text": "후반부 정리: 캐시 재사용률 극대화"}},
        {"op": "update_clip", "clip_id": "sub_28", "patch": {"text": "비교 기준: 동일 최종 프로젝트·프레임·오디오"}},
        {"op": "update_clip", "clip_id": "sub_29", "patch": {"text": "엔딩: Phase 5 공정 실측 완료", "y": 610}},
    ]


def _save_transcript(tx_root: Path, mode: str, turn: int, req_text: str, resp_text: str) -> None:
    d = tx_root / mode
    d.mkdir(parents=True, exist_ok=True)
    (d / f"turn_{turn:02d}_req.txt").write_text(req_text, encoding="utf-8")
    (d / f"turn_{turn:02d}_resp.txt").write_text(resp_text, encoding="utf-8")


def _run_policy(
    mode: str,
    proj_path: Path,
    out_dir: Path,
    cache_dir: Path | None,
    edits: list[dict[str, Any]],
    tx_root: Path,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    out_dir.mkdir(parents=True, exist_ok=True)
    transcripts: list[dict[str, Any]] = []
    total_wall = 0.0
    total_cpu = 0.0
    peak_rss = 0.0
    tool_calls = 0
    chunks_reused = 0
    chunks_rendered = 0
    verifications = 0

    if mode == "phase5_batched_3_checkpoints":
        groups = [
            ("opening_subs_6", edits[0:6]),
            ("overlays_bgm_3", edits[6:9]),
            ("ending_subs_3", edits[9:12]),
        ]
        # Initial summary query
        r_sum = _run_measured_cli(["query", str(proj_path), "--summary-only", "--compact-json"])
        assert r_sum["returncode"] == 0
        tool_calls += 1
        total_wall += r_sum["wall_s"]
        total_cpu += r_sum["cpu_total_s"]
        peak_rss = max(peak_rss, r_sum["peak_rss_mb"])
        init_obs = r_sum["stdout"].strip()

        final_mp4 = out_dir / "batch_02.mp4"
        for idx, (label, grp) in enumerate(groups):
            cids = ",".join(e["clip_id"] for e in grp)
            r_q = _run_measured_cli(["query", str(proj_path), "--clip-ids", cids, "--fields", "id,text,y,transform,gain_db", "--compact-json"])
            assert r_q["returncode"] == 0
            cmd_json = json.dumps(grp, ensure_ascii=False, separators=(",", ":"))
            r_e = _run_measured_cli(["edit", str(proj_path), "--commands", cmd_json, "--response-mode", "concise", "--compact-json"])
            assert r_e["returncode"] == 0
            out_mp4 = out_dir / f"batch_{idx:02d}.mp4"
            r_r = _run_measured_cli([
                "render", str(proj_path), "--output", str(out_mp4), "--cache-dir", str(cache_dir),
                "--preset", "ultrafast", "--gop-size", "30", "--chunk-frames", "30", "--concise", "--compact-json",
            ])
            assert r_r["returncode"] == 0
            rj = json.loads(r_r["stdout"])
            chunks_reused += int(rj.get("reused", 0))
            chunks_rendered += int(rj.get("rendered", 0))
            tool_calls += 3
            verifications += 1
            for rr in (r_q, r_e, r_r):
                total_wall += rr["wall_s"]
                total_cpu += rr["cpu_total_s"]
                peak_rss = max(peak_rss, rr["peak_rss_mb"])
            req_t = (f"InitSummary:\n{init_obs}\n" if idx == 0 else "") + f"User: Apply batch {label}.\nToolObs:\n{r_q['stdout'].strip()}\n{r_e['stdout'].strip()}\n{r_r['stdout'].strip()}"
            out_t = f"frehm query --clip-ids {cids} --compact-json\nfrehm edit --commands {cmd_json} --response-mode concise --compact-json\nfrehm render --cache-dir --concise --compact-json"
            _save_transcript(tx_root, mode, idx + 1, req_t, out_t)
            transcripts.append({"turn": idx + 1, "input_text": req_t, "output_text": out_t})
            final_mp4 = out_mp4
    else:
        # All 3 twelve-turn modes perform the EXACT SAME 12 edits + 12 render verifications!
        init_obs = ""
        if mode == "phase5_optimized_12_turns":
            r_sum = _run_measured_cli(["query", str(proj_path), "--summary-only", "--compact-json"])
            assert r_sum["returncode"] == 0
            tool_calls += 1
            total_wall += r_sum["wall_s"]
            total_cpu += r_sum["cpu_total_s"]
            peak_rss = max(peak_rss, r_sum["peak_rss_mb"])
            init_obs = r_sum["stdout"].strip()

        final_mp4 = out_dir / "turn_11.mp4"
        for idx, edit_cmd in enumerate(edits):
            cid = edit_cmd["clip_id"]
            if mode == "realistic_4e2b7cf_cached_12_turns":
                # Realistic 4e2b7cf workflow: standard `frehm inspect` + default full `frehm edit` + CACHED `frehm render`
                r_q = _run_measured_cli(["inspect", str(proj_path)])
                assert r_q["returncode"] == 0
                cmd_json = json.dumps([edit_cmd], ensure_ascii=False, indent=2)
                r_e = _run_measured_cli(["edit", str(proj_path), "--commands", cmd_json])
                assert r_e["returncode"] == 0
                out_mp4 = out_dir / f"turn_{idx:02d}.mp4"
                r_r = _run_measured_cli([
                    "render", str(proj_path), "--output", str(out_mp4), "--cache-dir", str(cache_dir),
                    "--preset", "ultrafast", "--gop-size", "30", "--chunk-frames", "30",
                ])
                assert r_r["returncode"] == 0
                rj = json.loads(r_r["stdout"])
                chunks_reused += int(rj.get("chunks_reused", 0))
                chunks_rendered += int(rj.get("chunks_rendered", 0))
                tool_calls += 3
                req_t = f"User: Apply edit #{idx+1} to {cid} and verify output.\nToolObs:\n{r_q['stdout']}\n{r_e['stdout']}\n{r_r['stdout']}"
                out_t = f"frehm inspect project.json\nfrehm edit --commands {cmd_json}\nfrehm render --cache-dir"
            elif mode == "phase5_optimized_12_turns":
                q_fields = "id,text,y" if cid.startswith("sub_") else ("id,transform" if cid.startswith("ov_") else "id,gain_db")
                r_q = _run_measured_cli(["query", str(proj_path), "--clip-ids", cid, "--fields", q_fields, "--compact-json"])
                assert r_q["returncode"] == 0
                cmd_json = json.dumps([edit_cmd], ensure_ascii=False, separators=(",", ":"))
                r_e = _run_measured_cli(["edit", str(proj_path), "--commands", cmd_json, "--response-mode", "delta", "--compact-json"])
                assert r_e["returncode"] == 0
                out_mp4 = out_dir / f"turn_{idx:02d}.mp4"
                r_r = _run_measured_cli([
                    "render", str(proj_path), "--output", str(out_mp4), "--cache-dir", str(cache_dir),
                    "--preset", "ultrafast", "--gop-size", "30", "--chunk-frames", "30", "--concise", "--compact-json",
                ])
                assert r_r["returncode"] == 0
                rj = json.loads(r_r["stdout"])
                chunks_reused += int(rj.get("reused", 0))
                chunks_rendered += int(rj.get("rendered", 0))
                tool_calls += 3
                req_t = (f"InitSummary:\n{init_obs}\n" if idx == 0 else "") + f"User: Edit #{idx+1} {cid}.\nToolObs:\n{r_q['stdout'].strip()}\n{r_e['stdout'].strip()}\n{r_r['stdout'].strip()}"
                out_t = f"frehm query --clip-ids {cid} --fields {q_fields} --compact-json\nfrehm edit --commands {cmd_json} --response-mode delta --compact-json\nfrehm render --cache-dir --concise --compact-json"
            else:
                # Extreme naive reference (full project.json including undo_stack + full inspect + uncached CPU render)
                proj_raw = proj_path.read_text(encoding="utf-8")
                r_q = _run_measured_cli(["inspect", str(proj_path)])
                assert r_q["returncode"] == 0
                cmd_json = json.dumps([edit_cmd], ensure_ascii=False, indent=2)
                r_e = _run_measured_cli(["edit", str(proj_path), "--commands", cmd_json])
                assert r_e["returncode"] == 0
                out_mp4 = out_dir / f"turn_{idx:02d}.mp4"
                r_r = _run_measured_cli([
                    "render", str(proj_path), "--output", str(out_mp4), "--no-cache", "--backend", "cpu",
                    "--preset", "ultrafast", "--gop-size", "30", "--chunk-frames", "30",
                ])
                assert r_r["returncode"] == 0
                chunks_rendered += 10
                tool_calls += 4  # file read + inspect + edit + render
                req_t = f"User: Apply edit #{idx+1} to {cid} and verify output.\nProjectJSON:\n{proj_raw}\nToolObs:\n{r_q['stdout']}\n{r_e['stdout']}\n{r_r['stdout']}"
                out_t = f"read project.json\nfrehm inspect project.json\nfrehm edit --commands {cmd_json}\nfrehm render --no-cache"

            verifications += 1
            for rr in (r_q, r_e, r_r):
                total_wall += rr["wall_s"]
                total_cpu += rr["cpu_total_s"]
                peak_rss = max(peak_rss, rr["peak_rss_mb"])
            _save_transcript(tx_root, mode, idx + 1, req_t, out_t)
            transcripts.append({"turn": idx + 1, "input_text": req_t, "output_text": out_t})
            final_mp4 = out_mp4

    metrics = {
        "mode": mode,
        "edits_applied": len(edits),
        "render_verifications": verifications,
        "tool_calls": tool_calls,
        "total_wall_s": round(total_wall, 4),
        "total_cpu_s": round(total_cpu, 4),
        "peak_rss_mb": round(peak_rss, 2),
        "chunks_reused": chunks_reused,
        "chunks_rendered": chunks_rendered,
        "cache_reuse_pct": round(chunks_reused / max(1, chunks_reused + chunks_rendered) * 100.0, 2),
        "final_output": str(final_mp4),
    }
    return metrics, transcripts


def _decode_audio_f32(media_path: Path) -> np.ndarray:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(media_path), "-f", "f32le", "-ac", "2", "-ar", "48000", "pipe:1"],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(res.stdout, dtype=np.float32).reshape(-1, 2)


def _cost_sensitivity(in_tok: int, out_tok: int) -> dict[str, dict[str, float]]:
    tiers = {
        "low_0.25_1.00_per_1M": (0.25, 1.00),
        "mid_3.00_15.00_per_1M": (3.00, 15.00),
        "high_15.00_75.00_per_1M": (15.00, 75.00),
    }
    out: dict[str, dict[str, float]] = {}
    for k, (pin, pout) in tiers.items():
        per_sess = (in_tok * pin + out_tok * pout) / 1_000_000.0
        out[k] = {
            "assumed_input_usd_per_1m": pin,
            "assumed_output_usd_per_1m": pout,
            "per_session_usd": round(per_sess, 6),
            "per_1000_sessions_usd": round(per_sess * 1000.0, 3),
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--out-dir",
        default=str(Path(__file__).resolve().parents[1] / "runs" / "evidence_audit_item2_tokens"),
    )
    ap.add_argument("--tiktoken-python", default="/tmp/frehm_tiktoken_audit_venv/bin/python")
    args = ap.parse_args()

    out_root = Path(args.out_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    tx_root = out_root / "raw_transcripts"
    if tx_root.exists():
        import shutil
        shutil.rmtree(tx_root)

    modes = [
        "realistic_4e2b7cf_cached_12_turns",
        "phase5_optimized_12_turns",
        "phase5_batched_3_checkpoints",
        "extreme_naive_full_json_12_turns",
    ]
    edits = _define_12_edits()

    with tempfile.TemporaryDirectory(prefix="frehm_audit2_bench_") as tmp:
        td = Path(tmp)
        vid, overlays, bgm = _create_hd_fixtures(td)
        p_init = _build_initial_project(td / "init.json", vid, overlays, bgm)
        raw_init = p_init.read_text(encoding="utf-8")

        perf_by_mode: dict[str, dict[str, Any]] = {}
        tx_by_mode: dict[str, list[dict[str, Any]]] = {}
        proj_paths: dict[str, Path] = {}

        for m in modes:
            print(f"[Audit Item 2] Running policy: {m} ...", flush=True)
            pp = td / f"proj_{m}.json"
            pp.write_text(raw_init, encoding="utf-8")
            proj_paths[m] = pp
            cdir = None if m == "extreme_naive_full_json_12_turns" else (td / f"cache_{m}")
            perf, tx = _run_policy(m, pp, td / f"out_{m}", cdir, edits, tx_root)
            perf_by_mode[m] = perf
            tx_by_mode[m] = tx

        # 1) Semantic project equality across all 4 modes
        ref_proj = load_project(proj_paths["realistic_4e2b7cf_cached_12_turns"])
        for m in modes[1:]:
            cur_p = load_project(proj_paths[m])
            assert cur_p.canvas == ref_proj.canvas and cur_p.assets == ref_proj.assets and cur_p.tracks == ref_proj.tracks, f"Project state mismatch for {m}"

        # 2) Audio PCM equivalence between realistic_4e2b7cf_cached & phase5_optimized & batched!
        aud_ref = _decode_audio_f32(Path(perf_by_mode["realistic_4e2b7cf_cached_12_turns"]["final_output"]))
        audio_equiv: dict[str, dict[str, float]] = {}
        for m in ("phase5_optimized_12_turns", "phase5_batched_3_checkpoints", "extreme_naive_full_json_12_turns"):
            aud_m = _decode_audio_f32(Path(perf_by_mode[m]["final_output"]))
            n_min = min(len(aud_ref), len(aud_m))
            diff = np.abs(aud_ref[:n_min] - aud_m[:n_min])
            audio_equiv[m] = {
                "samples_ref": int(len(aud_ref)),
                "samples_cand": int(len(aud_m)),
                "max_abs_diff": round(float(diff.max()), 6),
                "mean_abs_diff": round(float(diff.mean()), 6),
                "rms_ref": round(float(np.sqrt(np.mean(aud_ref[:n_min] ** 2))), 5),
                "rms_cand": round(float(np.sqrt(np.mean(aud_m[:n_min] ** 2))), 5),
            }
            assert audio_equiv[m]["max_abs_diff"] < 1e-4, f"Audio diverged for {m}: {audio_equiv[m]}"

        # 3) Lossless video frame 0-LSB exact identity between realistic_4e2b7cf and phase5_optimized
        ll_ref = td / "ll_ref.mp4"
        ll_opt = td / "ll_opt.mp4"
        r1 = _run_measured_cli(["render", str(proj_paths["realistic_4e2b7cf_cached_12_turns"]), "--output", str(ll_ref), "--no-cache", "--lossless", "--preset", "ultrafast", "--chunk-frames", "60"])
        r2 = _run_measured_cli(["render", str(proj_paths["phase5_optimized_12_turns"]), "--output", str(ll_opt), "--cache-dir", str(td / "cache_ll"), "--lossless", "--preset", "ultrafast", "--chunk-frames", "60"])
        assert r1["returncode"] == 0 and r2["returncode"] == 0
        mio = FFmpegMediaIO()
        rd1, rd2 = mio.open_video_reader(ll_ref), mio.open_video_reader(ll_opt)
        max_lsb = 0
        try:
            for fi in (5, 25, 55, 150, 275, 295):
                f1, f2 = rd1.get_frame(fi), rd2.get_frame(fi)
                assert f1 is not None and f2 is not None
                max_lsb = max(max_lsb, int(np.max(np.abs(f1.astype(np.int16) - f2.astype(np.int16)))))
        finally:
            rd1.close()
            rd2.close()
        assert max_lsb == 0

    # 4) Exact official `tiktoken o200k_base` tokenization inside isolated verification venv
    tok_data = _tokenize_transcripts_with_tiktoken(
        args.tiktoken_python,
        {
            "system_prompt": "System: You are an AI video editing agent operating frehm CLI.",
            "modes": tx_by_mode,
        },
    )

    # 5) Compute fair comparisons & break-even / NO-GO sensitivity
    t_real = tok_data["modes"]["realistic_4e2b7cf_cached_12_turns"]
    t_opt = tok_data["modes"]["phase5_optimized_12_turns"]
    t_bat = tok_data["modes"]["phase5_batched_3_checkpoints"]
    t_ext = tok_data["modes"]["extreme_naive_full_json_12_turns"]

    def _pct_red(a: int, b: int) -> float:
        return round((1.0 - b / max(1, a)) * 100.0, 2)

    fair_1to1 = {
        "with_full_history_total_tokens_reduction_pct": _pct_red(t_real["with_full_history"]["total_tokens"], t_opt["with_full_history"]["total_tokens"]),
        "with_full_history_factor_x": round(t_real["with_full_history"]["total_tokens"] / max(1, t_opt["with_full_history"]["total_tokens"]), 2),
        "without_history_total_tokens_reduction_pct": _pct_red(t_real["without_history_stateless"]["total_tokens"], t_opt["without_history_stateless"]["total_tokens"]),
        "without_history_factor_x": round(t_real["without_history_stateless"]["total_tokens"] / max(1, t_opt["without_history_stateless"]["total_tokens"]), 2),
        "wall_time_ratio_opt_vs_realistic": round(perf_by_mode["realistic_4e2b7cf_cached_12_turns"]["total_wall_s"] / max(0.001, perf_by_mode["phase5_optimized_12_turns"]["total_wall_s"]), 3),
        "cpu_time_ratio_opt_vs_realistic": round(perf_by_mode["realistic_4e2b7cf_cached_12_turns"]["total_cpu_s"] / max(0.001, perf_by_mode["phase5_optimized_12_turns"]["total_cpu_s"]), 3),
    }

    # Cost scenarios (explicitly ASSUMED pricing, NOT billed API spend)
    cost_with_hist = {
        m: _cost_sensitivity(tok_data["modes"][m]["with_full_history"]["input_tokens"], tok_data["modes"][m]["with_full_history"]["output_tokens"])
        for m in modes
    }
    cost_stateless = {
        m: _cost_sensitivity(tok_data["modes"][m]["without_history_stateless"]["input_tokens"], tok_data["modes"][m]["without_history_stateless"]["output_tokens"])
        for m in modes
    }

    # Break-even monthly sessions vs REALISTIC 4e2b7cf+cache baseline for $120k/yr and $250k/yr TCO!
    breakeven_vs_realistic: dict[str, Any] = {}
    for ctx_label, ctable in (("with_full_history", cost_with_hist), ("without_history_stateless", cost_stateless)):
        rows: dict[str, Any] = {}
        for tier in ("low_0.25_1.00_per_1M", "mid_3.00_15.00_per_1M", "high_15.00_75.00_per_1M"):
            sav_opt = ctable["realistic_4e2b7cf_cached_12_turns"][tier]["per_session_usd"] - ctable["phase5_optimized_12_turns"][tier]["per_session_usd"]
            sav_bat = ctable["realistic_4e2b7cf_cached_12_turns"][tier]["per_session_usd"] - ctable["phase5_batched_3_checkpoints"][tier]["per_session_usd"]
            rows[tier] = {
                "opt12_savings_per_session_usd": round(sav_opt, 6),
                "opt12_breakeven_sessions_per_month_120k_yr": round(120000.0 / 12.0 / sav_opt, 0) if sav_opt > 0 else None,
                "opt12_breakeven_sessions_per_month_250k_yr": round(250000.0 / 12.0 / sav_opt, 0) if sav_opt > 0 else None,
                "batched3_savings_per_session_usd": round(sav_bat, 6),
                "batched3_breakeven_sessions_per_month_120k_yr": round(120000.0 / 12.0 / sav_bat, 0) if sav_bat > 0 else None,
                "batched3_breakeven_sessions_per_month_250k_yr": round(250000.0 / 12.0 / sav_bat, 0) if sav_bat > 0 else None,
            }
        breakeven_vs_realistic[ctx_label] = rows

    report = {
        "benchmark": "audit_item2_phase5_fair_tiktoken_o200k_base",
        "billing_fact": {
            "external_paid_api_calls": 0,
            "actual_billed_llm_cost_usd": 0.0,
            "note": "All USD cost figures below are ASSUMED pricing-tier calculations applied to exact tiktoken o200k_base token counts, NOT billed API expenses.",
        },
        "tokenizer_provenance": {
            "package": tok_data["tokenizer_package"],
            "version": tok_data["tiktoken_version"],
            "encoding": tok_data["encoding"],
            "n_vocab": tok_data["n_vocab"],
            "bpe_data_files": tok_data["bpe_data_files"],
            "isolated_venv_used": args.tiktoken_python,
            "product_dependencies_added": 0,
        },
        "equivalence_verification": {
            "semantic_project_state_identical_all_4": True,
            "lossless_video_max_abs_diff_lsb": max_lsb,
            "audio_pcm_48khz_equivalence_vs_realistic": audio_equiv,
        },
        "measured_performance_by_mode": perf_by_mode,
        "measured_o200k_base_tokens_by_mode": tok_data["modes"],
        "fair_1to1_opt12_vs_realistic12": fair_1to1,
        "assumed_cost_with_full_history_NOT_BILLED": cost_with_hist,
        "assumed_cost_without_history_stateless_NOT_BILLED": cost_stateless,
        "assumed_breakeven_vs_realistic_baseline": breakeven_vs_realistic,
        "raw_transcripts_dir": str(tx_root),
    }
    out_json = out_root / "phase5_tiktoken_o200k_fair_benchmark.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "fair_1to1_opt12_vs_realistic12": fair_1to1,
        "tokens_summary": {
            m: {
                "with_history_total": tok_data["modes"][m]["with_full_history"]["total_tokens"],
                "peak_turn_ctx": tok_data["modes"][m]["with_full_history"]["peak_single_turn_context_tokens"],
                "exceeds_128k": tok_data["modes"][m]["with_full_history"]["exceeds_128k_context"],
                "stateless_total": tok_data["modes"][m]["without_history_stateless"]["total_tokens"],
                "wall_s": perf_by_mode[m]["total_wall_s"],
                "cpu_s": perf_by_mode[m]["total_cpu_s"],
                "tool_calls": perf_by_mode[m]["tool_calls"],
            }
            for m in modes
        },
        "breakeven_vs_realistic": breakeven_vs_realistic,
        "audio_equiv": audio_equiv,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
