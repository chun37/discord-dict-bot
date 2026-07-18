# discord-dict-bot デプロイ ランブック

Proxmox (`host:pve`) 上に新規 LXC コンテナ (`dict-bot`) を作成し、Discord 辞書 Bot を
systemd 常駐まで持っていくための手順書。既存の `jihou-bot` (`ct:154`) 運用を踏襲する。

以下のプレースホルダを、B-0 で選定した実値に読み替えて実行すること。

- `<VMID>` — B-0 で採番した CT の VMID (例: `155`)
- `<IP>` — B-0 で選定した IPv4 アドレス (例: `192.168.120.155`)
- `<PASSWORD>` — pct create 時に設定する root パスワード (英数記号を含む十分に強いもの)
- `<PGPASSWORD>` — B-1 で `create_app_db.sh` が発行した PostgreSQL パスワード
- `<DISCORD_TOKEN>` — Discord Developer Portal で発行した Bot トークン

すべての手順は原則として上から順に実行する。B-0 → B-1 の順で先に「値の採番」を
済ませてから、B-2 以降のコンテナ操作に入る。

---

## B-0: VMID / IP の採番 (開発マシン or pve で実行)

pve に SSH して既存 VMID を確認し、空いている番号を 1 つ選ぶ。IP は
`192.168.120.<VMID>/24` の慣例に合わせるが、`arp -an` 等で衝突が無いことを確認する。

```bash
ssh root@pve

# 既存 VMID を昇順で列挙 (VM/CT 両方)
pvesh get /cluster/resources --type vm --output-format json | jq '[.[] | .vmid] | sort'

# 既存 CT の IP 一覧を確認 (192.168.120.0/24 上で使われている末尾を把握)
pvesh get /cluster/resources --type vm --output-format json \
  | jq -r '.[] | select(.type=="lxc") | "\(.vmid)\t\(.name)"'

# 192.168.120.0/24 の ARP 状況で実機使用中の IP を確認
arp -an | grep '192\.168\.120\.' | sort -t. -k4 -n

exit
```

上記の出力を見て、以下を決定する。

- `<VMID>` — 空いている 3 桁の番号を 1 つ選ぶ (例: `155`, `156` など)
- `<IP>` — `192.168.120.<VMID>` を第一候補にし、arp/pvesh の出力に登場していないことを確認する

決めた値は以降の手順すべてで一貫して用いる。ホスト名は `dict-bot` 固定。

---

## B-1: PostgreSQL 側 DB / ユーザーの作成 (ct:110 で実行)

`ct:110` (192.168.120.110) に SSH し、既存の払い出しスクリプトで
`dict_bot_db` DB と `dict_bot_user` ユーザーを一括生成する。生成された
パスワードは `/var/lib/postgresql/app_info/dict_bot.conf` に保存されるので、
そこから控える。

```bash
ssh root@192.168.120.110

# 命名規則・権限の最終確認 (参照のみ、変更しない)
less /root/operation-rule.md

# dict_bot 用の DB / ユーザーを払い出す
/root/create_app_db.sh dict_bot

# 生成された接続情報を確認 (この中の password が <PGPASSWORD>)
cat /var/lib/postgresql/app_info/dict_bot.conf

# 接続確認 (<PGPASSWORD> は上で確認した値に置換)
psql "postgresql://dict_bot_user:<PGPASSWORD>@127.0.0.1:5432/dict_bot_db" -c '\l'

exit
```

`\l` 出力に `dict_bot_db` が含まれていれば成功。控えた `<PGPASSWORD>` は
B-6 で `/etc/default/dict-bot` の `POSTGRES_DSN` に書き込む。

---

## B-2: LXC コンテナ作成 (pve で実行)

pve の root で `pct create` を実行する。テンプレートやストレージ ID は
最新の実機状況に合わせて確認する。

```bash
ssh root@pve

# 利用可能な Debian 13 テンプレート名を確認 (末尾の版数で最新版を選ぶ)
pveam available | grep debian-13

# ストレージ ID (rootfs 用) を確認 (下記コマンドの ceph-rbd に該当するもの)
pvesm status

# CT を作成 (<VMID>, <IP>, <PASSWORD> を置換)
pct create <VMID> \
    local:vztmpl/debian-13-standard_13.0-1_amd64.tar.zst \
    --hostname dict-bot \
    --cores 1 \
    --memory 512 \
    --swap 0 \
    --net0 name=eth0,bridge=vmbr1,tag=1120,ip=<IP>/24,gw=192.168.120.1 \
    --nameserver 192.168.120.1 \
    --rootfs ceph-rbd:10 \
    --unprivileged 1 \
    --features nesting=1 \
    --onboot 1 \
    --password <PASSWORD> \
    --start 1

# 起動確認
pct list | grep <VMID>
```

`pct list` で `<VMID>` の行が `running` になっていれば成功。ネットワークが
上がるまで数秒待ってから B-3 に進む。

---

## B-3: CT 内の基礎セットアップ (CT に入って実行)

pve の root で `pct enter` して CT に入り、Python / タイムゾーン /
実行ユーザー / インストール先ディレクトリを整備する。

```bash
# pve の root で実行
pct enter <VMID>

# --- ここから CT 内 ---
apt update && apt install -y python3 python3-venv python3-pip

# ログを JST で読めるようにタイムゾーンを Asia/Tokyo に
timedatectl set-timezone Asia/Tokyo
timedatectl show -p Timezone --value   # Asia/Tokyo が返ること

# Bot 実行用の非特権ユーザー
useradd --system --home /usr/local/lib/dict-bot --shell /usr/sbin/nologin dict-bot

# ソース配置先を dict-bot 所有で作成
install -d -o dict-bot -g dict-bot -m 755 /usr/local/lib/dict-bot

exit
# --- ここまで CT 内 ---
```

---

## B-4: ソース転送 (開発マシンで実行)

`jihou-bot` と同じ「tar over ssh」流儀で、開発リポジトリの
`discord-dict-bot/` を CT の `/usr/local/lib/dict-bot/` に転送する。
`.venv` / `__pycache__` / `.pytest_cache` / `.env` は除外する。

```bash
# 開発マシン (playground) で実行
tar -C /home/chun/playground/discord-dict-bot \
    --exclude '.venv' --exclude '__pycache__' --exclude '.pytest_cache' --exclude '.env' \
    -cf - . | \
ssh root@<IP> 'tar -C /usr/local/lib/dict-bot -xf - && chown -R dict-bot:dict-bot /usr/local/lib/dict-bot'
```

転送後、CT 側で以下が展開されていることを軽く確認しておくとよい。

```bash
ssh root@<IP> 'ls -la /usr/local/lib/dict-bot'
```

`bot.py` / `dictionary.py` / `postgres_store.py` / `requirements.txt` /
`deploy/` などが並んでいれば成功。

---

## B-5: venv 作成と依存インストール (CT 内で実行)

`dict-bot` ユーザーで venv を作り、`requirements.txt` を pip install する。
root で venv を作ると所有権が root になって不便なので、必ず `sudo -u dict-bot`
経由で実行する。

```bash
# pve の root で
pct enter <VMID>

# --- ここから CT 内 ---
sudo -u dict-bot python3 -m venv /usr/local/lib/dict-bot/.venv
sudo -u dict-bot /usr/local/lib/dict-bot/.venv/bin/pip install \
    -r /usr/local/lib/dict-bot/requirements.txt

# import 確認 (任意)
sudo -u dict-bot /usr/local/lib/dict-bot/.venv/bin/python -c \
    'import discord, returns, asyncpg; print("ok")'
# --- ここまで CT 内 ---
```

`ok` が出力されれば依存は揃っている。

---

## B-6: 環境ファイル配置と実値書き込み (CT 内で実行)

`/etc/default/dict-bot` にトークンと DSN を置く。所有権は `root:dict-bot`
モードは `640` を厳守する (dict-bot 実行ユーザーのみ読める・他ユーザーには秘匿)。

```bash
# CT 内で実行
install -o root -g dict-bot -m 640 \
    /usr/local/lib/dict-bot/deploy/dict-bot.env.example \
    /etc/default/dict-bot

# 実値を書き込む (エディタは vi / nano など好みで)
${EDITOR:-vi} /etc/default/dict-bot
# ファイル内で以下 2 行を実値に書き換える:
#   DISCORD_BOT_TOKEN=<DISCORD_TOKEN>
#   POSTGRES_DSN=postgresql://dict_bot_user:<PGPASSWORD>@192.168.120.110:5432/dict_bot_db

# 編集後も root:dict-bot 640 が維持されていることを必ず確認
stat -c '%U:%G %a' /etc/default/dict-bot
# 期待出力: root:dict-bot 640
```

`root:dict-bot 640` 以外が返った場合は `chown root:dict-bot /etc/default/dict-bot`
および `chmod 640 /etc/default/dict-bot` で復旧する。

---

## B-7: systemd unit 配置と起動 (CT 内で実行)

リポジトリ同梱の unit テンプレートを `/etc/systemd/system/` に配置し、
enable → start → active 確認 → journal 確認の順で実行する。

```bash
# CT 内で実行
install -m 644 \
    /usr/local/lib/dict-bot/deploy/dict-bot.service \
    /etc/systemd/system/dict-bot.service

systemctl daemon-reload
systemctl enable --now dict-bot

# active であること
systemctl is-active dict-bot
# 期待出力: active

# enabled であること
systemctl is-enabled dict-bot
# 期待出力: enabled

# 起動ログに致命的エラーが無いこと
journalctl -u dict-bot -n 50 --no-pager
```

`active` と `enabled` が両方返り、journal に traceback や
`ExecStart` の非 0 終了が無ければ起動成功。エラーが出ている場合は
`journalctl -u dict-bot -f` で追跡し、`/etc/default/dict-bot` の値・
権限、DB 接続、Bot トークンを順に見直す。

---

## B-8: Discord クライアントでの動作確認 (7 ステップ)

Bot を招待済みのギルド (テスト用チャンネル) から、以下 7 ステップを
順に実行する。すべて期待どおりに動けばデプロイ完了。

1. CT 内で `systemctl is-active dict-bot` が `active` を返すこと。
2. CT 内で `journalctl -u dict-bot -n 50 --no-pager` に致命的エラーが無いこと。
3. Discord ギルドで `/dict add key:hello value:world` を実行し、
   「追加しました: hello」というエフェメラル応答が返ること。
4. 同一チャンネルで `hello` と発言し、Bot が `world` と返信すること。
5. `/dict list` を実行し、応答の一覧に `hello: world` が含まれること。
6. CT 内で `systemctl restart dict-bot` を実行して Bot を再起動した後、
   再度 `/dict list` を実行しても `hello: world` が依然として含まれること
   (PostgreSQL 永続化の裏取り)。
7. `/dict remove key:hello` を実行し、「削除しました: hello」応答が返り、
   その後 `hello` と発言しても Bot が返信しないこと。

7 ステップ全て通ったら、この CT を正式運用に載せてよい。以降は
`systemctl status dict-bot` / `journalctl -u dict-bot -f` で定常監視する。
