# Frehm 제품 엔진 Rust 전환 최종 검증 보고서

> [!NOTE]
> **역사적 기준판(R6) 기록 안내**: 본 보고서와 `scripts/verify_report_consistency.py`는 최초 Python→Rust 전환 완료 기준판 **R6(`20261220-rust-final-r6`, macOS `3d64d61b...`, Linux `b2df3334...`)** 의 최종 검증·전환 증거를 불변 보존한 역사적 기준 문서입니다. 이후 사용자 승인(GO)에 따라 현재 프로젝트 기본 실행판 `.venv/bin/frehm`은 후속 최적화판 **R7 Review2(`850c3d31...`, `20261220-r7-cutover`)** 로 전환되었습니다. 현행 기본 실행판의 최신 실측·미달 항목·전환 검증(`scripts/verify_r7_report_consistency.py`) 및 R6/Python 복구 절차는 [docs/frehm_r7_optimization_report.md](frehm_r7_optimization_report.md)를 참조하세요.

## 현재 최종 후보 요약 (`20261220-rust-final-r6`)

- **최종 판정**: **기본 전환 완료 (`RUST_CUTOVER_DONE`, 감독자 GO 승인 후 `.venv/bin/frehm` 원자적 전환 및 사후 검증 완료)**
- **최종 검증 실행 ID (`run-id`)**: `20261220-rust-final-r6` (`runs/rust-migration/20261220-rust-final-r6/`, `SHA256SUMS` 32/32 OK)
- **별도 전환 기록 (`cutover-id`)**: `20261220-rust-cutover` (`runs/rust-migration/20261220-rust-cutover/cutover_record.json`, `SHA256SUMS` 3/3 OK; 기존 R1~R6 `SHA256SUMS` 불변)
- **작성일 / 브랜치**: `2026-12-20` / `fix/veb-28f8587` (전환 시점 커밋 `96a3fd2`, Rust 소스·바이너리는 `da54fb9`·`5a9fe46`과 동일)
- **기본 계획서**: `.omx/plans/frehm-rust-migration.md` (원문 불변, 미커밋 보존)
- **최종 후보 macOS arm64 바이너리 / 타르볼**:
  - `rust/target/release/frehm` · `runs/rust-migration/20261220-rust-final-r6/packages/frehm-macos-arm64` (`2,043,304 bytes`, SHA-256 `3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f`)
  - `runs/rust-migration/20261220-rust-final-r6/packages/frehm-0.1.0-macos-arm64.tar.gz` (`912,328 bytes`, SHA-256 `d32a4afb9652652f4f0a02a7326e4f8fd8536cdf59cfac0841b5f743addd60d4`)
- **최종 후보 Linux aarch64 바이너리 / 타르볼**:
  - `runs/rust-migration/20261220-rust-final-r6/packages/frehm-linux-aarch64` (동일 해시 원본 `runs/rust-migration/20261220-rust-ci-r4/packages/frehm-linux-aarch64`, `9,693,848 bytes`, SHA-256 `b2df33340ce9c1f4962fa1086ad1acbfa78367ca3e34110ff591114f44eb80cd`)
  - `runs/rust-migration/20261220-rust-final-r6/packages/frehm-0.1.0-linux-aarch64.tar.gz` (`2,687,111 bytes`, SHA-256 `832f1085efe2b9f6f0a7a4206670a7939d4dd5e8939fbef55428a8b04b866a65`)
- **고정 비교 기준군 (`python-ref`)**: `65df470ad584056e6fa2f9e6cfa19c648397cd75` (`/tmp/frehm_ref_65df470`)
- **현재 `.venv/bin/frehm` 상태**: **검증된 R6 Rust 단독 바이너리로 기본 전환 완료** (SHA-256 `3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f`, `rust_cpu` + Metal `Apple M1 Max`; 시스템 전역·사용자 경로 미변경; 원본 Python 백업 `cbdeba7a1f72699c3bf8c9b7d2e5f2ab3d6eb4278c74e61a518220e756f2c5e2` 및 Python 검증기 `.venv/bin/python -m frehm.cli` 분리 보존)
- **원격 GitHub Actions 통과 이력**:
  - `96a3fd2` (실행 `50534105629`): Rust CI (`frehm-rust-ci-gate`) 및 Python CI (`frehm-ci-gate`) **양쪽 모두 0위반 통과** (`B09` Rust `2.2594s` / `477.28 MiB`, Python `1.9972s` / `564.88 MiB` — **서로 다른 원격 러너에서 실행되었으므로 직접 비교 금지**). 감독자 R6 독립 검사(`32/32`, 이전 `55/55`, 소크 6,094회 전수) 통과 및 기본 전환 GO 확정.
  - `5a9fe46` (실행 `50524571316`): 양 CI 모두 0위반 통과 (`B09` Rust `2.2544s` / `488.97 MiB`, Python `1.4737s` / `581.69 MiB` — 서로 다른 러너).
- **최종 후보 핵심 합격 지표 요약 (`20261220-rust-final-r6`)**:
  - **기능·계약**: VEB 13/13 (3자 전수 PASS), CLI 13개 명령 `65df470` 패리티 및 통합 테스트 18/18 PASS, `cargo fmt`/`clippy -D warnings`/`cargo test` (15/15 PASS), 외부 Rust 크레이트 0건.
  - **정량 품질**: CI v3 (`48.648 dB / 0.99992`, `60.261 dB`, `86.27 dB`) 및 `benchmark_quality_and_oss_fair` 전 항목 고정 `65df470` Python과 소수점 완전 일치, Metal GPU vs CPU 0-LSB.
  - **고정 `65df470` Python 대비 성능**: VEB 단발 20회 **9/9 전승**, 별도 무캐시 6종(7행) 20회 **7/7 전승**(`B09_4K_CPU` `1.1399x WIN`), 부분 편집 10회 **6/6 전승**(`B08_HD_180f` 복원 `1.9919x WIN`) — **Python 대비 유의 회귀 0건**.
  - **FFmpeg 대비 성능**: VEB 단발 20회 **4승(`B01`, `B02_CFR`, `B04`, `B05`) / 1보류(`B02_VFR`) / 3패(`B03_AV`, `B06`, `B09_CPU`) / 1비교불가(`B09_GPU`)**; 무캐시 6종 `B05` **1.2588x 승**, `B01`/`B03_AV`/`B09_4K_CPU` 열세; 부분 편집 VEB `B07` **1.1151x 승**, `B08` 열세.
  - **장시간·실시간·AI**: 비반복 30분 시크 콜드 최대 `57.331ms` (7/7 픽셀 MAE `0.0`, 오디오 상관 `0.9999`, SIGKILL 0-LSB 복구), 실제 Chrome 250f 드롭 `0` / 언더런 `0` / A/V p95 `12.667ms`, AI 12턴 **1.504x 빠름**(0-LSB 영상 + PCM `max_diff 0.0` / `99.0 dB`), macOS(`4,140`회) · Linux 무Python(`1,954`회) 30분+ 연속 소크 모두 **실패 0 / RSS누락 0 / 고아 0 / 단일 결정성 해시**.
  - **패키지·클린 설치·격리 롤백**: macOS 및 무Python Linux Docker `--init` 13/13 CLI 통과(동일 해시 R4 증거 재사용), CI v3 양 OS 0위반 + `--inject-regression` 차단(`rc=1`), 격리 프리픽스 설치/업데이트/제거/원복 드릴 9/9 PASS.

---

## 1. 전환 결정, 기준선 차이 설명 및 Python 런타임 제거 증거

### 1.1 고정 비교군(`65df470`)과 현행 Python R5(`5a9fe46`)의 B09 차이 원인 및 허용 범위

본 보고서의 모든 3자 성능·품질·소크 비교는 계획서 기준 커밋인 **고정 `65df470ad584056e6fa2f9e6cfa19c648397cd75` (`/tmp/frehm_ref_65df470`)** 를 불변 기준군(`python-ref`)으로 사용합니다.

한편 원격 Python CI(`frehm-ci-gate`) B09 시간 초과를 해소하기 위해 R5(`5a9fe46`)에서 검증 환경 Python의 CPU 경로에 `yuv420p` 직접 융합 경로(`frehm_yuv420p_rotate_crop_resize_lanczos3_u8`)를 도입했을 때, 고정 `65df470` 기준선과 현행 Python R5 사이에 30프레임 B09 출력 기준 **평균 PSNR `59.35 dB` (최소 `59.11 dB`), `mean_abs_diff = 0.0293`, 국소 최대차 `max_abs_diff = 18`** 이 관측되었습니다(`runs/rust-migration/20261220-py-b09-r5/equivalence_vs_65df470.json`).
- **근본 원인**: `65df470`은 디코더(`ffmpeg` `libswscale`)가 4:2:0 크로마를 이중선형(bilinear) 업샘플링해 8비트 `rgb24`로 양자화한 뒤 C11 Lanczos-3(`lrintf`)을 수행하는 반면, R5 융합 경로는 `yuv420p` 평면에서 4:2:0 블록 크로마 복제(`sy >> 1`, `sx >> 1`)로 float32 ITU-R BT.709/BT.601 변환을 Lanczos-3에 직접 융합하고 SIMD 반올림을 적용한 뒤 `libx264` CRF 18로 재인코딩합니다.
- **허용 범위 판정**: 양쪽 모두 VEB `validate_b09_output = True`를 통과하며 평균 PSNR `59.35 dB`는 손실/화질 기준선(`45.0 dB`)을 크게 상회합니다(최대차 18은 H.264 매크로블록 고대비 경계의 단일 픽셀 편차이며 전체 평균 오차는 `0.0293 / 255`).
- **비교 기준 원칙**: Rust 전환의 최종 승패·품질·동등성 판정은 현행 R5 Python이 아닌 **고정 기준군 `65df470`** 만을 대상으로 수행하여 기준선 이동을 원천 차단했습니다.

### 1.2 금지 경로 부재 및 보류 범위

- **외부 Rust 크레이트 의존성**: **0건** (`std` + 최소 OS/FFmpeg C-ABI FFI만 사용).
- **금지 경로 부재**: Rust 제품 바이너리에 Python 호출, 기존 C11 엔진(`libfrehm_native`), Objective-C 엔진(`libfrehm_metal`), FFmpeg 편집 필터(`-vf`, `-af`, `-filter_complex`, `libavfilter`)를 일절 사용하지 않습니다.
- **보류 항목**: 별도 구제품 `current-cli` 연동·비교는 사용자 지시에 따라 계속 보류(`E_ADAPTER_UNAVAILABLE`)합니다.

### 1.3 Python 런타임 제거 및 양 OS 클린 설치 증거 (동일 해시 R4 증거 재사용 명시)

최종 후보 바이너리(`3d64d61b...`, `b2df3334...`)는 R4 빌드와 바이트 단위로 동일한 해시이므로, `runs/rust-migration/20261220-rust-ci-r4/linux_ci/{macos,linux}_clean_install_report.json`을 `20261220-rust-final-r6/clean_install/`에 해시 검증 복사(`reused_evidence_manifest.json` 명시)하고 최종 타르볼을 패키징했습니다.

| 플랫폼 | 최종 바이너리 / 타르볼 | SHA-256 | Python 런타임 부재 증명 | 동적 링크 (`otool -L` / `ldd`) | CLI 13종 |
|---|---|---|---|---|---|
| **macOS arm64** | `frehm-macos-arm64` (`2,043,304 B`)<br>`frehm-0.1.0-macos-arm64.tar.gz` (`912,328 B`) | `3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f`<br>`d32a4afb9652652f4f0a02a7326e4f8fd8536cdf59cfac0841b5f743addd60d4` | 격리 `PATH`(`bin/frehm` + `ffmpeg`/`ffprobe` 심볼릭 링크만 포함, Python/venv 제거) | `Metal`, `Foundation`, `libobjc`, `libavformat/codec/swscale/swresample/util`, `libSystem`만 링크 (**금지 의존 0건**) | **13/13 PASS** |
| **Linux aarch64** (Debian 13 `trixie`) | `frehm-linux-aarch64` (`9,693,848 B`)<br>`frehm-0.1.0-linux-aarch64.tar.gz` (`2,687,111 B`) | `b2df33340ce9c1f4962fa1086ad1acbfa78367ca3e34110ff591114f44eb80cd`<br>`832f1085efe2b9f6f0a7a4206670a7939d4dd5e8939fbef55428a8b04b866a65` | `postgres:16` + `ffmpeg` 전용 `--init` 컨테이너에서 `command -v python3 python` 부재(`PYTHON_ABSENT_CONFIRMED=1`) | `libavformat/codec/swscale/swresample/util`, `libgcc_s`, `libm`, `libc`만 링크 (**Python/NumPy/VEB/libavfilter 0건**); 강제 GPU `FREHM_E_GPU_UNAVAILABLE`, 자동 `rust_cpu` | **13/13 PASS** |

---

## 2. 호환성 · C-ABI 경계 분리 · 객관적 품질 (`20261220-rust-final-r6`)

### 2.1 CLI 13개 명령 계약 및 정적/단위/통합 테스트 (`cli_and_static/`)

- **Rust 정적·단위 검증**: `cargo fmt --all -- --check` 통과, `cargo clippy --workspace --all-targets -- -D warnings` 경고 0건, `cargo test --workspace` **15/15 PASS** (ARMv8 SHA2 하드웨어 가속/스칼라 일치, Metal GPU vs CPU 0-LSB, 오디오 Windowed-Sinc SNR ≥ 80dB, 한글 NFC 자막, 캐시 격리 포함).
- **통합·CLI 13개 명령 `65df470` 패리티 (`pytest -v tests/integration/test_rust_*.py`)**: 최종 릴리스 바이너리(`3d64d61b...`) 직접 대상으로 **18/18 PASS** (`--key=value`, `--`, 13개 전 하위 명령 `-h`/`--help` 종료코드 `0`, 미지/잘못된 선택지·숫자·위치 인수 종료코드 `2`, 음수 범위 `FREHM_E_INVALID_RANGE`, 동시 수정 4건 중 1건 성공/3건 충돌, 레거시/현행 양방향 호환, 경로 보호/HTTP 제한 전수 확인).

### 2.2 외부 I/O C-ABI 경계(`libav_shim.c`)와 순수 Rust 코어 책임 분리

| 책임 영역 | 위치 | 세부 역할 |
|---|---|---|
| **FFmpeg C-ABI 전용 글루** | `rust/crates/frehm-core/src/libav_shim.c` (**599줄**, `wc -l` 실측) | `frehm_av_probe_raw`(스트림 메타데이터·패킷 PTS 원시 배열 수집), `frehm_av_video_open/seek/decode_next/convert_current/last_buf/close`(디먹스·디코드·멀티스레드 `sws_scale` 픽셀 변환만 수행), `frehm_av_audio_decode_window`(디먹스·오디오 디코드·`swr_convert` `f64` 변환만 수행). **`libavfilter`·편집·합성·시간축 판단 0줄.** |
| **VFR 판정·시크 상태기계·오디오 슬라이싱** | `rust/crates/frehm-core/src/libav_io.rs` (**순수 Rust**) | 패킷 PTS 정렬·VFR 휴리스틱, CFR/VFR 키프레임 시크·허용오차·오버슈트 복구·순차 폴백 상태기계, 모노→스테레오 유니티 복제 및 정확한 샘플 슬라이싱. |
| **편집·합성·SIMD·Metal GPU·캐시·프리뷰** | `rust/crates/frehm-core/src/*.rs` + `frehm_metal.metal` (**순수 Rust + MSL**) | 유리수 시간축, 트랜잭션 편집/락/Undo·Redo, 8행 평면 롤링-링 SIMD Lanczos-3/박스/회전/크롭, 알파 합성, 한글 자막, Windowed-Sinc·소프트 리미터, ARMv8 SHA2 캐시 검증, 순수 Rust Metal FFI, HTTP+WS 실시간 프리뷰. |

### 2.3 객관적 품질 대조 — 고정 `65df470` Python vs 최종 Rust (`quality/quality_65df470_vs_rust_final.json`)

| 시험 출처 / 신호 | 합격 기준 | Python (`65df470`) 실측 | 최종 Rust (`3d64d61b...`) 실측 | FFmpeg Lanczos 참고 | 판정 |
|---|---:|---:|---:|---:|---|
| **CI v3** 1080p→720p (무손실 FFV1) | PSNR ≥ `45.0 dB` / SSIM ≥ `0.999` | `48.648 dB` / `0.99992` (MAE `0.6926`) | **`48.648 dB` / `0.99992`** (MAE `0.6926`) | `48.689 dB` / `0.99992` | **PASS (완전 일치)** |
| **CI v3** 1080p→270p 4:1 박스 | PSNR ≥ `50.0 dB` | `60.261 dB` / `0.99998` (MAE `0.0612`) | **`60.261 dB` / `0.99998`** (MAE `0.0612`) | — | **PASS (완전 일치)** |
| **CI v3** 44.1kHz→48kHz 오디오 (1초) | SNR ≥ `80.0 dB` | `86.27 dB` | **`86.27 dB`** | — | **PASS (완전 일치)** |
| **`benchmark_quality_and_oss_fair`** 4K→540p FFV1 | 참고 대조 | `60.257 dB` / `0.99998` (MAE `0.0613`) | **`60.257 dB` / `0.99998`** (MAE `0.0613`) | `36.739 dB` / `0.99877` | **PASS (완전 일치)** |
| **`benchmark_quality_and_oss_fair`** 4K→540p H.264 CRF18 | 참고 대조 | `21.053 dB` / `0.99513` (MAE `17.1278`) | **`21.053 dB` / `0.99513`** (MAE `17.1278`) | — | **PASS (완전 일치)** |
| **`benchmark_quality_and_oss_fair`** 1080p→720p H.264 CRF18 | 참고 대조 | `16.457 dB` / `0.99722` (MAE `28.0100`) | **`16.457 dB` / `0.99722`** (MAE `28.0100`) | — | **PASS (완전 일치)** |
| **`benchmark_quality_and_oss_fair`** 44.1→48kHz 오디오 (3초) | SNR ≥ `80.0 dB`, 군지연 `0` | `86.27 dB` (지연 `0` samples) | **`86.27 dB`** (지연 `0` samples) | `84.04 dB` (지연 `0`) | **PASS (완전 일치)** |
| Metal GPU vs Rust CPU 합성 | 0-LSB | 0-LSB | **0-LSB (`metal::tests`)** | N/A | **PASS** |

### 2.4 VEB 13종 3자 전수 검증 (`veb_13way/veb_3way_report.json`)

최종 macOS 바이너리(`3d64d61b...`)로 VEB 13종(`B01`, `B02_CFR`, `B02_VFR`, `B03_AV`, `B04`, `B05`, `B06`, `B07`, `B08`, `B09`, `B10`, `B11`, `B12`)을 고정 `python-ref (65df470)` 및 `ffmpeg`와 3자 실행하여 **3개 엔진 모두 13/13 ALL PASS**를 확인했습니다.

---

## 3. 최종 후보 공정 성능 비교 (`20261220-rust-final-r6`, 20회/10회 반복 · 95% 부트스트랩 CI)

계획서 §3~4 규칙에 따라 **VEB 단발 20회**, **별도 무캐시 `benchmark_perf_uncached` 6종 20회**, **부분 편집 `B07`/`B08` (VEB 및 HD 1280×720) 10회**를 서로 섞지 않고 별도 표·원시 CSV·원시 JSON으로 분리 기록합니다. 쌍별 시간비(`비교군 시간 ÷ Rust 시간`, 10,000회 부트스트랩, 시드 `20261219`)의 95% CI 하한 > `1.0`이면 **WIN**, `1.0` 포함 시 **INCONCLUSIVE**, 상한 < `1.0`이면 **LOSS**로 판정합니다.

### 3.1 VEB 단발 9종 20회 3자 비교 (`bench_veb_20rep/bench_veb_singleshot_20rep.{json,csv}`)

> `B04` FFmpeg 시간에는 한글 자막 100장 PNG 생성 전처리(`0.3523s`)와 인코딩 실행(`0.3870s`)을 분리 계측해 총시간(`0.7404s`)에 포함했습니다. 전 과제 실패율 `0%`, `chunks_reused = 0` 명시 확인.

| VEB 과제 | Python `65df470` 중앙 / p95 / 최대RSS | 최종 Rust `3d64d61b` 중앙 / p95 / 최대RSS | FFmpeg 중앙 / p95 / 최대RSS | Py÷Rs [95% CI] | FF÷Rs [95% CI] |
|---|---:|---:|---:|---|---|
| **`B01`** (300f) | `0.5759s` / `0.6271s` / `218.84 MiB` | **`0.4249s`** / `0.4656s` / `157.39 MiB` | `0.5140s` / `0.5240s` / `87.66 MiB` | **`1.3536x`** `[1.3325, 1.3705]` **WIN** | **`1.2133x`** `[1.1890, 1.2366]` **WIN** |
| **`B02_CFR`** | `0.2200s` / `0.2306s` / `72.59 MiB` | **`0.0826s`** / `0.0841s` / `34.67 MiB` | `0.0878s` / `0.0930s` / `20.80 MiB` | **`2.6610x`** `[2.6484, 2.6794]` **WIN** | **`1.0650x`** `[1.0470, 1.0841]` **WIN** |
| **`B02_VFR`** | `0.2957s` / `0.3023s` / `72.38 MiB` | **`0.0685s`** / `0.0792s` / `31.52 MiB` | `0.0686s` / `0.0704s` / `1.44 MiB` | **`4.2943x`** `[4.1073, 4.3752]` **WIN** | `1.0023x` `[0.9801, 1.0221]` **INCONCLUSIVE** |
| **`B03_AV`** | `0.6406s` / `0.6638s` / `103.41 MiB` | **`0.1172s`** / `0.1207s` / `49.81 MiB` | `0.0915s` / `0.0960s` / `61.64 MiB` | **`5.4668x`** `[5.4284, 5.5894]` **WIN** | `0.7860x` `[0.7766, 0.7973]` **LOSS** |
| **`B04`** (한글 100) | `0.5445s` / `0.5923s` / `207.80 MiB` | **`0.3236s`** / `0.3491s` / `148.55 MiB` | `0.7404s` (전처리 `0.3523s` + 실행 `0.3870s`) / `0.7718s` / `108.50 MiB` | **`1.6784x`** `[1.6163, 1.7231]` **WIN** | **`2.2797x`** `[2.2333, 2.3309]` **WIN** |
| **`B05`** (10레이어) | `0.2543s` / `0.2614s` / `195.34 MiB` | **`0.1135s`** / `0.1174s` / `141.34 MiB` | `0.1159s` / `0.1187s` / `104.09 MiB` | **`2.2235x`** `[2.1816, 2.3109]` **WIN** | **`1.0133x`** `[1.0060, 1.0350]` **WIN** |
| **`B06`** (오디오 믹스) | `0.1937s` / `0.1986s` / `68.41 MiB` | **`0.1066s`** / `0.1120s` / `32.25 MiB` | `0.0937s` / `0.0954s` / `16.16 MiB` | **`1.8186x`** `[1.7773, 1.9695]` **WIN** | `0.8767x` `[0.8604, 0.9421]` **LOSS** |
| **`B09_CPU`** (4K) | `0.7489s` / `0.7727s` / `816.44 MiB` | **`0.5222s`** / `0.5588s` / `665.50 MiB` | `0.2835s` / `0.2919s` / `467.06 MiB` | **`1.4311x`** `[1.4084, 1.4409]` **WIN** | `0.5431x` `[0.5325, 0.5509]` **LOSS** |
| **`B09_GPU`** (Metal) | `0.6194s` / `0.6313s` / `811.14 MiB` | **`0.4320s`** / `0.4451s` / `690.78 MiB` | `N/A` (동등 커스텀 Metal 셰이더 없음) | **`1.4360x`** `[1.4120, 1.4671]` **WIN** | `N/A_METAL_CUSTOM_SHADER` |

- **판정 요약**: 고정 `65df470` Python 대비 **9/9 전승**(전 항목 RSS도 15~56% 절감). FFmpeg 대비 **4승(`B01`, `B02_CFR`, `B04`, `B05`) / 1보류(`B02_VFR`) / 3패(`B03_AV`, `B06`, `B09_CPU`) / 1비교불가(`B09_GPU`)**.

### 3.2 별도 무캐시 `benchmark_perf_uncached` 6종 20회 3자 비교 (`bench_perf_uncached_6sc/bench_perf_uncached_6sc_20rep.{json,csv}`)

| 무캐시 시나리오 | Python `65df470` 중앙 / 최대RSS | 최종 Rust `3d64d61b` 중앙 / 최대RSS | FFmpeg 중앙 / 최대RSS | Py÷Rs [95% CI] | FF÷Rs [95% CI] | 출력 동등성 (Rust vs Py / FF) |
|---|---:|---:|---:|---|---|---|
| **`B01`** (90f HD) | `0.4754s` / `411.75 MiB` | **`0.3101s`** / `327.67 MiB` | `0.2821s` / `266.77 MiB` | **`1.5545x`** `[1.5316, 1.5618]` **WIN** | `0.9067x` `[0.9003, 0.9184]` **LOSS** | 90/90f, SSIM `0.99914` / `0.99873` |
| **`B03_AV`** (FFV1+PCM 300f) | `0.6737s` / `113.39 MiB` | **`0.1701s`** / `62.09 MiB` | `0.0886s` / `27.73 MiB` | **`3.9748x`** `[3.9407, 3.9885]` **WIN** | `0.5224x` `[0.5194, 0.5269]` **LOSS** | 300/300f, **MAE `0.0`**, PCM **max diff `0.0`** (`480,000` samples) |
| **`B04`** (한글 HD 150f) | `0.4751s` / `416.45 MiB` | **`0.2653s`** / `331.36 MiB` | `N/A` (동등 자막 합성 미구현) | **`1.7774x`** `[1.7717, 1.7978]` **WIN** | `N/A_NO_EQUIVALENT` | 150/150f, SSIM `0.99876` |
| **`B05`** (10레이어 HD 90f) | `0.4829s` / `412.11 MiB` | **`0.3368s`** / `323.55 MiB` | `0.4224s` / `387.11 MiB` | **`1.4277x`** `[1.4243, 1.4404]` **WIN** | **`1.2588x`** `[1.2461, 1.2623]` **WIN** | 90/90f, **MAE `0.0`** (vs Py) / SSIM `0.99321` (vs FF) |
| **`B09_4K_CPU`** (60f) | `1.4238s` / `1172.12 MiB` | **`1.2483s`** / **`887.23 MiB`** | `0.5080s` / `832.20 MiB` | **`1.1399x`** `[1.1300, 1.1476]` **WIN** | `0.4071x` `[0.4026, 0.4144]` **LOSS** | 60/60f, **MAE `0.0`** (vs Py) / SSIM `0.99615` (vs FF) |
| **`B09_4K_GPU`** (60f Metal) | `1.0159s` / `1161.31 MiB` | **`0.8332s`** / **`920.47 MiB`** | `N/A` | **`1.2268x`** `[1.2090, 1.2324]` **WIN** | `N/A_NO_EQUIVALENT` | 60/60f, **MAE `0.0`** (vs Py) |
| **`Korean_HD_250f`** | `0.9663s` / `541.95 MiB` | **`0.5888s`** / `366.31 MiB` | `N/A` | **`1.6410x`** `[1.6124, 1.6568]` **WIN** | `N/A_NO_EQUIVALENT` | 250/250f, **MAE `0.0`**, PCM **max diff `0.0`** (`400,384` samples) |

- **판정 요약**: R2에서 유일한 Python 열세였던 `B09_4K_CPU`가 R3~R4 8행 평면 롤링-링 SIMD Lanczos H+V 융합 및 멀티스레드 `sws_scale` 최적화 덕분에 **`1.1399x WIN`** (`1.2483s` vs `1.4238s`, RSS `-24.3%`)으로 역전되어 **Python 대비 7/7 전승**을 달성했습니다.

### 3.3 부분 편집 공정 비교 10회 — VEB `B07`/`B08` 및 HD 1280×720 (`bench_partial_fair/bench_partial_fair_10rep.json`)

매 반복마다 원본 캐시 스냅샷을 복원한 뒤 변경 구간만 재계산하고, 변경 영역·보존 영역·복원 영역의 픽셀 일치를 검증했습니다.

| 시험군 / 과제 | Python `65df470` 콜드 / 부분 중앙 / 최대RSS | 최종 Rust `3d64d61b` 콜드 / 부분 중앙 / 최대RSS | FFmpeg 부분 중앙 | Py÷Rs [95% CI] | FF÷Rs [95% CI] |
|---|---:|---:|---:|---|---|
| **VEB `B07`** (9/10 재사용) | `0.9683s` / `0.2907s` / `192.70 MiB` | `0.8139s` / **`0.1521s`** / `108.86 MiB` | `0.1689s` (외부 분할기) | **`1.9103x`** `[1.8330, 1.9671]` **WIN** | **`1.1151x`** `[1.0696, 1.1503]` **WIN** |
| **VEB `B08` 이동** (5/6 재사용) | `0.5278s` / `0.2605s` / `159.62 MiB` | `0.4116s` / **`0.1206s`** / `40.88 MiB` | `0.1109s` | **`2.1817x`** `[2.1109, 2.1979]` **WIN** | `0.9201x` `[0.8917, 0.9377]` **LOSS** |
| **VEB `B08` 복원** (6/6 재사용) | — / `0.1900s` | — / **`0.0644s`** | `0.0360s` | **`2.9450x`** `[2.9109, 2.9674]` **WIN** | `0.5583x` `[0.5495, 0.5642]` **LOSS** |
| **HD `B07_HD_300f`** (1280×720, 9/10) | `2.0787s` / `0.4942s` / `406.89 MiB` | `1.9601s` / **`0.3143s`** / `304.52 MiB` | `N/A` | **`1.5694x`** `[1.5253, 1.5799]` **WIN** | `N/A` |
| **HD `B08_HD_180f` 이동** (5/6) | `1.4070s` / `0.4703s` / `406.06 MiB` | `1.2064s` / **`0.2902s`** / `305.52 MiB` | `N/A` | **`1.6219x`** `[1.6037, 1.6550]` **WIN** | `N/A` |
| **HD `B08_HD_180f` 복원** (6/6) | — / `0.2200s` | — / **`0.1108s`** | `N/A` | **`1.9919x`** `[1.9744, 2.0258]` **WIN** | `N/A` |

- **판정 요약**: R2에서 Python 대비 열세였던 `B08_HD_180f` 복원이 ARMv8 SHA2 하드웨어 가속(`sha256.rs`) 덕분에 **`1.9919x WIN`** (`0.1108s` vs `0.2200s`)으로 역전되어 **부분 편집 6/6 전승**을 달성했습니다.

### 3.4 불리 결과(FFmpeg 대비 열세·보류 항목) 투명 분석

Python 대비 유의 회귀는 전 표에서 **0건**이나, FFmpeg 대비 아래 항목들은 계획서 §3 성능 추월 목표에 미달하므로 원인과 함께 열린 항목으로 투명 기록합니다:
1. **`B09_CPU` / `B09_4K_CPU`** (FF÷Rs `0.5431x` / `0.4071x` LOSS): FFmpeg는 4K 입력을 `yuv420p` 평면에서 직접 `libswscale` AVX2/NEON 어셈블리로 리사이즈하고 인코더로 바로 넘기는 반면, Frehm Rust CPU는 범용 알파 합성·자막·다중 레이어 파이프라인을 위해 `rgb24` 변환 후 Lanczos-3 8행 평면 융합과 재인코딩 파이프를 거칩니다. (macOS 기본 Metal 경로 `B09_GPU`는 `0.4320s` / `0.8332s`로 단축.)
2. **`B03_AV`** (VEB `0.7860x` / 무캐시 FFV1 `0.5224x` LOSS): FFmpeg `concat` 디먹서는 압축 스트림 또는 내부 `yuv420p` 파이프라인을 단일 프로세스에서 바로 연결하는 반면, Frehm은 JSON 프로젝트 검증·타임라인 구간 해석·프레임/PCM 정규화 파이프라인을 수행합니다.
3. **`B06`** (오디오 믹싱 `0.8767x` LOSS) 및 **무캐시 `B01`** (`0.9067x` LOSS): 짧은 클립에서 프로젝트 로드·검증·정밀 Windowed-Sinc `f64` 믹싱 및 인코더 파이프 초기화 고정 오버헤드(`~13~28ms`) 비중이 큽니다.
4. **VEB `B08` 이동/복원** (FF÷Rs `0.9201x` / `0.5583x` LOSS): FFmpeg 비교군은 외부 Python 분할기가 미리 지정한 세그먼트를 무검증 `concat copy`하는 반면, Frehm Rust는 매 실행마다 프로젝트 JSON 검증·모든 청크 키 해시·SHA-256 무결성 검증(1비트 손상 자동 탐지/격리)을 수행합니다.
5. **VEB `B02_VFR`** (`1.0023x [0.9801, 1.0221]` INCONCLUSIVE): 중앙값 `0.0685s` vs `0.0686s`로 실질 동등하며 신뢰구간이 `1.0`을 포함해 판정 보류합니다.

### 3.5 계획서 §3~4 실험표 항목별 최종 증거 색인 (`runs/rust-migration/20261220-rust-final-r6/`)

| 계획서 §3~4 항목 | 원시 증거 파일 경로 (R6 기준 상대경로) | 최종 후보 결과 요약 |
|---|---|---|
| **정적·단위·CLI 13종 패리티** | `cli_and_static/{cargo_checks,pytest_rust_integration}.log` | `fmt`/`clippy -D warnings` 0건, `cargo test` 15/15, `pytest` 18/18 PASS |
| **VEB 13종 3자 정합성** | `veb_13way/veb_3way_report.json` | Python `65df470`, Rust `3d64d61b`, FFmpeg **13/13 ALL PASS** |
| **객관적 화질·음질 (CI v3 + OSS Fair)** | `quality/quality_65df470_vs_rust_final.json` | Python `65df470`과 **전 지표 소수점 완전 일치** |
| **VEB 단발 9종 20회** | `bench_veb_20rep/bench_veb_singleshot_20rep.{json,csv}` | Python **9/9 WIN**; FFmpeg **4 WIN / 1 INCONCLUSIVE / 3 LOSS / 1 N/A** |
| **무캐시 6종 (`benchmark_perf_uncached`)** | `bench_perf_uncached_6sc/bench_perf_uncached_6sc_20rep.{json,csv}` | Python **7/7 WIN**; FFmpeg `B05` **1.2588x WIN**, 3 LOSS, 3 N/A |
| **부분 편집 (`B07`/`B08` VEB & HD)** | `bench_partial_fair/bench_partial_fair_10rep.json` | Python **6/6 WIN**; FFmpeg `B07` **1.1151x WIN**, `B08` LOSS |
| **실시간 HD A/V (실제 Chrome 250f)** | `chrome_and_ai12/chrome_live_av/rust_chrome_250f_av_report.json` | `250/250f` 페인트, 드롭 `0`, 언더런 `0`, A/V p95 `12.667ms`, 라이브 편집 `20.4ms` |
| **AI 12턴 효율 & 전체 PCM 대조** | `chrome_and_ai12/ai_12turn/ai_12turn_compare.json` | Rust **1.504x 빠름**, RSS **-31.0%**, 0-LSB 영상, **PCM max diff 0.0 / 99.0 dB** |
| **비반복 30분 시크 & SIGKILL 복구** | `bench_30m_nonrepeating_seek/bench_30m_nonrepeating_seek_recovery.json` | 콜드 최대 `57.331ms` (≤800ms), **7/7 픽셀 MAE `0.0` + 오디오 상관 `0.9999`** |
| **4셀 30분+ 연속 소크 매트릭스** | `soak_30m_rust_{macos,linux}/soak_30m_summary.json` + 불변 `65df470` Python 양 OS 재사용 | 4셀 전부 ≥1805초, **실패 0 / RSS누락 0 / 고아 0 / 결정성 단일 해시** |
| **양 OS 무Python 클린 설치 + CI v3** | `clean_install/*.json`, `ci_gate/*.json`, `reused_evidence_manifest.json` | 동일 해시 R4 양 OS 클린 설치·CI v3 0위반 + R6 `--inject-regression` 차단(`rc=1`) |
| **격리 설치/업데이트/제거/원복 드릴 & 실전환** | `cutover_isolated_drill.json`, `../20261220-rust-cutover/cutover_record.json` | 격리 드릴 **9/9 PASS** 후 감독자 GO로 `.venv/bin/frehm`을 `3d64d61b...`로 원자적 전환 완료(13 CLI·양방향 왕복·`--cutover-state post` 0불일치) |

---

## 4. 실시간 Chrome A/V · AI 12턴 · 비반복 30분 시크 · 4셀 30분+ 소크 (`20261220-rust-final-r6`)

### 4.1 실제 Google Chrome 250프레임 HD A/V (`chrome_and_ai12/chrome_live_av/rust_chrome_250f_av_report.json`)
- **CLI unpaced**: **`1345.36 fps`** (실시간 가용 `1349.39 fps`, `0.2456s`, 피크 RSS `82.28 MiB`, 드롭 `0`, 언더런 `0`).
- **실제 Chrome CDP**: `ended_reached = true`, 고유 프레임 **`250/250`** 전부 페인트, 드롭 **`0` (`0.0%`)**, 늦은 프레임 **`0`**, Web Audio 언더런 **`0`** (`19` 청크, 최대 RMS `0.20415`), A/V 시차 중앙 **`8.667ms`** / p95 **`12.667ms`** (≤30ms) / 최대 `12.667ms`, 시크 지연 `[20.4, 30.1, 6.3]ms`, 라이브 자막 편집 지연 **`20.4ms`** (`rev 0→1`, `gen 1→2`, 캔버스 체크섬 변경, 스크린샷 3장 보관).

### 4.2 AI 12턴 효율 및 전체 PCM 대조 (`chrome_and_ai12/ai_12turn/ai_12turn_compare.json`)
- **토크나이저**: `tiktoken 0.14.0` (`o200k_base`, 외부 유료 API 호출 `0`건).
- **CI 선택 조회 요약 토큰**: Python **`67`** vs Rust **`67`** (기준 ≤150).
- **12턴 총 소요 시간 / 자원**: Python `9.8542s` (CPU `15.1867s`, RSS `394.94 MiB`) → Rust **`6.5502s`** (**`1.504x` 빠름**, CPU `8.8497s` `-41.7%`, RSS `272.70 MiB` `-31.0%`).
- **누적 토큰(전체 이력 포함)**: Python `21,188` (`20,893` in / `295` out) vs Rust `21,189` (`20,894` in / `295` out).
- **동등성 검증**: 최종 트랙·전체 의미 상태 **완전 일치**, 디코딩 영상 SHA-256 **0-LSB 완전 일치**(`2144e2c086f47b0d837fb8a89f878a089794aa000f90d298791f73e53fad0612`, 최종 MP4 바이트 크기까지 `3,726,850 B` 동일), 전체 PCM 샘플(`480,256` samples) 비교 **`audio_pcm_max_abs_diff = 0.0`**, **`audio_pcm_mae = 0.0`**, **`audio_pcm_snr_db = 99.0 dB`**.
- **검증기 격리 결함 수정 기록**: R6 초기 실행 중 `scripts/verify_rust_stage4_chrome_and_ai.py`의 `_run_cli_measured()`가 `python-ref` 호출 시 부모 `PYTHONPATH=src`를 덮어쓰지 않아 현행 R5 Python이 로드되는 누출을 발견·근본 수정(`env_overrides={"PYTHONPATH": "<PY_REF_ROOT>/src"}` 강제)한 뒤 재검증해 0-LSB 완전 일치를 확정했습니다.

### 4.3 비반복 30분(1800초, 54,000f, GOP=150) H.264/AAC 임의 시크 & 강제 중단 복구 (`bench_30m_nonrepeating_seek/bench_30m_nonrepeating_seek_recovery.json`)
- `testsrc2` + 연속 주파수 스윕 오디오로 생성한 **실제 1800초 비반복 H.264/AAC 영상**(`video_sha256: 9030c621...`)에서 방문 순번과 프레임을 분리 기록했습니다.
- **콜드 첫 방문 시크** (`7`개 고유 지점: 프레임 `73`, `27041`, `48137`, `12088`, `53891`, `36094`, `41263`): 최대 **`57.331ms`** (≤800ms), 중앙 **`16.332ms`**; 재방문(`3`회) 중앙 **`0.068ms`**.
- **7/7 콜드 방문 전수 정답 검증**: 7개 지점 **전부** FFmpeg 오라클 기준 **픽셀 MAE `0.0`**, **오디오 파형 정규화 상호상관 `0.9999`**.
- **강제 중단 복구 (`SIGKILL`)**: 미완성 파일 발행 `false`, 재실행 복구 영상 **0-LSB 일치**(`a4db85a9...`).

### 4.4 4셀(`{Rust, Python} × {macOS, Linux}`) 30분+ 연속 소크 매트릭스

최종 Rust 후보(`3d64d61b...`, `b2df3334...`)는 R6에서 단일 호스트 순차 실행으로 macOS와 무Python Linux Docker 양쪽을 각각 30분 이상 신규 실측했으며, 변경 없는 고정 `65df470` Python 기준선은 양 OS 기존 30분 소크 증거를 불변 재사용했습니다(`reused_evidence_manifest.json` 명시). 동일 입력(`same_input_cfr`) 결정성 해시는 10회마다 디코딩 영상 SHA-256을 검증했으므로 **검증 건수 / 총 동일 입력 반복 수**를 분리 기재합니다.

| 셀 (`엔진-OS`) | 바이너리 / 출처 | 소요 시간 | 총 반복 | 실패 / RSS누락 / 고아 | 반복 중앙 / p95 | 트리 RSS 중앙 / 최대 | RSS 기울기 (MiB/iter) | 동일 입력 해시 검증 (검증건 / 총건) |
|---|---|---:|---:|---:|---:|---:|---:|---|
| **`rust-macos`** (R6 신규) | `3d64d61b...` | `1805.41s` | **`4,140`** | `0 / 0 / 0` | `0.3069s / 0.4678s` | `274.31 / 327.06 MiB` | `+0.000007` | **138 / 1,380** (단일 해시 `95021771...`) |
| **`python-macos`** (불변 재사용) | `65df470` (`20261219-rust-migration`) | `1805.41s` | `2,651` | `0 / 0 / 0` | `0.5485s / 0.5776s` | `378.94 / 392.72 MiB` | `+0.000190` | **89 / 884** (단일 해시 `95021771...` — **Rust와 0-LSB 동일**) |
| **`rust-linux-docker`** (R6 신규) | `b2df3334...` (무Python `postgres:16`) | `1825.74s` | **`1,954`** | `0 / 0 / 0` | `0.8920s / 1.1200s` | `214.05 / 256.25 MiB` | `+0.000259` | **66 / 652** (단일 해시 `b637b59a...`) |
| **`python-linux-docker`** (불변 재사용) | `65df470` (`20261219-rust-review-r2`) | `1813.42s` | `1,552` | `0 / 0 / 0` | `1.1480s / 1.1920s` | `381.59 / 397.06 MiB` | `-0.000493` | **52 / 518** (단일 해시 `1e33f063...`) |

- **macOS 비교**: 최종 Rust가 30분간 **1.56배 더 많은 반복(`4,140` vs `2,651`)** 을 처리하면서 최대 트리 RSS는 **16.7% 절감(`327.06` vs `392.72 MiB`)**, 중앙 RSS는 **27.6% 절감(`274.31` vs `378.94 MiB`)**, 디코딩 픽셀 해시는 `65df470` Python과 0-LSB 완전 동일.
- **Linux 비교**: 최종 Rust(무Python 컨테이너)가 **1.26배 더 많은 반복(`1,954` vs `1,552`)** 을 처리하면서 최대 트리 RSS는 **35.5% 절감(`256.25` vs `397.06 MiB`)**.

---

## 5. CI v3 게이트 · 재현 가능한 설치/기본 전환/롤백 절차 · 미해결 한계

### 5.1 CI v3 게이트 현황 (로컬 양 OS + 원격 GitHub `50534105629` · `50524571316`)

| CI 환경 | 결과 | `video_psnr` / `ssim` | `box4x` / `audio_snr` | `preview_hd_fps` / `drop` / `underrun` | `long_gop_seek` / `MAE` | `b05` / `b07` | `b09_wall_s` / `rss` / `backend` |
|---|---|---:|---:|---:|---:|---:|---|
| **macOS Rust CI v3** (동일 해시 R4 재사용) | **PASS (0위반)** | `48.648 dB` / `0.99992` | `60.261 dB` / `86.27 dB` | `472.96 fps` / `0.0` / `0` | `53.24ms` / `0.0` | `0.1052s` / `0.1570s` (`9/10`) | `0.4018s` / `687.66 MiB` / `metal_gpu (30/30)` |
| **Linux Docker `--init` Rust CI v3** (동일 해시 R4 재사용) | **PASS (0위반)** | `48.648 dB` / `0.99992` | `60.261 dB` / `86.27 dB` | `245.80 fps` / `0.0` / `0` | `42.95ms` / `0.0` | `0.2366s` / `0.2636s` (`9/10`) | `1.4091s` (≤3.2s) / `440.07 MiB` (≤1200) / `rust_cpu` |
| **의도적 회귀 주입 (`--inject-regression`, R6)** | **BLOCKED (종료코드 1)** | `30.0 dB < 45.0` 차단 | — | — | — | — | `5.7s > 3.2s` 차단 (총 2건 위반 차단) |
| **원격 GitHub Actions `50534105629` (`96a3fd2`)** | **양 CI PASS (0위반)** | 기준 충족 | 기준 충족 | 기준 충족 | 기준 충족 | 기준 충족 | Rust `2.2594s` / `477.28 MiB` · Python `1.9972s` / `564.88 MiB` (**서로 다른 러너, 직접 비교 금지**) |
| **원격 GitHub Actions `50524571316` (`5a9fe46`)** | **양 CI PASS (0위반)** | 기준 충족 | 기준 충족 | 기준 충족 | 기준 충족 | 기준 충족 | Rust `2.2544s` / `488.97 MiB` · Python `1.4737s` / `581.69 MiB` (**서로 다른 러너, 직접 비교 금지**) |

### 5.2 기본 전환 완료 기록 (`20261220-rust-cutover`) 및 설치·재적용·복구 절차

격리 프리픽스 드릴(`cutover_isolated_drill.json`, 9/9 PASS) 및 감독자 R6 독립 검증 통과·기본 전환 GO에 따라, **2026-12-20** 프로젝트 전용 진입점 `.venv/bin/frehm`만 검증된 R6 Rust 바이너리(`3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f`)로 동일 디렉터리 임시 파일 + `os.replace()` 원자적 교체를 완료했습니다(`runs/rust-migration/20261220-rust-cutover/cutover_record.json`).
- **전환 후 실검증**: 기본 `.venv/bin/frehm`(`frehm 0.1.0`, `rust_cpu` + Metal `Apple M1 Max`, 금지 동적 링크 0건)과 Python 검증기 `.venv/bin/python -m frehm.cli`의 완전 분리 확인, 임시 작업공간에서 13개 전 CLI 명령 및 Rust↔Python↔Rust 양방향 프로젝트 편집·렌더 왕복 통과, `fixtures_cache/` 및 기존 패키징 설정 보존, 백업 진입점(`cbdeba7a...`) 격리 실행 확인, `verify_report_consistency.py --final-run-id 20261220-rust-final-r6 --cutover-state post` **0불일치 통과**, 기존 R1~R6 `SHA256SUMS` 불변 확인.
- **주의 (`pip` 재설치 덮어쓰기)**: `pyproject.toml`의 `[project.scripts]`에 `frehm = "frehm.cli:main"`이 선언되어 있으므로, `.venv` 안에서 `pip install` 또는 `pip install -e .`를 다시 실행하면 `.venv/bin/frehm`이 Python 진입점으로 덮일 수 있습니다. 이 경우 아래 2번 명령으로 Rust 바이너리를 원자적 재적용하세요.

> **경로 구분**: 아래 `runs/rust-migration/...` 경로는 `.gitignore` 대상인 **이 로컬 검증 환경 전용 산출물·백업**입니다. 새 `git clone` 환경에서는 [README.md](../README.md)의 클린 빌드(`rust/target/release/frehm`) 및 사용자별 백업 절차를 사용하세요.

1. **독립 설치 (이 로컬 환경 타르볼 배포 — 안전한 로컬 `PREFIX` 명시·기존 파일 보호)**:
   ```bash
   # 반드시 비어 있지 않은 안전한 로컬 경로를 명시 (미설정 시 /bin 오염 방지)
   PREFIX="$PWD/.local/frehm"
   TARBALL="$PWD/runs/rust-migration/20261220-rust-final-r6/packages/frehm-0.1.0-macos-arm64.tar.gz"
   # Linux aarch64는 frehm-0.1.0-linux-aarch64.tar.gz 및 frehm-linux-aarch64 사용
   mkdir -p "$PREFIX/bin" "$PREFIX/backup"
   STAGE_DIR="$(mktemp -d)"
   tar -xzf "$TARBALL" -C "$STAGE_DIR"
   if [ -e "$PREFIX/bin/frehm" ]; then
     cp -p "$PREFIX/bin/frehm" "$PREFIX/backup/frehm.prev.$(date +%Y%m%d%H%M%S).bak"
   fi
   TMP_BIN="$PREFIX/bin/.frehm.rust.tmp.$$"
   cp "$STAGE_DIR/frehm-macos-arm64" "$TMP_BIN" && chmod 755 "$TMP_BIN" && mv -f "$TMP_BIN" "$PREFIX/bin/frehm"
   rm -rf "$STAGE_DIR"
   "$PREFIX/bin/frehm" backends
   ```
2. **프로젝트 `.venv/bin/frehm` 원자적 전환 / 재적용 (`pip` 재설치로 덮인 경우 포함)**:
   ```bash
   REPO_DIR="$PWD"
   # 사전 백업 확인 (SHA-256 cbdeba7a1f72699c3bf8c9b7d2e5f2ab3d6eb4278c74e61a518220e756f2c5e2)
   shasum -a 256 runs/rust-migration/20261220-rust-cutover/backup/frehm.python.bak
   # 동일 디렉터리 임시 파일 + 원자적 교체 (새로 빌드하지 않고 검증된 R6 산출물 사용)
   tmp_bin="$REPO_DIR/.venv/bin/.frehm.rust.tmp.$$"
   cp "$REPO_DIR/runs/rust-migration/20261220-rust-final-r6/packages/frehm-macos-arm64" "$tmp_bin" \
     && chmod 755 "$tmp_bin" && mv -f "$tmp_bin" "$REPO_DIR/.venv/bin/frehm"
   # 전환 후 자동 검증 (Python 검증기는 `.venv/bin/python -m frehm.cli`로 그대로 유지)
   "$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/verify_report_consistency.py" \
     --final-run-id 20261220-rust-final-r6 --cutover-state post
   ```
3. **즉시 원복(롤백) 절차 (프로젝트·캐시 불변 보존)**:
   ```bash
   REPO_DIR="$PWD"
   tmp_bak="$REPO_DIR/.venv/bin/.frehm.py.tmp.$$"
   cp "$REPO_DIR/runs/rust-migration/20261220-rust-cutover/backup/frehm.python.bak" "$tmp_bak" \
     && chmod 755 "$tmp_bak" && mv -f "$tmp_bak" "$REPO_DIR/.venv/bin/frehm"
   "$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/verify_report_consistency.py" \
     --final-run-id 20261220-rust-final-r6 --cutover-state pre
   ```

### 5.3 클린 `git archive` 독립 재현 및 자동 일관성 검증 명령

> **필수 도구 및 미디어 런타임**: `rustc`/`cargo` (stable, MSRV ≥ 1.85, `rustfmt`·`clippy`), `gcc`/`clang`, `pkg-config`, `ffmpeg`/`ffprobe` 및 FFmpeg 개발 라이브러리(`libavformat`, `libavcodec`, `libavutil`, `libswscale`, `libswresample` — `libavfilter` 불필요; LGPL/GPL 배포 고지는 `docs/frehm_operations_and_licensing.md` 준수), 검증 하네스용 `python3` (≥ 3.12).

```bash
# 0) 원 저장소 루트에서 클린 워크스페이스(HEAD)와 고정 Python 기준선(65df470) 추출
REPO_DIR="$PWD"
CLEAN_DIR=$(mktemp -d /tmp/frehm_clean_head_XXXXXX)
REF_DIR=/tmp/frehm_ref_65df470
git -C "$REPO_DIR" archive HEAD | tar -x -C "$CLEAN_DIR"
mkdir -p "$REF_DIR"
git -C "$REPO_DIR" archive 65df470ad584056e6fa2f9e6cfa19c648397cd75 | tar -x -C "$REF_DIR"

# 1) 검증용 Python 가상환경 준비 (Rust 제품 자체는 Python 무의존)
python3 -m venv "$REF_DIR/.venv_ref"
"$REF_DIR/.venv_ref/bin/pip" install -q -r "$REF_DIR/requirements.lock"
python3 -m venv "$CLEAN_DIR/.venv_verify"
"$CLEAN_DIR/.venv_verify/bin/pip" install -q -r "$CLEAN_DIR/requirements.lock"

# 2) Rust 포맷 · Clippy(-D warnings) · 단위 테스트 · 릴리스 빌드
cd "$CLEAN_DIR/rust" \
  && cargo fmt --all -- --check \
  && cargo clippy --workspace --all-targets -- -D warnings \
  && cargo test --workspace \
  && cargo build --release --workspace \
  && cd "$CLEAN_DIR"

# 3) Rust 통합·CLI 13개 명령 계약 테스트 전수(18건) 및 CI v3 게이트(+ 회귀 주입 차단)
PYTHONPATH="$CLEAN_DIR/src" FREHM_RUST_BIN="$CLEAN_DIR/rust/target/release/frehm" \
  "$CLEAN_DIR/.venv_verify/bin/python" -m pytest -q tests/integration/test_rust_*.py
PYTHONPATH="$CLEAN_DIR/src" "$CLEAN_DIR/.venv_verify/bin/python" scripts/run_rust_ci_gate.py \
  --rust-bin "$CLEAN_DIR/rust/target/release/frehm" --skip-cargo-checks
PYTHONPATH="$CLEAN_DIR/src" "$CLEAN_DIR/.venv_verify/bin/python" scripts/run_rust_ci_gate.py \
  --rust-bin "$CLEAN_DIR/rust/target/release/frehm" --skip-cargo-checks --inject-regression

# 4) 원 저장소에서 R6 최종 증거 체크섬(32/32) 및 전환 후 보고서·JSON·CSV·과거 R2~R5 체크섬 자동 교차 검증
(cd "$REPO_DIR/runs/rust-migration/20261220-rust-final-r6" && shasum -a 256 -c SHA256SUMS)
"$REPO_DIR/.venv/bin/python" "$REPO_DIR/scripts/verify_report_consistency.py" --final-run-id 20261220-rust-final-r6 --cutover-state post
# (전환 전 원복 상태 검증 시에는 `--cutover-state pre` 사용)
```

### 5.4 미해결 한계 및 후속 과제

1. **FFmpeg 대비 열세 항목 잔존**: `B09_CPU`/`B09_4K_CPU`, `B03_AV`, `B06`, 무캐시 `B01`, VEB `B08`(FFmpeg 무검증 `concat copy` 대비)은 Python `65df470`에는 모두 우세하나 FFmpeg 단독 명령보다 느립니다. 향후 `yuv420p` 직접 공간 변환(Rust 측) 및 보수적 압축 패킷 복사(호환 조건 충족 시) 실험이 후속 과제로 남아 있습니다.
2. **하드웨어 가속 범위**: Metal GPU 가속은 macOS 전용이며, Linux는 `rust_cpu`로 동작합니다(강제 GPU 시 `FREHM_E_GPU_UNAVAILABLE` 명시 오류 반환). VideoToolbox/VAAPI 하드웨어 인코더는 미도입 상태입니다.
3. **배포 이식성 vs 호스트 SIMD**: CI 워크플로는 호스트 CPU 최적화를 위해 `-C target-cpu=native`를 사용합니다. 범용 리눅스 배포용 아티팩트를 빌드할 때는 대상 CPU 최소 ISA(예: `x86-64-v3` 또는 런타임 다중 디스패치) 기준을 별도 지정해야 합니다.
4. **외부 미디어 런타임 의존**: 코덱·컨테이너 I/O는 시스템 `libav*` 공유 라이브러리 및 `ffmpeg`/`ffprobe`에 의존하므로 배포 환경에 동적 라이브러리 버전 일치가 필요합니다.
5. **보류 비교군**: 구제품 `current-cli` 비교·통합은 별도 보류 상태이며, 공개 Python import API를 직접 호출하는 외부 스크립트가 있다면 전환 전 CLI/JSON 계약으로 매핑 확인이 필요합니다.

---

## 6. 과거 검증 이력 (R1~R5 보존 기록 — 현재 최종 후보와 분리)

아래 R1~R5 원시 데이터와 체크섬은 감사 추적성을 위해 변경 없이 보존되며, 현재 최종 후보(`20261220-rust-final-r6`, macOS `3d64d61b...`, Linux `b2df3334...`) 지표와 혼합하지 않습니다.

| 이력 단계 / `run-id` | 대상 커밋 / 바이너리 SHA-256 | 핵심 경과 및 보존 체크섬 |
|---|---|---|
| **R1** (`20261219-rust-migration/`) | `7d7ed1d` (초기 Stage 0~5 + `python-macos` 30분 불변 소크 + `.venv/bin/frehm` 원본 백업 `cbdeba7a...`) | 초기 전환 실증 및 원본 백업 보존(`stage5_final/pre_cutover_backup/frehm.python.bak`, `soak_30m_python_macos/`). 독립 감사(`rust-review-7d7ed1d.md`)에서 CLI 13개 명령 계약·해시 불일치·시험 분리 보완 요청. |
| **R2** (`20261219-rust-review-r2/`) | `6d6f5bf` (macOS `a7f97a12...`, Linux `df39ca45...`) | 감사 지적사항 전수 수정(CLI 13개 명령 `65df470` 패리티, `libav_shim.c` 822줄→축소, VEB 13/13, 30분 비반복 시크, AI 12턴 전체 PCM, 4셀 30분 소크, `python-linux-docker` 30분 불변 소크 확보). 당시 Python 대비 2건 열세(`B09_4K_CPU` `0.9597x`, `B08_HD_180f` 복원 `0.8706x`) 발견. 보존 `SHA256SUMS` 26/26 OK. |
| **R3** (`20261220-rust-ci-r3/`) | `8ae0535` (macOS `1e2d356b...`, Linux `041c301c...`) | 원격 Rust 1.100.1 Clippy 3건 수정(`engine.rs`, `text.rs`), ARMv8 SHA2 하드웨어 가속(`sha256.rs`) 및 Lanczos 캐시 최적화로 R2 두 Python 열세 항목을 표적 20쌍/10쌍에서 모두 역전(`B09_4K_CPU` `1.1150x`, `B08_HD` 복원 `2.0253x`). 보존 `SHA256SUMS` 14/14 OK. |
| **R4** (`20261220-rust-ci-r4/`) | `da54fb9` (**최종 후보 해시**: macOS `3d64d61b...`, Linux `b2df3334...`) | 원격 `50517853501` B09 타임아웃 원인 해결: Rust `spatial.rs` & Python `frehm_native.c` 8행 평면 롤링-링 SIMD H+V 융합, CI `-C target-cpu=native`/`-march=native`, `libav_shim.c`(599줄) 멀티스레드 `sws_scale`, CI 진단 메타데이터 추가. 원격 `50520890466` Rust CI 최초 통과(`1.9536s`). R4 로컬 Python CI 2건은 `--skip-pytest` 제한 진단이었으며 R5에서 정식 대체. 보존 `SHA256SUMS` 8/8 OK. |
| **R5** (`20261220-py-b09-r5/`) | `5a9fe46` (Rust 변경 0줄, Python 검증판 4K B09 최적화) | Python `frehm_native.c` `yuv420p` 융합·캔버스 풀·`F_SETPIPE_SZ` 적용으로 2-vCPU Linux B09 `1.7919s → 1.3950s` 개선, 생략 없는 양 OS 전체 Python CI 통과(85/86 passed), 원격 `50524571316` 양 CI 모두 0위반 통과. 보존 `SHA256SUMS` 7/7 OK. |
