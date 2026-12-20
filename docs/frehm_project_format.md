# Frehm 프로젝트 JSON 명세 및 에이전트 명령 규격 (`docs/frehm_project_format.md`)

## 1. 프로젝트 JSON 형식 (`schema_version: "1.0"`)
```json
{
  "schema_version": "1.0",
  "project_id": "demo-korean-product",
  "revision": 0,
  "canvas": {
    "width": 1280,
    "height": 720,
    "fps_num": 30,
    "fps_den": 1,
    "bg_rgb": [16, 20, 32],
    "sample_rate": 48000,
    "channels": 2
  },
  "assets": {
    "clip_a": { "id": "clip_a", "kind": "video", "path": "./media/intro.mp4" },
    "logo":   { "id": "logo",   "kind": "image", "path": "./media/badge.png" },
    "bgm":    { "id": "bgm",    "kind": "audio", "path": "./media/bgm.wav" }
  },
  "tracks": [
    {
      "id": "v1",
      "kind": "video",
      "z_index": 0,
      "muted": false,
      "clips": [
        {
          "id": "vc1",
          "asset_id": "clip_a",
          "timeline_start": 0,
          "duration": 90,
          "source_in": 0,
          "source_out": 90,
          "speed": 1.0,
          "transform": {
            "rotation_deg": 0,
            "crop": null,
            "resize_mode": "cover",
            "width": 1280,
            "height": 720,
            "x": 0,
            "y": 0,
            "anchor": "top_left",
            "opacity": 1.0
          },
          "keyframes": [],
          "fade_in_frames": 8,
          "fade_out_frames": 8,
          "transition_in": { "type": "none", "duration_frames": 0 },
          "z_index": 0,
          "audio_gain_db": 0.0,
          "audio_muted": false
        }
      ]
    }
  ],
  "history": { "undo_stack": [], "redo_stack": [] }
}
```
- **시각 단위**: 타임라인 위치(`timeline_start`, `duration`)와 소스 구간(`source_in`, `source_out`)은 정수 프레임 인덱스 또는 유리수 초 `[num, den]`를 지원하며 내부에서 `Fraction`으로 정확히 변환됩니다.
- **안정적 ID**: 모든 `asset`, `track`, `clip`은 프로젝트 내 고유 문자열 ID를 가집니다.

## 2. AI 에이전트 일괄 명령 형식 (`frehm edit`)
`frehm edit project.json --expected-revision 0 --commands '[...]'`
- `add_asset`: `{"op":"add_asset","id":"...","kind":"video|image|audio","path":"..."}`
- `add_track`: `{"op":"add_track","id":"...","kind":"video|image|subtitle|audio","z_index":0}`
- `add_clip`: `{"op":"add_clip","track_id":"...","clip":{...}}`
- `update_clip`: `{"op":"update_clip","clip_id":"...","patch":{...}}`
- `move_clip`: `{"op":"move_clip","clip_id":"...","timeline_start":30}` 또는 `{"dx":10,"dy":0}`
- `trim_clip`: `{"op":"trim_clip","clip_id":"...","source_in":15,"source_out":75,"duration":60}`
- `split_clip`: `{"op":"split_clip","clip_id":"...","at_timeline_frame":45,"new_clip_id":"vc1_b"}`
- `delete_clip`: `{"op":"delete_clip","clip_id":"..."}`
- `concat_clips`: `{"op":"concat_clips","track_id":"v1","clip_ids":["vc1","vc2"],"gap_frames":0}`
- `set_speed`: `{"op":"set_speed","clip_id":"...","speed":1.5}`
- `set_transform`: `{"op":"set_transform","clip_id":"...","transform":{...}}`
- `set_keyframes`: `{"op":"set_keyframes","clip_id":"...","keyframes":[...]}`
- `set_fade`: `{"op":"set_fade","clip_id":"...","fade_in_frames":10,"fade_out_frames":10}`
- `set_transition`: `{"op":"set_transition","clip_id":"...","type":"crossfade","duration_frames":12}`
- `add_subtitle` / `edit_subtitle` / `add_image` / `add_audio` / `set_audio_mix` / `set_canvas`

## 3. 구조화된 JSON 응답 및 오류 코드
성공 시 `{"ok": true, "revision": N, ...}`를 출력하고 종료 코드 `0`을 반환합니다. 실패 시 `{"ok": false, "error": {"code": "FREHM_E_...", "message": "...", "details": {...}}}`를 출력하고 `1`(검증/충돌/롤백), `2`(입력/경로 오류), `3`(실행/I/O 오류)를 반환합니다.
