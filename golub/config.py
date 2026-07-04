"""Загрузка и валидация конфигурации relay из TOML-файла."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


class ConfigError(Exception):
    """Ошибка конфигурации."""


@dataclass
class TelegramConfig:
    api_id: int
    api_hash: str
    phone: str
    database_encryption_key: str
    # Путь к libtdjson, если бандл из python-telegram не подходит платформе
    # (например, macOS на Apple Silicon: brew install tdlib).
    library_path: Optional[str] = None


@dataclass
class BotEmailConfig:
    addr: str
    password: str
    imap_server: Optional[str] = None
    imap_port: Optional[int] = None
    smtp_server: Optional[str] = None
    smtp_port: Optional[int] = None


@dataclass
class UserMailboxCleanup:
    """Данные для чистки ящика пользователя (опционально)."""

    password: str
    imap_server: str = "imap.yandex.ru"
    keep_days: int = 7


@dataclass
class Config:
    data_dir: Path
    telegram: TelegramConfig
    bot_email: BotEmailConfig
    user_addr: str
    user_cleanup: Optional[UserMailboxCleanup] = None
    max_media_mb: int = 20
    # Батчинг исходящих писем (лимит SMTP Яндекса ~300/сутки).
    min_send_interval: int = 15
    daily_email_budget: int = 250
    # Пересылать ли группы Telegram (личные диалоги идут всегда).
    forward_groups: bool = False

    tdlib_dir: Path = field(init=False)
    dc_accounts_dir: Path = field(init=False)
    db_path: Path = field(init=False)

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        self.tdlib_dir = self.data_dir / "tdlib"
        self.dc_accounts_dir = self.data_dir / "deltachat"
        self.db_path = self.data_dir / "bridge.sqlite"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.tdlib_dir.mkdir(parents=True, exist_ok=True)
        self.dc_accounts_dir.mkdir(parents=True, exist_ok=True)


def _require(section: dict, section_name: str, key: str):
    value = section.get(key)
    if value in (None, "", 0):
        raise ConfigError(f"в конфиге не заполнено [{section_name}] {key}")
    return value


def load_config(path) -> Config:
    """Прочитать config.toml и вернуть валидированный Config."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"конфиг {path} не найден; скопируйте config.example.toml в config.toml и заполните"
        )
    with path.open("rb") as f:
        raw = tomllib.load(f)

    tg = raw.get("telegram", {})
    bot = raw.get("bot_email", {})
    user = raw.get("user", {})
    relay = raw.get("relay", {})

    telegram = TelegramConfig(
        api_id=int(_require(tg, "telegram", "api_id")),
        api_hash=str(_require(tg, "telegram", "api_hash")),
        phone=str(_require(tg, "telegram", "phone")),
        database_encryption_key=str(_require(tg, "telegram", "database_encryption_key")),
        library_path=tg.get("library_path"),
    )
    bot_email = BotEmailConfig(
        addr=str(_require(bot, "bot_email", "addr")),
        password=str(_require(bot, "bot_email", "password")),
        imap_server=bot.get("imap_server"),
        imap_port=bot.get("imap_port"),
        smtp_server=bot.get("smtp_server"),
        smtp_port=bot.get("smtp_port"),
    )
    user_addr = str(_require(user, "user", "addr"))
    if user_addr.lower() == bot_email.addr.lower():
        raise ConfigError(
            "адрес пользователя и адрес бота совпадают; Delta Chat требует два разных ящика"
        )

    user_cleanup = None
    if user.get("password"):
        user_cleanup = UserMailboxCleanup(
            password=str(user["password"]),
            imap_server=str(user.get("imap_server", "imap.yandex.ru")),
            keep_days=int(user.get("keep_days", 7)),
        )

    return Config(
        data_dir=relay.get("data_dir", "./data"),
        telegram=telegram,
        bot_email=bot_email,
        user_addr=user_addr,
        user_cleanup=user_cleanup,
        max_media_mb=int(relay.get("max_media_mb", 20)),
        min_send_interval=int(relay.get("min_send_interval", 15)),
        daily_email_budget=int(relay.get("daily_email_budget", 250)),
        forward_groups=bool(relay.get("forward_groups", False)),
    )
