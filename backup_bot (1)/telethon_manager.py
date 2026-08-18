"""
telethon_manager.py
--------------------
Здесь живёт вся логика "юзер-ботов" на Telethon:
  * пошаговая авторизация аккаунта (телефон -> код -> пароль 2FA);
  * хранение по одному независимому TelegramClient на пользователя;
  * подписка на события NewMessage / MessageDeleted / MessageEdited;
  * кэширование входящих сообщений (текст, фото, видеокружки) в БД и на диск;
  * отправка уведомлений через главного бота (aiogram) при удалении/правке.

Один экземпляр UserClientManager создаётся один раз при старте приложения
и хранит в себе словари активных и "ожидающих ввода кода" клиентов.
"""

import logging
import os
from typing import Dict, Optional

from telethon import TelegramClient, events
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
    FloodWaitError,
    AuthKeyUnregisteredError,
    UserDeactivatedError,
    RPCError,
)
from aiogram import Bot
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile

from config import API_ID, API_HASH, SESSIONS_DIR, DOWNLOADS_DIR
from database import Database

logger = logging.getLogger("telethon_manager")


class UserClientManager:
    def __init__(self, bot: Bot, db: Database):
        self.bot = bot
        self.db = db

        # Полностью авторизованные и работающие клиенты: {chat_id: TelegramClient}
        self.clients: Dict[int, TelegramClient] = {}

        # Клиенты, которые находятся в процессе логина (введён телефон,
        # ждём код/пароль): {chat_id: {"client":..., "phone":..., "phone_code_hash":...}}
        self.pending: Dict[int, dict] = {}

        os.makedirs(SESSIONS_DIR, exist_ok=True)
        os.makedirs(DOWNLOADS_DIR, exist_ok=True)

    # ==================================================================== #
    # Восстановление ранее авторизованных сессий при запуске скрипта
    # ==================================================================== #
    async def load_existing_sessions(self):
        if not os.path.isdir(SESSIONS_DIR):
            return

        for filename in os.listdir(SESSIONS_DIR):
            if not filename.endswith(".session"):
                continue
            # имя файла: user_{chat_id}.session
            try:
                chat_id = int(filename.removeprefix("user_").removesuffix(".session"))
            except ValueError:
                continue

            session_path = os.path.join(SESSIONS_DIR, f"user_{chat_id}")
            client = TelegramClient(session_path, API_ID, API_HASH)
            try:
                await client.connect()
                if not await client.is_user_authorized():
                    raise AuthKeyUnregisteredError(request=None)

                await self._register_handlers(client, chat_id)
                self.clients[chat_id] = client
                logger.info("Сессия пользователя %s успешно восстановлена", chat_id)

            except (AuthKeyUnregisteredError, UserDeactivatedError) as e:
                logger.warning("Сессия пользователя %s недействительна: %s", chat_id, e)
                await self._handle_broken_session(chat_id, session_path)

            except Exception as e:
                logger.exception("Не удалось восстановить сессию %s: %s", chat_id, e)
                await self._handle_broken_session(chat_id, session_path)

    async def _handle_broken_session(self, chat_id: int, session_path: str):
        """Сообщает пользователю, что сессия «слетела», и удаляет битый файл,
        чтобы он мог заново пройти /start -> авторизацию."""
        for ext in (".session", ".session-journal"):
            path = session_path + ext
            if os.path.exists(path):
                os.remove(path)
        try:
            await self.bot.send_message(
                chat_id,
                "⚠️ Сессия вашего аккаунта стала недействительной "
                "(вероятно, вы вышли из сеанса в настройках Telegram).\n"
                "Отправьте /start, чтобы подключить аккаунт заново.",
            )
        except Exception:
            pass  # пользователь мог заблокировать бота — просто игнорируем

    # ==================================================================== #
    # Шаг 1: пользователь ввёл номер телефона
    # ==================================================================== #
    async def start_login(self, chat_id: int, phone: str) -> None:
        session_path = os.path.join(SESSIONS_DIR, f"user_{chat_id}")
        client = TelegramClient(session_path, API_ID, API_HASH)
        await client.connect()

        sent = await client.send_code_request(phone)
        self.pending[chat_id] = {
            "client": client,
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
        }

    # ==================================================================== #
    # Шаг 2: пользователь ввёл код из Telegram
    # Возвращает: "ok" | "need_password"
    # Бросает исключения PhoneCodeInvalidError / PhoneCodeExpiredError / FloodWaitError
    # ==================================================================== #
    async def submit_code(self, chat_id: int, code: str) -> str:
        state = self.pending.get(chat_id)
        if not state:
            raise RuntimeError("Нет активной попытки авторизации. Начните заново с /start")

        client: TelegramClient = state["client"]
        try:
            await client.sign_in(
                phone=state["phone"],
                code=code,
                phone_code_hash=state["phone_code_hash"],
            )
        except SessionPasswordNeededError:
            return "need_password"

        await self._finalize_login(chat_id)
        return "ok"

    # ==================================================================== #
    # Шаг 3 (если включена 2FA): пользователь ввёл облачный пароль
    # ==================================================================== #
    async def submit_password(self, chat_id: int, password: str) -> None:
        state = self.pending.get(chat_id)
        if not state:
            raise RuntimeError("Нет активной попытки авторизации. Начните заново с /start")

        client: TelegramClient = state["client"]
        await client.sign_in(password=password)  # бросит PasswordHashInvalidError если пароль неверный
        await self._finalize_login(chat_id)

    async def _finalize_login(self, chat_id: int):
        """Переносит клиента из "pending" в рабочий пул и подписывает на события."""
        state = self.pending.pop(chat_id)
        client: TelegramClient = state["client"]
        await self._register_handlers(client, chat_id)
        self.clients[chat_id] = client
        logger.info("Пользователь %s успешно авторизовал аккаунт", chat_id)

    def cancel_login(self, chat_id: int):
        """Отмена процесса авторизации (например, пользователь передумал)."""
        state = self.pending.pop(chat_id, None)
        if state:
            client: TelegramClient = state["client"]
            client.loop.create_task(client.disconnect())

    def is_connected(self, chat_id: int) -> bool:
        return chat_id in self.clients

    # ==================================================================== #
    # Подписка юзер-клиента на события своего аккаунта
    # ==================================================================== #
    async def _register_handlers(self, client: TelegramClient, chat_id: int):

        @client.on(events.NewMessage(incoming=True))
        async def on_new_message(event):
            try:
                if not event.is_private:
                    return  # бэкапим только личные сообщения, не группы/каналы

                msg = event.message
                sender = await event.get_sender()
                sender_name = getattr(sender, "username", None) or getattr(sender, "first_name", "неизвестно")

                media_path = None
                media_type = None

                if msg.photo:
                    media_type = "photo"
                    folder = os.path.join(DOWNLOADS_DIR, str(chat_id))
                    os.makedirs(folder, exist_ok=True)
                    media_path = os.path.join(folder, f"{msg.id}.jpg")
                    await msg.download_media(file=media_path)

                elif msg.video_note:
                    media_type = "video_note"
                    folder = os.path.join(DOWNLOADS_DIR, str(chat_id))
                    os.makedirs(folder, exist_ok=True)
                    media_path = os.path.join(folder, f"{msg.id}.mp4")
                    await msg.download_media(file=media_path)

                await self.db.save_message(
                    owner_id=chat_id,
                    peer_id=event.chat_id,
                    message_id=msg.id,
                    sender_name=str(sender_name),
                    text=msg.raw_text,
                    media_path=media_path,
                    media_type=media_type,
                    msg_date=str(msg.date),
                )
            except Exception:
                logger.exception("Ошибка кэширования нового сообщения для %s", chat_id)

        @client.on(events.MessageDeleted())
        async def on_deleted(event):
            try:
                # В личных чатах Telegram не сообщает peer_id при удалении —
                # ищем только по owner_id + message_id среди всех диалогов.
                for message_id in event.deleted_ids:
                    row = await self.db.find_active_by_message_id(chat_id, message_id)
                    if row is None:
                        continue
                    await self.db.mark_deleted(row["id"])
                    await self._notify(chat_id, row["id"], deleted=True)
            except Exception:
                logger.exception("Ошибка обработки удаления сообщения для %s", chat_id)

        @client.on(events.MessageEdited())
        async def on_edited(event):
            try:
                if not event.is_private:
                    return
                msg = event.message
                row = await self.db.find_by_peer_and_message_id(chat_id, event.chat_id, msg.id)
                if row is None:
                    return
                if row["text"] == msg.raw_text:
                    return  # текст не изменился (например, изменился только "прочитано")

                old_text = row["text"]
                await self.db.mark_edited(row["id"], msg.raw_text)
                await self._notify(chat_id, row["id"], deleted=False, old_text_override=old_text)
            except Exception:
                logger.exception("Ошибка обработки редактирования сообщения для %s", chat_id)

    # ==================================================================== #
    # Уведомление владельца через главного бота
    # ==================================================================== #
    async def _notify(self, chat_id: int, row_id: int, deleted: bool, old_text_override: Optional[str] = None):
        text = "🗑️ Собеседник удалил сообщение" if deleted else "✏️ Собеседник изменил сообщение"
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Показать →", callback_data=f"show:{row_id}")]]
        )
        try:
            await self.bot.send_message(chat_id, text, reply_markup=keyboard)
        except Exception:
            logger.exception("Не удалось отправить уведомление пользователю %s", chat_id)

    # ==================================================================== #
    # Раскрытие содержимого по кнопке "Показать →" (вызывается из main.py)
    # ==================================================================== #
    async def reveal(self, chat_id: int, row_id: int, header: str):
        row = await self.db.get_by_id(row_id)
        if row is None:
            return None
        return row
