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
  タイムラインを検索し、JSON で編集。変更した区間だけをレンダリング。
</p>

<p align="center">
  <a href="#start">クイックスタート</a> ·
  <a href="#agents">エージェント連携</a> ·
  <a href="docs/frehm_project_format.md">JSON コマンド仕様（韓国語）</a> ·
  <a href="docs/frehm_quickstart_en.md">英語ガイド</a> ·
  <a href="LICENSE">ライセンス</a>
</p>

Frehm はカット、字幕、オーバーレイ、音声ミックスを 1 つの `project.json` に保存します。スクリプトや AI エージェントから、必要なクリップだけを検索し、JSON コマンドで編集して、変更したフレームを確認できます。

**「エンディングの字幕だけ『See you next Friday!』に変えて」**

エージェントが字幕の ID とプロジェクトの現在のリビジョンを取得すれば、次のコマンドで字幕を書き換えられます。

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "See you next Friday!"
  }]'
```

`delta` 応答には、変更したフィールドと影響を受けるフレーム範囲が含まれます。実際の応答から一部を抜粋します。

```json
{
  "revision": 1,
  "changed_clips": [
    { "id": "sub_outro", "change": "modified", "fields": ["text"] }
  ],
  "dirty_frame_ranges": [[182, 244]]
}
```

全 250 フレームのうち、エンディングの字幕が表示されるのは **182〜243 番**です。以下の例では、50 フレームずつに分けた 5 区間のうち、最後の 2 区間だけを再レンダリングします。

<a id="start"></a>

## クイックスタート

**v0.1.0-beta.1** · macOS（Apple Silicon）· Linux（x86_64、ARM64）

Frehm は外部の Rust クレートを使わずにビルドでき、メディア処理には FFmpeg を使います。Python ランタイムは不要です。

**Apple Silicon 搭載の Mac** で Homebrew と Xcode コマンドラインツールを使っている場合は、次の 1 行でインストールできます。

```sh
brew install sunseol/tap/frehm
```

**Ubuntu、Debian、その他の Mac** では、Bash または Zsh で次のコマンドを実行してください。Linux では `apt`、Mac では Homebrew と Xcode コマンドラインツールが必要です。

```sh
(set -o pipefail && curl -fsSL https://raw.githubusercontent.com/sunseol/frehm-cli/main/install.sh | sh -s -- --setup) && export PATH="$HOME/.local/frehm/bin:$PATH"
```

Apple Silicon（macOS 12 以降）と glibc ベースの Linux（x86_64、ARM64）では、[ビルド済みのコア](https://github.com/sunseol/homebrew-tap/releases)をローカルの FFmpeg にリンクするので、Rust のインストールは不要です。それ以外の環境では[インストールスクリプト](install.sh)がソースからビルドします。`--setup` は Bash・Zsh の設定に PATH を追加します。Linux では `sudo` が必要な場合があります。[インストールオプションとアンインストール手順（韓国語）](docs/frehm_quickstart_ko.md#install) · [インストールガイド（英語）](docs/frehm_quickstart_en.md#install)

<details>
<summary><strong>リポジトリからビルドする</strong> · Rust 1.85 以降、C コンパイラ、pkg-config、FFmpeg</summary>

`rustc` と `cargo` を用意し、お使いの OS に合わせて FFmpeg と開発用ヘッダーをインストールしてください。

**macOS** · Xcode コマンドラインツールと Homebrew が必要です。

```sh
brew install ffmpeg pkg-config
```

**Ubuntu / Debian**

```sh
sudo apt-get install -y ffmpeg pkg-config gcc libc6-dev \
  libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev
```

リポジトリをクローンしてビルドし、現在のシェルから実行できるようにします。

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
<summary><strong>Docker で実行する</strong> · ローカルに Rust がない場合</summary>

リポジトリのルートで実行してください。初回のビルドにはインターネット接続が必要です。コンテナはネットワークを無効にした状態で別の字幕編集サンプルを実行し、結果を `frehm_docker_work/result/project/` に保存します。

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

[Docker で編集を続ける（韓国語）](docs/frehm_quickstart_ko.md) · イメージを共有する前に、[FFmpeg などの再配布条件](THIRD_PARTY_NOTICES.md)を確認してください。

</details>

## ターミナルでエンディングの字幕を変える

### 1. 字幕を探す

ローカルにインストールした `frehm` でサンプルプロジェクトとキャッシュを作り、210 番のフレームに表示される字幕の ID とテキストを取得します。`frehm_demo` がすでにある場合は、別のディレクトリ名を使ってください。

```sh
frehm demo --fast --output-dir ./frehm_demo
cd frehm_demo
frehm query project.json --sections clips --track-kind subtitle \
  --frame-range 210:211 --fields id,text --compact-json
```

### 2. 字幕を書き換えて 1 フレーム確認する

検索結果の `rev` を `--expected-revision` に、対象クリップの `id` を `clip_id` に指定します。以下の値は作成直後のデモ用です。別のプロジェクトでは、そのプロジェクトで取得した値を使ってください。

```sh
frehm edit project.json --expected-revision 0 --response-mode delta \
  --commands '[{
    "op": "edit_subtitle",
    "clip_id": "sub_outro",
    "text": "See you next Friday!"
  }]'

frehm preview project.json --frame 210 --scale 1 --output check.png
```

`check.png` を開いて字幕を確認してください。同じ編集コマンドをもう一度実行すると、リビジョンはすでに 1 なので、Frehm は `FREHM_E_REVISION_CONFLICT` を返します。プロジェクトの内容はそのままです。

### 3. 変更した区間だけを再レンダリングする

```sh
frehm render project.json --cache-dir cache --chunk-frames 50 \
  --preset veryfast --crf 18 --output final.mp4 --concise
```

`final.mp4` には全 250 フレームが含まれます。出力ファイル名だけを `again.mp4` に変えてもう一度実行すると、キャッシュを再利用した区間数を比較できます。

| 同じプロジェクトでの操作 | 再利用した区間数 `reused` | 再レンダリングした区間数 `rendered` |
|---|---:|---:|
| エンディングの字幕を編集して出力 | 3 | 2 |
| 同じ設定のまま変更せずに再出力 | 5 | 0 |

<a id="agents"></a>

## AI エージェントと連携する

シェルを実行できるエージェントに、プロジェクトのパスと以下の指示を渡してください。動画の編集はローカルで実行します。外部モデルに渡すテキストやプレビューはエージェント側で選べます。

```text
1. frehm query で必要なトラックとフレームだけを検索し、ID、元の値、rev を取得する。
2. 対象が 1 件のときだけ、取得した rev を frehm edit の --expected-revision に渡す。
3. --response-mode delta を指定し、changed_clips と dirty_frame_ranges を確認する。
4. FREHM_E_REVISION_CONFLICT が返ったら再度検索する。
   対象の ID または元の値が変わっていたら停止する。相対移動は自動で再試行しない。
5. frehm preview で編集したフレームを確認し、新しいファイル名でレンダリングする。
```

- **複数の変更をまとめる** — カットの分割、字幕の置換、音量調整を 1 つのコマンド配列にまとめて渡せます。1 件でも失敗すると、編集全体が取り消されます。成功した編集は `undo` と `redo` でまとめて取り消したり、やり直したりできます。
- **競合時に再試行する** — [Python の例](examples/agent_reedit_price.py)では、対象の字幕の ID と元のテキストが一致する場合だけ、書き換えを再試行します。相対座標での移動は、二重に適用するのを防ぐため自動で繰り返しません。
- **ツールの応答量を抑える** — [12 回の編集を比較した実験（韓国語）](docs/phase5_agent_efficiency_report.md)では、毎回応答をすべて受け取ると累計 144,050 トークンでした。検索対象を絞り、編集の差分と簡潔なレンダリング結果だけを受け取ると、28,337 トークンでした。いずれも以前の実装で、会話履歴を含めて `o200k_base` で計測した値です。

## 自分の動画を編集する

4 秒以上の MP4 を用意し、リポジトリのルートから[編集スクリプト](examples/edit_my_video.sh)を実行してください。動画の冒頭 4 秒を 2 つのカットに分け、字幕を重ねます。BGM をミックスするには、`""` の位置に WAV ファイルのパスを指定してください。

```sh
SUB_TEXT="Seoul at dusk" \
  sh examples/edit_my_video.sh ./my_clip.mp4 "" ./my_frehm_edit
```

完成した動画は `my_frehm_edit/my_final.mp4` に保存されます。同じディレクトリの `project.json` で編集を続けられます。

| 操作 | コマンド |
|---|---|
| プロジェクトの準備と検証 | `init` · `demo` · `inspect` · `validate` |
| タイムラインの検索と編集 | `query` · `edit` · `undo` · `redo` |
| フレームの確認、再生、書き出し | `preview` · `play` · `render` |
| キャッシュと実行環境の管理 | `cache` · `backends` |

[韓国語ガイド](docs/frehm_quickstart_ko.md) · [自動化の例（韓国語）](examples/README.md) · [プロジェクト JSON v1（韓国語）](docs/frehm_project_format.md) · [問題の報告と復旧（韓国語）](docs/public_beta_support_and_rollback.md)

## ベータ版とライセンス

内蔵のビットマップフォントで表示できる字幕は英語と韓国語です。可変フレームレートを維持するモードは、音声なしの MKV にのみ対応します。Mac 用インストールパッケージの署名・公証と別の実機での検証状況は、[ベータ版の検証状況（韓国語）](docs/public_beta_readiness_and_pilot.md)を参照してください。

**ソース公開（Source available）** · Frehm で制作した動画は、販売、有償での納品、広告、収益化に利用できます。Frehm 本体や改変版を販売したり、商用アプリに組み込んだり、有料 API でその機能を提供したりするには、別途許可が必要です。

[利用条件（韓国語）](docs/license_ko.md) · [ライセンス](LICENSE) · [第三者ライセンスに関する告知](THIRD_PARTY_NOTICES.md) · [コントリビューションガイド](CONTRIBUTING.md) · [セキュリティ問題の報告](SECURITY.md)
