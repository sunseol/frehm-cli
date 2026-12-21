# Frehm (`v0.1.0-beta.1`)

**로컬 영상 편집 CLI** · 같은 프로젝트에서 가격·자막·오디오를 바꾸고 수정한 구간만 다시 출력하세요.

**소스 공개형 베타** · [사용 범위](docs/license_ko.md) · [License](LICENSE) · [기여 방법](CONTRIBUTING.md) · [보안 제보](SECURITY.md)

Frehm으로 만든 영상은 유료 납품, 광고, 판매, 수익화에 자유롭게 쓸 수 있습니다. 코드와 수정판의 직접적인 상업적 이용에는 별도 허락이 필요합니다. 예를 들어 유료 영상 편집 API에 엔진을 넣는 경우가 해당됩니다.

**Source available.** Commercial use of your finished media is allowed. Commercial licensing of the software itself, including embedding it in a paid product or offering it as a service, requires separate permission.

[한국어 빠른 시작](docs/frehm_quickstart_ko.md) · [English Quickstart](docs/frehm_quickstart_en.md) · [프로젝트 JSON 규격](docs/frehm_project_format.md) · [예제 모음 (소스 체크아웃)](examples/README.md) · [문제 신고·복구](docs/public_beta_support_and_rollback.md)

---

## 한 줄 설치

**Apple Silicon Mac**에서 Homebrew와 Xcode 명령줄 도구를 사용한다면 아래 한 줄로 설치하세요.

```sh
brew install sunseol/tap/frehm
```

**Ubuntu·Debian 또는 다른 Mac**에서는 Bash나 Zsh에서 다음 명령을 실행하세요. Linux는 `apt`, Mac은 Homebrew와 Xcode 명령줄 도구가 필요합니다.

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --setup) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

Apple Silicon(macOS 12 이상)과 Linux(glibc 기반 x86_64·ARM64)에서는 Rust 설치 없이 [미리 빌드한 코어](https://github.com/sunseol/homebrew-tap/releases)를 로컬 FFmpeg와 연결합니다. 그 외 환경에서는 [설치 스크립트](install.sh)가 소스에서 빌드합니다. `--setup`은 Bash·Zsh 설정에 PATH를 추가하며 Linux에서는 `sudo`가 필요할 수 있습니다.

### 내 영상으로 시작하기

설치한 터미널에서 다음 한 단어를 입력하고 Enter를 누르세요.

```sh
frehm
```

1. 내 MP4 또는 MOV 파일을 터미널로 끌어다 놓고 Enter를 누릅니다.
2. 영상에 넣을 자막을 입력하고 Enter를 누릅니다. 자막 없이 자르려면 바로 Enter를 누르세요.
3. 마지막 줄에 표시된 경로에서 `final.mp4`를 엽니다. 첫 5초에 페이드와 자막이 들어갑니다. 더 짧은 영상은 전체를 사용합니다.

원본은 그대로 두고 실행할 때마다 새 폴더를 만듭니다. 파일과 자막을 한 번에 지정하려면 `frehm start "여행.mov" --text "여행 첫날"`처럼 실행하세요. [다른 장면 선택과 자막 수정](docs/frehm_quickstart_ko.md#first-cut)

[설치 옵션과 제거 방법](docs/frehm_quickstart_ko.md#install) · [English installation guide](docs/frehm_quickstart_en.md#install)

## 같은 원본 프로젝트에서 가격 자막만 다시 내보내기

Frehm은 타임라인·자막·오버레이·오디오 믹싱 상태를 버전 관리되는 `project.json`에 저장합니다. 같은 프로젝트에서 가격 자막만 구조화된 JSON 명령(`frehm edit --expected-revision`)으로 수정하고, 변경되지 않은 구간은 지속 청크 캐시(`--cache-dir`)로 재사용해 새 MP4를 내보냅니다.

| 수정 전 (`before_39000.mp4`, 프레임 150) | 수정 후 (`after_29000.mp4`, 프레임 150) |
|---|---|
| ![수정 전 가격 39,000원](docs/images/showcase_before_39000.png) | ![수정 후 가격 29,000원](docs/images/showcase_after_29000.png) |

- **대상 사용자**: 상품·교육 영상을 반복 제작하는 개발자, 구조화된 JSON API(`query` / `edit` / `undo` / `redo` / `FREHM_E_*`)로 편집을 자동화하려는 AI 에이전트 사용자
- **Mac 패키지 구성**: 바이너리 패키지(`frehm-v0.1.0-beta.1-macos-arm64.tar.gz`), 수정 전후 MP4와 이동 가능한 프로젝트가 담긴 상품 예제(`frehm-v0.1.0-beta.1-product-showcase.tar.gz`), 설치 스크립트(`install.sh`), `BUILD_MANIFEST.json`, `SHA256SUMS`

---

## 지원 플랫폼 및 현재 상태 (`v0.1.0-beta.1`)

| 플랫폼 | 공개 베타 상태 | 필수 런타임 | 비고 |
|---|---|---|---|
| **macOS Apple Silicon (`arm64`)** | **1차 베타 후보 패키지** | Homebrew `ffmpeg` / `ffprobe` (`brew install ffmpeg`) | macOS arm64, FFmpeg `8.1.2` 기준 로컬 검증. **미확인**: 별도 물리 Mac 설치, Apple Developer ID 서명·공증, 외부 사전 시험 5명 |
| **Linux `x86_64`** | 기존 CI 검증 유지 (소스 빌드) | `ffmpeg`, `ffprobe`, `pkg-config`, `gcc`, `libav*-dev` (`libavfilter` 불필요) | GitHub Actions에서 검증 |
| **Linux `arm64`** | 이전 실험 근거 전용 | — | 별도 설치 검증 통과 전까지 지원 패키지 목록 제외 |

> 내장 한글·영문 비트맵 글꼴을 사용합니다. 가변 프레임 유지 모드는 오디오 없는 MKV만 지원합니다. [FFmpeg 등 제3자 구성 요소](THIRD_PARTY_NOTICES.md)의 조건도 확인하세요.

## 소스에서 바로 실행하기

저장소를 내려받아 루트 폴더에서 실행하세요. Rust와 FFmpeg 개발 헤더가 준비되어 있으면 아래 한 줄로 가격이 다른 두 영상을 만듭니다. Docker만 있다면 [로컬 이미지 빌드](#docker)로 건너뛰세요.

```sh
sh scripts/source_preview.sh --output-dir ./frehm_source_preview
```

`frehm_source_preview/project`의 `before_39000.mp4`와 `after_29000.mp4`를 비교하세요. 같은 폴더의 `project.json`으로 편집을 이어갈 수 있습니다. 다시 시작할 때는 비어 있는 새 폴더를 지정하세요.

---

## 경로 1. Mac 설치 패키지를 받은 경우

릴리스에서 받은 파일들(`frehm-v0.1.0-beta.1-macos-arm64.tar.gz`, `frehm-v0.1.0-beta.1-product-showcase.tar.gz`, `install.sh`, `BUILD_MANIFEST.json`, `SHA256SUMS`)이 있는 폴더에서 순서대로 실행합니다.

### 1) 체크섬 확인 후 설치 (`install.sh` 실행 권한 없어도 동작)

> **안전 수칙**: `shasum -a 256 -c SHA256SUMS`에서 항목이 하나라도 `FAILED`로 나오면 **설치를 즉시 중단**하고 손상·변조된 파일로 다음 단계에 진입하지 마세요.

```sh
# 1) 실행 전 체크섬으로 install.sh와 압축 파일 무결성 검증 (실패 시 즉시 중단)
shasum -a 256 -c SHA256SUMS || { echo "체크섬 검증 실패: 설치를 중단합니다." >&2; exit 1; }

# 2) 필수 런타임 설치 (이미 설치되어 있다면 생략)
brew install ffmpeg

# 3) 사용자 로컬 경로 설치 (`sh ./install.sh`는 일반 다운로드 파일의 실행 비트 유무와 무관하게 동작)
sh ./install.sh \
  --prefix "$HOME/.local/frehm" \
  --tarball ./frehm-v0.1.0-beta.1-macos-arm64.tar.gz \
  --checksums ./SHA256SUMS

# 4) 현재 셸 PATH 등록 및 동작 확인
export PATH="$HOME/.local/frehm/bin:$PATH"
frehm --version
frehm backends
```

### 2) 첫 편집 완료 — 내장 데모 (`demo --fast`, Python/저장소 불필요)

```sh
frehm demo --output-dir ./frehm_demo --fast
frehm validate ./frehm_demo/project.json --check-assets
frehm query ./frehm_demo/project.json --sections clips --track-kind subtitle --compact-json

# 새 `frehm demo` 프로젝트의 초기 revision은 0입니다 (항상 위 `query`의 `"rev"` 값 확인).
frehm edit ./frehm_demo/project.json \
  --expected-revision 0 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"특가 29,000원 · 로컬 100% 처리"},{"op":"move_clip","clip_id":"img_badge","dx":12,"dy":0}]'

frehm preview ./frehm_demo/project.json --frame 115 --output ./frehm_demo/check_f115.png
frehm render ./frehm_demo/project.json \
  --cache-dir ./frehm_demo/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./frehm_demo/demo_29000.mp4
```

### 3) 내려받은 상품 예제 압축본 재편집 (`frehm-v0.1.0-beta.1-product-showcase.tar.gz`)

```sh
tar -xzf ./frehm-v0.1.0-beta.1-product-showcase.tar.gz
frehm validate ./frehm-v0.1.0-beta.1-product-showcase/project.json --check-assets
frehm query ./frehm-v0.1.0-beta.1-product-showcase/project.json --sections clips --track-kind subtitle --compact-json

# 상품 예제 번들은 전후 MP4 생성 후 39,000원 상태로 undo 되어 있어 초기 `"rev"`가 3입니다.
# (`frehm demo`의 rev 0과 다릅니다 — 항상 위 `frehm query` 응답의 `"rev"` 값을 사용하세요.)
frehm edit ./frehm-v0.1.0-beta.1-product-showcase/project.json \
  --expected-revision 3 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 오늘 무료배송"}]'

frehm render ./frehm-v0.1.0-beta.1-product-showcase/project.json \
  --cache-dir ./frehm-v0.1.0-beta.1-product-showcase/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./frehm-v0.1.0-beta.1-product-showcase/after_19000.mp4
```

내 로컬 MP4 4초 컷·자막·BGM 편집까지 포함한 전체 안내는 [한국어 빠른 시작](docs/frehm_quickstart_ko.md) 또는 [English Quickstart](docs/frehm_quickstart_en.md)를 확인하세요.

---

## 경로 2. 소스 압축본 1명령 프리뷰 · 소스 개발자 환경 (Git/Python/`jq`/전역 설치 불필요)

macOS 서명 바이너리 배포본 없이도 **검토된 소스 압축본(`source_snapshot/frehm-v0.1.0-beta.1-source.tar.gz`)**과 **`SOURCE_SHA256SUMS`**만으로 로컬에서 직접 빌드해 가격 자막이 다른 두 MP4(`39,000원` → `29,000원`)와 재편집 가능한 프로젝트를 생성할 수 있습니다.

- **파일 구분**: `source_snapshot/frehm-v0.1.0-beta.1-source.tar.gz` + `SOURCE_SHA256SUMS`는 경로 1의 바이너리 배포 파일 5종(`release_files/` + `SHA256SUMS`)과 별도이며, 모든 빌드 결과물과 영상·프로젝트는 **사용자 기기에서 로컬 생성**됩니다.
- **지원 개발자 환경**: `rustc`/`cargo` (MSRV ≥ 1.85), C 컴파일러(`cc`/`gcc`/`clang`), `pkg-config`, `ffmpeg`/`ffprobe`, FFmpeg 개발 헤더 5종(`libavformat`, `libavcodec`, `libavutil`, `libswscale`, `libswresample`; `libavfilter` 불필요). 이미 빌드된 `frehm` 실행 파일을 재사용할 때는 `--frehm-bin /path/to/frehm`을 지정하면 Rust/Cargo 없이 실행됩니다.
- Mac용 설치 파일은 별도 서명·공증과 기기 검증을 거쳐 배포합니다. 소스에서 직접 빌드할 때는 이 파일이 필요 없습니다.

```sh
# 1) 소스 압축본 체크섬 확인 후 압축 해제 (Linux에서는 shasum 대신 sha256sum -c SOURCE_SHA256SUMS)
shasum -a 256 -c SOURCE_SHA256SUMS || { echo "체크섬 검증 실패: 중단합니다." >&2; exit 1; }
tar -xzf ./frehm-v0.1.0-beta.1-source.tar.gz
cd ./frehm-v0.1.0-beta.1-source

# 2) POSIX sh 1명령 오프라인 빌드 및 두 버전 MP4 생성 (전역 설치 없음, PATH의 구버전 frehm 미사용)
sh ./scripts/source_preview.sh --output-dir ../frehm_source_preview
```

- **성공 결과 및 유지할 프로젝트**: `../frehm_source_preview/project/before_39000.mp4`, `after_29000.mp4`, `project.json`(현재 `rev=1`), `../frehm_source_preview/bin/frehm`이 생성됩니다.
- **후속 편집 예시 (`rev=1` → `2`)**:
  ```sh
  ../frehm_source_preview/bin/frehm edit ../frehm_source_preview/project/project.json \
    --expected-revision 1 \
    --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'
  ../frehm_source_preview/bin/frehm render ../frehm_source_preview/project/project.json \
    --cache-dir ../frehm_source_preview/project/cache \
    --preset veryfast --crf 18 --chunk-frames 50 \
    --output ../frehm_source_preview/project/after_19000.mp4
  ```

<a id="docker"></a>

### Docker로 로컬 이미지 빌드하기

공식 베이스 이미지와 Debian 패키지를 받으려면 첫 빌드 때 인터넷 연결이 필요합니다. 새로 푼 소스에서 실행하세요. 사용자가 직접 만든 이미지에도 FFmpeg가 포함되므로 배포 조건을 검토하기 전에는 외부에 올리지 마세요.

```sh
# 소스 압축 해제 루트(frehm-v0.1.0-beta.1-source)에서 필요한 파일만 표준 입력 ustar tar로 빌드 (macOS xattr/PaxHeader 방지)
COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md \
  | docker build -t frehm-local:v0.1.0-beta.1 -

WORK_DIR="$PWD/frehm_docker_work"
mkdir -p "$WORK_DIR"
docker run --rm --network none --read-only --tmpfs /tmp \
  --user "$(id -u):$(id -g)" -v "$WORK_DIR:/work" \
  --entrypoint /bin/sh frehm-local:v0.1.0-beta.1 \
  /usr/local/share/frehm/source_preview.sh \
    --frehm-bin /usr/local/bin/frehm --output-dir /work/result
```

후속 편집은 기본 엔트리포인트(`frehm-local:v0.1.0-beta.1 edit /work/result/project/project.json ...`)로 이어갈 수 있습니다. 상세 명령은 [한국어 빠른 시작](docs/frehm_quickstart_ko.md) / [English Quickstart](docs/frehm_quickstart_en.md)를 참조하세요.

### 소스 저장소 수동 빌드 및 Python 보조 예제 (선택)

아래 명령은 소스 체크아웃/압축 해제 루트에서 수동 빌드하거나 `python3` 표준 라이브러리 보조 예제를 실행할 때 사용합니다:

```sh
# macOS (Homebrew)
brew install ffmpeg pkg-config

# Ubuntu / Debian
# sudo apt-get install -y ffmpeg pkg-config gcc libc6-dev \
#   libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev

(cd rust && cargo build --release --locked --workspace)
export PATH="$PWD/rust/target/release:$PATH"
frehm --version
```

저장소 내 자동화 보조 스크립트(`python3` 표준 라이브러리 필요, 저장소 루트에서 실행):
- 상품 예제 직접 재생성: `python3 examples/product_showcase/build_product_showcase.py --output-dir ./frehm_showcase`
- AI 에이전트 충돌 안전 재수정 예제: `python3 examples/agent_reedit_price.py ./frehm_showcase/project.json --match "원" --new-text "주말특가 19,000원 · 오늘 무료배송" --cache-dir ./frehm_showcase/cache --output ./frehm_showcase/after_19000.mp4`
- 내 MP4 편집 셸 도우미(순수 POSIX `sh`, 따옴표·세로 영상·빈 BGM 지원): `sh ./examples/edit_my_video.sh ./my_clip.mp4 "" ./my_frehm_edit`

---

## CLI 13개 명령 및 문서 안내

`init` · `inspect` · `validate` · `query` · `edit` · `undo` · `redo` · `preview` · `render` · `play` · `demo` · `cache` · `backends`

- **빠른 시작**: [한국어](docs/frehm_quickstart_ko.md) · [English](docs/frehm_quickstart_en.md)
- **프로젝트 JSON v1 규격**: [docs/frehm_project_format.md](docs/frehm_project_format.md)
- **오류 신고·복구·제거·회수 절차**: [docs/public_beta_support_and_rollback.md](docs/public_beta_support_and_rollback.md)
- **공개 판정표·사전 시험·첫 10명 양식**: [docs/public_beta_readiness_and_pilot.md](docs/public_beta_readiness_and_pilot.md)
- **공개 범위·권리·제3자 고지**: [docs/public_beta_scope_and_rights.md](docs/public_beta_scope_and_rights.md) · [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)
- **개발자·내부 검증 문서 (Python 검증기 · R6/R7/R8 아카이브)**: [docs/dev_internal_migration_notes.md](docs/dev_internal_migration_notes.md)
