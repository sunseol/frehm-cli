# Phase 4 보고서 (87fecca 독립 검수 보완 완료): 실제 타임라인 실시간 A/V 프리뷰 및 브라우저 Web Audio 동기 플레이어

- **보완 배경**: `87fecca` 독립 검수에서 확인된 3건 결함을 근본 수정:
  1. 250프레임 한국어 HD 데모(`korean_hd_demo/project.json`) 재생 시 매 프레임 오디오 FFmpeg 서브프로세스를 스폰하여 `24.87 FPS`, `60/60 드롭` 중복 집계 및 산술 `0ms` AV 수치가 출력되던 결함 → **유한 1초 오디오 블록 single-flight LRU 캐시 + 백그라운드 선읽기 + 정밀 페이싱 + 비중복 `presented`/`late`/`dropped`/`underruns`/실제 재생 클럭 AV 동기 계측**으로 수정.
  2. 웹 UI가 `img.src` 타이머 교체만 수행하고 PCM 송신·오디오 출력·클럭 동기화가 없던 결함 → **고속 raw RGBA 스트리밍(`/api/frame.rgba`) + 실시간 Float32 stereo PCM 스트리밍(`/api/audio.pcm`) + Web Audio API `AudioContext`/`AnalyserNode` 오디오 클럭 마스터 동기화 한국어 플레이어**로 전면 개편 (사전 내보내기 파일 재생 없음, OS 볼륨/음소거 미변경).
  3. `frehm preview --frame -2` 및 `--frame 600`이 범위 오류 없이 통과하던 결함 → `render_frame`/`render_preview`/`render` 전 경로에 `FREHM_E_INVALID_RANGE` 범위 검증 및 `render_preview` 심볼릭 링크 사전 보호·원자적 `.part` 발행 적용.
- **원본 증거 경로**:
  - 250f HD 데모 GPU/CPU CLI 실측: `scratch/evidence_audit_item1_preview/hd_250f_cli_playback.json`
  - 실제 Google Chrome 브라우저 250f A/V 검증: `scratch/evidence_audit_item1_preview/browser_250f_av_verification.json`
  - 브라우저 화면 캡처 3종: `scratch/evidence_audit_item1_preview/01_browser_initial_ui.png`, `02_browser_after_live_edit.png`, `03_browser_ended_250f.png`
- **재현 스크립트**: `scripts/verify_browser_live_av_preview.py`

---

## 1. 실제 250프레임 한국어 HD 데모 (`1280×720 @ 30fps`, 영상 내 오디오+BGM+자막+전환) 실측

| 모드 | 백엔드 | `frames_scheduled` | `frames_presented` (`on_time`/`late`) | `dropped_frames` | `audio_underruns` | 실측 `achieved_fps` | 실시간 처리 가능 FPS | A/V 클럭 오차 중앙값 (p95) | 오디오 블록 (계산 / 재사용) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **실시간 페이싱 (250f)** | **Metal GPU** | 250 | **250** | **0** (`0.0%`) | **0** | **30.11 FPS** | **196.25 FPS** | **1.772 ms** (`2.131 ms`) | 9 / 249 |
| **실시간 페이싱 (250f)** | **Native C11 CPU** | 250 | **250** | **0** (`0.0%`) | **0** | **30.12 FPS** | **197.06 FPS** | **2.058 ms** (`5.467 ms`) | 9 / 249 |
| **비페이싱 최대 (250f)** | **Metal GPU** | 250 | 250 | 0 | 0 | **409.56 FPS** | 358.56 FPS | — | 9 / 249 |
| **비페이싱 최대 (250f)** | **Native C11 CPU** | 250 | 250 | 0 | 0 | **348.73 FPS** | 312.22 FPS | — | 9 / 249 |

- 비중복 항등식 `frames_presented + dropped_frames == frames_scheduled` 및 `frames_presented == on_time_frames + late_frames` 엄격 검증.

---

## 2. 실제 Google Chrome 브라우저 250프레임 A/V 동기 검증 실측 (`15dab28` → `65df470` 개선 포함)

- **브라우저**: `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` (CDP 자동 제어, 실제 마우스 클릭으로 Play/Pause/Resume/Step/Stop 수행, 시스템 볼륨/무음 미변경)
- **`65df470` 개선 사항**: `play()`가 초기 4프레임 비디오 + 초기 오디오 청크를 병렬 프리워밍 완료 **이후**에 `baseAudioCtxTimeSec` 마스터 클럭을 래치하도록 수정(시작 직후 클럭 선행 드롭 제거), `VIDEO_PREFETCH_AHEAD` `4→8` 상향, `HTTP/1.1` Keep-Alive 및 `memoryview` 무복사 전송 적용.
- **최신 실측 (`scratch/evidence_perf_item4/chrome_live_250f/browser_250f_av_verification.json`) vs 이전 기준 비교**:
  - **고유 프레임 vs 페인트 횟수 명시 분리**:
    - **`unique_frames_painted`**: **`250 / 250` (100% — 누락 0프레임)** (이전 `15dab28`: `249 / 250`, 초기 `87fecca`: `222 / 250`)
    - **`painted_frames`**: **`251`** (재생 중 프레임 41에서 일시정지 후 재개 시 프레임 41을 1회 재페인트한 누적 캔버스 호출 수 — `unique_frames_painted`와 별도 표기)
    - **`dropped_frames`**: **`0` (`0.0%`)** (이전 `15dab28`: `1`, 초기: `10`), `late_frames = 0`, `ended_reached = true`
  - **실제 Web Audio API PCM 출력**: `audio_chunks_scheduled = 19`, `audio_underruns = 0`, **`AnalyserNode` 실측 최대 RMS = `0.1658`** (`502 / 511` 비영 샘플)
  - **실제 오디오 클럭 vs 페인트 비디오 PTS 차이**: 중앙값 `11.333 ms`, p95 `14.0 ms`, 최대 `14.0 ms` (< 0.5프레임 16.7ms)
  - **지연 단축**: `first_frame_ms` **`181.84 ms → 137.57 ms` (-24.3%)**, 세션 `seek_latency_median_ms` **`76.82 ms → 60.97 ms` (-20.6%)**, 브라우저 시크 `[79.5, 129.5, 62.0] ms`, 라이브 자막 편집 **`138.3 ms → 118.7 ms`** (`rev 0→1`, `gen 1→2`, 캔버스 픽셀 체크섬 변경 확인), 정지 후 프레임 0 복귀.
  - **장거리 30분(54,000f) H.264/AAC 랜덤 시크 (`7f2901f`)**: 콜드 `29:50` **`10,253.65 ms → ~101 ms`** (`verify_long30m` `89.60 ms`, ~100× 단축, 독립 순차 오라클 `0 LSB` 동치, 인덱싱 비용 `0.0 ms`).

---

## 3. 정밀 편집·경계·오류 회귀 테스트 (`tests/frehm/test_realtime_preview.py` 5/5 PASS)

- 별도 H.264/AAC 영상 + **`29.97fps` (`30000/1001`)** + **분할(`split_clip`)** + **배속(`3/2`)** + **지연 오디오(`+0.3s`)** + **1초/2초 블록 경계** + 라이브 편집 시 오디오 캐시 즉시 무효화 검증.
- `frehm preview --frame -2`, `--frame 600`, `--start -1`, `--end 999` → `FREHM_E_INVALID_RANGE` 거부 확인.
- HTTP API 세션 토큰(`X-Frehm-Token`) 미인증 `403` 차단, `/api/frame.rgba` 및 `/api/audio.pcm` 검증.
