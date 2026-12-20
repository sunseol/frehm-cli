# Frehm Rust R8 추가 성능·메모리 최적화 최종 보고서 (Review2)

> **상태 요약**: **독립 후보 납품 완료 (기본 설치 미교체)** — 현재 프로젝트 기본 실행판 `.venv/bin/frehm`은 기존 R7 Review2(`850c3d31...`) 그대로 불변 유지되며, Review2 최종 후보(`f62e65f`)는 별도 Cargo target 및 패키지 경로(`runs/optimization/20261220-r8-review2/packages/`)에 독립 산출물로 전 항목 재검증·봉인되었습니다. 기존 R8 1차 원자료(`runs/optimization/20261220-r8-candidate/`, `1eeb856`) 역시 `SHA256SUMS` 포함 전수 불변 보존됩니다.

---

## 1. 최종 후보 식별자, SHA 변화 대조 및 3단계 판정 분리

| 항목 | 값 |
| --- | --- |
| 작업 브랜치 | `jacobex/frehm-r8-performance` |
| **Review2 최종 제품 소스 커밋** | **`f62e65f`** (선행: `1168602`, `211a262`, `1eeb856`, `5d02ac3`) |
| **R8 Review2 macOS arm64 바이너리** | `runs/optimization/20261220-r8-review2/packages/frehm-macos-arm64` |
| **R8 Review2 macOS arm64 SHA-256** | `f921e5fbae8256427214c71dff206dd547479c3e0cf8579061e2da7e89c4bb93` |
| R8 Review2 macOS `.tar.gz` SHA-256 | `2c9f1ba1e98f996f596eb28a6a5101534c6296f1e55b9cfa93b46550e75b119a` |
| **R8 Review2 Linux aarch64 바이너리** | `runs/optimization/20261220-r8-review2/packages/frehm-linux-aarch64` |
| **R8 Review2 Linux aarch64 SHA-256** | `77e9deb641ab001e8da07c789e46c2b5b6ae02b595a55236d5aa4d43f47b2a4a` |
| R8 Review2 Linux `.tar.gz` SHA-256 | `e9c77aed98d9e23cb24b9e119aca77d693ba2c9fbbd8aca53bfb8b146ced3b19` |
| 대조 R7 Review2 macOS / Linux SHA-256 | `850c3d31a49332b73e23b0dfb99385ebb1ab8561f7b3976be22c1c7b1ab6ccbf` / `aab97113631605b4a3d7df6f2c531dbb087a6b52b51fe31b54c7eb2ae8414bce` |
| 대조 R6 macOS 백업 SHA-256 | `3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f` |
| 대조 고정 Python 기준군 | `65df470ad584056e6fa2f9e6cfa19c648397cd75` (`/tmp/frehm_ref_65df470`) |
| 대조 FFmpeg 바이너리 SHA-256 | `dad4b30b36a1a999bfa4b6ffbde138bd17ee496c69e12eef638227dff2c6415c` (`8.1.2`) |
| 현재 설치 기본 `.venv/bin/frehm` | `850c3d31a49332b73e23b0dfb99385ebb1ab8561f7b3976be22c1c7b1ab6ccbf` (R7 불변 유지) |
| 기존 빌드 산출물 `rust/target/release/frehm` | `3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f` (R6 불변 유지) |
| Review2 증거 체크섬 봉인 | `runs/optimization/20261220-r8-review2/SHA256SUMS` (`427` 파일 `shasum -a 256 -c` PASS) |
| 보존된 R8 1차 후보 (불변 아카이브) | `runs/optimization/20261220-r8-candidate/` (`1eeb856`: macOS `a045a59f...`, Linux `b25c3095...`, `SHA256SUMS` 430파일 불변) |

### Review1 → Review2 릴리스 바이너리 SHA 대조 및 전면 재검증 근거
- `f62e65f`에서 (1) `libav_io.rs` `cargo fmt` 정정, (2) `spatial.rs` `SpatialPool`의 `#[cfg(panic = "abort")]` / `#[cfg(not(panic = "abort"))]` 분리 및 `SendMutPtr` 포인터 프로비넌스 정비, (3) `libav_shim.c` `probe_handoff`의 `stat(dev/ino/size/mtime)` 파일 동일성 검증 추가가 반영되어 **양 OS 릴리스 SHA가 모두 변경**되었습니다(macOS `a045a59f... → f921e5fb...`, Linux `b25c3095... → 77e9deb6...`).
- 따라서 기존 1차 결과 재사용 없이, **새 최종 바이너리(`f921e5fb` / `77e9deb6`)로 양 OS 전체 재검증(4자 H2H 20/20/30, 정식 R2 스위트, 양 OS CI v3, 양 OS 무Python 13 CLI, 격리 롤백, 양 OS 30분 이상 연속 소크)을 새로 수행**해 별도 디렉터리 `runs/optimization/20261220-r8-review2/`에 봉인했습니다.

### 3단계 독립 판정 (서로 혼동·마스킹하지 않음)

| 판정 축 | 결과 | 근거 |
| --- | --- | --- |
| **1. 자료·해시·보고서 정합성 (`artifact_and_report_consistency_ok`)** | **PASS (`true`)** | Review2 `SHA256SUMS` 427개 + Review1 `SHA256SUMS` 430개 전수 PASS, JSON/CSV/보고서 교차 일치, `.venv/bin/frehm`(R7)·`rust/target/release/frehm`(R6) 불변, `rustc 1.100.1` 및 클린 `git archive` 로그 확인 |
| **2. 기능·품질·안전·비회귀 계약 (`formal_suite_and_contract_ok`)** | **PASS (`true`)** | 4자 H2H `contract_ok=true`, R7/R6 회귀 **0건**, 실패율 `0.0%`, 정식 R2 스위트 `ok=true` (VEB 13/13, AI 12턴 0-LSB/PCM 0.0, Chrome 250f, 30분 시크+SIGKILL), 양 OS CI v3(명시적 R7 대조 23/23 포함, 위반 0 + 회귀주입 차단), 양 OS 무Python 13/13 CLI, 격리 롤백, 양 OS 30분 이상 연속 소크(macOS 6,056회 / Linux 2,800회, 실패·누락·고아 0) |
| **3. 숫자 목표 달성 (`all_numeric_targets_achieved`)** | **4/5 달성, 1건 미달 (`false`)** | **달성 4건**: `B09_CPU_VEB_30f_vs_R7` (`-29.42%`), `B09_4K_CPU_uncached_60f_vs_R7` (`-32.73%`), `B01_HD_uncached_vs_R6` (`-10.20%`), `VEB_B08_move_5of6_rss_within_R6` (`45.470 <= 45.565 MiB`). **미달 1건**: `B01_HD_uncached_vs_R7` (`-0.96%`, 95% CI `[1.0061, 1.0189]` 통계적 단축이나 `>= 3.0%` 목표 미달) |

> **투명성 원칙**: `r8_head_to_head_summary.json` 및 `scripts/verify_r8_report_consistency.py`는 숫자 목표 1건 미달을 숨기지 않으며 최상위 `ok = false`, `missed_numeric_targets = ["B01_HD_uncached_vs_R7"]`로 명시합니다.

---

## 2. 3대 대상 문제별 구현 내역, 안전성 보강 및 기각 실험

### 2.1 문제 1 — `B09` CPU 4K 회전/크롭/스케일 (`--backend cpu`, 커밋 `1168602`, `f62e65f`)
- **병목 프로파일**: R7 기준 `Perf6 B09_4K_CPU`(`874.8ms`)에서 `compose_s`가 `653.1ms`(74.7%), `VEB B09_CPU`(`339.7ms`)에서 `compose_s`가 `229.7ms`(67.6%)를 차지했습니다.
- **채택 최적화** (`rust/crates/frehm-core/src/spatial.rs`, 손실 `try_apply_spatial_transform_yuv420p` 경로 한정 — 무손실/프리뷰 `exact_pixel_mode=true`는 100% 원형 보존):
  1. 지연 초기화 `SpatialPool` + 스레드 로컬 스크래치(`thread_local! FusedYuvScratch`) + 출력 프레임 버퍼 풀 재사용(`acquire_frame_buf`)으로 프레임당 스레드 생성·할당 비용 제거(SD/패스스루 경로에서는 풀을 초기화하지 않아 추가 RSS 0).
  2. `deg=90/270` YUV420p→RGB 변환을 aarch64 NEON 8-wide 로드 + 2행 크로마 재사용(`neon_load_chroma8_f32`)으로 벡터화.
  3. 손실 전용 FMA H-pass(`hpass_planar8_into_ring_fast`) 및 4-tap 언롤 FMA V-pass(`vpass_accumulate_and_store_fast`) 분리.
- **패닉·언와인드 안전성 및 `panic = "abort"` 장단점·복구 특성 (`f62e65f`)**:
  - `SpatialPool`의 영속 워커 풀 및 raw-pointer 디스패치는 `#[cfg(panic = "abort")]`(릴리스 바이너리)로만 컴파일하며, `call_lock` 직렬화 + 완료 배리어(`done_count`/`done_lock`) + `SendMutPtr` 비중첩 밴드 분할 불변식을 코드 주석으로 명시했습니다.
  - `#[cfg(not(panic = "abort"))]`(`panic = "unwind"`, `cargo test`·debug·외부 워크스페이스 임베딩 빌드)에서는 `std::thread::scope`로 동일 밴드 분할을 실행해 호출자(`f(0)`·overflow) 또는 백그라운드 워커 패닉 시에도 모든 워커가 자동 join된 뒤 유한 종료하며 재사용 가능합니다(신규 단위 테스트 3건으로 검증: 전 밴드 정확히 1회 실행, 호출자 패닉 join+재사용, 워커 패닉 유한 종료+재사용).
  - **`[profile.release] panic = "abort"` 트레이드오프**: 릴리스 바이너리 크기 축소(`2.14 → 1.57 MB`)·코드생성 최적화·`SpatialPool` 언와인드 불가 보장의 이점이 있는 반면, 릴리스 바이너리 내부에서 패닉 발생 시 Rust 언와인드/`catch_unwind` 없이 프로세스가 즉시 비정상 종료합니다. CLI 워크플로는 출력 파일 임시 경로 작성 후 원자적 `rename` 발행과 캐시 청크 SHA-256 검증(1비트 손상 격리·재빌드)으로 급작스런 프로세스 종료 시에도 프로젝트·출력·캐시 무결성을 복구합니다.
- **품질·호환 정밀 구분**:
  - **정확 픽셀 경로(`--lossless` FFV1, `preview`, `VEB B09_CPU` 30f)**: `exact_pixel_mode=true`로 보호되어 `--lossless` 전 60프레임 및 `preview` PNG가 R7과 **0-LSB 완전 일치**하며, `VEB B09_CPU` 30f(`186,624,000 B`)도 R7과 **0-LSB 완전 일치**합니다(색 태그 `bt709`/`tv`/`yuv420p`, 출력 `5,690 B` 동일).
  - **손실 `Perf6 B09_4K_CPU` 60f (`--preset fast --crf 18`)**: R7과 R8의 손실 H.264 전 프레임 직접 비교는 **`exact_0lsb = false`, `PSNR = 42.959 dB`, `MAE = 0.32342`, `max_diff = 76`**입니다(프레임 0은 `0-LSB` 일치, 색 태그 일치, 크기비 `1.00001`). 동일 융합 커널을 `--crf 0`(무손실 H.264)로 직접 대조하면 전 60프레임 **`PSNR = 106.6907 dB`, `MAE = 0.00000`, `max_diff = 3`**(FMA `.5` 경계 반올림)이며, 공통 무손실 기준 영상 대비 화질은 **`R7 = 29.6042 dB (MAE 2.19693)` vs `R8 = 29.6042 dB (MAE 2.19744)`**로 차이 `0.0000 dB`입니다. 즉 손실 H.264 경로의 `42.959 dB / max_diff 76`은 미세 반올림에 따른 x264 인터프레임 모드 차이이며, 무손실/프리뷰의 0-LSB 계약과는 명확히 구분됩니다.
  - Linux 2-vCPU CI v3 (`rust_cpu`): `b09_wall_s = 0.8833s`, `b09_peak_rss_mb = 349.40 MiB`.

### 2.2 문제 2 — `B01` 90f HD 무캐시 (커밋 `211a262`, `1eeb856`, `f62e65f`)
- **채택 최적화** (`rust/crates/frehm-core/src/libav_shim.c`, `libav_io.rs`, `media_io.rs`, `engine.rs`, `rust/Cargo.toml`):
  1. `frehm_av_probe_raw`(`scan_packets==0`) → `frehm_av_video_open` 간 1-슬롯 뮤텍스 보호 `AVFormatContext` 핸드오프(`f62e65f`에서 `stat(st_dev/st_ino/st_size/st_mtime)` 동일성 검증 추가로 동일 경로 파일 덮어쓰기 시 스테일 컨텍스트 재사용 방지).
  2. `AVBufferPool` 기반 무복사 BT.709 `AVFrame` 변환·제출(`frehm_av_video_convert_bt709_avframe` + `frehm_av_enc_write_avframe`, `OwnedAvFrame` RAII)로 124MB 평면 `memcpy` 및 3-워커 SWS 경합 제거(90/90f R7·R6 0-LSB 완전 일치 유지).
  3. `frehm_av_enc_open`을 인코더 스레드 내부로 이동해 디코더 열기/초기 디코드와 중첩; `[profile.release]` `lto = "fat"`, `panic = "abort"`, `strip = "symbols"`.
- **결과 및 `B01 vs R7` 3% 미달 해석** (`runs/optimization/20261220-r8-candidate/b01_alt_experiment/b01_r8_alternatives.json`):
  - **R6 대비 원래 목표 달성**: R6 `0.2990s` → **R8 `0.2685s` (`-10.20%`, 95% CI `1.1040..1.1231`)**, FFmpeg(`0.2723s`) **추월**(`FF/R8 = 1.0142x`), 최대 RSS `-21.33 MiB`(`290.53 → 269.20 MiB`).
  - **R7 대비 통계적 단축(`-0.96%`, `R7/R8 = 1.0110x [1.0061, 1.0189]`), `>= 3.0%` 목표는 미달**:
    - macOS dyld 시작 실측(`empty_c 2.639ms`, `metal_foundation_only 4.353ms`, `libav_only 23.039ms`, `metal_plus_libav 21.763ms`, `r8 --version 22.466ms`) + `libx264 preset=fast CRF=18 threads=0` 90f 720p 인코드(`~231ms`) + 프로브(`1.5ms`) + 출력 SHA-256(`1.2ms`) + 하네스 모니터(`~5ms`)의 구성 요소 합산 **경험적 추정치가 약 `~261ms`**입니다.
    - 이 수치는 **현재 단발 CLI + 동적 libav + 동일 `libx264` 파라미터 아키텍처에서의 경험적 하한 추정**이며, 다른 아키텍처(예: 정적 링크/커스텀 링킹 등)를 포함한 물리적 불가능성의 수학적 증명은 아닙니다. 다만 본 과제 제약(신규 의존성/전역 설치/인코더·출력 변경 금지, 90f 0-LSB 일치) 범위에서는 3% 추가 단축을 달성하지 못했으므로 미달로 명시합니다.

### 2.3 문제 3 — `VEB_B08_move_5of6` 이미지 이동 메모리 복구 (커밋 `211a262`, `1eeb856`)
- **원인 분석**: R7에서 외부 `ffmpeg` 자식을 인프로세스 `libavcodec`/`libx264`로 통합하면서 단기 30f SD 캐시 청크 1개(`640×360`) 인코드에 10-스레드 프레임 병렬 `libx264` DPB·lookahead + 10-스레드 SD 디코더 + 인코더 flush 동안 디코더 미해제가 겹쳐 커널 `max_rss`가 `85.48 MiB`(30쌍 레거시 폴링 중앙값 `59.27 MiB`)까지 증가했습니다.
- **채택 최적화**:
  1. 단기 SD 캐시 청크(`is_chunk_encode && !is_mkv && w*h <= 640*480 && gop <= 30`)에 한정해 `threads <= 4` + `sliced-threads=1:rc-lookahead=6:sync-lookahead=0` 적용(비청크 및 HD/4K 경로는 기본 x264 파라미터 100% 보존).
  2. SD 비-FFV1 디코더 `thread_count = 1` 제한(0-LSB 동일 디코드) + 청크 프레임 생성 직후 인코더 flush 전 `ctx.close_decoders()` 즉시 해제.
  3. 지연 할당(`cur_buf`, `e->vframe`) + SD 청크 인코드 한정 `direct_depth = 1`(비청크 SD `VEB B03_AV`는 `depth = 6` 유지).

### 2.4 기각·폐기된 실험 대안 (모두 실측 근거로 기각)
| 기각 대안 | 가설 | 실측 근거 | 판정 |
| --- | --- | --- | --- |
| Metal/Foundation 지연 `dlopen` | CPU 전용 `B01`에서 dyld 시작비 15~20ms 절감 | `libav_only 23.039ms` vs `metal_plus_libav 21.763ms` (`libavcodec`이 이미 Apple 미디어 프레임워크 로드) | **기각** (이득 `0ms`) |
| `B01` FFV1 디코더/SWS 스레드 튜닝 | `dth=1/2/4/6`, `sws_th=2/4`로 `libx264` 경합 완화 | C 비동기 `AVBufferPool` 하네스 실측: `dth=0, sws_th=1 (259.8ms)`가 `sws_th=2 (263.2ms)`, `sws_th=4 (260.5ms)`, `dth=6 (262.8~267.7ms)`보다 빠름 | **기각** (`dth=0, sws_th=1` 유지) |
| `B01` 순수 Rust 근사 BT.601→BT.709 행렬 | `libswscale` 대체로 2~4ms 단축 | `sws_scale`의 클리핑 감마 경로와 1-LSB 드리프트 위험(Linux FFmpeg 7.1 vs macOS 8.1) | **기각** (90f 0-LSB 정확성 우선) |
| `B08` 프레임 스레드 `th=6, la=16` | 완화된 lookahead로 RSS 복구 | 커널 `max_rss`는 `67.0 MiB`로 감소했으나 레거시 폴링 중앙값 `56.09 MiB`로 R6 초과 | **폐기** (슬라이스 스레드 `th<=4` 채택으로 `45.47 MiB` 달성) |
| 모든 SD 경로에 `direct_depth=1` 적용 | SD 전체 큐 축소 | 비청크 `VEB B03_AV`(64×64 FFV1 300f)에 `+0.8ms` 회귀(`ci_hi=0.9993`) 유발 | **수정** (`1eeb856`에서 청크 인코드로 한정해 회귀 제거) |

---

## 3. 4자 교차 실측 결과 (Review2 `f921e5fb`, R6/R7/R8/FFmpeg 동일 호스트 macOS arm64)

### 3.1 R8 5대 핵심 목표 판정표
| 목표 ID | 기준 | R6 중앙값 | R7 중앙값 | **R8 중앙값** | R8 변화율 | 95% 부트스트랩 CI | FFmpeg 판정 | 달성 |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- | --- |
| `B09_CPU_VEB_30f_vs_R7` | R7 대비 `>= 10%` | `0.5135s` | `0.3406s` | **`0.2404s`** | **`-29.42%`** (vs R6 `-53.18%`) | `R7/R8 1.4165x [1.4085, 1.4286]` | **R8 추월** (`FF 0.2679s`, `1.1139x`) | **달성** |
| `B09_4K_CPU_uncached_60f_vs_R7` | R7 대비 `>= 10%` | `1.2897s` | `0.8834s` | **`0.5943s`** | **`-32.73%`** (vs R6 `-53.92%`) | `R7/R8 1.4873x [1.4787, 1.4978]` | FFmpeg 우위 (`0.4939s`, 격차 `78.9%→20.3%`) | **달성** |
| `B01_HD_uncached_vs_R6` | R6 대비 `>= 10%` | `0.2990s` | `0.2711s` | **`0.2685s`** | **`-10.20%`** | `R6/R8 1.1103x [1.1040, 1.1231]` | **R8 추월** (`FF 0.2723s`, `1.0142x`) | **달성** |
| `B01_HD_uncached_vs_R7` | R7 대비 `>= 3%` | `0.2990s` | `0.2711s` | **`0.2685s`** | **`-0.96%`** (통계적 단축) | `R7/R8 1.0110x [1.0061, 1.0189]` | **R8 추월** (`FF 0.2723s`, `1.0142x`) | **미달** (`< 3.0%`) |
| `VEB_B08_move_5of6_rss_within_R6` | 30쌍 RSS `<= R6` + 비회귀 | `45.565 MiB` (`0.1207s`) | `59.270 MiB` (`0.0694s`) | **`45.470 MiB`** (**`0.0660s`**) | **RSS `-0.095 MiB` vs R6 / `-13.80 MiB` vs R7** (속도 `+4.90%`) | `RSS R7/R8 1.2968x [1.2849, 1.3216]`; `Wall R7/R8 1.0454x [1.0266, 1.0582]` | partial FFmpeg RSS=`n/a` (계측 제외, §3.4) | **달성** |

### 3.2 Part A — VEB 단발 20쌍 교차 (9개 시나리오, R7/R6 회귀 0건)
| 시나리오 | R6 (s) | R7 (s) | **R8 (s)** | R8 p95 (s) | vs R7 | vs R6 | `R7/R8` 95% CI | FFmpeg (s) | FFmpeg 판정 | R8 Max RSS (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: |
| `B01` | 0.3967 | 0.3648 | **0.3636** | 0.3701 | +0.33% | +8.34% | `[0.9982, 1.0145]` | 0.4967 | `R8_FASTER_THAN_FFMPEG` | 116.92 |
| `B02_CFR` | 0.0826 | 0.0555 | **0.0554** | 0.0575 | +0.18% | +32.93% | `[0.9786, 1.0433]` | 0.0862 | `R8_FASTER_THAN_FFMPEG` | 20.81 |
| `B02_VFR` | 0.0645 | 0.0384 | **0.0380** | 0.0395 | +1.04% | +41.09% | `[0.9897, 1.0238]` | 0.0650 | `R8_FASTER_THAN_FFMPEG` | 1.41 |
| `B03_AV` | 0.1136 | 0.0698 | **0.0696** | 0.0733 | +0.29% | +38.73% | `[0.9920, 1.0239]` | 0.0888 | `R8_FASTER_THAN_FFMPEG` | 30.28 |
| `B04` | 0.3015 | 0.2888 | **0.2886** | 0.2937 | +0.07% | +4.28% | `[0.9941, 1.0092]` | 0.7016 | `R8_FASTER_THAN_FFMPEG` | 118.52 |
| `B05` | 0.1127 | 0.0880 | **0.0875** | 0.0885 | +0.57% | +22.36% | `[1.0017, 1.0146]` | 0.1056 | `R8_FASTER_THAN_FFMPEG` | 112.02 |
| `B06` | 0.0955 | 0.0382 | **0.0389** | 0.0405 | -1.83% | +59.27% | `[0.9646, 1.0040]` | 0.0908 | `R8_FASTER_THAN_FFMPEG` | 1.38 |
| **`B09_CPU`** | 0.5135 | 0.3406 | **0.2404** | 0.2490 | **+29.42%** | **+53.18%** | **`[1.4085, 1.4286]`** | 0.2679 | **`R8_FASTER_THAN_FFMPEG`** | 596.11 |
| `B09_GPU` | 0.4208 | 0.4123 | **0.4253** | 0.4382 | -3.15% | -1.07% | `[0.9600, 1.0026]` | N/A | `N/A` (Metal 커스텀 셰이더) | 691.17 |

### 3.3 Part B — 별도 무캐시 Perf6 20쌍 교차 (`chunks_reused == 0`, R7/R6 회귀 0건)
| 시나리오 | R6 (s) | R7 (s) | **R8 (s)** | R8 p95 (s) | vs R7 | vs R6 | `R7/R8` 95% CI | FFmpeg (s) | FFmpeg 판정 | R7→R8 Max RSS (MiB) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: |
| **`B01`** | 0.2990 | 0.2711 | **0.2685** | 0.2855 | **+0.96%** | **+10.20%** | **`[1.0061, 1.0189]`** | 0.2723 | **`R8_FASTER_THAN_FFMPEG`** | 290.53 → **269.20** |
| `B03_AV` | 0.1726 | 0.1156 | **0.1151** | 0.1174 | +0.43% | +33.31% | `[0.9897, 1.0091]` | 0.0871 | `FFMPEG_FASTER` | 34.84 → 35.25 |
| `B04` | 0.2597 | 0.1862 | **0.1844** | 0.1875 | +0.97% | +28.99% | `[1.0024, 1.0114]` | N/A | `N/A` | 312.41 → 309.72 |
| `B05` | 0.3247 | 0.3047 | **0.3046** | 0.3252 | +0.03% | +6.19% | `[0.9938, 1.0091]` | 0.4092 | `R8_FASTER_THAN_FFMPEG` | 302.84 → 303.25 |
| **`B09_4K_CPU`** | 1.2897 | 0.8834 | **0.5943** | 0.6101 | **+32.73%** | **+53.92%** | **`[1.4787, 1.4978]`** | 0.4939 | `FFMPEG_FASTER` | 868.59 → **833.45** |
| `B09_4K_GPU` | 0.8245 | 0.8157 | **0.8075** | 0.8276 | +1.01% | +2.06% | `[0.9917, 1.0209]` | N/A | `N/A` | 915.56 → 915.84 |
| `Korean_HD_250f` | 0.5788 | 0.5252 | **0.5174** | 0.5294 | +1.49% | +10.61% | `[1.0064, 1.0197]` | N/A | `N/A` | 343.08 → 339.44 |

- **전 프레임 패리티 계약**: `B01`(90f R7 & R6 0-LSB), `B04`(150f 0-LSB), `B05`(90f 0-LSB), `Korean_HD_250f`(250f + PCM 0-LSB), `B09_4K_GPU`(60f 0-LSB), `B03_AV`(300f 원본 10클립 YUV420p & PCM & PTS 0-LSB; R6는 RGB24 왕복 손실 존재), `B09_4K_CPU`(손실 H.264 CRF18 vs R7: `exact_0lsb=false`, `PSNR 42.959 dB`, `MAE 0.32342`, `max_diff 76`; CRF0 융합 커널: `PSNR 106.6907 dB`, `MAE 0.0`, `max_diff 3`; 무손실 기준 대비 화질 `29.6042 dB` 동일; `--lossless`/`preview` 0-LSB exact).

### 3.4 Part C — 부분편집 및 `VEB_B08_move_5of6` 30쌍 RSS 심층 감사 (이상치 제거 없음)

> **계측 범위 구분**: 외부 FFmpeg VEB 부분편집 하네스는 Python 내부 `execute_b07_paths`/`execute_b08_paths`로 실행되며 `partial_h2h_b08_30rep.csv`에서 `rss_measurement_status = "n/a"`로 **RSS 계측에서 제외**됩니다(벽시계 시간만 기록). 따라서 아래 RSS 분포·시계열 비교는 Frehm R6/R7/R8 3자 간 동일 조건 계측치입니다.

#### 3.4.1 `VEB_B08_move_5of6` **30쌍 레거시 10ms 폴링** 동시 PID 트리 RSS 분포 (이상치 보존)
| 엔진 | 표본 수 / 누락 | 폴링 샘플 중앙/최소 | RSS 중앙값 (MiB) | p95 (MiB) | 최대 (MiB) | 최소 (MiB) | IQR (MiB) | Tukey 이상치(제거 금지) | 자식 프로세스 관측 |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| **R6** | 30 / 0 | 5.0 / 5 | `45.565` | `60.80` | `103.86` | `35.19` | `9.81` | **1건 `[103.86]`** | 30/30회 (`ffmpeg` 자식) |
| **R7** | 30 / 0 | 3.0 / 3 | `59.270` | `62.11` | `62.20` | `53.69` | `2.69` | 0건 `[]` | 0/30회 (인프로세스) |
| **R8** | **30 / 0** | **3.0 / 3** | **`45.470`** | **`45.88`** | **`45.94`** | **`45.28`** | **`0.28`** | **0건 `[]`** | **0/30회 (인프로세스)** |

#### 3.4.2 별도 **10쌍 고빈도 1ms 시계열 & 커널 `/usr/bin/time -l`** 단기 작업 과소계측 검증
| 측정 방식 (별도 10쌍 순환) | R6 (`3d64d61b`) | R7 (`850c3d31`) | **R8 (`f921e5fb`)** | 해석 |
| --- | ---: | ---: | ---: | --- |
| **1ms 고빈도 PID 트리 시계열 중앙값 (10쌍)** | `106.280 MiB` (루트 `32.19` + 자식 `ffmpeg` `74.515`) | `84.815 MiB` (루트 단독) | **`45.565 MiB`** (루트 단독) | macOS 10ms `psutil.children()`은 R6의 30ms 단기 `ffmpeg` 자식 피크(`74.5 MiB`)를 대부분 놓쳐 `45.57 MiB`로 과소계측; R8은 R6 실피크 대비 **-57.1%**, R7 대비 **-46.3%** |
| **커널 `/usr/bin/time -l` `max_rss` 중앙값 (10쌍)** | `74.774 MiB` | `85.476 MiB` | **`45.891 MiB`** | 폴링 누락 없는 커널 최고치 기준 R7 대비 **-46.3%** |
| **커널 `/usr/bin/time -l` `peak_footprint` 중앙값 (10쌍)** | `22.407 MiB` (부모만 집계, 자식 제외) | `74.868 MiB` | **`35.079 MiB`** | 동일 인프로세스 R7 대비 **-53.1%** |

#### 3.4.3 부분편집 전체 6시나리오 (HD B08 소폭 차이 포함) 및 1비트 손상 복구 드릴
| 시나리오 | 쌍 | R6 Wall (s) | R7 Wall (s) | **R8 Wall (s)** | vs R7 / vs R6 | R6 / R7 / **R8** RSS 중앙값 (MiB) |
| --- | ---: | ---: | ---: | ---: | --- | --- |
| `VEB_B07_9of10` | 10 | 0.1509 | 0.1009 | **0.0983** | +2.58% / +34.86% | 133.28 / 105.09 / **100.36** |
| `VEB_B08_move_5of6` | 30 | 0.1207 | 0.0694 | **0.0660** | **+4.90%** / **+45.32%** | 45.565 / 59.270 / **45.470** |
| `VEB_B08_restore_6of6` | 30 | 0.0628 | 0.0343 | **0.0343** | +0.00% / +45.38% | 24.275 / 1.340 / **1.340** |
| `HD_B07_300f_9of10` | 10 | 0.3113 | 0.2504 | **0.2506** | -0.08% / +19.50% | 304.205 / 281.355 / **281.700** (`+0.34 MiB`) |
| `HD_B08_180f_move_5of6` | 10 | 0.2957 | 0.2408 | **0.2390** | +0.75% / +19.17% | 304.090 / 280.560 / **279.445** (`-1.11 MiB`) |
| `HD_B08_180f_restore_6of6` | 10 | 0.1120 | 0.0810 | **0.0816** | -0.74% / +27.14% | 32.570 / 13.105 / **13.750** (`+0.65 MiB`) |

- **HD B08 소폭 차이**: HD(`1280×720`)는 의도적으로 SD 단기 청크 슬라이스 스레드 최적화 대상에서 제외(0-LSB 보존)했으므로, `HD_B08_180f_move_5of6`는 R7 대비 시간 `+0.75%` / RSS `-1.11 MiB`, `HD_B08_180f_restore_6of6`는 시간 `-0.74%` / RSS `+0.65 MiB`(95% CI 동등 범위 내 미세 변동)를 보입니다.
- **R8 1비트 청크 손상 복구 드릴**: `corrupt_chunks_rebuilt = 1`, `chunks_reused = 5`, `chunks_rendered = 1`, 복구 후 출력 **전 프레임 0-LSB 일치** (`ok = true`).

---

## 4. 정식 R2 전체 스위트, 양 OS CI v3, 클린 `git archive`/롤백, 양 OS 30분 이상 소크

| 검증 항목 | 대상 바이너리 SHA-256 | 결과 | 핵심 실측치 |
| --- | --- | --- | --- |
| 포맷·정적·단위 (`rustc 1.92.0` macOS & `rustc 1.100.1` Linux Docker) | `f62e65f` | **PASS** | `cargo fmt --all -- --check` 0 diff, `clippy --all-targets -D warnings`(unwind) & `clippy --release -D warnings`(abort) 경고 0, 단위 테스트 macOS **21/21** / Linux **20/20** PASS (`SpatialPool` 패닉 안전성 3건 포함) |
| 깨끗한 `git archive` 독립 빌드 + 통합 테스트 | `f62e65f` | **PASS** | `runs/`·`.venv/bin/frehm`·환경변수 없이 `rust/target/release/frehm` 자동 탐지 및 **23/23 PASS** (R7 교차 비교만 명시 경고와 함께 생략, 자체 품질·lossless/preview·손상복구 전부 수행) |
| 명시적 R7 대조 통합 테스트 (`FREHM_R7_REF_BIN`) | `f921e5fb` / `77e9deb6` | **PASS** | macOS·Linux 양쪽 **23/23 PASS** (자기비교 및 잘못된 명시 경로 실패 차단 확인) |
| macOS CI v3 (`run_rust_ci_gate.py`) | `f921e5fb` | **PASS** | 위반 0, `B09(metal_gpu) 0.4098s / 684.61 MiB`, `B07 0.0940s (9/10)`, `--inject-regression` 위반 2건 차단 |
| Linux 2-vCPU CI v3 (`python:3.12-slim`) | `77e9deb6` | **PASS** | 위반 0, `B09(rust_cpu) 0.8833s / 349.40 MiB`, `B07 0.1461s (9/10)`, `--inject-regression` 위반 2건 차단 |
| 양 OS 무Python 클린 설치 13/13 CLI | `f921e5fb` / `77e9deb6` | **PASS** | 금지 링크(`python/numpy/veb/libavfilter`) 0건, Linux `postgres:16` `PYTHON_ABSENT_CONFIRMED=1`, 13/13 CLI + `FREHM_E_GPU_UNAVAILABLE` 확인 |
| 격리 전환·롤백 드릴 | `f921e5fb` | **PASS** | 임시 경로 `R7→R8-r2→R7→R6→Python` 원자 교체/복구 전 단계 해시 일치, `.venv/bin/frehm == 850c3d31...` 불변 |
| 정식 R2 전체 스위트 (vs 고정 Python `65df470`) | `f921e5fb` | **PASS** | `r2_nonsoak_summary ok=true` (`869.3s`): VEB 13/13 `all_passed=true`, 정량 품질 `ok=true`, 30분(54,000f) 비반복 시크+SIGKILL 복구 `ok=true`, 실제 Chrome 250f `ok=true` (`1530.53 fps`, 드롭/언더런 0) |
| AI 12턴 비교 (vs 고정 Python `65df470`) | `f921e5fb` | **PASS** | `ok=true`, **`video_0lsb_exact_match=true`**, **`audio_pcm_max_abs_diff=0.0`**, **`full_semantic_state_match=true`**, `9.8004s → 5.3784s` (`1.822×`), RSS `392.41 → 272.12 MiB` |
| **macOS 30분 이상 연속 소크** | `f921e5fb` | **PASS** | **`1805.24s`**, **`6,056회`**, 실패·RSS 누락·고아 각 `0`, 결정성 `true`(202회 전수 일치), `wall_med 0.2257s`, `rss_med 263.69 MiB`, 기울기 `1.7e-05` |
| **Linux Docker 무Python 30분 이상 소크** | `77e9deb6` | **PASS** | **`1825.05s`**, **`2,800회`**, 실패·RSS 누락·고아 각 `0`, 결정성 `true`(94회 전수 일치), `wall_med 0.659s`, `rss_med 153.44 MiB`, 기울기 `0.000164` |

---

## 5. 미달 항목·잔존 제약 및 위험

1. **`B01_HD_uncached_vs_R7` (`-0.96%` vs `3.0%` 목표 미달)**: R6 대비 `-10.20%` 원래 목표, FFmpeg 추월(`1.0142x`), R7 대비 통계적 단축(`95% CI [1.0061, 1.0189]`), 최대 RSS `-21.33 MiB` 절감은 달성했으나, R7 대비 3.0% 단축은 현재 단발 CLI·동적 libav·동일 `libx264` 90f 0-LSB 조건에서 미달했습니다.
2. **`B09_4K_CPU` 무캐시 60f vs FFmpeg**: R7 대비 `-32.73%`(`0.8834s → 0.5943s`)로 격차를 `78.9% → 20.3%`로 크게 축소했으나 60f CPU 단독에서는 FFmpeg(`0.4939s`)가 우위입니다(VEB 30f에서는 R8 `0.2404s`가 FFmpeg `0.2679s` 추월).
3. **`VEB_B08_move_5of6` 30쌍 `R6/R8` 레거시 폴링 CI**: 30쌍 중앙값(`45.470 <= 45.565 MiB`), p95(`45.88 <= 60.80 MiB`), 최대(`45.94 <= 103.86 MiB`), 1ms 시계열(`45.565 <= 106.280 MiB`), 커널 `max_rss`(`45.891 <= 74.774 MiB`) 모두 R8이 우위이나, R6의 레거시 폴링 분산(`IQR 9.81 MiB`, 최소 `35.19 MiB` — 자식 피크 미포착 표본) 때문에 레거시 폴링 쌍별 비율 CI만 `[0.9328, 1.0775]`로 `1.0`을 걸칩니다.
4. **기본 설치 미교체**: 본 납품은 검토용 독립 후보이며, 실제 `.venv/bin/frehm` 교체는 감독자 검토 및 별도 전환 지시 이후에만 수행합니다.

---

## 6. 통합 재현 명령 및 증거 파일 인덱스

```bash
# 1) 깨끗한 git archive 독립 빌드 + 포맷/클리피/단위/통합 테스트 재현
REPO_DIR="$PWD"
TD=$(mktemp -d /tmp/frehm_r8_archive_XXXXXX)
git archive --format=tar HEAD | tar -x -C "$TD"
(cd "$TD" && \
  cargo fmt --manifest-path rust/Cargo.toml --all -- --check && \
  cargo clippy --manifest-path rust/Cargo.toml --workspace --all-targets -- -D warnings && \
  cargo test --manifest-path rust/Cargo.toml --workspace && \
  cargo build --manifest-path rust/Cargo.toml --release --workspace && \
  env -u FREHM_RUST_BIN -u FREHM_R7_REF_BIN PYTHONPATH="$TD/src" \
    "$REPO_DIR/.venv/bin/python" -m pytest -q tests/integration/test_rust_*.py)

# 2) 프로젝트 루트에서 R8 독립 빌드 (기존 rust/target 및 .venv/bin/frehm 불변)
CARGO_TARGET_DIR=runs/optimization/20261220-r8-review2/cargo-target \
  cargo build --manifest-path rust/Cargo.toml --release --workspace

# 3) 공식 R7 교차 회귀 통합 테스트 (반드시 distinct FREHM_RUST_BIN / FREHM_R7_REF_BIN 지정)
FREHM_RUST_BIN=runs/optimization/20261220-r8-review2/packages/frehm-macos-arm64 \
FREHM_R7_REF_BIN=runs/optimization/20261220-r7-review2/packages/frehm-macos-arm64 \
  .venv/bin/python -m pytest -q tests/integration/test_rust_*.py

# 4) R8 4자(R6/R7/R8/FFmpeg) 교차 벤치마크 (20/20/30쌍)
.venv/bin/python scripts/run_r8_head_to_head.py \
  --r6-bin runs/optimization/20261220-r7-cutover/backup/frehm.r6.bak \
  --r7-bin runs/optimization/20261220-r7-review2/packages/frehm-macos-arm64 \
  --r8-bin runs/optimization/20261220-r8-review2/packages/frehm-macos-arm64 \
  --output-dir runs/optimization/20261220-r8-review2/head_to_head \
  --veb-repeats 20 --perf6-repeats 20 --partial-repeats 10 --b08-repeats 30

# 5) R8 보고서·JSON·CSV·SHA256SUMS·설치 불변성 자동 교차 검증
.venv/bin/python scripts/verify_r8_report_consistency.py
```

- Review2 최종 패키지: `runs/optimization/20261220-r8-review2/packages/` (`frehm-macos-arm64`, `frehm-linux-aarch64`, `.tar.gz`, `macos_sha256.txt`, `linux_sha256.txt`)
- Review2 4자 교차 원자료: `runs/optimization/20261220-r8-review2/head_to_head/` (`r8_head_to_head_summary.json`, `veb_h2h_20rep.{json,csv}`, `perf6_h2h_20rep.{json,csv}`, `partial_h2h_b08_30rep.{json,csv}`)
- Review2 정식 R2 전체 스위트: `runs/optimization/20261220-r8-review2/full_r2_suite/r2_nonsoak_summary.json`
- Review2 양 OS CI v3: `runs/optimization/20261220-r8-review2/ci_gate/rust_ci_gate_{macos,linux}_r8{,_injected}.json`
- Review2 정적/클린 아카이브/`rustc 1.100.1` 로그: `runs/optimization/20261220-r8-review2/cli_and_static/`
- Review2 양 OS 무Python 클린 설치 & 격리 롤백: `runs/optimization/20261220-r8-review2/clean_install/`
- Review2 양 OS 30분 이상 소크: `runs/optimization/20261220-r8-review2/soak_30m_rust_{macos,linux}/soak_30m_summary.json`
- Review2 체크섬 봉인: `runs/optimization/20261220-r8-review2/SHA256SUMS` (`427` 파일)
- 보존된 R8 1차 원자료 & `B01` 대안 실험: `runs/optimization/20261220-r8-candidate/` (`SHA256SUMS` `430` 파일 불변)
- 공개 진행 로그: `runs/optimization/20261220-r8-order/progress.log`
