# Frehm Public Beta Examples

모든 예제는 제3자 미디어를 사용하지 않으며, 설치된 단독 Rust `frehm` 바이너리와 표준 도구(`python3` 표준 라이브러리, POSIX `sh`, `ffmpeg`)만으로 실행됩니다.

| 예제 | 파일 | 목적 |
|---|---|---|
| **대표 상품 영상 (10초 HD)** | [product_showcase/build_product_showcase.py](product_showcase/build_product_showcase.py) | 자체 제작 그래픽·사양 카드·한글 가격 자막·오디오로 `before_39000.mp4` / `after_29000.mp4`와 이동 가능한 `project.json` 생성 |
| **AI 에이전트 가격 재수정** | [agent_reedit_price.py](agent_reedit_price.py) | ID·버전을 하드코딩하지 않고 `frehm query`로 대상 자막을 찾아 `--expected-revision`으로 수정 (충돌 시 원래 대상 ID·원문이 불변일 때만 재시도하며, 타 사용자 수정·매치 변경 시 `FREHM_E_CONCURRENT_TARGET_CHANGED`로 덮어쓰기 차단, 상대 이동 자동 재시도 금지) |
| **내 로컬 MP4 4초 편집** | [edit_my_video.sh](edit_my_video.sh) | 사용자 소유의 MP4를 원본 손상 없이 4초 컷·분할·한글 자막·선택적 BGM 믹싱 후 MP4로 내보내기 |

## 실행 예

```bash
# 1) 대표 상품 예제 생성
python3 examples/product_showcase/build_product_showcase.py --output-dir ./frehm_showcase

# 2) 에이전트 안전 가격 재수정 (39,000원 -> 19,000원)
python3 examples/agent_reedit_price.py ./frehm_showcase/project.json \
  --match "원" \
  --new-text "주말특가 19,000원 · 오늘 무료배송" \
  --cache-dir ./frehm_showcase/cache \
  --output ./frehm_showcase/after_19000.mp4

# 3) 내 로컬 MP4 편집
./examples/edit_my_video.sh /path/to/my_clip.mp4 "" ./my_frehm_edit
```
