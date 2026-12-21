<h1 align="center">
  <img src="docs/images/frehm-banner.png" width="100%" alt="Frehm — 로컬 영상 편집 CLI">
</h1>

<p align="center">
  <a href="README.md">English</a> ·
  <strong>한국어</strong> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <strong>개발자와 AI 에이전트를 위한 로컬 영상 편집 CLI</strong><br>
  Query the timeline. Edit with JSON. Render only what changed.
</p>

<p align="center">
  <a href="#start">빠른 시작</a> ·
  <a href="#agents">에이전트 연동</a> ·
  <a href="docs/frehm_project_format.md">JSON 명령 규격</a> ·
  <a href="docs/frehm_quickstart_en.md">English Quickstart</a> ·
  <a href="LICENSE">License</a>
</p>

Frehm은 컷, 자막, 오버레이, 오디오 믹스를 하나의 `project.json`에 저장합니다. 스크립트와 AI 에이전트는 필요한 클립만 조회하고, JSON 명령으로 편집한 뒤, 바뀐 프레임을 확인할 수 있습니다.

**“엔딩 자막만 ‘다음 편은 금요일에 만나요’로 바꿔 줘.”**

에이전트가 엔딩 자막의 ID와 현재 버전을 조회하면, 다음 명령 하나로 수정할 수 있습니다.

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "다음 편은 금요일에 만나요"
  }]'
```

`delta` 응답에서 바뀐 필드와 프레임 범위를 바로 읽을 수 있습니다. 아래는 실제 응답의 일부입니다.

```json
{
  "revision": 1,
  "changed_clips": [
    { "id": "sub_outro", "change": "modified", "fields": ["text"] }
  ],
  "dirty_frame_ranges": [[182, 244]]
}
```

엔딩 자막은 전체 250프레임 중 **182~243번**에 표시됩니다. 아래 예제에서는 50프레임씩 나눈 다섯 구간 중 마지막 두 구간만 다시 렌더링합니다.

<a id="start"></a>

## 빠른 시작

**v0.1.0-beta.1** · macOS Apple Silicon · Linux x86_64 및 ARM64

Frehm은 외부 Rust 크레이트 없이 빌드되며, 미디어 처리에는 FFmpeg를 사용합니다. Python 런타임은 필요 없습니다.

**Apple Silicon Mac**에서 Homebrew와 Xcode 명령줄 도구를 사용한다면 아래 한 줄로 설치하세요.

```sh
brew install sunseol/tap/frehm
```

**Ubuntu·Debian 또는 다른 Mac**에서는 Bash나 Zsh에서 다음 명령을 실행하세요. Linux는 `apt`, Mac은 Homebrew와 Xcode 명령줄 도구가 필요합니다.

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --setup) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

Apple Silicon(macOS 12 이상)과 Linux(glibc 기반 x86_64·ARM64)에서는 Rust 설치 없이 [미리 빌드한 코어](https://github.com/sunseol/homebrew-tap/releases)를 로컬 FFmpeg와 연결합니다. 그 외 환경에서는 [설치 스크립트](install.sh)가 소스에서 빌드합니다. `--setup`은 Bash·Zsh 설정에 PATH를 추가하며 Linux에서는 `sudo`가 필요할 수 있습니다. [설치 옵션과 제거 방법](docs/frehm_quickstart_ko.md#install) · [English installation guide](docs/frehm_quickstart_en.md#install)

<details>
<summary><strong>저장소에서 직접 빌드하기</strong> · Rust 1.85 이상, C 컴파일러, pkg-config, FFmpeg</summary>

`rustc`와 `cargo`를 준비한 뒤 운영체제에 맞게 FFmpeg와 개발 헤더를 설치하세요.

**macOS** · Xcode 명령줄 도구와 Homebrew가 필요합니다.

```sh
brew install ffmpeg pkg-config
```

**Ubuntu / Debian**

```sh
sudo apt-get install -y ffmpeg pkg-config gcc libc6-dev \
  libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev
```

저장소를 복제하고 현재 셸에서 빌드한 실행 파일을 사용합니다.

```sh
git clone https://github.com/sunseol/frehm-cli.git
cd frehm-cli
(cd rust && cargo build --release --locked --workspace)
export PATH="$PWD/rust/target/release:$PATH"
frehm --version
```

</details>

<a id="docker"></a>

<details>
<summary><strong>Docker로 실행하기</strong> · 로컬에 Rust가 없는 경우</summary>

저장소 루트에서 실행하세요. 첫 빌드에는 인터넷 연결이 필요합니다. 컨테이너는 네트워크를 끈 상태에서 별도의 자막 편집 예제를 실행하고 `frehm_docker_work/result/project/`에 저장합니다.

```sh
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

[Docker로 편집 이어가기](docs/frehm_quickstart_ko.md) · 이미지를 공유하기 전에 [FFmpeg 등 제3자 배포 조건](THIRD_PARTY_NOTICES.md)을 확인하세요.

</details>

## 터미널에서 엔딩 자막 바꿔 보기

### 1. 자막 찾기

로컬에 설치한 `frehm`으로 예제 프로젝트와 캐시를 만듭니다. 210번 프레임에 보이는 자막의 ID와 문구를 조회하세요. 이미 `frehm_demo`가 있다면 새 폴더 이름을 쓰세요.

```sh
frehm demo --fast --output-dir ./frehm_demo
cd frehm_demo
frehm query project.json --sections clips --track-kind subtitle \
  --frame-range 210:211 --fields id,text --compact-json
```

### 2. 자막 수정하고 한 프레임 확인하기

조회 결과의 `rev`를 `--expected-revision`에, 대상 클립의 `id`를 `clip_id`에 넣습니다. 아래 값은 새 데모 기준입니다. 다른 프로젝트에서는 조회한 값을 사용하세요.

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "다음 편은 금요일에 만나요"
  }]'

frehm preview project.json --frame 210 --scale 1 --output check.png
```

`check.png`를 열어 자막을 확인하세요. 같은 편집 명령을 한 번 더 실행하면 버전이 이미 1이므로 Frehm은 `FREHM_E_REVISION_CONFLICT`를 반환하고 프로젝트를 그대로 둡니다.

### 3. 바뀐 구간만 다시 렌더링하기

```sh
frehm render project.json --cache-dir cache --chunk-frames 50 \
  --preset veryfast --crf 18 --output final.mp4 --concise
```

`final.mp4`에는 250프레임이 모두 들어갑니다. 출력 파일명만 `again.mp4`로 바꿔 한 번 더 실행하면 캐시 재사용 횟수를 비교할 수 있습니다.

| 같은 프로젝트에서 실행한 작업 | 캐시 재사용 `reused` | 다시 렌더링 `rendered` |
|---|---:|---:|
| 엔딩 자막 수정 후 출력 | 3 | 2 |
| 같은 설정으로 변경 없이 다시 출력 | 5 | 0 |

<a id="agents"></a>

## AI 에이전트에 연결하기

셸을 실행할 수 있는 에이전트에 프로젝트 경로와 아래 지침을 전달하세요. 영상 편집은 로컬에서 실행됩니다. 외부 모델에 전달할 텍스트나 미리보기는 에이전트에서 선택하세요.

```text
1. frehm query로 필요한 트랙과 프레임만 조회해 ID, 원래 값, rev를 읽는다.
2. 대상이 하나일 때만 frehm edit --expected-revision에 조회한 rev를 넘긴다.
3. --response-mode delta로 changed_clips와 dirty_frame_ranges를 확인한다.
4. FREHM_E_REVISION_CONFLICT가 나오면 다시 조회한다.
   대상 ID나 원래 값이 바뀌었다면 멈춘다. 상대 이동은 자동 재시도하지 않는다.
5. frehm preview로 수정한 프레임을 확인한 뒤 새 파일명으로 렌더링한다.
```

- **여러 변경을 한 번에** — 컷 분할, 자막 교체, 볼륨 조절을 한 명령 배열로 보내세요. 하나라도 실패하면 전체 편집이 취소됩니다. 성공한 묶음은 `undo`와 `redo`로 되돌리거나 다시 적용할 수 있습니다.
- **충돌 시 재시도** — [Python 예제](examples/agent_reedit_price.py)는 대상 자막의 ID와 원문이 그대로일 때만 텍스트 수정을 재시도합니다. 상대 좌표 이동은 중복 적용을 피하기 위해 자동으로 반복하지 않습니다.
- **도구 응답 크기** — [12회 편집 비교 실험](docs/phase5_agent_efficiency_report.md)에서 전체 응답을 받던 방식의 누적 토큰은 144,050개였습니다. 선택 조회와 변경분 응답, 간결한 렌더 결과를 조합하면 28,337개였습니다. 이전 구현에서 대화 이력을 포함해 `o200k_base`로 측정한 수치입니다.

## 내 영상으로 시작하기

저장소의 [편집 스크립트](examples/edit_my_video.sh)에 4초 이상의 MP4를 지정하세요. 아래 명령은 저장소 루트에서 실행합니다. 원본의 첫 4초를 잘라 두 컷으로 나누고 자막을 입힙니다. 배경음악을 섞으려면 `""` 자리에 WAV 경로를 넣으세요.

```sh
SUB_TEXT="Seoul at dusk" \
  sh examples/edit_my_video.sh ./my_clip.mp4 "" ./my_frehm_edit
```

결과는 `my_frehm_edit/my_final.mp4`입니다. 다음 편집은 같은 폴더의 `project.json`에서 이어가세요.

| 작업 | 명령 |
|---|---|
| 프로젝트 준비와 검사 | `init` · `demo` · `inspect` · `validate` |
| 타임라인 조회와 편집 | `query` · `edit` · `undo` · `redo` |
| 프레임 확인, 재생, 내보내기 | `preview` · `play` · `render` |
| 캐시와 실행 환경 관리 | `cache` · `backends` |

[한국어 가이드](docs/frehm_quickstart_ko.md) · [자동화 예제](examples/README.md) · [프로젝트 JSON v1](docs/frehm_project_format.md) · [문제 신고와 복구](docs/public_beta_support_and_rollback.md)

## 베타와 라이선스

한글·영문 비트맵 글꼴을 내장합니다. 가변 프레임 레이트를 유지하는 모드는 오디오 없는 MKV만 지원합니다. Mac 설치 패키지의 서명·공증과 별도 기기 검증은 [베타 검증 현황](docs/public_beta_readiness_and_pilot.md)에서 확인하세요.

**Source available** · Frehm으로 만든 영상은 판매, 유료 납품, 광고 및 수익화에 사용할 수 있습니다. Frehm이나 수정판 자체를 판매하거나 상용 앱·유료 API에 넣으려면 별도 허락이 필요합니다.

[사용 범위](docs/license_ko.md) · [License](LICENSE) · [제3자 고지](THIRD_PARTY_NOTICES.md) · [기여 방법](CONTRIBUTING.md) · [보안 제보](SECURITY.md)
