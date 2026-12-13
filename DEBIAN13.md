# Mozkey for Debian 13 (Trixie / Wayland)

## 概要

Debian 13 (Trixie) デスクトップ（Wayland / GNOME 環境）向けにビルドされた Mozkey の `.deb` パッケージおよびインストーラーです。ローカル Zenz 文脈補正ランタイム（`zenz-v3.2-small-Q5_K_M.gguf` + `llama-server`）および Zenz フィードバック学習の永続化（`~/.config/mozkey/zenz_feedback.tsv`）を同梱・サポートしています。

実行ファイル・IBus コンポーネント・アイコン・設定ディレクトリをすべて Mozkey 専用の名前空間に分離しているため、Debian 公式の `ibus-mozc` パッケージとファイル衝突なく共存できます。

- パッケージ名: `mozkey`
- 主なインストール先:
  - `/usr/lib/mozkey/`（`mozc_server`, `mozc_tool`, `mozc_renderer`）
  - `/usr/lib/mozkey/ZenzRuntime/`（`mozc_zenz_launcher`, `mozc_zenz_scorer`, `mozc_zenz_guard`, `llama-server`, `models/zenz-v3.2-small-Q5_K_M.gguf`）
  - `/usr/lib/ibus-mozkey/ibus-engine-mozkey`
  - `/usr/share/ibus/component/mozkey.xml`（コンポーネント名: `org.mozkey.IBus.Mozkey`）
  - `/usr/share/icons/mozkey/`, `/usr/share/ibus-mozkey/product_icon.png`
  - `/usr/share/applications/mozkey-config.desktop`, `/usr/share/applications/mozkey-dictionary-tool.desktop`
  - `/usr/share/doc/mozkey/` および `/usr/share/doc/mozkey/zenz/`（ライセンス・サードパーティ通知文書）

## インストール手順

### 1. パッケージの取得

GitHub Actions の **Debian 13 Installer** ワークフロー実行結果から `debian13-installer` アーティファクト（またはリリース配布物）をダウンロードし、任意のディレクトリへ展開します。展開すると以下のファイルが含まれます。

- `mozkey_<version>-1~deb13u1_<arch>.deb`
- `mozkey_<version>-1~deb13u1_<arch>.deb.sha256`
- `install.sh`

### 2. インストール実行

同梱の `install.sh` を使うと、SHA-256 チェックサム検証、`apt-get` による依存関係解決とインストール、IBus キャッシュ更新まで一括で行えます。

```bash
chmod +x ./install.sh
./install.sh
```

`install.sh` を使わず `apt` で直接インストールする場合は、事前にチェックサムを検証してください。

```bash
sha256sum -c mozkey_*.deb.sha256
sudo apt update
sudo apt install ./mozkey_*.deb
```

### 3. GNOME Wayland での入力ソース追加

1. IBus を再起動するか、一度ログアウトして再ログインします。
   ```bash
   ibus restart
   ```
2. GNOME の **設定 → キーボード → 入力ソース →「+」→ 日本語 → Mozkey** を追加します。
3. 状態を確認したい場合は、読み取り専用の診断コマンドを実行できます。
   ```bash
   ./install.sh --check
   ```

設定画面や辞書ツールはアプリケーション一覧の **Mozkey 設定** / **Mozkey 辞書ツール**、または `/usr/lib/mozkey/mozc_tool --mode=config_dialog` から起動できます。

## ローカル Zenz 補正とオフライン設計

Debian 13 パッケージには、日本語文脈補正モデル `zenz-v3.2-small-Q5_K_M.gguf` とパッチ適用済み `llama-server` が同梱されています。

- **既定動作と初回起動**: 既定でライブ変換および Zenz ライブ補正が有効になっています。セッション開始後の初回入力時のみ、GGUF モデルの読み込みのため数秒かかる場合があります。
- **フィードバック学習の永続化**: ユーザーが確定・選択した変換結果の Zenz フィードバック学習データは `~/.config/mozkey/zenz_feedback.tsv` に保存され、再起動後も引き継がれます。
- **完全ローカル・オフライン設計**:
  - IME 側と `mozc_zenz_scorer` 間の通信は、ログインユーザー専用の UNIX ドメインソケット `$XDG_RUNTIME_DIR/mozkey-zenz/scorer.sock`（`0700` ディレクトリ配下）のみを使用します。
  - 内部推論サーバー（`llama-server`）は `127.0.0.1` のランダムな高ポートのみにバインドし、外部インターフェース（`0.0.0.0` / `::`）へは一切公開しません。
  - 内部 API 認証キーはファイルシステムへ書き出さず、sealed `memfd`（FD25）経由で `llama-server` へ直接渡されます。
  - `mozc_zenz_launcher`（`PR_SET_PDEATHSIG`）・`mozc_zenz_guard`・`llama-server` 間の dual-liveness 監視により、親プロセス終了時に孤児プロセスが残らない設計になっています。

## Wayland での候補ウィンドウ動作

GNOME Wayland セッションの既定では、`mozc_renderer`（Qt6 レンダラー、XWayland 経由）で候補ウィンドウを表示します（`compatible_wayland_desktop_names : ["GNOME"]`）。

候補ウィンドウの表示位置がずれる場合や、XWayland を使わずネイティブの IBus 候補ウィンドウを使いたい場合は、以下のコマンドで切り替えられます。

```bash
# ネイティブ IBus 候補ウィンドウへ切り替え
./install.sh --candidate-mode ibus
ibus restart

# 既定（GNOME Wayland では mozc_renderer）へ戻す
./install.sh --candidate-mode auto
ibus restart
```

このコマンドは `~/.config/mozkey/ibus_config.textproto` 内の `mozc_renderer.enabled` のみを安全に更新し、他のユーザー設定は保持します。

## Linux 版の対応機能・未対応機能

Mozkey は Windows / macOS を主対象に開発されているため、Linux（Debian 13 / IBus）版では利用できる機能と未対応の機能があります。

### Linux 版で動作する主な機能

- ローカル Zenz 推論・文脈補正（`zenz-v3.2-small-Q5_K_M.gguf` + `llama-server` 同梱）
- Zenz フィードバック学習の永続化（`~/.config/mozkey/zenz_feedback.tsv`）
- 遅延付きライブ変換（開始遅延・最小文字数の設定）
- 強化されたシステム辞書（日常語彙・固有名詞・口語表現・7桁郵便番号の住所変換など）
- 外部 TSV 辞書の動的読み込み（複数ファイル管理・完全一致 / 前方一致設定）
- 英字表記辞書（IME 切り替えなしの英字候補・自動英字化）
- ローマ字テーブルのプリセット管理・曖昧な規則の途中表示・句読点 / 記号の単打確定
- 変換候補の連続スクロール・候補の先頭固定
- 変換確定直後の取り消しによる学習削除制御

### Linux 版では未対応の機能

- 未確定文字列へのルビ表示（ルビ風オーバーレイ）
- 打鍵音（プリセット / ユーザー音源）
- 読み取り専用の辞書コスト検索
- 縦書きレンダラー・縦書き入力 UI・変換状態インジケータ
- 日本語ローマ字入力専用の論理配列
- Windows / macOS 向けの外観プリセット・配色カスタマイズ UI

## アンインストール方法

設定を残してパッケージのみ削除する場合:

```bash
./install.sh --uninstall
# または
sudo apt remove mozkey
```

パッケージを完全削除（purge）する場合:

```bash
./install.sh --purge
# または
sudo apt purge mozkey
```

削除後は必要に応じて `ibus restart`（または再ログイン）を実行してください。ユーザー設定や学習データ（`~/.config/mozkey/zenz_feedback.tsv` 等）を削除したい場合は `~/.config/mozkey` を手動で削除してください。

## アップストリーム（`koyasi777/mozkey`）への追従手順

Debian 13 向けパッケージング資産は `packaging/debian13/`・`.github/workflows/debian13-installer.yml`・`DEBIAN13.md` に分離しており、アップストリーム側ソースへの変更は Linux 向け Zenz フィードバック永続化を有効化する **2 ファイルのみ（`src/session/zenz_feedback_store.cc`、`src/session/zenz_feedback_store_test.cc`）** の最小差分に留めています。

```bash
# 初回のみ upstream リモートを登録
git remote add upstream https://github.com/koyasi777/mozkey.git

# 最新の main を取り込み
git fetch upstream
git checkout debian13-wayland-installer
git merge upstream/main
```

アップストリーム側で `src/session/zenz_feedback_store.cc` または `src/session/zenz_feedback_store_test.cc` に変更が入った場合は、この 2 ファイルのコンフリクトのみ確認して解消してください。マージ後、ローカルで基本検証を実行してからプッシュし、GitHub Actions の **Debian 13 Installer** ワークフローでビルドとクリーンインストール検証が通ることを確認します。

```bash
python3 tools/check_no_network_symbols.py
python3 -m unittest discover -s packaging/debian13/tests -v
```

## セキュリティ・オフライン検証

CI（`.github/workflows/debian13-installer.yml`）および `packaging/debian13/verify_deb.py` により、ビルドからクリーンインストールまで以下の検証を自動実行しています。

- **ビルドツールと Zenz 契約の固定検証**:
  - Bazelisk はバージョンと SHA-256 ダイジェストを固定して取得・検証します。
  - `src/unix/zenz_runtime/verify_linux_dual_liveness.py` で Linux 向け dual-liveness パッチ契約（FD23/FD24 監視・FD25 memfd 認証キー）を検証します。
  - `zenz-v3.2-small-Q5_K_M.gguf` は `src/zenz_runtime/llama_runtime.lock.json` に記録された SHA-256 で照合します。
- **オフラインソース契約チェック**: `tools/check_no_network_symbols.py` で Mozkey ソース内の禁止ネットワーク API を検出し、Bazel で Linux 向け Zenz 単体テスト（`zenz_feedback_store_test`, `zenz_unix_socket_path_test`, `zenz_wire_protocol_test`, `linux_inference_threads_test`）を実行します。
- **パッケージ整合性・権限検証（`--mode package --require-elf --require-zenz`）**:
  - `.sha256` チェックサム一致、`Package: mozkey`、および `src/version.bzl` とのバージョン一致
  - コアバイナリ 4 本・Zenz バイナリ 4 本・GGUF モデル・Zenz ライセンス文書群の存在と、`ibus-mozc` 競合パスの完全不在
  - 全エントリ `root/root` 所有、SUID / SGID ビットゼロ、world-writable ゼロ、Zenz バイナリ `0755`（シンボリックリンク禁止）およびモデル `0644`
  - `mozkey.xml` の XML 構文および `org.mozkey.IBus.Mozkey` / `/usr/lib/ibus-mozkey/ibus-engine-mozkey` 参照の検証
  - `readelf -d` による禁止ネットワークライブラリ（`libcurl`, `libQt6Network`, `libsoup`, `libssl`, `libcrypto`, `libnghttp2`）の直接リンク不在確認（コア 4 本 + Zenz 4 本）
  - `llama-server` バイナリ内の必須パッチマーカー（`gpt2-small-japanese-char`, `--mozkey-zenz-dual-liveness-v1`）確認
  - `tools/check_no_network_strings.py` による全 8 バイナリのテレメトリ・アップデータ文字列検査
- **クリーン Debian 13 実機検証（`--mode installed --require-zenz`）**:
  - ビルドツールを含まない最小 `debian:13` コンテナへ `apt-get install ./mozkey_*.deb` で導入
  - 全 8 バイナリの実行権限・`ldd` 未解決ライブラリゼロ・モデル SHA-256 一致を確認
  - 非 root ユーザー（`nobody`）の隔離環境で `mozc_server` 起動、`ibus-engine-mozkey --xml`、`ibus write-cache`、`dbus-run-session` + `ibus-daemon --panel=disable` + `ibus list-engine` による `mozkey-jp` 登録を確認
  - `mozc_zenz_launcher` を実起動し、`$XDG_RUNTIME_DIR/mozkey-zenz/scorer.sock` 経由で `ZNZ1` プロトコルの実モデル推論（テスト入力「テスト」）を実行して非空の変換結果を確認
  - `/proc/<pid>/net/tcp` および `tcp6` 監査により、`llama-server` が `127.0.0.1` の非 `18080` ランダムポートのみに LISTEN し、Zenz 関連プロセスが `0.0.0.0` / `::` や外部 IP を一切使用していないことを確認
  - 親プロセス終了後 10 秒以内に `mozc_zenz_scorer`・`mozc_zenz_guard`・`llama-server` がすべて終了する孤児プロセスゼロを確認
  - Debian 公式 `ibus-mozc` との共存インストール、再インストール、および `remove` + `purge` 後の `/usr/lib/mozkey/ZenzRuntime` を含む残存ファイルゼロを確認
