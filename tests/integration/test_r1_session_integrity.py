"""R1 regression tests for paired session vs sealed run evidence integrity verification."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

from veb.adapters import FFmpegAdapter
from veb.contracts import validate_plan_file
from veb.evidence import seal_evidence_bundle, write_json_atomic
from veb.fixtures import build_frame_id_fixture
from veb.runner import RunConfig, execute_run
from veb.runner.paired import compare_paired_session, execute_paired_plan

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"
PILOT_PLAN_PATH = REPO_ROOT / "plans" / "pilot_b02_overhead.json"


def _create_valid_two_pair_session(tmp_path: Path):
    b02_plan = validate_plan_file(B02_PLAN_PATH)
    manifests_dir = tmp_path / "manifests"
    build_frame_id_fixture(
        b02_plan,
        output_dir=tmp_path / "fixtures_cache",
        manifests_dir=manifests_dir,
    )
    raw = json.loads(PILOT_PLAN_PATH.read_text(encoding="utf-8"))
    raw["id"] = "TEST-R1-INTEGRITY"
    raw["warmup_runs_per_candidate"] = 0
    raw["pairs"] = 2
    raw["bootstrap_iterations"] = 200
    plan_path = tmp_path / "paired_r1.json"
    plan_path.write_text(json.dumps(raw), encoding="utf-8")

    runs_dir = tmp_path / "runs"
    session = execute_paired_plan(
        paired_plan_path=plan_path,
        manifests_dir=manifests_dir,
        runs_dir=runs_dir,
        repo_root=REPO_ROOT,
    )
    return b02_plan, manifests_dir, runs_dir, session


def _copy_session_json(session_file: Path, dest_dir: Path, mutator=None) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    payload = json.loads(session_file.read_text(encoding="utf-8"))
    if mutator is not None:
        mutator(payload)
    (dest_dir / "paired_session.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return dest_dir


class TestR1SessionIntegrity:
    def test_valid_session_records_input_sha256_in_verdict_and_passes_integrity(
        self, tmp_path: Path
    ) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)

        # Verify sealed verdict.json contains input_sha256 matching events.jsonl
        run_dir = Path(session.pair_records[0]["baseline"]["run_dir"])
        verdict = json.loads((run_dir / "verdict.json").read_text(encoding="utf-8"))
        assert verdict.get("input_sha256")
        events = [
            json.loads(line)
            for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        ev_shas = [
            e["detail"]["sha256"]
            for e in events
            if e.get("stage") == "input_hash_verified"
        ]
        assert ev_shas == [verdict["input_sha256"]]

        # Canonical plan snapshot exists outside paired_session.json
        assert (session.session_dir / "paired_plan.canonical.json").is_file()
        assert (session.session_dir / "paired_plan.sha256").is_file()

        # Copied unmodified session still passes integrity cleanly
        copied_dir = _copy_session_json(session.session_file, tmp_path / "copy_ok")
        comp = compare_paired_session(copied_dir)
        assert comp["evidence_integrity_valid"] is True
        assert comp["official_aggregation_blocked"] is False
        assert comp["baseline_completion"]["passed_requests"] == 2
        assert comp["baseline_completion"]["final_completion_rate"] == 1.0

    def test_tampering_plan_hash_only_marks_invalid_and_blocks_official_aggregation(
        self, tmp_path: Path
    ) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)
        bad_dir = _copy_session_json(
            session.session_file,
            tmp_path / "tamper_hash",
            lambda s: s.__setitem__("paired_plan_sha256", "0" * 64),
        )
        comp = compare_paired_session(bad_dir)
        assert comp["evidence_integrity_valid"] is False
        assert comp["official_aggregation_blocked"] is True
        assert comp["statistical_comparison"]["verdict"] == "INVALID"
        assert comp["baseline_completion"]["final_completion_rate"] is None
        codes = {f["code"] for f in comp["evidence_integrity_failures"]}
        assert "E_SESSION_PLAN_HASH_MISMATCH" in codes

    def test_tampering_session_status_only_marks_invalid_and_blocks_official_aggregation(
        self, tmp_path: Path
    ) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)

        def mutate_status(s):
            s["pair_records"][0]["baseline"]["status"] = "FAIL"

        bad_dir = _copy_session_json(session.session_file, tmp_path / "tamper_status", mutate_status)
        comp = compare_paired_session(bad_dir)
        assert comp["evidence_integrity_valid"] is False
        assert comp["official_aggregation_blocked"] is True
        assert comp["statistical_comparison"]["verdict"] == "INVALID"
        assert comp["baseline_completion"]["final_completion_rate"] is None
        codes = {f["code"] for f in comp["evidence_integrity_failures"]}
        assert "E_SESSION_STATUS_MISMATCH" in codes

    def test_tampering_plan_delta_in_session_marks_invalid(self, tmp_path: Path) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)

        def mutate_delta(s):
            s["delta"] = 1
            s["delta_ns"] = 1.0

        bad_dir = _copy_session_json(session.session_file, tmp_path / "tamper_delta", mutate_delta)
        comp = compare_paired_session(bad_dir)
        assert comp["evidence_integrity_valid"] is False
        assert comp["statistical_comparison"]["verdict"] == "INVALID"
        codes = {f["code"] for f in comp["evidence_integrity_failures"]}
        assert "E_SESSION_PLAN_FIELD_MISMATCH" in codes

    def test_deleting_pair_or_duplicating_pair_marks_invalid(self, tmp_path: Path) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)

        del_dir = _copy_session_json(
            session.session_file,
            tmp_path / "deleted_pair",
            lambda s: s["pair_records"].pop(),
        )
        comp_del = compare_paired_session(del_dir)
        assert comp_del["evidence_integrity_valid"] is False
        assert comp_del["statistical_comparison"]["verdict"] == "INVALID"

        def dup_pair(s):
            s["pair_records"][1] = copy.deepcopy(s["pair_records"][0])
            s["pair_records"][1]["pair_index"] = 1

        dup_dir = _copy_session_json(session.session_file, tmp_path / "duplicated_pair", dup_pair)
        comp_dup = compare_paired_session(dup_dir)
        assert comp_dup["evidence_integrity_valid"] is False
        assert comp_dup["statistical_comparison"]["verdict"] == "INVALID"
        codes = {f["code"] for f in comp_dup["evidence_integrity_failures"]}
        assert "E_SESSION_DUPLICATE_RUN" in codes

    def test_swapping_with_unrelated_valid_run_marks_invalid(self, tmp_path: Path) -> None:
        b02_plan, manifests_dir, runs_dir, session = _create_valid_two_pair_session(tmp_path)
        # Execute an unrelated valid run with different seed & instrumentation_mode
        other_run = execute_run(
            plan=b02_plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
            config=RunConfig(instrumentation_mode="profiled", cache_mode="warm", seed=999999),
        )
        assert other_run.status == "PASS"

        def swap_run(s):
            s["pair_records"][0]["baseline"]["run_id"] = other_run.run_id
            s["pair_records"][0]["baseline"]["run_dir"] = str(other_run.run_dir)

        swap_dir = _copy_session_json(session.session_file, tmp_path / "swapped_run", swap_run)
        comp = compare_paired_session(swap_dir)
        assert comp["evidence_integrity_valid"] is False
        assert comp["statistical_comparison"]["verdict"] == "INVALID"
        codes = {f["code"] for f in comp["evidence_integrity_failures"]}
        assert codes & {"E_SESSION_CONFIG_MISMATCH", "E_SESSION_SEED_MISMATCH"}

    def test_legacy_run_missing_input_sha256_in_verdict_holds_official_judgment(
        self, tmp_path: Path
    ) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)
        # Simulate a legacy sealed run where verdict.json lacks input_sha256 (re-sealed cleanly)
        run_dir = Path(session.pair_records[0]["baseline"]["run_dir"])
        vpath = run_dir / "verdict.json"
        vdata = json.loads(vpath.read_text(encoding="utf-8"))
        vdata.pop("input_sha256", None)
        write_json_atomic(vpath, vdata)
        seal_evidence_bundle(run_dir)

        comp = compare_paired_session(session.session_dir)
        assert comp["official_judgment_held"] is True
        assert comp["statistical_comparison"]["official_eligible"] is False
        assert comp["statistical_comparison"]["generalizable"] is False

    def test_verdict_input_sha256_disagreeing_with_events_marks_invalid(
        self, tmp_path: Path
    ) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)
        run_dir = Path(session.pair_records[0]["baseline"]["run_dir"])
        vpath = run_dir / "verdict.json"
        vdata = json.loads(vpath.read_text(encoding="utf-8"))
        vdata["input_sha256"] = "f" * 64
        write_json_atomic(vpath, vdata)
        seal_evidence_bundle(run_dir)

        comp = compare_paired_session(session.session_dir)
        assert comp["evidence_integrity_valid"] is False
        assert comp["statistical_comparison"]["verdict"] == "INVALID"
        codes = {f["code"] for f in comp["evidence_integrity_failures"]}
        assert "E_SESSION_INPUT_HASH_MISMATCH" in codes


class TestR1CrossSessionRunBinding:
    def _create_two_pair_session_with_warmup(self, tmp_path: Path):
        b02_plan = validate_plan_file(B02_PLAN_PATH)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            b02_plan,
            output_dir=tmp_path / "fixtures_cache",
            manifests_dir=manifests_dir,
        )
        raw = json.loads(PILOT_PLAN_PATH.read_text(encoding="utf-8"))
        raw["id"] = "TEST-R1-BINDING"
        raw["warmup_runs_per_candidate"] = 1
        raw["pairs"] = 2
        raw["bootstrap_iterations"] = 200
        plan_path = tmp_path / "paired_r1_binding.json"
        plan_path.write_text(json.dumps(raw), encoding="utf-8")

        runs_dir = tmp_path / "runs"
        session = execute_paired_plan(
            paired_plan_path=plan_path,
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
            repo_root=REPO_ROOT,
        )
        return plan_path, manifests_dir, runs_dir, session

    def test_same_plan_same_input_two_sessions_both_valid_with_distinct_ids(
        self, tmp_path: Path
    ) -> None:
        _, manifests, runs, first = _create_valid_two_pair_session(tmp_path)
        second = execute_paired_plan(
            paired_plan_path=tmp_path / "paired_r1.json",
            manifests_dir=manifests,
            runs_dir=runs,
            repo_root=REPO_ROOT,
        )
        assert first.session_id != second.session_id
        alloc_a = json.loads((first.session_dir / "paired_allocations.canonical.json").read_text("utf-8"))
        alloc_b = json.loads((second.session_dir / "paired_allocations.canonical.json").read_text("utf-8"))
        ids_a = {row["allocation_id"] for row in alloc_a["allocations"]}
        ids_b = {row["allocation_id"] for row in alloc_b["allocations"]}
        assert ids_a and ids_b and ids_a.isdisjoint(ids_b)

        comp_a = compare_paired_session(first.session_dir)
        comp_b = compare_paired_session(second.session_dir)
        assert comp_a["evidence_integrity_valid"] is True
        assert comp_b["evidence_integrity_valid"] is True

    def test_cross_session_single_candidate_swap_is_rejected_as_invalid(
        self, tmp_path: Path
    ) -> None:
        _, manifests, runs, first = _create_valid_two_pair_session(tmp_path)
        second = execute_paired_plan(
            paired_plan_path=tmp_path / "paired_r1.json",
            manifests_dir=manifests,
            runs_dir=runs,
            repo_root=REPO_ROOT,
        )
        b_payload = json.loads(second.session_file.read_text("utf-8"))

        def swap_candidate(s):
            s["pair_records"][0]["candidate"] = b_payload["pair_records"][0]["candidate"]

        bad_dir = _copy_session_json(first.session_file, tmp_path / "swap_cand", swap_candidate)
        comp = compare_paired_session(bad_dir)
        assert comp["evidence_integrity_valid"] is False
        assert comp["official_aggregation_blocked"] is True
        assert comp["statistical_comparison"]["verdict"] == "INVALID"
        assert comp["statistical_comparison"]["official_eligible"] is False
        assert comp["statistical_comparison"]["generalizable"] is False
        assert comp["baseline_completion"]["final_completion_rate"] is None
        assert comp["stage_medians_ns"]["baseline"]["export_ns"] is None
        codes = {f["code"] for f in comp["evidence_integrity_failures"]}
        assert "E_SESSION_RUN_BINDING_MISMATCH" in codes

    def test_cross_session_full_pair_swap_and_warmup_injection_rejected(
        self, tmp_path: Path
    ) -> None:
        plan_path, manifests, runs, first = self._create_two_pair_session_with_warmup(tmp_path)
        second = execute_paired_plan(
            paired_plan_path=plan_path,
            manifests_dir=manifests,
            runs_dir=runs,
            repo_root=REPO_ROOT,
        )
        b_payload = json.loads(second.session_file.read_text("utf-8"))

        # Full pair replacement from session B into session A
        def swap_full_pair(s):
            s["pair_records"][0] = copy.deepcopy(b_payload["pair_records"][0])

        full_dir = _copy_session_json(first.session_file, tmp_path / "swap_full", swap_full_pair)
        comp_full = compare_paired_session(full_dir)
        assert comp_full["evidence_integrity_valid"] is False
        assert comp_full["statistical_comparison"]["verdict"] == "INVALID"
        codes_full = {f["code"] for f in comp_full["evidence_integrity_failures"]}
        assert "E_SESSION_RUN_BINDING_MISMATCH" in codes_full

        # Warmup run injected into measurement slot of the same session
        def inject_warmup(s):
            warmup_b = next(w for w in s["warmup_runs"] if w["role"] == "baseline")
            s["pair_records"][0]["baseline"] = copy.deepcopy(warmup_b)

        warm_dir = _copy_session_json(first.session_file, tmp_path / "inject_warmup", inject_warmup)
        comp_warm = compare_paired_session(warm_dir)
        assert comp_warm["evidence_integrity_valid"] is False
        assert comp_warm["statistical_comparison"]["verdict"] == "INVALID"
        codes_warm = {f["code"] for f in comp_warm["evidence_integrity_failures"]}
        assert codes_warm & {"E_SESSION_WARMUP_IN_MEASURE", "E_SESSION_RUN_BINDING_MISMATCH"}

    def test_role_swap_env_tamper_and_external_digest_mismatch_rejected(
        self, tmp_path: Path
    ) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)

        # Swap baseline and candidate within pair 0
        def swap_roles(s):
            s["pair_records"][0]["baseline"], s["pair_records"][0]["candidate"] = (
                s["pair_records"][0]["candidate"],
                s["pair_records"][0]["baseline"],
            )

        role_dir = _copy_session_json(session.session_file, tmp_path / "swap_roles", swap_roles)
        comp_role = compare_paired_session(role_dir)
        assert comp_role["evidence_integrity_valid"] is False
        assert comp_role["statistical_comparison"]["verdict"] == "INVALID"

        # Tamper session environment label only
        def tamper_env(s):
            s["environment"]["cpu_brand"] = "FORGED-CPU-9999"

        env_dir = _copy_session_json(session.session_file, tmp_path / "tamper_env", tamper_env)
        comp_env = compare_paired_session(env_dir)
        assert comp_env["evidence_integrity_valid"] is False
        assert comp_env["statistical_comparison"]["verdict"] == "INVALID"
        codes_env = {f["code"] for f in comp_env["evidence_integrity_failures"]}
        assert "E_SESSION_ENVIRONMENT_MISMATCH" in codes_env
        assert comp_env["environment"].get("cpu_brand") != "FORGED-CPU-9999"

        # External reference allocation digest mismatch
        comp_ext = compare_paired_session(
            session.session_dir,
            expected_allocation_table_sha256="f" * 64,
        )
        assert comp_ext["evidence_integrity_valid"] is False
        assert comp_ext["statistical_comparison"]["verdict"] == "INVALID"

    def test_moving_entire_runs_directory_preserves_valid_verdict(
        self, tmp_path: Path
    ) -> None:
        _, _, runs_dir, session = _create_valid_two_pair_session(tmp_path)
        orig_comp = compare_paired_session(session.session_dir)
        assert orig_comp["evidence_integrity_valid"] is True

        rel_session = session.session_dir.relative_to(runs_dir)
        moved_runs = tmp_path / "relocated_archive" / "runs"
        shutil.copytree(runs_dir, moved_runs)
        shutil.rmtree(runs_dir)

        moved_session_dir = moved_runs / rel_session
        moved_comp = compare_paired_session(moved_session_dir)
        assert moved_comp["evidence_integrity_valid"] is True
        assert moved_comp["baseline_completion"]["final_completion_rate"] == 1.0
        assert (
            moved_comp["statistical_comparison"]["verdict"]
            == orig_comp["statistical_comparison"]["verdict"]
        )

    def test_legacy_session_without_binding_context_is_exploratory_only(
        self, tmp_path: Path
    ) -> None:
        _, _, _, session = _create_valid_two_pair_session(tmp_path)
        # Strip allocation files and run execution_context to simulate a legacy pre-binding archive
        for fname in ("paired_allocations.canonical.json", "paired_allocations.sha256"):
            (session.session_dir / fname).unlink(missing_ok=True)
        payload = json.loads(session.session_file.read_text("utf-8"))
        payload.pop("paired_allocations_path", None)
        payload.pop("paired_allocations_sha256_path", None)
        payload.pop("paired_allocations_sha256", None)
        write_json_atomic(session.session_file, payload)

        for rec in payload["pair_records"]:
            for role in ("baseline", "candidate"):
                rdir = Path(rec[role]["run_dir"])
                vpath = rdir / "verdict.json"
                vdata = json.loads(vpath.read_text("utf-8"))
                for k in ("execution_context", "allocation_id", "allocation_digest", "session_id"):
                    vdata.pop(k, None)
                write_json_atomic(vpath, vdata)
                seal_evidence_bundle(rdir)

        comp = compare_paired_session(session.session_dir)
        assert comp["official_judgment_held"] is True
        assert comp["statistical_comparison"]["official_eligible"] is False
        assert comp["statistical_comparison"]["generalizable"] is False
