"""B06 audio mixing mutation suite: clean control, M06 100ms sync delay, bad gain, channel swap, clipping."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from veb.contracts.b06 import B06ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.mutations.b07 import finalize_mutation_suite
from veb.validators.b06 import validate_b06_output


def _run_audio_fc(
    ff: str,
    voice_path: Path,
    bgm_path: Path,
    fc: str,
    out_path: Path,
    plan: B06ScenarioPlan,
) -> bool:
    cmd = [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-i", str(voice_path), "-i", str(bgm_path),
        "-filter_complex", fc,
        "-map", "[aout]",
        "-c:a", plan.output.codec,
        "-ar", str(plan.output.sample_rate),
        "-ac", str(plan.output.channels),
        str(out_path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    return proc.returncode == 0 and out_path.is_file()


def run_b06_mutation_suite(
    plan: B06ScenarioPlan,
    voice_path: Path,
    bgm_path: Path,
    clean_output_path: Path,
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> MutationSuiteSummary:
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    op = plan.mix_op

    # 1) M06 100ms delay (4800 samples @ 48kHz) on voice track
    m_delay = wd / "b06_m06_delay_100ms.mkv"
    ok_delay = _run_audio_fc(
        ff, voice_path, bgm_path,
        f"[0:a]volume={op.voice_gain_db}dB,adelay=100|100[v];"
        f"[1:a]volume={op.bgm_gain_db}dB[b];"
        f"[v][b]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]",
        m_delay, plan,
    )

    # 2) Bad gain (+6dB error on BGM)
    m_gain = wd / "b06_m_bad_gain.mkv"
    ok_gain = _run_audio_fc(
        ff, voice_path, bgm_path,
        f"[0:a]volume={op.voice_gain_db}dB[v];"
        f"[1:a]volume={op.bgm_gain_db + 6.0}dB[b];"
        f"[v][b]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[aout]",
        m_gain, plan,
    )

    # 3) Channel swap (L <-> R)
    m_swap = wd / "b06_m_channel_swap.mkv"
    ok_swap = _run_audio_fc(
        ff, voice_path, bgm_path,
        f"[0:a]volume={op.voice_gain_db}dB[v];"
        f"[1:a]volume={op.bgm_gain_db}dB[b];"
        f"[v][b]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,pan=stereo|c0=c1|c1=c0[aout]",
        m_swap, plan,
    )

    # 4) Clipping (+18dB overdrive)
    m_clip = wd / "b06_m_clipping.mkv"
    ok_clip = _run_audio_fc(
        ff, voice_path, bgm_path,
        f"[0:a]volume={op.voice_gain_db + 18.0}dB[v];"
        f"[1:a]volume={op.bgm_gain_db}dB[b];"
        f"[v][b]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[aout]",
        m_clip, plan,
    )

    specs: list[tuple[str, str, bool, tuple[str, ...], Path]] = [
        ("B06_M00_CLEAN", "Clean stereo voice+BGM mix", True, (), clean_output_path),
        ("B06_M06_AUDIO_DELAY_100MS", "M06 100ms voice sync delay", False, ("FAIL_AUDIO_SYNC_MISMATCH",), m_delay if ok_delay else Path("/nonexistent")),
        ("B06_M_BAD_GAIN", "BGM gain error +6dB", False, ("FAIL_AUDIO_GAIN_MISMATCH",), m_gain if ok_gain else Path("/nonexistent")),
        ("B06_M_CHANNEL_SWAP", "Left/Right channels swapped", False, ("FAIL_AUDIO_CHANNEL_MISMATCH",), m_swap if ok_swap else Path("/nonexistent")),
        ("B06_M_CLIPPING", "Overdriven +18dB clipping", False, ("FAIL_AUDIO_CLIPPING_DETECTED",), m_clip if ok_clip else Path("/nonexistent")),
    ]

    results: list[MutationCaseResult] = []
    for cid, desc, expect_pass, exp_codes, path in specs:
        if not path.is_file():
            results.append(
                MutationCaseResult(
                    mutation_id=cid, is_fault=not expect_pass, description=desc,
                    artifact_path=str(path), injection_verified=False, injection_detail={},
                    expected_verdict="PASS" if expect_pass else "FAIL",
                    expected_error_codes=exp_codes, forbidden_error_codes=(),
                    observed_verdict="FAIL", observed_error_codes=(),
                    validator_crashed=False, matched_expectation=False, report=None,  # type: ignore[arg-type]
                    outcome_category="INVALID_INJECTION", rejected_by_validator=False,
                    matched_expected_reason=False,
                )
            )
            continue
        rep = validate_b06_output(plan, path, timeout_s=float(plan.timeout_s))
        obs_codes = tuple(rep.error_codes)
        if expect_pass:
            matched = rep.passed
            outcome = "TN" if rep.passed else "FP"
        else:
            if rep.passed:
                matched = False
                outcome = "FN"
            elif any(c in obs_codes for c in exp_codes):
                matched = True
                outcome = "TP"
            else:
                matched = False
                outcome = "WRONG_REASON"
        results.append(
            MutationCaseResult(
                mutation_id=cid, is_fault=not expect_pass, description=desc,
                artifact_path=str(path), injection_verified=True,
                injection_detail={"observed_samples": rep.observed_samples},
                expected_verdict="PASS" if expect_pass else "FAIL",
                expected_error_codes=exp_codes, forbidden_error_codes=(),
                observed_verdict="PASS" if rep.passed else "FAIL",
                observed_error_codes=obs_codes, validator_crashed=False,
                matched_expectation=matched, report=rep,  # type: ignore[arg-type]
                outcome_category=outcome, rejected_by_validator=not rep.passed,
                matched_expected_reason=matched,
            )
        )
    return finalize_mutation_suite(results)
