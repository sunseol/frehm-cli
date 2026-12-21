# Frehm 빠른 시작 가이드 (한국어 · 첫 5분)

[English Quickstart](frehm_quickstart_en.md) · [README](../README.md) · [프로젝트 JSON 규격](frehm_project_format.md)

<a id="install"></a>

## 한 줄로 설치하고 첫 영상 만들기

### Apple Silicon Mac에서 Homebrew로 설치

macOS 12 이상에서 Homebrew와 Xcode 명령줄 도구가 준비되면 아래 한 줄을 실행하세요. [Homebrew 패키지](https://github.com/sunseol/homebrew-tap)가 FFmpeg를 함께 설치합니다.

```sh
brew install sunseol/tap/frehm
```

이제 아래의 [첫 영상 만들기](#first-cut)로 이동하세요. 업데이트는 `brew upgrade sunseol/tap/frehm`, 제거는 `brew uninstall sunseol/tap/frehm`으로 합니다. 기존 설치에서 전환할 때는 `type -a frehm`으로 어떤 버전이 먼저 실행되는지 확인하세요.

### Ubuntu·Debian 또는 Mac에서 스크립트로 설치

Bash 또는 Zsh에서 `curl`을 사용합니다. Ubuntu·Debian은 `apt`, Mac은 Homebrew와 Xcode 명령줄 도구가 필요합니다.

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --setup) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

[설치 스크립트](../install.sh)는 소스와 해당 플랫폼의 [코어 패키지](https://github.com/sunseol/homebrew-tap/releases)를 SHA-256으로 검증합니다. Apple Silicon(macOS 12 이상)과 Linux(glibc 기반 x86_64·ARM64)에서는 Rust 설치 없이 C 컴파일러로 코어를 로컬 FFmpeg와 연결합니다. 그 외 환경에서는 소스에서 빌드합니다.

- `--setup`은 C 컴파일러와 FFmpeg 개발 도구를 준비하고, 소스 빌드가 필요한 경우에만 Rust 1.85 이상과 Cargo를 준비합니다. Linux에서는 `sudo` 인증이 필요할 수 있습니다.
- 실행 파일은 `~/.local/frehm/bin/frehm`에 설치됩니다. 명령 마지막의 `export`로 지금 열린 터미널에서도 바로 실행할 수 있습니다. 다음 터미널을 위해 Bash 또는 Zsh 설정에 PATH를 한 번 추가합니다. 설정 파일이 심볼릭 링크라면 안내된 PATH를 직접 추가하세요.
- 도구와 셸 설정을 직접 관리한다면 위 명령에서 `--setup`을 `--install`로 바꾸세요. Rust와 Cargo가 이미 있고 전체 소스를 빌드하려면 `--source`를 사용하세요.

<a id="first-cut"></a>

### 첫 영상 만들기

터미널에서 다음 한 단어를 입력하고 Enter를 누르세요.

```sh
frehm
```

1. 내 MP4 또는 MOV 파일 하나를 터미널로 끌어다 놓거나 경로를 붙여넣고 Enter를 누르세요. 파일을 찾지 못했다면 다시 선택할 수 있습니다.
2. 원하는 자막을 입력하고 Enter를 누르세요. 자막을 생략하려면 바로 Enter를 누르세요.
3. 터미널 마지막 줄에 표시된 전체 경로에서 `final.mp4`를 열어 확인하세요. Finder에서는 ⌘⇧G를 누르고 이 경로를 붙여넣습니다.

명령어 목록만 표시되면 위의 설치 방법으로 업데이트하고 `type -a frehm`으로 다른 설치가 먼저 실행되는지 확인하세요.

### 한 번에 파일과 자막 지정하기

위의 단계를 이미 완료했다면 다음 명령은 생략해도 됩니다. 영상이 있는 폴더에서 `여행.mov`를 내 파일명으로 바꾸세요.

```sh
frehm start "여행.mov" --text "여행 첫날"
```

**`frehm-edit/final.mp4`를 열어보세요.** 앞 5초에 짧은 페이드와 자막이 들어갑니다. 영상이 더 짧으면 전체를 사용합니다. 자막 없이 자르려면 `--text "여행 첫날"`을 생략하세요.

- **다른 장면을 고르려면** `frehm start "여행.mov" --start 2.5 --duration 3`을 실행하세요. 2.5초부터 최대 3초를 잘라 새 폴더 `frehm-edit-2`에 저장합니다. 원본과 이전 편집본은 유지됩니다.
- **결과를 찾으려면** 터미널에 표시된 `output_path`를 확인하세요. 현재 작업 폴더에 저장되며 `--output-dir "새 폴더"`로 아직 없는 폴더를 지정할 수도 있습니다.
- **다시 편집하려면** `project.json`과 선택한 구간의 작업용 복사본 `clip.mov`를 함께 보관하세요. `preview.png`는 중간 프레임입니다. 결과는 초당 30프레임, 긴 변 최대 1280픽셀입니다.

첫 명령으로 만든 프로젝트의 자막만 바꾸고 다른 MP4로 저장해 보세요. 첫 프로젝트의 버전은 1입니다.

```sh
frehm edit frehm-edit/project.json --expected-revision 1 --response-mode delta \
  --commands '[{"op":"edit_subtitle","clip_id":"caption","text":"서울의 밤"}]'
frehm render frehm-edit/project.json --output frehm-edit/second.mp4
```

`start`를 찾지 못하면 위의 설치 방법으로 업데이트한 뒤 `frehm start --help`를 확인하세요. 직접 쓸 영상이 없다면 `frehm demo --fast --output-dir ./frehm_demo`로 예제를 만들고 1.2의 자막 조회부터 따라 해 보세요.

### 업데이트와 제거

스크립트로 설치했다면 같은 명령으로 업데이트할 수 있습니다. 설치된 버전과 파일이 일치하면 다시 빌드하지 않습니다. 아래 명령은 스크립트가 관리하는 파일을 제거하며 프로젝트, 백업, 시스템 패키지는 유지합니다.

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --uninstall)
```

제거 후 셸 설정에 남은 `# Frehm CLI` 줄은 비활성 상태가 되며 직접 지워도 됩니다. 아래 경로 1은 별도의 Mac 배포 파일이 있는 경우에만 사용하세요. 경로 2에서는 설치 없이 소스나 Docker로 실행할 수 있습니다.

[사용 범위](license_ko.md) · 제작물의 수익화·판매·유료 납품은 자유입니다. 소프트웨어 자체를 상업적으로 제공할 때는 별도 허락을 받으세요.

---

## 경로 1. Mac 설치 패키지를 받은 경우

릴리스에서 내려받은 파일(`frehm-v0.1.0-beta.1-macos-arm64.tar.gz`, `frehm-v0.1.0-beta.1-product-showcase.tar.gz`, `install.sh`, `BUILD_MANIFEST.json`, `SHA256SUMS`)이 들어 있는 다운로드 폴더에서 아래 명령을 순서대로 실행합니다.

### 1.1 체크섬 확인 및 안전한 설치 (1분)

> **안전 수칙**: 아래 `shasum -a 256 -c SHA256SUMS`에서 항목이 하나라도 실패(`FAILED`)하면 **설치를 즉시 중단**하고 손상·변조된 파일로 다음 단계에 진입하지 마세요.

```sh
# 1) 실행 전 공개 체크섬으로 install.sh와 압축 파일 무결성 확인 (실패 시 즉시 중단)
shasum -a 256 -c SHA256SUMS || { echo "체크섬 검증 실패: 설치를 중단합니다." >&2; exit 1; }

# 2) 필수 FFmpeg 런타임 설치 (이미 있다면 생략)
brew install ffmpeg

# 3) 사용자 로컬 경로 설치 (`sh ./install.sh`는 다운로드 파일에 실행 비트가 없어도 동작)
sh ./install.sh \
  --prefix "$HOME/.local/frehm" \
  --tarball ./frehm-v0.1.0-beta.1-macos-arm64.tar.gz \
  --checksums ./SHA256SUMS

# 4) 현재 셸 PATH 등록 및 확인
export PATH="$HOME/.local/frehm/bin:$PATH"
frehm --version
frehm backends
```

### 1.2 첫 수정 내보내기 — 내장 데모 (`demo --fast`, 2분)

```sh
# 1) 자가 포함 한글 데모 생성 (초기 revision = 0)
frehm demo --output-dir ./frehm_demo --fast
frehm validate ./frehm_demo/project.json --check-assets

# 2) 자막 ID와 현재 revision 조회 (`"rev":0` 확인)
frehm query ./frehm_demo/project.json --sections clips --track-kind subtitle --compact-json

# 3) 가격 자막 수정 + 배지 이동 (원자적 편집, rev 0 -> 1)
frehm edit ./frehm_demo/project.json \
  --expected-revision 0 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"특가 29,000원 · 로컬 100% 처리"},{"op":"move_clip","clip_id":"img_badge","dx":12,"dy":0}]'

# 4) 115번 프레임 PNG 확인 및 청크 캐시 렌더
frehm preview ./frehm_demo/project.json --frame 115 --output ./frehm_demo/check_f115.png
frehm render ./frehm_demo/project.json \
  --cache-dir ./frehm_demo/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./frehm_demo/demo_29000.mp4
```

같은 프로젝트에서 다음 날 가격만 다시 바꾸면 미변경 청크를 재사용합니다:

```sh
# 현재 rev 조회 (`"rev":1` 확인)
frehm query ./frehm_demo/project.json --sections clips --track-kind subtitle --compact-json

# 가격만 19,000원으로 재수정 (배지 위치 보존)
frehm edit ./frehm_demo/project.json \
  --expected-revision 1 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'

frehm render ./frehm_demo/project.json \
  --cache-dir ./frehm_demo/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./frehm_demo/demo_19000.mp4
```

### 1.3 내려받은 대표 상품 예제 압축본 열기·이동·재편집 (1분)

같은 릴리스의 `frehm-v0.1.0-beta.1-product-showcase.tar.gz`에는 수정 전후 MP4(`before_39000.mp4`, `after_29000.mp4`), 시각 점검 프레임([수정 전](images/showcase_before_39000.png) · [수정 후](images/showcase_after_29000.png)), 상대 경로 기반 `project.json`이 함께 들어 있습니다.

```sh
# 1) 상품 예제 압축 해제 및 자산 검증
tar -xzf ./frehm-v0.1.0-beta.1-product-showcase.tar.gz
frehm validate ./frehm-v0.1.0-beta.1-product-showcase/project.json --check-assets

# 2) 현재 자막과 revision 조회
#    주의: 상품 예제 번들은 생성 직후 39,000원 상태로 undo 되어 있어 초기 `"rev"`가 3입니다.
#    (`frehm demo`의 rev 0과 다릅니다 — 항상 `frehm query`의 `"rev"` 값을 사용하세요.)
frehm query ./frehm-v0.1.0-beta.1-product-showcase/project.json --sections clips --track-kind subtitle --compact-json

# 3) 폴더를 다른 위치로 옮겨도 그대로 검증·재편집 가능
cp -R ./frehm-v0.1.0-beta.1-product-showcase ./my_moved_showcase
frehm validate ./my_moved_showcase/project.json --check-assets

frehm edit ./my_moved_showcase/project.json \
  --expected-revision 3 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 오늘 무료배송"}]'

frehm render ./my_moved_showcase/project.json \
  --cache-dir ./my_moved_showcase/cache \
  --preset veryfast --crf 18 --chunk-frames 50 \
  --output ./my_moved_showcase/after_19000.mp4
```

**충돌 및 되돌리기 안전 규칙**:
- 다른 프로세스나 사용자가 이미 프로젝트를 수정해 `--expected-revision`이 어긋나면 종료 코드 `1`과 `FREHM_E_REVISION_CONFLICT`를 반환하며 기존 `project.json`은 바이트 단위로 보존됩니다.
- 충돌 시에는 `frehm query`로 최신 `rev`와 내용을 다시 확인한 뒤 반영하세요. 상대 이동(`move_clip`의 `dx`/`dy`)은 두 번 밀리지 않도록 자동 재시도하지 마세요.
- 언제든 `frehm undo <project.json>` / `frehm redo <project.json>`으로 되돌리거나 다시 적용할 수 있습니다.

### 1.4 내 로컬 MP4 영상 편집 (4초 컷·한글 자막·선택 BGM · Python/`jq`/저장소 불필요)

본인 컴퓨터의 로컬 MP4(4초 이상)와 선택 BGM WAV로 새 프로젝트를 만듭니다. 상품 예제 압축본(`frehm-v0.1.0-beta.1-product-showcase.tar.gz`)에 동봉된 `edit_my_video.sh`를 사용하면 한글·공백·따옴표(`"`)·역슬래시(`\`)가 들어간 파일명, 세로 영상(`360x640`, `1080x1920`), BGM 미지정(`""`, 원본 오디오 유지)을 JSON 수동 이스케이프 없이 안전하게 처리하며 원본 파일은 절대 수정하지 않습니다.

```sh
# 1) 입력 파일 경로와 선택 BGM(없으면 빈 문자열 "") 지정
MY_CLIP='/path/to/신상 "봄" 1편.mp4'
MY_BGM=""
# BGM을 함께 섞으려면: MY_BGM='/path/to/bgm.wav'

# 2) 동봉된 POSIX sh 보조 스크립트로 4초 컷·분할·자막·선택 BGM 내보내기 (출력 폴더는 새 경로 지정)
SUB_TEXT='내가 직접 편집한 로컬 영상' \
  sh ./frehm-v0.1.0-beta.1-product-showcase/edit_my_video.sh \
    "$MY_CLIP" "$MY_BGM" ./my_frehm_edit
```

- **성공 결과**: `./my_frehm_edit/project.json`, `./my_frehm_edit/preview_f30.png`(입력과 동일한 1:1 해상도), `./my_frehm_edit/my_final.mp4`(세로·가로 원본 해상도 유지, H.264/AAC).
- 입력 파일이 없거나 4초 미만이면 오류 코드(`FREHM_EDIT_E_INPUT_MISSING` / `FREHM_EDIT_E_TOO_SHORT`)로 즉시 중단되며, 이미 파일이 있는 출력 폴더에는 덮어쓰지 않고(`FREHM_EDIT_E_OUTPUT_EXISTS`) 기존 파일을 보존합니다.

### 1.5 안전한 제거 및 롤백

```sh
# 직전 버전으로 전체 상태 복구 (바이너리·매니페스트·고지문 일괄 복원)
sh ./install.sh --prefix "$HOME/.local/frehm" --rollback-latest

# 제거 (Frehm 관리 파일만 삭제, 사용자 프로젝트와 무관한 파일은 보존)
sh ./install.sh --prefix "$HOME/.local/frehm" --uninstall
```

---

## 별도 경로: VFR 무손실 패스스루 제약 안내

가변 프레임률(VFR) 원본의 타임스탬프를 무손실로 유지해야 하는 경우에만 아래 별도 경로를 사용하세요:

```sh
frehm render ./vfr_project.json --no-cache --lossless --timing-mode vfr_passthrough --output ./vfr_trimmed.mkv
```

> **주의**: `--timing-mode vfr_passthrough`는 **1ms(`1/1000s`) 정밀도의 무손실 Matroska(`.mkv`, FFV1) 단일 비디오 트랙 전용**이며 **동시 오디오 믹싱을 지원하지 않습니다(`has_audio=false`)**. 오디오 믹싱이나 MP4 출력이 필요하면 기본 `--timing-mode cfr` 모드를 사용하세요.

---

## 경로 2. 소스 압축본 1명령 프리뷰 (개발자 환경 · Git/Python/`jq`/전역 설치 불필요)

서명된 macOS 바이너리 없이도 **소스 압축본(`source_snapshot/frehm-v0.1.0-beta.1-source.tar.gz`)**과 **`SOURCE_SHA256SUMS`**만으로 로컬에서 직접 오프라인 빌드해 두 버전 MP4(`before_39000.mp4`, `after_29000.mp4`)와 재편집 가능한 프로젝트를 만들 수 있습니다.

- **파일 구분 및 로컬 생성**: `source_snapshot/`과 `SOURCE_SHA256SUMS`는 경로 1의 바이너리 배포 파일 5종(`release_files/` + `SHA256SUMS`)과 별도입니다. 실행 파일·예제 자산·두 MP4는 모두 사용자 기기에서 생성됩니다.
- **필수 개발자 환경**: `rustc`/`cargo` (≥ 1.85), C 컴파일러, `pkg-config`, `ffmpeg`/`ffprobe`, FFmpeg `libav*` 개발 헤더 5종(`libavfilter` 불필요). 이미 빌드된 `frehm`이 있다면 `--frehm-bin /path/to/frehm` 지정 시 Rust/Cargo 없이 실행됩니다.
- 소스에서 로컬로 빌드합니다. Mac용 배포 파일은 별도로 검증하고 서명합니다.

```sh
# 1) 소스 체크섬 확인 (Linux: sha256sum -c SOURCE_SHA256SUMS) 및 압축 해제
shasum -a 256 -c SOURCE_SHA256SUMS || { echo "체크섬 검증 실패: 중단합니다." >&2; exit 1; }
tar -xzf ./frehm-v0.1.0-beta.1-source.tar.gz
cd ./frehm-v0.1.0-beta.1-source

# 2) 1명령 오프라인 소스 빌드 및 두 버전 MP4 생성 (기본 경로는 PATH의 구버전 frehm 미사용)
sh ./scripts/source_preview.sh --output-dir ../frehm_source_preview
```

- **성공 결과**: `../frehm_source_preview/project/before_39000.mp4`, `after_29000.mp4`, `project.json`(`rev=1`), `../frehm_source_preview/bin/frehm`.
- **후속 편집 (`rev=1` → `2`, 캐시 재사용)**:
  ```sh
  ../frehm_source_preview/bin/frehm edit ../frehm_source_preview/project/project.json \
    --expected-revision 1 \
    --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'
  ../frehm_source_preview/bin/frehm render ../frehm_source_preview/project/project.json \
    --cache-dir ../frehm_source_preview/project/cache \
    --preset veryfast --crf 18 --chunk-frames 50 \
    --output ../frehm_source_preview/project/after_19000.mp4
  ```

### 대체 경로: 이미 Docker를 쓰는 개발자 (로컬 빌드 전용 · 이미지 미배포)

새로 푼 소스에서 Docker로 빌드하세요. 처음에는 공식 이미지와 Debian 패키지를 받기 위해 네트워크가 필요합니다. [FFmpeg 등의 배포 조건](../THIRD_PARTY_NOTICES.md)을 확인하기 전에는 이미지를 외부에 올리지 마세요.

```sh
# 1) 소스 압축을 푼 루트(frehm-v0.1.0-beta.1-source)에서 필요한 파일만 ustar tar로 전달해 로컬 빌드 (macOS xattr/PaxHeader 방지)
#    (빌드 시 공식 베이스 이미지·Debian 패키지 다운로드를 위한 네트워크 필요; 최종 이미지에는 Git/Rust/Python/소스 없음)
COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md \
  | docker build -t frehm-local:v0.1.0-beta.1 -

# 2) 네트워크 차단·읽기 전용 루트·비root 실행으로 프리뷰 2종 생성 (새 쓰기 가능 폴더를 /work에 마운트; 기존 파일은 보존)
WORK_DIR="$PWD/frehm_docker_work"
mkdir -p "$WORK_DIR"
docker run --rm --network none --read-only --tmpfs /tmp \
  --user "$(id -u):$(id -g)" -v "$WORK_DIR:/work" \
  --entrypoint /bin/sh frehm-local:v0.1.0-beta.1 \
  /usr/local/share/frehm/source_preview.sh \
    --frehm-bin /usr/local/bin/frehm --output-dir /work/result

# 3) 생성된 프로젝트를 기본 CLI 엔트리포인트로 이어서 편집 (rev 1 -> 2)
docker run --rm --network none --read-only --tmpfs /tmp \
  --user "$(id -u):$(id -g)" -v "$WORK_DIR:/work" \
  frehm-local:v0.1.0-beta.1 \
  edit /work/result/project/project.json --expected-revision 1 \
    --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 로컬 100% 처리"}]'
docker run --rm --network none --read-only --tmpfs /tmp \
  --user "$(id -u):$(id -g)" -v "$WORK_DIR:/work" \
  frehm-local:v0.1.0-beta.1 \
  render /work/result/project/project.json --cache-dir /work/result/project/cache \
    --preset veryfast --crf 18 --chunk-frames 50 --output /work/result/project/after_19000.mp4
```

### 소스 저장소 개발자·자동화 보조 스크립트 (선택 · Python 3 필요)

아래 스크립트는 배포 타르볼에 포함되지 않으며, **Git 저장소를 클론한 루트 디렉터리**에서 `python3`(표준 라이브러리 전용)와 설치된 `frehm`으로 실행합니다:

```sh
# 1) 소스에서 직접 빌드 (rustc >= 1.85, C 컴파일러, pkg-config, FFmpeg libav* 개발 헤더 5종 필수)
(cd rust && cargo build --release --locked --workspace)
export PATH="$PWD/rust/target/release:$PATH"

# 2) 대표 상품 예제 10초 영상 및 프로젝트 직접 생성
python3 examples/product_showcase/build_product_showcase.py --output-dir ./frehm_showcase

# 3) AI 에이전트 충돌 안전 재수정 예제 (ID/rev 자동 조회; 충돌 시 대상 ID·원문 불변일 때만 재시도, 타인 수정·상대 이동 덮어쓰기 차단)
python3 examples/agent_reedit_price.py ./frehm_showcase/project.json \
  --match "원" \
  --new-text "주말특가 19,000원 · 오늘 무료배송" \
  --cache-dir ./frehm_showcase/cache \
  --output ./frehm_showcase/after_19000.mp4

# 4) 내 MP4 편집 셸 도우미 (순수 POSIX sh, Python/jq 불필요; 따옴표·세로 영상·빈 BGM 지원)
sh ./examples/edit_my_video.sh /path/to/my_clip.mp4 "" ./my_frehm_edit
```

추가 지원·문제 신고는 [docs/public_beta_support_and_rollback.md](public_beta_support_and_rollback.md), 내부 Python 검증기는 [docs/dev_internal_migration_notes.md](dev_internal_migration_notes.md)를 참조하세요.
