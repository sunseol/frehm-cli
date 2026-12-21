<h1 align="center">
  <img src="docs/images/frehm-banner.png" width="100%" alt="Frehm — 本地视频剪辑命令行工具">
</h1>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <a href="README.ja.md">日本語</a> ·
  <strong>简体中文</strong>
</p>

<p align="center">
  <strong>面向开发者和 AI 智能体的本地视频剪辑命令行工具</strong><br>
  查询时间线，用 JSON 编辑，只渲染有变化的部分。
</p>

<p align="center">
  <a href="#start">快速开始</a> ·
  <a href="#agents">接入智能体</a> ·
  <a href="docs/frehm_project_format.md">JSON 命令规范（韩文）</a> ·
  <a href="docs/frehm_quickstart_en.md">英文快速入门指南</a> ·
  <a href="LICENSE">许可证</a>
</p>

Frehm 将剪辑片段、字幕、叠加层和混音设置保存在同一个 `project.json` 文件中。脚本和 AI 智能体可以只查询需要的片段，用 JSON 命令编辑，再查看有变化的帧。

**“只把片尾字幕改成 ‘See you next Friday!’。”**

智能体查到片尾字幕的 ID 和项目当前的修订号后，就能用一条命令改好字幕。

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "See you next Friday!"
  }]'
```

`delta` 响应会列出改动的字段和受影响的帧范围。以下节选自实际响应。

```json
{
  "revision": 1,
  "changed_clips": [
    { "id": "sub_outro", "change": "modified", "fields": ["text"] }
  ],
  "dirty_frame_ranges": [[182, 244]]
}
```

视频共有 250 帧，片尾字幕出现在**第 182 至 243 帧**。下面的示例将视频按每段 50 帧分成五段，只需重新渲染最后两段。

<a id="start"></a>

## 快速开始

**v0.1.0-beta.1** · Apple Silicon Mac · Linux x86_64 和 ARM64

Frehm 的构建不依赖外部 Rust crate，媒体处理使用 FFmpeg。运行 Frehm 无需 Python。

在已安装 Homebrew 和 Xcode 命令行工具的 **Apple Silicon Mac** 上，运行以下命令即可安装。

```sh
brew install sunseol/tap/frehm
```

在 **Ubuntu、Debian 或其他 Mac** 上，请在 Bash 或 Zsh 中运行以下命令。Linux 需要 `apt`，Mac 需要 Homebrew 和 Xcode 命令行工具。

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --setup) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

在 Apple Silicon Mac（macOS 12 及以上版本）及使用 glibc 的 x86_64 或 ARM64 Linux 上，安装时会将[预编译的核心程序](https://github.com/sunseol/homebrew-tap/releases)与本机的 FFmpeg 链接，无需安装 Rust。在其他环境中，[安装脚本](install.sh)会从源码构建。`--setup` 会将程序路径加入 Bash 或 Zsh 配置中的 PATH，在 Linux 上可能需要 `sudo`。[安装选项与卸载方法（韩文）](docs/frehm_quickstart_ko.md#install) · [英文安装指南](docs/frehm_quickstart_en.md#install)

<details>
<summary><strong>从源码构建</strong> · 需要 Rust 1.85 或更高版本、C 编译器、pkg-config 和 FFmpeg</summary>

准备好 `rustc` 和 `cargo` 后，按操作系统安装 FFmpeg 及其开发头文件。

**macOS** 需要 Xcode 命令行工具和 Homebrew。

```sh
brew install ffmpeg pkg-config
```

**Ubuntu / Debian**

```sh
sudo apt-get install -y ffmpeg pkg-config gcc libc6-dev \
  libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev
```

克隆仓库并构建，然后将生成的可执行文件所在目录加入当前 shell 的 PATH。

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
<summary><strong>使用 Docker 运行</strong> · 适用于本机未安装 Rust 的情况</summary>

在仓库根目录运行以下命令。首次构建需要联网。容器会在断网状态下运行一个独立的字幕编辑示例，并将结果保存到 `frehm_docker_work/result/project/`。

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

[继续用 Docker 编辑（韩文）](docs/frehm_quickstart_ko.md) · 分享镜像前，请查看 [FFmpeg 等第三方组件的分发条款](THIRD_PARTY_NOTICES.md)。

</details>

## 在终端修改片尾字幕

### 1. 找到字幕

使用本机安装的 `frehm` 创建示例项目和缓存，再查询第 210 帧所显示字幕的 ID 和文本。如果 `frehm_demo` 已存在，请换一个新目录名。

```sh
frehm demo --fast --output-dir ./frehm_demo
cd frehm_demo
frehm query project.json --sections clips --track-kind subtitle \
  --frame-range 210:211 --fields id,text --compact-json
```

### 2. 修改字幕并预览一帧

把查询结果中的 `rev` 传给 `--expected-revision`，把目标片段的 `id` 填入 `clip_id`。下面的值适用于刚创建的示例项目。编辑其他项目时，请使用实际查到的值。

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "See you next Friday!"
  }]'

frehm preview project.json --frame 210 --scale 1 --output check.png
```

打开 `check.png` 检查字幕。此时项目修订号已变为 1，再次运行同一条编辑命令会得到 `FREHM_E_REVISION_CONFLICT`，项目会保持原样。

### 3. 只重新渲染有变化的片段

```sh
frehm render project.json --cache-dir cache --chunk-frames 50 \
  --preset veryfast --crf 18 --output final.mp4 --concise
```

`final.mp4` 包含全部 250 帧。只把输出文件名改为 `again.mp4` 再运行一次，即可对比两次渲染复用的缓存段数。

| 在同一项目上执行的操作 | 复用缓存的段数 `reused` | 重新渲染的段数 `rendered` |
|---|---:|---:|
| 修改片尾字幕后导出 | 3 | 2 |
| 使用相同设置直接再次导出 | 5 | 0 |

<a id="agents"></a>

## 接入 AI 智能体

将项目路径和以下指令交给能执行 shell 命令的智能体。视频剪辑在本机完成，你可以在智能体中选择哪些文本或预览图可以发给外部模型。

```text
1. 用 frehm query 只查询需要的轨道和帧，读取 ID、原值和 rev。
2. 仅当目标唯一时才编辑。运行 frehm edit 时，把查到的 rev 传给 --expected-revision。
3. 使用 --response-mode delta，检查响应中的 changed_clips 和 dirty_frame_ranges。
4. 如果遇到 FREHM_E_REVISION_CONFLICT，重新查询。
   如果目标 ID 或原值已改变，就停止编辑。不要自动重试相对移动操作。
5. 用 frehm preview 检查修改后的帧，再用新的文件名渲染输出。
```

- **批量编辑**：将拆分片段、替换字幕、调整音量等操作放在同一个命令数组中提交。只要有一项失败，整批编辑就会取消。成功后可用 `undo` 撤销整批操作，也可用 `redo` 重新应用。
- **冲突重试**：[Python 示例](examples/agent_reedit_price.py)仅在目标字幕的 ID 和原文都未改变时重试文本编辑。为避免重复移动，不会自动重试相对位移操作。
- **工具响应大小**：在一项包含 [12 次编辑的对比实验（韩文）](docs/phase5_agent_efficiency_report.md)中，每次接收完整响应累计消耗了 144,050 个 token。改为按需查询、只接收变更内容并精简渲染结果后，累计消耗为 28,337 个 token。数据来自早期实现，使用 `o200k_base` 计数，包含对话历史。

## 编辑自己的视频

在仓库根目录运行以下命令，将一段至少 4 秒的 MP4 交给[编辑脚本](examples/edit_my_video.sh)。脚本会截取前 4 秒，分成两个片段并添加字幕。要混入背景音乐，请把 `""` 换成 WAV 文件路径。

```sh
SUB_TEXT="Seoul at dusk" \
  sh examples/edit_my_video.sh ./my_clip.mp4 "" ./my_frehm_edit
```

成片保存在 `my_frehm_edit/my_final.mp4`。要继续编辑，请使用同一目录下的 `project.json`。

| 操作 | 命令 |
|---|---|
| 创建和检查项目 | `init` · `demo` · `inspect` · `validate` |
| 查询和编辑时间线 | `query` · `edit` · `undo` · `redo` |
| 检查帧、播放和导出 | `preview` · `play` · `render` |
| 管理缓存和运行环境 | `cache` · `backends` |

[韩文指南](docs/frehm_quickstart_ko.md) · [自动化示例（韩文说明）](examples/README.md) · [项目 JSON v1 规范（韩文）](docs/frehm_project_format.md) · [问题报告与恢复（韩文）](docs/public_beta_support_and_rollback.md)

## 测试版与许可证

Frehm 内置支持韩文和英文的点阵字体。保留可变帧率的模式仅支持无音轨的 MKV。Mac 安装包的签名、公证及独立设备验证情况见[测试版验证记录（韩文）](docs/public_beta_readiness_and_pilot.md)。

**源码可用（Source available）**。你可以销售用 Frehm 制作的视频、向付费客户交付成片，也可以将视频用于广告或其他变现用途。销售 Frehm 软件本身或其修改版、将其集成到商业应用或通过付费 API 提供其功能，均须另行获得许可。

[使用范围（韩文）](docs/license_ko.md) · [许可证](LICENSE) · [第三方声明](THIRD_PARTY_NOTICES.md) · [贡献指南](CONTRIBUTING.md) · [安全问题报告](SECURITY.md)
