# Phase 7 보고서: CI 자동 회귀/성능·품질 게이트, 최신 엔진 전면·화질/음질 재비교 및 공정 기술·경제성 재평가

- **최종 갱신**: Audit Item 2·3 보강 반영 (`tiktoken 0.14.0` `o200k_base` 공식 토크나이저 기반 공정 경제성 + Lanczos-3 영상/Windowed-Sinc 오디오 4-엔진 객관 화질·음질 비교 + 순수 `python:3.12-slim` Docker CI 워크플로 실증)
- **보류(미측정)**: 기존 제품 `current-cli` (사용자 지시대로 보류, `E_ADAPTER_UNAVAILABLE`)
- **원본 증거 경로**:
  - macOS VEB 13종 최신 재실측(Lanczos-3/Windowed-Sinc 적용): `scratch/evidence_audit_item3_quality/veb13_macos/veb_frehm_vs_ffmpeg_b01_b12.json`
  - Docker `--init` 4-엔진 객관 영상/오디오 품질 비교: `scratch/evidence_audit_item3_quality/quality_oss_fair_comparison_docker.json`
  - macOS CI 게이트 v2 정상 통과 & `playback`/`video_quality`/`audio_quality` 회귀 차단: `scratch/evidence_audit_item3_ci/macos_ci_{pass,block_playback,block_video_quality,block_audio_quality}.json`
  - 순수 `python:3.12-slim` Linux Docker CI 워크플로 동일 절차 재현(통과 & 차단): `scratch/evidence_audit_item3_ci/linux_py312_ci_{pass,block_playback}.{json,log}`
  - Phase 5 `tiktoken o200k_base` 12턴 원문 트랜스크립트 공정 벤치마크: `scratch/evidence_audit_item2_tokens/phase5_tiktoken_o200k_fair_benchmark.json`
  - 기존 Phase 7 기준선 비교 증거(보존): `scratch/evidence_phase7_rebench/`, `scratch/evidence_phase7_ci/`

---

## 1. 자동화 CI 회귀 및 정기 성능/품질 게이트 실증 (CI Gate v2)

- **기준선·임계치 정의**: [ci/perf_quality_baseline.json](../ci/perf_quality_baseline.json) (`schema_version: frehm.ci_baseline.v2`)
- **실행기**: [scripts/run_ci_gate.py](../scripts/run_ci_gate.py)
  - 정적 검사(`py_compile`, `.git` 존재 시 `git diff --check`) + `pytest tests/frehm/` 전수 실행
  - **실제 HD 720p H.264/AAC 페이싱 실시간 프리뷰** (`achieved_fps`, `capable_fps >= 30.0`, `drop_rate <= 0.05`, `audio_underruns == 0`, 실측 재생 시계 AV 드리프트 `p95 <= 30.0 ms`)
  - **객관 리샘플링 화질·음질 회귀 보호** (`1080p→720p Lanczos-3 PSNR >= 45.0 dB & SSIM >= 0.999`, `44.1kHz→48kHz Windowed-Sinc SNR >= 80.0 dB`)
  - AI 선택 조회 토큰 상한(`<= 150 tok`) + 무수정 VEB B05/B07/B09 품질·지연·RSS 게이트
  - 위반 1건 이상 시 `exit 1`로 빌드 차단
- **CI 워크플로우**: [.github/workflows/ci_frehm_gate.yml](../.github/workflows/ci_frehm_gate.yml) (`push`/`pull_request` + 매주 일요일 03:00 UTC `schedule`; `setuptools wheel` 명시 설치 후 `--no-deps --no-build-isolation -e .`)

### 1.1 macOS 및 순수 `python:3.12-slim` Linux Docker CI 워크플로 실증 결과

| 환경 / 실행 시나리오 | 종료 코드 | 판정 | 핵심 실측 / 위반 사유 | 증거 파일 |
|---|---:|---|---|---|
| **macOS 정상 전체 게이트 (`none`)** | **`0`** | **PASS** | pytest PASS, HD 페이싱 `30.50 FPS` (능력 `165.61 FPS`, drop `0.0`, underrun `0`, AV p95 `6.59ms`), 영상 `48.648 dB`/`0.99992`, 오디오 `104.72 dB`, B05 `0.453s`, B07 `0.178s` (9/10재사용), B09 `1.181s`/`838.75MB` | `macos_ci_pass.json` |
| **macOS 의도적 회귀 (`playback`)** | **`1`** | **BLOCKED** | `REALTIME_PREVIEW_FPS_REGRESSION` + `REALTIME_PREVIEW_DROP_REGRESSION` | `macos_ci_block_playback.json` |
| **macOS 의도적 회귀 (`video_quality`)** | **`1`** | **BLOCKED** | `video_downscale_psnr_db = 30.0 < 45.0` (`VIDEO_QUALITY_PSNR_REGRESSION`) | `macos_ci_block_video_quality.json` |
| **macOS 의도적 회귀 (`audio_quality`)** | **`1`** | **BLOCKED** | `audio_resample_snr_db = 18.0 < 80.0` (`AUDIO_QUALITY_SNR_REGRESSION`) | `macos_ci_block_audio_quality.json` |
| **Linux `python:3.12-slim` Docker 워크플로 동일 실행 (`none`)** | **`0`** | **PASS** | `.git` 없는 클린 복사본에서 `apt-get`→`pip install setuptools wheel`→`requirements.lock`→`-e .`→`run_ci_gate.py` 통과; pytest PASS(57 passed, 1 skipped), HD `30.41 FPS` (능력 `122.51 FPS`, drop `0.0`, AV p95 `9.13ms`), 영상 `48.648 dB`, 오디오 `104.72 dB`, B05 `0.485s`, B07 `0.300s`, **B09 `2.519s`** (`<=3.5s`, C11 최적화로 `3.710s→2.519s` -32.1% 개선) / `1029.65MB` | `linux_py312_ci_pass.json` |
| **Linux `python:3.12-slim` 의도적 회귀 (`playback`)** | **`1`** | **BLOCKED** | `REALTIME_PREVIEW_FPS_REGRESSION` + `REALTIME_PREVIEW_DROP_REGRESSION` | `linux_py312_ci_block_playback.json` |

---

## 2. 최신 엔진 전면 재비교 (품질 통과 · 객관 화질/음질 · 성능 우위의 엄격한 분리)

### 2.1 객관 영상·오디오 리샘플링 품질 4-엔진 공정 비교 (Docker `--init`, 독립 해석적 고해상도 정답 기준)

기존 `4e2b7cf`의 bilinear 영상 리사이즈·linear 오디오 보간을 **스케일 적응 2-pass Lanczos-3(C11/Metal/NumPy)** 및 **Blackman-Harris 4항 Windowed-Sinc(-92 dB, 블록 경계 오버랩 연속 처리)**로 교체한 뒤, 동일 Docker `--init` 환경에서 4개 엔진을 독립 수학적 연속 정답 신호와 공정 비교했습니다 (`scripts/benchmark_quality_and_oss_fair.py`, 증거: `quality_oss_fair_comparison_docker.json`):

#### (A) 오디오 리샘플링 품질: 44.1 kHz → 48 kHz 다중 톤(1+6+14 kHz, 스테레오) vs 연속 해석 정답

| 엔진 / 구현 | SNR (dB, 높을수록 우수) | MAE (낮을수록 우수) | 위상/그룹 지연 (samples) | 단발 벽시계 (s) | 판정 및 비고 |
|---|---:|---:|---:|---:|---|
| **`Frehm 최신 (Windowed-Sinc)`** | **`86.27 dB`** | **`0.000014`** | **`0`** | `0.489s` | **4개 엔진 1위!** (`4e2b7cf` 대비 **+71.07 dB**, FFmpeg 대비 **+2.23 dB**, GStreamer 대비 **+69.02 dB**) |
| `FFmpeg 7.1.6` (기본 `swresample`) | `84.04 dB` | `0.000018` | `0` | `0.087s` | 2위 (단발 속도는 5.6× 빠름) |
| `MLT 7.30.0` (`melt`) | `84.04 dB` | `0.000018` | `-31` | `0.388s` | 31샘플 고정 지연 발생 |
| `GStreamer 1.26.2` (`audioresample`) | `17.25 dB` | `0.055863` | `0` | `0.021s` | 단발 속도 1위이나 고주파(14 kHz) 왜곡 심각 |
| `Frehm 4e2b7cf` (구형 linear) | `15.20 dB` | `0.070631` | `0` | — | 구형 기준선 |

#### (B) 영상 리샘플링 품질: 1920×1080 → 1280×720 (1.5× 비정수 대역제한 해석적 정답)

| 엔진 / 구현 | PSNR (dB, 높을수록 우수) | SSIM | MAE | 단발 벽시계 (s) | 판정 및 비고 |
|---|---:|---:|---:|---:|---|
| `FFmpeg 7.1.6` (`scale=1280:720:flags=lanczos`) | `48.689 dB` | `0.99992` | `0.6887` | `0.818s` | 명시적 Lanczos 옵션 기준 |
| **`Frehm 최신 (기본 Lanczos-3)`** | **`48.648 dB`** | **`0.99992`** | **`0.6926`** | `1.454s` | **`4e2b7cf` 대비 +14.20 dB (MAE 5.7× 감소), FFmpeg 기본 대비 +1.09 dB, GStreamer 대비 +17.20 dB, MLT 대비 +32.29 dB** |
| `FFmpeg 7.1.6` (기본 `scale=1280:720`, bicubic) | `47.557 dB` | `0.99981` | `0.8226` | `0.783s` | 단발 속도는 1.86× 빠름 |
| `Frehm 4e2b7cf` (구형 bilinear) | `34.448 dB` | `0.99769` | `3.9463` | — | 구형 기준선 |
| `GStreamer 1.26.2` (`videoscale`) | `31.453 dB` | `0.99506` | `5.3315` | `1.298s` | 블러/엘리어싱 발생 |
| `MLT 7.30.0` (`melt`) | `16.356 dB` | `0.66060` | `31.6908` | `1.391s` | 기본 스케일러 심각한 위상·선명도 왜곡 |

- **불리한 화질/속도 결과 및 `65df470` 개선 결과 투명 공개**:
  - **4K(3840×2160) → 960×540 (4:1 정확 정수 축소)**: `65df470`에서 고배율 정수 축소(`>= 3×`) 정밀 박스-면적 적분 경로를 C11·Metal·NumPy 3경로에 동일 적용한 결과, 무손실 FFV1 기준 **`30.238 dB → 60.156 dB` (+29.92 dB, SSIM `0.99998`, MAE `0.0627`, 4개 엔진 1위)**로 반전되었고 벽시계도 **`3.429s → 2.624s` (-23.5%)**, 트리 RSS **`642.4 → 528.0 MiB` (-17.8%)**로 개선되었습니다(증거: `scratch/evidence_perf_item4/quality_oss_fair_comparison_docker.json`). 1080p→720p(1.5×)는 `48.648 dB` 유지, 벽시계 `1.451s → 1.222s`(-15.8%), 44.1k→48k 오디오는 `86.27 dB` 1위 유지, 벽시계 `0.489s → 0.311s`(-36.4%).
  - **여전히 불리한 항목**: 단발성 무캐시 CLI 실행은 Python 기동(`~125 ms`) + 파이프 경계로 인해 단독 C 바이너리 `FFmpeg` 대비 `B01` `1.68×`, `B03_AV` `7.22×`, `B09_4K` `1.96×` 느리고 RSS가 높으며, `B07` 부분 대 부분 비교에서도 FFmpeg 위에 별도 외부 세그먼트 캐시 래퍼를 둔 경우(`0.281s`)가 Frehm CLI(`0.487s`)보다 `1.735×` 빠릅니다.

### 2.2 Linux Docker 4-엔진 VEB 통과율 & macOS VEB 13종 재검증

- **macOS VEB 13종 최신 재검증** (`veb_frehm_vs_ffmpeg_b01_b12.json`, Lanczos-3 & Windowed-Sinc 적용 상태, 허용 오차 변경 0건): **13/13 전원 PASS** (B01, B02_CFR, B02_VFR, B03_AV, B04, B05, B06, B07, B08, B09, B10, B11, B12).
- **Linux Docker 4-엔진 B01~B09 8종 통과율**: `Frehm` **8/8 (100%)** = `FFmpeg` **8/8 (100%)** > `GStreamer` 3/8 (37.5%) > `MLT` 2/8 (25.0%).
- **대표 실제 작업 우위 입증**:
  1. **객관 오디오 리샘플링 품질 (44.1k→48k)**: `Frehm` **`86.27 dB`** (4개 엔진 중 1위, FFmpeg +2.23 dB, GStreamer +69.02 dB).
  2. **객관 영상 리사이즈 품질 (1080p→720p)**: `Frehm` **`48.648 dB / SSIM 0.99992`** (FFmpeg 기본 +1.09 dB, GStreamer +17.20 dB, MLT +32.29 dB).
  3. **반복 한글 자막/이미지 국소 편집 (`B07`/`B08`, 비교 조건 명시 분리)**:
     - **전체 대 전체 (무캐시, B07 10초 10자막)**: `Frehm 최신 --no-cache` **`1.4021s`** vs `FFmpeg full` `1.5464s` (**Frehm 9.3% 빠름**).
     - **부분 대 전체 (FFmpeg 전체 재렌더 대비만)**: `Frehm` 부분 캐시(9/10 재사용) CLI `0.4874s` vs `FFmpeg full` `1.5464s` (**`3.17×`**; 인프로세스 VEB 엔진 호출 기준 `0.137s~0.178s` vs `0.723s` = **`4.06×`**).
     - **부분 대 부분 (동일 세그먼트 캐시 비교)**: `Frehm` CLI 부분 캐시 `0.4874s` vs `FFmpeg` 외부 세그먼트 캐시 래퍼(`0.2810s`) → **FFmpeg 외부 래퍼가 `1.735×` 빠름** (Python CLI 기동 + 자산/폰트 SHA-256 자동 무결성 검증 비용; `scratch/evidence_perf_item4/b07_b08_partial_fair_5rep.json`).
  4. **한글 100자막 일괄 합성 (B04, Linux Docker)**: `Frehm` `1.583s` vs `FFmpeg` `1.836s` (**13.7% 빠름, 1위**); macOS 무캐시 `1.210s → 0.537s`(-55.7%).
  5. **실시간 HD A/V 타임라인 프리뷰 & 웹 재생 (`65df470`)**: 250f 한국어 HD 데모 `30.11 FPS` (GPU, 0 drop) / `30.12 FPS` (CPU, 0 drop) + 실 Chrome 브라우저 250f 완주(**`dropped_frames = 0`**, **`unique_frames_painted = 250 / 250`**, `painted_frames = 251`, `first_frame_ms = 137.57ms`, `seek_median = 60.97ms`, `live_edit = 118.7ms`); 30분 H.264/AAC 키프레임 시크 **`~10,254 ms → 97.4 ms`** (~100×, 0-LSB).
  6. **AI 12회 연속 HD 편집 토큰 절감 (Phase 5 / Audit Item 2)**: 공식 `tiktoken o200k_base` 공정 1:1 비교 **`-80.33%` (5.08×)**, 배치 모드 **`-97.35%` (37.8×)**.
  7. **장시간(30분 54,000프레임) 영상 + `SIGKILL`/손상 자동 복구 (`65df470`)**: 최종 코드 30분 15.23초 `1,439`회 실패 `0`건·RSS 누락 `0`건(동시성 트리 피크 `721.61 MiB`, `SIGKILL` 트리 피크 `455.86 MiB`) + 30분 실제 영상 3구간 컷/믹싱 `0.61s` (AV `0.0ms`, `SIGKILL` 복구 `0 LSB`).

### 2.3 불리한 결과 전면 공개 (Honest Disclosure)

- 단발성(1회성) 무캐시 CLI 렌더에서는 Python 기동(`~0.125s`) + 3-프로세스 rawvideo 파이프 경계로 인해 단독 C 바이너리 `FFmpeg` 대비 느리고 RSS가 높습니다(macOS 5회 교차: `B01` `1.68×`, `B03_AV` `7.22×`, `B09_4K` `1.96×`; Linux Docker: `B01` `1.48×`, `B03` `10.3×`, `B09` `2.52s` vs `0.675s`).
- `B07`/`B08`에서 FFmpeg 위에 외부 세그먼트 캐시 래퍼를 직접 구현해 부분 대 부분으로 비교하면, 순수 실행 시간은 FFmpeg 외부 래퍼가 빠릅니다(`B07` `0.281s` vs `0.487s`, `B08 restore` `0.058s` vs `0.221s`).
- 기존 `15dab28`의 한계였던 30분 인터프레임 H.264 후반부(`29:50`) `~4.7~10.3s` 시크 지연은 `7f2901f` 키프레임 시크로 **`~89.6~101 ms`**(~100×)까지 해소되었습니다.

---

## 3. 기술적·경제적 타당성 재평가 (공식 `tiktoken o200k_base` 실측 vs 요금 가정 분리)

### 3.1 실측 원가 요소 (Measured, 실제 API 과금 = `$0.00`) vs 가정 단가 (Assumed)

| 항목 | 구분 | 수치 | 근거 |
|---|---|---|---|
| **공정 1:1 비교**: 현실적 `4e2b7cf`+캐시(12턴) → `Phase 5` 최적화(12턴) 누적 토큰 | **실측 (`o200k_base`)** | **`144,050 → 28,337 tok`** (`-115,713 tok`, **-80.33%**, `5.08×`) | `tiktoken 0.14.0`, 12턴 원문 UTF-8, 동일 12회 검증·캐시 |
| **별도 배치 모드**: `Phase 5` 3체크포인트 배치(10호출) 누적 토큰 | **실측 (`o200k_base`)** | **`3,815 tok`** (`-140,235 tok`, **-97.35%**, `37.8×`) | 검증 횟수 12→3회 축소 (1:1 비교와 분리 표기) |
| **참고(극단 베이스라인)**: 매 턴 전체 `project.json` + 무캐시(12턴) | **실측 (`o200k_base`)** | `3,578,356 tok` (단일 턴 최대 `756,873 tok`, 128k/200k 초과) | 비현실적 최악 사례 (손익분기 산정에 사용하지 않음) |
| 12회 HD 편집 벽시계 / CPU (공정 1:1 캐시 동등 vs 배치 3회) | **실측** | `17.38s → 17.57s` (1:1 동등) / **`5.81s` (배치 3.0×)** | CPU `21.23s → 21.50s` / **`8.66s` (배치 2.45×)** |
| **실제 지출한 외부 LLM API 비용** | **실측** | **`\$0.00` (외부 호출 0회)** | 100% 로컬 실행 |
| 공정 1:1 세션당 토큰 원가 절감 — Low (\$0.25 / \$1.00 per 1M) | **가정** | `\$0.036 → \$0.007` (**\$0.029/세션 절감**) | `115,713` tok 절감 기준 |
| 공정 1:1 세션당 토큰 원가 절감 — Mid (\$3.00 / \$15.00 per 1M) | **가정** | `\$0.432 → \$0.086` (**\$0.346/세션 절감**) | `115,713` tok 절감 기준 |
| 공정 1:1 세션당 토큰 원가 절감 — High (\$15.00 / \$75.00 per 1M) | **가정** | `\$2.161 → \$0.430` (**\$1.731/세션 절감**) | `115,713` tok 절감 기준 |
| 하이브리드 자체 엔진 개발·연간 유지비 (코덱 I/O는 FFmpeg 위임) | **가정** | **\$120,000 ~ \$250,000 / 년** | 시니어 엔지니어 1~2인년 가정 |

### 3.2 공정 1:1 기준 손익분기 및 NO-GO 구간 명시 (연간 유지비 \$120k / \$250k)

| LLM 요금 티어 (가정) | 공정 1:1 세션당 절감액 | 손익분기 월 세션 수 (\$120k/년) | 손익분기 월 세션 수 (\$250k/년) | 배치 모드(3체크포인트) 기준 월 세션 수 (\$120k / \$250k) |
|---|---:|---:|---:|---:|
| **Low (\$0.25 / \$1.00)** | \$0.0289 | **346,416 세션/월** | **721,701 세션/월** | 283,222 ~ 590,046 세션/월 |
| **Mid (\$3.00 / \$15.00)** | \$0.3462 | **28,889 세션/월** | **60,185 세션/월** | 23,547 ~ 49,057 세션/월 |
| **High (\$15.00 / \$75.00)** | \$1.7308 | **5,778 세션/월** | **12,037 세션/월** | 4,709 ~ 9,811 세션/월 |

- **정직한 경제성 및 NO-GO 구간 분석**:
  1. **토큰 절감 단독 기준으로는 Mid Tier에서 월 28,889~60,185세션 미만의 중소 규모 트래픽에서는 NO-GO(비용 회수 불가)**입니다. (이전 보고서의 `904~1,883세션/월`은 매 턴 전체 `project.json`을 주입하는 극단 베이스라인 기준 수치였으므로, 공정 1:1 비교 기준으로 정정합니다.)
  2. **컴퓨팅 원가 절감 단독 역시 NO-GO**입니다(단발성 배치에서는 FFmpeg가 더 빠르고, 캐시 적용 시 1:1 벽시계는 동등).
  3. **따라서 하이브리드 자체 엔진의 조건부 GO는 다음 두 조건 중 하나 이상이 충족될 때만 성립합니다**:
     - **(A) 제품 기능·품질 필수 요건**: FFmpeg/MLT/GStreamer 단독으로 충족할 수 없는 **실시간 인터랙티브 HD A/V 프리뷰, 결정적 한글 자막·다중 레이어 정확도(13/13), 1위 오디오/고화질 리샘플링 품질, 비파괴 CAS/원자적 복구**가 제품 핵심 가치인 경우.
     - **(B) 대규모 반복 AI 편집 트래픽**: Mid Tier 기준 **월 3만~6만 세션 이상** 또는 High Tier 기준 **월 6천~1.2만 세션 이상**(또는 세션당 편집 턴이 25~50회로 길어지는 장기 편집 세션).
  4. 반대로 **소규모 트래픽의 단발성 트랜스코딩·단순 컷 자동화**라면 **NO-GO(기존 FFmpeg 유지)**가 경제적으로 타당합니다.

### 3.3 최종 판단 (GO / NO-GO) 및 자체 엔진 범위 확정

- **최종 판정**: **조건부 GO — 하이브리드 자체 편집 코어 아키텍처 채택** (단, **토큰 절감 단독/소규모 단발 파이프라인은 NO-GO**, **코덱·컨테이너 전면 자체 개발은 영구 NO-GO**).
- **확정된 자체 개발 범위**:
  - **자체 구현(GO)**: 비파괴 JSON 타임라인·유리수 시간축, 원자적 일괄 편집·CAS·undo/redo, AI 선택 조회·Delta/Concise 프로토콜, 콘텐츠 해시 지속 청크 캐시, C11+Metal GPU Lanczos-3 합성 & Windowed-Sinc 오디오 믹서, 실시간 HD A/V 웹/API 프리뷰, 자체 한글 텍스트 레이아웃, PID-안전 복구·원본 보호.
  - **외부 교체 가능 I/O 유지(NO-GO 영역)**: 비디오/오디오 코덱 디코딩·인코딩 및 MP4/MKV 컨테이너 먹싱은 교체 가능한 `MediaIO` 경계(현재 FFmpeg)로 유지.
  - **보류 조건**: 기존 제품 `current-cli` 확보 시 동일 VEB 계약으로 사후 비교하여 마이그레이션 ROI를 최종 보정.

---

## 4. 재현 절차

```bash
# 1. CI 자동 회귀·재생·품질·성능 게이트 (정상 통과: exit 0)
.venv/bin/python scripts/run_ci_gate.py --report-path /tmp/ci_pass.json

# 2. 의도적 회귀 차단 실증 (모두 exit 1 반환)
.venv/bin/python scripts/run_ci_gate.py --skip-pytest --inject-regression playback
.venv/bin/python scripts/run_ci_gate.py --skip-pytest --inject-regression video_quality
.venv/bin/python scripts/run_ci_gate.py --skip-pytest --inject-regression audio_quality

# 3. 4-엔진 객관 영상/오디오 리샘플링 품질 비교 (Docker --init)
docker run --init --rm -v "$PWD:/work:ro" -w /work frehm-oss-compare:local \
  python3 scripts/benchmark_quality_and_oss_fair.py --output-json /tmp/quality_oss.json

# 4. macOS VEB 13종 재검증
.venv/bin/python scripts/evaluate_frehm_with_veb.py --output-dir /tmp/veb13
```
