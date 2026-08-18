"""
config.py
---------
Центральный файл настроек. Значения можно задать либо прямо здесь,
либо через переменные окружения (что безопаснее — токен и api_hash
не попадут в git).
"""

import os

# === Настройки главного бота (aiogram) ===
# Токен получают у @BotFather
BOT_TOKEN = os.getenv("BOT_TOKEN", "8991274015:AAEv7BgGGKw0NtfllW4hcFsocqWMAe4q-DA")

# === Настройки Telegram API для Telethon (юзер-клиентов) ===
# api_id и api_hash получают на https://my.telegram.org -> API development tools
API_ID = int(os.getenv("API_ID", "37983668"))
API_HASH = os.getenv("API_HASH", "2cf21323d45eda1a784f19a1697a86f3")

# === Пути ===
USERS_FILE = "users.txt"          # whitelist разрешённых Telegram ID
SESSIONS_DIR = "sessions"          # .session файлы Telethon (по одному на пользователя)
DOWNLOADS_DIR = "downloads"        # медиа (фото / видеокружки), скачанные из чатов
DB_PATH = "storage.db"             # SQLite база с кэшем сообщений

# === Ограничения ===
MAX_WHITELIST_USERS = 50           # максимум строк (пользователей) в users.txt
