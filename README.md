# Discord 辞書 Bot

Discord チャンネルに投稿されたメッセージが、事前登録された辞書エントリの見出し語と**完全一致**したときに、対応する値（文字列）を同一チャンネルへ返信する Bot。辞書エントリは実行時に追加・削除・一覧でき、Bot の再起動を跨いで永続化される。

## ライブラリ方針

- **Discord API**: [`discord.py`](https://discordpy.readthedocs.io/) (v2 系) を使用。Bot クライアント、イベント処理、スラッシュコマンドを担当。
- **内部ロジック**: [`returns`](https://returns.readthedocs.io/) (dry-python/returns) による関数型スタイル。`Maybe` / `Result` コンテナで辞書ロジックの返り値と Bot 側の分岐処理を宣言的に表現する。`Optional` / `bool` による曖昧な返り値ではなく `Some` / `Nothing` / `Success` / `Failure` で存在・不在・成功・失敗を明示する。
- **DB クライアント**: `asyncpg` による非同期 PostgreSQL アクセス。

## 永続化方針

辞書データは既存 PostgreSQL サーバー **`ct:110` (192.168.120.110)** の `dict_bot_db` DB に保存する。テーブルは Bot 起動時に `CREATE TABLE IF NOT EXISTS entries (...)` で自動作成される。DB 例外は `Failure(PersistenceError(...))` に閉じ込め、上位まで例外を投げない。

## デプロイ方針

Proxmox (`host:pve`) 上の**新規 LXC コンテナ (Debian 13, VLAN 1120)** に **systemd 常駐**する。実行ユーザーは非特権ユーザー `dict-bot`、`Restart=on-failure` で自動再起動する。既存 `ct:154 jihou-bot` のパターンを踏襲。

詳細な LXC 作成〜起動確認までのランブックは [`deploy/deploy.md`](deploy/deploy.md) を参照。

## ローカル開発向け依存インストール手順

Python 3.11 以上を前提とする。プロジェクトディレクトリで以下を実行する。

```bash
cd /home/chun/playground/discord-dict-bot
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

`requirements.txt` には `discord.py>=2.3,<3` / `returns>=0.22,<1` / `asyncpg>=0.29,<0.31` を固定している。

## 必須環境変数

`bot.py` は起動時に以下 2 つの環境変数を必須で読み込む。どちらか未設定の場合、`bot.py` は stderr にどの変数が不足しているかを明記して終了コード 1 で終了する。

| 変数名 | 説明 | 例 |
|---|---|---|
| `DISCORD_BOT_TOKEN` | Discord Developer Portal で発行した Bot トークン。Discord API へのログインに使う。実値は絶対にリポジトリへコミットしない。 | （Discord Developer Portal で発行） |
| `POSTGRES_DSN` | PostgreSQL への接続 DSN。`ct:110` の `dict_bot_db` に接続する。`dict_bot_user` のパスワードは `ct:110` の `create_app_db.sh` が生成した値を使用する。 | `postgresql://dict_bot_user:<password>@192.168.120.110:5432/dict_bot_db` |

ローカル開発時は環境変数を `export` するか、`.env.example` を `.env` にコピーして値を埋め、`env $(cat .env | xargs) python bot.py` の要領で起動する。`.env` はコミット対象外（`.gitignore` で除外）。本番の LXC では systemd の `EnvironmentFile=/etc/default/dict-bot` から読み込ませる（`root:dict-bot 640` で配置）。

## スラッシュコマンド一覧

`/dict` グループ配下に 3 つのサブコマンドを登録する。応答はすべて **エフェメラル**（コマンド発行者のみに表示）。

### `/dict add key:<str> value:<str>`

辞書に新規エントリを追加、または既存キーを上書きする。追加後は即座に PostgreSQL へ保存される。

| 引数 | 型 | 説明 |
|---|---|---|
| `key` | string | 見出し語（完全一致の対象） |
| `value` | string | 対応する返信文字列 |

| 結果 | 応答 |
|---|---|
| 新規追加 | `追加しました: <key>` |
| 既存キーの上書き | `上書きしました: <key>` |
| 保存 IO 失敗 | `保存に失敗しました: <msg>` |

### `/dict remove key:<str>`

辞書からエントリを削除する。削除後は即座に PostgreSQL へ反映される。

| 引数 | 型 | 説明 |
|---|---|---|
| `key` | string | 削除する見出し語 |

| 結果 | 応答 |
|---|---|
| 削除成功 | `削除しました: <key>` |
| 存在しないキー | `存在しないキーです: <key>` |
| 保存 IO 失敗 | `保存に失敗しました: <msg>` |

### `/dict list`

辞書エントリを昇順ソートして一覧表示する。エントリ数が多く 1 メッセージ (1900 文字) を超える場合は複数メッセージに分割して送信する（2 通目以降は `interaction.followup.send`）。

| 結果 | 応答 |
|---|---|
| 0 件 | `エントリはありません` |
| 1 件以上 | `key: value` を改行区切りで列挙 |
| DB 例外 | `一覧取得に失敗しました: <理由>` |

## テスト実行

プロジェクトディレクトリ直下で以下を実行する。Python 標準 `unittest` のみを使用し、追加依存は不要。

```bash
cd /home/chun/playground/discord-dict-bot
python -m unittest discover tests
```

テストは `InMemoryDictionaryStore` に対する pure な単体テストで、実 Discord API にも実 PostgreSQL にも接続しない（ネットワーク遮断環境でも成功する）。テストコードは `returns.maybe.Some` / `returns.maybe.Nothing` / `returns.result.Success` / `returns.result.Failure` を直接 `assertEqual` で比較する。

## 手動動作確認手順

### 開発環境（ローカル）での import 確認

1. `python -m venv .venv && source .venv/bin/activate`
2. `pip install -r requirements.txt`
3. `python -c "import bot"` が成功することを確認
4. `python -m unittest discover tests` で全テストが成功することを確認

### 本番デプロイ後の動作確認（Proxmox CT 上で運用開始した後）

デプロイ手順は [`deploy/deploy.md`](deploy/deploy.md) を参照。デプロイ完了後、以下 7 ステップを通す。

1. `systemctl is-active dict-bot` が `active` を返すこと（CT 内）
2. `journalctl -u dict-bot -n 50` に致命的エラーが無いこと（CT 内）
3. Discord ギルドで `/dict add key:hello value:world` → 「追加しました: hello」応答
4. 同一チャンネルで `hello` と発言 → `world` が返信される
5. `/dict list` に `hello: world` が含まれる
6. `systemctl restart dict-bot` で再起動後、`/dict list` に `hello: world` が依然として含まれる（DB 永続化の裏取り）
7. `/dict remove key:hello` → 「削除しました: hello」応答、再度 `hello` と発言しても返信されない

## 既知の制約

- **完全一致のみ**: 部分一致、正規表現一致、大文字小文字を無視した一致には対応しない。投稿メッセージが登録キーと 1 文字違いでも返信しない。
- **権限制限なし**: `/dict add` / `/dict remove` / `/dict list` はロール・権限に基づく実行制限を持たない。ギルド内の誰でも辞書を編集・閲覧できる。
- **辞書はプロセス全体で 1 つ**: ギルド（サーバー）ごとに独立した辞書を持たない。Bot が参加しているすべてのギルド・すべてのチャンネルで同じ 1 つの辞書を共有する。
- **リッチ UI 非対応**: Embed による装飾やページネーション UI は提供しない。`/dict list` はテキスト分割送信で対応する。
- **監視・メトリクスなし**: Python 標準 `logging` による最低限のログのみ。Prometheus 等のメトリクスエクスポートは行わない。
- **単一プロセス前提**: クラスタリング・分散対応は行わない。複数プロセスから同一 DB を触ると `on_message` の応答が重複する可能性がある。
