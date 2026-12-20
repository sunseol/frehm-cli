# Frehm 독자적 영상 편집 엔진 설계 및 검수 기준 (`docs/frehm_architecture.md`)

## 1. 목적 및 설계 원칙
`frehm`은 AI 에이전트와 개발자가 임의의 로컬 영상·이미지·오디오·자막을 구조화된 JSON 명령과 Python API로 결정적·원자적·스트리밍 방식으로 편집하고 내보낼 수 있는 독자적 영상 편집 엔진(`src/frehm`)입니다.

### 핵심 불변 원칙 (Architectural Invariants)
1. **벤치마크 완전 독립**: `src/frehm` 내부 어디에서도 `veb` 패키지나 벤치마크 플랜·오라클·픽스처를 import하거나 참조하지 않습니다.
2. **FFmpeg 편집 필터 래퍼 금지**: `ffmpeg`/`ffprobe`는 교체 가능한 **미디어 I/O 계층(`src/frehm/media_io.py`)**에서 컨테이너 디먹스/먹스, 코덱 디코드/인코드, 픽셀/샘플 포맷 변환(`rgb24↔yuv420p`, `s16le`)에만 제한적으로 사용합니다. `-vf`, `-af`, `-filter_complex`를 통한 트림·크롭·회전·리사이즈·합성·자막·오디오 믹싱은 일절 사용하지 않습니다.
3. **FFmpeg 비의존 순수 코어**: 시간축(`timebase.py`), 공간 변환(`core/spatial.py`), 픽셀 합성(`core/compositor.py`), 한글/영문 텍스트 렌더러(`core/text.py`), 오디오 믹서(`core/audio.py`), 프로젝트 상태·명령(`model.py`, `commands.py`)은 원시 RGB 프레임/PCM 버퍼만으로 FFmpeg 없이 직접 실행·검증됩니다.
4. **O(1) 스트리밍 메모리**: 전체 영상 파일을 메모리에 적재하지 않고 타임라인 프레임 단위로 스트리밍 합성·인코딩하며, 오디오도 출력 길이 기반 청크 믹싱을 수행합니다.
5. **원자적 안전성**: 배치 편집 실패 시 전체 롤백, `expected_revision` 충돌 차단, 원본 미디어 및 프로젝트 덮어쓰기 보호, `.part` 스테이징 후 `os.replace()` 원자적 발행, 청크 캐시 SHA-256 검증 및 손상 자동 복구.

---

## 2. 모듈 구성 (`src/frehm/`)
| 모듈 | 책임 |
|---|---|
| `errors.py` | 구조화된 JSON 직렬화 예외(`FrehmError`, `FREHM_E_*`) |
| `timebase.py` | 유리수 시각(`Fraction`), CFR/VFR 소스 PTS 기반 프레임 선택, 오디오 샘플 환산 |
| `model.py` + `schema/project_v1.schema.json` | 버전 JSON 프로젝트/타임라인 모델, 안정적 ID, 스키마·의미 검증 |
| `commands.py` | AI 에이전트용 원자적 일괄 편집, 롤백, 리비전 충돌 방지, `undo`/`redo`, 안전한 저장/재로드 |
| `core/spatial.py` | NumPy 기반 회전(0/90/180/270), 크롭, 이중선형/영역축소 리사이즈, `contain`/`cover`/`stretch`/`exact` |
| `core/compositor.py` | z-순서 정렬, 5종 앵커, 키프레임 선형 보간, Porter-Duff RGBA 합성, 페이드/크로스페이드 |
| `core/text.py` + `assets/frehm_hangul_sans_v1.json` | 자체 포함 한글 조합형+영문 텍스트 렌더러(줄바꿈, 좌/중/우 정렬, 크기, 외곽선, 가독성 배경 박스) |
| `core/audio.py` | 다중 트랙 동시 믹싱, dB 게인, 속도 보간, 팬, 페이드 인/아웃, 소프트 리미터 클리핑 방지 |
| `media_io.py` | 교체 가능 I/O 인터페이스(원시 메모리/WAV/PNG 무-FFmpeg 백엔드 + FFmpeg 컨테이너/코덱 백엔드) |
| `cache.py` | 내용 해시(원본/폰트/설정/구간) 기반 지속 청크 캐시, `.meta.json` 무결성 검증, 손상 복구 |
| `engine.py` | `FrehmEngine` 스트리밍 렌더/부분 프리뷰/취소/재시도/원자적 발행/원본 덮어쓰기 보호 |
| `cli.py` | 설치 가능한 `frehm` CLI (`init`, `inspect`, `validate`, `edit`, `undo`, `redo`, `preview`, `render`, `cache`, `demo`) |

---

## 3. 검수 기준 (Acceptance Criteria)
1. **격리·순수 코어**: `src/frehm` 내 `veb` import 0건, FFmpeg 편집 필터(`-vf`/`-af`/`-filter_complex`) 사용 0건, FFmpeg 없이 원시 프레임/PCM 코어 전 기능 단위 테스트 100% 통과.
2. **편집·정확도**: 다중 비디오/이미지/자막/오디오 트랙, CFR/VFR 프레임 선택, 트림/분할/이동/삭제/연결/속도, 4K→9:16 회전·크롭·리사이즈, 10레이어 알파·키프레임·전환, 한글/영문 자막 줄바꿈·정렬·가독성, 원음+BGM 동시 믹싱·클리핑 방지.
3. **에이전트 신뢰성**: JSON 입출력·에러코드, 배치 롤백, 리비전 충돌 방지, `undo`/`redo`·재로드, 국소 수정 캐시 vs 전체 렌더 동등성, 캐시 손상 복구·취소·덮어쓰기 차단.
4. **독립 VEB 검증**: 외부 `veb` 하네스에서 `frehm` 출력을 B01~B12 계약으로 독립 검증하고 FFmpeg 기준선과 비교(차이·한계 명시).
5. **교차 환경 재현**: macOS 및 Linux Docker 격리 설치(`pip install`), 전체 회귀 테스트, CLI/데모 생성, 클린룸 ZIP 체크섬 검증 통과.
