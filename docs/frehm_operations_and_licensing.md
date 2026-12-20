# Frehm 상용 운영·설치·라이선스·장애대응 매뉴얼 (`docs/frehm_operations_and_licensing.md`)

> **적용 범위 안내 (기존 보존 Python판 기준)**: 이 문서는 기존 Python 구현(`src/frehm/`, 독립 휠 `frehm-0.1.0-py3-none-any.whl`)의 설치·운영·라이선스 경계를 기록한 원본 매뉴얼입니다. 현재 기본 제품 엔진은 단독 Rust 바이너리(`rust/`)로 전환되었으며, Rust 기본 설치·전환·원복·검증 절차와 최신 근거는 [README.md](../README.md), [frehm_rust_migration_report.md](frehm_rust_migration_report.md), [frehm_quickstart_ko.md](frehm_quickstart_ko.md)를 참조하세요. (보존된 Python 검증기는 `.venv/bin/python -m frehm.cli`로 계속 실행할 수 있습니다.)

---

## 1. 설치 가이드 (독립 제품 휠 `frehm-0.1.0-py3-none-any.whl`)

`frehm` 제품은 벤치마크(`veb`)와 완전히 분리되어 단독 배포·설치됩니다.

### 1.1 필수 요구사항
- **Python**: `>= 3.10` (macOS 3.14 / Linux 3.12 검증 완료)
- **Python 의존성 (최소 3종)**: `jsonschema`, `numpy`, `psutil`
- **외부 미디어 I/O**: `ffmpeg`, `ffprobe` (디코드/인코드/먹싱 전용 — 편집 필터 미사용)
- **선택적 네이티브 가속 (자동 컴파일·폴백)**:
  - **Linux**: `gcc` + `libc6-dev` (+ 권장 `fonts-nanum`) 설치 시 C11+pthread 네이티브 CPU 코어(2-pass Lanczos-3 + Porter-Duff) 자동 컴파일 (미설치 시 순수 NumPy 자동 폴백)
  - **macOS (Apple Silicon)**: Xcode Command Line Tools (`clang`, `xcrun metal`/`metallib`) 설치 시 C11 CPU + Metal GPU 셰이더 합성기(Lanczos-3) 자동 활성화

### 1.2 격리 가상환경 설치 및 확인
```bash
python3 -m venv .venv_frehm
.venv_frehm/bin/pip install --upgrade pip
.venv_frehm/bin/pip install frehm-0.1.0-py3-none-any.whl

# 설치 및 가속 백엔드 확인 (native_cpu / metal_gpu 상태 출력)
.venv_frehm/bin/frehm --version
.venv_frehm/bin/frehm backends

# 자가 포함 한글 HD 데모 생성 및 확인
.venv_frehm/bin/frehm demo --output-dir ./my_demo
```

---

## 2. 라이선스 및 법적 경계 (License Disclosure)

| 구성 요소 | 출처 / 소유 | 라이선스 경계 및 상용 배포 시 주의사항 |
|---|---|---|
| **Frehm 코어 (`src/frehm/**`, C11/Metal 소스, 자체 한글 글꼴)** | 자체 제작 | [Frehm 라이선스](../LICENSE) 적용. 상업용 제작물은 허용하며 코드의 직접적인 상업적 이용은 별도 허락 필요 |
| **Python 런타임 의존성 (`numpy`, `psutil`, `jsonschema`)** | PyPI OSS | BSD-3-Clause / MIT (상용 배포 허용, 저작권 고지 포함) |
| **외부 프로세스 `ffmpeg` / `ffprobe`** | 시스템 외부 바이너리 (서브프로세스 I/O 호출) | **중요**: 배포 환경의 `ffmpeg`가 `--enable-gpl --enable-libx264`로 빌드된 경우, `ffmpeg` 바이너리를 번들 배포하면 GPL v2/v3 의무가 발생할 수 있음. 상용 배포 시 **(a)** 사용자/OS 설치 `ffmpeg` 사용, **(b)** LGPL 빌드(`OpenH264`/하드웨어 VideoToolbox 등) 구성, 또는 **(c)** 자체 `MediaIO` 인터페이스 구현으로 코덱 백엔드 교체를 권장. |

---

## 3. 안전한 기본값, 보안 가드 및 리소스 상한 (권장 vs 코드 강제 분리)

### 3.1 파일·경로·심볼릭 링크 보호 (Safe Defaults)
- **전 쓰기 경로 심볼릭 링크 차단 (`check_safe_output_path`)**: `frehm preview`, `frehm render`, `frehm init`, `frehm edit`/`undo`/`redo`(`project_file_lock`), `frehm demo`, `PngImageIO.write_rgb/write_rgba`, `WavAudioIO.write_pcm_i16` 모두 대상 경로를 `resolve()`하기 **전에** 대상 파일의 심볼릭 링크 및 직접 부모 디렉터리의 심볼릭 링크(OS 표준 `/tmp`, `/var`, `/etc` 제외)를 차단합니다(`FREHM_E_OVERWRITE_PROTECTED`).
- **원본·프로젝트·TOCTOU 보호**: `frehm init`·`frehm demo`는 기존 파일/비어있지 않은 디렉터리를 기본 거부(`--force` 시에도 내부 심볼릭 링크는 거부). `frehm render` 및 `frehm preview`는 등록된 모든 미디어·폰트 자산, 프로젝트 JSON, 디렉터리, 동일 inode 덮어쓰기를 영구 차단하며, 최종 `os.replace()` 직전에 보호 조건을 한 번 더 재검증합니다.
- **캐시 소유권 보호**: `ChunkCache`는 `.frehm_cache_marker.json` 표식과 엄격 정규식에 일치하는 Frehm 생성 파일만 조작하며, `/`, `/tmp`, `/var`, `$HOME`, 심볼릭 링크를 거부(`FREHM_E_CACHE_UNSAFE_DIR`).
- **원자적 편집·동시성**: `transactional_project_update`는 POSIX `fcntl.flock(LOCK_EX)` + 임시파일 `os.replace()` + `--expected-revision` CAS로 다중 에이전트 경합 시 단 1건만 성공 보장.
- **오디오 클리핑 방지 & 제한 재시도**: `anti_clip=True` 기본 활성, `--max-retries 1`(최대 5 상한), 비일시적 오류(`FREHM_E_CANCELLED`, `FREHM_E_TIMEOUT`, `FREHM_E_RESOURCE_LIMIT`, `FREHM_E_SCHEMA_INVALID`, `FREHM_E_OVERWRITE_PROTECTED`, `FREHM_E_GPU_UNAVAILABLE`)는 재시도 없이 즉시 실패.

### 3.2 HTTP 실시간 프리뷰 보안 모델 (`frehm play --web`)
- **기본 루프백 전용 바인딩**: 기본 `--host 127.0.0.1`. `0.0.0.0` 등 비루프백 바인딩은 `--allow-non-loopback`을 명시하지 않으면 즉시 거부(`FREHM_E_UNSAFE_HOST`).
- **DNS Rebinding & CSRF 차단**: 루프백 모드에서 비루프백 `Host` 헤더(`403 FREHM_E_FORBIDDEN_HOST`)와 비루프백 `Origin` 헤더(`403 FREHM_E_FORBIDDEN_ORIGIN`)를 차단.
- **세션 토큰 인증**: 서버 기동 시 암호학적 무작위 세션 토큰(`secrets.token_urlsafe(24)`)을 발급하며, 모든 `/api/*` 호출에 `X-Frehm-Token` 헤더(또는 `?token=`) 일치를 `secrets.compare_digest`로 검증(`403 FREHM_E_UNAUTHORIZED`).
- **요청 크기·동시성·타임아웃·PCM 슬라이스 강제 상한**: POST 본문 최대 `1 MiB`(`413 FREHM_E_PAYLOAD_TOO_LARGE`), 동시 요청 최대 `16`(`429 FREHM_E_OVERLOADED`), 핸들러 소켓 타임아웃 `15s`, `/api/audio.pcm` 1회 최대 `5초(240,000 samples)`(`400 FREHM_E_INVALID_RANGE`).

### 3.3 운영 권장 상한 (Recommended) vs 런타임 코드 강제 상한 (Enforced Hard Caps)

문서상 운영 권장치와 실제 코드(`src/frehm/model.py` `ENFORCED_RESOURCE_LIMITS`, `src/frehm/engine.py`, `src/frehm/preview_player.py`)에서 위반 시 오류로 차단하는 강제 상한을 명확히 구분합니다:

| 자원 항목 | 운영 권장 상한 (Recommended, 운영자 설정/모니터링) | 코드 강제 하드 상한 (Enforced in Code, 초과 시 즉시 거부) | 위반 시 오류 코드 |
|---|---|---|---|
| **캔버스 해상도** | `<= 3840×2160` (4K UHD) | 단일 축 `16 ~ 8,192 px`, 총 픽셀 `<= 7680×4320` (33,177,600 px, 8K) | `FREHM_E_RESOURCE_LIMIT` |
| **프레임률 (FPS)** | `24 ~ 60 fps` | `> 0` 및 `<= 240 fps` | `FREHM_E_RESOURCE_LIMIT` |
| **타임라인 총 길이** | `<= 60분` (단일 워커 기준) | `<= 21,600초` (6시간, 30fps 기준 648,000프레임) | `FREHM_E_RESOURCE_LIMIT` |
| **트랙 / 클립 / 자산 수** | 트랙 `<= 32`, 클립 `<= 1,000` | 트랙 `<= 128`, 클립 `<= 5,000`, 자산 `<= 5,000` | `FREHM_E_RESOURCE_LIMIT` |
| **오디오 샘플레이트 / 채널** | `44,100` 또는 `48,000 Hz`, `1~2 ch` | `8,000 ~ 192,000 Hz`, `1 ~ 2 ch` | `FREHM_E_RESOURCE_LIMIT` |
| **렌더/프리뷰 벽시계 타임아웃** | 작업 길이에 맞춰 `--timeout-s` 지정 권장 | `RenderOptions.timeout_s` / `--timeout-s` 지정 시 데드라인 강제 초과 차단 및 임시파일 정리 | `FREHM_E_TIMEOUT` |
| **재시도 횟수** | `--max-retries 1` (기본) | `MAX_ALLOWED_RETRIES = 5`로 클램프 | 자동 상한 적용 |
| **HTTP 프리뷰 요청** | 로컬 단일 사용자 세션 | 본문 `<= 1 MiB`, 동시 요청 `<= 16`, 소켓 `15s`, PCM `<= 5s` | `413` / `429` / `400` |
| **워커 RSS / 4K 트리 RSS / FD** | 부모 `<= 512 MB`, 4K 트리 `<= 1,150 MB`, FD `<= 128` (30분 소크 실측: 부모 `117~132 MB`, 30분 영상 트리 `162~187 MB`, FD `9~11`) | 프로세스 OS/컨테이너 cgroup 메모리·ulimit 설정으로 제어 (Frehm 내부는 16블록 오디오 LRU ~12 MiB·64 MiB C11 스크래치·동시 디코더 1개 유지) | 운영 환경 cgroup/ulimit |

---

## 4. 장애 대응 런북 (Incident Runbook)

| 장애 증상 / 오류 코드 | 원인 | 자동 동작 및 운영자 대응 절차 |
|---|---|---|
| **렌더 중 프로세스 강제 종료 (`SIGKILL` / OOM)** | 외부 중단 또는 호스트 장애 | 미완성 출력은 `.part.<pid>.*`에만 기록되어 최종 파일이 손상되지 않음. 동일 명령(`--cache-dir` 유지) 재실행 시 죽은 PID 임시 파일이 자동 정리(`stale_temps_cleaned`)되고 이미 커밋된 청크가 재사용되어 0-LSB 동일 결과로 자동 재개됨. |
| **캐시 파일 손상 (`chunk_*.mp4` 잘림/디스크 오류)** | 저장소 손상 또는 비정상 마운트 | `ChunkCache.lookup()`이 크기·SHA-256 불일치를 감지해 손상 청크를 자동 격리 삭제(`corrupt_chunks_rebuilt`)하고 해당 청크만 재렌더. 지속 발생 시 `frehm cache clear --cache-dir <dir>` 실행. |
| **`FREHM_E_TIMEOUT` (exit 3)** | `--timeout-s` 초과 | 실행 즉시 중단 및 `.part.*` / `.audio_*` 임시 파일과 디코더를 자동 정리(미완성 출력 미발행). `--cache-dir`을 유지한 채 타임아웃을 늘려 재실행하면 완료된 청크부터 재개. |
| **`FREHM_E_RESOURCE_LIMIT` (exit 1)** | 프로젝트가 코드 강제 하드 상한 초과 | 구조화된 `validation_errors`의 경로/메시지를 확인해 캔버스/FPS/타임라인 길이/클립 수를 상한 내로 조정. |
| **`FREHM_E_OVERWRITE_PROTECTED` (exit 2)** | 심볼릭 링크·원본 자산·프로젝트 JSON·기존 디렉터리 덮어쓰기 시도 | 대상 파일 변경 없이 즉시 차단됨. 심볼릭 링크를 제거하거나 별도의 새 출력 경로 지정. |
| **`FREHM_E_REVISION_CONFLICT` (exit 1)** | 다중 에이전트 동시 편집 경합 | 프로젝트 파일 무결성 유지됨. `frehm query <proj> --summary-only --compact-json`으로 최신 `rev` 재조회 후 새 `--expected-revision`으로 재시도. |
| **`FREHM_E_GPU_UNAVAILABLE` (exit 3)** | Linux 또는 Metal 미지원 환경에서 `--backend gpu` 강제 지정 | 정책상 CPU로 조용히 대체하지 않고 명시적 실패 반환. 기본값 `--backend auto`(또는 `--backend cpu`) 사용. |
| **VFR 출력 시 오디오 누락 또는 MP4 오류** | `--timing-mode vfr_passthrough` 제약 | VFR 무손실 패스스루는 1ms 정밀도 무손실 MKV(`.mkv`, `--lossless`) 비디오 전용이며 오디오 믹싱을 지원하지 않음. 오디오/MP4 출력이 필요하면 기본 `cfr` 모드 사용. |
