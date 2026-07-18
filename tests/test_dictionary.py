"""`InMemoryDictionaryStore` の単体テスト。

設計書「テスト方針（MF-3 の (b) 案採用）」に従い、DB や Discord への接続を
持たない純粋なメモリ実装 `InMemoryDictionaryStore` のみを対象とする。
検証には `returns` の `Maybe` / `Result` コンテナの等価比較を用い、
`bool` や `Optional` を経由しない。
"""

from __future__ import annotations

import unittest

from returns.maybe import Nothing, Some
from returns.result import Failure, Success

from dictionary import (
    AddOutcome,
    InMemoryDictionaryStore,
    NotFoundError,
    PersistenceError,
)


class InMemoryDictionaryStoreTests(unittest.IsolatedAsyncioTestCase):
    """`InMemoryDictionaryStore` の振る舞い検証。"""

    async def asyncSetUp(self) -> None:
        self.store = InMemoryDictionaryStore()

    # 1. 空状態で lookup は Nothing
    async def test_lookup_on_empty_returns_nothing(self) -> None:
        self.assertEqual(await self.store.lookup("なんでも"), Nothing)

    # 2. 初回 add は Success(INSERTED)、以後 lookup は Some(value)
    async def test_first_add_returns_inserted_and_lookup_returns_some(self) -> None:
        self.assertEqual(
            await self.store.add("hello", "world"),
            Success(AddOutcome.INSERTED),
        )
        self.assertEqual(await self.store.lookup("hello"), Some("world"))

    # 3. 2 回目以降の add は Success(UPDATED)、lookup は新しい値
    async def test_second_add_returns_updated_and_lookup_returns_new_value(self) -> None:
        self.assertEqual(
            await self.store.add("hello", "world"),
            Success(AddOutcome.INSERTED),
        )
        self.assertEqual(
            await self.store.add("hello", "sekai"),
            Success(AddOutcome.UPDATED),
        )
        self.assertEqual(await self.store.lookup("hello"), Some("sekai"))

    # 4. 既存キー remove は Success(key)、以後 lookup は Nothing
    async def test_remove_existing_key_returns_success_and_lookup_becomes_nothing(
        self,
    ) -> None:
        await self.store.add("hello", "world")
        self.assertEqual(await self.store.remove("hello"), Success("hello"))
        self.assertEqual(await self.store.lookup("hello"), Nothing)

    # 5. 未登録キー remove は Failure(NotFoundError(key))、例外を出さない
    async def test_remove_missing_key_returns_failure_notfound_without_raising(
        self,
    ) -> None:
        # ここで例外が投げられればテスト全体が落ちるため、
        # 「例外を出さない」ことは戻り値の等価比較で担保される。
        self.assertEqual(
            await self.store.remove("missing"),
            Failure(NotFoundError("missing")),
        )

    # 6. entries はキー昇順の list[tuple[str, str]]
    async def test_entries_returns_key_sorted_list_of_tuples(self) -> None:
        await self.store.add("banana", "yellow")
        await self.store.add("apple", "red")
        await self.store.add("cherry", "dark-red")
        self.assertEqual(
            await self.store.entries(),
            [("apple", "red"), ("banana", "yellow"), ("cherry", "dark-red")],
        )

    # 7. 日本語（非 ASCII）キー・値でも 1〜6 が成立する
    async def test_japanese_keys_and_values_work_end_to_end(self) -> None:
        # 空状態
        self.assertEqual(await self.store.lookup("さくら"), Nothing)

        # 初回 add
        self.assertEqual(
            await self.store.add("さくら", "桜"),
            Success(AddOutcome.INSERTED),
        )
        self.assertEqual(await self.store.lookup("さくら"), Some("桜"))

        # 上書き add
        self.assertEqual(
            await self.store.add("さくら", "サクラ"),
            Success(AddOutcome.UPDATED),
        )
        self.assertEqual(await self.store.lookup("さくら"), Some("サクラ"))

        # 昇順 entries（コードポイント順）
        await self.store.add("うめ", "梅")
        await self.store.add("もも", "桃")
        self.assertEqual(
            await self.store.entries(),
            [("うめ", "梅"), ("さくら", "サクラ"), ("もも", "桃")],
        )

        # 既存キー remove
        self.assertEqual(await self.store.remove("さくら"), Success("さくら"))
        self.assertEqual(await self.store.lookup("さくら"), Nothing)

        # 未登録キー remove
        self.assertEqual(
            await self.store.remove("存在しない"),
            Failure(NotFoundError("存在しない")),
        )

    # 8a. add の永続化失敗: Failure(PersistenceError) を返し、状態はロールバック
    async def test_add_persistence_failure_returns_failure_and_rolls_back(self) -> None:
        # 事前状態: 空
        before = await self.store.lookup("hello")
        self.assertEqual(before, Nothing)

        self.store.fail_persist_on_next_write = True
        result = await self.store.add("hello", "world")

        # Failure(PersistenceError(...)) を返す
        self.assertIsInstance(result, type(Failure(PersistenceError(""))))
        # 内部エラーが PersistenceError であることを等価比較で確認するため、
        # メッセージ文字列を実装から取り出して同じ値で Failure を組み立てる。
        inner = result.failure()  # 例外を出さずに Failure の値を取り出す
        self.assertIsInstance(inner, PersistenceError)
        self.assertEqual(result, Failure(PersistenceError(inner.message)))

        # メモリ状態は呼び出し前と同じ（ロールバック）
        after = await self.store.lookup("hello")
        self.assertEqual(after, before)
        self.assertEqual(after, Nothing)

    # 8b. add（上書きケース）の永続化失敗も既存値を破壊しない
    async def test_add_persistence_failure_on_update_preserves_existing_value(
        self,
    ) -> None:
        # 既存値をセット
        self.assertEqual(
            await self.store.add("hello", "world"),
            Success(AddOutcome.INSERTED),
        )
        before = await self.store.lookup("hello")
        self.assertEqual(before, Some("world"))

        # 上書きで失敗させる
        self.store.fail_persist_on_next_write = True
        result = await self.store.add("hello", "overwritten")
        self.assertIsInstance(result.failure(), PersistenceError)

        # 既存値はロールバックされて残っている
        after = await self.store.lookup("hello")
        self.assertEqual(after, before)
        self.assertEqual(after, Some("world"))

    # 8c. remove の永続化失敗: Failure(PersistenceError) を返し、既存キーは残る
    async def test_remove_persistence_failure_returns_failure_and_rolls_back(
        self,
    ) -> None:
        # 事前に登録
        await self.store.add("hello", "world")
        before = await self.store.lookup("hello")
        self.assertEqual(before, Some("world"))

        self.store.fail_persist_on_next_write = True
        result = await self.store.remove("hello")

        inner = result.failure()
        self.assertIsInstance(inner, PersistenceError)
        self.assertEqual(result, Failure(PersistenceError(inner.message)))

        # 削除されていない（呼び出し前と同じ）
        after = await self.store.lookup("hello")
        self.assertEqual(after, before)
        self.assertEqual(after, Some("world"))


if __name__ == "__main__":
    unittest.main()
