<h1 align="center">
  <img src="docs/images/frehm-banner.png" width="100%" alt="Frehm — Local video editing CLI">
</h1>

<p align="center">
  <strong>English</strong> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <strong>A local video editing CLI for developers and AI agents.</strong><br>
  Edit a JSON timeline. Render only the chunks that changed.
</p>

<p align="center">
  v0.1.0-beta.1 · macOS · Linux · <a href="LICENSE">Source available</a> ·
  <a href="https://github.com/sunseol/frehm-cli/actions/workflows/ci_frehm_gate.yml">CI</a>
</p>

## Install

**macOS** · Apple Silicon, macOS 12+, Homebrew and Xcode Command Line Tools

```sh
brew install sunseol/tap/frehm
```

**Ubuntu / Debian** · x86_64 or ARM64, Bash or Zsh with `curl`

```sh
(
  set -o pipefail
  base=https://raw.githubusercontent.com/sunseol/frehm-cli/main
  curl -fsSL "$base/install.sh" | sh -s -- --setup
) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

`--setup` installs missing tools and updates your shell’s PATH. It may ask for `sudo`. [Installation options and removal](docs/frehm_quickstart_en.md#install)

<a id="start"></a>

## Quick start

**Try the sample** in a new directory. Frehm generates the footage, captions and audio locally.

```sh
frehm demo --fast --output-dir ./demo
```

Watch `demo/demo_final.mp4`. The editable timeline is in `demo/project.json`.

**Use your own footage** · Replace `clip.mov` with the path to your MP4 or MOV file.

```sh
frehm start "clip.mov" --text "Seoul at dusk"
```

Open `frehm-edit/final.mp4` to see the first five seconds (or the entire clip if shorter) with fades and a caption. Each run creates a new folder. [Choose another scene or edit the caption](docs/frehm_quickstart_en.md#first-cut)

## Why Frehm?

- **Edit by frame.** Cut clips, position overlays, time captions and mix audio in a single `project.json`.
- **Review a small change.** Preview one frame as a PNG or a short range as an MP4 before exporting.
- **Undo a whole batch.** Edits in one request succeed or roll back together. Use `undo` and `redo` to revisit them.
- **Work offline.** The Rust CLI processes media locally with FFmpeg. It runs without Python.

<a id="agents"></a>

## For AI agents

**Query → Edit → Preview → Render** · Give a shell agent this task from the directory where you ran the demo.

```text
In demo/project.json, change only the closing caption
to “See you next Friday!”
Use frehm query to find the subtitle at frame 210.
Read its ID, text and the project rev. Require one match.
Run frehm edit with --expected-revision <rev> and
--response-mode delta. Stop on conflicts or unexpected edits.
Preview frame 210, then render to demo/final.mp4.
Keep the original MP4.
```

<details>
<summary>Run the same edit in your terminal</summary>

On a fresh demo the query returns `sub_outro` at revision `0`. Check those values before editing. Open `demo/check.png` before you render.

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

See [how to retry a conflicting edit safely](examples/agent_reedit_price.py). Your agent controls which text and previews it shares with an external model.

## Performance

**Render cache.** The demo spans 250 frames in five 50-frame chunks. The closing caption covers frames 182–243, so only the last two chunks need to change.

| Render with the settings above | Reused | Rendered |
|---|---:|---:|
| After the caption edit | 3 | 2 |
| Repeat with a new output filename | 5 | 0 |

**Agent tokens.** In a [12-edit benchmark on the earlier Python implementation (Korean)](docs/phase5_agent_efficiency_report.md), selective queries and compact responses cut token use from **144,050 to 28,337**. Both runs counted conversation history with `o200k_base`.

## Commands

| Task | Commands |
|---|---|
| Create a project | `start` · `demo` · `init` |
| Inspect media and check projects | `inspect` · `validate` |
| Read and edit the timeline | `query` · `edit` · `undo` · `redo` |
| Preview and export | `preview` · `play` · `render` |
| Check the cache and rendering backends | `cache` · `backends` |

## Documentation

[Quick start (English)](docs/frehm_quickstart_en.md) · [한국어 가이드](docs/frehm_quickstart_ko.md) · [Examples (KO)](examples/README.md) · [Project JSON (KO)](docs/frehm_project_format.md) · [Troubleshooting (KO)](docs/public_beta_support_and_rollback.md)

<a id="docker"></a>

<details>
<summary>Build the Docker image from the repository root</summary>

```sh
COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md \
  | docker build -t frehm-local:v0.1.0-beta.1 -
```

</details>

## Contributing & license

Read the [contribution guide](CONTRIBUTING.md) or [report a security issue](SECURITY.md).

The [Frehm license](LICENSE) allows commercial use of the media you create. Selling Frehm, embedding it in a commercial product or offering it as a paid service requires separate permission. See [third-party notices](THIRD_PARTY_NOTICES.md).
