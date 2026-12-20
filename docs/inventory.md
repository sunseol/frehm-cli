# VEB 환경 및 인벤토리 기록 (`docs/inventory.md`)

- **작성일**: 2026-12-17
- **기준 문서(PRD)**:
  - `<external-starter>/VEB_Starter/VEB_Design_Audit.md`
  - `<external-starter>/VEB_Starter/VEB_Implementation_Guide.md` (v0.1)
  - `<external-starter>/VEB_Starter/veb_smoke.py`
- **벤치마크 저장소 경로**: `<benchmark-workspace>` (엔진 저장소와 분리된 독립 저장소)

---

## 1. 실행 환경 기록

| 항목 | 확인된 값 | 비고 |
|---|---|---|
| OS / 아키텍처 | `macOS-26.6.2-arm64-arm-64bit-Mach-O` | Apple Silicon |
| Python | `3.14.7` (`/opt/homebrew/bin/python3`) | [PRD 편차 메모] 지침서 §3은 3.12 권장, 시스템에 `python3.12` 미설치로 3.14.7 사용 (`>=3.10` 충족) |
| FFmpeg | `8.1.2` (`/opt/homebrew/bin/ffmpeg`) | `ffv1` (`gray` 포함), `libvmaf`, `videotoolbox` 지원 확인 |
| FFprobe | `8.1.2` (`/opt/homebrew/bin/ffprobe`) | 프레임별 `pts`, `time_base` 조회 지원 |
| Git | `2.50.1` | 독립 벤치마크 저장소 초기화 완료 |
| Python 패키지 | `pytest==9.2.0`, `jsonschema==4.26.0`, `psutil==7.2.2` | `requirements.lock`에 고정 |

---

## 2. `veb_smoke.py` 원본 무수정 실행 결과

원본 파일 `<external-starter>/VEB_Starter/veb_smoke.py`를 일절 수정하지 않고 워크스페이스(`<benchmark-workspace>`)를 작업 디렉터리로 실행했습니다.

### 2.1 `--self-test`
- **명령**: `python3 <external-starter>/VEB_Starter/veb_smoke.py --self-test`
- **종료 코드**: `0`
- **출력**: `{'M15': 'OK', 'M01': 'LENGTH', 'M02': 'FRAME_150', 'M12': 'FRAME_0'}`
- **판정**: 지침서 §1 기대값(`M15=OK, M01=LENGTH, M02=FRAME_150, M12=FRAME_0`)과 100% 일치.

### 2.2 진단 실행 2회
| 회차 | 상태 | check | `process_ns` | 증거 경로 | `in.mkv` SHA-256 | `out.mkv` SHA-256 |
|---|---|---|---:|---|---|---|
| 1차 | `PASS` | `OK` | `54,226,250` | `runs/B02-4qetyvqy` | `733e65c2...0a791f2` | `5adb019b...443d3463` |
| 2차 | `PASS` | `OK` | `53,605,792` | `runs/B02-67481e9a` | `d67415e7...3fdf3edd` | `d402e60a...a6cc37` |

- 두 실행 모두 `in.mkv`, `out.mkv`, `stderr.log`(0바이트), `result.json`이 보존되었습니다.
- Matroska 컨테이너 메타데이터 특성상 `in.mkv`/`out.mkv`의 파일 SHA-256은 회차마다 다르지만, 디코딩된 300프레임 픽셀과 `ffprobe`로 확인한 `time_base=1/1000`, `pts=[0, 33, 67, 100, 133, ...]`은 일관되게 확인되었습니다.
- 본 수치는 진단용이며 공식 순위나 성능 근거로 사용하지 않습니다.

---

## 3. 현재 CLI 소스 및 호출 경로 조사 현황

| 항목 | 상태 | 구분 (실행 확인 / 코드 추정 / 미확인) |
|---|---|---|
| 현재 CLI 저장소 경로 | `unknown` | 미확인 (독립 벤치마크 워크스페이스 `<benchmark-workspace>`에 소스 없음) |
| 설치 방법 / 버전 / 도움말 | `unknown` | 미확인 |
| 최소 성공 명령 / 종료 코드 | `unknown` | 미확인 |
| FFmpeg 호출 위치 및 옵션 | `unknown` | 미확인 |
| 재인코딩 횟수 / 임시 파일 / 캐시 경계 | `unknown` | 미확인 |

### 매핑 템플릿 (현재 CLI 접근 확보 시 작성)

| 사용자 요청 | CLI 옵션 | 내부 작업 | 외부 명령 | 결과 파일 | 확인 구분 |
|---|---|---|---|---|---|
| B02 `[300, 600)` 컷 | `unknown` | `unknown` | `unknown` | `unknown` | 미확인 |

---

## 4. PRD 기준 변경/편차 주석 로그

- **[2026-12-17 / 환경]** 지침서 §3은 초기 구현에 Python 3.12를 권장하나, 현재 머신에 `python3.12`가 없고 Homebrew Python `3.14.7`이 기본 설치되어 있어 Python 3.14.7로 `.venv`를 구성함. (`pyproject.toml`은 `requires-python = ">=3.10"` 유지)
- **[2026-12-17 / B02 PTS 규칙 고정]** 지침서 §4 및 §11의 요구("PTS 오류 사례를 추가하라. 정상 입력의 ID와 시간축을 모두 확인하라. 반올림 규칙과 허용 틱을 계획에 고정한다")에 따라 `plans/b02.json`의 `expect` 계약에 `pts_time_base: [1, 1000]`, `pts_rounding: "half_away_from_zero"`, `pts_tolerance_ticks: 0`을 명시적으로 고정함.
- **[2026-12-17 / 범위]**
  - 1차 완료(커밋 `2fd367a`): T01~T04 B02 범위(계약, 합성 데이터/매니페스트, 독립 정답/검증기, 결함 주입 시험) 및 CLI(`doctor`, `plan validate`, `fixtures build`, `verify-oracle`).
  - 2차 완료(커밋 `5928a95`): T05~T08 범위(격리 실행기·프로세스 그룹 타임아웃·M11 검출, `FFmpegAdapter` 및 어댑터 레지스트리, `bare`/`profiled` 분리 계측 및 오버헤드 산식, `SHA256SUMS` 원자적 봉인·비밀 마스킹·읽기 전용 `replay`) 및 CLI(`veb run`, `veb replay`).
  - 3차 완료(커밋 `a3cd1b3`): T09 통계 분석 시스템(프로젝트 단위 대응 부트스트랩 95% CI, 5단계 판정, 단측 95% 정확 이항 신뢰하한, 완수율·재시도 실패율, Holm-Bonferroni, 파레토 프론티어, 감사 문서 가중합 `66.95/79.55/90.20` 회귀 시험) 및 T10 대응 AB/BA 교차 실행기·정적 HTML/Markdown 보고서(`veb run <paired>`, `veb compare`, `veb report`).
  - 4차 완료(커밋 `28f8587`): 확장 로드맵 1~2번 — **B02 VFR 타임스탬프 지원**(`plans/b02_vfr.json`, 균형 이진 트리 `setpts` VFR 원본 생성기, 원본 PTS 목록 기반 VFR 독립 오라클, `FFmpegAdapter` VFR passthrough, `M_VFR_AVG_FPS_DRIFT` 결함 시험) 및 **T12 무작위 시험 생성기 기반**(`src/veb/challenges/` 레지스트리, `B02_CFR`/`B02_VFR` 결정적 PRNG 생성기, `veb challenge list|generate|run`).
  - 5차 수정(브랜치 `fix/veb-28f8587`, `VEB_Fix_Order.md` P0-A ~ P1-E 대응 완료):
    - **P0-A (마지막 표시 종료 시각 검증)**: `scenario_plan.schema.json`·`contracts/validator.py`에 VFR 종료 경계(`source_end_pts_ticks`, `last_frame_duration_ticks`, `vfr_time_base`)와 `end_time_tolerance_ticks` 추가, `oracle/b02.py`에 CFR 유리수 종료 시각 및 VFR 배타적 경계/근거 누락 검출 추가, `validators/b02.py`에 `v:0` 프레임/패킷 duration 교차 검증(`FAIL_END_TIME_MISMATCH` 등) 추가, `adapters/ffmpeg.py`·`fixtures/frame_id.py`·`cli.py`·`mutations/b02.py`에 `-enc_time_base` 정렬 및 `-bsf:v setts` 마지막 패킷 duration 보존 적용. 매니페스트 디스크 저장 경로를 상대 경로로 독립화.
    - **P0-B (M08 주입 실패와 검출 분리)**: `ffprobe -show_data` 기반 `v:0` 실제 페이로드 오프셋 식별 후 FFV1 v3 슬라이스 트레일러 16바이트 고정 시드 PRNG 비영 XOR 손상, 비디코드 오류(파일 누락/도구 부재/타임아웃/인수 오류) 배제 독립 사전검사, `INVALID_INJECTION` 분모 분리·게이트 보류(전부 무효 시 `null`), `WRONG_REASON`·`VALIDATOR_CRASH`·`ENV_ERROR` 분리 집계 및 `rejected_by_validator`/`matched_expected_reason` 반환, 별도 무손실 픽셀 손상 시험 `M08_PIXEL` 추가.
    - **P0-C (표본 부족 및 일반화 과장 방지)**: 기술 통계(`compute_paired_descriptive_stats`)와 4단계 공식 판정(`compare_paired_observations`) 분리, 1~2쌍 및 공식 계획 없는 3쌍 호출 `INCONCLUSIVE`/`generalizable=False`/`exploratory` 강제, `source_hash`·`lineage_group` 기반 독립 그룹 중복 제거, `paired_plan` 사전 근거 해시 고정 및 JSON·Markdown·HTML·CLI 보고서 일치.
    - **P1-D (9축 회귀 입력 복구)**: 기존 5축 예제를 합성 산술 예제로 명시하고 불변 9축 fixture(`tests/regression/fixtures/audit_9axis_scores.json`)와 정수 가중합/100 독립 검증·순서 불변성·단일 축 민감도·오류 거부 테스트 추가.
    - **P1-E (전수 검증 메모리 제한)**: `FrameStreamOracle` O(1) 지연 계산 및 4바이트 ID(90,000프레임 지원), `validators/b02.py` 디코딩 전 헤더 선검증·`_read_exact` 프레임 스트리밍·잘린/추가 프레임 분리 검출·스트리밍 `ffprobe`·인메모리 샘플 상한(16) 및 JSONL 스트리밍·`stderr` 분리·외부 타임아웃 워치독 회수 구현, `scripts/bench_validator_memory.py`로 900→90,000프레임 RSS 증가폭 `+0.234 MiB`(기준 `<= 32 MiB`) 실측 확인.
  - 6차 수정(브랜치 `fix/veb-28f8587`, `VEB_Reaudit_9967c68` R1~R3 대응 완료):
    - **R1 (세션과 실행 증거의 일치 검증)**: `paired.py` 실행 전 정규화 계획(`paired_plan.canonical.json`)과 해시(`paired_plan.sha256`)를 별도 봉인하고, `compare_paired_session()`에서 원문 해시 재계산·계획 필드(`delta`, 표본 요건, 순서, 비교 대상, 스케줄) 대조·쌍 수/인덱스/중복/교체 검증을 수행. 모든 상태·지표·완료율은 세션 요약이 아니라 각 run의 봉인된 `verdict.json`과 `metrics.json`에서 재구성하며, 누락·중복·불일치 시 `INVALID` 및 `official_aggregation_blocked=True`(완료율 `None`) 처리. `executor.py`는 입력 확인 이벤트(`input_hash_verified`)의 `sha256`을 `verdict.json`의 `input_sha256`에도 봉인하여 양쪽 일치를 교차 검증하며, 기존 레거시 실행에서 `input_sha256`이 누락된 경우 `official_judgment_held=True`로 공식 판정을 보류.
    - **R2 (동일 원본의 중복 집계 및 출처·독립성 모순 차단)**: `stats/analysis.py`의 독립 출처 집계를 Union-Find(서로소 집합) 기반 전이적 클러스터링으로 교체하여 `source_hash`·`lineage_group`·`project_id` 중 어느 하나라도 공유하면 하나의 독립 집합으로 병합. 동일 `source_hash`에 상충된 복수 `lineage_group` 할당, 동일 `project_id`에 복수 출처 매핑, 또는 `independence_verified=True`와 실제 클러스터 수 모순을 `independence_conflicts`로 검출하고 공식 판정을 `INCONCLUSIVE`(`E_CONFLICTING_INDEPENDENCE_CLAIMS`)로 차단. `source_hash` 출처 근거가 누락된 관측은 호출 플래그와 무관하게 `provenance_verified=False`, `analysis_purpose="exploratory"`, `official_eligible=False`, `generalizable=False`로 강등하며 공식 비교 요청 시 `INCONCLUSIVE`(`E_PROVENANCE_MISSING`)로 차단.
    - **R3 (영상 트랙 수·기본 트랙·`attached_pic` 정책)**: `scenario_plan.schema.json`·`contracts/validator.py`·`oracle/b02.py`에 `output.video_stream_count`(기본 `1`)와 `output.allow_attached_pic`(기본 `false`)을 추가하여 B02 기본 계약을 **재생 영상 1개 · 오디오 0개 · `attached_pic` 0개**로 명시. `validators/b02.py` Step 1 `ffprobe`에서 `stream_disposition=default,attached_pic`을 조회하여 재생 영상 수 불일치 시 `FAIL_VIDEO_STREAM_COUNT`, 복수 `default=1` 트랙 존재 시 `FAIL_MULTIPLE_DEFAULT_VIDEO_STREAMS`로 디코드 전 거부.
    - **`attached_pic` 처리 규칙**: `ffprobe`가 `codec_type == "video"` 및 `disposition.attached_pic == 1`로 보고하는 커버 아트/썸네일 첨부 스트림은 재생 영상 스트림과 분리한다. 기본 B02 계약(`allow_attached_pic=false`)에서는 부가 이미지 첨부 혼입을 막기 위해 `FAIL_ATTACHED_PIC_FORBIDDEN`으로 거부한다. 별도 시나리오가 `output.allow_attached_pic=true`를 명시한 경우에 한해 `attached_pic` 스트림을 재생 영상 수 집계와 디코드·PTS 검사 대상에서 제외하고, 검증된 단일 재생 영상 스트림의 정확한 `stream_index`만 선택하여 프레임·패킷·픽셀을 검사한다.
  - 7차 개발(브랜치 `fix/veb-28f8587`, `VEB_R1_B01_B03.md` R1 후속 + 공통 아키텍처 + B01 + B03 완료):
    - **R1 후속 (교차 세션 실행 귀속 검증)**: `paired.py`에서 실행 전 정규화 할당표(`paired_allocations.canonical.json`, `paired_allocations.sha256`, 행별 `allocation_digest` 및 고유 `allocation_id`)를 발급·봉인하고, `executor.py` `RunConfig.execution_context`로 전달해 시작 이벤트(`run_started`)와 봉인 전 `verdict.json`에 기록(`standalone` 실행과 구분). `compare_paired_session()`은 할당표·외부 기준 digest(`expected_allocation_table_sha256`/`reference_allocation_table_path`)·각 실행 `verdict.json`/`events.jsonl`/`env.json`을 일대일 대조하여 타 세션 동일 입력 교체·쌍 통째 교체·워밍업 혼입·역할 변조·세션 환경 메모 변조를 `E_SESSION_RUN_BINDING_MISMATCH`/`E_SESSION_WARMUP_IN_MEASURE`/`E_SESSION_ENVIRONMENT_MISMATCH`(`INVALID`, 공식 집계 차단)로 거부. 상대 경로(`run_rel_dir`) 해석으로 폴더 복사·이동 시 기존 판정 유지, 귀속 없는 레거시 세션은 탐색용(`official_judgment_held=True`)으로 열람.
    - **공통 시나리오 아키텍처**: `src/veb/scenarios/registry.py` 도입으로 `cli.py`, `runner/executor.py`, `runner/replay.py`, `adapters/ffmpeg.py`에서 B02 종속을 분리하고 `b01`/`b02`/`b03` 명시 등록(기존 B02 v1.0 계약·해시·CLI 100% 보존).
    - **B01 (기본 인코딩 B01-F & 동등 화질 B01-Q)**: `schemas/b01_plan.schema.json`, `plans/b01.json`, `plans/b01_quality.json`, 순수 Python O(1)-메모리 BT.709 `tv` `yuv420p` 합성 원본 생성기(`fixtures/b01.py`, `drawtext`/시스템 글꼴 미의존, `font_hash`·`roi_boxes`·`expected_positions` 기록, 5개 프로필), 독립 검증기(`validators/b01.py`: 스트림/색상 태그/표시 순서 PTS·종료 시각/올블랙/프레임 중복/1프레임 이동/색상 패치 변색/SSIM·PSNR 전역 MSE·ROI·선택 VMAF 및 `libvmaf` 부재 시 `UNSUPPORTED` 분기), 결함 주입(`mutations/b01.py`), 동등 화질 CRF 탐색(`scenarios/b01_quality.py`: 1차 격자 14..38 + 비단조 정수 세밀 탐색 + 유리수 경계/최소 영상 바이트/낮은 CRF 동률 선택 + 별도 `locked_reverify` 재측정 + `TARGET_UNREACHED` 처리).
    - **B03 (10클립 연결 B03-V / B03-AV / B03-VFR)**: `schemas/b03_plan.schema.json`, `plans/b03.json`, `plans/b03_av.json`, `plans/b03_vfr.json`, 독립 오라클(`oracle/b03.py`), 4바이트 big-endian `(clip_id, local_index)` + 48kHz 모노 `pcm_s16le` 펄스(클립별 첫 16샘플 `1000*(clip_id+1)`) + VFR 순환 간격 `[20,50,33,67]`ms 생성기(`fixtures/b03.py`, 순서 민감 `bundle_sha256` + 순서 무관 `source_set_hash`, 한글/공백 파일명 지원), 영상·오디오 분리 무손실 `concat` 어댑터(`scenarios/b03.py`), 전수 300프레임·9개 경계(±2프레임)·480,000샘플 PCM·오디오 패킷 PTS·VFR 종료 검증기(`validators/b03.py`), `J01~J11` 결함 주입(`mutations/b03.py`), 시드 1701~1720 생성기(`challenges/b03_generators.py`) 및 강제 종료 복구 검증.
  - 후속 로드맵(독립 재검수 완료까지 보류): `B04`(한글 자막) → `B06`(오디오·영상 싱크) → `B05`(이미지·레이어 합성) → `B07·B08`(부분 수정·캐시) → T12 비공개 시험 완성 → T14 경제성 분석. (현재 CLI 저장소는 추후 연결 예정)
- **2026-12-18 `VEB_3d0a751_Audit.md` 후속 수정 및 1080p 4종 증거 확보 (기준 `3d0a751`)**:
  - **수정 1 (B03-AV 오디오 패킷 시각 연속성)**: `src/veb/validators/b03.py`에 `validate_b03_audio_packets_timeline()`을 추가해 모든 `pcm_s16le` 패킷의 `size`(채널×2 배수), 누적 샘플 기반 1회 유리수 환산 기대 PTS(`origin + cumulative_samples / 48000`), 물리 오차 상한(다른 `time_base` 팽창 방지), 패킷 지속시간 및 종료 시각 검증(`FAIL_AUDIO_PTS_MISMATCH` 상세 필드 포함)을 구현하고 `tests/unit/test_b03_audio_timing.py`와 `J06_PTS_JUMP_250MS` 변이를 추가.
  - **수정 2 (B01 단일 프레임 대체 검출)**: `src/veb/validators/b01.py`에 3-프레임 O(1) 슬라이딩 윈도우 기반 이웃 프레임 오차 비교를 도입해 원본 변화량이 충분한 위치에서 후보가 현재 정답보다 이전/다음 정답과 더 잘 맞는 단일 프레임 대체를 `FAIL_SINGLE_FRAME_REPLACEMENT`로 검출(정적 화면·원본 반복 오탐 차단, 특정 파일명/좌표/인덱스 비종속). `tests/unit/test_b01_single_frame_replacement.py` 및 `B01_M05B_SINGLE_FRAME_REPLACE` 변이 추가.
  - **원본 정규화 디코딩 픽셀 해시 & 1920×1080 4종 개별 프로필**: `src/veb/fixtures/b01.py`에 FFV1 독립 디코딩 `yuv420p` 무손실 검증 및 `decoded_pixels_sha256` 기록 추가, 비트-동일 C-레벨 합성 가속 적용, 1920×1080 300프레임 4개 실행 계획(`plans/b01_1080p_{static_detail,fast_motion,low_light,color_pattern}.json`) 추가 및 실측 증거 확보.
- **2026-12-18 `VEB_d7fdcd3_review.md` 5차 감사 PSNR 정밀도 수정 & B04 한글 자막 100개 벤치마크 구현**:
  - **B01 PSNR 정밀도 수정 (`psnr_method_version = 2.0-exact-sse-yuv420p`)**: `src/veb/validators/b01.py`에 O(1) 메모리 8비트 `yuv420p` 프레임 쌍 스트리밍 정수 SSE 누적 계산기(`compute_exact_yuv420p_psnr_and_rois`)를 구현해 전체 Y·U·V 평면과 크로마 정렬 ROI의 정확한 `PSNR = 10 log10(255² × N / SSE)` 및 프레임별 최저 PSNR을 산출(`int64` 프레임 합 + Python 임의정밀도 `int` 누적). 과거 2자리 반올림 FFmpeg 로그(`parse_psnr_stats_file`)가 거짓 `exact_match=True`를 주장하지 못하도록 차단. 1080p 4종 재측정 시 독립 NumPy SSE(`precise.py`)와 `0.000000000 dB` 일치 확인.
  - **B04 한글 자막 100개 벤치마크 (`plans/b04.json`)**: 자체 포함 결정적 한글 조합형 글꼴 에셋(`assets/fonts/veb_hangul_gothic_v1.json`, M13 대체용 `veb_hangul_serif_alt_v1.json`, SHA-256 고정), 계약·스키마(`schemas/b04_plan.schema.json`, `contracts/b04.py`), 배경 픽스처(`fixtures/b04.py`, `decoded_pixels_sha256` 포함), 독립 오라클(`oracle/b04.py`), O(1) 스트리밍 검증기(`validators/b04.py`), M00/M01/M03/M04/M05/M05B/M12/M13 변이 스위트(`mutations/b04.py`), FFmpeg `overlay` 시나리오 등록(`scenarios/b04.py`) 구현.
- **2026-12-18 B05~B12 전체 시나리오 완성 및 T11~T16 병목·경제성·단일변수 프로토타입 완료 (기준 `61da6c2` 이후)**:
  - **기존 제품 CLI 보류 기록**: 사용자 확정에 따라 기존 제품 CLI가 부재하므로 임의의 대체 제품을 연결하지 않고 미측정 한계로 명시.
  - **B05 (10개 이미지 레이어 합성, 커밋 `607b4aa`)**: `plans/b05.json`, Porter-Duff Source-Over + BT.709 독립 오라클(`oracle/b05.py`), O(1) 스트리밍 검증기(`validators/b05.py`), 8종 변이(`M00/M01 누락/M09 순서역전/알파/위치/타이밍/단일프레임/영역밖손상`, TP=7/7 TN=1/1).
  - **B07·B08 (부분 수정·캐시, 커밋 `8da7c5e`)**: B07 한글 자막 1글자 변경(`plans/b07.json`, 전체 재렌더 717.1ms vs 닫힌 GOP 세그먼트 캐시 173.5ms, 4.13× 가속, TP=3/3 TN=1/1) 및 B08 이미지 10px 이동 후 복원(`plans/b08.json`, 전체 318.5ms vs 콘텐츠 해시 세그먼트 캐시 155.9ms, 복원 캐시 히트 37.7ms, 2.04× 가속, TP=4/4 TN=1/1), 양쪽 모두 M10 오래된 캐시 반환 오류(`FAIL_STALE_CACHE_RETURNED`) 검출.
  - **B06·B09 (오디오 믹싱 & 실제 4K 세로 쇼츠, 커밋 `fca7cee`)**: B06 48kHz 스테레오 PCM 음성+BGM 믹싱(`plans/b06.json`, 게인·채널분리·싱크·클리핑, M06 100ms 지연 포함 TP=4/4 TN=1/1), B09 실제 4K `3840×2160` → `1080×1920` 9:16 세로 쇼츠(`plans/b09.json`, 회전·크롭·화면비·ROI 패치, TP=4/4 TN=1/1).
  - **B10·B11 (반복 안정성 & 격리 강제종료 복구, 커밋 `f8b4970`)**: B10 동일 입력 8회/다양한 프로젝트 8회 분리·RSS 추세·시간/메모리 상한 검증(TP=3/3 TN=1/1), B11 독립 프로세스 그룹 `SIGKILL` 후 고아 프로세스 0건·임시 `.part` 정리·`attempt_id=2` 정상본 픽셀 해시 일치 검증(TP=4/4 TN=1/1).
  - **B12 (AI 연속 편집 10회, 커밋 `68da124`)**: `plans/b12.json`, 재현용 고정 이력 재생(`replay_fixed_history`)과 단일 세션 직접 실행(`agent_live_session`) 명시적 분리, 단계별 기대 상태 10/10·최종 영상/오디오·외부 유료 API 전면 금지(`external_api_calls=0`, `\$0.00`) 검증(TP=4/4 TN=1/1).
  - **T11~T16 단일 변수 프로토타입 및 경제성 분석 (`scripts/analyze_t11_t16_and_prototype.py`)**: B04 디스크 PNG 시퀀스 vs 인메모리 Raw RGBA 파이프 단일 변수 재비교(래스터 349.6ms→69.2ms, 전체 712.9ms→464.8ms, 1.53× 가속, 동일 검증 통과), 수정 횟수별(0/1/5/10/50/100회) 누적 비용 및 손익분기 민감도(세그먼트 캐시 시간 손익분기 1.55회 수정), 자체 엔진 범위 권고(전면 자체 엔진 비권고, FFmpeg 기반 얇은 세그먼트 캐시·파이프 오케스트레이션 권고, 제품 CLI 비교는 미측정으로 판단 유보).
- **2026-12-18 `31e113e` 독립 재검수 후속 강화 완료**:
  - **검증기 무결성 강화 (`a625eaa`)**: `validators/b10.py`, `validators/b11.py`, `validators/b12.py`에 계획 ID·`plan_sha256` 결합, 필수 필드·유한 숫자 범위, B10 반복 ID 순차성/다양성/시간 일관성, B11 시그널·`returncode` 일치/목록 정합성, B12 단계 순서·`action`·`params`·독립 상태 재계산·`final_state`·비용/호출/개입 합계 일치를 추가하고 누락 비용의 `0` 치환을 차단. `scenarios/b12.py` `live-step`/`live-finalize` 순차 실행 강제. 9건 감사 오통과 회귀 테스트(`tests/integration/test_audit_31e113e_validator_hardening.py`) 포함 22/22 통과.
  - **의존성 정합화 및 B07/B08 캐시 키 v2 (`8dd7512`)**: `requirements.lock`에 기존 `pyproject.toml` 선언 의존성 `numpy==2.5.5` 반영(신규 의존성 0건), `.venv` editable 경로를 `<repo-root>`으로 정렬. B07/B08 세그먼트 캐시 키가 원본 영상·폰트·레이어 PNG 실제 바이트 SHA-256 및 모든 인코딩/레이아웃 설정을 포함하도록 개선하고 `.tmp.*` 원자적 스테이징 + `.meta.json` 무결성 검증·손상 자동 복구(`tests/integration/test_b07_b08_cache_safety.py`) 추가.
  - **B10 30분 이상 전용 연속 소크 (`38046d5`)**: 짧은 16회 회귀(`plans/b10.json`)와 분리된 `scripts/run_b10_soak.py`(기본 `pytest` 비강제, 1.2s 단위 테스트 `tests/unit/test_b10_soak_profile.py`)로 실제 **1,830.07초(30분 30초) · 6,088회(동일 3,044 + 다양 3,044)** 연속 실행 완료 — 실패 0건, 동일 입력 해시 1종 일치, 부모 RSS `119.1→130.5 MB`(상한 512), 자식 RSS `74.6~83.6 MB`, `open_fds=5` 고정, 잔류 임시 파일 0건.
  - **실제 연속 10회 수정 실험 및 프로토타입 재측정 (`21583a6`)**: v2 캐시 적용 후 P1(B04 RGBA 파이프 `1.550×`), P2(B07 v2 캐시 `4.099×`), P3(B08 v2 캐시 `2.005×`) 재측정 및 냉간 최초 캐시 구축 포함 실제 연속 10회 수정(`8.143s` vs `3.552s`, `2.292×`, 2회차 역전, 선형 추정 `3.363s`와 `+5.6%` 차이 원인 규명) 완료. 요약 및 자체 엔진 판단은 [docs/veb_evaluation_summary.md](veb_evaluation_summary.md)에 정리.
- **2026-12-18 `frehm` 독자 영상 편집 엔진 본개발 완료 (`68e10b0` 이후)**:
  - **최종 목표 정정 반영**: 이전 VEB 경제성 NO-GO는 참고 자료로 보존하고, AI 에이전트가 임의 로컬 영상을 편집할 수 있는 독자 패키지 `src/frehm` + 설치 가능 `frehm` CLI + 공개 Python API를 신규 의존성 0건으로 구축. `src/frehm`은 `veb` 비의존 및 FFmpeg 편집 필터 래퍼(`-vf`/`-af`/`-filter_complex`) 전면 금지(AST/텍스트 자동 검증), 원시 프레임/PCM 코어는 FFmpeg 없이 실행·테스트 가능.
  - **구현 산출물**: 아키텍처·포맷·한국어 빠른 시작 문서(`docs/frehm_architecture.md`, `docs/frehm_project_format.md`, `docs/frehm_quickstart_ko.md`), 버전 JSON 스키마(`src/frehm/schema/project_v1.schema.json`), 자체 한글 조합형 글꼴(`src/frehm/assets/frehm_hangul_sans_v1.json`), 순수 코어(`timebase.py`, `core/{spatial,compositor,text,audio}.py`), 모델·원자적 일괄 편집/롤백/undo/redo/충돌·덮어쓰기 방지(`model.py`, `commands.py`), 순수 I/O PNG/WAV/InMemory/FFmpeg 스트리밍 계층(`media_io.py`), 지속 청크 캐시(`cache.py`), 렌더 엔진·프리뷰(`engine.py`), `frehm` CLI 및 외부 다운로드 없는 HD 한글 데모 생성기(`cli.py`, `demo.py`, `scripts/create_frehm_demo.py`).
  - **독립 VEB 외부 평가**: `src/veb/adapters/frehm_adapter.py` 및 `scripts/evaluate_frehm_with_veb.py`로 무수정 VEB 검증기 B01~B12 대조 실행 — 지원 12종(B01, B02_CFR, B03_AV, B04 한글 100자막, B05 10레이어, B06 오디오 믹싱, B07/B08 청크 캐시, B09 실제 4K→세로, B10 안정성, B11 SIGKILL 복구, B12 10회 AI 편집) 전원 PASS, `B02_VFR`은 CFR 타임라인 출력 설계에 따른 VFR 가변 출력 PTS 미지원 한계로 기록. `current-cli` 비교는 기존대로 보류(`E_ADAPTER_UNAVAILABLE`). 상세 결과는 [docs/frehm_evaluation_report.md](frehm_evaluation_report.md)에 정리.
- **2026-12-19 `13dd906` 독립 실사용 검수 결함 전면 수정 및 VEB B01~B12 13/13 완전 통과**:
  - **혼합 프레임률 AV 동기·분할 불변성·유리수 정규화**: 비디오 클립 `source_in`/`source_out`을 소스 고유 `probe.fps`·VFR PTS·스트림 시작 오프셋 기준으로 분리해 24fps→30fps 오디오 `+0.200s` 지연을 `0.000042s`로 수정; `split_clip`에 소스 FPS/서브프레임 위상(`source_in_phase_frames`), 분할 불변 페이드(`fade_in_offset`/`fade_out_tail`), 유리수 `Fraction` 키프레임 보간 적용(분할 전후 0-픽셀·0-샘플 차이); `trim_clip` `source_out` 단독 수정·유리수 `set_speed`·소스 초과 차단(`FREHM_E_INVALID_RANGE`) 및 `normalize_project_data()` 전 구간 정규화 완료.
  - **데이터 보호·동시 편집 CAS·`summary.revision`**: `.frehm_cache_marker.json` 소유 표식·위험 경로/심볼릭 링크 차단·엄격 정규식 소유 파일 삭제로 `cache clear`의 무관 파일 보호; `init`/`demo` 기본 덮어쓰기 차단(`--force`만 허용); POSIX `fcntl.flock(LOCK_EX)` 기반 `transactional_project_update`로 동시 4프로세스 `edit --expected-revision` 경합 1승 3충돌 보장; `edit`/`undo`/`redo` `summary.revision` 일치 수정.
  - **`B02_VFR` 해결 및 스트리밍 메모리·디코더 회수**: 순수 Python Matroska(EBML) VFR 먹서(`src/frehm/core/mkv_vfr.py`) + `--timing-mode vfr_passthrough`로 무수정 VEB `B02_VFR` PASS(VEB B01~B12 **13/13 전원 PASS** 달성); `WavAudioIO.read_range_stereo_f64`·`FFmpegMediaIO.read_audio_pcm_range`·2초 블록 스트리밍 믹서(`mix_audio_to_wav_streaming`) 및 종료 클립 디코더 즉시 회수(`peak_open_decoders == 1`) 완료. `current-cli` 비교는 기존대로 보류.
- **2026-12-19 `1a58744` 후속 독립 검수 2건 수정 및 제품 전용 `frehm-*.whl` 분리**:
  - **WAV 헤더 전용 프로브 & 로컬 범위 읽기**: `WavAudioIO.probe_header()` 도입으로 `InMemoryMediaIO`·`FFmpegMediaIO` WAV 프로브 시 전체 디코드 제거 및 모노 `1ch` 정확 보고, `InMemoryMediaIO.read_audio_pcm_range` 로컬 `.wav` fallback 범위 읽기 적용. 30분 48kHz 모노 WAV 4초 720p 렌더 `peak_rss_mb` `2168.12 MB` → `199.08 MB`(5초 WAV `200.78 MB` 동등, 출력 SHA-256 동일, `inspect`/`edit`/`preview`/`render` 전체 WAV 디코드 0건).
  - **양/음 스트림 시작 오프셋 AV 동기**: `engine.py` `_build_streaming_audio_specs` 부호 있는 `v_in_sec - audio_start_time_s` 선행 무음 삽입 및 `MediaProbe.format_start_time_s` 기반 `FFmpegMediaIO.read_audio_pcm_range` `-ss` 보정. `a.mkv`(`audio_start=0.4s`) `0.9000417s`(+0.042ms), `v.mkv`(`video_start=0.4s`) `0.1000417s`(+0.042ms), 분할·부분 프리뷰·트림·배속·2초 블록 경계 전체 동치 검증.
  - **제품 전용 `frehm-0.1.0-py3-none-any.whl` 및 VFR 제약 명시**: 루트 `pyproject.toml` VEB 호환 유지 + `packaging/frehm/pyproject.toml`·`scripts/build_frehm_wheel.py`로 `veb` 0건 독립 휠 빌드 및 `veb` 미설치 격리 venv 검증 완료. `docs/frehm_quickstart_ko.md` 및 `docs/frehm_evaluation_report.md`에 `--timing-mode vfr_passthrough`의 1ms 정밀도 MKV 전용·오디오 믹싱 미지원 제약 명시.
- **2026-12-19 Phase 1 오픈소스 4개 엔진 공정 비교 완료 (기준 `4e2b7cf`)**:
  - 격리 비교 전용 Docker 이미지(`docker/oss_compare/Dockerfile`, `frehm-oss-compare:local`, Debian 13 arm64) 및 VEB 실제 어댑터(`src/veb/adapters/mlt.py`, `src/veb/adapters/gstreamer.py`, `registry.py`), 교차 반복 벤치마크 하니스(`scripts/benchmark_oss_engines.py`) 구축.
  - 동일 환경 실측 결과(`docs/phase1_oss_comparison_report.md`): `FFmpeg 7.1.6`(B01~B09 전수 PASS), `Frehm 4e2b7cf`(B01~B09 전수 PASS이나 B03 21.6×·B09 9.6×/RSS 3.5×·B05 3.15× 병목 확인), `MLT 7.30.0`(B01/B06 PASS, B02_CFR/B03_AV 내부 YUV422 1-LSB 변형 FAIL, B05 BT.601 색편차 FAIL, B09 프로파일 선리사이즈 FAIL, B02_VFR/B04/B07/B08/B11/B12 UNSUPPORTED), `GStreamer/GES 1.26.2`(B01/B06 `0.034s`/B09 `0.846s` PASS, B02_CFR/B03_AV `GRAY8` 협상 오류 FAIL, B05 GES 1f 경계 오차 및 `15.46s` FAIL, B02_VFR/B04/B07/B08/B11/B12 UNSUPPORTED). `current-cli`는 보류 유지.
- **2026-12-19 Phase 2 자체 네이티브 C11 CPU 코어 및 I/O·시크·파이프라인 최적화 완료**:
  - `src/frehm/native/frehm_native.c` + `__init__.py`(C11 + POSIX `pthread`, 제로 외부 의존성, 순수 NumPy 폴백) 및 패킷 헤더 전용 `ffprobe`, 공유 `probes_cache`, 병렬 프로브/오디오 I/O, 인트라 전용 정밀 입력 시크, 바운디드 인코더 파이프 큐, 자산 SHA-256 메모이제이션 적용.
  - 최종 출력 경로 전후 실측(`docs/phase2_cpu_optimization_report.md`, macOS M1 Max): `B09` 4K `4.659s→0.829s`(5.62×, RSS `611→154 MB` -74.7%), `B07` 부분캐시 `0.812s→0.176s`(4.61×), `B08` 부분캐시 `0.397s→0.136s`(2.93×), `B03_AV` `2.168s→0.820s`(2.64×), `B01` `1.355s→0.644s`(2.11×), `B05` `0.496s→0.338s`(video_render 2.13×), VEB B01~B12 13/13 전원 PASS.
- **2026-12-19 Phase 3 macOS 실제 Metal GPU 셰이더 합성기 완료**:
  - `src/frehm/native/frehm_metal.metal` + `frehm_metal.m` + `metal.py` 구현 및 `engine.py`/`cli.py`(`--backend {auto,gpu,cpu}`, `frehm backends`)·독립 `frehm-*.whl` 연동. 강제 `gpu` 선택 시 Metal 부재면 `FREHM_E_GPU_UNAVAILABLE` 명시적 오류(CPU 대체 금지).
  - Apple M1 Max 실기 실측(`docs/phase3_metal_gpu_report.md`): 1080p 10레이어 **`1010.8 FPS`**(`0.312ms/f`, vs C11 `1.22×`, vs NumPy `6.22×`, 오차 `0 LSB`), 4K→1080×1920+10레이어 **`595.1 FPS`**(`0.596ms/f`, vs C11 `1.51×`, vs NumPy `60.76×`, 오차 `0 LSB`), VEB `B05`/`B09` GPU·CPU 모두 PASS.
- **2026-12-19 Phase 4 실제 타임라인 실시간 영상·음성 프리뷰 재생 완료**:
  - `src/frehm/preview_player.py`(`RealtimePreviewSession`, `create_live_preview_http_server`) + `frehm play` CLI(`--web`, `--interactive`) 구현(사전 내보내기 없는 라이브 합성·프레임 동기 오디오 슬라이싱).
  - HD 1280×720 30fps 실측(`docs/phase4_realtime_preview_report.md`, Apple M1 Max): 실시간 최대 처리량 GPU **`487.71 FPS`**(`1.938ms/f`) / CPU **`421.92 FPS`**(`2.337ms/f`), 첫 프레임 `46.87ms`(CPU)/`153.64ms`(GPU), 시크 중앙값 `67.3~68.0ms`, AV 동기 오차 `0.0000ms`, 라이브 편집 반영 `71.9~73.0ms`, 무손실 내보내기 프레임 동치 **`0 LSB`**.
- **2026-12-19 Phase 5 AI 에이전트 상태 선택 조회·변경분 응답·배치/캐시 효율화 완료**:
  - `src/frehm/agent_api.py` + `cli.py`(`frehm query`, `frehm edit --response-mode {full,delta,concise} --compact-json`, `frehm render --concise --compact-json`) 및 결정론적 로컬 토크나이저(`local_bpe_approx_v1`, 외부 유료 API 0회 / \$0.00) 구현.
  - 동일 12회 HD(720p, 30자막+4오버레이+BGM) 편집 실측(`docs/phase5_agent_efficiency_report.md`): 최종 상태 100% 동일·무손실 프레임 오차 `0 LSB`, 12턴 원시 토큰 `787,394→5,516`(**-99.30%**), 멀티턴 누적 토큰 `3,723,320→36,757`(**-99.01%, 101.3×**), 캐시 재사용률 **80.0%**(96/120), CPU 시간 `2.12×` 절감; 3체크포인트 배치 시 누적 토큰 `5,574`(**-99.85%, 668.0×**), 벽시계 `3.69×`, CPU `5.00×`.
- **2026-12-19 Phase 6 실제 `frehm` 30분+ 연속 부하·긴 다중 클립·강제중단/손상 자동 복구 완료**:
  - `src/frehm/cache.py`/`engine.py`/`cli.py`: PID 생사 확인 기반 안전 임시파일 정리(`pid_is_alive`, 동시 워커 스테이징 파일 보호), 죽은 PID `.part`/`.audio_*.wav` 자동 회수, 전 경로 제한 재시도(`--max-retries`, 최대 5회 + 비일시적 오류 즉시 실패), `RenderResult` 복구 텔레메트리(`retries_used`/`corrupt_chunks_rebuilt`/`stale_temps_cleaned`), 미참조 자산·`samefile` 덮어쓰기 보호 강화.
  - 실제 `frehm` 제품 30분 15.8초(`1815.8s`) 연속 소크(`scripts/run_frehm_soak_30m.py`, `docs/phase6_soak_and_recovery_report.md`): **1,267회 · 실패 0건** — 결정성 317/317(불일치 0), 가변 캐시 317/317, 16클립 48초+30분 WAV 트림 317/317(`peak_open_decoders=1`, AV 싱크 오차 `0.0ms`), 동시성+CAS 252/252, `SIGKILL`+캐시 손상 자동 복구 64/64(0-LSB 기준 해시 일치); 부모 RSS `117.6→122.4 MB`(Δ`+4.85 MB`), `open_fds 9~11`, 고아 FFmpeg 0건, 잔류 임시파일 0건.
- **2026-12-19 Phase 7 CI 자동 회귀/성능 게이트, 최신 엔진 전면 재비교 및 경제성 재평가 완료**:
  - `ci/perf_quality_baseline.json`, `scripts/run_ci_gate.py`, `.github/workflows/ci_frehm_gate.yml`, `tests/frehm/test_ci_gate.py`: 정적검사+`pytest`+HD 프리뷰 FPS+에이전트 토큰+VEB B05/B07/B09 품질·성능·RSS 기준선 게이트 구축. 로컬 실제 PASS(`exit 0`, 50/50 pytest, HD `377.06 FPS`, B07 `0.165s`, B09 `0.878s`/`831.9 MB`) 및 의도적 회귀 3종(`latency`/`rss`/`quality`) 차단(`exit 1`) 실증.
  - 4K 디코더 스레드·버퍼 제한(`media_io.py` `-threads 2` + `4 MiB` 상한)으로 macOS B09 Peak RSS `1068.1→844.2 MB`(-21.0%)·`0.871→0.815s` 개선.
  - 최신 엔진 전면 재비교(`docs/phase7_ci_and_economics_report.md`): Linux Docker 4-엔진 비교에서 `Frehm` B01~B09 **8/8 PASS**(MLT 2/8, GStreamer 3/8), **B04 한글 100자막 `1.583s`로 FFmpeg `1.836s` 대비 13.7% 우위(1위)**, `4e2b7cf` 대비 B09 `3.46×`·B03 `2.05×` 개선; macOS VEB **13/13 PASS**, B07 부분 캐시 `0.165s`(FFmpeg 전체 `0.723s` 대비 `4.38×`). 단발 무캐시 CLI 불리 결과 전면 공개 및 하이브리드 자체 코어 **조건부 GO**(Mid Tier 월 904~1,883세션 손익분기, 코덱/컨테이너 자체 개발은 NO-GO) 확정.
- **2026-12-19 Phase 8 상용 적용 검증·운영/라이선스 문서·목표 1~18 재확인 및 최종 클린룸 패키징 완료**:
  - `tests/frehm/test_phase8_commercial_readiness.py`: 레거시 `4e2b7cf` v1.0 프로젝트 하위 호환, 손상/잘린 미디어·비정상 JSON 구조화 오류, 한글·공백 경로/혼합 FPS/무음 입력, 안전 경로·심볼릭 링크·기본 덮어쓰기 금지·취소 복구 검증.
  - `docs/frehm_operations_and_licensing.md` (독립 휠 설치, LGPL/GPL 코덱 I/O 라이선스 경계, 안전 기본값·권장 리소스 상한, 장애 대응 런북) 및 `docs/frehm_goal_verification_matrix.md` (목표 1~18 전체 달성 증거·제약 매트릭스, `current-cli` 보류 명시) 작성.
- **2026-12-19 `87fecca` 독립 검수 후속 4대 항목(Audit Item 1~4) 전면 보완 완료**:
  - **Item 1 (`cb4df5f`, Phase 4 목표 11)**: `preview_player.py` 프레임당 FFmpeg 호출을 1초 단일-플라이트 오디오 LRU 블록 캐시(최대 16블록)+선읽기·세대 무효화로 교체해 250f 한국어 HD 데모 Metal GPU `30.11 FPS` / C11 CPU `30.12 FPS` (`0` drop, `0` underrun, 실측 AV p95 `2.13ms`, unpaced `349~410 FPS`) 달성; 로컬 HTTP 웹 UI를 `/api/frame.rgba` + `/api/audio.pcm` + Web Audio API 마스터 클럭 + `AnalyserNode` RMS로 고도화하고 실제 Google Chrome CDP 자동화로 250f 완주(`223` painted, `20` PCM 청크, max RMS `0.166`, AV median `8.0ms`, 라이브 편집 `144.5ms`, 스크린샷 3장) 실증; `render_frame`/`render_preview`/`render` 범위 초과(`--frame -2/600`) 거부.
  - **Item 2 (`66db115`, Phase 5 목표 13 & 경제성)**: 제품 의존성 추가 없이 임시 격리 환경에서 공식 `tiktoken 0.14.0`(`o200k_base`, BPE SHA-256 검증)으로 12턴 원문 UTF-8 트랜스크립트 재계산; 현실적 `4e2b7cf`+캐시 베이스라인 대비 공정 1:1 비교 `144,050 → 28,337 tok`(-80.33%, `5.08×`, 영상 `0 LSB` & 오디오 `0.0` 완전 동치, 배치 모드 `3,815 tok` 별도 분리) 및 Mid Tier 월 `28,889~60,185`세션 손익분기/NO-GO 구간 명시.
  - **Item 3 (`ce81be3`, Phase 6~7 목표 14·16·17)**: Blackman-Harris Windowed-Sinc 오디오 리샘플러(2초 블록 경계 오버랩 연속 처리, 44.1k→48k **`86.27 dB` 4개 엔진 1위**, FFmpeg +2.23 dB, `4e2b7cf` +71.07 dB) 및 C11(타일 수직패스·회전 스트라이드·64 MiB 스크래치 재사용)/Metal/NumPy 2-pass Lanczos-3 영상 리샘플러(1080p→720p **`48.648 dB / SSIM 0.99992`**, `4e2b7cf` +14.20 dB, FFmpeg 기본 +1.09 dB, Linux B09 `3.71s→2.52s` -32.1%) 구현; 실제 30분(54,000f, 122.86 MB) H.264/AAC 영상 프리뷰·컷/자막/믹싱(AV `0.0ms`, 트리 RSS `162~187 MB`)·`SIGKILL`+손상 자동 복구(`0 LSB`) 및 `_TreeRssMonitor` 보정 실증; CI 게이트 v2로 macOS 및 순수 `python:3.12-slim` Docker GitHub Actions 워크플로 통과(`exit 0`)·회귀 차단(`exit 1`) 및 VEB 13/13 PASS 확인.
  - **Item 4 (Phase 8 목표 18)**: `preview`의 `temp-preview.png -> placeholder.png` 심볼릭 링크 덮어쓰기 결함 및 `render`/`init`/`edit`/`undo`/`redo`/`demo`/`PngImageIO`/`WavAudioIO`/직접 심볼릭 링크 부모 전수 차단(`check_safe_output_path`, TOCTOU 재검증); `model.py` `ENFORCED_RESOURCE_LIMITS` 하드 상한(`FREHM_E_RESOURCE_LIMIT`) & `render`/`preview` `--timeout-s`(`FREHM_E_TIMEOUT`); HTTP 프리뷰 루프백 기본·`--allow-non-loopback`·Host/Origin/세션 토큰/413/429/PCM 상한; `docs/frehm_operations_and_licensing.md` 권장 vs 강제 분리 및 `docs/frehm_goal_verification_matrix.md` 사용자 원문 목표 1~18 복원.
- **2026-12-19 `15dab28` 후속 4대 성능·시크·RSS 계측·잔여한계 개선 완료 (`85bb216` → `7f2901f` → `7f0fd91` → `65df470`)**:
  - **항목 1 (`85bb216`, 무캐시 단발 렌더)**: PEP 562 지연 임포트·고속 스키마 경로(`import frehm.cli` `144.4→24.7ms`), Metal 2-pass Separable Lanczos-3 + `.metallib` 해시 캐시, 비동기 2~3슬롯 선읽기 디코더, 한글 글리프 캐시, 4블록 오디오 선읽기 적용. 5회 교차 무캐시 실측(`15dab28` 대비): `B01` -26.5%, `B03_AV` -27.6%, `B04` -55.7%, `B05` -35.3%, `B09_4K` -52.7%(`2.47→1.17s`), `Korean_HD_250f` -32.9%.
  - **항목 2 (`7f2901f`, 30분 H.264/AAC 랜덤 시크)**: 인터프레임 키프레임 기반 정확 입력 `-ss` 시크 + 안전 순차 폴백, 2단계 오디오 하이브리드 시크, `RealtimePreviewSession.close()` 프리페치 풀 정리. 실제 30분(54,000f, `bf=2`, `GOP=90`) 콜드 `29:50` **`10,253.65 ms → ~101 ms`** (`verify_long30m` `89.60 ms`, ~100× 단축, 독립 순차 오라클 5/5 `0 LSB`, 인덱싱 `0.0 ms`, `orphan=0`).
  - **항목 3 (`7f0fd91`, 소크 RSS 계측 전수 보완 + 최종 30분+ 소크)**: `_TreeRssMonitor` 10 ms 샘플링·`track_pid()`·`sample_now()`·`evaluate_rss_measurement()`·`MiB` 단위로 전 5종 워크로드 누락 차단. 동결 최종 코드(`65df470`) 30분 15.23초 **`1,439`회 실패 `0`건·RSS 누락 `0`건**(`concurrency_and_cas` 287회 트리 피크 `721.61 MiB`, `sigkill_and_corrupt_recovery` 72회 트리 피크 `455.86 MiB`, 원시 JSONL `1,439`줄 전수 감사 통과).
  - **항목 4 (`65df470`, 잔여 한계·문서 교정·CI v3)**: 고배율 정수(`>=3×`) 정밀 박스-면적 적분(C11/Metal/NumPy `0 LSB` 동치, Docker 4K→960×540 무손실 **`30.238 → 60.156 dB` 4엔진 1위**, wall -23.5%), 웹 프리뷰 병렬 프리워밍+HTTP/1.1 Keep-Alive(실 Chrome 250f **`dropped=0`, `unique_frames_painted=250/250`, `painted_frames=251`, `first_frame_ms=137.57ms`**), `B07`/`B08` 부분 대 부분·전체 대 전체 공정 분리 실측, CI 게이트 v3(4:1 PSNR·긴 GOP 시크·RSS 누락 차단), 경제성·MiB 단위 전 문서 정합화 및 종합 보고서 [docs/perf_15dab28_optimization_report.md](perf_15dab28_optimization_report.md) 작성. `current-cli` 비교는 기존대로 보류.
