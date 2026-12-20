# Frehm 공개 베타 지원·오류 신고·회수 및 제거 절차

대상 버전: `v0.1.0-beta.1`

---

## 1. 오류 신고 양식 (Bug Report Template)

문제가 발생하면 아래 진단 명령의 출력과 함께 재현 절차를 남겨 주세요. (**개인 영상 파일이나 개인 경로 전문은 포함하지 않아도 됩니다.**)

```bash
frehm --version
frehm backends
ffmpeg -version | head -n 3
sw_vers 2>/dev/null || uname -a
```

### 신고 항목
1. **환경**: OS 버전, CPU 아키텍처(`arm64`/`x86_64`), FFmpeg 버전, 설치 방식(베타 패키지 / 소스 빌드)
2. **실행 명령**: 실패한 정확한 `frehm` 명령 (개인 경로는 `<project>` 등으로 마스킹)
3. **종료 코드 및 오류 코드**: 예) 종료 코드 `1`, `FREHM_E_REVISION_CONFLICT` / `FREHM_E_OVERWRITE_PROTECTED`
4. **기대 결과 vs 실제 결과**
5. **재현 가능 여부**: `frehm demo --fast` 또는 `examples/product_showcase/`에서도 재현되는지 여부

---

## 2. 비공개 보안·취약점 제보 경로

[보안 제보 안내](../SECURITY.md)를 따르세요. 공개 이슈에 비밀 정보나 취약점 재현 자료를 첨부하지 마세요.

- 경로 보호(`FREHM_E_OVERWRITE_PROTECTED`), 로컬 HTTP 미리보기(`127.0.0.1` 루프백·Host/Origin/세션 토큰 검증), 입력 미디어 파싱 크래시 등 보안 관련 제보는 공개 이슈에 올리지 말고 비공개 제보 경로로 전달해 주세요.

---

## 3. 알려진 제약 (`v0.1.0-beta.1`)

1. **글꼴**: 내장 한글/영문 비트맵 글꼴(`frehm_hangul_sans_v1.json`)만 기본 지원하며 일반 TTF/OTF 시스템 폰트는 후속 범위입니다.
2. **VFR 무손실 패스스루**: `--timing-mode vfr_passthrough`는 1ms 정밀도의 무손실 Matroska(`.mkv`, FFV1) 단일 비디오 전용이며 오디오 믹싱(`has_audio=false`)을 지원하지 않습니다.
3. **FFmpeg 런타임**: 호스트에 설치된 FFmpeg/ffprobe 및 호환 `libav*` 공유 라이브러리가 필요합니다(`brew install ffmpeg`).
4. **macOS 서명/공증**: 현재 로컬 베타 후보는 미서명/ad-hoc 상태이며, 외부 공개 배포 전 Apple Developer ID 서명·공증 여부는 소유자 결정 및 별도 macOS 기기 검증 대상입니다.
5. **플랫폼 범위**: 1차 패키지는 macOS Apple Silicon(`arm64`) 대상이며, Linux `x86_64`는 소스 빌드 + 기존 CI 게이트로 유지합니다.

---

## 4. 사용자 복구 및 제거 절차

### 4.1 직전 정상 버전으로 원자적 복구 (업데이트 후 문제 발생 시)
```sh
# 가장 최근 자동 스냅샷으로 전체 상태 복구 (바이너리·매니페스트·고지문 일괄 복원)
sh ./install.sh --prefix "$HOME/.local/frehm" --rollback-latest
"$HOME/.local/frehm/bin/frehm" --version
```

### 4.2 완전 제거 (Frehm 관리 파일만 삭제 · 사용자 프로젝트/무관 파일 보존)
```sh
sh ./install.sh --prefix "$HOME/.local/frehm" --uninstall
```

---

## 5. 릴리스 중단(회수) 운영 절차

공개 후 **원본 손실·개인정보 노출·지원 환경 실행 불가·심각한 오출력** 등 중대 결함이 확인되면 즉시 다음 절차를 수행한다:

1. **배포 중단**: 해당 GitHub Release를 Pre-release/Draft 회수 또는 결함 에셋 제거 후 상단에 **중단 공지**를 게시한다(영향 버전, 결함 증상, 임시 우회 또는 제거 명령 명시).
2. **사용자 안내**:
   - 첫 공개 베타(`v0.1.0-beta.1`)의 경우: `sh ./install.sh --prefix "$HOME/.local/frehm" --uninstall`로 제거 후 수정판 대기 안내.
   - 후속 버전(`v0.1.0-beta.2+`)의 경우: `sh ./install.sh --prefix "$HOME/.local/frehm" --rollback-latest`로 직전 정상판 복귀 안내.
3. **수정판 배포**: 이미 게시된 태그·해시를 덮어쓰지 않고 반드시 새 패치 버전(예: `v0.1.0-beta.2`)으로 회귀 테스트·체크섬·설치 검사를 다시 통과한 뒤 배포한다.
4. **사전 예방 원칙**: 이미 외부에 복제된 소스나 자료는 완전 회수가 불가능하므로, A3 위생 검사(개인정보·비밀정보 0건) 및 라이선스 확정은 반드시 공개 전에 완료한다.
