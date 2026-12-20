# Frehm Rust 후속 최적화 보고서 (R7 — Review2 최종 보완판 · 기본 전환 완료)

작성일: 2026-12-20 · 작업 브랜치: `fix/veb-28f8587` · 전환 기준 커밋: `945e209` (제품 소스 `08f4ce3`, 원격 Actions `50565746977` 양 CI 통과) · 발주서: [docs/frehm_r7_optimization_order.md](frehm_r7_optimization_order.md) · 직전 기준판(역사적 기준선): R6 (`47a5ce9309f382cd36ca0c5df4d0e3283b6646a8`)

---

## 1. Review2 최종 기본 전환 상태 및 핵심 판정 요약

> **기본 전환 완료 (`R7_CUTOVER_DONE`)**: 사용자 GO 승인에 따라 프로젝트 기본 실행판 `.venv/bin/frehm`을 직전 R6(`3d64d61b...`)에서 검증된 R7 Review2 바이너리(`runs/optimization/20261220-r7-review2/packages/frehm-macos-arm64`, SHA-256 `850c3d31a49332b73e23b0dfb99385ebb1ab8561f7b3976be22c1c7b1ab6ccbf`)로 원자적 교체 완료했습니다.
> - **전환 증거 및 백업**: `runs/optimization/20261220-r7-cutover/cutover_record.json` (`SHA256SUMS` 4/4 OK), 직전 R6 실행 백업 `runs/optimization/20261220-r7-cutover/backup/frehm.r6.bak` (`3d64d61b...`), 전환 전 샘플 프로젝트 사본 `backup/sample_project_before_cutover.json`, 설치본 직접 통합 테스트 20/20 PASS(`pytest_installed_20.log`), 13개 CLI·부분 캐시 재사용·미리보기 PASS, R6/R7/Python 양방향 JSON 0-LSB 일치(`d1b73a29...`), 격리 롤백(R7→R6→R7 및 원본 Python 백업) PASS.
> - **불변 보존 및 구분**: 시스템 전역 경로 미변경, `rust/target/release/frehm`은 Cargo 재빌드 산출물로 기본 실행판(`.venv/bin/frehm`) 및 고정 보존 아카이브와 구분됩니다. R6 패키지(`runs/rust-migration/20261220-rust-final-r6/packages/`), 원본 Python 백업(`cbdeba7a...`), Python 검증기(`.venv/bin/python -m frehm.cli`), 1차 R7 아카이브(`runs/optimization/20261220-r7-candidate/SHA256SUMS` 228파일) 및 Review2 아카이브(`329파일`)는 100% 불변 보존되었습니다.
> - **숫자 목표 미달 공개 유지**: `B01_HD_uncached`의 1차 숫자 목표 미달(8/9 달성, `-8.16%` vs `10%`)은 전환 이후에도 숨기지 않고 그대로 공개·검증기 출력에 유지됩니다.

| 구분 | 경로 (로컬 보존) | SHA-256 | 비고 |
|---|---|---|---|
| **현행 기본 실행판 (R7 Review2 macOS arm64)** | `.venv/bin/frehm` (원본 고정 사본: `runs/optimization/20261220-r7-review2/packages/frehm-macos-arm64`) | `850c3d31a49332b73e23b0dfb99385ebb1ab8561f7b3976be22c1c7b1ab6ccbf` | 기본 전환 완료 (`R7_CUTOVER_DONE`), 아카이브 `frehm-macos-arm64.tar.gz` (`50947f3e5f967a6396cb58509ad89896c096ff038b239911ea3a2366adf9c527`) |
| **R7 Review2 패키지 (Linux aarch64)** | `runs/optimization/20261220-r7-review2/packages/frehm-linux-aarch64` | `aab97113631605b4a3d7df6f2c531dbb087a6b52b51fe31b54c7eb2ae8414bce` | 아카이브 `frehm-linux-aarch64.tar.gz` (`4f23bba87e9e5f93263d5e2d01a679e22833dcf53b33c8620bff3d1a008bb1bd`) |
| **직전 기준판 R6 백업·패키지 (macOS arm64, 불변)** | `runs/optimization/20261220-r7-cutover/backup/frehm.r6.bak` · `runs/rust-migration/20261220-rust-final-r6/packages/frehm-macos-arm64` | `3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f` | 즉시 복구용 R6 고정 사본 보존 (`rust/target/release/frehm`은 빌드 산출물로 별도 구분) |
| **직전 기준판 R6 (Linux aarch64, 불변)** | `runs/rust-migration/20261220-rust-final-r6/packages/frehm-linux-aarch64` | `b2df33340ce9c1f4962fa1086ad1acbfa78367ca3e34110ff591114f44eb80cd` | 기존 R6 증거·`SHA256SUMS` 불변 |
| **고정 비교군 Python `65df470`** | `/tmp/frehm_ref_65df470/.venv_ref/bin/python -m frehm.cli` | 커밋 `65df470ad584056e6fa2f9e6cfa19c648397cd75` | 불변 보존 (원본 Python 진입점 백업 `cbdeba7a...` 보존) |
| **비교군 FFmpeg** | `/opt/homebrew/Cellar/ffmpeg/8.1.2_1/bin/ffmpeg` | `dad4b30b36a1a999bfa4b6ffbde138bd17ee496c69e12eef638227dff2c6415c` | 동일 호스트·동일 입력·동일 코덱 설정 |
| **1차 R7 아카이브 (반려·보존)** | `runs/optimization/20261220-r7-candidate/packages/frehm-{macos-arm64,linux-aarch64}` | macOS `5f824b9eb1ec950c616a6c278c8cd8203d7b07d80636d156a4b1af1f3e020829` / Linux `5a461fd779d6d4e051e743816b7cf24cdb89937230e296201489fc4d3641d2bc` | 하단 §8 아카이브 분리 보존 (`SHA256SUMS` 불변) |

### 3계층 판정 요약 (계약·스위트 합격 대 숫자 목표 미달 분리)
- **자동 교차 검증기 종합 판정 (`scripts/verify_r7_report_consistency.py`)**: **`overall_verdict: "CONTRACT_PASS_NUMERIC_SHORTFALL"`** (`ok: false` — 개별 숫자 목표 1건 미달을 숨기지 않음; `artifact_and_report_consistency_ok: true`, `formal_suite_and_contract_ok: true`, `all_numeric_targets_achieved: false`).
- **계층 1 — 아티팩트·보고서·불변성 일관성 (`artifact_and_report_consistency_ok`)**: **PASS** (`runs/optimization/20261220-r7-review2/SHA256SUMS` 329개 파일, CSV/JSON 중앙값·해시 일치, R6 및 1차 R7 불변성 확인).
- **계층 2 — 정식 스위트·AI·호환성 계약 (`formal_suite_and_contract_ok`)**: **ALL PASS (8/8 계약 통과)**
  - `full_r2_suite/r2_nonsoak_summary.json`: **`ok: true`** (894.93s, 기준 완화 없음)
  - `ai_12turn_compare.json`: **`ok: true`** — **`video_0lsb_exact_match: true`** (300/300 프레임 raw YUV SHA-256 `2144e2c086f47b0d...` 고정 Python `65df470`과 100% 동일), `audio_pcm_max_abs_diff: 0.0`, `full_semantic_state_match: true`, 12턴 총 소요 `5.5547s` (Python `9.9286s` 대비 `1.787x`)
  - `head_to_head/r7_head_to_head_summary.json`: **`contract_ok: true`** — `B01`(90f)·`B04`(150f)·`B05`(90f)·`Korean_HD_250f`(250f)·`B09_4K_GPU`(60f) 전 프레임 R6 대비 **0-LSB 완전 일치 (`PSNR 99.00 dB, MAE 0.0, max_diff=0`)**, `B03_AV` 300f 원본 10개 클립 대비 0-LSB·PTS·PCM 완전 일치, `B09` 무손실 FFV1 & `preview` 0-LSB 보호(경계 테스트 2종 포함 통합 20/20 PASS), 1비트 손상 복구 0-LSB PASS, 전 워크로드 유의한 속도 회귀 **0건** (Metal GPU 비회귀 포함).
  - 양 OS CI v3 정상 PASS(위반 0) 및 `--inject-regression` 차단(RC=1, 위반 2), Zero-Python 클린 설치 13/13 CLI, 격리 롤백 드릴 9/9 PASS, **양 OS 30분 이상 연속 소크 합계 `8,612회`** (실패 0 / RSS 누락 0 / 고아 0 / 100% 결정론적).
- **계층 3 — 발주 숫자 목표 (`all_numeric_targets_achieved: false`, 8/9 달성 / 1건 미달)**:
  - **달성 (8/9)**: `B09_4K_CPU` **`-29.86%`**, `B09_CPU` **`-32.37%`**, `B03_AV` 무캐시 **`-33.24%`**, `B03_AV` VEB **`-38.34%`** (FFmpeg 추월), `B06` **`-59.44%`** (FFmpeg 추월), `B08_move` **`-42.23%`** (FFmpeg 추월, 최대 RSS도 R6 `110.86 MiB → 61.83 MiB`로 `-49.03 MiB` 절감), `B08_restore` **`-44.75%`** (FFmpeg 동등), `B02_VFR` **`-40.83%`** (FFmpeg 추월).
  - **미달 (1/9, 계약 위반 아님)**: `B01_HD_uncached` **`-8.16%`** (`296.5ms → 272.3ms`, 95% CI `1.078x ~ 1.095x` 통계적 유의 개선, 90/90f 0-LSB, FFmpeg `272.6ms`와 동등; 10% 숫자 목표 대비 `1.84%p` 미달 — §2.5 대안 실험 및 §5.2 물리적 하한에 투명 보고).

---

## 2. 1차 검수 반려 항목 근본 해결 내역 (`bb2c425`, `08f4ce3`)

1차 후보(`ad76ce8`) 검수에서 지적된 4개 항목을 검증기·임계치 변경 없이 **제품 코드에서만** 근본 해결했습니다.

### 2.1 `B01` BT.601→BT.709 색 행렬 손상 수정 (`PSNR 24.22 dB → 99.00 dB`, 90/90f 0-LSB)
- **원인**: 1차 후보 `libav_shim.c`가 입력·출력 포맷이 모두 `AV_PIX_FMT_YUV420P`일 때 입력 색공간(BT.601/unspecified)을 변환하지 않고 그대로 통과시킨 뒤 출력 VUI 태그만 `bt709`로 기록해 전체 RGB 밝기·색상이 왜곡되었습니다(`frame0 PSNR 24.222 dB, SSIM 0.96062, MAE 9.3773`).
- **해결 (`bb2c425`)**: `EncodeVideoParams.in_color_is_bt709_tv: bool`을 파이프라인 전반(`media_io.rs`, `engine.rs`, `demo.rs`, `libav_io.rs`)에 전파하여, 입력이 BT.709 TV가 아닌 경우(`B01` 등 BT.601/unspecified) `libswscale` `SWS_BICUBIC` `BT.601(TV) → BT.709(TV)` 변환을 수행하도록 수정했습니다.
- **검증**: `B01` 전체 90프레임(248,832,000 바이트) R6 대비 **`exact_0lsb: true`, `PSNR 99.00 dB`, `MAE 0.0`, `max_diff=0`** 회복.

### 2.2 `AI 12턴` 및 범용 MP4 하위호환 0-LSB 완전 복구 (`ai_12turn_compare.json ok=true`)
- **원인**: 1차 후보는 기본 MP4 인코딩 경로에 비동등 2×2 박스 크로마 NEON 변환을 적용해 기존 R6·고정 Python `65df470`(FFmpeg CLI `auto_scale_0` = `SWS_BICUBIC` 4-tap 크로마)과 비트 차이를 유발했고, `ai_12turn_compare.json`의 원래 판정(`video_0lsb_exact_match: true`)이 `false`로 실패했습니다.
- **해결 (`bb2c425`)**: 기본 MP4 경로에서 비동등 NEON RGB24→YUV420p 변환을 제거하고, `libav_shim.c`에 스레드 독립형 `SwsContext` C 브리지(`frehm_av_sws_open/convert/close`, `SWS_BICUBIC`, 워커당 `threads=1`)를 추가해 `1280×720` 이상에서 3개 병렬 라운드로빈 워커(`08f4ce3`에서 임계치 `1280×720` 확정), SD 미만에서는 단일 인라인 `SwsContext`로 FFmpeg CLI와 비트 동일 변환을 수행하도록 재구현했습니다.
- **검증**: `ai_12turn_compare.json` **`ok: true`**, **`video_0lsb_exact_match: true`** (최종 MP4 디코드 SHA-256 `2144e2c086f47b0d837fb8a89f878a089794aa000f90d298791f73e53fad0612` 고정 Python과 100% 일치), `B04`(150f)·`B05`(90f)·`Korean_HD_250f`(250f) 역시 전 프레임 R6 대비 **0-LSB 완전 일치**.

### 2.3 `B09` 무손실 FFV1 (`max_diff=2`) 및 `preview` 0-LSB 정확 경로 보호 + 경계 테스트 추가
- **원인**: 1차 후보에서 융합 YUV420p 경로가 무손실/프리뷰 경로에도 진입할 수 있었고, `spatial.rs`의 aarch64 NEON FMA(`vfmaq_n_f32`)가 IEEE-754 별도 곱셈+덧셈(`mul+add`)과 반올림 경계에서 1-LSB 차이를 만들었습니다.
- **해결 (`bb2c425`)**: `RenderContext.exact_pixel_mode: bool`의 보수적 기본값을 `true`로 두어 무손실(`opts.lossless`)·`preview` 등 정확한 픽셀이 필요한 경로는 기존 정확 2단계 RGB24 경로로 보호하고(`engine.rs`의 손실 렌더에서만 `false`), `spatial.rs`의 `vfmaq_n_f32`를 IEEE-754 `vaddq_f32(..., vmulq_n_f32(...))`로 교체했습니다.
- **검증**: `tests/integration/test_rust_stage3_accel_quality.py`에 경계 테스트 2종(`test_r7_lossless_and_preview_preserve_exact_0lsb_path`, `test_r7_bt601_yuv420p_passthrough_and_rgb24_mp4_match_ffmpeg_cli_0lsb`)을 추가해 총 20/20 통합 테스트 PASS(`B09` 무손실 FFV1 및 `preview --scale 1.0` 모두 R6 대비 `MAE=0.0, max_diff=0`).

### 2.4 `B03_AV` FFV1 무손실 300프레임 원본 10개 클립 전수 감사
- **감사 결과 (`perf6_h2h_20rep.json` → `b03_av_300f_original_signal_audit`)**:
  - 원본 입력 10개 클립(총 300프레임, raw `yuv420p` 25,920,000 바이트 + PCM 480,000스테레오/960,000샘플)과 직접 대조한 결과:
    - **R7 vs 원본 10개 클립**: **`r7_vs_orig_10clips_0lsb_exact: true`** (25,920,000 B 0-LSB 완전 일치), **`r7_vs_orig_pcm_0lsb_exact: true`**, **`r7_vs_ffmpeg_pts_exact: true`** (300/300 패킷 PTS 일치).
    - **FFmpeg 무손실 vs 원본 10개 클립**: **`ffmpeg_vs_orig_10clips_0lsb_exact: true`**.
    - **R6 vs 원본 10개 클립**: `r6_vs_orig_10clips_0lsb_exact: false` (`yuv_mae=0.327588`, `yuv_max_diff=23`).
  - **결론 구분 명시**: R7과 R6 간 차이(`frame0 MAE 0.6536, PSNR 40.382 dB`; 전체 300f `MAE 0.78565, max_diff=41`)는 R7의 손상이 아니라 **R6가 무손실 모드에서도 `yuv420p→rgb24→yuv420p` 왕복 변환 손실을 겪었기 때문**이며, R7은 FFmpeg 무손실과 동일하게 원신호를 0-LSB 보존합니다. (이는 R6 비트 일치와 별도로 원신호 0-LSB 보존 근거로 명확히 구분하여 기록합니다.)

### 2.5 `B01` 20회 대안 실험(A/B), `VEB B08 move` RSS 절감, Metal `B09_4K_GPU` 경합 해소
1. **`B01` 20회 통제 대안 실험 (`b01_alt_experiment/b01_20rep_ab_experiment.{json,csv}`)**:
   - 동일 입력·코덱(`libx264 preset=fast crf=18`)·스레드·시드·순환 순서 20쌍:
     - `R6` (`3d64d61b`): `0.2940s` (`p95=0.3251s`, `RSS=329.36 MiB`)
     - **`Alt-A` (`957bba31`, 병렬 3-워커 `SWS_BICUBIC` + 프레임 버퍼 풀 — 채택)**: **`0.2702s`** (`-8.10%`, `R6/Alt-A = 1.0921x [1.0804, 1.0952]`, `RSS=289.81 MiB`, 90/90f 0-LSB, FFmpeg `0.2703s`와 동등)
     - **`Alt-B` (`78b6ad25`, Zero-Copy `AVFrame` 직접 전달 — 기각·원복)**: `0.2702s` (`Alt-A/Alt-B = 0.9994x [0.9881, 1.0088]` 통계적 무차이, `RSS=303.72 MiB`로 `+13.91 MiB` 증가) → 속도 이득 없이 메모리만 증가해 기각하고 원복.
2. **`VEB B08 move` 최대 RSS +19 MiB 원인 분석 및 해결 (`08f4ce3`)**:
   - 1차 후보에서 SD(640×360) 구간에도 다중 SWS 워커·버퍼 풀이 활성화되며 순간 RSS가 증가했던 문제를 `1280×720` 이상에서만 병렬 SWS 워커를 기동하도록 임계치를 상향 조정해 해결했습니다.
   - 실측 결과 `VEB_B08_move_5of6` 최대 RSS가 R6 `110.86 MiB` → Review2 **`61.83 MiB` (`-49.03 MiB`, `-44.2%`)**로 대폭 절감되었으며, `VEB_B08_restore_6of6`는 `30.50 → 1.41 MiB`, `HD_B08_180f_move_5of6`는 `304.52 → 286.38 MiB`로 모든 부분 편집 시나리오에서 RSS가 개선되었습니다.
3. **Metal GPU `B09_4K_GPU` 스레드 경합 해소 (`08f4ce3`)**:
   - 중간 검증에서 인프로세스 `libx264` 15개 스레드가 Metal 커맨드 버퍼 완료 콜백과 경합해 `compose_s`가 `+40ms`(`-3.18%`) 지연되는 현상을 프로파일링으로 확인했습니다.
   - `EncodeVideoParams.isolate_encoder_process: bool`을 추가해 `--backend gpu` 경로에서는 인코더를 자식 프로세스로 격리함으로써 **`B09_4K_GPU` `0.8074s → 0.7999s (+0.93%, 95% CI [0.9902, 1.0182])` 비회귀 + 60/60f 0-LSB 완전 일치(파일 크기 `2,102,279 B == 2,102,279 B`)**를 달성했습니다.

---

## 3. Review2 동일 호스트·동일 입력 R6 vs R7 (+ FFmpeg) 교차 실측

측정 프로토콜: 동일 macOS Apple M1 Max 호스트, 단독 순차 실행, 동일 입력 SHA-256 및 인코딩 옵션, 워밍업 1회 후 회차별 순서 순환, 10,000회 쌍별 부트스트랩(seed `20261219`) 95% 신뢰구간. 후보 해시 `850c3d31...` 전 행 검증 완료.

### 3.1 발주 목표 대 달성 판정표 (`head_to_head/r7_head_to_head_summary.json`)

| 발주 항목 | 구분 | R6 중앙값 | R7 중앙값 | 1차 목표 | 실측 단축률 | R6/R7 (95% CI) | 숫자 목표 | FFmpeg 중앙값 및 추월 판정 (별도) |
|---|---|---:|---:|---:|---:|---|---|---|
| 1a. B09 4K CPU (무캐시 60f) | Perf6 20쌍 | 1266.7ms | **888.5ms** | ≥20% | **-29.86%** | **1.428x** `[1.412, 1.439]` | **달성** | 496.1ms (`FFMPEG_FASTER`, `0.558x`) |
| 1b. B09 CPU (VEB 30f) | VEB 20쌍 | 507.5ms | **343.2ms** | ≥20% | **-32.37%** | **1.467x** `[1.459, 1.481]` | **달성** | 266.0ms (`FFMPEG_FASTER`, `0.775x`) |
| 2a. B03_AV (무캐시 FFV1+PCM) | Perf6 20쌍 | 171.8ms | **114.7ms** | ≥20% | **-33.24%** | **1.503x** `[1.490, 1.519]` | **달성** | 88.8ms (`FFMPEG_FASTER`, `0.782x`) |
| 2b. B03_AV (VEB 10클립) | VEB 20쌍 | 114.5ms | **70.6ms** | ≥15% | **-38.34%** | **1.625x** `[1.586, 1.645]` | **달성** | 89.4ms (**`R7_FASTER_THAN_FFMPEG`**, `1.280x`) |
| 3a. `B01_HD_uncached` (별도 무캐시) | Perf6 20쌍 | 296.5ms | **272.3ms** | ≥10% | **-8.16%** | **1.088x** `[1.078, 1.095]` | **미달 (-1.84%p)** | 272.6ms (`INDISTINGUISHABLE_95CI`, `1.000x`) |
| 3b. B06 오디오 (VEB) | VEB 20쌍 | 96.4ms | **39.1ms** | ≥10% | **-59.44%** | **2.485x** `[2.469, 2.510]` | **달성** | 91.5ms (**`R7_FASTER_THAN_FFMPEG`**, `2.362x`) |
| 4a. B08 이동 (VEB 5/6) | Partial 10쌍 | 118.4ms | **68.4ms** | ≥10% | **-42.23%** | **1.738x** `[1.702, 1.771]` | **달성** | 108.8ms (**`R7_FASTER_THAN_FFMPEG`**, `1.590x`) |
| 4b. B08 복원 (VEB 6/6) | Partial 10쌍 | 62.8ms | **34.7ms** | ≥15% | **-44.75%** | **1.803x** `[1.790, 1.821]` | **달성** | 34.8ms (`INDISTINGUISHABLE_95CI`, `1.009x`) |
| 4c. B02_VFR (비회귀·재판정) | VEB 20쌍 | 65.4ms | **38.7ms** | 비회귀(≥0%) | **-40.83%** | **1.710x** `[1.643, 1.728]` | **달성 (대폭 단축)** | 65.4ms (**`R7_FASTER_THAN_FFMPEG`**, `1.694x`) |

> **참고 (외부 분할기 검증 범위 차이)**: Frehm(R6/R7)은 모든 재사용 청크의 전체 SHA-256 무결성 검증·1비트 손상 자동 복구·원자적 발행을 수행하며, 외부 FFmpeg VEB 분할기는 해시 검증 없이 세그먼트를 재사용합니다.

### 3.2 VEB 단발 20쌍 전체 (`veb_h2h_20rep.json` / `.csv`, 실패 0건, `chunks_reused == 0`)

| 시나리오 | R6 med / p95 (ms) | R7 med / p95 (ms) | 단축률 | R6/R7 (95% CI) | R6→R7 최대 RSS (MiB) | FFmpeg med (ms) / 판정 |
|---|---:|---:|---:|---|---:|---|
| `B01` (VEB, 별도 표기) | 405.9 / 434.2 | **372.4 / 380.0** | **-8.25%** | 1.092x `[1.077, 1.109]` | 157.0 → **111.1** | 502.4 (`R7_FASTER`, 1.35x) |
| `B02_CFR` | 82.8 / 86.0 | **55.6 / 58.4** | **-32.85%** | 1.496x `[1.456, 1.508]` | 35.0 → **20.5** | 87.0 (`R7_FASTER`, 1.57x) |
| `B02_VFR` | 65.4 / 80.6 | **38.7 / 56.3** | **-40.83%** | 1.710x `[1.643, 1.728]` | 32.0 → **17.3** | 65.4 (`R7_FASTER`, 1.69x) |
| `B03_AV` | 114.5 / 118.1 | **70.6 / 81.3** | **-38.34%** | 1.625x `[1.586, 1.645]` | 48.2 → **29.4** | 89.4 (`R7_FASTER`, 1.28x) |
| `B04` | 306.3 / 321.7 | **288.2 / 295.2** | **-5.91%** | 1.075x `[1.051, 1.095]` | 157.1 → **113.6** | 708.4 (`R7_FASTER`, 2.47x) |
| `B05` | 111.0 / 115.7 | **88.1 / 90.1** | **-20.63%** | 1.252x `[1.200, 1.289]` | 142.5 → **112.2** | 112.4 (`R7_FASTER`, 1.26x) |
| `B06` | 96.4 / 103.9 | **39.1 / 40.2** | **-59.44%** | 2.485x `[2.469, 2.510]` | 32.3 → **1.4** | 91.5 (`R7_FASTER`, 2.36x) |
| `B09_CPU` | 507.5 / 515.7 | **343.2 / 361.3** | **-32.37%** | 1.467x `[1.459, 1.481]` | 659.0 → **631.6** | 266.0 (`FFMPEG_FASTER`, 0.77x) |
| `B09_GPU` (Metal 비회귀) | 406.3 / 425.7 | **408.1 / 425.3** | -0.44% | 0.994x `[0.973, 1.018]` | 691.1 → 691.3 | N/A (95% CI 1 포함, 비회귀) |

### 3.3 별도 무캐시 `perf_uncached` 20쌍 전체 (`perf6_h2h_20rep.json` / `.csv`, 실패 0건, `chunks_reused == 0`)

| 시나리오 | R6 med / p95 (ms) | R7 med / p95 (ms) | 단축률 | R6/R7 (95% CI) | R6→R7 최대 RSS (MiB) | 전 프레임 정합성 (R7 vs R6 / 원본) | FFmpeg med (ms) / 판정 |
|---|---:|---:|---:|---|---:|---|---|
| `B01` (HD 무캐시, 90f) | 296.5 / 299.5 | **272.3 / 282.0** | **-8.16%** | 1.088x `[1.078, 1.095]` | 329.6 → **290.7** | **90/90f 0-LSB** (`PSNR 99.0 dB, max=0`) | 272.6 (`INDISTINGUISHABLE`) |
| `B03_AV` (FFV1+PCM, 300f) | 171.8 / 175.3 | **114.7 / 116.2** | **-33.24%** | 1.503x `[1.490, 1.519]` | 63.1 → **34.6** | **원본 10클립 300f 0-LSB·PTS·PCM 일치** (R6는 왕복 손실) | 88.8 (`FFMPEG_FASTER`, 0.78x) |
| `B04` (Text+PNG, 150f) | 264.3 / 271.1 | **188.5 / 192.6** | **-28.68%** | 1.401x `[1.381, 1.424]` | 333.4 → **311.0** | **150/150f 0-LSB** (`PSNR 99.0 dB, max=0`) | N/A |
| `B05` (PiP+Opacity, 90f) | 331.8 / 354.4 | **313.5 / 322.8** | **-5.52%** | 1.058x `[1.051, 1.075]` | 321.0 → **303.2** | **90/90f 0-LSB** (`PSNR 99.0 dB, max=0`) | 414.3 (`R7_FASTER`, 1.33x) |
| `B09_4K_CPU` (60f, H.264) | 1266.7 / 1294.3 | **888.5 / 912.6** | **-29.86%** | 1.428x `[1.412, 1.439]` | 883.2 → **870.2** | 손실 융합 경로 `PSNR 42.09 dB, SSIM 0.9990` (무손실/preview는 0-LSB 보호) | 496.1 (`FFMPEG_FASTER`, 0.56x) |
| `B09_4K_GPU` (Metal 60f) | 807.4 / 831.1 | **799.9 / 822.5** | **-0.93%** | 1.001x `[0.990, 1.018]` | 915.2 → **913.5** | **60/60f 0-LSB** (`2,102,279 B == 2,102,279 B`) | N/A (비회귀) |
| `Korean_HD_250f` (250f+A) | 576.3 / 599.3 | **524.8 / 540.6** | **-8.94%** | 1.099x `[1.091, 1.114]` | 369.7 → **346.2** | **250/250f 0-LSB** + PCM 400,384샘플 `max=0` | N/A |

### 3.4 부분 편집 10쌍 전체 (`partial_h2h_10rep.json` / `.csv`, 회차별 프리스틴 캐시 복원 + 픽셀 검증)

| 시나리오 | 재사용 청크 | R6 med / p95 (ms) | R7 med / p95 (ms) | 단축률 | R6/R7 (95% CI) | R6→R7 최대 RSS (MiB) | FFmpeg med (ms) / 판정 |
|---|---:|---:|---:|---:|---|---:|---|
| `VEB_B07_9of10` | 9/10 | 148.2 / 151.8 | **98.8 / 112.3** | **-33.33%** | 1.500x `[1.472, 1.539]` | 135.1 → **105.3** | 163.4 (`R7_FASTER`, 1.66x) |
| `VEB_B08_move_5of6` | 5/6 | 118.4 / 126.6 | **68.4 / 71.2** | **-42.23%** | 1.738x `[1.702, 1.771]` | 110.9 → **61.8** *(-49.0)* | 108.8 (`R7_FASTER`, 1.59x) |
| `VEB_B08_restore_6of6` | 6/6 | 62.8 / 65.0 | **34.7 / 37.9** | **-44.75%** | 1.803x `[1.790, 1.821]` | 30.5 → **1.4** | 34.8 (`INDISTINGUISHABLE`) |
| `HD_B07_300f_9of10` | 9/10 | 313.1 / 315.8 | **250.8 / 260.5** | **-19.90%** | 1.249x `[1.233, 1.256]` | 304.6 → **287.2** | N/A |
| `HD_B08_180f_move_5of6` | 5/6 | 297.9 / 304.4 | **237.5 / 278.3** | **-20.28%** | 1.246x `[1.201, 1.273]` | 304.5 → **286.4** | N/A |
| `HD_B08_180f_restore_6of6` | 6/6 | 117.5 / 121.2 | **79.9 / 93.7** | **-32.00%** | 1.454x `[1.375, 1.513]` | 33.4 → **20.1** | N/A |

- **1비트 캐시 청크 손상 복구 드릴**: `HD_B08` 6개 청크 중 1개 중간 바이트 1비트 반전 시 `corrupt_chunks_rebuilt=1`, `chunks_reused=5`, `chunks_rendered=1`, 복구 영상 180프레임 **`video_0lsb_exact_match: true`** (`r7_binary_sha256: 850c3d31...`).

---

## 4. 고정 Python `65df470` 정식 R2 스위트, 양 OS CI v3 및 30분 이상 연속 소크

### 4.1 정식 R2 스위트 (`full_r2_suite/r2_nonsoak_summary.json` — **`ok: true`**, `894.93s`)
- **정량 품질 (`quality_65df470_vs_rust_final.json`, `ok: true`)**:
  - `1080p → 720p` (Lanczos3): Python `48.648 dB / SSIM 0.99992` == R7 **`48.648 dB / SSIM 0.99992`**
  - `1080p → 270p` (Box 4x): Python `60.261 dB / SSIM 0.99998` == R7 **`60.261 dB / SSIM 0.99998`**
  - `4K → 540p lossless FFV1`: Python `60.257 dB / SSIM 0.99998` == R7 **`60.257 dB / SSIM 0.99998`**
  - `4K → 540p H.264 CRF18`: Python `21.053 dB (MAE 17.1278)` == R7 **`21.053 dB (MAE 17.1278)`**
  - `1080p → 720p H.264 CRF18`: Python `16.457 dB (MAE 28.01)` == R7 **`16.457 dB (MAE 28.01)`**
  - `44.1kHz → 48kHz` 1s/3s 오디오 리샘플링: Python `86.27 dB` vs R7 **`86.23 dB`** (`group_delay=0`, FFmpeg `84.04 dB` 대비 `+2.19 dB`)
- **3자 VEB 13/13 (`veb_3way_report.json`)**: `python-ref(65df470)`, `rust(R7 Review2 850c3d31)`, `ffmpeg` **13/13 `all_passed: true`**.
- **고정 Python `65df470` 대비 3자 20회 벤치**: VEB 9/9 항목 전승(`1.42x ~ 8.46x`), Perf6 7/7 항목 전승(`1.21x ~ 5.83x`).
- **비반복 30분 영상 (1800s, 54,000f, GOP=150) 7지점 시크 + `SIGKILL` 복구**: **`ok: true`**, `cold_first_visit_median=15.931ms`, `cold_max=52.95ms`, `revisit_median=0.074ms`, 7/7 지점 `pixel_mae=0.0`, `audio_xcorr=0.9999`, `pts_audio_delta_ms=0.0`, `SIGKILL` 복구 `premature_published=false`, `exact_0lsb_match=true`.
- **실제 Google Chrome 250f HD 라이브 A/V**: **`ok: true`**, CLI unpaced `1494.21 fps`, Chrome `250/250` 고유 프레임, `drop_rate=0.0`, `late_frames=0`, `audio_underruns=0`, `av_clock_diff_p95=11.333ms`, `seek=[19.4, 29.8, 6.3]ms`, `live_edit=18.8ms`.
- **AI 12턴 누적 편집 (`ai_12turn_compare.json`)**: **`ok: true`**
  - 총 12턴 시간: Python `9.9286s` → R7 **`5.5547s` (`1.787x`)**, warm cache `0.6122s` (Python `1.1815s`), 최대 RSS `276.45 MiB` (Python `393.53 MiB`).
  - 동등성: `final_tracks_exact_match: true`, `full_semantic_state_match: true`, **`video_0lsb_exact_match: true`** (`final_video_sha256: 2144e2c086f47b0d837fb8a89f878a089794aa000f90d298791f73e53fad0612` 완전 일치), `audio_pcm_max_abs_diff: 0.0` (480,256 샘플, `SNR 99.0 dB`).

### 4.2 양 OS CI v3, 클린 설치, 격리 롤백 및 30분 이상 연속 소크

| 검증 항목 | macOS arm64 (`850c3d31...`) | Linux aarch64 (`aab97113...`) |
|---|---|---|
| **단위 / 통합 / 정적** | `fmt`·`clippy -D warnings`, 단위 18/18, 통합 **20/20** PASS | 컨테이너 내 `cargo test --workspace` 18/18 PASS |
| **동적 링크 검증** | `otool -L`: Metal/Foundation/libav*만 링크 (금지 0건) | `ldd`: libav*/libc/libm만 링크 (금지 0건) |
| **Zero-Python 클린 설치 13/13 CLI** | 최소 PATH 13/13 CLI PASS (`rust_cpu` + `metal_gpu`) | `postgres:16`+`ffmpeg` (`PYTHON_ABSENT_CONFIRMED=1`) 13/13 CLI PASS |
| **격리 설치·롤백 드릴** | 9/9 항목 PASS (`.venv/bin/frehm == 3d64d61b...` 불변) | 독립 바이너리·아카이브 해시 검증 PASS |
| **CI v3 정상 / 회귀 주입 차단** | 정상 PASS(위반 0, `B09=0.4018s`, `708.2 MiB`) / 주입 차단 RC=1(위반 2) | 2-vCPU 정상 PASS(위반 0, `B09=1.2159s`, `402.99 MiB`) / 주입 차단 RC=1(위반 2) |
| **30분+ 연속 소크 (`>=1805s`)** | **`1805.02s` · `5,863회`**, 실패 0 / RSS 누락 0 / 고아 0, 결정론적 `196/196`, `wall_med=0.2352s`, `rss_med=268.72 MiB`, `rss_max=284.88 MiB`, 기울기 `-0.000063 MiB/iter` | **`1825.45s` · `2,749회`**, 실패 0 / RSS 누락 0 / 고아 0, 결정론적 `92/92`, `wall_med=0.678s`, `rss_med=155.21 MiB`, `rss_max=163.69 MiB`, 기울기 `+0.000141 MiB/iter` |

---

## 5. 기각한 대안, 숫자 미달 항목 및 잔여 한계

### 5.1 실험 후 기각한 대안
1. **Review2 — `B01` Alt-B (Zero-Copy `AVFrame` 직접 전달, `78b6ad25`) [기각]**: 20쌍 통제 A/B 실험에서 Alt-A 대비 속도 차이 없음(`0.9994x [0.9881, 1.0088]`)에도 최대 RSS가 `289.81 → 303.72 MiB` (`+13.91 MiB`) 증가하여 기각 및 원복.
2. **Review2 — 기본 MP4 경로 비동등 NEON 2×2 크로마 변환 [기각·제거]**: 1차 후보에서 속도를 위해 넣었으나 R6·`65df470`과의 하위호환(`ai_12turn_compare.json video_0lsb_exact_match`)을 깨뜨려 기본 경로에서 제거하고 병렬 `SwsContext(SWS_BICUBIC)`로 대체.
3. **Review2 — `spatial.rs` aarch64 NEON FMA (`vfmaq_n_f32`) [기각·교체]**: IEEE-754 별도 `mul+add`와 1-LSB 반올림 경계 차이가 발생해 `vaddq_f32 + vmulq_n_f32`로 교체해 무손실/프리뷰 0-LSB 보장.
4. **1차 R7 — 2D 바이리니어 `AVCHROMA_LOC_LEFT` 및 `sws_scale(SWS_BILINEAR)` [기각]**: 각각 PSNR 악화·시간 증가, `VEB B05/B08` V-크로마 경계 실패로 기각.

### 5.2 숫자 미달 항목 및 잔여 한계 (계약 위반과 구분)
1. **`B01_HD_uncached` 1차 숫자 목표 10% 대비 1.84%p 미달 (`-8.16%`, `296.5ms → 272.3ms`)**:
   - R6 대비 `1.088x [1.078, 1.095]` 통계적 유의 개선, 90/90f 0-LSB 완전 일치, RSS `-38.98 MiB` 절감, 동일 입력 FFmpeg CLI(`272.6ms`)와 95% CI 동등(`1.000x [0.992, 1.007]`)까지 도달했습니다.
   - 남은 소요 시간의 대부분은 `libx264 --preset fast --crf 18` 순수 인코딩 + macOS 프로세스 기동 비용이며, 코덱·품질·호환성 고정 원칙하에 Alt-B(Zero-Copy) 실험으로도 추가 단축이 불가함을 확인했으므로 숫자 목표 미달을 그대로 보존·보고합니다.
2. **`B09_4K_CPU` 및 `Perf6 B03_AV`의 FFmpeg CLI 추월 미도달**:
   - R6 대비 각각 `-29.86%`, `-33.24%`로 1차 목표(≥20%)는 크게 초과 달성했으나, FFmpeg CLI(`496.1ms`, `88.8ms`) 대비로는 각각 `0.558x`, `0.782x`입니다.
3. **보류 항목**: 별도 `current-cli` 연동 및 비교는 발주 지시에 따라 보류 유지.

---

## 6. 재현·검증·재설치·복구 절차 (기본 전환 완료 후)

### 6.1 Review2 독립 빌드 및 자동 교차 검증 재현
```bash
# 1) 독립 Cargo target으로 Review2 빌드 (고정 보존 사본 및 .venv/bin/frehm 불변)
REPO_DIR="$PWD"
export CARGO_TARGET_DIR="$REPO_DIR/runs/optimization/20261220-r7-review2/cargo-target"
cargo fmt --manifest-path rust/Cargo.toml --all -- --check
cargo clippy --manifest-path rust/Cargo.toml --all-targets -- -D warnings
cargo test --manifest-path rust/Cargo.toml
cargo build --manifest-path rust/Cargo.toml --release

# 2) R6 고정 사본 vs 설치된 R7 (+ FFmpeg) 교차 측정 (20/20/10 쌍)
.venv/bin/python scripts/run_r7_head_to_head.py \
  --r6-bin "$REPO_DIR/runs/optimization/20261220-r7-cutover/backup/frehm.r6.bak" \
  --r7-bin "$REPO_DIR/.venv/bin/frehm" \
  --py-ref-root /tmp/frehm_ref_65df470 \
  --output-dir /tmp/r7_review2_repro_h2h

# 3) Review2 3계층 교차 검증기 실행 (기본값: --cutover-state post; 사전 검증 시 --cutover-state pre)
.venv/bin/python scripts/verify_r7_report_consistency.py
```

### 6.2 R7 재설치(예: `pip install` 덮어쓰기 후) 및 R6·Python 원자적 복구 절차
```bash
REPO_DIR="$PWD"

# [R7 재설치] 동일 디렉터리 임시 복사 후 원자적 교체 (고정 보존 R7 패키지 사용)
cp "$REPO_DIR/runs/optimization/20261220-r7-review2/packages/frehm-macos-arm64" "$REPO_DIR/.venv/bin/.frehm.r7.tmp"
chmod 755 "$REPO_DIR/.venv/bin/.frehm.r7.tmp"
mv -f "$REPO_DIR/.venv/bin/.frehm.r7.tmp" "$REPO_DIR/.venv/bin/frehm"

# [복구 1] 직전 R6 Rust 실행판으로 원자적 복원 (고정 백업 frehm.r6.bak 사용)
cp -p "$REPO_DIR/runs/optimization/20261220-r7-cutover/backup/frehm.r6.bak" "$REPO_DIR/.venv/bin/.frehm.r6.tmp"
chmod 755 "$REPO_DIR/.venv/bin/.frehm.r6.tmp"
mv -f "$REPO_DIR/.venv/bin/.frehm.r6.tmp" "$REPO_DIR/.venv/bin/frehm"

# [복구 2] 원본 Python 진입점으로 원자적 복원
cp -p "$REPO_DIR/runs/rust-migration/20261220-rust-cutover/backup/frehm.python.bak" "$REPO_DIR/.venv/bin/.frehm.py.tmp"
chmod 755 "$REPO_DIR/.venv/bin/.frehm.py.tmp"
mv -f "$REPO_DIR/.venv/bin/.frehm.py.tmp" "$REPO_DIR/.venv/bin/frehm"
```

---

## 7. Review2 및 전환 로컬 증거 색인 (`runs/optimization/20261220-r7-review2/`, `20261220-r7-cutover/`)

- 기본 전환 기록 (`runs/optimization/20261220-r7-cutover/SHA256SUMS`, 4파일): `cutover_record.json`, `pytest_installed_20.log`, `backup/frehm.r6.bak`, `backup/sample_project_before_cutover.json`
- Review2 검증 산출물 (`runs/optimization/20261220-r7-review2/SHA256SUMS`, 329파일):

- 후보 패키지: `packages/frehm-macos-arm64`, `packages/frehm-macos-arm64.tar.gz`, `packages/frehm-linux-aarch64`, `packages/frehm-linux-aarch64.tar.gz`
- `B01` 20회 대안 실험: `b01_alt_experiment/b01_20rep_ab_experiment.{json,csv}`
- Head-to-Head 교차 실측: `head_to_head/r7_head_to_head_summary.json`, `head_to_head/veb_h2h_20rep.{json,csv}`, `head_to_head/perf6_h2h_20rep.{json,csv}`, `head_to_head/partial_h2h_10rep.{json,csv}`
- 정식 R2 스위트 (`65df470` 대조): `full_r2_suite/r2_nonsoak_summary.json`, `full_r2_suite/quality/quality_65df470_vs_rust_final.json`, `full_r2_suite/veb_13way/veb_3way_report.json`, `full_r2_suite/bench_veb_20rep/bench_veb_singleshot_20rep.{json,csv}`, `full_r2_suite/bench_perf_uncached_6sc/bench_perf_uncached_6sc_20rep.{json,csv}`, `full_r2_suite/bench_partial_fair/bench_partial_fair_10rep.{json,csv}`, `full_r2_suite/bench_30m_nonrepeating_seek/bench_30m_nonrepeating_seek_recovery.json`, `full_r2_suite/chrome_and_ai12/chrome_live_av/rust_chrome_250f_av_report.json`, `full_r2_suite/chrome_and_ai12/ai_12turn/ai_12turn_compare.json`
- CI v3·클린 설치·격리 롤백·통합 테스트: `ci_gate/rust_ci_gate_{macos,linux}_r7{,_injected}.json`, `clean_install/linux_python_free_clean_install.log`, `clean_install/macos_clean_install.log`, `clean_install/macos_otool_L.txt`, `clean_install/r7_isolated_cutover_rollback_drill.json`, `cli_and_static/pytest_rust_integration_20.log`
- 30분 이상 연속 소크: `soak_30m_rust_macos/soak_30m_summary.json`, `soak_30m_rust_macos/iterations.jsonl`, `soak_30m_rust_linux/soak_30m_summary.json`, `soak_30m_rust_linux/iterations.jsonl`
- 진행 로그: `runs/optimization/20261220-r7-order/progress.log`

---

## 8. 과거 기록 아카이브: 1차 R7 후보 (`ad76ce8`, 검수 반려 · 원자료 불변 보존)

> 1차 R7 후보(`ad76ce8`, 원격 보관 브랜치 `jacobex/frehm-r7-optimization`, Actions `50552700849` 양 CI 통과)는 R6 정식 추가 검수에서 아래 사유로 반려되었으며, 원자료와 `SHA256SUMS`는 `runs/optimization/20261220-r7-candidate/`에 수정 없이 그대로 보존되어 있습니다.

- **1차 후보 바이너리 SHA-256 (보존)**:
  - macOS arm64: `5f824b9eb1ec950c616a6c278c8cd8203d7b07d80636d156a4b1af1f3e020829`
  - Linux aarch64: `5a461fd779d6d4e051e743816b7cf24cdb89937230e296201489fc4d3641d2bc`
- **1차 단계별 커밋 이력**: Stage 0 `3070826` → Stage 1 `c7fef51` → Stage 2 `4444d92` → Stage 3 `9a8c5c6` → Stage 4 `3ba3c30` → Stage 5.3 Fix `4ec805f` → 1차 보고 `ad76ce8`.
- **1차 주요 실측 및 반려 사유**:
  - 1차 H2H 실측: `B09_4K_CPU -33.39%`, `B09_CPU -36.37%`, `B03_AV -32.12% / -37.74%`, `B01 -8.51%`, `B06 -58.28%`, `B08_move -46.72%` (`RSS +19.0 MiB`), `B08_restore -46.76%`, `B02_VFR -41.82%`, 30분 소크 `5,285 + 3,054 = 8,339회`.
  - **반려 사유 (Review2에서 전량 해결)**:
    1. `B01` BT.601 입력에 `bt709` VUI 태그만 기록해 색 행렬 왜곡(`PSNR 24.222 dB, MAE 9.3773`) 발생.
    2. 기본 MP4 경로 비동등 NEON 2×2 크로마 변환으로 `ai_12turn_compare.json` `video_0lsb_exact_match: false` (`ok=false`) 및 `r2_nonsoak_summary.json ok=false` 발생.
    3. `B09` 무손실 FFV1(`max_diff=2`)·`preview` 0-LSB 보호 및 `B03_AV` 300f 원본 10클립 감사 미비.
    4. 1차 `verify_r7_report_consistency.py`가 `r2_nonsoak_summary`/`ai_12turn_compare`/`r7_head_to_head_summary`의 `ok=false`를 구분하지 않고 `ok=true`를 출력.
