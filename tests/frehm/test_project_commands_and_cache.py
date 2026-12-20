"""Regression tests for Frehm project state, atomic batch rollback, revision conflict, undo/redo, overwrite protection, and cache."""

from __future__ import annotations

import threading
from pathlib import Path

import numpy as np
import pytest

from frehm.commands import apply_commands, load_project, redo, save_project, undo
from frehm.errors import FrehmError
from frehm.media_io import PngImageIO
from frehm.model import create_empty_project, validate_project


class TestProjectCommandsRollbackAndHistory:
    def test_atomic_batch_edit_rollback_revision_conflict_and_undo_redo(self, tmp_path: Path) -> None:
        proj = create_empty_project("agent-proj", width=320, height=180, fps_num=30, fps_den=1)
        assert proj.revision == 0

        # Valid batch edit -> revision increments to 1
        apply_commands(
            proj,
            [
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {
                    "op": "add_subtitle",
                    "track_id": "ts",
                    "clip": {"id": "s1", "text": "첫 자막", "timeline_start": 0, "duration": 30, "x": 20, "y": 120},
                },
            ],
            expected_revision=0,
        )
        assert proj.revision == 1
        assert validate_project(proj)["ok"] is True

        # Stale expected_revision MUST raise FREHM_E_REVISION_CONFLICT
        with pytest.raises(FrehmError) as ei:
            apply_commands(proj, [{"op": "edit_subtitle", "clip_id": "s1", "text": "충돌"}], expected_revision=0)
        assert ei.value.code == "FREHM_E_REVISION_CONFLICT"
        assert proj.revision == 1

        # Failing batch (1st command valid, 2nd fails) MUST atomically roll back 1st command!
        with pytest.raises(FrehmError) as ei2:
            apply_commands(
                proj,
                [
                    {"op": "edit_subtitle", "clip_id": "s1", "text": "부분적용되면안됨"},
                    {"op": "delete_clip", "clip_id": "NON_EXISTENT"},
                ],
                expected_revision=1,
            )
        assert ei2.value.code == "FREHM_E_BATCH_ROLLED_BACK"
        assert proj.revision == 1
        assert proj.find_clip("s1")["text"] == "첫 자막"

        # Save, reload, edit, undo, redo
        pfile = tmp_path / "proj.json"
        save_project(proj, pfile)
        reloaded = load_project(pfile)
        assert reloaded.revision == 1
        apply_commands(reloaded, [{"op": "edit_subtitle", "clip_id": "s1", "text": "수정 자막"}], expected_revision=1)
        assert reloaded.revision == 2
        assert reloaded.find_clip("s1")["text"] == "수정 자막"

        undo(reloaded)
        assert reloaded.find_clip("s1")["text"] == "첫 자막"
        redo(reloaded)
        assert reloaded.find_clip("s1")["text"] == "수정 자막"

    def test_split_concat_speed_and_source_overwrite_protection(self, tmp_path: Path) -> None:
        img_path = tmp_path / "source_badge.png"
        PngImageIO.write_rgba(img_path, np.full((32, 32, 4), (200, 80, 40, 255), dtype=np.uint8))

        proj = create_empty_project("ops-proj", width=320, height=180, fps_num=30, fps_den=1)
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "img1", "kind": "image", "path": str(img_path)},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {
                    "op": "add_image",
                    "track_id": "ti",
                    "clip": {"id": "ic1", "asset_id": "img1", "timeline_start": 0, "duration": 60, "x": 10, "y": 10, "width": 32, "height": 32},
                },
                {"op": "split_clip", "clip_id": "ic1", "at_timeline_frame": 25, "new_clip_id": "ic2"},
            ],
            expected_revision=0,
        )
        assert proj.find_clip("ic1")["duration"] == 25
        assert proj.find_clip("ic2")["timeline_start"] == 25
        assert proj.find_clip("ic2")["duration"] == 35

        # Saving project OVER a referenced source asset MUST be rejected!
        with pytest.raises(FrehmError) as ei:
            save_project(proj, img_path)
        assert ei.value.code == "FREHM_E_OVERWRITE_PROTECTED"

    def test_chunk_cache_invalidation_corruption_recovery_and_cancel(self, tmp_path: Path) -> None:
        from frehm.engine import FrehmEngine

        img_path = tmp_path / "badge.png"
        PngImageIO.write_rgba(img_path, np.full((40, 40, 4), (220, 40, 40, 255), dtype=np.uint8))

        proj = create_empty_project("cache-proj", width=320, height=180, fps_num=30, fps_den=1)
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "img1", "kind": "image", "path": str(img_path)},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 1},
                {
                    "op": "add_image",
                    "track_id": "ti",
                    "clip": {"id": "ic1", "asset_id": "img1", "timeline_start": 0, "duration": 60, "x": 20, "y": 20, "width": 40, "height": 40},
                },
            ],
            expected_revision=0,
        )

        eng = FrehmEngine()
        cdir = tmp_path / ".cache"
        out1 = tmp_path / "out1.mp4"
        r1 = eng.render(proj, out1, cache_dir=cdir, chunk_frames=30)
        assert r1.ok and r1.chunks_rendered == 2 and r1.chunks_reused == 0

        # Render again with no changes -> 100% cache hit
        out2 = tmp_path / "out2.mp4"
        r2 = eng.render(proj, out2, cache_dir=cdir, chunk_frames=30)
        assert r2.ok and r2.chunks_rendered == 0 and r2.chunks_reused == 2

        # Corrupt chunk 0 on disk -> cache detects & rebuilds chunk 0 automatically
        c0 = next(cdir.glob("chunk_0000_*.mp4"))
        c0.write_bytes(b"corrupted-partial-chunk")
        out3 = tmp_path / "out3.mp4"
        r3 = eng.render(proj, out3, cache_dir=cdir, chunk_frames=30)
        assert r3.ok and r3.chunks_rendered == 1 and r3.chunks_reused == 1

        # Mutate underlying image bytes at SAME path -> invalidates BOTH chunks!
        PngImageIO.write_rgba(img_path, np.full((40, 40, 4), (40, 220, 60, 255), dtype=np.uint8))
        out4 = tmp_path / "out4.mp4"
        r4 = eng.render(proj, out4, cache_dir=cdir, chunk_frames=30)
        assert r4.ok and r4.chunks_rendered == 2 and r4.chunks_reused == 0

        # Pre-set cancellation event aborts cleanly without publishing output
        cancel = threading.Event()
        cancel.set()
        out_cancel = tmp_path / "cancelled.mp4"
        with pytest.raises(FrehmError) as eic:
            eng.render(proj, out_cancel, cache_dir=cdir, cancel_event=cancel)
        assert eic.value.code == "FREHM_E_CANCELLED"
        assert not out_cancel.exists()
