<h1 align="center">
  <img src="docs/images/frehm-banner.png" width="100%" alt="Frehm — ローカルで動画を編集する CLI">
</h1>

<p align="center">
  <a href="README.md">English</a> ·
  <a href="README.ko.md">한국어</a> ·
  <strong>日本語</strong> ·
  <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <strong>開発者と AI エージェントのためのローカル動画編集 CLI</strong><br>
  JSON で編集し、変更した区間だけを再レンダリング。
</p>

<p align="center">
  v0.1.0-beta.1 · macOS · Linux · <a href="LICENSE">ソース公開</a> ·
  <a href="https://github.com/sunseol/frehm-cli/actions/workflows/ci_frehm_gate.yml">CI</a>
</p>

## インストール

**macOS** · Apple Silicon、macOS 12 以降、Homebrew、Xcode コマンドラインツール

```sh
brew install sunseol/tap/frehm
```

**Ubuntu / Debian** · x86_64 または ARM64、Bash または Zsh、`curl`

```sh
(
  set -o pipefail
  base=https://raw.githubusercontent.com/sunseol/frehm-cli/main
  curl -fsSL "$base/install.sh" | sh -s -- --setup
) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

`--setup` は不足しているツールをインストールし、シェルの PATH を更新します。`sudo` を求められる場合があります。[インストールオプションとアンインストール手順](docs/frehm_quickstart_en.md#install)

<a id="start"></a>

## クイックスタート

**サンプルを試す**には、新しいディレクトリで次のコマンドを実行します。Frehm が映像・字幕・音声をローカルで生成します。

```sh
frehm demo --fast --output-dir ./demo
```

`demo/demo_final.mp4` を再生してください。タイムラインは `demo/project.json` で編集できます。

**自分の動画を使う** · `clip.mov` を手元の MP4 または MOV ファイルのパスに置き換えます。

```sh
frehm start "clip.mov" --text "Seoul at dusk"
```

`frehm-edit/final.mp4` を開くと、冒頭の 5 秒間（5 秒未満なら全編）をフェードと字幕付きで確認できます。実行するたびに新しいフォルダーが作成されます。 [別のシーンを選ぶ・字幕を変更する（英語）](docs/frehm_quickstart_en.md#first-cut)

## Frehm の特長

- **フレーム単位で編集。** クリップのカット、オーバーレイの配置、字幕の表示タイミング、音声ミックスを 1 つの `project.json` で指定できます。
- **変更箇所を確認。** 書き出す前に、1 フレームを PNG で、短い区間を MP4 でプレビューできます。
- **まとめて取り消し。** 1 回のリクエストに含まれる編集はすべて一緒に適用され、1 件でも失敗するとすべて取り消されます。`undo` と `redo` でまとめて取り消しややり直しができます。
- **オフラインで作業。** Rust 製の CLI が FFmpeg を使ってローカルでメディアを処理します。Python は不要です。

<a id="agents"></a>

## AI エージェント向け

**検索 → 編集 → プレビュー → レンダリング** · デモを実行したディレクトリで、シェルを操作できるエージェントに次の指示を渡してください。

```text
demo/project.json の最後の字幕だけを
「See you next Friday!」に変更してください。
frehm query でフレーム 210 の字幕を探し、
ID、テキスト、プロジェクトの rev を確認します。
一致する字幕が 1 件の場合のみ、frehm edit に
--expected-revision <rev> と --response-mode delta を指定。
競合や予期しない変更があれば中断してください。
フレーム 210 をプレビューし、元の MP4 を残したまま
demo/final.mp4 に書き出してください。
```

<details>
<summary>ターミナルで同じ字幕を編集する</summary>

作成直後のデモでは、検索結果は `sub_outro`、リビジョンは `0` です。編集前に両方の値を確認してください。レンダリング前に `demo/check.png` を開いて字幕を確認します。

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

[編集が競合したときに安全に再試行する例](examples/agent_reedit_price.py)も参照してください。外部モデルと共有するテキストやプレビューはエージェント側で選べます。

## パフォーマンス

**レンダリングキャッシュ。** デモは全 250 フレームで、50 フレームずつの 5 区間に分かれています。エンディングの字幕が表示されるのはフレーム 182〜243 なので、再レンダリングが必要なのは最後の 2 区間だけです。

| 上記の設定でレンダリング | 再利用した区間数 | レンダリングした区間数 |
|---|---:|---:|
| 字幕を編集して書き出す | 3 | 2 |
| 出力ファイル名だけを変えて再度書き出す | 5 | 0 |

**エージェントのトークン使用量。** [以前の Python 実装で 12 回の編集を比較した実験（韓国語）](docs/phase5_agent_efficiency_report.md)では、検索対象を絞り、応答を簡潔にすると、トークン使用量が **144,050 から 28,337** に減りました。どちらも会話履歴を含めて `o200k_base` で計測した値です。

## コマンド

| 操作 | コマンド |
|---|---|
| プロジェクトを作成する | `start` · `demo` · `init` |
| メディアを調べ、プロジェクトを検証する | `inspect` · `validate` |
| タイムラインを検索・編集する | `query` · `edit` · `undo` · `redo` |
| プレビュー・書き出しを行う | `preview` · `play` · `render` |
| キャッシュとレンダリングバックエンドを確認する | `cache` · `backends` |

## ドキュメント

[クイックスタート（英語）](docs/frehm_quickstart_en.md) · [韓国語ガイド](docs/frehm_quickstart_ko.md) · [使用例（韓国語）](examples/README.md) · [プロジェクト JSON（韓国語）](docs/frehm_project_format.md) · [トラブルシューティング（韓国語）](docs/public_beta_support_and_rollback.md)

<a id="docker"></a>

<details>
<summary>リポジトリのルートで Docker イメージをビルドする</summary>

```sh
COPYFILE_DISABLE=1 tar --format=ustar -cf - Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md \
  | docker build -t frehm-local:v0.1.0-beta.1 -
```

</details>

## コントリビューションとライセンス

[コントリビューションガイド](CONTRIBUTING.md)と[セキュリティ問題の報告手順](SECURITY.md)をご覧ください。

[Frehm のライセンス](LICENSE)では、制作したメディアを商用利用できます。Frehm 本体を販売する場合、商用製品に組み込む場合、有料サービスとして提供する場合は、別途許可が必要です。[第三者ライセンスに関する告知](THIRD_PARTY_NOTICES.md)もご確認ください。
