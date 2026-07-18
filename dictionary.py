"""辞書ロジックの抽象と型定義。

このモジュールは Discord にも DB にも依存しない純粋なロジックのみを含む。
`returns` の `Maybe` / `Result` コンテナで存在／不在・成功／失敗を表現し、
Protocol `DictionaryStore` と、テスト・開発用のインメモリ実装
`InMemoryDictionaryStore` を提供する。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, TypeAlias

from returns.maybe import Maybe, Nothing, Some
from returns.result import Failure, Result, Success


class AddOutcome(Enum):
    """`add` 成功時の分類。新規追加と上書きを区別する。"""

    INSERTED = "inserted"
    UPDATED = "updated"


@dataclass(frozen=True)
class NotFoundError:
    """`remove` で指定されたキーが存在しなかったことを示す。"""

    key: str


@dataclass(frozen=True)
class PersistenceError:
    """永続化 I/O に失敗したことを示す。"""

    message: str


# tagged union: 辞書操作で発生し得るエラーの総和型
DictError: TypeAlias = NotFoundError | PersistenceError


class DictionaryStore(Protocol):
    """辞書永続化の抽象インターフェース。

    実装は Discord / DB どちらにも依存できる。すべて async メソッドとして
    定義し、返り値は `returns` のコンテナで包む。
    """

    async def lookup(self, key: str) -> Maybe[str]:
        """完全一致で値を返す。存在しなければ `Nothing`。"""
        ...

    async def add(self, key: str, value: str) -> Result[AddOutcome, DictError]:
        """登録／上書きして永続化する。新規時 INSERTED、上書き時 UPDATED。"""
        ...

    async def remove(self, key: str) -> Result[str, DictError]:
        """キーを削除して永続化する。無い場合は NotFoundError。"""
        ...

    async def entries(self) -> list[tuple[str, str]]:
        """全エントリをキー昇順で返す。"""
        ...


class InMemoryDictionaryStore:
    """テスト・開発用のインメモリ実装。

    Protocol `DictionaryStore` を構造的に満たす。永続化はメモリ辞書
    (`self._data`) だけで完結し、Discord や DB には触れない。

    `fail_persist_on_next_write` が True のとき、次の 1 回の `add` /
    `remove` は `Failure(PersistenceError(...))` を返し、メモリ状態を
    変更しない（ロールバック）。呼び出し後にフラグは自動的に False に
    戻る。これは asyncpg 実装での書き込み失敗をユニットテストで
    再現するためのフックである。
    """

    def __init__(self) -> None:
        self._data: dict[str, str] = {}
        self.fail_persist_on_next_write: bool = False

    async def lookup(self, key: str) -> Maybe[str]:
        if key in self._data:
            return Some(self._data[key])
        return Nothing

    async def add(self, key: str, value: str) -> Result[AddOutcome, DictError]:
        if self.fail_persist_on_next_write:
            # 状態を変更する前にエラーを返す（ロールバック）
            self.fail_persist_on_next_write = False
            return Failure(
                PersistenceError(f"failed to persist entry: key={key!r}")
            )
        outcome = AddOutcome.UPDATED if key in self._data else AddOutcome.INSERTED
        self._data[key] = value
        return Success(outcome)

    async def remove(self, key: str) -> Result[str, DictError]:
        if self.fail_persist_on_next_write:
            # 存在判定より前に I/O 失敗として扱う（Postgres 実装と同順）
            self.fail_persist_on_next_write = False
            return Failure(
                PersistenceError(f"failed to persist deletion: key={key!r}")
            )
        if key not in self._data:
            return Failure(NotFoundError(key))
        del self._data[key]
        return Success(key)

    async def entries(self) -> list[tuple[str, str]]:
        return sorted(self._data.items(), key=lambda kv: kv[0])
