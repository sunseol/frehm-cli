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
  <strong>A local video editing CLI for developers and AI agents</strong><br>
  Query the timeline. Edit with JSON. Render only what changed.
</p>

<p align="center">
  <a href="#start">Quick start</a> ·
  <a href="#agents">Agent workflow</a> ·
  <a href="docs/frehm_quickstart_en.md">Full guide</a> ·
  <a href="docs/frehm_project_format.md">JSON reference (KO)</a> ·
  <a href="LICENSE">License</a>
</p>

Frehm stores your cuts, captions, overlays, and audio mix in a local `project.json` file. A script or an AI agent can query a single clip, edit it, and check exactly which frames changed.

**“Change just the closing caption to ‘See you next Friday!’”**

Once the agent knows the clip ID and project revision, the edit takes one command.

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "See you next Friday!"
  }]'
```

Ask for a `delta` response to see which fields changed and which frames need to be rendered again. Here’s an excerpt from the demo.

```json
{
  "revision": 1,
  "changed_clips": [
    { "id": "sub_outro", "change": "modified", "fields": ["text"] }
  ],
  "dirty_frame_ranges": [[182, 244]]
}
```

The caption appears on **frames 182–243**. With 50 frames per chunk, Frehm reuses the first three chunks and renders the last two.

<a id="start"></a>

## Quick start

**v0.1.0-beta.1** · macOS on Apple Silicon · Linux x86_64 and ARM64

Frehm is a Rust CLI with no external Rust crates or Python runtime dependency. It uses FFmpeg for media processing.

**Apple Silicon Mac** · With Homebrew and Xcode Command Line Tools installed, run this command.

```sh
brew install sunseol/tap/frehm
```

**Ubuntu, Debian, or macOS** · Run the installer in Bash or Zsh with `curl`. Linux requires `apt`. On macOS, you’ll need Homebrew and Xcode Command Line Tools.

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --setup) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

On Apple Silicon (macOS 12+) and glibc Linux (x86_64 or ARM64), the [installer](install.sh) links a [prebuilt core](https://github.com/sunseol/homebrew-tap/releases) against your local FFmpeg libraries. Other systems build from source. The `--setup` option installs missing tools and adds Frehm to your shell’s PATH. Linux may prompt for `sudo`. [Installation options and removal](docs/frehm_quickstart_en.md#install)

<details>
<summary><strong>Build from source</strong> · Rust 1.85+, C compiler, pkg-config, FFmpeg</summary>

Start with `rustc` and `cargo`, then install FFmpeg and its development headers.

**macOS** · Requires Homebrew and Xcode Command Line Tools.

```sh
brew install ffmpeg pkg-config
```

**Ubuntu / Debian**

```sh
sudo apt-get install -y ffmpeg pkg-config gcc libc6-dev \
  libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev
```

Clone the repository, build the CLI, and add it to your current shell’s PATH.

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
<summary><strong>Run a separate demo in Docker</strong> · No local Rust toolchain required</summary>

Run these commands from the repository root. The first build needs internet access. The container then runs a caption edit offline and saves the project and both MP4s in `frehm_docker_work/result/project/`.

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

[Continue editing in Docker](docs/frehm_quickstart_en.md) · Before sharing an image, review the [third-party notices](THIRD_PARTY_NOTICES.md) for FFmpeg and other dependencies.

</details>

## Try the closing caption edit

### 1. Find the caption

Use your local `frehm` binary to generate a sample project and prime its render cache. The demo starts with Korean captions. Query the ID and text of the caption visible at frame 210. If `frehm_demo` already exists, use a new directory name in both the `demo` and `cd` commands.

```sh
frehm demo --fast --output-dir ./frehm_demo
cd frehm_demo
frehm query project.json --sections clips --track-kind subtitle \
  --frame-range 210:211 --fields id,text --compact-json
```

### 2. Edit and preview a frame

Use the query’s `rev` for `--expected-revision` and the clip’s `id` for `clip_id`. The values below apply to a fresh demo.

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "See you next Friday!"
  }]'

frehm preview project.json --frame 210 --scale 1 --output check.png
```

Open `check.png` to inspect the result. If you repeat the edit with revision 0, Frehm returns `FREHM_E_REVISION_CONFLICT` and leaves the project untouched. The first edit already moved it to revision 1.

### 3. Render the changed chunks

```sh
frehm render project.json --cache-dir cache --chunk-frames 50 \
  --preset veryfast --crf 18 --output final.mp4 --concise
```

The output file contains all 250 frames. Run the command again with `again.mp4` as the output filename to compare the cache counts.

| Render | Chunks reused (`reused`) | Chunks rendered (`rendered`) |
|---|---:|---:|
| After the caption edit | 3 | 2 |
| Again with no changes | 5 | 0 |

<a id="agents"></a>

## Agent workflow

Give a shell-capable agent the project path, the edit request, and these instructions. Frehm processes media locally. Your agent controls which text or previews it sends to an external model.

```text
1. Use frehm query to read only the relevant tracks and frames.
   Record the clip ID, original value, and project rev.
2. If exactly one clip matches, pass that rev to frehm edit
   with --expected-revision.
3. Use --response-mode delta. Check changed_clips and dirty_frame_ranges.
4. On FREHM_E_REVISION_CONFLICT, query again. Stop if the clip ID
   or original value changed. Never retry a relative move automatically.
5. Check an affected frame with frehm preview, then render to a new file.
```

- **Batch related edits.** Split a clip, change a caption, and adjust the volume in one command array. If any operation fails, the entire edit rolls back. Use `undo` and `redo` to revisit a successful batch.
- **Handle conflicts.** The [Python example](examples/agent_reedit_price.py) retries a text edit only when the same clip still matches and its original text is intact. It avoids repeating relative moves that could shift an overlay twice.
- **Limit tool output.** In a [12-edit benchmark on an earlier implementation (Korean)](docs/phase5_agent_efficiency_report.md), selective queries, deltas, and concise render results reduced the total from 144,050 tokens to 28,337. Both runs included conversation history and used the `o200k_base` tokenizer.

## Try your own footage

From the repository root, give the [editing script](examples/edit_my_video.sh) an MP4 at least four seconds long. It splits the first four seconds into two shots and adds a caption. Replace `""` with the path to a WAV file to mix in background music.

```sh
SUB_TEXT="Seoul at dusk" \
  sh examples/edit_my_video.sh ./my_clip.mp4 "" ./my_frehm_edit
```

Open `my_frehm_edit/my_final.mp4` to watch the result. Keep editing with `project.json` in the same directory.

| Task | Commands |
|---|---|
| Create and check a project | `init` · `demo` · `inspect` · `validate` |
| Read and edit the timeline | `query` · `edit` · `undo` · `redo` |
| Preview, play, and export | `preview` · `play` · `render` |
| Inspect the cache and available backends | `cache` · `backends` |

[Full guide](docs/frehm_quickstart_en.md) · [Examples (KO)](examples/README.md) · [Project JSON v1 (KO)](docs/frehm_project_format.md) · [Troubleshooting and recovery (KO)](docs/public_beta_support_and_rollback.md)

## Beta and license

Frehm includes English and Korean bitmap fonts. Variable frame rate passthrough supports silent MKV output only. See the [Mac beta checklist (Korean)](docs/public_beta_readiness_and_pilot.md) for signing, notarization, and testing on a second Mac.

**Source available.** You can sell, deliver, and monetize the media you create with Frehm, including client work and ads. Selling Frehm or a modified version, embedding it in a commercial product, or offering it as a paid API requires separate permission.

[License](LICENSE) · [Usage guide (KO)](docs/license_ko.md) · [Third-party notices](THIRD_PARTY_NOTICES.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)
