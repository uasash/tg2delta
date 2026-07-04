"""Telegram-сторона relay: обёртка над TDLib (python-telegram)."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Callable, Optional

from telegram.client import AuthorizationState, Telegram

from . import audio

logger = logging.getLogger(__name__)


@dataclass
class MediaInfo:
    """Скачиваемое вложение из сообщения Telegram."""

    file_id: int
    size: int          # байт; 0 = неизвестно
    viewtype: str      # ViewType Delta Chat: Image/Gif/Video/Voice/File
    caption: str


# content-тип -> (путь к файлу в content, ViewType Delta Chat)
_MEDIA_SPECS = {
    "messageDocument": (("document", "document"), "File"),
    "messageVideo": (("video", "video"), "Video"),
    "messageAudio": (("audio", "audio"), "File"),
    "messageVoiceNote": (("voice_note", "voice"), "Voice"),
    "messageAnimation": (("animation", "animation"), "Gif"),
    "messageVideoNote": (("video_note", "video"), "Video"),
}


def extract_media(content: dict) -> Optional[MediaInfo]:
    """Достать информацию о вложении, если тип сообщения поддерживается."""
    ctype = content.get("@type", "")
    caption = content.get("caption", {}).get("text", "")

    if ctype == "messagePhoto":
        sizes = content.get("photo", {}).get("sizes") or []
        if not sizes:
            return None
        f = sizes[-1]["photo"]  # последний размер — самый большой
        return MediaInfo(f["id"], f.get("size") or f.get("expected_size", 0), "Image", caption)

    spec = _MEDIA_SPECS.get(ctype)
    if not spec:
        return None
    (outer, inner), viewtype = spec
    f = content.get(outer, {}).get(inner)
    if not f:
        return None
    return MediaInfo(f["id"], f.get("size") or f.get("expected_size", 0), viewtype, caption)


def extract_text(content: dict) -> Optional[str]:
    """Достать текст из содержимого сообщения TDLib.

    Для не-текстовых сообщений возвращает заглушку с подписью (если есть),
    для служебных типов — None (не пересылать).
    """
    ctype = content.get("@type", "")
    if ctype == "messageText":
        return content.get("text", {}).get("text", "")

    caption = content.get("caption", {}).get("text", "")
    placeholders = {
        "messagePhoto": "[фото]",
        "messageVideo": "[видео]",
        "messageDocument": "[файл]",
        "messageVoiceNote": "[голосовое сообщение]",
        "messageVideoNote": "[видеосообщение]",
        "messageSticker": "[стикер]",
        "messageAnimation": "[GIF]",
        "messageAudio": "[аудио]",
        "messageLocation": "[геопозиция]",
        "messageContact": "[контакт]",
        "messagePoll": "[опрос]",
    }
    placeholder = placeholders.get(ctype)
    if placeholder is None:
        return None
    if ctype == "messageSticker":
        emoji = content.get("sticker", {}).get("emoji", "")
        if emoji:
            placeholder = f"[стикер {emoji}]"
    return f"{placeholder} {caption}".strip() if caption else placeholder


class TelegramSide:
    """Приём и отправка сообщений Telegram через TDLib."""

    def __init__(self, api_id: int, api_hash: str, phone: str,
                 database_encryption_key: str, files_directory,
                 library_path: Optional[str] = None) -> None:
        self._tg = Telegram(
            api_id=api_id,
            api_hash=api_hash,
            phone=phone,
            database_encryption_key=database_encryption_key,
            files_directory=str(files_directory),
            library_path=library_path,
            device_model="golub-relay",
            tdlib_verbosity=1,
        )
        self._secret_chats: dict = {}  # chat_id -> bool (кэш типа чата)

    def login(self) -> None:
        """Авторизация TDLib.

        При первом запуске интерактивно спросит код из Telegram (и пароль 2FA,
        если включён); дальше использует сохранённую сессию.
        """
        state = self._tg.login(blocking=True)
        if state != AuthorizationState.READY:
            raise RuntimeError(f"авторизация TDLib не завершена: {state}")
        logger.info("TDLib авторизован")

    def load_chats(self) -> None:
        """Загрузить список чатов в базу TDLib (нужно для getChat/sendMessage)."""
        result = self._tg.get_chats(limit=200)
        result.wait()
        if result.error:
            logger.warning("не удалось загрузить список чатов: %s", result.error_info)

    def add_message_handler(self, func: Callable[[dict], None]) -> None:
        """Подписаться на updateNewMessage; func получает словарь message."""

        def _handler(update: dict) -> None:
            message = update.get("message")
            if message:
                # Без содержимого — только метаданные (DESIGN.md 13).
                logger.info("updateNewMessage: chat=%s msg=%s outgoing=%s",
                            message.get("chat_id"), message.get("id"),
                            message.get("is_outgoing"))
                func(message)

        self._tg.add_message_handler(_handler)

    def add_send_succeeded_handler(self, func: Callable[[int, int, int], None]) -> None:
        """Подписаться на замену временного id отправленного сообщения настоящим.

        func(chat_id, old_message_id, new_message_id) — нужно для msg_map:
        sendMessage возвращает временный id, настоящий приходит этим событием.
        """

        def _handler(update: dict) -> None:
            message = update.get("message") or {}
            old_id = update.get("old_message_id")
            if message.get("chat_id") and old_id:
                func(message["chat_id"], old_id, message["id"])

        self._tg.add_update_handler("updateMessageSendSucceeded", _handler)

    def send_text(self, chat_id: int, text: str,
                  reply_to_msg_id: Optional[int] = None) -> int:
        """Отправить текст; вернуть (временный) id сообщения для msg_map."""
        data = {
            "chat_id": chat_id,
            "input_message_content": {
                "@type": "inputMessageText",
                "text": {"@type": "formattedText", "text": text, "entities": []},
            },
        }
        if reply_to_msg_id:
            data["reply_to"] = {"@type": "inputMessageReplyToMessage",
                                "message_id": reply_to_msg_id}
        result = self._tg.call_method("sendMessage", data)
        result.wait(raise_exc=True)
        return result.update["id"]

    def send_file(self, chat_id: int, path: str, caption: str = "",
                  viewtype: Optional[str] = None,
                  reply_to_msg_id: Optional[int] = None) -> int:
        """Отправить файл в Telegram, подобрав тип по ViewType Delta Chat."""
        vt = (viewtype or "").lower()
        content_types = {
            "image": ("inputMessagePhoto", "photo"),
            "gif": ("inputMessageAnimation", "animation"),
            "video": ("inputMessageVideo", "video"),
            "voice": ("inputMessageVoiceNote", "voice_note"),
        }
        msg_type, file_key = content_types.get(vt, ("inputMessageDocument", "document"))
        send_path = str(path)
        content = {
            "@type": msg_type,
            "caption": {"@type": "formattedText", "text": caption or "", "entities": []},
        }
        if msg_type == "inputMessageVoiceNote":
            # Telegram принимает голосовые только в OGG/Opus.
            send_path = audio.for_telegram(send_path)
            content["duration"] = audio.duration_seconds(send_path)
        content[file_key] = {"@type": "inputFileLocal", "path": send_path}
        data = {"chat_id": chat_id, "input_message_content": content}
        if reply_to_msg_id:
            data["reply_to"] = {"@type": "inputMessageReplyToMessage",
                                "message_id": reply_to_msg_id}
        result = self._tg.call_method("sendMessage", data)
        result.wait(raise_exc=True)
        if send_path != str(path):
            # TDLib дочитывает файл асинхронно при загрузке — удаляем с запасом.
            threading.Timer(300.0, audio.cleanup_converted,
                            args=(send_path, str(path))).start()
        return result.update["id"]

    def _get_message(self, chat_id: int, msg_id: int) -> Optional[dict]:
        result = self._tg.call_method("getMessage",
                                      {"chat_id": chat_id, "message_id": msg_id})
        result.wait()
        if result.error or not result.update:
            return None
        return result.update

    def message_exists(self, chat_id: int, msg_id: int) -> bool:
        """Есть ли такое сообщение в чате (валидация reply по маркеру #id)."""
        return self._get_message(chat_id, msg_id) is not None

    def get_message_text(self, chat_id: int, msg_id: int) -> Optional[str]:
        """Текст (или заглушка) сообщения — для цитаты «↩#id «...»» в дайджесте."""
        message = self._get_message(chat_id, msg_id)
        if not message:
            return None
        return extract_text(message.get("content", {}))

    def download_file(self, file_id: int) -> str:
        """Скачать файл TDLib (блокирующе) и вернуть локальный путь."""
        result = self._tg.call_method("downloadFile", {
            "file_id": file_id,
            "priority": 1,
            "offset": 0,
            "limit": 0,
            "synchronous": True,
        })
        result.wait(raise_exc=True)
        return result.update["local"]["path"]

    def delete_file(self, file_id: int) -> None:
        """Удалить файл из локального кэша TDLib (после пересылки)."""
        try:
            self._tg.call_method("deleteFile", {"file_id": file_id}).wait()
        except Exception:
            pass

    def get_chat_title(self, chat_id: int) -> Optional[str]:
        result = self._tg.get_chat(chat_id)
        result.wait()
        if result.error or not result.update:
            return None
        return result.update.get("title") or None

    def get_chat_type(self, chat_id: int) -> Optional[str]:
        """Тип чата: chatTypePrivate, chatTypeBasicGroup, chatTypeSupergroup..."""
        result = self._tg.get_chat(chat_id)
        result.wait()
        if result.error or not result.update:
            return None
        return result.update.get("type", {}).get("@type")

    def _chat_info(self, chat_id: int) -> dict:
        result = self._tg.get_chat(chat_id)
        result.wait()
        if result.error or not result.update:
            return {}
        return result.update

    def is_channel(self, chat_id: int) -> bool:
        """Является ли чат каналом (широковещательным, без возможности ответить)."""
        chat_type = self._chat_info(chat_id).get("type", {})
        return chat_type.get("@type") == "chatTypeSupergroup" and chat_type.get("is_channel", False)

    def is_secret_chat(self, chat_id: int) -> bool:
        """Секретный чат TDLib (E2E; id отрицательный, но по сути личный диалог)."""
        if chat_id > 0:
            return False
        cached = self._secret_chats.get(chat_id)
        if cached is None:
            cached = self.get_chat_type(chat_id) == "chatTypeSecret"
            self._secret_chats[chat_id] = cached
        return cached

    def search_contact(self, query: str) -> Optional[int]:
        """Найти контакт по имени/username; user_id лучшего совпадения или None."""
        result = self._tg.call_method("searchContacts", {"query": query, "limit": 5})
        result.wait()
        if result.error or not result.update:
            return None
        ids = result.update.get("user_ids") or []
        return ids[0] if ids else None

    def create_secret_chat(self, user_id: int) -> int:
        """Создать секретный чат с пользователем; вернуть chat_id нового чата."""
        result = self._tg.call_method("createNewSecretChat", {"user_id": user_id})
        result.wait(raise_exc=True)
        chat_id = result.update["id"]
        self._secret_chats[chat_id] = True
        return chat_id

    def get_user_name(self, user_id: int) -> Optional[str]:
        result = self._tg.get_user(user_id)
        result.wait()
        if result.error or not result.update:
            return None
        user = result.update
        name = " ".join(
            part for part in (user.get("first_name"), user.get("last_name")) if part
        ).strip()
        return name or user.get("usernames", {}).get("editable_username") or None

    def get_messages_after(self, chat_id: int, after_message_id: int, limit: int = 100) -> list:
        """Сообщения чата новее указанного message_id (для досылки после рестарта).

        Возвращает список message-словарей в порядке возрастания id.
        """
        collected: dict = {}
        from_id = after_message_id
        for _ in range(20):  # верхняя граница на случай очень длинной истории
            result = self._tg.get_chat_history(
                chat_id=chat_id,
                from_message_id=from_id,
                offset=-limit,
                limit=limit,
            )
            result.wait()
            if result.error or not result.update:
                break
            messages = result.update.get("messages") or []
            new = [m for m in messages if m["id"] > after_message_id and m["id"] not in collected]
            if not new:
                break
            for m in new:
                collected[m["id"]] = m
            newest = max(m["id"] for m in new)
            if newest == from_id:
                break
            from_id = newest
        return [collected[mid] for mid in sorted(collected)]

    def idle(self) -> None:
        """Блокироваться до сигнала завершения."""
        self._tg.idle()

    def stop(self) -> None:
        self._tg.stop()
