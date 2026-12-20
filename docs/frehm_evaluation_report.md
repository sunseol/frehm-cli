# Frehm 독자 영상 편집 엔진 평가 및 검증 보고서 (`docs/frehm_evaluation_report.md`)

- **제품 패키지**: `src/frehm` (제품 전용 독립 휠 `frehm-0.1.0-py3-none-any.whl` 및 기존 VEB 호환 패키지 `veb-0.1.0-py3-none-any.whl` 동시 지원, `frehm` CLI, 공개 Python API)
- **평가 원칙**:
  - `src/frehm` 내부는 `veb` 패키지 및 벤치마크 정답·플랜·픽스처에 일절 의존하지 않음(AST 자동 격리 검증).
  - 타임라인 연산, 프레임 선택, 공간 변환, 픽셀 합성, 한글 자막 렌더링, 멀티트랙 오디오 믹싱, 원자적 상태·잠금·지속 캐시, Matroska VFR 타임스탬프 먹싱(`core/mkv_vfr.py`)은 **전부 엔진 자체 코드**로 구현되며, 원시 프레임/PCM 코어는 FFmpeg 없이 실행·테스트 가능.
  - `ffmpeg`/`ffprobe`는 교체 가능한 미디어 입출력(컨테이너 디먹스/먹스, 코덱 디코드/인코드, 픽셀/샘플 포맷 변환)으로만 제한되며 `-vf`, `-af`, `-filter_complex` 필터 래퍼를 일절 사용하지 않음.
  - VEB 검증기(`src/veb/validators/b01.py`~`b12.py`)와 허용 오차는 수정 없이 원형 그대로 외부에서 `frehm` 출력을 검증.
  - 기존 제품 CLI(`current-cli`) 비교는 사용자 확정대로 계속 보류(`E_ADAPTER_UNAVAILABLE` 유지).

---

## 1. 독립 VEB B01~B12 실측 비교 — **13/13 전원 PASS** (`frehm` vs `ffmpeg` 기준선)

실행 명령:
```bash
.venv/bin/python scripts/evaluate_frehm_with_veb.py --output-dir <out_dir>
```
원시 측정 파일: `veb_comparison_v2/veb_frehm_vs_ffmpeg_b01_b12.json` (macOS Apple Silicon, Python 3.14.7, FFmpeg 8.1.2 실측)

| 시나리오 | 검증 항목 | FFmpeg 기준선 | Frehm 엔진 | FFmpeg 시간 / RSS | Frehm 시간 / RSS | 비고 |
|---|---|---:|---:|---:|---:|---|
| **B01** | 640×360 300f H.264 BT.709 화질/PSNR/SSIM/색상 태그 | **PASS** | **PASS** | `0.523s` / `87.6 MB` | `1.350s` / `210.8 MB` | 동일 계약 통과 |
| **B02_CFR** | 900f→`[300,600)` 무손실 프레임 정확 트림 (픽셀·PTS 오차 0) | **PASS** | **PASS** | `0.116s` / `20.7 MB` | `0.487s` / `77.2 MB` | 300f 0-오차 통과 |
| **B02_VFR** | VFR 입력→VFR 가변 PTS·표시 종료 시각 무손실 보존 | **PASS** | **PASS** | `0.082s` / `0.7 MB` | `0.422s` / `53.9 MB` | `--timing-mode vfr_passthrough` + 자체 EBML 먹서 (`core/mkv_vfr.py`), 0-오차 통과 |
| **B03_AV** | 10클립 연결 300f + 48kHz 모노 PCM 480,000샘플 AV 싱크 | **PASS** | **PASS** | `0.118s` / `61.2 MB` | `2.951s` / `89.7 MB` | 영상 0-오차, 오디오 0-LSB 일치, 종료 디코더 즉시 회수 |
| **B04** | 100개 한글 자막 렌더링·배치·타이밍·영역 밖 보존 | **PASS** | **PASS** | `0.444s` / `107.2 MB` | `1.376s` / `207.3 MB` | 100자막 전수 통과 |
| **B05** | 10개 RGBA 이미지 레이어 겹침·알파·앵커·z순서·타이밍 | **PASS** | **PASS** | `0.119s` / `102.6 MB` | `0.500s` / `193.7 MB` | 전 패치·영역 밖 통과 |
| **B06** | 48kHz 스테레오 음성(0dB)+BGM(-6dB) 믹싱·채널분리·싱크·0클리핑 | **PASS** | **PASS** | `0.121s` / `16.2 MB` | `0.225s` / `65.9 MB` | 2초 블록 스트리밍 오디오 믹서 |
| **B07** | 한글 자막 1글자 수정 (전체 vs 청크 캐시 9/10 재사용) | **PASS** | **PASS** | 부분 `0.166s` | 캐시 `0.775s` / `92.2 MB` | 캐시 9/10 청크 재사용 |
| **B08** | 이미지 10px 이동 후 복원 (이동·복원 캐시 히트) | **PASS** | **PASS** | 이동 `0.110s` | 이동 `0.378s` / `93.5 MB` | 복원 6/6 청크 100% 캐시 히트 |
| **B09** | **실제 4K `3840×2160`→`1080×1920` 9:16 세로** (90° 회전·크롭·리사이즈) | **PASS** | **PASS** | `0.302s` / `467.0 MB` | `4.680s` / `1459.9 MB` | ROI·화면비·경계 번짐 0 통과 |
| **B10** | 동일 8회 + 다양 8회 반복 안정성·RSS 추세·해시 결정성 | **PASS** | **PASS** | PASS | `7.282s`, 실패 0건 | 누수/불안정 없음 |
| **B11** | 격리 프로세스 그룹 `SIGKILL` 강제 중단→복구·정상본 픽셀 일치 | **PASS** | **PASS** | PASS | `rc=-9`, 미완성 발행 0건, 고아 0건, 복구 픽셀 SHA-256 비트 일치 | 원자적 `.part`→`os.replace()` 검증 |
| **B12** | AI 연속 편집 10회 (`frehm edit` CLI + `frehm render`, 외부 API 0건) | **PASS** | **PASS** | PASS | 총 `2.149s`, 실패 0/10, 외부 호출 0건 (`\$0.00`), 영상/오디오 패치 통과 | 실제 `frehm edit` CLI 10단계 수행 |

---

## 2. `13dd906` 독립 실사용 검수 결함의 수정 전후 원인 및 해결 내역

| 영역 | 수정 전 (`13dd906`) 결함 및 원인 | 수정 후 해결 방식 및 검증 결과 |
|---|---|---|
| **혼합 프레임률 AV 동기** | 24fps 4s MKV(`1.0~1.1s` 550Hz 톤)를 30fps 프로젝트에서 `source_in=24`로 렌더 시 프로젝트 FPS(30)로 오디오 오프셋을 환산(`24/30=0.8s`)해 첫 오디오가 **`+0.200042s` 지연**됨 | 비디오 클립의 `source_in`/`source_out`을 소스 고유 FPS(`probe.fps`) 및 VFR PTS·스트림 시작 오프셋(`video_start_time_s - audio_start_time_s`) 기준으로 환산. 읽기 전용 샘플(`테스트 24.mkv`) 실측 결과 **`onset_s = 0.000042s`**, 오차 `< 0.1ms` |
| **`split_clip` 불변성** | 30fps 프로젝트 `at_timeline_frame=30` 분할 시 타임라인 프레임(+30)을 24fps 소스 프레임에 그대로 더해 `source_in=54`(정답 `48`)로 틀어지고, 페이드·키프레임도 분할 경계에서 변형됨 | `source_fps`와 유리수 속도 기반 서브프레임 위상(`source_in_phase_frames`) 계산, `fade_in_offset`/`fade_out_tail` 분할 불변화, `Fraction` 정밀 키프레임 경계 보간 적용. 분할 전후 영상 **0-픽셀 차이**, 오디오 **0.000000 차이**, `source_in=48` 정확 일치 |
| **`trim_clip` / `set_speed` / 소스 범위** | `trim_clip`에서 `source_out`만 수정 시 `duration` 미갱신, 유리수 속도 미지원, 소스 길이 초과 미차단 | `source_in`/`source_out` 단독 변경 시에도 `source_fps`+유리수 `speed`로 `duration` 자동 재계산, `[num, den]`/`"num/den"` 속도 지원, 렌더 전 `source_in >= frame_count`/`source_out > frame_count` 시 `FREHM_E_INVALID_RANGE` 명시적 차단 |
| **유리수 시각 정규화** | 직접 작성한 `project.json`의 `timeline_start=[0,1]`, `duration=[3,1]`이 `validate`는 통과하고 `preview --frame 13`에서 `int(list)` `FREHM_E_INTERNAL`로 실패 | `normalize_project_data()`를 로드·검증·편집·렌더·저장 전체 경로에 통합해 `[num, den]`/`"num/den"`/`float` 시각을 일관 정규화 |
| **데이터 보호 (캐시/초기화/데모)** | `frehm cache clear --cache-dir X`가 무관한 `X/chunk_notes.txt` 삭제; `frehm init`/`demo`가 기존 파일/디렉터리 기본 덮어쓰기 | `.frehm_cache_marker.json` 소유 표식 + 위험 경로/심볼릭 링크 차단 + 정규식 소유 파일(`chunk_NNNN_<hex16>.(mp4\|mkv\|meta.json)`)만 삭제(`FREHM_E_CACHE_UNSAFE_DIR`); `init`/`demo` 기본 덮어쓰기 금지(`FREHM_E_OVERWRITE_PROTECTED`, 명시적 `--force`만 허용) |
| **동시 편집 CAS & `summary.revision`** | 동시 4프로세스 `edit --expected-revision 1`이 파일 잠금 부재로 4건 모두 성공; `edit` 응답 `summary.revision`이 실제보다 1 작음 | 형제 잠금 파일 `.<name>.lock` 기반 POSIX `fcntl.flock(LOCK_EX)` 트랜잭션(`transactional_project_update`) 도입 → 동시 4프로세스 중 **정확히 1승 + 3충돌(`FREHM_E_REVISION_CONFLICT`)** 보장; `staging.revision` 선증가 및 `undo`/`redo` `summary.revision` 일치 |
| **`B02_VFR` 무손실 VFR 트림** | `13dd906`에서 CFR 출력 고정으로 `B02_VFR`이 `LIMIT` 판정 | 자체 순수 Python Matroska(EBML) VFR 먹서(`src/frehm/core/mkv_vfr.py`) + `--timing-mode vfr_passthrough` 구현 → 원본 프레임·상대 PTS·끝 시각(`BlockDuration`) 0-오차 보존, 무수정 VEB `B02_VFR` **PASS** |
| **장시간 메모리·디코더 수명** | 긴 오디오를 짧게 잘라도 전체 PCM 로드 및 전체 `float64` 버퍼 할당; 완료된 클립의 FFmpeg 디코더가 렌더 종료 시까지 유지 | `WavAudioIO.read_range_stereo_f64`·`FFmpegMediaIO.read_audio_pcm_range` 범위 디코딩 + 2초 블록 스트리밍 믹서(`mix_audio_to_wav_streaming`) + 프레임 진행 시 종료 클립 디코더 즉시 `close()` 회수(12클립 연속 렌더에서 `peak_open_decoders == 1`, FD 누수 0건) |

---

## 2.1 `1a58744` 후속 독립 검수 결함 수정 및 제품 전용 휠 분리 내역

| 영역 | 수정 전 (`1a58744`) 결함 및 원인 | 수정 후 해결 방식 및 실측 결과 |
|---|---|---|
| **30분 모노 WAV 프로브 전체 디코드 (`2168 MB` RSS) 및 모노 채널 오표기** | `media_io.py`의 `InMemoryMediaIO.probe_media`·`FFmpegMediaIO.probe_media`가 `.wav` 프로브 시 `WavAudioIO.read_stereo_f64`로 전체 WAV를 디코드하고 `audio_channels=2`로 하드코딩; `InMemoryMediaIO.read_audio_pcm_range`도 로컬 `.wav` fallback 시 전체 파일을 읽음 | `WavAudioIO.probe_header()`를 도입해 `wave.open` 헤더 메타데이터만 O(1) 메모리로 조회하고 정확한 채널 수(`1ch`/`2ch`)·샘플레이트·길이를 반환; `InMemoryMediaIO.read_audio_pcm_range`의 로컬 `.wav` fallback도 `read_range_stereo_f64` 직접 호출로 수정. 읽기 전용 30분 48kHz 모노 WAV(`/tmp/frehm-userflow.g7l5ea17`) 4초 720p 렌더 실측: `peak_rss_mb` **`2168.12 MB` → `199.08 MB`**(5초 WAV `200.78 MB`와 동일 수준, 출력 SHA-256 100% 일치, `inspect`/`edit`/`preview`/`render` 전 구간 전체 WAV 디코드 0건) |
| **양/음 스트림 시작 오프셋 AV 동기 (`a.mkv` 0.4초 조기 출력)** | `engine.py` `_build_streaming_audio_specs`가 `max(0.0, v_in_sec - audio_start_time_s)`로 음수 시차를 0으로 절삭해 오디오가 늦게 시작하는 파일(`a.mkv`: video 0, audio 0.4)에서 선행 무음이 누락(기대 `0.900s` vs 실측 `0.500s`); 또한 `FFmpegMediaIO.read_audio_pcm_range`의 출력 측 `-ss`가 `audio_start_time_s - format_start_time_s`를 보정하지 않아 2초 블록 경계 및 분할 시 0.4초 점프 발생 | 부호 있는 `delta_sec = v_in_sec - audio_start_time_s` 계산으로 `delta_sec < 0`일 때 출력 타임라인에 선행 무음 삽입(`place_sample`/`dur_samples`/`fade_in_offset_ms`/`source_max_sec` 정합) 및 `MediaProbe.format_start_time_s` 기반 FFmpeg `-ss` 오프셋 보정. 읽기 전용 표본(`/tmp/frehm-offset.Rnvjwbll`) 실측: `a.mkv` **`0.9000417s`**(오차 `+0.042 ms`), `v.mkv` **`0.1000417s`**(오차 `+0.042 ms`), 분할·부분 프리뷰·트림·배속·2초 블록 경계·`render_raw()` 전체 동치 회귀 통과 |
| **제품 전용 `frehm-*.whl` 독립 패키징** | 기존 루트 `pyproject.toml`이 `veb`와 `frehm`을 단일 `veb-*.whl`로 묶어 `veb` 없이 `frehm`만 독립 설치 불가 | 기존 VEB 호환 `pyproject.toml`은 유지하면서 `packaging/frehm/pyproject.toml` 및 `scripts/build_frehm_wheel.py`로 `veb` 파일/진입점이 0건인 제품 전용 `frehm-0.1.0-py3-none-any.whl` 제공. 별도 임시 venv(`import veb` → `ModuleNotFoundError`)에서 `frehm` CLI 데모 생성·재편집·독립 테스트(`tests/frehm/`) 전수 통과 검증 |

---

## 3. 외부 미디어 I/O 의존 및 현재 한계 (명시적 고지)

### 3.1 코덱·컨테이너 I/O 의존 경계
- **엔진 자체 구현(FFmpeg 비의존)**: 프로젝트 모델/JSON 검증, 유리수 시간축·CFR/VFR PTS 프레임 선택, 0/90/180/270° 회전·크롭·리사이즈, Porter-Duff RGBA 합성·키프레임·페이드·크로스페이드, 한글 11,172음절+영문 자막 렌더러, 2초 블록 스트리밍 float64 오디오 믹서·anti-clipping 리미터, POSIX `flock` CAS·원자적 롤백·지속 청크 캐시, 8-bit PNG/WAV I/O, Matroska EBML VFR 먹서.
- **교체 가능한 외부 미디어 I/O(`ffmpeg`/`ffprobe`)**: MP4/MKV/MOV 디먹스·먹스, H.264/FFV1/AAC/PCM 코덱 디코드·인코드 및 픽셀/샘플 포맷 변환에만 사용. 편집 필터 그래프(`-vf`, `-af`, `-filter_complex`)는 일절 사용하지 않음(`test_src_frehm_forbids_ffmpeg_editing_filters`로 강제).

### 3.2 현재 제약 및 미지원 범위
1. **기존 제품 CLI(`current-cli`) 비교 보류**: 사용자 확정대로 기존 제품 CLI 부재로 비교를 보류(`E_ADAPTER_UNAVAILABLE`).
2. **자막 글꼴**: 외부 다운로드 없는 결정적 재현을 위해 자체 16×16 한글 조합형 비트맵 글꼴 및 외부 JSON 비트맵 폰트(`font_path`)를 지원하며, `.ttf`/`.otf` 벡터 힌팅·이모지 셰이핑은 v1.0 미지원.
3. **VFR 패스스루 적용 범위**: `--timing-mode vfr_passthrough`는 **1ms(`1/1000s`) 정밀도의 무손실 Matroska(`.mkv`, FFV1) 단일 비디오 트랙 트림/연결 전용**이며 **동시 오디오 믹싱은 지원하지 않음(`has_audio=false`)**. VFR + 오디오 동시 믹싱이나 MP4 출력·다중 비디오 트랙 합성은 표준 CFR 타임라인 모드(`--timing-mode cfr`)를 사용.
4. **4K CPU 처리량 및 가속**: 순수 Python/NumPy CPU 파이프라인으로 4K 단일 패스(`B09`)는 네이티브 FFmpeg(`0.30s`) 대비 `4.68s` 소요(GPU Metal/CUDA 셰이더, 피치 보존 타임스트레칭, 베지어 키프레임 커브는 v1.0 범위 밖).

---

## 4. 재현 및 검증 명령
```bash
# 1) 독창적 1280x720 한글 HD 데모 생성 (외부 다운로드 0건)
.venv/bin/frehm demo --output-dir ./frehm_demo_out

# 2) frehm + VEB 전체 회귀 테스트 (283건)
.venv/bin/python -m pytest -vv tests/

# 3) VEB 외부 독립 B01~B12 13종 실측 대조 (frehm vs ffmpeg)
.venv/bin/python scripts/evaluate_frehm_with_veb.py --output-dir ./veb_eval_out
```
