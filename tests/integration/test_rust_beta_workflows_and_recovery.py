"""Section C & D integration tests for Frehm public beta workflows:
1. 5-step iterative editing on existing `demo --fast` in BOTH ASCII and Korean+space paths:
   query -> rev0 edit (price 29,000원 + badge dx=+12) -> fresh-process query -> edit (price 19,000원 only,
   preserving badge position) -> frame 115 visual/pixel verification (different price, identical badge) ->
   stale rev conflict (exit 1, FREHM_E_REVISION_CONFLICT, byte-identical project.json) ->
   undo/redo verification -> chunk cache reuse & 0-frame unchanged re-render.
2. C2 representative 10s product showcase generation + folder move portability (`validate --check-assets`)
   + C3 AI-agent safe price re-edit (auto-recovers on text-only conflict, refuses auto-retry on relative move).
3. C3 user-owned local MP4 editing script (`examples/edit_my_video.sh`) + source immutability
   + missing-media & overwrite-protection error paths.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))
SHOWCASE_SCRIPT = REPO_ROOT / "examples" / "product_showcase" / "build_product_showcase.py"
AGENT_SCRIPT = REPO_ROOT / "examples" / "agent_reedit_price.py"
EDIT_MY_VIDEO_SH = REPO_ROOT / "examples" / "edit_my_video.sh"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _run_frehm(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    return subprocess.run(
        [str(RUST_BIN), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def _extract_frame_rgb24(mp4: Path, frame_idx: int, width: int, height: int) -> np.ndarray:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    p = subprocess.run(
        [
            ff,
            "-v",
            "error",
            "-i",
            str(mp4),
            "-vf",
            f"select=eq(n\\,{frame_idx})",
            "-vframes",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-",
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    arr = np.frombuffer(p.stdout, dtype=np.uint8)
    assert arr.size == width * height * 3, f"Unexpected frame size {arr.size} for {width}x{height}"
    return arr.reshape((height, width, 3))


def _probe_streams(mp4: Path) -> dict:
    fp = shutil.which("ffprobe") or "ffprobe"
    p = subprocess.run(
        [fp, "-v", "error", "-show_streams", "-show_format", "-of", "json", str(mp4)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(p.stdout)


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
@pytest.mark.parametrize("dir_name", ["demo_ascii", "공백 한글 경로 테스트"])
def test_d3_five_step_iterative_edit_cache_and_conflict_safety(tmp_path: Path, dir_name: str) -> None:
    demo_dir = tmp_path / dir_name
    # Step 1: demo --fast + query subtitle clip ID & rev
    r_demo = _run_frehm(["demo", "--output-dir", str(demo_dir), "--fast"])
    assert r_demo.returncode == 0, r_demo.stderr
    proj = demo_dir / "project.json"
    cache_dir = demo_dir / "cache"

    q0 = json.loads(_run_frehm(["query", str(proj), "--sections", "clips", "--track-kind", "subtitle", "--compact-json"]).stdout)
    assert q0["ok"] is True
    assert q0["rev"] == 0
    price_clips = [c for c in q0["clips"] if "39,000원" in c.get("text", "")]
    assert len(price_clips) == 1
    price_id = price_clips[0]["id"]
    assert price_id == "sub_price"

    q_img0 = json.loads(_run_frehm(["query", str(proj), "--sections", "clips", "--track-kind", "image", "--compact-json"]).stdout)
    badge0 = next(c for c in q_img0["clips"] if c["id"] == "img_badge")
    badge_x0 = int(badge0["x"])
    assert badge_x0 == 496

    # Step 2: rev 0 -> edit price to 29,000원 and move badge dx=+12 -> render MP4 #1
    cmds1 = [
        {"op": "edit_subtitle", "clip_id": price_id, "text": "특가 29,000원 · 로컬 100% 처리"},
        {"op": "move_clip", "clip_id": "img_badge", "dx": 12, "dy": 0},
    ]
    e1 = _run_frehm(["edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds1, ensure_ascii=False)])
    assert e1.returncode == 0, e1.stdout
    assert json.loads(e1.stdout)["revision"] == 1

    mp4_29k = demo_dir / "out_29000.mp4"
    r1 = json.loads(
        _run_frehm(
            [
                "render",
                str(proj),
                "--output",
                str(mp4_29k),
                "--cache-dir",
                str(cache_dir),
                "--preset",
                "veryfast",
                "--crf",
                "18",
                "--chunk-frames",
                "50",
            ]
        ).stdout
    )
    assert r1["ok"] is True

    # Step 3: fresh process query -> edit price ONLY to 19,000원 -> render MP4 #2 with cache reuse
    q1 = json.loads(_run_frehm(["query", str(proj), "--sections", "clips", "--track-kind", "subtitle", "--compact-json"]).stdout)
    assert q1["rev"] == 1
    assert any("29,000원" in c.get("text", "") for c in q1["clips"])

    q_img1 = json.loads(_run_frehm(["query", str(proj), "--sections", "clips", "--track-kind", "image", "--compact-json"]).stdout)
    badge_x1 = int(next(c for c in q_img1["clips"] if c["id"] == "img_badge")["x"])
    assert badge_x1 == 508

    cmds2 = [{"op": "edit_subtitle", "clip_id": price_id, "text": "주말특가 19,000원 · 로컬 100% 처리"}]
    e2 = _run_frehm(["edit", str(proj), "--expected-revision", "1", "--commands", json.dumps(cmds2, ensure_ascii=False)])
    assert e2.returncode == 0, e2.stdout
    assert json.loads(e2.stdout)["revision"] == 2

    q_img2 = json.loads(_run_frehm(["query", str(proj), "--sections", "clips", "--track-kind", "image", "--compact-json"]).stdout)
    badge_x2 = int(next(c for c in q_img2["clips"] if c["id"] == "img_badge")["x"])
    assert badge_x2 == 508  # non-target badge preserved

    mp4_19k = demo_dir / "out_19000.mp4"
    r2 = json.loads(
        _run_frehm(
            [
                "render",
                str(proj),
                "--output",
                str(mp4_19k),
                "--cache-dir",
                str(cache_dir),
                "--preset",
                "veryfast",
                "--crf",
                "18",
                "--chunk-frames",
                "50",
            ]
        ).stdout
    )
    assert r2["ok"] is True
    assert r2["chunks_reused"] >= 2, f"Expected partial chunk reuse, got {r2}"

    # Verify video+audio streams, duration, and frame 115 price change vs identical badge region
    for mp4 in (mp4_29k, mp4_19k):
        info = _probe_streams(mp4)
        codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
        assert codecs.get("video") == "h264"
        assert codecs.get("audio") == "aac"
        dur = float(info["format"]["duration"])
        assert 8.0 <= dur <= 8.6

    f115_29k = _extract_frame_rgb24(mp4_29k, 115, 640, 360)
    f115_19k = _extract_frame_rgb24(mp4_19k, 115, 640, 360)
    # Top badge band (y in [0..80]) must remain nearly identical (same badge x=508, H.264 intra diff small)
    badge_mae = float(np.abs(f115_29k[:80, :, :].astype(np.int32) - f115_19k[:80, :, :].astype(np.int32)).mean())
    # Bottom subtitle band (y in [270..340]) must clearly differ (29,000원 vs 19,000원)
    price_diff_pixels = int(np.sum(np.abs(f115_29k[270:340, :, :].astype(np.int32) - f115_19k[270:340, :, :].astype(np.int32)) > 20))
    assert badge_mae < 1.5, f"Badge region unexpectedly shifted: mae={badge_mae}"
    assert price_diff_pixels > 150, f"Price subtitle region did not change at frame 115: diff_px={price_diff_pixels}"

    # Step 4: stale expected-revision=1 -> exit code 1, FREHM_E_REVISION_CONFLICT, byte-identical project.json
    proj_bytes_before = proj.read_bytes()
    e_stale = _run_frehm(["edit", str(proj), "--expected-revision", "1", "--commands", json.dumps(cmds2, ensure_ascii=False)])
    assert e_stale.returncode == 1
    assert json.loads(e_stale.stdout)["error"]["code"] == "FREHM_E_REVISION_CONFLICT"
    assert proj.read_bytes() == proj_bytes_before

    # Undo -> 29,000원, Redo -> 19,000원
    assert _run_frehm(["undo", str(proj)]).returncode == 0
    q_undo = json.loads(_run_frehm(["query", str(proj), "--sections", "clips", "--track-kind", "subtitle", "--compact-json"]).stdout)
    assert any("29,000원" in c.get("text", "") for c in q_undo["clips"])

    assert _run_frehm(["redo", str(proj)]).returncode == 0
    q_redo = json.loads(_run_frehm(["query", str(proj), "--sections", "clips", "--track-kind", "subtitle", "--compact-json"]).stdout)
    assert any("19,000원" in c.get("text", "") for c in q_redo["clips"])

    # Step 5: Unchanged state re-render -> 0 chunks / 0 frames re-rendered
    mp4_cached = demo_dir / "out_19000_cached.mp4"
    r_zero = json.loads(
        _run_frehm(
            [
                "render",
                str(proj),
                "--output",
                str(mp4_cached),
                "--cache-dir",
                str(cache_dir),
                "--preset",
                "veryfast",
                "--crf",
                "18",
                "--chunk-frames",
                "50",
            ]
        ).stdout
    )
    assert r_zero["ok"] is True
    assert r_zero["chunks_rendered"] == 0
    assert r_zero["chunks_reused"] == 5


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_c2_c3_product_showcase_portability_and_agent_reedit(tmp_path: Path) -> None:
    showcase_dir = tmp_path / "상품 예제 원본"
    res = subprocess.run(
        [sys.executable, str(SHOWCASE_SCRIPT), "--frehm-bin", str(RUST_BIN), "--output-dir", str(showcase_dir)],
        capture_output=True,
        text=True,
        check=True,
        timeout=180,
    )
    info = json.loads(res.stdout)
    assert info["ok"] is True
    assert info["duration_frames"] == 300
    assert info["after_chunks_reused"] >= 2
    assert (showcase_dir / "before_39000.mp4").is_file()
    assert (showcase_dir / "after_29000.mp4").is_file()
    assert (showcase_dir / "preview_full_before.png").is_file()
    assert (showcase_dir / "preview_half_before.png").is_file()

    # Move entire showcase directory to a new Korean+space location -> validate --check-assets must still PASS
    moved_dir = tmp_path / "이동된 상품 폴더"
    shutil.move(str(showcase_dir), str(moved_dir))
    moved_proj = moved_dir / "project.json"
    val = json.loads(_run_frehm(["validate", str(moved_proj), "--check-assets"]).stdout)
    assert val["ok"] is True

    # Agent safe re-edit with simulated stale rev (text-only): recovers cleanly after re-querying rev
    out_19k = moved_dir / "agent_19000.mp4"
    r_ag = subprocess.run(
        [
            sys.executable,
            str(AGENT_SCRIPT),
            str(moved_proj),
            "--frehm-bin",
            str(RUST_BIN),
            "--match",
            "원",
            "--new-text",
            "주말특가 19,000원 · 오늘 무료배송",
            "--cache-dir",
            str(moved_dir / "cache"),
            "--output",
            str(out_19k),
            "--simulate-stale-rev",
            "999",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    ag_json = json.loads(r_ag.stdout)
    assert ag_json["ok"] is True
    assert ag_json["discovered_clip_id"] == "sub_price"
    assert ag_json["conflict_recovered"] is True
    assert ag_json["attempts"] == 2
    assert out_19k.is_file()

    # Agent safety rule: when a relative move is included, conflict MUST NOT be auto-retried!
    proj_before = moved_proj.read_bytes()
    r_ag_mv = subprocess.run(
        [
            sys.executable,
            str(AGENT_SCRIPT),
            str(moved_proj),
            "--frehm-bin",
            str(RUST_BIN),
            "--match",
            "원",
            "--new-text",
            "충돌 테스트 9,900원",
            "--move-clip-id",
            "img_badge",
            "--move-dx",
            "10",
            "--simulate-stale-rev",
            "999",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r_ag_mv.returncode == 1
    ag_mv = json.loads(r_ag_mv.stdout)
    assert ag_mv["ok"] is False
    assert ag_mv["error_code"] == "FREHM_E_REVISION_CONFLICT"
    assert ag_mv["refused_relative_move_retry"] is True
    assert ag_mv["attempts"] == 1
    assert moved_proj.read_bytes() == proj_before


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup3_agent_reedit_blocks_colleague_overwrite_and_allows_unrelated_retry(tmp_path: Path) -> None:
    """Reproduce real concurrent edit between `frehm query` and `frehm edit`:
    1. Colleague modifies the SAME target subtitle (`sub_price`) to '동료가 확정한 25,000원'
       (which still matches `match_text='원'`). Auto-retry MUST refuse to overwrite and preserve
       the colleague's edit byte-for-byte.
    2. Colleague modifies `sub_price` so `match_text='원'` matches 0 clips (or 2 clips). Auto-retry
       MUST refuse to overwrite and preserve the colleague's edit.
    3. Colleague modifies an UNRELATED subtitle (`sub_card_header`), leaving `sub_price` ID and
       original text unchanged. Text-only auto-retry succeeds cleanly preserving both edits.
    4. Colleague modifies an UNRELATED subtitle while agent batch includes a relative move
       (`dx=10`). Auto-retry MUST still be refused (`FREHM_E_REVISION_CONFLICT`).
    """
    sys.path.insert(0, str(REPO_ROOT / "examples"))
    import agent_reedit_price as arp  # noqa: E402

    base_showcase = tmp_path / "base_showcase"
    subprocess.run(
        [sys.executable, str(SHOWCASE_SCRIPT), "--frehm-bin", str(RUST_BIN), "--output-dir", str(base_showcase)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )

    # Case 1: Colleague edits the SAME target subtitle (`sub_price`) between query and edit
    case1_dir = tmp_path / "case1_same_clip"
    shutil.copytree(base_showcase, case1_dir)
    proj1 = case1_dir / "project.json"
    colleague_bytes_1: list[bytes] = []

    def colleague_edit_same_clip() -> None:
        r = _run_frehm(
            [
                "edit", str(proj1), "--expected-revision", "3",
                "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_price", "text": "동료가 확정한 25,000원"}], ensure_ascii=False),
            ]
        )
        assert r.returncode == 0, r.stdout
        colleague_bytes_1.append(proj1.read_bytes())

    res1 = arp.agent_reedit_price(
        frehm_bin=str(RUST_BIN),
        project=proj1,
        match_text="원",
        new_text="주말특가 19,000원 · 오늘 무료배송",
        max_conflict_retries=1,
        before_first_edit_hook=colleague_edit_same_clip,
    )
    assert res1["ok"] is False, f"Lost update! Overwrote colleague edit: {res1}"
    assert res1["error_code"] == "FREHM_E_CONCURRENT_TARGET_CHANGED"
    assert proj1.read_bytes() == colleague_bytes_1[0]
    q1 = json.loads(_run_frehm(["query", str(proj1), "--sections", "clips", "--track-kind", "subtitle", "--compact-json"]).stdout)
    assert q1["rev"] == 4
    assert any(c["id"] == "sub_price" and c["text"] == "동료가 확정한 25,000원" for c in q1["clips"])

    # Case 2: Colleague edits `sub_price` so `match_text='원'` now matches 0 clips
    case2_dir = tmp_path / "case2_zero_matches"
    shutil.copytree(base_showcase, case2_dir)
    proj2 = case2_dir / "project.json"
    colleague_bytes_2: list[bytes] = []

    def colleague_removes_match_token() -> None:
        r = _run_frehm(
            [
                "edit", str(proj2), "--expected-revision", "3",
                "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_price", "text": "USD 25 Special"}], ensure_ascii=False),
            ]
        )
        assert r.returncode == 0, r.stdout
        colleague_bytes_2.append(proj2.read_bytes())

    res2 = arp.agent_reedit_price(
        frehm_bin=str(RUST_BIN),
        project=proj2,
        match_text="원",
        new_text="주말특가 19,000원",
        max_conflict_retries=1,
        before_first_edit_hook=colleague_removes_match_token,
    )
    assert res2["ok"] is False
    assert res2["error_code"] == "FREHM_E_CONCURRENT_TARGET_CHANGED"
    assert proj2.read_bytes() == colleague_bytes_2[0]

    # Case 2b: Colleague edits another clip to also contain '원' (now 2 matches) -> refuse retry!
    case2b_dir = tmp_path / "case2b_multi_matches"
    shutil.copytree(base_showcase, case2b_dir)
    proj2b = case2b_dir / "project.json"
    colleague_bytes_2b: list[bytes] = []

    def colleague_creates_second_match() -> None:
        r = _run_frehm(
            [
                "edit", str(proj2b), "--expected-revision", "3",
                "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_card_header", "text": "할인가 10,000원 추가"}], ensure_ascii=False),
            ]
        )
        assert r.returncode == 0, r.stdout
        colleague_bytes_2b.append(proj2b.read_bytes())

    res2b = arp.agent_reedit_price(
        frehm_bin=str(RUST_BIN),
        project=proj2b,
        match_text="원",
        new_text="주말특가 19,000원",
        max_conflict_retries=1,
        before_first_edit_hook=colleague_creates_second_match,
    )
    assert res2b["ok"] is False
    assert res2b["error_code"] == "FREHM_E_CONCURRENT_TARGET_CHANGED"
    assert res2b["reason"] == "match_count_changed"
    assert proj2b.read_bytes() == colleague_bytes_2b[0]

    # Case 3: Colleague edits an UNRELATED subtitle (`sub_card_header`); target `sub_price` is unchanged -> retry succeeds!
    case3_dir = tmp_path / "case3_unrelated_clip"
    shutil.copytree(base_showcase, case3_dir)
    proj3 = case3_dir / "project.json"

    def colleague_edits_unrelated() -> None:
        r = _run_frehm(
            [
                "edit", str(proj3), "--expected-revision", "3",
                "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_card_header", "text": "스탠드 프로 주요 특징"}], ensure_ascii=False),
            ]
        )
        assert r.returncode == 0, r.stdout

    res3 = arp.agent_reedit_price(
        frehm_bin=str(RUST_BIN),
        project=proj3,
        match_text="원",
        new_text="주말특가 19,000원 · 오늘 무료배송",
        max_conflict_retries=1,
        before_first_edit_hook=colleague_edits_unrelated,
    )
    assert res3["ok"] is True, res3
    assert res3["conflict_recovered"] is True
    assert res3["attempts"] == 2
    q3 = json.loads(_run_frehm(["query", str(proj3), "--sections", "clips", "--track-kind", "subtitle", "--compact-json"]).stdout)
    assert q3["rev"] == 5
    # Both colleague's unrelated edit AND agent's price edit are preserved
    assert any(c["id"] == "sub_card_header" and c["text"] == "스탠드 프로 주요 특징" for c in q3["clips"])
    assert any(c["id"] == "sub_price" and c["text"] == "주말특가 19,000원 · 오늘 무료배송" for c in q3["clips"])

    # Case 4: Unrelated edit + agent relative move -> MUST still refuse auto-retry!
    case4_dir = tmp_path / "case4_relative_move"
    shutil.copytree(base_showcase, case4_dir)
    proj4 = case4_dir / "project.json"
    colleague_bytes_4: list[bytes] = []

    def colleague_edits_unrelated_for_move() -> None:
        r = _run_frehm(
            [
                "edit", str(proj4), "--expected-revision", "3",
                "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_card_header", "text": "동료 헤더 변경"}], ensure_ascii=False),
            ]
        )
        assert r.returncode == 0, r.stdout
        colleague_bytes_4.append(proj4.read_bytes())

    res4 = arp.agent_reedit_price(
        frehm_bin=str(RUST_BIN),
        project=proj4,
        match_text="원",
        new_text="주말특가 19,000원",
        move_clip_id="img_badge",
        move_dx=10,
        max_conflict_retries=1,
        before_first_edit_hook=colleague_edits_unrelated_for_move,
    )
    assert res4["ok"] is False
    assert res4["error_code"] == "FREHM_E_REVISION_CONFLICT"
    assert res4["refused_relative_move_retry"] is True
    assert res4["attempts"] == 1
    assert proj4.read_bytes() == colleague_bytes_4[0]


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_c3_d4_user_video_edit_immutability_missing_media_and_overwrite_guards(tmp_path: Path) -> None:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    user_mp4 = tmp_path / "내 원본 영상.mp4"
    user_bgm = tmp_path / "내 배경음.wav"
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", str(user_mp4),
        ],
        check=True,
        timeout=60,
    )
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=5",
            "-ac", "2", "-c:a", "pcm_s16le", str(user_bgm),
        ],
        check=True,
        timeout=30,
    )
    orig_mp4_sha = _sha256_file(user_mp4)
    orig_bgm_sha = _sha256_file(user_bgm)

    out_dir = tmp_path / "user_edit_out"
    env = os.environ.copy()
    env["FREHM_BIN"] = str(RUST_BIN)
    r_sh = subprocess.run(
        [str(EDIT_MY_VIDEO_SH), str(user_mp4), str(user_bgm), str(out_dir)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert r_sh.returncode == 0, f"{r_sh.stdout}\n{r_sh.stderr}"
    assert (out_dir / "my_final.mp4").is_file()
    assert (out_dir / "preview_f30.png").is_file()
    # Original user media MUST remain byte-identical
    assert _sha256_file(user_mp4) == orig_mp4_sha
    assert _sha256_file(user_bgm) == orig_bgm_sha

    info = _probe_streams(out_dir / "my_final.mp4")
    codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
    assert codecs.get("video") == "h264" and codecs.get("audio") == "aac"
    assert 3.8 <= float(info["format"]["duration"]) <= 4.3

    # Overwrite protection: init without --force refuses existing project; render refuses overwriting source media
    proj = out_dir / "project.json"
    r_init_dup = _run_frehm(["init", str(proj)])
    assert r_init_dup.returncode == 2
    assert json.loads(r_init_dup.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    r_ow_src = _run_frehm(["render", str(proj), "--output", str(user_mp4)])
    assert r_ow_src.returncode == 2
    assert json.loads(r_ow_src.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
    assert _sha256_file(user_mp4) == orig_mp4_sha

    # Missing media: removing referenced media fails validate --check-assets & render cleanly
    user_mp4.unlink()
    r_val_miss = _run_frehm(["validate", str(proj), "--check-assets"])
    assert r_val_miss.returncode != 0
    val_miss = json.loads(r_val_miss.stdout)
    assert val_miss["ok"] is False

    r_ren_miss = _run_frehm(["render", str(proj), "--output", str(out_dir / "should_fail.mp4")])
    assert r_ren_miss.returncode != 0
    assert not (out_dir / "should_fail.mp4").exists()
