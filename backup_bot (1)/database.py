"""
database.py
-----------
Асинхронная обёртка над SQLite (через aiosqlite) для кэширования
сообщений каждого подключённого пользователя.

Важный нюанс протокола Telegram: когда собеседник удаляет сообщение
в ЛИЧНОМ чате, событие updateDeleteMessages НЕ содержит информации о
том, в каком именно чате произошло удаление (в отличие от групп и
каналов). Поэтому искать удалённое сообщение приходится не по паре
(owner_id, peer_id, message_id), а по (owner_id, message_id) —
то есть по всем закэшированным сообщениям этого пользователя сразу.
Для редактирования (MessageEdited) чат, наоборот, известен точно.
"""

import aiosqlite
from typing import Optional


class Database:
    def __init__(self, path: str):
        self.path = path
        self._conn: Optional[aiosqlite.Connection] = None

    async def connect(self):
        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._init_schema()

    async def close(self):
        if self._conn:
            await self._conn.close()

    async def _init_schema(self):
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id    INTEGER NOT NULL,   -- chat_id владельца подключённого аккаунта
                peer_id     INTEGER NOT NULL,   -- id собеседника в его личных сообщениях
                message_id  INTEGER NOT NULL,   -- id сообщения в Telegram у собеседника
                sender_name TEXT,               -- имя/юзернейм собеседника (для удобства)
                text        TEXT,               -- текст сообщения (последняя известная версия)
                media_path  TEXT,               -- путь к скачанному файлу, если есть
                media_type  TEXT,               -- 'photo' / 'video_note' / NULL
                msg_date    TEXT,
                is_deleted  INTEGER NOT NULL DEFAULT 0,
                is_edited   INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_owner_msg ON messages(owner_id, message_id)"
        )
        await self._conn.commit()

    # ------------------------------------------------------------------ #
    # Запись новых сообщений
    # ------------------------------------------------------------------ #
    async def save_message(
        self,
        owner_id: int,
        peer_id: int,
        message_id: int,
        sender_name: str,
        text: Optional[str],
        media_path: Optional[str],
        media_type: Optional[str],
        msg_date: str,
    ) -> int:
        cursor = await self._conn.execute(
            """
            INSERT INTO messages
                (owner_id, peer_id, message_id, sender_name, text, media_path, media_type, msg_date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (owner_id, peer_id, message_id, sender_name, text, media_path, media_type, msg_date),
        )
        await self._conn.commit()
        return cursor.lastrowid

    # ------------------------------------------------------------------ #
    # Поиск для события "удаление" — чат неизвестен, ищем только по id
    # ------------------------------------------------------------------ #
    async def find_active_by_message_id(self, owner_id: int, message_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self._conn.execute(
            """
            SELECT * FROM messages
            WHERE owner_id = ? AND message_id = ? AND is_deleted = 0
            ORDER BY id DESC
            LIMIT 1
            """,
            (owner_id, message_id),
        )
        return await cursor.fetchone()

    # ------------------------------------------------------------------ #
    # Поиск для события "редактирование" — чат известен точно
    # ------------------------------------------------------------------ #
    async def find_by_peer_and_message_id(
        self, owner_id: int, peer_id: int, message_id: int
    ) -> Optional[aiosqlite.Row]:
        cursor = await self._conn.execute(
            """
            SELECT * FROM messages
            WHERE owner_id = ? AND peer_id = ? AND message_id = ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (owner_id, peer_id, message_id),
        )
        return await cursor.fetchone()

    async def get_by_id(self, row_id: int) -> Optional[aiosqlite.Row]:
        cursor = await self._conn.execute("SELECT * FROM messages WHERE id = ?", (row_id,))
        return await cursor.fetchone()

    async def mark_deleted(self, row_id: int):
        await self._conn.execute("UPDATE messages SET is_deleted = 1 WHERE id = ?", (row_id,))
        await self._conn.commit()

    async def mark_edited(self, row_id: int, new_text: Optional[str]):
        """Помечает сообщение отредактированным и обновляет текст на актуальный,
        чтобы при повторном редактировании было с чем сравнивать дальше."""
        await self._conn.execute(
            "UPDATE messages SET is_edited = 1, text = ? WHERE id = ?",
            (new_text, row_id),
        )
        await self._conn.commit()
