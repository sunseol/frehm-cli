# 개발자·검증자용 내부 전환 및 로컬 아카이브 안내

> 이 문서는 저장소 내부 개발·회귀 검증을 위한 안내입니다. 공개 베타 사용자의 설치·빠른 시작은 [README.md](../README.md) 및 [한국어 빠른 시작](frehm_quickstart_ko.md) / [English Quickstart](frehm_quickstart_en.md)를 참조하세요.

## 1. 분리된 Python 검증기 및 VEB 하네스

단독 Rust 제품 바이너리(`rust/`)는 Python 런타임에 의존하지 않습니다. 기존 Python 구현(`src/frehm/`)과 VEB 벤치마크·검증 하네스(`src/veb/`)는 회귀 검증 용도로 분리 보존되어 있습니다.

```bash
# 새 클론에서 Python 검증 가상환경 구성
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.lock
.venv/bin/pip install -q --no-deps --no-build-isolation .

# 분리된 Python 검증기 CLI (Rust 기본 `frehm`과 혼동하지 않도록 모듈 경로 사용)
.venv/bin/python -m frehm.cli --version
.venv/bin/python -m frehm.cli backends

# Rust 통합·계약·회귀 테스트 (빌드된 Rust 바이너리 지정)
PYTHONPATH=src FREHM_RUST_BIN="$PWD/rust/target/release/frehm" \
  .venv/bin/python -m pytest -q tests/integration/test_rust_*.py
```

> **주의 (`pip install` 덮어쓰기 가능성)**: 루트 `pyproject.toml`의 `[project.scripts]`에 `frehm = "frehm.cli:main"`이 선언되어 있으므로, `.venv` 안에서 `pip install` 또는 `pip install -e .`를 재실행하면 `.venv/bin/frehm`이 Python 진입점으로 덮일 수 있습니다. 제품 테스트에는 항상 `FREHM_RUST_BIN` 또는 사용자 로컬 설치 경로(`$HOME/.local/frehm/bin/frehm`)를 명시적으로 사용하세요.

## 2. 기존 개발 환경 아카이브 (`runs/`, `.gitignore` 제외)

기존 개발 워크스페이스의 `runs/` 아카이브(R6 전환, R7 Review2 전환, R8 Review2 검증 결과)는 `.gitignore` 대상이며 새 `git clone`에는 포함되지 않습니다.

- 현행 R8 최적화 검증 보고서 (수치 목표 4/5 달성, `B01_HD_uncached` 1건 미달 공개): [docs/frehm_r8_optimization_report.md](frehm_r8_optimization_report.md)
- R7 최적화 검증·전환 보고서: [docs/frehm_r7_optimization_report.md](frehm_r7_optimization_report.md)
- 과거 기준판(R6) Python→Rust 전환 보고서: [docs/frehm_rust_migration_report.md](frehm_rust_migration_report.md)
- 기존 보존 Python판 운영·라이선스 매뉴얼: [docs/frehm_operations_and_licensing.md](frehm_operations_and_licensing.md)

기존 로컬 아카이브 검증 스크립트:
```bash
.venv/bin/python scripts/verify_r7_report_consistency.py
.venv/bin/python scripts/verify_r8_report_consistency.py --allow-missed-numeric-targets
```
