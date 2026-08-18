"""
main.py
-------
Точка входа. Главный бот на aiogram:
  1. Проверяет whitelist (users.txt) — чужим пользователям не отвечает вообще.
  2. По команде /start предлагает подключить Telegram-аккаунт.
  3. Пошагово (FSM) запрашивает телефон -> код -> пароль 2FA (если нужен).
  4. Обрабатывает нажатие инлайн-кнопки "Показать →" — раскрывает удалённый/
     изменённый текст или присылает ранее скачанное медиа.

Запуск:
    python main.py
"""

import asyncio
import logging
import os

from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Filter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    FSInputFile,
)
from telethon.errors import (
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
    FloodWaitError,
    PhoneNumberInvalidError,
)

from config import BOT_TOKEN, USERS_FILE, MAX_WHITELIST_USERS, DB_PATH
from database import Database
from telethon_manager import UserClientManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("main")


# ========================================================================== #
# Whitelist
# ========================================================================== #
def load_whitelist() -> set[int]:
    """Читает users.txt: по одному Telegram ID на строку.
    Пустые строки и строки, начинающиеся с '#', игнорируются."""
    if not os.path.exists(USERS_FILE):
        logger.warning("Файл %s не найден — whitelist пуст, никто не сможет пользоваться ботом.", USERS_FILE)
        return set()

    ids: list[int] = []
    with open(USERS_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                ids.append(int(line))
            except ValueError:
                logger.warning("Некорректная строка в %s: %r — пропущена", USERS_FILE, line)

    if len(ids) > MAX_WHITELIST_USERS:
        logger.warning(
            "В %s указано %d пользователей, лимит — %d. Будут учтены только первые %d.",
            USERS_FILE, len(ids), MAX_WHITELIST_USERS, MAX_WHITELIST_USERS,
        )
        ids = ids[:MAX_WHITELIST_USERS]

    return set(ids)


WHITELIST: set[int] = load_whitelist()


class IsWhitelisted(Filter):
    """Пропускает обновление дальше только если отправитель есть в whitelist.
    Если фильтр возвращает False, aiogram просто не вызовет ни один хендлер —
    то есть бот "полностью игнорирует" чужого пользователя, как и требуется в ТЗ."""

    async def __call__(self, event: Message | CallbackQuery) -> bool:
        user = event.from_user
        return user is not None and user.id in WHITELIST


# ========================================================================== #
# FSM состояния процесса авторизации
# ========================================================================== #
class AuthStates(StatesGroup):
    waiting_phone = State()
    waiting_code = State()
    waiting_password = State()


router = Router()
router.message.filter(IsWhitelisted())
router.callback_query.filter(IsWhitelisted())


# ========================================================================== #
# /start
# ========================================================================== #
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext, manager: UserClientManager):
    await state.clear()

    if manager.is_connected(message.chat.id):
        await message.answer(
            "✅ Ваш аккаунт уже подключён и отслеживается.\n"
            "Если сообщения удаляют или редактируют — вы получите уведомление здесь."
        )
        return

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔗 Подключить аккаунт", callback_data="connect_account")]]
    )
    await message.answer(
        "Привет! Я сохраняю копии ваших входящих сообщений и уведомляю, "
        "если собеседник что-то удалил или изменил.\n\n"
        "Чтобы начать — подключите свой Telegram-аккаунт.",
        reply_markup=keyboard,
    )


@router.callback_query(F.data == "connect_account")
async def cb_connect_account(call: CallbackQuery, state: FSMContext):
    await call.message.edit_reply_markup(reply_markup=None)
    await call.message.answer(
        "Введите номер телефона в международном формате, например:\n<code>+79991234567</code>"
    )
    await state.set_state(AuthStates.waiting_phone)
    await call.answer()


# ========================================================================== #
# Шаг 1: телефон
# ========================================================================== #
@router.message(AuthStates.waiting_phone)
async def process_phone(message: Message, state: FSMContext, manager: UserClientManager):
    phone = message.text.strip()
    await message.answer("⏳ Отправляю код подтверждения...")

    try:
        await manager.start_login(message.chat.id, phone)
    except PhoneNumberInvalidError:
        await message.answer("❌ Некорректный номер телефона. Попробуйте ещё раз (в формате +79991234567).")
        return
    except FloodWaitError as e:
        await message.answer(f"⚠️ Слишком много попыток. Telegram просит подождать {e.seconds} секунд.")
        await state.clear()
        return
    except Exception as e:
        logger.exception("Ошибка при запросе кода для %s", message.chat.id)
        await message.answer(f"❌ Не удалось отправить код: {e}\nПопробуйте позже через /start.")
        await state.clear()
        return

    await state.update_data(phone=phone)
    await state.set_state(AuthStates.waiting_code)
    await message.answer("📩 Код отправлен в Telegram. Введите его сюда (только цифры).")


# ========================================================================== #
# Шаг 2: код подтверждения
# ========================================================================== #
@router.message(AuthStates.waiting_code)
async def process_code(message: Message, state: FSMContext, manager: UserClientManager):
    code = message.text.strip()

    try:
        result = await manager.submit_code(message.chat.id, code)
    except PhoneCodeInvalidError:
        await message.answer("❌ Неверный код. Попробуйте ввести ещё раз.")
        return
    except PhoneCodeExpiredError:
        await message.answer("❌ Код устарел. Начните заново: отправьте /start.")
        await state.clear()
        return
    except Exception as e:
        logger.exception("Ошибка при вводе кода для %s", message.chat.id)
        await message.answer(f"❌ Ошибка авторизации: {e}\nНачните заново: /start")
        await state.clear()
        return

    if result == "need_password":
        await state.set_state(AuthStates.waiting_password)
        await message.answer("🔒 На аккаунте включена двухфакторная защита. Введите облачный пароль.")
        return

    await state.clear()
    await message.answer("✅ Аккаунт успешно подключён! Теперь я слежу за удалениями и правками сообщений.")


# ========================================================================== #
# Шаг 3: пароль 2FA (если требуется)
# ========================================================================== #
@router.message(AuthStates.waiting_password)
async def process_password(message: Message, state: FSMContext, manager: UserClientManager):
    password = message.text

    try:
        await manager.submit_password(message.chat.id, password)
    except PasswordHashInvalidError:
        await message.answer("❌ Неверный пароль. Попробуйте ещё раз.")
        return
    except Exception as e:
        logger.exception("Ошибка при вводе пароля для %s", message.chat.id)
        await message.answer(f"❌ Ошибка авторизации: {e}\nНачните заново: /start")
        await state.clear()
        return

    await state.clear()
    await message.answer("✅ Аккаунт успешно подключён! Теперь я слежу за удалениями и правками сообщений.")


# ========================================================================== #
# Кнопка "Показать →"
# ========================================================================== #
@router.callback_query(F.data.startswith("show:"))
async def cb_show(call: CallbackQuery, manager: UserClientManager):
    try:
        row_id = int(call.data.split(":", 1)[1])
    except (IndexError, ValueError):
        await call.answer("Некорректные данные", show_alert=True)
        return

    row = await manager.db.get_by_id(row_id)
    if row is None:
        await call.answer("Запись не найдена или уже удалена из кэша", show_alert=True)
        return

    header = "🗑️ Удалённое сообщение:" if not row["is_edited"] else "✏️ Было изменено. Исходный текст:"

    try:
        if row["media_path"] and os.path.exists(row["media_path"]):
            if row["media_type"] == "photo":
                await call.message.answer_photo(FSInputFile(row["media_path"]), caption=row["text"] or "")
            elif row["media_type"] == "video_note":
                await call.message.answer_video_note(FSInputFile(row["media_path"]))
                if row["text"]:
                    await call.message.answer(row["text"])
            await call.message.edit_reply_markup(reply_markup=None)
        else:
            content = row["text"] if row["text"] else "<сообщение было пустым или без текста>"
            await call.message.edit_text(f"{header}\n\n{content}")
    except Exception:
        logger.exception("Ошибка при раскрытии сообщения id=%s", row_id)
        await call.answer("Не удалось показать содержимое (файл мог быть удалён с диска).", show_alert=True)
        return

    await call.answer()


# ========================================================================== #
# Точка входа
# ========================================================================== #
async def main():
    if not WHITELIST:
        logger.warning(
            "Whitelist пуст! Заполните %s (по одному Telegram ID на строку, максимум %d).",
            USERS_FILE, MAX_WHITELIST_USERS,
        )

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    db = Database(DB_PATH)
    await db.connect()

    manager = UserClientManager(bot, db)

    # прокидываем manager во все хендлеры как зависимость aiogram
    dp["manager"] = manager

    dp.include_router(router)

    logger.info("Восстанавливаю ранее авторизованные сессии...")
    await manager.load_existing_sessions()
    logger.info("Готово. Активных сессий: %d", len(manager.clients))

    try:
        await dp.start_polling(bot)
    finally:
        await db.close()
        for client in manager.clients.values():
            await client.disconnect()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
