"""Discord 辞書 Bot エントリポイント。

`DictBot` は `discord.ext.commands.Bot` を継承し、`asyncpg.Pool` と
`DictionaryStore` をインスタンス属性として保持する。`setup_hook` で
Pool 作成 → スキーマ初期化 → ストア構築 → スラッシュコマンド sync を行い、
`on_message` で辞書 lookup の完全一致返信を、`/dict` スラッシュコマンド群
で辞書エントリの管理 (add / remove / list) を提供する。

辞書ロジックの返り値は `returns` の `Maybe` / `Result` コンテナで受け、
Success / Failure の分岐は `match` 文で応答文字列を一度だけ組み立ててから
`interaction.response.send_message` を 1 箇所で呼ぶ構造にする。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

import asyncpg
import discord
from discord import app_commands
from discord.ext import commands
from returns.maybe import Maybe, Nothing, Some
from returns.result import Failure, Result, Success

from dictionary import (
    AddOutcome,
    DictError,
    DictionaryStore,
    NotFoundError,
    PersistenceError,
)
from postgres_store import PostgresDictionaryStore, create_schema

logger = logging.getLogger("dict_bot")


# 1 メッセージあたりの Discord 実質上限 (2000) から余裕を持たせた分割閾値。
# `/dict list` の応答テキストがこの長さを超える場合は複数メッセージに分割送信する。
LIST_CHUNK_LIMIT = 1900


def _require_env(name: str) -> str:
    """必須環境変数を取得する。未設定なら stderr に出して sys.exit(1)。"""

    value = os.environ.get(name)
    if value is None or value == "":
        print(
            f"error: required environment variable {name} is not set",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def _format_add_result(key: str, result: Result[AddOutcome, DictError]) -> str:
    """`/dict add` の Result を応答文字列に変換する (副作用なし)。"""

    match result:
        case Success(AddOutcome.INSERTED):
            return f"追加しました: {key}"
        case Success(AddOutcome.UPDATED):
            return f"上書きしました: {key}"
        case Failure(PersistenceError(message=msg)):
            return f"保存に失敗しました: {msg}"
        case Failure(err):
            # 想定外の DictError はメッセージが取れないため型名のみで通知する
            return f"保存に失敗しました: {type(err).__name__}"
        case _:
            return "保存に失敗しました: unknown error"


def _format_remove_result(
    key: str, result: Result[str, DictError]
) -> str:
    """`/dict remove` の Result を応答文字列に変換する (副作用なし)。"""

    match result:
        case Success(removed_key):
            return f"削除しました: {removed_key}"
        case Failure(NotFoundError(key=missing_key)):
            return f"存在しないキーです: {missing_key}"
        case Failure(PersistenceError(message=msg)):
            return f"保存に失敗しました: {msg}"
        case _:
            return "保存に失敗しました: unknown error"


def _chunk_entries_text(entries: list[tuple[str, str]]) -> list[str]:
    """エントリ一覧を `key: value` 複数行に整形し、LIST_CHUNK_LIMIT で分割する。

    Discord メッセージの実質上限 (2000 文字) を超えないよう、行単位で
    バケットに詰め直す。1 行が単独で上限を超える場合はその 1 行のみで
    1 バケットとする (Discord API 側で切り詰められる可能性は許容)。
    """

    lines = [f"{key}: {value}" for key, value in entries]
    chunks: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for line in lines:
        # +1 は行区切り \n の分
        extra = len(line) + (1 if buf else 0)
        if buf and buf_len + extra > LIST_CHUNK_LIMIT:
            chunks.append("\n".join(buf))
            buf = [line]
            buf_len = len(line)
        else:
            buf.append(line)
            buf_len += extra
    if buf:
        chunks.append("\n".join(buf))
    return chunks


class DictBot(commands.Bot):
    """辞書 Bot 本体。Pool / Store をインスタンス属性として持つ。"""

    def __init__(self, *, dsn: str) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)
        self._dsn: str = dsn
        # setup_hook 完了までは None。属性の存在自体は __init__ で確定させる。
        self._pool: asyncpg.Pool | None = None
        self._store: DictionaryStore | None = None

    async def setup_hook(self) -> None:
        """イベントループ開始直前の初期化フック。

        Pool 作成 → スキーマ初期化 → ストア構築 → スラッシュコマンドツリー
        同期を順に行う。ここで例外が出た場合は Bot の起動自体を止める
        (discord.py 側で伝播する)。
        """

        pool = await asyncpg.create_pool(dsn=self._dsn, min_size=1, max_size=4)
        assert pool is not None  # create_pool は失敗時に例外を投げるので None にはならない
        self._pool = pool
        await create_schema(self._pool)
        self._store = PostgresDictionaryStore(self._pool)
        # `dict` グループをツリーに登録してから sync する
        self.tree.add_command(_build_dict_group(self))
        await self.tree.sync()

    async def on_ready(self) -> None:
        """接続確立時の起動ログ。"""

        user = self.user
        if user is not None:
            logger.info("dict-bot ready as %s (id=%s)", user, user.id)
        else:
            logger.info("dict-bot ready")

    async def on_message(self, message: discord.Message) -> None:
        """メッセージ受信時: 完全一致で辞書引きし、Some のときのみ返信する。"""

        # 自分自身を含む Bot のメッセージには反応しない (無限ループ・多重反応の防止)
        if message.author.bot:
            return

        store = self._store
        if store is None:
            # setup_hook 未完了で on_message が来るケースは通常起きないが防御する
            return

        try:
            result: Maybe[str] = await store.lookup(message.content)
        except Exception:
            # DB エラーはログのみ。ユーザーには何も送らない (無応答を維持)
            logger.exception("lookup failed for message content")
            return

        match result:
            case Some(value):
                await message.channel.send(value)
            case _:
                # Nothing: 何も送信しない
                return


def _build_dict_group(bot: DictBot) -> app_commands.Group:
    """`/dict` スラッシュコマンドグループを組み立てて返す。

    `add` / `remove` / `list` の 3 サブコマンドを登録する。ハンドラは
    `DictionaryStore` から返る `Result`/`list` を受け取り、応答文字列を
    完全に組み立て終えてから `interaction.response.send_message` を
    1 箇所で呼ぶ (Success/Failure 分岐で送信を散らさない)。
    """

    group = app_commands.Group(name="dict", description="辞書エントリを管理する")

    @group.command(name="add", description="辞書エントリを追加または上書きする")
    @app_commands.describe(key="辞書のキー (完全一致対象)", value="対応する値")
    async def dict_add(
        interaction: discord.Interaction, key: str, value: str
    ) -> None:
        store = bot._store
        assert store is not None, "store must be initialized in setup_hook"
        result = await store.add(key, value)
        # 応答文字列は先に組み立ててから、送信は 1 箇所で行う
        text = _format_add_result(key, result)
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="remove", description="辞書エントリを削除する")
    @app_commands.describe(key="削除対象のキー")
    async def dict_remove(interaction: discord.Interaction, key: str) -> None:
        store = bot._store
        assert store is not None, "store must be initialized in setup_hook"
        result = await store.remove(key)
        # 応答文字列は先に組み立ててから、送信は 1 箇所で行う
        text = _format_remove_result(key, result)
        await interaction.response.send_message(text, ephemeral=True)

    @group.command(name="list", description="登録されている辞書エントリを一覧する")
    async def dict_list(interaction: discord.Interaction) -> None:
        store = bot._store
        assert store is not None, "store must be initialized in setup_hook"
        try:
            entries = await store.entries()
        except asyncpg.PostgresError as e:
            # DB 例外はハンドラ内でキャッチし、エフェメラルで理由を返す
            await interaction.response.send_message(
                f"一覧取得に失敗しました: {e}", ephemeral=True
            )
            return

        if not entries:
            await interaction.response.send_message(
                "エントリはありません", ephemeral=True
            )
            return

        chunks = _chunk_entries_text(entries)
        # 1 通目は response.send_message、2 通目以降は followup.send
        await interaction.response.send_message(chunks[0], ephemeral=True)
        for chunk in chunks[1:]:
            await interaction.followup.send(chunk, ephemeral=True)

    return group


def main() -> None:
    """エントリポイント。環境変数を読み Bot を起動する。"""

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = _require_env("DISCORD_BOT_TOKEN")
    dsn = _require_env("POSTGRES_DSN")
    bot = DictBot(dsn=dsn)
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
