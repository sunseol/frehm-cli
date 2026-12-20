# Phase 1 오픈소스 영상 편집 엔진 공정 비교 보고서 (`docs/phase1_oss_comparison_report.md`)

- **기준 커밋**: `4e2b7cf` (`Frehm` 1차 구현 기준선)
- **비교 대상 엔진 (전원 동일 격리 환경 실행)**:
  - **FFmpeg**: `7.1.6-0+deb13u1` (gcc 14)
  - **Frehm**: `0.1.0` (`4e2b7cf`, Python 3.12 + NumPy + 동일 FFmpeg 7.1.6 순수 I/O)
  - **MLT (`melt`)**: `7.30.0` (`avformat`, `pixbuf`, `affine`, `mix`, `volume`, `avfilter.transpose/crop`)
  - **GStreamer / GES**: `1.26.2` (`gst-launch-1.0`, `ges-launch-1.0`, `x264enc`, `avenc_ffv1`, `audiomixer`, `videoflip`, `videocrop`, `videoscale`)
  - **보류 대상**: 기존 제품 `current-cli` (사용자 지시대로 보류, `E_ADAPTER_UNAVAILABLE`)
- **격리 실행 환경**: `docker/oss_compare/Dockerfile` (`frehm-oss-compare:local`, `python:3.12-slim` Debian 13 arm64, `docker run --init --rm`) — 호스트 전역 변경 0건, 제품 의존성 추가 0건.
- **공정성 프로토콜**:
  - 동일 입력 픽스처·코덱(`libx264 crf=18 preset=medium BT.709`, `ffv1 level=3`, `pcm_s16le`)·해상도·캐시 비활성(`--no-cache`) 조건.
  - 공정 시간 경계: 엔진 서브프로세스 실행 직전 → 프로세스 종료 및 출력 파일 디스크 플러시 완료.
  - 워밍업 1회(집계 제외) + 회차별 엔진 순환 교차(`cyclic_rotation_per_iteration`, 표준 시나리오 `N=5`, `B02_VFR`/`B04`/`B09(4K)` `N=3`).
  - 계측 항목: 벽시계 중앙값(`p50`)·`p95`·부트스트랩 95% CI(2,000회, 시드 42), 프로세스 트리 누적 CPU(`user+sys`), 프로세스 트리 Peak RSS, 무수정 VEB 검증기 판정·실패 코드·품질 지표·원시 로그.
- **원시 측정 데이터 및 로그**:
  - `scratch/evidence_phase1_oss/full_4e2b7cf/bench/oss_engine_comparison.json`
  - `scratch/evidence_phase1_oss/full_4e2b7cf/bench/raw_logs/<scenario>/<engine>_iter<k>.log`
- **재현 명령**:
  ```bash
  docker build -t frehm-oss-compare:local -f docker/oss_compare/Dockerfile docker/oss_compare
  docker run --init --rm -v "$(pwd):/work/frehm:ro" -v "$(pwd)/oss_out:/out" frehm-oss-compare:local bash -euo pipefail -c '
    python -m venv /tmp/venv
    /tmp/venv/bin/pip install -q setuptools -r /work/frehm/requirements.lock
    /tmp/venv/bin/pip install -q --no-deps --no-build-isolation -e /work/frehm
    /tmp/venv/bin/python /work/frehm/scripts/benchmark_oss_engines.py \
      --output-dir /out/bench --engines ffmpeg,frehm,mlt,gstreamer \
      --scenarios B01,B02_CFR,B02_VFR,B03_AV,B04,B05,B06,B09 --warmups 1 --repeats 5 --repeats-4k 3
  '
  ```

---

## 1. B01~B09 직접 실측 비교표 (동일 Docker `--init` 컨테이너, 워밍업 1회 + 교차 반복)

| 시나리오 | 엔진 | 판정 (통과/시행) | 벽시계 중앙값 (p95) | 벽시계 95% CI | CPU 중앙값 | Peak RSS 중앙값 | 비고 / 실패·미지원 사유 |
|---|---|---:|---:|---|---:|---:|---|
| **B01** (640×360 300f H.264 BT.709) | **FFmpeg** | **PASS** (5/5) | `1.2876s` (`1.2898s`) | `[1.2757, 1.2901]` | `2.35s` | `114.1 MB` | 기준선 (가장 빠름) |
| | **GStreamer** | **PASS** (5/5) | `1.3406s` (`1.3594s`) | `[1.3311, 1.3629]` | `2.37s` | `132.9 MB` | FFmpeg 대비 `1.04×` |
| | **MLT** | **PASS** (5/5) | `1.6676s` (`1.6704s`) | `[1.6584, 1.6706]` | `2.96s` | `150.2 MB` | FFmpeg 대비 `1.30×` |
| | **Frehm `4e2b7cf`** | **PASS** (5/5) | `2.7583s` (`2.7818s`) | `[2.7149, 2.7865]` | `4.05s` | `234.4 MB` | FFmpeg 대비 `2.14×` (rawvideo 파이프+Python 프레임 복사 오버헤드) |
| **B02_CFR** (900f→300f 무손실 FFV1 `gray`) | **FFmpeg** | **PASS** (5/5) | `0.1657s` (`0.1727s`) | `[0.1501, 0.1730]` | `0.13s` | `50.1 MB` | 무손실 프레임 정확 컷 |
| | **Frehm `4e2b7cf`** | **PASS** (5/5) | `0.5932s` (`0.6078s`) | `[0.5900, 0.6107]` | `0.64s` | `139.3 MB` | 0-픽셀 오차 통과 (`3.58×`) |
| | **MLT** | **FAIL** (0/5) | `0.1708s` (`0.1720s`) | `[0.1623, 0.1720]` | `0.17s` | `77.7 MB` | `FAIL_FRAME_CONTENT_MISMATCH`: 내부 `yuv422` 경유로 무손실 `gray` 픽셀 ±1 LSB 변형 |
| | **GStreamer** | **FAIL** (0/5) | `8.5696s` (`8.6005s`) | `[8.5041, 8.6061]` | `0.80s` | `94.5 MB` | `ENGINE_NONZERO_EXIT`: `ges-launch-1.0` `matroskademux` `GRAY8` 협상 실패(`not-negotiated -4`) |
| **B02_VFR** (VFR 무손실 PTS 보존) | **FFmpeg** | **PASS** (3/3) | `0.1189s` (`0.1203s`) | `[0.1174, 0.1205]` | `0.07s` | `49.9 MB` | VFR PTS·종료시각 0-오차 |
| | **Frehm `4e2b7cf`** | **PASS** (3/3) | `0.5684s` (`0.5724s`) | `[0.5673, 0.5729]` | `0.54s` | `139.4 MB` | 자체 EBML VFR 먹서 0-오차 통과 |
| | **MLT** | **UNSUPPORTED** | — | — | — | — | 고정 유리수 CFR 프로파일 강제; 가변 PTS 패스스루 미지원 |
| | **GStreamer** | **UNSUPPORTED** | — | — | — | — | GES 고정 CFR caps 강제; 가변 PTS 패스스루 미지원 |
| **B03_AV** (10클립 연결 300f + 48kHz PCM) | **FFmpeg** | **PASS** (5/5) | `0.1607s` (`0.1656s`) | `[0.1503, 0.1661]` | `0.12s` | `63.8 MB` | 기준선 |
| | **Frehm `4e2b7cf`** | **PASS** (5/5) | `3.4780s` (`3.4992s`) | `[3.4607, 3.4998]` | `2.47s` | `146.5 MB` | **21.6× 느림** (10클립×중복 `ffprobe`·디코더 프로세스 생성 병목) |
| | **MLT** | **FAIL** (0/5) | `0.2237s` (`0.2492s`) | `[0.2201, 0.2549]` | `0.21s` | `85.5 MB` | `FAIL_FRAME_CONTENT_MISMATCH` + `audio_check=False` |
| | **GStreamer** | **FAIL** (0/5) | `8.6869s` (`8.7443s`) | `[8.6528, 8.7498]` | `0.99s` | `109.2 MB` | `ENGINE_NONZERO_EXIT`: `ges-launch-1.0` `GRAY8` 협상 실패(`not-negotiated -4`) |
| **B04** (한글 100자막 비트맵 글꼴) | **FFmpeg** | **PASS** (3/3) | `1.8559s` (`1.9031s`) | `[1.8451, 1.9083]` | `3.20s` | `136.0 MB` | 기준선 |
| | **Frehm `4e2b7cf`** | **PASS** (3/3) | `2.3990s` (`2.4021s`) | `[2.3860, 2.4024]` | `3.52s` | `231.3 MB` | FFmpeg 대비 `1.29×` (근접) |
| | **MLT** | **UNSUPPORTED** | — | — | — | — | VEB JSON 비트맵 글꼴 네이티브 렌더러 부재 |
| | **GStreamer** | **UNSUPPORTED** | — | — | — | — | VEB JSON 비트맵 글꼴 네이티브 렌더러 부재 |
| **B05** (10 RGBA PNG 다중 레이어 합성) | **FFmpeg** | **PASS** (5/5) | `0.2366s` (`0.2640s`) | `[0.2106, 0.2684]` | `0.30s` | `125.1 MB` | 기준선 |
| | **Frehm `4e2b7cf`** | **PASS** (5/5) | `0.7465s` (`0.7884s`) | `[0.7306, 0.7931]` | `0.89s` | `220.2 MB` | **3.15× 느림** (NumPy `float64` 레이어 블렌딩 병목) |
| | **MLT** | **FAIL** (0/5) | `0.5882s` (`0.6313s`) | `[0.5819, 0.6323]` | `0.75s` | `145.5 MB` | `FAIL_LAYER_ALPHA_MISMATCH`: `pixbuf`+`affine` RGB→BT.601 YUV 변환 편차(ΔYUV `12.78`) |
| | **GStreamer** | **FAIL** (0/5) | `15.4629s` (`15.5767s`) | `[15.4184, 15.5847]` | `10.66s` | `246.0 MB` | `FAIL_LAYER_TIMING_MISMATCH`: GES 부동소수점 초 반올림으로 프레임 88 경계 1f 오차 + 65× 지연 |
| **B06** (48kHz 스테레오 음성+BGM -6dB) | **GStreamer** | **PASS** (5/5) | `0.0336s` (`0.0360s`) | `[0.0327, 0.0364]` | `0.01s` | `11.9 MB` | **최고속** (FFmpeg 대비 `3.5×` 빠름, 초경량 네이티브 C 파이프) |
| | **FFmpeg** | **PASS** (5/5) | `0.1164s` (`0.1260s`) | `[0.1089, 0.1282]` | `0.09s` | `51.8 MB` | 기준선 |
| | **Frehm `4e2b7cf`** | **PASS** (5/5) | `0.2895s` (`0.3136s`) | `[0.2886, 0.3188]` | `0.27s` | `90.4 MB` | Python/NumPy 기동+스트리밍 믹서 (`2.49×`) |
| | **MLT** | **PASS** (5/5) | `0.3541s` (`0.3590s`) | `[0.3493, 0.3602]` | `0.30s` | `78.2 MB` | FFmpeg 대비 `3.04×` |
| **B09** (실제 4K `3840×2160`→`1080×1920`) | **FFmpeg** | **PASS** (3/3) | `0.6692s` (`0.6912s`) | `[0.6662, 0.6936]` | `1.12s` | `405.9 MB` | 기준선 |
| | **GStreamer** | **PASS** (3/3) | `0.8458s` (`0.8662s`) | `[0.8212, 0.8685]` | `1.37s` | `457.8 MB` | FFmpeg 대비 `1.26×` (네이티브 C `videoflip+videocrop+videoscale`) |
| | **MLT** | **FAIL** (0/3) | `2.0977s` (`2.1057s`) | `[2.0956, 2.1066]` | `3.39s` | `544.4 MB` | `FAIL_ASPECT_OR_ROI_MISMATCH`: 프로파일 리사이저가 프로듀서 크롭 필터보다 선행 실행 |
| | **Frehm `4e2b7cf`** | **PASS** (3/3) | `6.4095s` (`6.4635s`) | `[6.3555, 6.4695]` | `7.19s` | `1426.3 MB` | **9.58× 느림, 3.51× RSS** (`float64` 4K 리사이즈·RGBA 승격 메모리 폭증) |

---

## 2. B07·B08·B10·B11·B12 엔진 기능 지원 매트릭스

| 시나리오 | FFmpeg (단독 CLI) | Frehm `4e2b7cf` | MLT (`melt`) | GStreamer (`gst/ges`) |
|---|---|---|---|---|
| **B07** (자막 1글자 수정·부분 캐시) | VEB 외부 래퍼 시 PASS (내장 캐시 없음) | **PASS** (내장 콘텐츠 해시 청크 캐시, 9/10 재사용) | **UNSUPPORTED** (내장 부분 캐시·비트맵 자막 없음) | **UNSUPPORTED** (내장 부분 캐시·비트맵 자막 없음) |
| **B08** (이미지 10px 이동·복원 캐시) | VEB 외부 래퍼 시 PASS (내장 캐시 없음) | **PASS** (내장 청크 캐시, 복원 6/6 100% 히트) | **UNSUPPORTED** (내장 부분 캐시 없음; 매 수정 전체 재렌더) | **UNSUPPORTED** (내장 부분 캐시 없음; 매 수정 전체 재렌더) |
| **B10** (반복 안정성) | **PASS** | **PASS** | 반복 시행 중 크래시 0건(품질 실패는 위 표 참고) | 반복 시행 중 B01/B06/B09 안정(B02/B03 협상 오류) |
| **B11** (`SIGKILL` 원자적 복구) | **UNSUPPORTED** (출력 파일 직접 기록) | **PASS** (`.part` 스테이징 + `os.replace()` 원자 발행) | **UNSUPPORTED** (출력 파일 직접 기록) | **UNSUPPORTED** (출력 파일 직접 기록) |
| **B12** (AI 10회 트랜잭션 편집) | **UNSUPPORTED** (상태/CAS API 없음) | **PASS** (구조화 JSON CLI·리비전 CAS·롤백·Undo/Redo) | **UNSUPPORTED** (XML 재생성만 가능, CAS/롤백 없음) | **UNSUPPORTED** (XGES/CLI만 제공, CAS/롤백 없음) |

---

## 3. 구조적 한계 분석 · 최적화 우선순위 · 경제성 기준선

### 3.1 오픈소스 엔진별 구조적 한계 (실측 근거)
1. **MLT (`melt 7.30.0`)**: 내부 색공간이 `yuv422`/BT.601 중심으로 설계되어 무손실 `GRAY8` 프레임 정확도(`B02_CFR`/`B03_AV`, ±1 LSB 변형)와 BT.709 알파 합성 색정확도(`B05`, ΔYUV 12.78)에서 모두 불합격. 또한 고정 CFR 프로파일로 인해 VFR 패스스루(`B02_VFR`)가 불가능하며, 프로파일 정규화가 필터보다 선행해 4K 크롭(`B09`) 좌표 정합이 까다로움.
2. **GStreamer / GES (`1.26.2`)**: 순수 C 스트리밍 파이프라인(`B01`, `B06`, `B09`)은 FFmpeg에 근접하거나 오디오(`B06` `0.034s`)에서 더 빠를 만큼 우수하나, 편집 추상화 계층(`ges-launch-1.0`)은 `GRAY8` FFV1 협상 실패(`B02_CFR`/`B03_AV`), 부동소수점 초 타임스탬프 반올림에 의한 레이어 1프레임 경계 오차 및 PNG `imagefreeze` 성능 붕괴(`B05` `15.46s`, 65× 지연)를 드러냄.
3. **FFmpeg (`7.1.6`)**: 단일 패스 일괄 인코딩/합성 처리량에서는 최강이나, 비파괴 타임라인 상태·리비전 CAS·원자적 복구(`B11`)·내장 지능형 부분 청크 캐시(`B07`/`B08`)·AI 에이전트 트랜잭션 편집(`B12`)을 자체 제공하지 않음.
4. **Frehm `4e2b7cf` (1차 구현)**: 정확도·기능 커버리지(VEB 13/13 전원 PASS, 유일한 VFR+원자복구+CAS+내장캐시 충족)에서는 4개 엔진 중 유일하게 전 항목 합격했으나, **순수 Python/NumPy `float64` 연산 및 서브프로세스 중복 호출로 인해 처리량·RSS 열세**가 명확히 드러남.

### 3.2 Phase 2~4 최적화 우선순위 (실측 격차 순)
1. **[P0 / Phase 2] `B03_AV` (`3.478s` vs `0.161s`, 21.6× 격차)**: 클립별 중복 `ffprobe` 제거(메타데이터 캐시 공유), 동일 포맷/인덱스 시크 최적화, 오디오 일괄/스트리밍 디코더 프로세스 수 축소, 불필요한 전수 디코딩/래핑 제거.
2. **[P0 / Phase 2 & Phase 3] `B09` 4K (`6.410s` / `1426 MB` vs `0.669s` / `406 MB`, 9.6× 시간 · 3.5× RSS)**: `float64` 리사이즈/RGBA 임시 버퍼 전면 제거 → **자체 C11 네이티브 CPU 코어(고정소수점 `uint8`/`int32` 회전·크롭·바이리니어 리사이즈 + 멀티스레드 타일링)**로 Phase 2에서 CPU 5~8× 가속 + RSS 60%+ 절감, 이어서 **Phase 3 macOS 실제 Metal GPU 셰이더**로 4K·다중 레이어 추가 가속.
3. **[P1 / Phase 2 & Phase 3] `B05` 10레이어 (`0.747s` vs `0.237s`, 3.15×) & `B01` (`2.758s` vs `1.288s`, 2.14×)**: 네이티브 C 고정소수점 Porter-Duff Source-Over 블렌더, 풀프레임 무변환 RGB 고속 패스스루(RGBA 승격 생략), 파이프 버퍼 재사용 및 파이프라인 병렬화(디코드↔합성↔인코드 오버랩).
4. **[P1 / Phase 2 & Phase 5] `B07`/`B08` 부분 수정·캐시 및 AI 에이전트 오버헤드**: 자산 해시 캐싱, 선택적 상태 조회·차분 응답으로 반복 편집 구간에서 FFmpeg 단일 패스 대비 시간·토큰 우위 극대화.

### 3.3 경제성 기준선 (Phase 7 최종 GO/NO-GO 재평가 기준)
- 단일 패스 무캐시 작업(`B01`, `B09`)에서는 네이티브 C/Metal 최적화로 FFmpeg/GStreamer 대비 격차를 축소하고, **다회 반복 편집(`B07`, `B08`, `B12` 10회 연속 AI 편집)과 실시간 프리뷰(Phase 4)**에서 내장 청크 캐시 + 차분 상태 API를 통해 누적 처리시간·컴퓨팅 비용·AI 토큰 비용 모두에서 기존 엔진 대비 실질적 총비용 우위(손익분기점 ≤ 2~3회 수정)를 입증하는 것을 Phase 2~7의 정량 목표로 고정한다.
