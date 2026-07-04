"""Мост между Telegram и Delta Chat.

Логика намеренно не знает деталей TDLib и deltachat-rpc: обе стороны
передаются как объекты с узким интерфейсом (см. telegram_side / delta_side),
что позволяет тестировать мост на подделках.
"""

from __future__ import annotations

import logging
import re

from . import audio
from .db import BridgeDB
from .telegram_side import extract_media, extract_text

logger = logging.getLogger(__name__)

DEFAULT_MAX_MEDIA_MB = 20

HELP_TEXT = (
    "Это relay-бот Golub: мост между Telegram и Delta Chat.\n"
    "Каждый телеграм-диалог появится здесь отдельной группой — "
    "отвечайте прямо в группе, сообщение уйдёт собеседнику в Telegram.\n\n"
    "Команды (пишите сюда, в этот чат):\n"
    "вкл — включить пересылку из Telegram\n"
    "выкл — выключить (дома, когда Telegram и так под рукой)\n"
    "статус — состояние моста и расход писем за сутки\n"
    "секрет <имя> — создать секретный чат Telegram с контактом\n\n"
    "Ответы: свайп-ответ на отдельное письмо уходит настоящим reply в Telegram; "
    "чтобы ответить на строку дайджеста — начните сообщение с её маркера, "
    "например: «#46 давай в среду»."
)

# Маркер адресного ответа на строку дайджеста: «#46 текст ответа».
_REPLY_MARKER = re.compile(r"#(\d+)\s+")
# Максимальная длина цитаты в текстовой ссылке «↩#id «...»».
_QUOTE_SNIPPET_LEN = 60

# Команды управления в личном чате с ботом.
_CMD_ON = {"вкл", "он", "on", "/on", "старт", "start", "/start"}
_CMD_OFF = {"выкл", "off", "/off", "стоп", "stop", "/stop"}
_CMD_STATUS = {"статус", "status", "/status"}

PAUSED_KEY = "bridge_paused"


class Bridge:
    """Переносит сообщения между Telegram (tg) и Delta Chat (dc)."""

    def __init__(self, db: BridgeDB, tg, dc, batcher=None,
                 max_media_mb: int = DEFAULT_MAX_MEDIA_MB,
                 forward_groups: bool = True) -> None:
        self.db = db
        self.tg = tg
        self.dc = dc
        # Без батчера каждое сообщение = отдельное письмо (используется в тестах
        # и для досылки); с батчером — дайджесты и дневной бюджет писем.
        self.batcher = batcher
        self.max_media_bytes = max_media_mb * 1024 * 1024
        self.forward_groups = forward_groups

    # --- Telegram -> телефон (DESIGN.md 8.1) ---

    def on_tg_message(self, message: dict) -> None:
        """Обработать входящее сообщение Telegram (updateNewMessage)."""
        try:
            self._forward_tg_message(message)
        except Exception:
            logger.exception("не удалось переслать сообщение Telegram msg_id=%s",
                             message.get("id"))

    def _forward_tg_message(self, message: dict) -> None:
        if message.get("is_outgoing"):
            return
        chat_id = message["chat_id"]
        msg_id = message["id"]

        # Дедуп: письмо уже могло уйти до рестарта.
        if msg_id <= self.db.get_cursor(chat_id):
            return

        # Мост выключен командой «выкл»: пропускаем без пересылки (пользователь
        # дома и читает Telegram напрямую; курсор двигаем, чтобы после «вкл»
        # не хлынуло всё прочитанное).
        if self.is_paused():
            self.db.advance_cursor(chat_id, msg_id)
            return

        # Секретные чаты — по сути личные диалоги (E2E, 1:1): тот же приоритет.
        is_direct = chat_id > 0 or self.tg.is_secret_chat(chat_id)

        # Каналы не пересылаем никогда; группы — только если включены в конфиге
        # (экономия дневного лимита писем, см. forward_groups).
        if not is_direct and (not self.forward_groups or self.tg.is_channel(chat_id)):
            self.db.advance_cursor(chat_id, msg_id)
            return

        content = message.get("content", {})
        sender = "" if is_direct else self._sender_name(message)

        album_id = str(message.get("media_album_id") or "")
        media_result = self._forward_tg_media(chat_id, msg_id, content, sender, album_id)
        if media_result == "done":
            return
        if media_result == "blocked":
            return  # бюджет групп исчерпан: курсор не двигаем, файл доедет позже
        # media_result == "text": не медиа, либо файл непересылаем (размер,
        # ошибка скачивания) — только тогда уместна текстовая заглушка.

        text = extract_text(content)
        if text is None or text == "":
            self.db.advance_cursor(chat_id, msg_id)
            return

        # Ответ в Telegram: если оригинал ушёл отдельным письмом — настоящая
        # цитата; иначе точная текстовая ссылка «↩#id «...»» (без догадок).
        replied_id = self._replied_msg_id(message)
        quoted_dc = self.db.get_dc_msg(chat_id, replied_id) if replied_id else None
        clean = f"{sender}: {text}" if sender else text
        ref_line = clean
        if replied_id:
            ref = f"↩#{replied_id}"
            snippet = self.tg.get_message_text(chat_id, replied_id)
            if snippet:
                snippet = " ".join(snippet.split())  # без переносов строк
                if len(snippet) > _QUOTE_SNIPPET_LEN:
                    snippet = snippet[:_QUOTE_SNIPPET_LEN - 1] + "…"
                ref += f" «{snippet}»"
            ref_line = f"{sender} {ref}: {text}" if sender else f"{ref}: {text}"

        dc_chat_id = self._dc_chat_for(chat_id)
        if self.batcher is not None:
            accepted = self.batcher.submit_text(
                dc_chat_id=dc_chat_id, tg_chat_id=chat_id, msg_id=msg_id,
                line=ref_line, private=is_direct,
                immediate_line=clean if quoted_dc else ref_line,
                quoted_dc_msg_id=quoted_dc,
            )
            if not accepted:
                # Бюджет писем исчерпан; курсор не двигаем — доставится позже.
                return
            logger.info("TG -> DC: чат %s, сообщение %s принято к доставке в группу %s",
                        chat_id, msg_id, dc_chat_id)
            return
        if quoted_dc:
            dc_msg_id = self.dc.send_text(dc_chat_id, clean, quoted_msg_id=quoted_dc)
        else:
            dc_msg_id = self.dc.send_text(dc_chat_id, ref_line)
        self.db.save_msg_map(chat_id, msg_id, dc_msg_id)
        self.db.advance_cursor(chat_id, msg_id)
        logger.info("TG -> DC: чат %s, сообщение %s доставлено в группу %s",
                    chat_id, msg_id, dc_chat_id)

    @staticmethod
    def _replied_msg_id(message: dict):
        """id сообщения, на которое отвечают (в том же чате), или None."""
        rt = message.get("reply_to") or {}
        if rt.get("@type") == "messageReplyToMessage":
            if rt.get("chat_id") and rt["chat_id"] != message["chat_id"]:
                return None  # ответ на сообщение из другого чата — не адресуем
            return rt.get("message_id")
        return message.get("reply_to_message_id") or None

    def _forward_tg_media(self, chat_id: int, msg_id: int, content: dict,
                          sender: str, album_id: str = "") -> str:
        """Переслать вложение настоящим файлом (сразу или через очередь батчера).

        Возвращает:
        - "done" — вложение отправлено или поставлено в очередь;
        - "text" — файла нет или он непересылаем (не медиа, превышен размер,
          не скачался) — только в этом случае уместна текстовая заглушка;
        - "blocked" — дневной бюджет групп исчерпан: курсор не двигать,
          вложение доедет файлом после сброса бюджета.
        """
        media = extract_media(content)
        if media is None:
            return "text"
        if media.size > self.max_media_bytes:
            logger.info("вложение чата %s больше лимита (%d байт) — шлю заглушку",
                        chat_id, media.size)
            return "text"
        is_direct = chat_id > 0 or self.tg.is_secret_chat(chat_id)
        try:
            path = self.tg.download_file(media.file_id)
        except Exception:
            logger.exception("не удалось скачать вложение из чата %s", chat_id)
            return "text"

        caption = media.caption
        if sender:
            caption = f"{sender}: {caption}" if caption else f"{sender}:"

        # Голосовые Telegram — OGG/Opus; перекодируем в M4A, чтобы Delta Chat
        # на телефоне играл их как голосовые, а не показывал файлом.
        send_path = audio.for_deltachat(path) if media.viewtype == "Voice" else path

        def _cleanup(fid=media.file_id, converted=send_path, original=path):
            self.tg.delete_file(fid)  # кэш TDLib
            audio.cleanup_converted(converted, original)

        dc_chat_id = self._dc_chat_for(chat_id)
        if self.batcher is not None:
            accepted = self.batcher.submit_file(
                dc_chat_id=dc_chat_id, tg_chat_id=chat_id, msg_id=msg_id,
                path=send_path, caption=caption, viewtype=media.viewtype,
                private=is_direct, album_id=album_id, cleanup=_cleanup,
            )
            if not accepted:
                _cleanup()  # скачаем заново при досылке
                return "blocked"
            logger.info("TG -> DC: чат %s, вложение %s (%s) принято к доставке в группу %s",
                        chat_id, msg_id, media.viewtype, dc_chat_id)
            return "done"
        dc_msg_id = self.dc.send_file(dc_chat_id, send_path, caption, media.viewtype)
        self.db.save_msg_map(chat_id, msg_id, dc_msg_id)
        self.db.advance_cursor(chat_id, msg_id)
        _cleanup()
        logger.info("TG -> DC: чат %s, вложение %s (%s) доставлено в группу %s",
                    chat_id, msg_id, media.viewtype, dc_chat_id)
        return "done"

    def _dc_chat_for(self, tg_chat_id: int) -> int:
        """Найти или создать группу Delta Chat для телеграм-диалога."""
        dc_chat_id = self.db.get_dc_chat(tg_chat_id)
        if dc_chat_id is not None:
            return dc_chat_id
        title = self.tg.get_chat_title(tg_chat_id) or f"Telegram {tg_chat_id}"
        if self.tg.is_secret_chat(tg_chat_id):
            title = f"🔒 {title}"
        dc_chat_id = self.dc.create_group_for_dialog(title)
        self.db.map_chats(tg_chat_id, dc_chat_id, title)
        logger.info("создана группа Delta Chat %s для телеграм-чата %s (%s)",
                    dc_chat_id, tg_chat_id, title)
        return dc_chat_id

    def _sender_name(self, message: dict) -> str:
        sender = message.get("sender_id", {})
        if sender.get("@type") != "messageSenderUser":
            return ""
        user_id = sender["user_id"]
        name = self.db.get_contact_name(user_id)
        if name:
            return name
        name = self.tg.get_user_name(user_id) or ""
        if name:
            self.db.save_contact_name(user_id, name)
        return name

    # --- телефон -> Telegram (DESIGN.md 8.2) ---

    def on_dc_message(self, snapshot) -> None:
        """Обработать входящее сообщение Delta Chat (от пользователя с телефона)."""
        try:
            self._forward_dc_message(snapshot)
        except Exception:
            logger.exception("не удалось переслать сообщение Delta Chat msg_id=%s",
                             getattr(snapshot, "id", None))

    def _forward_dc_message(self, snapshot) -> None:
        if not self.dc.is_from_user(snapshot):
            logger.warning("сообщение Delta Chat %s не с адреса пользователя — игнорирую",
                           snapshot.id)
            return
        # Дедуп: почта может доставить письмо повторно.
        if self.db.is_dc_seen(snapshot.id):
            return

        tg_chat_id = self.db.get_tg_chat(snapshot.chat_id)
        if tg_chat_id is None:
            # Личный чат с ботом: команды управления, иначе — справка.
            self.dc.accept_chat(snapshot.chat_id)
            self.dc.send_text(snapshot.chat_id, self._handle_command(snapshot.text or ""))
            self.db.mark_dc_seen(snapshot.id)
            return

        text = snapshot.text or ""
        file_path = getattr(snapshot, "file", None)

        # Точный reply: либо явный маркер «#id ...», либо свайп-ответ на
        # письмо с известным маппингом. Иначе — обычное сообщение.
        reply_to = None
        marker = _REPLY_MARKER.match(text)
        if marker and self.tg.message_exists(tg_chat_id, int(marker.group(1))):
            reply_to = int(marker.group(1))
            text = text[marker.end():]
        if reply_to is None:
            quoted_dc_id = getattr(getattr(snapshot, "quote", None), "message_id", None)
            if quoted_dc_id:
                pair = self.db.get_tg_msg(quoted_dc_id)
                if pair and pair[0] == tg_chat_id:
                    reply_to = pair[1]

        if file_path:
            tg_msg_id = self.tg.send_file(tg_chat_id, file_path, text,
                                          getattr(snapshot, "view_type", None),
                                          reply_to_msg_id=reply_to)
        elif text.strip():
            tg_msg_id = self.tg.send_text(tg_chat_id, text, reply_to_msg_id=reply_to)
        else:
            self.db.mark_dc_seen(snapshot.id)
            return
        # Маппинг своего сообщения: когда на него ответят в Telegram, ответ
        # придёт с настоящей цитатой. TDLib вернул временный id — настоящий
        # подставит обработчик updateMessageSendSucceeded.
        self.db.save_msg_map(tg_chat_id, tg_msg_id, snapshot.id)
        # Пометка строго после успешной отправки: при падении между отправкой и
        # пометкой возможен дубль после рестарта, но сообщение не потеряется.
        self.db.mark_dc_seen(snapshot.id)
        logger.info("DC -> TG: сообщение %s из группы %s отправлено в чат %s%s%s",
                    snapshot.id, snapshot.chat_id, tg_chat_id,
                    " (с вложением)" if file_path else "",
                    " (reply)" if reply_to else "")

    # --- управление мостом из личного чата с ботом ---

    def is_paused(self) -> bool:
        return self.db.get_setting(PAUSED_KEY) == "1"

    def _handle_command(self, text: str) -> str:
        cmd = text.strip().lower()
        if cmd in _CMD_OFF:
            self.db.set_setting(PAUSED_KEY, "1")
            logger.info("мост выключен командой пользователя")
            return "Мост выключен: сообщения из Telegram не пересылаются. Включить — «вкл»."
        if cmd in _CMD_ON:
            self.db.set_setting(PAUSED_KEY, "0")
            logger.info("мост включён командой пользователя")
            return "Мост включён: пересылаю сообщения из Telegram."
        if cmd in _CMD_STATUS:
            state = "выключен" if self.is_paused() else "включён"
            spent = self.db.emails_sent_today()
            budget = self.batcher.daily_budget if self.batcher else None
            quota = f"{spent} из {budget}" if budget else str(spent)
            return f"Мост {state}. Писем за сутки: {quota}."
        if cmd.startswith("секрет"):
            return self._cmd_secret(text.strip()[len("секрет"):].strip())
        return HELP_TEXT

    def _cmd_secret(self, query: str) -> str:
        """Создать секретный чат Telegram с контактом по имени/username."""
        if not query:
            return "Укажите контакт: «секрет Вася» или «секрет @username»."
        user_id = self.tg.search_contact(query.lstrip("@"))
        if user_id is None:
            return f"Не нашёл контакт «{query}» в Telegram."
        try:
            tg_chat_id = self.tg.create_secret_chat(user_id)
        except Exception:
            logger.exception("не удалось создать секретный чат с user_id=%s", user_id)
            return ("Не удалось создать секретный чат: собеседник должен быть "
                    "онлайн хотя бы раз, попробуйте позже.")
        dc_chat_id = self._dc_chat_for(tg_chat_id)
        title = f"🔒 {self.tg.get_chat_title(tg_chat_id) or tg_chat_id}"
        logger.info("создан секретный чат %s -> группа DC %s", tg_chat_id, dc_chat_id)
        return (f"Секретный чат создан: группа «{title}» появится в Delta Chat. "
                "Он активируется, когда собеседник появится в сети, — до этого "
                "сообщения могут не доставляться.")

    # --- досылка после рестарта (DESIGN.md 10) ---

    def catch_up(self) -> None:
        """Дослать всё, что пришло в Telegram после сохранённых курсоров."""
        for tg_chat_id, _dc_chat_id, title in self.db.all_mappings():
            cursor = self.db.get_cursor(tg_chat_id)
            if cursor == 0:
                continue
            try:
                missed = self.tg.get_messages_after(tg_chat_id, cursor)
            except Exception:
                logger.exception("не удалось получить историю чата %s (%s)", tg_chat_id, title)
                continue
            for message in missed:
                self._forward_tg_message(message)
            if missed:
                logger.info("досланы %d пропущенных сообщений из чата %s", len(missed), tg_chat_id)
