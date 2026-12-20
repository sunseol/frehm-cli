# Phase 3 macOS 실제 Metal GPU 셰이더 합성기 구현 및 실기 검증 보고서 (`docs/phase3_metal_gpu_report.md`)

- **대상 목표**: 목표 10(GPU 가속 합성), 목표 16(독자 아키텍처·네이티브 최적화)
- **실기 검증 환경**: `Apple M1 Max` (24 GPU 코어, Metal 4, 통합 메모리 `hasUnifiedMemory=true`, `registryID=4294970159`, `recommendedMaxWorkingSetSize=25,559.05 MB`), 추가 외부 Python 패키지 0건(Apple 시스템 `Metal.framework` + `Foundation.framework` 직접 링크).
- **원시 측정 근거**: `scratch/evidence_phase3_metal/metal_vs_cpu_benchmark.json`

---

## 1. 구현 아키텍처 및 엄격한 백엔드 선택 정책

1. **실제 Metal 컴퓨트 셰이더** (`src/frehm/native/frehm_metal.metal`):
   - `frehm_clear_canvas`: GPU 통합 메모리(`MTLResourceStorageModeShared`) RGBA8 캔버스 초기화.
   - `frehm_composite_layer`: 단일 커널 내에서 레이어별 회전(`0/90/180/270°`) + 크롭 + 정확 2×2 박스 다운스케일 / 중심 정렬 바이리니어 스케일 + 앵커 배치 + Porter-Duff Source-Over 알파·불투명도 블렌딩을 수행(프레임당 단일 `MTLCommandBuffer` 배치 디스패치).
   - `frehm_rgba_to_rgb24`: 최종 RGBA8 캔버스를 연속 RGB24 출력 버퍼로 GPU 패킹.
2. **Objective-C 런타임 브리지 및 하드웨어 텔레메트리** (`src/frehm/native/frehm_metal.m`, `src/frehm/native/metal.py`):
   - `MTLDevice newLibraryWithSource:options:error:`로 MSL 런타임 컴파일.
   - 실제 GPU 하드웨어 타임스탬프(`MTLCommandBuffer.GPUEndTime - GPUStartTime`), 실제 `MTLDevice.name`, `total_dispatches`, `total_frames`, `total_layers`를 누적 보고.
3. **CPU 대체 실행의 GPU 오집계 금지** (`engine.py`, `cli.py`):
   - `--backend gpu` (`RenderOptions(backend="gpu")`): Metal GPU 강제 실행. Linux 등 Metal 미지원 환경이나 `FREHM_DISABLE_METAL=1`에서는 **CPU로 대체하지 않고 `FREHM_E_GPU_UNAVAILABLE` 명시적 오류 반환**(`test_forced_gpu_raises_explicit_error_when_metal_unavailable` 검증).
   - `--backend cpu`: GPU 디스패치 0건(`gpu_dispatches=0`), 네이티브 C11/NumPy CPU 강제 실행.
   - `--backend auto`(기본): macOS에서는 다중 레이어·변환·고해상도 프레임을 Metal GPU로, 비-macOS 환경에서는 CPU로 안전 폴백.
   - 독립 배포본(`frehm-0.1.0-py3-none-any.whl`): `native/frehm_native.c`, `native/frehm_metal.m`, `native/frehm_metal.metal`을 모두 포함(호스트 바이너리·`veb` 미포함).

---

## 2. Apple M1 Max 실기 성능·픽셀 오차·자원 실측

### 2.1 다중 RGBA 레이어 + 4K 변환 컴퓨트 커널 실측

| 워크로드 | Metal GPU (`Apple M1 Max`) | 네이티브 C11 CPU (8스레드) | 순수 NumPy (`4e2b7cf` 방식) | GPU 가속 배율 | 최대 픽셀 오차 (GPU vs C11 / NumPy) |
|---|---:|---:|---:|---:|---:|
| **1080p + 10 RGBA 레이어 (60f)** | **`0.0594s` (`1010.8 FPS`)**<br>커널 `0.312ms/f`, 디스패치 `780회` | `0.0724s` (`829.3 FPS`) | `0.3690s` (`162.6 FPS`) | vs C11 **`1.22×`**<br>vs NumPy **`6.22×`** | **`0 LSB`** / `2 LSB` |
| **4K→1080×1920 90° 회전·크롭·2×축소 + 10 RGBA 레이어 (30f)** | **`0.0504s` (`595.1 FPS`)**<br>커널 `0.596ms/f`, 디스패치 `390회` | `0.0759s` (`395.1 FPS`) | `3.0630s` (`9.8 FPS`) | vs C11 **`1.51×`**<br>vs NumPy **`60.76×`** | **`0 LSB`** / `2 LSB` |

### 2.2 실제 최종 출력(VEB 무수정 검증기) GPU vs CPU 실측

| 시나리오 | 백엔드 | VEB 판정 | 중앙값 벽시계 | `video_render_s` | GPU 커널 시간 / 디스패치 | Peak RSS |
|---|---|---:|---:|---:|---:|---:|
| **B09** (실제 4K→`1080×1920`, 30f) | **Metal GPU (`--backend gpu`)** | **PASS** | **`0.7948s`** | **`0.5376s`** | `30.15ms` / `90`회 (`Apple M1 Max`) | `189.0 MB` |
| | Native C11 CPU (`--backend cpu`) | **PASS** | `0.8187s` | `0.5976s` | `0.0ms` / `0`회 | `154.7 MB` |
| **B05** (640×360 10 RGBA 레이어, 90f) | **Metal GPU (`--backend gpu`)** | **PASS** | `0.4054s` | `0.1516s` | `18.02ms` / `950`회 (`Apple M1 Max`) | `59.9 MB` |
| | Native C11 CPU (`--backend cpu`) | **PASS** | **`0.3461s`** | **`0.1223s`** | `0.0ms` / `0`회 | `48.6 MB` |

> **정직한 관찰**: 저해상도 단발 CLI 호출(`B05` 640×360)에서는 프로세스당 Metal 런타임 초기화·셰이더 로드(`~50ms`)가 더해져 C11 CPU가 소폭 빠르지만, **4K 변환(`B09`)과 1080p/4K 다중 레이어 연속 합성(Phase 4 실시간 프리뷰 및 장시간 렌더)**에서는 Metal GPU가 `595~1010 FPS`(`0.31~0.60ms/f`)로 8스레드 C11 CPU 대비 **`1.22×~1.51×`**, NumPy 대비 **`6.2×~60.8×`** 우위를 입증했습니다.
