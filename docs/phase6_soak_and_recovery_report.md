# Phase 6 보고서: 실제 `frehm` 30분+ 연속 부하·긴 다중 클립·강제중단/손상 자동 복구 실측

- **기준 커밋**: `d015ffc` (Phase 5 완료) → Phase 6 복구/동시성 강화 및 30분+ 연속 소크 실행
- **측정 환경**: macOS Apple M1 Max (10 CPU / 24 GPU / 32 GB RAM), Python 3.14.7, FFmpeg 8.1.2
- **중요**: 기존 VEB/FFmpeg 부하 기록을 대체 사용하지 않고 **100% 실제 `frehm` 제품(`FrehmEngine` + `frehm` CLI + Metal GPU/C11 코어)**으로 신규 실행.
- **원본 증거 경로**:
  - 요약 JSON: `scratch/evidence_phase6_soak/soak_summary.json`
  - 1,267회 원시 JSONL: `scratch/evidence_phase6_soak/soak_iterations.jsonl`
- **재현 스크립트**: `scripts/run_frehm_soak_30m.py`

---

## 1. Phase 6 신뢰성·복구 구현 내역

1. **PID 생사 확인 기반 안전한 임시 파일 회수 (`src/frehm/cache.py`, `src/frehm/engine.py`)**
   - 기존 `ChunkCache.cleanup_temp_files()`가 동시 실행 중인 타 프로세스의 스테이징 파일(`*.tmp.<live_pid>.*`)까지 삭제할 수 있던 동시성 결함을 수정(`pid_is_alive()` 기반 죽은 PID 전용 정리).
   - `FrehmEngine.render()` 시작 시 출력 디렉터리의 죽은 PID 잔류 `.part.<dead_pid>.*` 및 `.audio_<dead_pid>_*.wav`를 자동 회수(`stale_temps_cleaned`).
2. **전 경로 제한된 재시도 및 백오프 (`src/frehm/engine.py`, `src/frehm/cli.py`)**
   - 캐시 청크 인코드, 청크 concat, 비캐시 전체 인코드 경로에 일시적 I/O·인코드 실패 시 `max_retries`(최대 5회, CLI `--max-retries`) + 백오프 재시도 적용.
   - `FREHM_E_CANCELLED`, `FREHM_E_OVERWRITE_PROTECTED`, `FREHM_E_SCHEMA_INVALID`, `FREHM_E_INVALID_RANGE`, `FREHM_E_GPU_UNAVAILABLE` 등 비일시적 오류는 재시도 없이 즉시 실패.
   - `RenderResult`에 `retries_used`, `corrupt_chunks_rebuilt`, `stale_temps_cleaned` 복구 텔레메트리 기록.
3. **원본·프로젝트 덮어쓰기 보호 강화 (`src/frehm/engine.py`)**
   - 참조된 자산뿐 아니라 프로젝트에 등록된 모든 자산, 프로젝트 JSON, 디렉터리, 심볼릭 링크, `os.path.samefile` 동일 inode 덮어쓰기 차단(`FREHM_E_OVERWRITE_PROTECTED`).

---

## 2. 실제 `frehm` 30분 15.8초 연속 부하 실측 결과

- **실행 명령**: `.venv/bin/python scripts/run_frehm_soak_30m.py --duration-seconds 1815`
- **실행 시간**: **1,815.8초 (30분 15.8초)** · **총 1,267회 반복** · **실패 0건 (`ok: true`)**

### 2.1 워크로드별 실행 및 검증 결과

| 워크로드 유형 | 실행 횟수 | 검증 내용 | 결과 |
|---|---:|---|---|
| **결정성 (`determinism`)** | 317회 | 1280×720 30fps + 2 RGBA 오버레이 + 한글 자막 2개 무손실 렌더, 디코딩 프레임 샘플 SHA-256 비교 | 해시 불일치 **0건** (`2f57db5cacade228...` 317/317 일치) |
| **가변 편집+캐시 (`variable_edit_cache`)** | 317회 | `frehm edit --response-mode delta` + `frehm render --cache-dir` 연속 수정·청크 재사용 | **317/317 PASS** (미변경 청크 재사용 검증) |
| **긴 다중 클립 (`long_multiclip_16`)** | 317회 | 16개 별도 클립(48초, 1,440프레임) + 30분(164.79 MB) 48kHz 모노 WAV 구간 트림 믹싱 | **317/317 PASS**, `peak_open_decoders=1`, AV 싱크 오차 **0.0 ms** (min/med/max 모두 `0.0ms`) |
| **동시성·CAS (`concurrency_and_cas`)** | 252회 | 3-프로세스 동시 `edit --expected-revision` 경합(엄격히 1승 2충돌) + 2-프로세스 공유 캐시 동시 렌더 | **252/252 PASS** |
| **강제중단+손상 복구 (`sigkill_and_corrupt_recovery`)** | 64회 | 격리 프로세스 그룹 `SIGKILL` + 커밋 청크 1개 강제 바이트 손상 + 죽은 PID `.part` 주입 → 자동 재개 | **64/64 PASS** (미완성 발행 0건, 기준 해시 0-LSB 완전 일치) |

### 2.2 자원·누수·무결성 추세 (30분 15.8초 전 구간)

| 항목 | 상한 / 기준 | 실측값 | 판정 |
|---|---|---|---|
| 부모 프로세스 RSS (시작 → 종료 / 최대 / 증가폭) | `<= 768 MB` | `117.56 MB → 122.41 MB` (최대 `132.16 MB`, Δ `+4.85 MB`) | **PASS (메모리 누수 없음)** |
| 자식 프로세스 트리 최대 RSS | 모니터링 | `325.59 MB` | **PASS** |
| 열린 파일 디스크립터 (`open_fds`) | `<= 128` | `9 ~ 11` (30분 전 구간 고정) | **PASS (FD 누수 0건)** |
| 동시 활성 디코더 최대치 (`peak_open_decoders`) | `== 1` | **1** (16클립 317회 전 구간) | **PASS** |
| 고아 FFmpeg/FFprobe 자식 프로세스 | `== 0` | **0건** | **PASS** |
| 잔류 임시 파일 (`.part.*`, `.audio_*`, `.tmp.*`) | `== 0` | **0건** | **PASS** |
| 원본 미디어 파일 SHA-256 무결성 | 불변 | **100% 불변 (`sources_intact=true`)** | **PASS** |

---

## 2.3 후속 개선 (`7f2901f` / `7f0fd91` / `65df470`): 실제 30분(54,000f) 고속 시크 및 최종 코드 30분+ RSS 전수 계측 소크

### (A) 실제 30분(1,800초 / 54,000프레임, 122.86 MiB) H.264/AAC 장시간 타임라인 실증 (`65df470`)
- **원본 증거**: `scratch/evidence_perf_final_verify/long30m/long_30min_video_verification.json` 및 `scratch/evidence_perf_item2/long_30m_seek_ab.json`
- **키프레임 기반 고속 시크 적용 후 개선**:
  - 초반 `0m10s` (`f=315`): **`82.17 ms`**, 중반 `15m00s` (`f=27015`): **`84.75 ms`**, 후반 `29m50s` (`f=53715`): **`89.60 ms`** (기존 `~4,700 ms` / `10,253.65 ms` 대비 **50~100× 단축**, 별도 인덱싱/프록시 `0.0 ms`, 독립 순차 오라클 `0 LSB` 정확 일치), 끝 `29m59s` (`f=53998`): **`94.98 ms`**, 프리뷰 트리 피크 RSS **`138.59 MiB`**.
  - 초·중·후반 3구간 컷/연결/한글 자막/오디오 렌더(`360f`): **`0.6098s`**, 누적 AV 싱크 오차 **`[0.0 ms, 0.0 ms, 0.0 ms]`**, `peak_open_decoders = 1`, 트리 피크 RSS **`190.03 MiB`**, `open_fds_end = 6`.
  - `SIGKILL` + 커밋 청크 1개 바이트 손상 → 자동 재개: `corrupt_chunks_rebuilt = 1`, 기준본 대비 **`0 LSB`**, 30분 원본 SHA-256 100% 불변.

### (B) 동결 최종 코드(`65df470`) 30분 15.23초 연속 소크 — 전 5종 워크로드 RSS 누락 0건 전수 감사
- 기존 `15dab28` 소크에서 `concurrency_and_cas`(128건)와 `sigkill_and_corrupt_recovery`(33건)의 `child_peak_rss_mb`가 `0.0`으로 누락되던 결함을 `_TreeRssMonitor` 10 ms 샘플링·`track_pid()`·`sample_now()`·`evaluate_rss_measurement()`로 근본 수정(`7f0fd91`)하고, 최종 동결 코드(`65df470`)로 **30분 15.23초(`1,815.23s`) · `1,439`회** 연속 소크를 재실행하여 원시 JSONL `1,439`줄 전수를 감사했습니다(`scratch/evidence_perf_final_soak_30m/{soak_summary.json, soak_iterations.jsonl, soak_jsonl_audit.json}`):

| 워크로드 유형 | 반복 수 | RSS 누락 | 샘플 수(최소/중앙) | 자식 피크 RSS (최소/중앙/최대, MiB) | 트리 피크 최대 (MiB) | 최대 동시 자식 | 판정 |
|---|---:|---:|---:|---:|---:|---:|---|
| `determinism` | `360` | `0` | `43 / 48.5` | `248.83 / 251.74 / 262.41` | `391.70` | `2` | **PASS (해시 불일치 0)** |
| `variable_edit_cache` | `360` | `0` | `29 / 32.0` | `286.28 / 291.56 / 300.50` | `427.92` | `3` | **PASS** |
| `long_multiclip_16` | `360` | `0` | `89 / 101.5` | `223.23 / 228.16 / 234.94` | `361.08` | `7` | **PASS (AV `0.0ms`, 디코더 1)** |
| `concurrency_and_cas` | `287` | **`0`** | `23 / 25.0` | `137.84 / 145.67 / 596.53` | **`721.61`** | `6` | **PASS (CAS 1승 2충돌)** |
| `sigkill_and_corrupt_recovery` | `72` | **`0`** | `64 / 72.0` | `288.53 / 321.69 / 329.59` | **`455.86`** | `3` | **PASS (`0 LSB` 복구)** |

- **전수 감사 요약**: `failures = 0`, `rss_omissions = 0`, `rss_unit = "MiB"`(100%), 부모 RSS `95.59 → 125.08 MiB` (최대 `129.28 MiB`, 상한 `768 MiB`), 전체 트리 최대 **`721.61 MiB`**, `open_fds = 5 ~ 7`, `orphan_ffmpeg = 0`, `temp_files_remaining = 0`, `sources_intact = true`.

---

## 3. 회귀 테스트 및 재현

기본 `pytest`에는 30분 소크를 강제하지 않으며, 빠른 복구·동시성·재시도 단위/통합 테스트로 회귀를 상시 검증합니다:

```bash
.venv/bin/python -m pytest -vv tests/frehm/test_phase6_resilience_and_recovery.py
# 짧은 스모크 (약 12초)
.venv/bin/python scripts/run_frehm_soak_30m.py --duration-seconds 5 --evidence-dir /tmp/frehm_soak_smoke
# 실제 30분(54,000프레임) 영상+오디오 장시간 검증 & SIGKILL+손상 자동 복구
.venv/bin/python scripts/verify_long_30min_video_and_recovery.py --output-dir /tmp/frehm_long30m
# 30분+ 전체 소크
.venv/bin/python scripts/run_frehm_soak_30m.py --duration-seconds 1815
```
