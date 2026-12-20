# Frehm Mac 패키지 검증과 사용자 시험

> **후보 식별자 분리, 기술 검증과 공개 판정 구분, 이월 금지 원칙**: 이 문서는 소스 스냅샷에 포함되는 **판정 기준 및 기록 양식**이며, 특정 과거 빌드의 고정 커밋 SHA나 바이너리 해시를 본문에 박아 두지 않는다. 평가 대상 후보의 정확한 `git_commit`, `shasum -a 256 SHA256SUMS` 원본 해시, 바이너리·패키지·쇼케이스 SHA-256, CI 게이트 수치와 후보 바인딩 일치 여부는 **각 빌드별 외부 산출물**(`BUILD_MANIFEST.json`, `SHA256SUMS`, `rust_ci_gate_report.json`, `bundle_verification.json`) 및 `scripts/verify_beta_candidate_bundle.py` 실행 결과와 대조해 판정한다.
> - 소스 공개와 Mac 패키지 배포를 별도로 판단합니다. 패키지 검증기에서 파일과 CI의 일치가 확인되어도 서명·공증, 제3자 배포 조건, 다른 Mac에서의 동작은 별도 확인이 필요합니다.
> - **이월 금지 및 서명 전후 해시 분리**: 실행 파일(`bin/frehm`) SHA-256이 같더라도 `git_commit` 또는 `shasum -a 256 SHA256SUMS`가 다른 후보의 CI·별도 Mac·5인 시험 통과 기록은 **절대 이월하지 않는다**. 미서명 로컬 후보(`developer_id_signed=false`) 해시와 서명·공증 후 해시는 반드시 분리 기록한다.
> - **파일 변경 시 재검증 범위**:
>   - **새 태그·소스·설치기·예제·문서·`LICENSE` 변경**: 전체 후보 재빌드 → 패키지 추출 바이너리 `--release-dir` 전체 CI 게이트 → `--require-ci-report --check-git-archive` 번들 검증 → `.git` 없는 소스 압축본 회귀 → 별도 Mac 및 5인 사전 시험 재수행.
>   - **Apple Developer ID 서명·공증으로 바이너리·아카이브·`SHA256SUMS`만 변경**: 서명·공증 상태 확인(`codesign`/`spctl`) + 서명 후 새 `SHA256SUMS` 기준 `--release-dir` CI 게이트·번들 검증 + 별도 Mac Gatekeeper 설치·첫 편집·제거(단계 1~5) 재수행 (서명 전 미서명 후보 해시의 통과 기록을 서명 후 후보로 이월 금지; 5인 시험 전이면 서명된 최종 패키지로 실시).

- **대상 버전 계열**: `v0.1.0-beta.1` (`0.1.0-beta.1`)
- **Mac 설치판은 검토 중입니다.** 소스 공개에는 [소스와 권리 점검표](public_beta_scope_and_rights.md)를 적용합니다.

### 로컬 후보 재생성 및 전체 검증 표준 명령 (경로 매개변수화)

```sh
# 실행 전 후보 출력 경로·가상환경 Python·(선택) R7 기준 바이너리를 매개변수로 지정
CANDIDATE_DIR="runs/public-beta/v0.1.0-beta.1-rcN"
PY_BIN="${PY_BIN:-python3}"
FINAL_SHA="$(git rev-parse HEAD)"

mkdir -p "$CANDIDATE_DIR/release_files" "$CANDIDATE_DIR/internal_evidence" "$CANDIDATE_DIR/source_snapshot"
python3 scripts/build_beta_release.py --from-git-archive --include-showcase --out-dir "$CANDIDATE_DIR/release_files"
git archive --format=tar.gz --prefix="frehm-v0.1.0-beta.1-source/" -o "$CANDIDATE_DIR/source_snapshot/frehm-v0.1.0-beta.1-source.tar.gz" "$FINAL_SHA"

PKG_TMP="$(mktemp -d)"
tar -xzf "$CANDIDATE_DIR/release_files/frehm-v0.1.0-beta.1-macos-arm64.tar.gz" -C "$PKG_TMP"
PKG_BIN="$PKG_TMP/frehm-v0.1.0-beta.1-macos-arm64/bin/frehm"

CARGO_TARGET_DIR="$PKG_TMP/ci-target" "$PY_BIN" scripts/run_rust_ci_gate.py \
  --rust-bin "$PKG_BIN" --release-dir "$CANDIDATE_DIR/release_files" \
  --baseline ci/perf_quality_baseline.json \
  --report-path "$CANDIDATE_DIR/internal_evidence/rust_ci_gate_report.json"

python3 scripts/verify_beta_candidate_bundle.py \
  --release-dir "$CANDIDATE_DIR/release_files" \
  --ci-report "$CANDIDATE_DIR/internal_evidence/rust_ci_gate_report.json" \
  --require-ci-report --expected-commit "$FINAL_SHA" --source-root . --check-git-archive
```

### 소유자 전용 서명·공증 빌드 절차 (Owner-Only — 일반 빠른 시작과 분리)

> **대상 및 제약**: 이 절차는 **소유자가 본인 Apple Developer ID 인증서 및 사전 등록된 `notarytool` 키체인 프로필을 보유한 Apple Silicon Mac에서만 수동 실행**하는 명시적 opt-in 경로이다. 일반 사용자, 기본 로컬 빌드, 기존 CI, 기본 `workflow_dispatch`에서는 어떤 서명·공증·업로드도 실행되지 않는다.
> - **선행조건**: Darwin `arm64`, 깨끗한 `--from-git-archive` 소스 빌드, 비어 있지 않은 소유자 확정 루트 `LICENSE`, `Developer ID Application: ...` 식별자, 사전 등록된 `notarytool` 키체인 프로필 별칭(비밀값·계정·API 키를 인자나 환경변수로 받지 않음).
> - **실환경 미확인 사항 및 한계**:
>   - Homebrew `libav*` 동적 링크와 Hardened Runtime(`--options runtime`) 조합의 실제 실행 호환성은 소유자 실환경 서명 전까지 **미확인** 상태이다(서명 직후 `frehm backends` 실행 실패 시 보안 정책을 완화하거나 임의 entitlement를 추가하지 않고 즉시 중단한다).
>   - 단독 Mach-O CLI 바이너리와 ZIP 아카이브에는 `stapler` 적용이 불가하므로(`stapled=false`), 별도 물리 Apple Silicon Mac에서의 격리 속성(`com.apple.quarantine`) 하 Gatekeeper 통과 여부는 반드시 별도 확인한다.
>   - **신규 후보 원칙**: 소유자 서명·공증 빌드는 바이너리 및 `SHA256SUMS` 해시가 미서명 로컬·워크플로 빌드와 달라지는 **별도 후보**이므로, 이전 미서명 후보나 워크플로의 CI·검증 근거를 절대 재사용하지 않고 아래 새 후보 기준으로 전체 CI 게이트(`--release-dir`), 번들 검증(`--require-ci-report --require-license --check-git-archive`), 별도 Mac 단계 1~5를 다시 수행한다.
> - **참고 Apple 공식 문서**:
>   - https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution
>   - https://developer.apple.com/documentation/security/customizing-the-notarization-workflow
>   - https://developer.apple.com/documentation/Security/resolving-common-notarization-issues

```sh
# [소유자 전용 — 임시 별칭 예시] 실제 서명 및 Apple 공증 서버 제출이 발생함
SIGNED_DIR="runs/public-beta/v0.1.0-beta.1-signed-rcN"
python3 scripts/build_beta_release.py \
  --from-git-archive \
  --include-showcase \
  --owner-sign-and-notarize \
  --codesign-identity "Developer ID Application: <OWNER_PLACEHOLDER>" \
  --notary-keychain-profile "<OWNER_NOTARY_KEYCHAIN_PROFILE>" \
  --notary-timeout 30m \
  --out-dir "$SIGNED_DIR/release_files"

# 이후 위 새 SIGNED_DIR의 최종 서명 바이너리 기준으로 run_rust_ci_gate.py (--release-dir),
# verify_beta_candidate_bundle.py (--require-ci-report --require-license --check-git-archive),
# 및 별도 Apple Silicon Mac(docs/public_beta_second_mac_rehearsal.md) 검증을 새로 수행한다.
```

---

## 1. 공개 전 검증 판정표 (Section D & E)

> 별도 기기·외부 참여자·서명·원격 실행·소유자 결정이 필요한 항목은 **미검증** 또는 **소유자 미결**로 유지하며 절대 통과 처리하지 않는다.

| 구분 | 항목 | 기본 상태 | 검증 기준 및 외부 근거 위치 |
|---|---|---|---|
| **A1** | 후보 소스 통일·버전 정합 (`0.1.0-beta.1`) | 신규 저장소 기준 | 공개용 `main` 커밋에서 빌드해 `Cargo.toml`, `Cargo.lock`, `frehm --version`, 패키지명과 `BUILD_MANIFEST.json`의 일치 여부 확인 |
| **A2** | 권리·출처 및 루트 라이선스 | 이용 조건 작성, 배포 검토 필요 | [소스와 권리](public_beta_scope_and_rights.md) |
| **A3** | 개인 경로·비밀정보·세션 ID 검사 | 별도 소스 스냅샷 | 기존 개발 이력은 비공개로 보존. 신규 저장소 이력과 소스 압축 파일은 `tests/unit/test_public_beta_hygiene.py` 및 별도 이력 검사로, 배포 파일은 `scripts/verify_beta_candidate_bundle.py`로 확인 |
| **B1** | `FREHM_DISABLE_LIBAV=1` 및 `libav*` 누락 진단 | **자동 검증** | `tests/integration/test_rust_beta_build_diagnostics.py` (조기 오류 코드 `FREHM_BUILD_E_*` 및 macOS/Ubuntu 해결 명령) |
| **B2** | 버전 고정 macOS arm64 패키지·체크섬·tar 정규화 | **서명 미검증** | `scripts/build_beta_release.py --from-git-archive --include-showcase` + `scripts/verify_beta_candidate_bundle.py` (3자 해시 일치, 중복 0, 정규화 헤더, `.lock`/캐시 0). **미검증**: Apple Developer ID 서명·공증(`notarized=false`) |
| **B3** | 격리 설치·업데이트·충돌 보호·전체 상태 롤백·제거 | **별도 Mac 미검증** | `tests/integration/test_rust_beta_install_and_packaging.py` + `tests/integration/test_rust_beta_download_only_e2e.py` + [public_beta_second_mac_rehearsal.md](public_beta_second_mac_rehearsal.md) 로컬 리허설. **미검증**: 실물 2대째 Apple Silicon Mac 설치·Gatekeeper |
| **C1~C3** | 한·영 빠른 시작, 10초 대표 상품 예제, 에이전트·내 영상 예제 | **자동 검증** | `tests/integration/test_rust_beta_workflows_and_recovery.py` (타 사용자 동시 편집 유실 차단 `FREHM_E_CONCURRENT_TARGET_CHANGED` 포함), `test_rust_beta_download_only_e2e.py` |
| **D-1** | 정적 검사·회귀·CI 게이트 v3·R7 대조 | **Linux 원격 CI 미검증** | 패키지 동일 `bin/frehm`의 `scripts/run_rust_ci_gate.py` (`gate_passed=true`, 위반 `0`건, 별도 `CARGO_TARGET_DIR`, `FREHM_R7_REF_BIN` 대조) → `bundle_verification.json`. **미검증**: 원격 GitHub Actions Linux `x86_64` 실행 |
| **D-3~D-4** | 반복 편집 5단계·오류와 복구 | **자동 검증** | 일반 경로·공백/한글 경로 반복 편집, 덮어쓰기·유실 미디어·손상 캐시·로컬 HTTP 보안 (`test_rust_stage4_cache_preview_demo.py`, `test_rust_beta_workflows_and_recovery.py`) |
| **D-5** | 소규모 사전 시험 (처음 쓰는 5명) | **미검증** | 외부 참여자 모집·실행 필요. 아래 §2 진행자용 양식 사용 |
| **D-6 & E** | 오류 신고·비공개 보안 제보·중단·회수 절차 | **보안 연락처 미결** | [public_beta_support_and_rollback.md](public_beta_support_and_rollback.md) + 로컬 임시 복제본 중단·격리·복구·제거 리허설 완료. **소유자 설정 필요**: GitHub Security Advisories / 보안 연락처 확정 |
| **F** | 첫 10명 14일 제품 가설 검증 | **미검증 (공개 후 수행)** | 공개 후 14일간 관찰 대상. 아래 §3 개인정보 비수집 양식 사용 |

### 소유자 결정 필요 항목별 검토 증거 요약

| 소유자 결정 항목 | 검토에 필요한 증거 위치 |
|---|---|
| 1. 코드 이용 조건과 FFmpeg 배포 방식 검토 | [라이선스](../LICENSE) · [고지](../THIRD_PARTY_NOTICES.md) |
| 2. 신규 저장소 `main`과 공개용 소스 스냅샷 일치 확인 | `source_snapshot/frehm-v0.1.0-beta.1-source.tar.gz`, `SOURCE_SHA256SUMS`, `gitless_archive_pytest.log` |
| 3. Apple Developer ID 서명·공증 및 별도 Mac 검증 | `BUILD_MANIFEST.json` (`codesign`), [public_beta_second_mac_rehearsal.md](public_beta_second_mac_rehearsal.md) |
| 4. 원격 CI 및 수동 승인 릴리스 실행 | [.github/workflows/ci_frehm_gate.yml](../.github/workflows/ci_frehm_gate.yml), [.github/workflows/beta_release_draft.yml](../.github/workflows/beta_release_draft.yml) |
| 5. 보안 제보 연락처 및 사전 시험(5명) 개시 | [public_beta_support_and_rollback.md](public_beta_support_and_rollback.md), 아래 §2 양식 |

---

## 2. 소규모 사전 시험 5명 기록 양식 — 진행자 전용 (Section D-5)

> **문서 구분**: 사용자에게는 공개용 [README.md](../README.md) 및 [한국어 빠른 시작](frehm_quickstart_ko.md) / [English Quickstart](frehm_quickstart_en.md)와 배포 파일 5종만 전달한다. 아래 양식은 **사전 시험 진행자**가 관찰 결과를 기록하는 내부 양식이다.

- **대상 후보 식별 기록 (이월 금지 — 아래 3개 값이 모두 일치하는 동일 후보에만 결과 귀속)**:
  - **대상 커밋 SHA (`BUILD_MANIFEST.json`의 `git_commit`)**: `________________`
  - **패키지 체크섬 원본 해시 (`shasum -a 256 SHA256SUMS`)**: `________________`
  - **실행 파일 SHA-256 (`BUILD_MANIFEST.json`의 `binary_sha256`)**: `________________`
- **통과 기준**:
  - 5명 중 **4명 이상** 도움 없이 설치 완료 후 **5분 이내** 첫 수정 MP4 완성
  - 5명 중 **3명 이상** **본인 영상**으로 유효한 MP4 내보내기 성공
- **개인정보 원칙**: 참여자의 개인 영상 파일·절대경로·명령 전문은 수집하지 않으며 소요 시간·성공 여부·막힌 단계만 기록한다.

| 참여자 ID | OS / 칩 / FFmpeg 버전 | 다운로드→런타임·CLI 설치 시간 | 설치 중 실패/보안 경고 여부 | 설치 후 첫 수정 MP4 소요 시간 (목표 ≤5분) | 도움 없이 성공 | 본인 영상 내보내기 성공 | 막힌 단계 및 메모 |
|---|---|---|---|---|---|---|---|
| P1 | | | | | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 | |
| P2 | | | | | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 | |
| P3 | | | | | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 | |
| P4 | | | | | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 | |
| P5 | | | | | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 | |

- **시험 대상 후보 식별 재확인 (`git_commit` / `shasum -a 256 SHA256SUMS`)**: `________________` / `________________`
- **집계 결과**: 무도움 5분 첫 수정 `___ / 5` · 본인 영상 내보내기 `___ / 5` · 판정: `[ ] 통과 / [ ] 보류`

---

## 3. 첫 10명 14일 제품 가설 검증 양식 (Section F)

- **대상**: 사전 시험 참여자(P1~P5)를 제외한 공개 후 첫 10명 (설치 실패·중도 이탈도 분모에 포함)
- **수집 범위 (동의 기반, 개인정보 비수집)**: 과제 성공 여부, 소요 시간, 막힌 단계, 재사용 여부·이유만 기록 (개인 영상·경로·명령 전문 수집 금지)
- **재사용 정의**: 단순 재시도와 예제 반복을 제외하고, 첫 사용 다음 날부터 7일 이내에 **본인 영상의 새 버전 또는 새 프로젝트**를 다시 내보낸 경우만 집계

### 3.1 의사결정 목표표

| 관찰 행동 | 제안 목표 | 실측 (14일차) | 미달 시 우선 조치 |
|---|---|---|---|
| 설치 및 첫 수정 결과 저장 | **8 / 10명 이상** | `___ / 10` | 가장 자주 막힌 설치·문서 단계 수정 |
| 본인 영상으로 유효한 MP4 완성 | **6 / 10명 이상** | `___ / 10` | 실패 입력과 자막·오디오·출력 제약 분류 |
| 첫 사용 다음 날~7일 이내 다른 작업으로 재내보내기 | **4 / 10명 이상** | `___ / 10` | 기존 도구 복귀 이유·수작업 시간 확인 및 대표 시나리오 재선정 |

### 3.2 참여자별 관찰 기록표

| 사용자 ID | 동의 여부 | 첫 사용일 | 설치+첫 수정 성공 (시간) | 본인 영상 MP4 성공 | 1~7일 내 본인 영상 재내보내기 | 막힌 단계 / 이탈·복귀 사유 | 반복 요청 기능 (상위 우선순위용) |
|---|---|---|---|---|---|---|---|
| U01 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U02 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U03 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U04 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U05 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U06 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U07 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U08 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U09 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |
| U10 | [ ] | | [ ] 예 / [ ] 아니오 (`__m`) | [ ] 예 / [ ] 아니오 | [ ] 예 / [ ] 아니오 / [ ] 관찰중 | | |

- **14일차 중간 상태**: `[ ] 관찰 중 / [ ] 통과 / [ ] 보완 필요`
- **통과 시 후속 우선순위 검토 대상**: TTF/OTF 폰트 지원, 세로형·일괄 제작 예제, 전용 에이전트 연동, Linux 패키지 배포
