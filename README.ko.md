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
  JSON으로 편집하고 바뀐 구간만 다시 렌더링합니다.
</p>

<p align="center">
  v0.1.0-beta.1 · macOS · Linux · <a href="LICENSE">소스 공개 라이선스</a> ·
  <a href="https://github.com/sunseol/frehm-cli/actions/workflows/ci_frehm_gate.yml">CI</a>
</p>

## 설치

**macOS** · Apple Silicon, macOS 12 이상, Homebrew와 Xcode 명령줄 도구

```sh
brew install sunseol/tap/frehm
```

**Ubuntu / Debian** · x86_64 또는 ARM64, Bash 또는 Zsh, `curl`

```sh
(
  set -o pipefail
  base=https://raw.githubusercontent.com/sunseol/frehm-cli/main
  curl -fsSL "$base/install.sh" | sh -s -- --setup
) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

`--setup`은 필요한 도구를 설치하고 셸의 PATH에 Frehm을 추가합니다. 설치 중 `sudo` 권한을 요청할 수 있습니다. [설치 옵션과 제거 방법](docs/frehm_quickstart_ko.md#install)

<a id="start"></a>

## 빠른 시작

**샘플로 시작하기** · 새 폴더에서 아래 명령을 실행하면 Frehm이 영상과 자막, 오디오를 직접 생성합니다.

```sh
frehm demo --fast --output-dir ./demo
```

`demo/demo_final.mp4`를 열어 결과를 확인하세요. 편집을 이어갈 타임라인은 `demo/project.json`에 저장됩니다.

**내 영상으로 시작하기** · `clip.mov`를 내 MP4 또는 MOV 파일 경로로 바꿔 실행하세요.

```sh
frehm start "clip.mov" --text "Seoul at dusk"
```

`frehm-edit/final.mp4`를 열어보세요. 첫 5초에 페이드와 자막이 들어갑니다. 5초보다 짧으면 영상 전체를 사용합니다. 실행할 때마다 새 폴더에 저장합니다. [다른 장면 선택과 자막 수정](docs/frehm_quickstart_ko.md#first-cut)

## Frehm을 쓰는 이유

- **프레임 단위 편집** · `project.json` 하나로 영상을 자르고 오버레이 위치와 자막 타이밍, 오디오 믹스를 조정합니다.
- **원하는 장면만 확인** · 내보내기 전에 한 프레임을 PNG로, 짧은 구간을 MP4로 미리 볼 수 있습니다.
- **편집 일괄 취소** · 한 요청에서 작업 하나라도 실패하면 전체를 되돌립니다. 성공한 편집도 `undo`와 `redo`로 취소하거나 다시 적용할 수 있습니다.
- **오프라인 작업** · Rust로 만든 CLI가 FFmpeg로 영상을 로컬에서 처리합니다. Python 설치는 필요 없습니다.

<a id="agents"></a>

## AI 에이전트로 편집하기

**조회 → 편집 → 미리보기 → 렌더링** · 샘플을 만든 위치에서 터미널을 사용할 수 있는 에이전트에게 아래 요청을 건네세요.

```text
demo/project.json에서 마지막 자막만
“See you next Friday!”로 바꿔 줘.
frehm query로 210번 프레임의 자막을 찾아.
ID와 텍스트, 프로젝트 rev를 확인해.
자막이 하나일 때만 frehm edit을 실행해.
--expected-revision <rev>와 --response-mode delta를 써.
충돌하거나 예상 밖의 변경이 있으면 중단해.
210번 프레임을 미리 보고 demo/final.mp4로 렌더링해.
원본 MP4는 그대로 둬.
```

<details>
<summary>터미널에서 같은 편집 직접 해보기</summary>

새로 만든 샘플의 자막 ID는 `sub_outro`, 프로젝트 리비전은 `0`입니다. 조회 결과가 일치하는지 확인한 뒤 편집하세요. 렌더링 전에 `demo/check.png`를 열어 자막을 확인하세요.

```sh
frehm query demo/project.json --sections clips \
  --track-kind subtitle \
  --frame-range 210:211 --fields id,text --compact-json

frehm edit demo/project.json --expected-revision 0 \
  --response-mode delta \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_outro",
                "text":"See you next Friday!"}]'

frehm preview demo/project.json --frame 210 --scale 1 \
  --output demo/check.png
```

```sh
frehm render demo/project.json --cache-dir demo/cache \
  --chunk-frames 50 --preset veryfast --crf 18 \
  --output demo/final.mp4 --concise
```

</details>

[편집 충돌 시 안전하게 재시도하는 예제](examples/agent_reedit_price.py)를 참고하세요. 외부 모델에 전송하는 텍스트와 미리보기 범위는 에이전트 설정에 따라 달라집니다.

## 성능

**렌더 캐시** · 샘플 영상은 총 250프레임으로, 50프레임씩 다섯 구간으로 나뉩니다. 마지막 자막은 182번부터 243번 프레임에 걸쳐 있어 마지막 두 구간만 다시 렌더링합니다.

| 위 설정으로 렌더링한 결과 | 재사용한 구간 | 새로 렌더링한 구간 |
|---|---:|---:|
| 마지막 자막 수정 후 | 3 | 2 |
| 출력 파일명만 바꿔 다시 실행 | 5 | 0 |

**에이전트 토큰 사용량** · [이전 Python 버전에서 편집 12회를 비교한 결과](docs/phase5_agent_efficiency_report.md), 필요한 정보만 조회하고 응답을 줄이자 토큰 사용량이 **144,050개에서 28,337개로** 줄었습니다. 두 경우 모두 `o200k_base`로 대화 기록까지 포함해 집계했습니다.

## 명령어

| 작업 | 명령어 |
|---|---|
| 프로젝트 만들기 | `start` · `demo` · `init` |
| 미디어 정보 확인과 프로젝트 검증 | `inspect` · `validate` |
| 타임라인 조회와 편집 | `query` · `edit` · `undo` · `redo` |
| 미리보기와 내보내기 | `preview` · `play` · `render` |
| 캐시와 렌더링 백엔드 확인 | `cache` · `backends` |

## 문서

[영어 가이드](docs/frehm_quickstart_en.md) · [한국어 가이드](docs/frehm_quickstart_ko.md) · [예제](examples/README.md) · [프로젝트 JSON](docs/frehm_project_format.md) · [문제 해결](docs/public_beta_support_and_rollback.md)

<a id="docker"></a>

<details>
<summary>저장소 루트에서 Docker 이미지 빌드하기</summary>

```sh
COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md \
  | docker build -t frehm-local:v0.1.0-beta.1 -
```

</details>

## 기여와 라이선스

[기여 가이드](CONTRIBUTING.md) · [보안 문제 제보](SECURITY.md)

[Frehm 라이선스](LICENSE)는 제작한 영상의 상업적 이용을 허용합니다. Frehm 자체를 판매하거나 상용 제품에 포함하거나 유료 서비스로 제공하려면 별도 허가가 필요합니다. [제3자 고지](THIRD_PARTY_NOTICES.md)도 확인하세요.
