"""Follow-up 2 E2E regression test: Downloaded release files ONLY first-edit experience.

Simulates a brand-new user who ONLY downloaded the release files (`frehm-v0.1.0-beta.1-*.tar.gz`,
`frehm-v0.1.0-beta.1-product-showcase.tar.gz`, `install.sh`, `BUILD_MANIFEST.json`, `SHA256SUMS`)
into a Korean+space download directory with:
- Separate Korean+space `HOME`
- `install.sh` execute bit stripped (`0644`, plain browser download)
- Minimal PATH containing ONLY `$HOME/.local/frehm/bin`, symlinks to `ffmpeg`/`ffprobe`, `/usr/bin`, `/bin`
  (ZERO Rust, ZERO Python, ZERO git repo, ZERO `jq`)

Verifies end-to-end:
1. Checksum verification (`shasum -a 256 -c SHA256SUMS`) BEFORE executing `install.sh`.
2. Safe install via `sh ./install.sh`, `--version`, `backends`.
3. Built-in demo (`demo --fast` -> `validate` -> `query` -> `edit` -> `preview` -> `render` ->
   second price edit -> partial cache reuse -> unchanged 0-chunk re-render).
4. Downloaded showcase extraction, before/after MP4 validation, moving folder to a new Korean+space
   location, `validate --check-assets`, re-edit (`rev 3` -> `19,000원`), H.264/AAC stream & duration
   & frame-150 pixel change check, cache reuse, and another-user conflict overwrite protection.
5. Editing user's own local MP4 (4s cut + split + Hangul subtitle + BGM) using ONLY `frehm` CLI
   with verified input file immutability.
6. Safe uninstall via `sh ./install.sh --uninstall` preserving user projects and files.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_beta_release.py"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _extract_frame_rgb24(mp4: Path, frame_idx: int, width: int, height: int) -> np.ndarray:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    p = subprocess.run(
        [
            ff, "-v", "error", "-i", str(mp4),
            "-vf", f"select=eq(n\\,{frame_idx})",
            "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ],
        capture_output=True,
        check=True,
        timeout=60,
    )
    arr = np.frombuffer(p.stdout, dtype=np.uint8)
    assert arr.size == width * height * 3
    return arr.reshape((height, width, 3))


def _make_download_only_env(tmp_path: Path, home_dir: Path) -> dict[str, str]:
    media_bin = tmp_path / "media_only_bin"
    media_bin.mkdir(exist_ok=True)
    for tool in ("ffmpeg", "ffprobe"):
        src = shutil.which(tool)
        assert src, f"Missing {tool}"
        dst = media_bin / tool
        if not dst.exists():
            os.symlink(src, dst)
    tmpd = tmp_path / "isolated_tmp"
    tmpd.mkdir(exist_ok=True)
    prefix_bin = home_dir / ".local" / "frehm" / "bin"
    return {
        "PATH": f"{prefix_bin}:{media_bin}:/usr/bin:/bin",
        "HOME": str(home_dir),
        "TMPDIR": str(tmpd),
        "LANG": "en_US.UTF-8",
    }


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup2_downloaded_files_only_full_user_journey(tmp_path: Path) -> None:
    # Step 0: Package release + same-release product showcase using --include-showcase
    staged_rel = tmp_path / "staged_release"
    pkg_res = subprocess.run(
        [
            sys.executable,
            str(BUILD_SCRIPT),
            "--prebuilt-bin",
            str(RUST_BIN),
            "--include-showcase",
            "--out-dir",
            str(staged_rel),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=180,
    )
    manifest = json.loads(pkg_res.stdout)
    tar_name = manifest["tarball_name"]
    show_tar_name = manifest["showcase_tarball_name"]
    expected_os = platform.system()
    expected_arch = platform.machine()

    # Copy ONLY the downloaded release files into a Korean+space directory & strip +x from install.sh
    dl_dir = tmp_path / "다운로드 베타 폴더"
    dl_dir.mkdir()
    for fname in (tar_name, show_tar_name, "install.sh", "BUILD_MANIFEST.json", "SHA256SUMS"):
        shutil.copy2(staged_rel / fname, dl_dir / fname)
    os.chmod(dl_dir / "install.sh", 0o644)  # plain download without execute bit!

    home_dir = tmp_path / "새 사용자 홈"
    home_dir.mkdir()
    env = _make_download_only_env(tmp_path, home_dir)

    def run_sh(cmd: str, *, cwd: Path = dl_dir, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", "-eu", "-c", cmd],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=check,
            timeout=180,
        )

    # 1) Verify SHA256SUMS BEFORE running install.sh, then install via `sh ./install.sh`
    run_sh("shasum -a 256 -c SHA256SUMS")
    run_sh(
        f'sh ./install.sh --prefix "$HOME/.local/frehm" --tarball "./{tar_name}" '
        f'--checksums ./SHA256SUMS --expected-os "{expected_os}" --expected-arch "{expected_arch}"'
    )
    assert run_sh("frehm --version").stdout.strip() == "frehm 0.1.0-beta.1"
    assert json.loads(run_sh("frehm backends").stdout)["ok"] is True

    # 2) Built-in Demo path (zero Python/Rust/repo/jq): demo -> validate -> query -> edit -> preview -> render -> re-edit -> cache reuse
    run_sh("frehm demo --output-dir ./frehm_demo --fast")
    assert json.loads(run_sh("frehm validate ./frehm_demo/project.json --check-assets").stdout)["ok"] is True
    q_demo0 = json.loads(run_sh("frehm query ./frehm_demo/project.json --sections clips --track-kind subtitle --compact-json").stdout)
    assert q_demo0["rev"] == 0

    run_sh(
        """frehm edit ./frehm_demo/project.json --expected-revision 0 \
        --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"특가 29,000원 · 로컬 100% 처리"},{"op":"move_clip","clip_id":"img_badge","dx":12,"dy":0}]'"""
    )
    run_sh("frehm preview ./frehm_demo/project.json --frame 115 --output ./frehm_demo/check_f115.png")
    assert (dl_dir / "frehm_demo" / "check_f115.png").is_file()
    r_d1 = json.loads(
        run_sh(
            "frehm render ./frehm_demo/project.json --cache-dir ./frehm_demo/cache "
            "--preset veryfast --crf 18 --chunk-frames 50 --output ./frehm_demo/demo_29000.mp4"
        ).stdout
    )
    assert r_d1["ok"] is True

    run_sh(
        """frehm edit ./frehm_demo/project.json --expected-revision 1 \
        --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'"""
    )
    r_d2 = json.loads(
        run_sh(
            "frehm render ./frehm_demo/project.json --cache-dir ./frehm_demo/cache "
            "--preset veryfast --crf 18 --chunk-frames 50 --output ./frehm_demo/demo_19000.mp4"
        ).stdout
    )
    assert r_d2["ok"] is True and r_d2["chunks_reused"] >= 2
    r_d3 = json.loads(
        run_sh(
            "frehm render ./frehm_demo/project.json --cache-dir ./frehm_demo/cache "
            "--preset veryfast --crf 18 --chunk-frames 50 --output ./frehm_demo/demo_19000_again.mp4"
        ).stdout
    )
    assert r_d3["ok"] is True and r_d3["chunks_rendered"] == 0 and r_d3["chunks_reused"] == 5

    # 3) Downloaded Showcase bundle: extract -> verify before/after MP4 -> move -> validate -> re-edit -> conflict guard
    run_sh(f'tar -xzf "./{show_tar_name}"')
    show_orig = dl_dir / f"frehm-{manifest['tag']}-product-showcase"
    for mp4_name in ("before_39000.mp4", "after_29000.mp4"):
        info = _probe_streams(show_orig / mp4_name)
        codecs = {s["codec_type"]: s["codec_name"] for s in info["streams"]}
        assert codecs.get("video") == "h264" and codecs.get("audio") == "aac"
        assert 9.8 <= float(info["format"]["duration"]) <= 10.3

    moved_show = dl_dir / "이동한 상품 예제 폴더"
    run_sh(f'mv "{show_orig}" "{moved_show}"')
    assert json.loads(run_sh(f'frehm validate "{moved_show}/project.json" --check-assets').stdout)["ok"] is True

    q_sh0 = json.loads(run_sh(f'frehm query "{moved_show}/project.json" --sections clips --track-kind subtitle --compact-json').stdout)
    assert q_sh0["rev"] == 3
    assert any(c["id"] == "sub_price" and "39,000원" in c["text"] for c in q_sh0["clips"])

    run_sh(
        f'frehm edit "{moved_show}/project.json" --expected-revision 3 '
        """--commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 오늘 무료배송"}]'"""
    )
    r_sh1 = json.loads(
        run_sh(
            f'frehm render "{moved_show}/project.json" --cache-dir "{moved_show}/cache" '
            f'--preset veryfast --crf 18 --chunk-frames 50 --output "{moved_show}/after_19000.mp4"'
        ).stdout
    )
    assert r_sh1["ok"] is True
    r_sh2 = json.loads(
        run_sh(
            f'frehm render "{moved_show}/project.json" --cache-dir "{moved_show}/cache" '
            f'--preset veryfast --crf 18 --chunk-frames 50 --output "{moved_show}/after_19000_cached.mp4"'
        ).stdout
    )
    assert r_sh2["ok"] is True and r_sh2["chunks_rendered"] == 0 and r_sh2["chunks_reused"] == 6

    # Check streams, duration, and frame-150 price band change vs before_39000.mp4
    info_19k = _probe_streams(moved_show / "after_19000.mp4")
    codecs_19k = {s["codec_type"]: s["codec_name"] for s in info_19k["streams"]}
    assert codecs_19k.get("video") == "h264" and codecs_19k.get("audio") == "aac"
    assert 9.8 <= float(info_19k["format"]["duration"]) <= 10.3
    f_before = _extract_frame_rgb24(moved_show / "before_39000.mp4", 150, 1280, 720)
    f_19k = _extract_frame_rgb24(moved_show / "after_19000.mp4", 150, 1280, 720)
    price_band_diff = int(np.sum(np.abs(f_before[540:660, :, :].astype(np.int32) - f_19k[540:660, :, :].astype(np.int32)) > 20))
    assert price_band_diff > 500

    # Concurrent / another-user conflict protection: User B commits rev 4 -> 5, User A's stale rev 4 MUST NOT overwrite User B!
    run_sh(
        f'frehm edit "{moved_show}/project.json" --expected-revision 4 '
        """--commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"다른 사용자 확정가 25,000원"}]'"""
    )
    proj_bytes_after_user_b = (moved_show / "project.json").read_bytes()
    r_conflict = run_sh(
        f'frehm edit "{moved_show}/project.json" --expected-revision 4 '
        """--commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"덮어쓰기 시도 9,900원"}]'""",
        check=False,
    )
    assert r_conflict.returncode == 1
    assert json.loads(r_conflict.stdout)["error"]["code"] == "FREHM_E_REVISION_CONFLICT"
    assert (moved_show / "project.json").read_bytes() == proj_bytes_after_user_b
    q_after_conflict = json.loads(run_sh(f'frehm query "{moved_show}/project.json" --sections clips --track-kind subtitle --compact-json').stdout)
    assert any(c["id"] == "sub_price" and "25,000원" in c["text"] for c in q_after_conflict["clips"])

    # 4) User's own MP4 (4s cut + split + Hangul subtitle + BGM) using pure `frehm` CLI (no Python/repo!)
    user_media = tmp_path / "내 영상 원본"
    user_media.mkdir()
    my_clip = user_media / "my_clip.mp4"
    my_bgm = user_media / "my_bgm.wav"
    ff = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", str(my_clip),
        ],
        check=True,
    )
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=5",
            "-ac", "2", "-c:a", "pcm_s16le", str(my_bgm),
        ],
        check=True,
    )
    orig_clip_sha = _sha256_file(my_clip)
    orig_bgm_sha = _sha256_file(my_bgm)

    my_edit_dir = dl_dir / "내 첫 편집"
    my_edit_dir.mkdir()
    run_sh(f'frehm inspect "{my_clip}"')
    run_sh(f'frehm init "{my_edit_dir}/my_edit.json" --project-id my-first-edit --width 1280 --height 720 --fps 30/1')
    cmds_json = json.dumps(
        [
            {"op": "add_asset", "id": "src_v", "kind": "video", "path": str(my_clip)},
            {"op": "add_asset", "id": "src_bgm", "kind": "audio", "path": str(my_bgm)},
            {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "t0", "kind": "subtitle", "z_index": 5},
            {"op": "add_track", "id": "a0", "kind": "audio", "z_index": 0},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "c1", "asset_id": "src_v", "timeline_start": [0, 1], "duration": [4, 1], "source_in": [0, 1], "source_out": [4, 1], "fade_in_frames": 8, "fade_out_frames": 8}},
            {"op": "split_clip", "clip_id": "c1", "at_timeline_frame": [2, 1], "new_clip_id": "c2"},
            {"op": "add_subtitle", "track_id": "t0", "clip": {"id": "sub1", "text": "내가 직접 편집한 로컬 영상", "timeline_start": [0, 1], "duration": [4, 1], "x": 640, "y": 620, "anchor": "center", "align": "center", "font_size": 34}},
            {"op": "add_audio", "track_id": "a0", "clip": {"id": "bgm1", "asset_id": "src_bgm", "timeline_start": [0, 1], "duration": [4, 1], "gain_db": -12.0, "fade_in_ms": 200, "fade_out_ms": 300}},
        ],
        ensure_ascii=False,
    )
    subprocess.run(
        [str(home_dir / ".local" / "frehm" / "bin" / "frehm"), "edit", str(my_edit_dir / "my_edit.json"), "--expected-revision", "0", "--commands", cmds_json],
        cwd=str(my_edit_dir),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    run_sh(f'frehm preview "{my_edit_dir}/my_edit.json" --frame 30 --output "{my_edit_dir}/my_preview.png"')
    run_sh(f'frehm render "{my_edit_dir}/my_edit.json" --cache-dir "{my_edit_dir}/.cache" --output "{my_edit_dir}/my_final.mp4"')

    assert (my_edit_dir / "my_preview.png").is_file()
    info_my = _probe_streams(my_edit_dir / "my_final.mp4")
    codecs_my = {s["codec_type"]: s["codec_name"] for s in info_my["streams"]}
    assert codecs_my.get("video") == "h264" and codecs_my.get("audio") == "aac"
    assert 3.8 <= float(info_my["format"]["duration"]) <= 4.3
    # Source media untouched
    assert _sha256_file(my_clip) == orig_clip_sha
    assert _sha256_file(my_bgm) == orig_bgm_sha

    # 5) Safe uninstall via `sh ./install.sh --uninstall` preserves all user projects
    run_sh('sh ./install.sh --prefix "$HOME/.local/frehm" --uninstall')
    assert not (home_dir / ".local" / "frehm" / "bin" / "frehm").exists()
    assert (dl_dir / "frehm_demo" / "demo_19000.mp4").is_file()
    assert (moved_show / "after_19000.mp4").is_file()
    assert (my_edit_dir / "my_final.mp4").is_file()


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
@pytest.mark.parametrize("include_step2", [True, False])
def test_followup4_second_mac_rehearsal_doc_with_and_without_optional_step2(
    tmp_path: Path, include_step2: bool
) -> None:
    """Verify docs/public_beta_second_mac_rehearsal.md works safely in a clean shell
    BOTH when optional Step 2 is included AND when optional Step 2 is completely skipped,
    never references an unset TMP_PREFIX, and preserves outputs/projects after uninstall.
    """
    doc = (REPO_ROOT / "docs" / "public_beta_second_mac_rehearsal.md").read_text(encoding="utf-8")
    # Guard against regression back to destructive unconditional `rm -rf "$TMP_PREFIX"`
    assert 'rm -rf "$TMP_PREFIX"' not in doc

    staged_rel = tmp_path / "staged"
    pkg_res = subprocess.run(
        [
            sys.executable, str(BUILD_SCRIPT),
            "--prebuilt-bin", str(RUST_BIN),
            "--include-showcase",
            "--out-dir", str(staged_rel),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True, text=True, check=True, timeout=180,
    )
    manifest = json.loads(pkg_res.stdout)
    tar_name = manifest["tarball_name"]
    show_tar_name = manifest["showcase_tarball_name"]

    dl_dir = tmp_path / "dl_rehearsal"
    dl_dir.mkdir()
    for fname in (tar_name, show_tar_name, "install.sh", "BUILD_MANIFEST.json", "SHA256SUMS"):
        shutil.copy2(staged_rel / fname, dl_dir / fname)
    os.chmod(dl_dir / "install.sh", 0o644)

    media_bin = tmp_path / "media_bin"
    media_bin.mkdir()
    for tool in ("ffmpeg", "ffprobe"):
        os.symlink(shutil.which(tool), media_bin / tool)
    home = tmp_path / "clean_home"
    tmpd = tmp_path / "clean_tmp"
    home.mkdir()
    tmpd.mkdir()
    clean_env = {
        "PATH": f"{media_bin}:/usr/bin:/bin",
        "HOME": str(home),
        "TMPDIR": str(tmpd),
        "LANG": "en_US.UTF-8",
    }

    # Verify tampered checksum aborts BEFORE install
    tampered_dl = tmp_path / "tampered_dl"
    shutil.copytree(dl_dir, tampered_dl)
    (tampered_dl / "install.sh").write_bytes((tampered_dl / "install.sh").read_bytes() + b"\n#bad\n")
    r_cs_fail = subprocess.run(
        [
            "/bin/sh", "-eu", "-c",
            'shasum -a 256 -c SHA256SUMS && sh ./install.sh --prefix "$TMPDIR/never_created" --tarball "./'
            + tar_name + '" --checksums ./SHA256SUMS',
        ],
        cwd=str(tampered_dl), env=clean_env, capture_output=True, text=True,
    )
    assert r_cs_fail.returncode != 0
    assert not (tmpd / "never_created").exists()

    # Run Step 1 -> (optional Step 2) -> Step 3 -> Step 4 -> Step 5 with `set -eu` (strict unbound-var check!)
    step2_snippet = (
        'if env -i PATH="/usr/bin:/bin" HOME="$TMP_PREFIX/home" TMPDIR="$TMP_PREFIX/tmp" '
        f'sh ./install.sh --prefix "$TMP_PREFIX/frehm" --tarball "./{tar_name}" --checksums ./SHA256SUMS; then '
        'echo "expected failure" >&2; exit 1; fi\n'
        'test ! -e "$TMP_PREFIX/frehm"\n'
        if include_step2
        else ""
    )
    script = (
        "set -eu\n"
        # Step 1 (mandatory): create dedicated TMP_PREFIX safely & verify checksums
        'TMP_PREFIX="$(mktemp -d "${TMPDIR:-/tmp}/frehm_2nd_mac_XXXXXX")"\n'
        'test -n "$TMP_PREFIX" && test "$TMP_PREFIX" != "/" && test -d "$TMP_PREFIX"\n'
        "shasum -a 256 -c SHA256SUMS\n"
        + step2_snippet
        # Step 3 (mandatory): defensive guard + install
        + 'test -n "${TMP_PREFIX:-}" && test "$TMP_PREFIX" != "/" && test -d "$TMP_PREFIX"\n'
        'mkdir -p "$TMP_PREFIX/home" "$TMP_PREFIX/tmp"\n'
        f'sh ./install.sh --prefix "$TMP_PREFIX/frehm" --tarball "./{tar_name}" --checksums ./SHA256SUMS '
        f'--expected-os "{platform.system()}" --expected-arch "{platform.machine()}"\n'
        'export PATH="$TMP_PREFIX/frehm/bin:$PATH"\n'
        "frehm --version\n"
        'frehm backends | grep -q \'"ok": true\'\n'
        # Step 4: showcase edit & stream check
        f'tar -xzf "./{show_tar_name}" -C "$TMP_PREFIX"\n'
        'SC="$TMP_PREFIX/frehm-v0.1.0-beta.1-product-showcase"\n'
        'frehm validate "$SC/project.json" --check-assets | grep -q \'"ok": true\'\n'
        'frehm edit "$SC/project.json" --expected-revision 3 '
        """--commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 오늘 무료배송"}]'\n"""
        'frehm render "$SC/project.json" --cache-dir "$SC/cache" --preset veryfast --crf 18 --chunk-frames 50 --output "$SC/after_19000.mp4"\n'
        # Step 5: safe uninstall preserving evidence & projects (no rm -rf)
        'sh ./install.sh --prefix "$TMP_PREFIX/frehm" --uninstall\n'
        'test ! -e "$TMP_PREFIX/frehm/bin/frehm"\n'
        'test -f "$SC/project.json" && test -f "$SC/after_19000.mp4"\n'
        'printf "PRESERVED_PREFIX=%s\\n" "$TMP_PREFIX"\n'
    )
    res = subprocess.run(
        ["/bin/sh", "-c", script],
        cwd=str(dl_dir),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert res.returncode == 0, f"include_step2={include_step2} failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    m = [ln for ln in res.stdout.splitlines() if ln.startswith("PRESERVED_PREFIX=")]
    assert len(m) == 1
    preserved_dir = Path(m[0].split("=", 1)[1])
    assert preserved_dir.is_dir() and str(preserved_dir).startswith(str(tmpd))
    assert (preserved_dir / "frehm-v0.1.0-beta.1-product-showcase" / "after_19000.mp4").is_file()


def test_followup5_extracted_doc_prefix_guards_abort_on_invalid_paths_without_writes(tmp_path: Path) -> None:
    """Extract the ACTUAL TMP_PREFIX guard statements directly from docs/public_beta_second_mac_rehearsal.md
    and verify in `/bin/sh` (both WITH and WITHOUT `set -eu`, performing ZERO writes/installs!) that:
    - Invalid TMP_PREFIX values ('', '/', nonexistent dir, relative path, symlink) exit non-zero
      and NEVER reach `SAFE_MARKER_REACHED`.
    - A valid dedicated temp directory exits 0 and reaches `SAFE_MARKER_REACHED`.
    """
    import re

    doc_path = REPO_ROOT / "docs" / "public_beta_second_mac_rehearsal.md"
    doc_text = doc_path.read_text(encoding="utf-8")

    # Must not use the fragile `test -n ... && test "$TMP_PREFIX" != "/" && test -d ...` pattern
    assert 'test -n "${TMP_PREFIX:-}" && test "$TMP_PREFIX" != "/"' not in doc_text
    assert 'test -n "$TMP_PREFIX" && test "$TMP_PREFIX" != "/"' not in doc_text

    # Extract all `if [ -z "${TMP_PREFIX:-}" ] ... fi` guard blocks from fenced sh code blocks
    fenced_blocks = re.findall(r"```sh\n(.*?)```", doc_text, flags=re.DOTALL)
    assert len(fenced_blocks) >= 5, f"Expected >=5 sh code blocks, got {len(fenced_blocks)}"

    guard_blocks: list[str] = []
    for blk in fenced_blocks:
        m = re.search(r"(if \[ -z \"\$\{TMP_PREFIX:-\}\" \].*?\nfi)", blk, flags=re.DOTALL)
        if m:
            guard_blocks.append(m.group(1))
    # Steps 1, 2, 3, 4, 5 must each contain an explicit failing guard
    assert len(guard_blocks) >= 5, f"Expected explicit TMP_PREFIX guard in all 5 steps, found {len(guard_blocks)}"

    valid_dir = tmp_path / "valid_prefix"
    valid_dir.mkdir()
    sym_dir = tmp_path / "symlink_prefix"
    os.symlink(valid_dir, sym_dir)

    invalid_values = [
        "",
        "/",
        str(tmp_path / "does_not_exist"),
        "relative/path",
        str(sym_dir),
    ]

    for idx, guard in enumerate(guard_blocks, start=1):
        for sh_flags in (["-eu"], []):
            for bad_val in invalid_values:
                env = {"PATH": "/usr/bin:/bin", "TMP_PREFIX": bad_val}
                script = guard + "\necho SAFE_MARKER_REACHED\n"
                r = subprocess.run(["/bin/sh", *sh_flags, "-c", script], env=env, capture_output=True, text=True)
                assert r.returncode != 0, f"Step {idx} guard ({sh_flags}) failed to abort on {bad_val!r}"
                assert "SAFE_MARKER_REACHED" not in r.stdout, f"Step {idx} guard ({sh_flags}) reached marker on {bad_val!r}!"

            # Valid temp dir passes and reaches marker
            env_ok = {"PATH": "/usr/bin:/bin", "TMP_PREFIX": str(valid_dir)}
            r_ok = subprocess.run(["/bin/sh", *sh_flags, "-c", guard + "\necho SAFE_MARKER_REACHED\n"], env=env_ok, capture_output=True, text=True)
            assert r_ok.returncode == 0, f"Step {idx} guard ({sh_flags}) rejected valid dir: {r_ok.stderr}"
            assert "SAFE_MARKER_REACHED" in r_ok.stdout


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup10_guide14_quotes_backslash_vertical_video_no_bgm_and_short_input(tmp_path: Path) -> None:
    """Follow-up 10 regression test reproducing real-world Guide 1.4 failures:
    1. Downloaded files ONLY (no Python, no jq, no git, no Rust/Cargo on PATH via decoy shims).
    2. Korean input with quotes + backslash + Hangul + spaces: `신상 "봄" \\1편.mp4` + optional BGM
       succeeds without manual JSON escaping, preserves original file hashes, and renders intended subtitle.
    3. English `360x640` vertical video with built-in audio and empty BGM (`""`) outputs `360x640`
       portrait MP4 with both h264 video and preserved aac audio (not forced to 1280x720) and `360x640` preview.
    4. Input shorter than 4s, missing input, and re-running into the same folder fail cleanly while
       preserving all existing user files byte-for-byte.
    5. KO and EN quickstarts Section 1.4 use the bundled `edit_my_video.sh` without raw `"$MY_CLIP"` JSON interpolation.
    """
    build_out = tmp_path / "built_bundle"
    pkg_res = subprocess.run(
        [
            sys.executable, str(BUILD_SCRIPT),
            "--prebuilt-bin", str(RUST_BIN),
            "--include-showcase",
            "--out-dir", str(build_out),
        ],
        cwd=str(REPO_ROOT), capture_output=True, text=True, check=True, timeout=180,
    )
    manifest = json.loads(pkg_res.stdout)

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    for fname in (manifest["tarball_name"], manifest["showcase_tarball_name"], "install.sh", "BUILD_MANIFEST.json", "SHA256SUMS"):
        shutil.copy2(build_out / fname, dl_dir / fname)
    os.chmod(dl_dir / "install.sh", 0o644)

    # Decoy shims proving ZERO python/python3/jq/git/cargo/rustc calls occur
    decoy_dir = tmp_path / "decoy_bins"
    decoy_dir.mkdir()
    for blocked in ("python", "python3", "jq", "git", "cargo", "rustc"):
        p = decoy_dir / blocked
        p.write_text(f"#!/bin/sh\necho 'DECOY_FORBIDDEN_TOOL: {blocked}' >&2\nexit 99\n", encoding="utf-8")
        os.chmod(p, 0o755)

    home_dir = tmp_path / "isolated_home"
    home_dir.mkdir()
    ff = shutil.which("ffmpeg") or "ffmpeg"
    ff_dir = str(Path(ff).parent)
    clean_path = os.pathsep.join([str(decoy_dir), str(home_dir / ".local" / "frehm" / "bin"), ff_dir, "/usr/bin", "/bin"])
    env = {
        "PATH": clean_path,
        "HOME": str(home_dir),
        "TMPDIR": str(tmp_path),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }

    # Install frehm & extract showcase bundle
    subprocess.run(
        [
            "/bin/sh", "./install.sh",
            "--prefix", str(home_dir / ".local" / "frehm"),
            "--tarball", f"./{manifest['tarball_name']}",
            "--checksums", "./SHA256SUMS",
            "--expected-os", platform.system(),
            "--expected-arch", platform.machine(),
        ],
        cwd=str(dl_dir), env=env, check=True, capture_output=True, text=True,
    )
    subprocess.run(
        ["tar", "-xzf", f"./{manifest['showcase_tarball_name']}"],
        cwd=str(dl_dir), env=env, check=True,
    )
    sc_dir = dl_dir / f"frehm-{manifest['tag']}-product-showcase"
    helper_sh = sc_dir / "edit_my_video.sh"
    assert helper_sh.is_file(), f"Bundled edit_my_video.sh missing from showcase tarball: {sc_dir}"
    os.chmod(helper_sh, 0o644)  # must work via `sh ./edit_my_video.sh` without +x

    media_dir = tmp_path / '원본 "미디어" 폴더'
    media_dir.mkdir()

    # Case 1: Korean filename with quotes + backslash + spaces + Hangul + optional BGM
    ko_clip = media_dir / '신상 "봄" \\1편.mp4'
    ko_bgm = media_dir / '배경 "음악" \\1.wav'
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", str(ko_clip),
        ],
        check=True,
    )
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=5",
            "-ac", "2", "-c:a", "pcm_s16le", str(ko_bgm),
        ],
        check=True,
    )
    ko_clip_sha = _sha256_file(ko_clip)
    ko_bgm_sha = _sha256_file(ko_bgm)

    ko_out = dl_dir / "ko_edit_out"
    ko_sub = '신상 "봄" 할인 \\특가'
    r_ko = subprocess.run(
        ["/bin/sh", str(helper_sh), str(ko_clip), str(ko_bgm), str(ko_out)],
        cwd=str(dl_dir),
        env={**env, "SUB_TEXT": ko_sub},
        capture_output=True, text=True, timeout=120,
    )
    assert r_ko.returncode == 0, f"KO edit failed:\nSTDOUT:{r_ko.stdout}\nSTDERR:{r_ko.stderr}"
    assert "DECOY_FORBIDDEN_TOOL" not in r_ko.stderr
    assert _sha256_file(ko_clip) == ko_clip_sha
    assert _sha256_file(ko_bgm) == ko_bgm_sha
    info_ko = _probe_streams(ko_out / "my_final.mp4")
    v_ko = next(s for s in info_ko["streams"] if s["codec_type"] == "video")
    a_ko = next(s for s in info_ko["streams"] if s["codec_type"] == "audio")
    assert (v_ko["width"], v_ko["height"]) == (640, 360) and v_ko["codec_name"] == "h264"
    assert a_ko["codec_name"] == "aac"
    proj_ko = json.loads((ko_out / "project.json").read_text(encoding="utf-8"))
    sub_texts_ko = [c["text"] for t in proj_ko["tracks"] if t["kind"] == "subtitle" for c in t["clips"]]
    assert sub_texts_ko == [ko_sub]

    # Case 2: English 360x640 vertical video with built-in audio and empty BGM ("")
    en_clip = media_dir / 'vertical "clip" 1.mp4'
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30:duration=5",
            "-f", "lavfi", "-i", "sine=frequency=520:sample_rate=48000:duration=5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", str(en_clip),
        ],
        check=True,
    )
    en_clip_sha = _sha256_file(en_clip)
    en_out = dl_dir / "en_vertical_out"
    en_sub = 'Vertical 4s "Clip" Edit'
    r_en = subprocess.run(
        ["/bin/sh", str(helper_sh), str(en_clip), "", str(en_out)],
        cwd=str(dl_dir),
        env={**env, "SUB_TEXT": en_sub},
        capture_output=True, text=True, timeout=120,
    )
    assert r_en.returncode == 0, f"EN vertical edit failed:\nSTDOUT:{r_en.stdout}\nSTDERR:{r_en.stderr}"
    assert "DECOY_FORBIDDEN_TOOL" not in r_en.stderr
    assert _sha256_file(en_clip) == en_clip_sha
    info_en = _probe_streams(en_out / "my_final.mp4")
    v_en = next(s for s in info_en["streams"] if s["codec_type"] == "video")
    a_en = next(s for s in info_en["streams"] if s["codec_type"] == "audio")
    assert (v_en["width"], v_en["height"]) == (360, 640), f"Vertical dimensions lost: {v_en}"
    assert v_en["codec_name"] == "h264" and a_en["codec_name"] == "aac"
    assert 3.8 <= float(info_en["format"]["duration"]) <= 4.3
    info_en_png = _probe_streams(en_out / "preview_f30.png")
    vp_en = next(s for s in info_en_png["streams"] if s["codec_type"] == "video")
    assert (vp_en["width"], vp_en["height"]) == (360, 640)
    proj_en = json.loads((en_out / "project.json").read_text(encoding="utf-8"))
    assert proj_en["canvas"]["width"] == 360 and proj_en["canvas"]["height"] == 640
    sub_en = next(c for t in proj_en["tracks"] if t["kind"] == "subtitle" for c in t["clips"])
    assert sub_en["text"] == en_sub and sub_en["x"] == 180

    # Case 3: Too-short (<4s) input, missing input, and rerun overwrite protection
    short_clip = media_dir / "too_short_2s.mp4"
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=360x640:rate=30:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(short_clip),
        ],
        check=True,
    )
    r_short = subprocess.run(
        ["/bin/sh", str(helper_sh), str(short_clip), "", str(dl_dir / "short_out")],
        cwd=str(dl_dir), env=env, capture_output=True, text=True,
    )
    assert r_short.returncode != 0 and "FREHM_EDIT_E_TOO_SHORT" in r_short.stderr
    assert not (dl_dir / "short_out" / "project.json").exists()

    r_miss = subprocess.run(
        ["/bin/sh", str(helper_sh), str(media_dir / "missing.mp4"), "", str(dl_dir / "miss_out")],
        cwd=str(dl_dir), env=env, capture_output=True, text=True,
    )
    assert r_miss.returncode != 0 and "FREHM_EDIT_E_INPUT_MISSING" in r_miss.stderr

    # Re-running into en_out MUST fail and preserve existing files byte-for-byte
    en_mp4_sha = _sha256_file(en_out / "my_final.mp4")
    en_proj_sha = _sha256_file(en_out / "project.json")
    r_rerun = subprocess.run(
        ["/bin/sh", str(helper_sh), str(en_clip), "", str(en_out)],
        cwd=str(dl_dir), env=env, capture_output=True, text=True,
    )
    assert r_rerun.returncode != 0 and "FREHM_EDIT_E_OUTPUT_EXISTS" in r_rerun.stderr
    assert _sha256_file(en_out / "my_final.mp4") == en_mp4_sha
    assert _sha256_file(en_out / "project.json") == en_proj_sha

    # Case 4: Verify KO/EN quickstarts Section 1.4 no longer interpolate raw `"$MY_CLIP"` into JSON
    for doc_rel in ("docs/frehm_quickstart_ko.md", "docs/frehm_quickstart_en.md"):
        doc_text = (REPO_ROOT / doc_rel).read_text(encoding="utf-8")
        assert '{\\"op\\":\\"add_asset\\",\\"id\\":\\"src_v\\",\\"kind\\":\\"video\\",\\"path\\":\\"$MY_CLIP\\"}' not in doc_text
        assert "edit_my_video.sh" in doc_text
