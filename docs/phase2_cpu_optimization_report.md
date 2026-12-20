# Phase 2 자체 네이티브 CPU 코어 및 I/O·시크·파이프라인 최적화 보고서 (`docs/phase2_cpu_optimization_report.md`)

- **대상 목표**: 목표 13(초고속 처리·성능 최적화), 목표 16(독자 아키텍처·네이티브 최적화)
- **원칙 준수**: FFmpeg 편집 필터(`-vf`, `-af`, `-filter_complex`) 래핑 0건, `src/frehm`의 `veb` 비의존 유지, 외부 서드파티 Python 패키지 추가 0건(포터블 C11 + POSIX `pthread` 표준 라이브러리만 사용, 컴파일러 미설치 환경에서는 순수 NumPy 자동 폴백).
- **원시 프로파일 및 검증 증거**:
  - 전: `scratch/evidence_phase2_cpu/before/profile_before_009a7a7.json`
  - 후: `scratch/evidence_phase2_cpu/after/profile_after_phase2.json`
  - VEB 13/13 무수정 검증: `scratch/evidence_phase2_cpu/veb_13_after/veb_frehm_vs_ffmpeg_b01_b12.json`

---

## 1. 프로파일 기반 핵심 최적화 내역

1. **자체 C11 + POSIX `pthread` 네이티브 CPU 코어** (`src/frehm/native/frehm_native.c`, `src/frehm/native/__init__.py`):
   - `frehm_rotate_crop_resize_u8`: 회전(`0/90/180/270°`) + 크롭 + 정확 2× 박스 다운스케일(`(p00+p01+p10+p11+2)>>2`) / 중심 정렬 Q12 고정소수점 바이리니어 리사이즈를 단일 패스 멀티스레드 C11로 융합. 중간 4K 배열 및 `float32/float64` 변환 할당을 전면 제거.
   - `frehm_blend_onto_rgb24`: 정수 고정소수점 Porter-Duff Source-Over RGBA/RGB-onto-RGB24 인플레이스 블렌더(소형 오버레이 단일 스레드 타이트 루프, 대형 오버레이 멀티스레드 타일링).
   - `spatial.py`·`compositor.py` 연동 및 `FREHM_DISABLE_NATIVE=1` 대비 ≤ 1 LSB 동치 단위 테스트(`tests/frehm/test_native_cpu_core.py`) 통과.
2. **프로브·I/O·시크·버퍼·파이프라인 최적화** (`media_io.py`, `engine.py`, `core/audio.py`, `cache.py`):
   - `FFmpegMediaIO.probe_media`: `(resolved_path, size_bytes, mtime_ns, collect_vfr_pts)` 인프로세스 캐시 + B-프레임 없는 스트림에 대해 픽셀 디코드 없는 패킷 헤더 전용 `ffprobe -show_entries packet=pts,duration` 전환 + `NUMBER_OF_FRAMES` 태그 우선 활용.
   - `_RenderContext`: 검증 단계에서 확보한 `probes_cache` 공유(중복 `ffprobe` 제거) + 다중 자산(`>= 2`) 병렬 프로브.
   - `_RenderContext._composite_video_clip`: 불투명 1:1 풀프레임 `np.copyto` 고속 경로 및 불투명 풀캔버스 변환 직접 `dst=canvas` 융합 경로 추가.
   - `SequentialFFmpegVideoReader`: 재사용 `bytearray` + `readinto()` 제로-연결 읽기 + CFR 인트라 전용 코덱(FFV1 등) 정밀 입력 측 `-ss` 시크(부분 청크·중간 컷에서 폐기 프레임 디코딩 제거).
   - `mix_audio_to_wav_streaming`: 2초 블록 내 복수 클립(`K >= 2`) 오디오 범위 디코딩 `ThreadPoolExecutor` 병렬화(결정적 누적 순서 100% 보존).
   - `encode_video_stream`: 바운디드 3-슬롯 생산자-소비자 큐 스레드 + `memoryview` 제로-카피 파이프 쓰기(디코드·합성↔인코드 오버랩).
   - `cache.py`: `(resolved_path, size_bytes, mtime_ns)` 기반 자산 SHA-256 메모이제이션.

---

## 2. 최종 출력 경로 전후 실측 비교 (macOS Apple M1 Max, Python 3.14.7, FFmpeg 8.1.2)

| 시나리오 | 최적화 전 (`009a7a7`) | 최적화 후 (Phase 2) | 개선 배율 / RSS 변화 | 무수정 VEB 검증 |
|---|---:|---:|---:|---:|
| **B01** (640×360 300f H.264 BT.709) | `1.3552s` (`51.4 MB`) | **`0.6436s`** (`52.3 MB`) | **2.11× 가속** (`video_render` `0.817s→0.424s`) | **PASS** |
| **B03_AV** (10클립 연결 + 48kHz PCM) | `2.1683s` (`55.4 MB`) | **`0.8200s`** (`55.0 MB`) | **2.64× 가속** (`validate` `0.605s→0.128s`, `audio` `0.441s→0.177s`, `video` `0.966s→0.357s`) | **PASS** |
| **B05** (10 RGBA 레이어 합성) | `0.4957s` (`47.2 MB`) | **`0.3378s`** (`49.2 MB`) | **1.47× 가속** (`video_render` `0.256s→0.120s`, **2.13×**) | **PASS** |
| **B07** (자막 1글자 수정, 9/10 캐시 재사용) | 부분 `0.8118s` / 전체 `1.2126s` | 부분 **`0.1762s`** / 전체 **`0.5062s`** | 부분 **4.61× 가속** / 전체 **2.40× 가속** | **PASS** |
| **B08** (이미지 10px 이동, 5/6 캐시 재사용) | 부분 `0.3967s` / 전체 `0.5713s` | 부분 **`0.1355s`** / 전체 **`0.1954s`** | 부분 **2.93× 가속** / 전체 **2.92× 가속** | **PASS** |
| **B09** (실제 4K `3840×2160`→`1080×1920`) | `4.6589s` (`611.1 MB`) | **`0.8287s`** (**`154.4 MB`**) | **5.62× 가속** (`video_render` `4.127s→0.602s`, **6.85×**) · **RSS 74.7% 절감** | **PASS** |
| **VEB B01~B12 전체 13종** | 13/13 PASS | **13/13 PASS** | 품질·싱크·시간축·허용오차 무변경 유지 | **13/13 PASS** |
