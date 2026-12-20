# 별도 Apple Silicon Mac 설치·첫 편집·복구 시험 절차 (B3 실행 체크리스트)

> **문서 구분**: 본 문서는 **별도 Apple Silicon Mac(2대째 실물 장비)**에서 공개 전 설치·실행·복구 인수 검사를 재현하기 위한 **실행 절차서**입니다.
> - 일반 사용자 공개 안내문: [README.md](../README.md) · [한국어 빠른 시작](frehm_quickstart_ko.md) · [English Quickstart](frehm_quickstart_en.md)
> - 사전 시험 5명 진행자 기록 양식: [public_beta_readiness_and_pilot.md](public_beta_readiness_and_pilot.md#2-소규모-사전-시험-5명-기록-양식---진행자-전용-section-d-5)
> - **전제**: Rust, Python, Git 저장소, `jq`, 관리자(`sudo`) 권한을 가정하지 않습니다. OS 보안 설정(Gatekeeper/SIP)을 임의로 해제하지 않습니다.
> - **실행 규칙**: 새 셸을 열었다면 반드시 **단계 1부터 시작해 체크섬 검증을 통과한 뒤** 다음 단계로 진행하세요. 단계 2는 선택 항목이며 건너뛰고 단계 3으로 이동해도 안전합니다.

---

## 1. 별도 Mac으로 복사할 정확한 공개 배포 파일 5종 (`release_files/`)

내부 검토 보고서(`internal_evidence/`)나 소스 압축본(`source_snapshot/`)은 제외하고 아래 5개 파일만 새 폴더(예: `~/Downloads/frehm-beta-test`)에 둡니다:

1. `frehm-v0.1.0-beta.1-macos-arm64.tar.gz`
2. `frehm-v0.1.0-beta.1-product-showcase.tar.gz`
3. `install.sh` (실행 비트 `+x`가 없어도 `sh ./install.sh`로 동작)
4. `BUILD_MANIFEST.json`
5. `SHA256SUMS`

---

## 2. 시험 순서 (임시 사용자 경로 기준)

### 단계 1) 전용 임시 경로 생성, 후보 식별자·환경 기록 및 설치 전 체크섬 확인 (필수)
```sh
set -eu

# 선택 단계 2를 건너뛰더라도 항상 전용 임시 경로가 준비되도록 필수 단계에서 먼저 생성
TMP_PREFIX="$(mktemp -d "${TMPDIR:-/tmp}/frehm_2nd_mac_XXXXXX")"
if [ -z "${TMP_PREFIX:-}" ] || [ "$TMP_PREFIX" = "/" ] || [ "${TMP_PREFIX#/}" = "$TMP_PREFIX" ] || [ -L "$TMP_PREFIX" ] || [ ! -d "$TMP_PREFIX" ]; then
  echo "ERROR: 유효한 TMP_PREFIX가 없습니다. 단계 1부터 다시 시작하세요." >&2
  exit 1
fi
printf 'TMP_PREFIX=%s\n' "$TMP_PREFIX"

# 후보 식별자 기록 (커밋 SHA + SHA256SUMS 원본 바이트 해시)
grep '"git_commit"' BUILD_MANIFEST.json
shasum -a 256 SHA256SUMS

sw_vers
uname -m
ffmpeg -version | head -n 2

# 하나라도 실패하면 설치를 즉시 중단하고 손상/변조된 파일로 다음 단계에 진입하지 않는다
shasum -a 256 -c SHA256SUMS || { echo "ERROR: 체크섬 불일치 — 설치를 즉시 중단하세요." >&2; exit 1; }
```
- **통과 조건**: 4개 항목 모두 `OK`. 하나라도 불일치하면 즉시 중단합니다.
- **후보 이월 금지 원칙**: `BUILD_MANIFEST.json`의 `git_commit` 또는 `shasum -a 256 SHA256SUMS` 값이 다른 후보(예: 실행 파일 해시가 같더라도 `install.sh`·쇼케이스·매니페스트가 바뀐 후보)의 성공 기록은 절대로 이월하지 않습니다.
- **새 태그·서명·공증으로 파일이 바뀐 경우의 재검증 범위**:
  - **새 태그 / 코드·설치기·예제·문서 변경**: 소스 스냅샷(`git archive`) 재생성, 후보 패키지 재빌드, 패키지 추출 바이너리 전체 CI 게이트(`--release-dir`), 후보 바인딩 3자 검증(`--require-ci-report --check-git-archive`), 별도 Mac 설치·첫 편집·제거 단계 1~5 전체를 다시 수행합니다.
  - **Apple Developer ID 서명·공증으로 바이너리·타르볼·`SHA256SUMS`만 갱신된 경우**: 갱신된 `SHA256SUMS`·`BUILD_MANIFEST.json` 기준으로 서명·공증 검증(`codesign -vv`, `spctl`), 후보 바인딩 CI 게이트·번들 재검증, 그리고 별도 Mac 격리 속성(`com.apple.quarantine`) 하의 단계 1~5(Gatekeeper 통과·설치·첫 편집·제거)를 반드시 재수행합니다.

### 단계 2) 호환되지 않는 FFmpeg / 누락 런타임 진단 확인 (선택 · 건너뛰어도 안전)
```sh
if [ -z "${TMP_PREFIX:-}" ] || [ "$TMP_PREFIX" = "/" ] || [ "${TMP_PREFIX#/}" = "$TMP_PREFIX" ] || [ -L "$TMP_PREFIX" ] || [ ! -d "$TMP_PREFIX" ]; then
  echo "ERROR: 유효한 TMP_PREFIX가 없습니다. 단계 1부터 시작해 체크섬 검증을 통과한 뒤 진행하세요." >&2
  exit 1
fi
mkdir -p "$TMP_PREFIX/home" "$TMP_PREFIX/tmp"

# PATH에서 ffmpeg를 제외한 상태로 설치 시도 -> 기존 설치 변경 없이 즉시 차단 확인
if env -i PATH="/usr/bin:/bin" HOME="$TMP_PREFIX/home" TMPDIR="$TMP_PREFIX/tmp" \
  sh ./install.sh --prefix "$TMP_PREFIX/frehm" \
  --tarball ./frehm-v0.1.0-beta.1-macos-arm64.tar.gz --checksums ./SHA256SUMS; then
  echo "ERROR: FFmpeg 부재 상태에서 설치가 차단되지 않았습니다." >&2
  exit 1
fi
test ! -e "$TMP_PREFIX/frehm"
```
- 호스트 FFmpeg에 `libx264`/`aac`/`h264` 코덱이 없으면 `error[FREHM_INSTALL_E_CODEC_MISSING]`, 호환되지 않는 `libav*` 공유 라이브러리면 `error[FREHM_INSTALL_E_RUNTIME_MISSING]`이 출력되며 `$TMP_PREFIX/frehm`은 생성·변경되지 않습니다.

### 단계 3) 임시 사용자 경로에 설치 및 실행 확인 (필수)
```sh
# 새 셸에서는 반드시 단계 1(체크섬 검증 및 TMP_PREFIX 생성)부터 실행한 뒤 진입해야 합니다.
if [ -z "${TMP_PREFIX:-}" ] || [ "$TMP_PREFIX" = "/" ] || [ "${TMP_PREFIX#/}" = "$TMP_PREFIX" ] || [ -L "$TMP_PREFIX" ] || [ ! -d "$TMP_PREFIX" ]; then
  echo "ERROR: 유효한 TMP_PREFIX가 없습니다. 단계 1부터 시작해 체크섬 검증을 통과한 뒤 진행하세요." >&2
  exit 1
fi
mkdir -p "$TMP_PREFIX/home" "$TMP_PREFIX/tmp"

sh ./install.sh \
  --prefix "$TMP_PREFIX/frehm" \
  --tarball ./frehm-v0.1.0-beta.1-macos-arm64.tar.gz \
  --checksums ./SHA256SUMS

export PATH="$TMP_PREFIX/frehm/bin:$PATH"
frehm --version
frehm backends
shasum -a 256 "$TMP_PREFIX/frehm/bin/frehm"
```
- **통과 조건**:
  - `frehm 0.1.0-beta.1` 출력, `backends`에서 `"ok": true` 확인.
  - 설치된 바이너리 SHA-256이 `BUILD_MANIFEST.json`의 `binary_sha256`과 일치.
  - *(별도 Mac 실물 확인 항목)*: 다운로드 격리 속성(`com.apple.quarantine`) 하에서 Gatekeeper 경고/차단 여부 기록. 보안 설정 해제를 요구하면 패키지 공개를 보류한다.

### 단계 4) 첫 편집 및 출력 영상·오디오·해시 검사 (데모 + 상품 예제)
```sh
if [ -z "${TMP_PREFIX:-}" ] || [ "$TMP_PREFIX" = "/" ] || [ "${TMP_PREFIX#/}" = "$TMP_PREFIX" ] || [ -L "$TMP_PREFIX" ] || [ ! -d "$TMP_PREFIX" ]; then
  echo "ERROR: 유효한 TMP_PREFIX가 없습니다. 단계 1부터 시작해 체크섬 검증을 통과한 뒤 진행하세요." >&2
  exit 1
fi

# A) 내장 데모 (초기 rev=0)
frehm demo --output-dir "$TMP_PREFIX/demo" --fast
frehm validate "$TMP_PREFIX/demo/project.json" --check-assets
frehm query "$TMP_PREFIX/demo/project.json" --sections clips --track-kind subtitle --compact-json
frehm edit "$TMP_PREFIX/demo/project.json" --expected-revision 0 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"특가 29,000원 · 로컬 100% 처리"},{"op":"move_clip","clip_id":"img_badge","dx":12,"dy":0}]'
frehm render "$TMP_PREFIX/demo/project.json" --cache-dir "$TMP_PREFIX/demo/cache" \
  --preset veryfast --crf 18 --chunk-frames 50 --output "$TMP_PREFIX/demo/demo_29000.mp4"

# B) 내려받은 상품 예제 압축본 (초기 rev=3, 항상 query로 확인)
tar -xzf ./frehm-v0.1.0-beta.1-product-showcase.tar.gz -C "$TMP_PREFIX"
SC="$TMP_PREFIX/frehm-v0.1.0-beta.1-product-showcase"
frehm validate "$SC/project.json" --check-assets
frehm query "$SC/project.json" --sections clips --track-kind subtitle --compact-json
frehm edit "$SC/project.json" --expected-revision 3 \
  --commands '[{"op":"edit_subtitle","clip_id":"sub_price","text":"주말특가 19,000원 · 오늘 무료배송"}]'
frehm render "$SC/project.json" --cache-dir "$SC/cache" \
  --preset veryfast --crf 18 --chunk-frames 50 --output "$SC/after_19000.mp4"

# C) 출력 스트림(h264/aac)·길이·해시 검사
ffprobe -v error -show_entries stream=codec_type,codec_name,width,height -show_entries format=duration \
  -of default=noprint_wrappers=1 "$SC/after_19000.mp4"
shasum -a 256 "$TMP_PREFIX/demo/demo_29000.mp4" "$SC/before_39000.mp4" "$SC/after_19000.mp4"
```
- **통과 조건**:
  - `after_19000.mp4`에 `video=h264 (1280x720)`, `audio=aac`, `duration≈10.0s` 확인.
  - `after_19000.mp4` SHA-256이 `before_39000.mp4`와 다름.

### 단계 5) 실패 시 원복 및 안전한 제거 (검증 기록·프로젝트 보존)
```sh
if [ -z "${TMP_PREFIX:-}" ] || [ "$TMP_PREFIX" = "/" ] || [ "${TMP_PREFIX#/}" = "$TMP_PREFIX" ] || [ -L "$TMP_PREFIX" ] || [ ! -d "$TMP_PREFIX" ]; then
  echo "ERROR: 유효한 TMP_PREFIX가 없습니다. 단계 1부터 시작해 체크섬 검증을 통과한 뒤 진행하세요." >&2
  exit 1
fi

# 제거 실행 (Frehm 관리 파일만 삭제)
sh ./install.sh --prefix "$TMP_PREFIX/frehm" --uninstall

# 바이너리는 제거되고 사용자 프로젝트·출력 MP4·검증 기록은 그대로 보존되어야 함
test ! -e "$TMP_PREFIX/frehm/bin/frehm"
test -f "$TMP_PREFIX/demo/project.json"
test -f "$TMP_PREFIX/frehm-v0.1.0-beta.1-product-showcase/project.json"
test -f "$TMP_PREFIX/frehm-v0.1.0-beta.1-product-showcase/after_19000.mp4"

printf '검증 완료 — 산출물과 프로젝트가 보존된 위치: %s\n' "$TMP_PREFIX"
```
- 검증 기록과 결과 프로젝트 보존을 위해 `$TMP_PREFIX`는 자동 삭제하지 않습니다. 기록 수집이 완전히 끝난 뒤 필요할 때만 수동으로 정리하세요.
- 업데이트 후 복구가 필요한 경우 `sh ./install.sh --prefix "$TMP_PREFIX/frehm" --rollback-latest`를 실행해 직전 스냅샷(바이너리·매니페스트·고지문·라이선스)이 일괄 복원되는지 확인합니다.
