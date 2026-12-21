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
  <strong>面向开发者和 AI 智能体的本地视频剪辑 CLI</strong><br>
  用 JSON 编辑时间线，只重新渲染有改动的片段。
</p>

<p align="center">
  v0.1.0-beta.1 · macOS · Linux · <a href="LICENSE">源码可用</a> ·
  <a href="https://github.com/sunseol/frehm-cli/actions/workflows/ci_frehm_gate.yml">CI</a>
</p>

## 安装

**macOS** · 需要 Apple Silicon、macOS 12 或更高版本、Homebrew 和 Xcode 命令行工具

```sh
brew install sunseol/tap/frehm
```

**Ubuntu / Debian** · 支持 x86_64 或 ARM64，需要 Bash 或 Zsh，并已安装 `curl`

```sh
(
  set -o pipefail
  base=https://raw.githubusercontent.com/sunseol/frehm-cli/main
  curl -fsSL "$base/install.sh" | sh -s -- --setup
) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

`--setup` 会安装缺少的工具，更新 shell 的 PATH。安装时可能需要 `sudo` 权限。[安装选项与卸载方法](docs/frehm_quickstart_en.md#install)

<a id="start"></a>

## 快速开始

**试用示例**时，在新目录中运行以下命令。Frehm 会在本地生成视频素材、字幕和音频。

```sh
frehm demo --fast --output-dir ./demo
```

打开 `demo/demo_final.mp4` 查看成片。要编辑时间线，请打开 `demo/project.json`。

**使用自己的素材** · 将 `clip.mov` 替换为你的 MP4 或 MOV 文件路径。

```sh
frehm start "clip.mov" --text "Seoul at dusk"
```

打开 `frehm-edit/final.mp4` 即可看到带字幕和淡入淡出效果的前五秒。如果素材不足五秒，则保留整段。每次运行都会创建一个新文件夹。 [选择其他片段或修改字幕（英文）](docs/frehm_quickstart_en.md#first-cut)

## 为什么选择 Frehm？

- **按帧剪辑。** 在同一个 `project.json` 文件中裁剪片段、调整叠加层位置、设置字幕起止时间并混音。
- **预览局部改动。** 导出前，可将单帧预览为 PNG 图片，或将一小段预览为 MP4 视频。
- **整批撤销。** 同一请求中的编辑要么全部成功，要么全部回滚。用 `undo` 撤销，用 `redo` 重做。
- **离线工作。** Rust 命令行工具通过 FFmpeg 在本地处理媒体，无需 Python。

<a id="agents"></a>

## 面向 AI 智能体

**查询 → 编辑 → 预览 → 渲染** · 在运行示例的目录中，把下面的任务交给能执行 shell 命令的智能体。

```text
在 demo/project.json 中，只把片尾字幕改为
“See you next Friday!”。
用 frehm query 查找第 210 帧的字幕，
读取 ID、文本和项目修订号 rev。
只有匹配到一条字幕时，才运行 frehm edit，
并指定 --expected-revision <rev> 和 --response-mode delta。
遇到冲突或意外改动就停止。
预览第 210 帧，渲染到 demo/final.mp4，保留原始 MP4。
```

<details>
<summary>在终端中执行相同的编辑</summary>

在刚生成的示例中，查询返回的字幕 ID 为 `sub_outro`，修订号为 `0`。编辑前请核对这两个值。渲染前请打开 `demo/check.png` 查看效果。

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

参见[编辑发生冲突时如何安全重试](examples/agent_reedit_price.py)。智能体可以控制向外部模型发送哪些文本和预览内容。

## 性能

**渲染缓存。** 示例共 250 帧，分为 5 块，每块 50 帧。片尾字幕覆盖第 182 至 243 帧，因此只需重新渲染最后两块。

| 使用上述设置渲染 | 复用块数 | 渲染块数 |
|---|---:|---:|
| 修改字幕后 | 3 | 2 |
| 更换输出文件名后再次渲染 | 5 | 0 |

**智能体的 token 用量。** 在[针对早期 Python 实现的 12 次编辑基准测试（韩文）](docs/phase5_agent_efficiency_report.md)中，按需查询和精简响应将 token 用量从 **144,050 降至 28,337**。两次测试都使用 `o200k_base` 统计用量，并将对话历史计入总数。

## 命令

| 任务 | 命令 |
|---|---|
| 创建项目 | `start` · `demo` · `init` |
| 查看媒体信息、检查项目 | `inspect` · `validate` |
| 读取和编辑时间线 | `query` · `edit` · `undo` · `redo` |
| 预览和导出 | `preview` · `play` · `render` |
| 检查缓存和渲染后端 | `cache` · `backends` |

## 文档

[快速入门（英文）](docs/frehm_quickstart_en.md) · [韩文指南](docs/frehm_quickstart_ko.md) · [示例（韩文）](examples/README.md) · [项目 JSON 格式（韩文）](docs/frehm_project_format.md) · [故障排查（韩文）](docs/public_beta_support_and_rollback.md)

<a id="docker"></a>

<details>
<summary>在仓库根目录构建 Docker 镜像</summary>

```sh
COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md \
  | docker build -t frehm-local:v0.1.0-beta.1 -
```

</details>

## 参与贡献与许可证

请阅读[贡献指南](CONTRIBUTING.md)，或[报告安全问题](SECURITY.md)。

根据 [Frehm 许可证](LICENSE)，你可以将自己创作的媒体作品用于商业用途。销售 Frehm、将其集成到商业产品中或以付费服务形式提供 Frehm，均需另行获得许可。另见[第三方声明](THIRD_PARTY_NOTICES.md)。
