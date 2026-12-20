# `15dab28` 후속 성능·시크·메모리 계측 및 잔여 한계 개선 종합 보고서 (`docs/perf_15dab28_optimization_report.md`)

- **기준 커밋(Baseline)**: `15dab28` (동일 장비 비교를 위해 `/tmp/frehm_baseline_15dab28` 클린 아카이브 보존)
- **엔진/CI 코드 동결 커밋**: `65df470` (연속 커밋: `85bb216` 항목 1 → `7f2901f` 항목 2 → `7f0fd91` 항목 3 → `65df470` 항목 4)
- **측정 환경**: macOS `26.6.2` arm64 (Apple M1 Max, 10 CPU / 24 GPU / 32 GB Unified RAM), Python `3.14.7`, FFmpeg `8.1.2` + Linux Docker `--init` (`frehm-oss-compare:local` Debian 13 arm64 & `python:3.12-slim`)
- **보류 항목**: 기존 제품 `current-cli` 비교·통합은 사용자 지시대로 보류(`E_ADAPTER_UNAVAILABLE`). Frehm 자체 CLI·Python API·외부 오픈소스(FFmpeg/MLT/GStreamer) 비교는 전수 수행.
- **원칙 준수**: 신규 제품 pip 의존성 0건, 허용 오차 완화 0건, 시나리오 하드코딩 0건, 무캐시 측정 중 숨김 캐시 0건, 제품(`src/frehm`)의 `veb` 비의존 및 FFmpeg 편집 필터 래퍼(`-vf`/`-af`/`-filter_complex`) 0건, 외부 유료 API 호출 0회(`\$0.00`).

---

## 1. 항목 1 — 무캐시 단발 렌더 속도 최적화 (`85bb216`)

### 1.1 단계별 프로파일 및 근본 개선 내역
- **CLI 기동·임포트 및 스키마 검증 (`__init__.py`, `cli.py`, `model.py`, `engine.py`)**: PEP 562 지연 내보내기, 서브커맨드별 지연 임포트, 순수 Python 정확 스키마 고속 경로(실패 시 `jsonschema` 폴백), 표준 라이브러리 `resource.getrusage` 사용 → `import frehm.cli` **`144.4 ms (warm) / 395.7 ms (cold) → 24.7 ms`**, CLI 기동 오버헤드 `~205 ms → ~125 ms`.
- **Metal GPU 2-Pass Separable Lanczos-3 + 사전 컴파일 `.metallib` 캐시 (`frehm_metal.{metal,m}`, `metal.py`, `engine.py`)**: 2D 루프를 `frehm_lanczos_h` + `frehm_lanczos_v_blend` 2-pass 분리 셰이더로 교체(4K 60f GPU 커널 `1,007.3 ms → 170.4 ms`), `.metallib` 해시 캐시(초기화 `117.7 ms → ~10 ms`), 불투명 전면 레이어 0에서 중복 `clear_canvas` 생략, `auto` GPU 임계치 조정(`<= 720p` 단순 합성은 C11 CPU 인플레이스, `>= 1080p` 다중 레이어·회전/크롭은 Metal GPU; `--backend gpu` 강제 시 항상 Metal).
- **디코드·텍스트·오디오 파이프라인 중첩 (`media_io.py`, `core/text.py`, `core/audio.py`)**: `SequentialFFmpegVideoReader` 바운디드 2~3슬롯 비동기 선읽기 스레드(디코드와 합성·인코드 중첩), MP4 등 `nb_frames` 존재 컨테이너 단일 프로브 유지(Matroska 등 `frame_count == 0` 컨테이너는 FFmpeg 7.x/8.x VFR 안전성을 위해 무디코드 패킷 헤더 스캔 유지), 스케일 한글 글리프 캐시(100회 `render_text_rgba` `311.5 ms → 47.2 ms`, 0-LSB 동일), 4블록 오디오 선읽기 파이프라인.
- **거부된 최적화 기록**: VideoToolbox 4K HW 디코드(`-hwaccel videotoolbox`)는 실측 결과 `max_diff=255` 픽셀 손상·속도 저하(`1.13s` vs SW `0.86s`)·RSS 증가(`734 MiB` vs `493 MiB`)가 확인되어 즉시 기각.

### 1.2 동일 장비 5회 교차 반복 무캐시(`--no-cache`, 매 회 새 프로세스) 전후 실측
- **원시 증거**: `scratch/evidence_perf_item1/ab_15dab28_vs_perf1_final_5rep.json` (웜업 1회 + 교차 5회, 동일 입력·코덱·CRF/프리셋·무캐시)

| 시나리오 | `15dab28` 중앙값 (`p95`) | `최신` 중앙값 (`p95`) | 개선율 (배수) | `15dab28 → 최신` CPU (s) | `15dab28 → 최신` 트리 RSS (MiB) | 공정 `FFmpeg` 중앙값 (s) |
|---|---:|---:|---:|---:|---:|---:|
| **`B01`** (720p 90f) | `0.7265s` (`0.737s`) | **`0.5337s`** (`0.562s`) | **-26.5% (`1.36×`)** | `2.70 → 2.41` | `410.4 → 403.3` | `0.3182s` |
| **`B03_AV`** (10클립 연결+AV) | `1.0521s` (`1.074s`) | **`0.7612s`** (`0.779s`) | **-27.6% (`1.38×`)** | `0.85 → 0.56` | `127.4 → 110.0` | `0.1055s` |
| **`B04`** (한글 100자막) | `1.2104s` (`1.267s`) | **`0.5367s`** (`0.556s`) | **-55.7% (`2.26×`)** | `3.31 → 2.46` | `419.7 → 409.7` | `0.5012s` (참고: Linux Docker 4-엔진 비교에선 Frehm 우위) |
| **`B05`** (10 RGBA 레이어) | `0.8868s` (`0.931s`) | **`0.5737s`** (`0.602s`) | **-35.3% (`1.55×`)** | `2.90 → 2.66` | `413.4 → 406.6` | `0.5105s` (`-loop 1` 90f 공정 비교, `1.12×` 근접) |
| **`B09_4K`** (4K→1080×1920) | `2.4714s` (`2.502s`) | **`1.1693s`** (`1.186s`) | **-52.7% (`2.11×`)** | `10.17 → 8.85` | `1182.9 → 1157.2` | `0.5951s` |
| **`Korean_HD_250f`** (HD 데모) | `2.0939s` (`2.126s`) | **`1.4046s`** (`1.448s`) | **-32.9% (`1.49×`)** | `9.80 → 8.71` | `530.5 → 524.6` | — (다중 클립+한글+BGM+전환 복합) |

- **불리한 수치 투명 공개**: 단발성 무캐시 CLI 실행은 Python 기동(`~125 ms`) + 별도 디코더/인코더 파이프 경계로 인해 단일 C 바이너리 `FFmpeg` 대비 `B01` `1.68×`, `B03_AV` `7.22×`, `B09_4K` `1.96×` 느리고 트리 RSS가 높음(단, `B05`는 `1.12×`, `B07` 10자막 전체 무캐시는 Frehm `1.4021s` vs FFmpeg `1.5464s`로 Frehm이 9.3% 빠름).

---

## 2. 항목 2 — 30분 H.264/AAC 장거리 랜덤 시크 최적화 (`7f2901f`)

### 2.1 근본 원인 및 개선 내역
- **원인**: 기존 `SequentialFFmpegVideoReader`가 인터프레임 코덱(`h264`, `hevc` 등)에 대해 입력 측 `-ss`를 차단하고 0프레임부터 순차 디코드하여 30분 후반부(`29:50`) 시크에 `4.7~10.3초` 소요.
- **개선 (`src/frehm/media_io.py`, `src/frehm/preview_player.py`)**:
  - 키프레임 기반 정확 입력 측 `-ss` 시크를 인터프레임 코덱(`h264`/`hevc`/`vp9`/`av1` 포함)으로 확장: `format_start_time_s`·`video_start_time_s`·유리수 `29.97fps`·B-프레임 리오더링·VFR 인덱싱 PTS 중간점을 정밀 계산하고, 불확실한 전제 조건이나 예기치 않은 EOF 시 정확성 우선으로 순차 디코드 안전 폴백.
  - `FFmpegMediaIO.read_audio_pcm_range()`에 `>= 3.0s` 2단계 하이브리드 시크(`-ss (t - 1.5) -i <p> -ss 1.5`) 적용 → AAC 0샘플 온셋 오차 & `0.000000 max_abs_diff` 검증.
  - `RealtimePreviewSession.close()`의 `_prefetch_pool.shutdown(wait=True, cancel_futures=True)` 보강으로 세션 종료 시 고아 자식 프로세스 `0`건 보장.

### 2.2 실제 30분 H.264/AAC (54,000f, 276.4 MB, `bf=2`, `GOP=90`) 전후 실측
- **원시 증거**: `scratch/evidence_perf_item2/long_30m_seek_ab.json` 및 `scratch/evidence_perf_final_verify/long30m/long_30min_video_verification.json`
- **별도 인덱싱/프록시 생성 비용**: **`0.0 ms` (0바이트)** — 별도 사전 인덱싱·프록시 파일 없이 즉시 시크.

| 시크 지점 / 지표 | `15dab28` 기준선 | `최신` (`7f2901f` / `65df470`) | 개선 배수 | 독립 순차 FFmpeg 오라클 동치 |
|---|---:|---:|---:|---|
| 콜드 후반부 `29:50` (`f=53715`, 영상+오디오) | `10,253.65 ms` | **`~101 ms`** (`verify_long30m`: **`89.60 ms`**) | **~100×** | **5/5 `0 LSB` 정확 일치 (`EXACT_PARITY_ALL: True`)** |
| 콜드 중반부 `15:00` (`f=27015`, 영상+오디오) | `9,910.55 ms` | **`~101 ms`** (`verify_long30m`: **`84.75 ms`**) | **~98×** | **0 LSB 정확 일치** |
| 콜드 24지점(0/초반/중반/29:50/끝/GOP경계 6/역방향/무작위 10) 중앙값 (`p95`) | — | **`97.41 ms`** (`p95 102.25 ms`) | — | 오디오 880Hz 펄스 RMS 동일(`0.3888~0.3891`) |
| 웜 반복 120회 중앙값 (`p95` / `max`) | — | **`99.26 ms`** (`142.13 ms` / `157.99 ms`) | — | `peak_tree_rss 184.25 MiB`, `peak_open_decoders=1`, `orphan=0`, `fds=3`, `cancel_ok=true` |
| 30분 영상 초·중·후반 3구간 컷/자막/믹싱 렌더 (`360f`) | `> 10s` | **`0.6098s`** | **> 16×** | 누적 AV 싱크 오차 **`[0.0, 0.0, 0.0] ms`**, `SIGKILL`+손상 복구 **`0 LSB`** |

- **회귀 테스트**: `tests/frehm/test_perf_item2_long_seek.py` 포함 15/15 PASS (`bf=2` 긴 GOP, `29.97fps`, 비영 시작 PTS `a.mkv`/`v.mkv`, VFR, `split_clip`/`set_speed`, AV 오프셋).

---

## 3. 항목 3 — `scripts/run_frehm_soak_30m.py` RSS 계측 누락 해결 및 최종 코드 30분+ 연속 소크 (`7f0fd91` / `65df470`)

### 3.1 근본 원인 및 수정
- **원인**: `15dab28`에서 `concurrency_and_cas`(128건) 및 `sigkill_and_corrupt_recovery`(33건)가 `_TreeRssMonitor`로 감싸이지 않아 `child_peak_rss_mb == 0.0` 누락이 발생.
- **수정 (`scripts/run_frehm_soak_30m.py`)**: 10 ms 주기 샘플링 + `start_new_session=True` 격리 자식/동시 CLI 워커 `track_pid()` 명시 등록 + 스폰/종료 직후 `sample_now()` 즉시 샘플링 + 중복 제거 재귀 후손 합산 + `rss_unit: "MiB"` 명시 + 전 5종 워크로드 및 실패 경로 감싸기 + `evaluate_rss_measurement()`로 실제 0과 미계측/누락을 엄격 분리하여 누락 1건이라도 발생 시 `ok: false` 실패 처리. 독립 `psutil` 샘플러 교차 검증(`tests/frehm/test_perf_item3_soak_rss.py` 2/2 PASS).

### 3.2 동결 최종 코드(`65df470`) 30분 15.23초 연속 소크 전수 감사 결과
- **원시 증거**: `scratch/evidence_perf_final_soak_30m/{soak_summary.json, soak_iterations.jsonl, soak_jsonl_audit.json}`
- **실행 요약**: `actual_duration_s = 1,815.23s` (30분 15.23초) · **총 `1,439`회 반복** · **실패 `0`건 (`ok: true`)** · **RSS 누락 `0`건** · 원시 JSONL `1,439`줄 전수 감사 `AUDIT_OK` (`bad_zero_rss=0`, `rss_measurement_status="measured"` 100%, `rss_unit="MiB"` 100%, 반복당 `23~119` 샘플, `open_fds=5~7`, `orphan_ffmpeg=0`, `temp_files_remaining=0`, `sources_intact=true`).

| 워크로드 유형 | 반복 수 | 누락 수 | 샘플 수 (최소/중앙) | 자식 피크 RSS (최소/중앙/최대, MiB) | 전체 트리 피크 RSS 최대 (MiB) | 최대 동시 자식 수 | 핵심 무결성 |
|---|---:|---:|---:|---:|---:|---:|---|
| `determinism` | `360` | `0` | `43 / 48.5` | `248.83 / 251.74 / 262.41` | `391.70` | `2` | 해시 불일치 `0/360` |
| `variable_edit_cache` | `360` | `0` | `29 / 32.0` | `286.28 / 291.56 / 300.50` | `427.92` | `3` | 청크 재사용 `360/360` |
| `long_multiclip_16` | `360` | `0` | `89 / 101.5` | `223.23 / 228.16 / 234.94` | `361.08` | `7` | AV 오차 `0.0 ms`, `peak_open_decoders=1` |
| `concurrency_and_cas` | `287` | **`0`** | `23 / 25.0` | `137.84 / 145.67 / 596.53` | **`721.61`** | `6` | 3-프로세스 CAS 1승 2충돌 `287/287` |
| `sigkill_and_corrupt_recovery` | `72` | **`0`** | `64 / 72.0` | `288.53 / 321.69 / 329.59` | **`455.86`** | `3` | `SIGKILL`+손상 자동 복구 `72/72` (`0 LSB`) |
| **부모 프로세스 RSS** | `1,439` | `0` | — | 시작 `95.59` → 종료 `125.08` (최대 `129.28 MiB`, 상한 `768 MiB`) | 전체 최대 **`721.61 MiB`** | `7` | 30분 누수 없음 |

---

## 4. 항목 4 — 잔여 로컬 한계 개선, 공정 비교 분리 및 CI 게이트 v3 (`65df470`)

### 4.1 고배율 정수 축소(`>= 3×`, 4K→960×540 4:1) 정밀 박스-면적 적분
- **개선**: `crop_w % dst_w == 0 && crop_h % dst_h == 0 && (crop_w/dst_w) >= 3 && (crop_h/dst_h) >= 3`일 때 C11 CPU·Metal GPU·NumPy 폴백 3경로 모두 0-LSB 동일한 정수 박스-면적 적분(`(sum + area/2) / area`) 적용(`1.5×` 1080p→720p 및 `2×` B09는 기존 Lanczos-3 유지).
- **Docker `--init` 4-엔진 공정 실측** (`scratch/evidence_perf_item4/quality_oss_fair_comparison_docker.json`, 웜업 1 + 교차 3회):
  - **4K→960×540 (4:1 무손실 FFV1)**: `Frehm` **`30.238 dB → 60.156 dB` (+29.92 dB, 4개 엔진 1위!)**, `SSIM 0.99206 → 0.99998`, `MAE 5.9544 → 0.0627`, 벽시계 **`3.429s → 2.624s` (-23.5%)**, 트리 RSS **`642.38 → 527.99 MiB` (-17.8%)** (`ffmpeg_default` `32.72 dB / 2.07s`, `ffmpeg_lanczos` `30.39 dB / 2.04s`, `gstreamer` `23.19 dB / 1.66s`, `mlt` `18.29 dB / 3.41s`).
  - **4K→960×540 (H.264 CRF=18)**: `Frehm` **`SSIM 0.99619` (4개 엔진 1위)**, 벽시계 `3.530s → 2.522s` (-28.6%), RSS `554.4 → 451.5 MiB` (-18.6%).
  - **1080p→720p (1.5× Lanczos-3)**: `48.648 dB / SSIM 0.99992` 그대로 유지, 벽시계 `1.451s → 1.222s` (-15.8%), RSS `456.5 → 418.0 MiB`.
  - **44.1k→48k 오디오 (Windowed-Sinc)**: `86.27 dB` (4개 엔진 1위) 그대로 유지, 벽시계 `0.489s → 0.311s` (-36.4%, MLT `0.348s`보다 빠름).

### 4.2 실시간 웹 A/V 프리뷰 드롭·지연 제거 (`src/frehm/preview_player.py`)
- **원인 및 수정**: `play()`가 오디오 청크 HTTP 수신 전에 `baseAudioCtxTimeSec`를 먼저 고정하던 클럭 선행 버그 수정(비디오 4프레임 + 초기 오디오 청크 병렬 선로드 완료 후 클럭 래치), `VIDEO_PREFETCH_AHEAD` `4→8` 상향, `HTTP/1.1` Keep-Alive 및 `memoryview` 무복사 전송.
- **실제 Google Chrome 250f 한국어 HD 검증 (`scratch/evidence_perf_item4/chrome_live_250f/browser_250f_av_verification.json`)**:
  - **`dropped_frames`: `1` (`15dab28`) → `0`** (`late_frames = 0`, `audio_underruns = 0`, `audio_max_rms = 0.1658`)
  - **`unique_frames_painted`: `249 / 250` → `250 / 250` (100%)** (`painted_frames = 251`: 일시정지 후 재개 시 프레임 41 1회 재페인트 포함 — 두 지표 명시 분리)
  - **`first_frame_ms`: `181.84 ms → 137.57 ms` (-24.3%)**, **`seek_latency_median_ms`: `76.82 ms → 60.97 ms` (-20.6%)**, **`live_edit_reflect_median_ms`: `124.31 ms → 105.68 ms` (-15.0%)**

### 4.3 `B07`/`B08` 부분 렌더 경쟁력 공정 분리 비교 (5회 교차, 새 프로세스)
- **원시 증거**: `scratch/evidence_perf_item4/b07_b08_partial_fair_5rep.json` (`scripts/benchmark_b07_b08_partial_fair.py`)

| 비교 축 | 시나리오 | `Frehm 15dab28` | `Frehm 최신` | `FFmpeg` 대조군 | 공정 해석 |
|---|---|---:|---:|---:|---|
| **전체 대 전체 (무캐시)** | B07 10초 10자막 (`300f`) | `1.5601s` | **`1.4021s`** (-10.1%) | `1.5464s` (FFmpeg 전체) | **무캐시 전체에서도 Frehm이 9.3% 빠름 (`0.907×`)** |
| **부분 대 전체 (참고)** | B07 1글자 수정 (9/10 재사용) | `0.6446s` | **`0.4874s`** (-24.4%) | `1.5464s` (FFmpeg 전체) | **FFmpeg 전체 재렌더 대비 CLI `3.17×`** (인프로세스 VEB `4.06×`) |
| **부분 대 부분 (동일 조건)** | B07 1글자 수정 (9/10 재사용) | `0.6446s` | **`0.4874s`** (-24.4%) | **`0.2810s`** (FFmpeg 외부 세그먼트 캐시 래퍼) | **동일 세그먼트 캐시 비교 시 FFmpeg 외부 래퍼가 `1.735×` 빠름** (Python 기동 ~125ms + SHA-256 무결성 검증 비용) |
| **부분 대 부분 / 전체** | B08 6초 이동 +10px (5/6 재사용) | `0.7465s` | **`0.4808s`** (-35.6%) | 전체 `0.9812s` / 외부캐시 `0.3485s` | FFmpeg 전체 대비 `2.04×`, 외부 캐시 대비 `1.38×` |
| **부분 대 부분 / 전체** | B08 6초 원복 (6/6 재사용) | `0.3657s` | **`0.2207s`** (-39.7%) | 전체 `0.6881s` / 외부캐시 `0.0577s` | FFmpeg 전체 대비 `3.12×`, 외부 캐시(`concat -c copy`) 대비 `3.83×` |

### 4.4 CI 게이트 v3 강화 (`ci/perf_quality_baseline.json`, `scripts/run_ci_gate.py`)
- 기존 v2 검사에 **4:1 박스-면적 PSNR (`>= 50.0 dB`)**, **긴 GOP H.264 키프레임 시크 정확도·지연 (`<= 800 ms`, `exact == true`)**, **소크 자식/트리 RSS 누락 차단 (`soak_rss_omissions <= 0`)**을 추가.
- macOS 통과(`exit 0`, 71/71 `tests/frehm/`, B05 `0.258s`, B07 `0.137s`, B09 `0.620s`/`787 MiB`, 4:1 `60.26 dB`, 시크 `36.03 ms`) 및 의도적 회귀(`seek`, `rss_omission`, `video_quality`) 전원 차단(`exit 1`) 실증 + Linux `python:3.12-slim` 클린 Docker 워크플로 동일 통과/차단 실증.

---

## 5. 해소되지 않은 잔여 한계 (과장 없이 명시)
1. **단발성 무캐시 CLI 지연·RSS**: Python 기동(`~125 ms`) + 별도 디코더/인코더 파이프 경계 때문에 1회성 단순 트랜스코딩(`B01` `1.68×`, `B03_AV` `7.22×`, `B09_4K` `1.96×`) 및 단순 `concat -c copy` 원복(`B08 restore` `3.83×`)은 단독 C 바이너리 `FFmpeg`가 여전히 빠르고 메모리가 적음.
2. **외부 세그먼트 캐시 비교**: 사용자가 FFmpeg 위에 별도의 외부 세그먼트 분할/캐시 오케스트레이터를 직접 구축한 경우(`B07` `0.281s` vs Frehm CLI `0.487s`), 1회 호출당 순수 실행 속도는 FFmpeg 래퍼가 빠름(대신 Frehm은 자산/폰트 바이트 SHA-256 자동 무효화·원자적 복구·JSON 타임라인·실시간 프리뷰를 내장 제공).
3. **VFR 패스스루 제약**: `--timing-mode vfr_passthrough`는 1 ms 정밀도 무손실 MKV 비디오 전용이며 오디오 믹싱 미지원.
4. **기존 제품 `current-cli` 미비교**: 사용자 지시에 따라 계속 보류(`E_ADAPTER_UNAVAILABLE`).

---

## 6. 재현 명령
```bash
# 1. 항목 1 무캐시 5회 교차 A/B (15dab28 vs 현재)
.venv/bin/python scripts/benchmark_perf_uncached.py --baseline-src /tmp/frehm_baseline_15dab28/src --repeats 5 --out-json /tmp/ab_uncached.json
# 2. 항목 2 실제 30분 H.264/AAC 랜덤 시크 24지점+120회 반복 A/B
.venv/bin/python scripts/benchmark_perf_long_seek.py --baseline-src /tmp/frehm_baseline_15dab28/src --out-json /tmp/long_seek_ab.json
# 3. 항목 3 최종 코드 30분+ 연속 소크 (전 워크로드 RSS 전수 계측)
.venv/bin/python scripts/run_frehm_soak_30m.py --duration-seconds 1815 --evidence-dir /tmp/soak_30m
# 4. 항목 4 B07/B08 부분 대 부분 & 전체 대 전체 5회 교차 비교
.venv/bin/python scripts/benchmark_b07_b08_partial_fair.py --baseline-src /tmp/frehm_baseline_15dab28/src --repeats 5 --out-json /tmp/b07_b08_fair.json
# 5. 항목 4 실제 Chrome 250f HD 웹 A/V 검증 & CI 게이트 v3
.venv/bin/python scripts/verify_browser_live_av_preview.py <demo_project.json> /tmp/chrome_250f
.venv/bin/python scripts/run_ci_gate.py --report-path /tmp/ci_v3_pass.json
.venv/bin/python scripts/run_ci_gate.py --skip-pytest --inject-regression seek
.venv/bin/python scripts/run_ci_gate.py --skip-pytest --inject-regression rss_omission
```
