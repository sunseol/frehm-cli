# Frehm `v0.1.0-beta.1` 릴리스 노트 초안 (Draft — 미게시)

이 초안은 Mac용 설치 패키지에 대한 안내입니다. 서명과 공증, 다른 기기에서의 설치, FFmpeg 배포 조건, 최종 파일과 CI 결과를 확인한 뒤 게시합니다.

## 한눈에 보기

Frehm은 개발자와 AI 에이전트를 위한 **로컬 프로젝트 JSON(v1) 기반 영상 편집 CLI**입니다. Python 런타임 없이 단독 Rust 바이너리로 실행되며, 한 번 만든 프로젝트에서 가격 자막·배지·구간만 JSON 명령으로 수정해 미변경 구간은 청크 캐시로 재사용하며 다시 내보낼 수 있습니다.

## 이번 베타에 포함된 내용

- **단독 Rust CLI (`frehm 0.1.0-beta.1`)**: 13개 명령(`init`, `inspect`, `validate`, `query`, `edit`, `undo`, `redo`, `preview`, `render`, `play`, `demo`, `cache`, `backends`), 0개 외부 Rust 크레이트, 0개 Python 런타임 의존성
- **조기 빌드 진단 (B1)**: 소스 빌드 시 필수 FFmpeg/libav 개발 라이브러리 5종(`libavformat`, `libavcodec`, `libavutil`, `libswscale`, `libswresample`) 누락 또는 `FREHM_DISABLE_LIBAV=1`을 빌드 초기에 차단하고 플랫폼별 해결 명령을 안내
- **안전한 설치·업데이트·복구·제거 (`install.sh`)**: 기존 설치를 수정하기 전에 아키텍처·SHA-256 체크섬·FFmpeg 코덱·동적 라이브러리 로드를 사전 검증하고, 업데이트 시 자동 백업·원자 교체·`--rollback-latest`·`--uninstall` 지원
- **한·영 5분 빠른 시작 및 100% 자체 제작 예제**:
  - 10초 HD 대표 상품 영상 예제 (`examples/product_showcase/build_product_showcase.py`, 수정 전 `39,000원` / 수정 후 `29,000원` MP4 및 이동 가능한 상대 경로 `project.json`)
  - AI 에이전트 안전 가격 재수정 예제 (`examples/agent_reedit_price.py`: ID/rev 자동 조회, 충돌 재조회, 상대 이동 자동 재시도 차단)
  - 내 로컬 MP4 4초 컷·자막·BGM 편집 예제 (`examples/edit_my_video.sh`, 원본 불변 보존)

## 지원 환경

- **1차 베타 패키지**: macOS Apple Silicon (`arm64`), Homebrew FFmpeg (`brew install ffmpeg`)
- **기존 CI 검증 유지**: Linux `x86_64` (소스 빌드)
- **이전 실험 근거 전용**: Linux `arm64` (별도 설치 패키지 미제공)

## 설치 및 체크섬 확인 (macOS arm64 · Rust/Python/저장소/`jq` 불필요)

```sh
shasum -a 256 -c SHA256SUMS
brew install ffmpeg
sh ./install.sh \
  --prefix "$HOME/.local/frehm" \
  --tarball ./frehm-v0.1.0-beta.1-macos-arm64.tar.gz \
  --checksums ./SHA256SUMS
export PATH="$HOME/.local/frehm/bin:$PATH"
frehm --version
frehm backends
```

같은 릴리스의 `frehm-v0.1.0-beta.1-product-showcase.tar.gz`를 풀면 수정 전후 MP4(`before_39000.mp4`, `after_29000.mp4`)와 재편집 가능한 `project.json`을 Python/저장소 없이 바로 수정해 내보낼 수 있습니다.

## 알려진 제약 및 과거 성능 기록 구분

- **알려진 제약**: 내장 한글/영문 비트맵 글꼴 전용(TTF/OTF 후속), `--timing-mode vfr_passthrough`는 1ms 무손실 MKV 단일 비디오 전용(오디오 미지원), `frehm`은 호스트 `libav*`를 동적 링크(`libavfilter` 미사용).
- **과거 R8 성능 보고서와의 구분**: 과거 R8 최적화 보고서(`docs/frehm_r8_optimization_report.md`)는 5개 수치 목표 중 `B01_HD_uncached` 1건 미달(4/5, 기능·품질·안전 계약 20/20 통과)을 그대로 공개 유지하며, 본 베타 후보(`v0.1.0-beta.1`)의 CI·회귀·설치 검증 수치와 명확히 구분합니다.
- [이용 조건](../LICENSE)과 [제3자 고지](../THIRD_PARTY_NOTICES.md)를 확인하세요. 제작물은 판매와 수익화가 가능하며, 소프트웨어 자체의 상업적 제공에는 별도 허락이 필요합니다.

## 오류 신고 및 제거/복구

상세 절치는 [docs/public_beta_support_and_rollback.md](public_beta_support_and_rollback.md)를 참조하세요.
