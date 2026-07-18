"""`DictionaryStore` の PostgreSQL 実装 (asyncpg 版)。

`entries` テーブルに対して upsert / delete / select を async で行う。
書き込み (`add` / `remove`) は `asyncpg.PostgresError` を捕捉して
`Failure(PersistenceError(...))` に閉じ込め、上位に例外を投げない。
読み取り (`lookup` / `entries`) は例外を素直に伝播させ、呼び出し側
(bot.py のハンドラ) でキャッチしてログとエフェメラル応答に落とす。
"""

from __future__ import annotations

import asyncpg
from returns.maybe import Maybe, Nothing, Some
from returns.result import Failure, Result, Success

from dictionary import (
    AddOutcome,
    DictError,
    NotFoundError,
    PersistenceError,
)


# 起動時マイグレーションで発行する DDL。設計書「主要コンポーネント 2」の
# 起動時マイグレーション項に記載の内容そのまま。
CREATE_ENTRIES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS entries (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


async def create_schema(pool: asyncpg.Pool) -> None:
    """`entries` テーブルが無ければ作成する。

    bot.py の `setup_hook` から Pool 取得直後に一度だけ呼ばれる想定。
    Pool から 1 コネクションを取得して DDL を実行する。
    """

    async with pool.acquire() as conn:
        await conn.execute(CREATE_ENTRIES_TABLE_SQL)


class PostgresDictionaryStore:
    """PostgreSQL (asyncpg) をバックエンドとする `DictionaryStore` 実装。

    Protocol `DictionaryStore` を構造的に満たす。コンストラクタで受け取った
    `asyncpg.Pool` を属性として保持し、各メソッドで `pool.acquire()` する。
    """

    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool: asyncpg.Pool = pool

    async def lookup(self, key: str) -> Maybe[str]:
        """完全一致で値を返す。無ければ `Nothing`。

        DB 例外は伝播させる (呼び出し側でキャッチしてログのみ出す方針)。
        """

        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT value FROM entries WHERE key = $1",
                key,
            )
        if row is None:
            return Nothing
        return Some(row["value"])

    async def add(self, key: str, value: str) -> Result[AddOutcome, DictError]:
        """upsert して INSERTED / UPDATED を区別して返す。

        `RETURNING (xmax = 0) AS inserted` で挿入か更新かを判別する
        (xmax = 0 は「この行はこのトランザクションで新規挿入された」ことを
        示す PostgreSQL の慣用イディオム)。`asyncpg.PostgresError` は
        `Failure(PersistenceError(...))` に閉じ込める。
        """

        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    INSERT INTO entries (key, value) VALUES ($1, $2)
                    ON CONFLICT (key) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = now()
                    RETURNING (xmax = 0) AS inserted
                    """,
                    key,
                    value,
                )
        except asyncpg.PostgresError as e:
            return Failure(PersistenceError(str(e)))

        # RETURNING 句があるので row は必ず返る。防御的に扱う。
        inserted = bool(row["inserted"]) if row is not None else False
        outcome = AddOutcome.INSERTED if inserted else AddOutcome.UPDATED
        return Success(outcome)

    async def remove(self, key: str) -> Result[str, DictError]:
        """該当キーを削除する。存在しなければ `NotFoundError`。

        `asyncpg.PostgresError` は `Failure(PersistenceError(...))` に
        閉じ込め、上位に例外を投げない。
        """

        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    "DELETE FROM entries WHERE key = $1 RETURNING key",
                    key,
                )
        except asyncpg.PostgresError as e:
            return Failure(PersistenceError(str(e)))

        if row is None:
            return Failure(NotFoundError(key))
        return Success(row["key"])

    async def entries(self) -> list[tuple[str, str]]:
        """全エントリをキー昇順で返す。DB 例外は伝播させる。"""

        async with self._pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT key, value FROM entries ORDER BY key ASC",
            )
        return [(row["key"], row["value"]) for row in rows]
