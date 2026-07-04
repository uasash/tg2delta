"""Батчер исходящих писем: защита от лимита SMTP Яндекса (~300 писем/сутки).

Принцип (согласован с пользователем):
- если в чате «тихо» — письмо уходит мгновенно;
- в потоке — не чаще одного письма в интервал, накопившийся текст склеивается
  в письмо-дайджест по каждому чату;
- вложения заглушками не подменяются: если сейчас отправить нельзя, файл
  ждёт в очереди чата и уходит настоящим вложением при следующем окне
  («лучше фото позже, чем "[фото]" сразу»);
- интервал адаптивный: пока дневной бюджет цел — базовые 15 секунд,
  по мере расхода — реже (2 мин, потом 10 мин);
- личные диалоги в приоритете: всегда мгновенно, бюджетом не душатся
  (кроме жёсткого потолка перед самим лимитом Яндекса);
- при исчерпании бюджета группы встают на паузу; курсоры не двигаются,
  поэтому после сброса бюджета (новые сутки) недоставленное досылается.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

from .db import BridgeDB

logger = logging.getLogger(__name__)

INTERVAL_SLOW = 120.0    # потрачено >50% бюджета
INTERVAL_CRAWL = 600.0   # потрачено >80% бюджета


class Batcher:
    """Отправка писем в Delta Chat с дайджестами и дневным бюджетом."""

    def __init__(self, db: BridgeDB, dc, *,
                 base_interval: float = 15.0,
                 daily_budget: int = 250,
                 hard_cap: Optional[int] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.db = db
        self.dc = dc
        self.base_interval = base_interval
        self.daily_budget = daily_budget
        # Жёсткий потолок для личных диалогов — чуть выше бюджета, но заведомо
        # ниже реального лимита провайдера (бюджет и так берём с запасом).
        self.hard_cap = hard_cap if hard_cap is not None else int(daily_budget * 1.15)
        self._clock = clock
        # dc_chat_id -> {"tg_chat_id", "lines", "line_ids", "files", "max_id", "private"}
        self._buffers: dict = {}
        self._last_sent: dict = {}  # dc_chat_id -> monotonic time
        self._last_album: dict = {}  # dc_chat_id -> media_album_id последнего файла
        self._lock = threading.RLock()
        self._groups_paused = False
        self._budget_warned = False
        self.on_groups_resumed: Optional[Callable[[], None]] = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="batcher", daemon=True)

    # --- жизненный цикл ---

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self.flush_due()
                self._maybe_resume_groups()
            except Exception:
                logger.exception("батчер: ошибка в цикле отправки")

    # --- бюджет ---

    def _interval(self, private: bool) -> Optional[float]:
        """Минимальный интервал между письмами чата; None — отправка запрещена."""
        spent = self.db.emails_sent_today()
        if spent >= int(0.8 * self.daily_budget) and not self._budget_warned:
            self._budget_warned = True
            logger.warning("бюджет писем израсходован на 80%% (%d из %d)",
                           spent, self.daily_budget)
        if private:
            return self.base_interval if spent < self.hard_cap else INTERVAL_CRAWL
        if spent >= self.daily_budget:
            return None
        frac = spent / self.daily_budget
        if frac < 0.5:
            return self.base_interval
        if frac < 0.8:
            return INTERVAL_SLOW
        return INTERVAL_CRAWL

    # --- приём сообщений от моста ---

    def submit_text(self, *, dc_chat_id: int, tg_chat_id: int, msg_id: int,
                    line: str, private: bool,
                    immediate_line: Optional[str] = None,
                    quoted_dc_msg_id: Optional[int] = None) -> bool:
        """Принять строку в отправку (мгновенно или в дайджест).

        line — вариант для дайджеста (с текстовой ссылкой «↩#id …», если это
        ответ); immediate_line — чистый текст для отдельного письма с настоящей
        цитатой quoted_dc_msg_id. Возвращает False, если бюджет исчерпан —
        мост тогда не двигает курсор, доставка случится позже.
        """
        with self._lock:
            interval = self._interval(private)
            if interval is None:
                self._pause_groups()
                return False
            now = self._clock()
            idle = (dc_chat_id not in self._buffers
                    and now - self._last_sent.get(dc_chat_id, float("-inf")) >= interval)
            if idle:
                self._send_now(dc_chat_id, tg_chat_id, msg_id,
                               immediate_line or line, quoted_dc_msg_id)
            else:
                buf = self._buffer_for(dc_chat_id, tg_chat_id, private)
                # Маркер #id делает строку дайджеста адресуемой: ответ,
                # начинающийся с «#id», уйдёт в Telegram настоящим reply.
                buf["lines"].append(f"#{msg_id} {line}")
                buf["line_ids"].append(msg_id)
                buf["max_id"] = max(buf["max_id"], msg_id)
            return True

    def submit_file(self, *, dc_chat_id: int, tg_chat_id: int, msg_id: int,
                    path: str, caption: str, viewtype: str, private: bool,
                    album_id: str = "",
                    cleanup: Optional[Callable[[], None]] = None) -> bool:
        """Принять вложение: отправить сейчас или поставить в очередь чата.

        Заглушек здесь нет принципиально: лучше настоящее фото позже, чем
        «[фото]» сразу. Мгновенно уходит, когда чат «тих», когда это личный
        диалог (до жёсткого потолка) или когда это продолжение альбома,
        начатого файлом; иначе файл ждёт в очереди до следующего окна.
        False — только при исчерпанном дневном бюджете групп: мост не двигает
        курсор, вложение доедет после сброса бюджета.
        cleanup вызывается после фактической отправки (удаление кэша TDLib).
        """
        album_id = str(album_id or "")
        if album_id == "0":  # TDLib: «0» — сообщение не в альбоме
            album_id = ""
        with self._lock:
            interval = self._interval(private)
            if interval is None:
                self._pause_groups()
                return False
            now = self._clock()
            idle = (dc_chat_id not in self._buffers
                    and now - self._last_sent.get(dc_chat_id, float("-inf")) >= interval)
            same_album = bool(album_id) and self._last_album.get(dc_chat_id) == album_id
            under_cap = self.db.emails_sent_today() < self.hard_cap
            if idle or same_album or (private and under_cap):
                self._send_file_now(dc_chat_id, tg_chat_id, msg_id,
                                    path, caption, viewtype, cleanup)
                self._last_album[dc_chat_id] = album_id
            else:
                buf = self._buffer_for(dc_chat_id, tg_chat_id, private)
                buf["files"].append({"msg_id": msg_id, "path": path, "caption": caption,
                                     "viewtype": viewtype, "cleanup": cleanup})
                buf["max_id"] = max(buf["max_id"], msg_id)
            return True

    # --- отправка ---

    def _buffer_for(self, dc_chat_id: int, tg_chat_id: int, private: bool) -> dict:
        return self._buffers.setdefault(dc_chat_id, {
            "tg_chat_id": tg_chat_id, "lines": [], "line_ids": [], "files": [],
            "max_id": 0, "private": private,
        })

    def _pause_groups(self) -> None:
        if not self._groups_paused:
            self._groups_paused = True
            logger.warning("дневной бюджет писем исчерпан — группы на паузе до новых суток")

    def _send_now(self, dc_chat_id: int, tg_chat_id: int, msg_id: int, line: str,
                  quoted_dc_msg_id: Optional[int] = None) -> None:
        self._last_album.pop(dc_chat_id, None)  # текст прерывает серию альбома
        dc_msg_id = self.dc.send_text(dc_chat_id, line, quoted_msg_id=quoted_dc_msg_id)
        # Отдельное письмо -> точный маппинг: свайп-ответ на него станет
        # настоящим reply в Telegram.
        self.db.save_msg_map(tg_chat_id, msg_id, dc_msg_id)
        self._account_sent(dc_chat_id, tg_chat_id, msg_id)

    def _send_file_now(self, dc_chat_id: int, tg_chat_id: int, msg_id: int,
                       path: str, caption: str, viewtype: str,
                       cleanup: Optional[Callable[[], None]]) -> None:
        dc_msg_id = self.dc.send_file(dc_chat_id, path, caption, viewtype)
        self.db.save_msg_map(tg_chat_id, msg_id, dc_msg_id)
        self._account_sent(dc_chat_id, tg_chat_id, msg_id)
        if cleanup:
            try:
                cleanup()
            except Exception:
                logger.exception("не удалось убрать файл из кэша TDLib")

    def _account_sent(self, dc_chat_id: int, tg_chat_id: int, max_msg_id: int) -> None:
        self.db.record_email_sent()
        self.db.advance_cursor(tg_chat_id, max_msg_id)
        self._last_sent[dc_chat_id] = self._clock()

    def flush_due(self) -> None:
        """Отправить накопленное по чатам, чьё окно истекло (цикл раз в секунду).

        За один flush чата уходит дайджест текста (одно письмо) и все
        отложенные вложения (по письму на файл). При сбое посреди отправки
        уже отправленное не повторится (буфер чистится по мере отправки),
        остальное досылается следующим окном.
        """
        with self._lock:
            now = self._clock()
            for dc_chat_id in list(self._buffers):
                buf = self._buffers[dc_chat_id]
                interval = self._interval(buf["private"])
                if interval is None:
                    continue  # бюджет кончился — буфер подождёт новых суток
                if now - self._last_sent.get(dc_chat_id, float("-inf")) < interval:
                    continue
                tg_chat_id = buf["tg_chat_id"]
                self._last_sent[dc_chat_id] = now
                self._last_album.pop(dc_chat_id, None)
                n_lines, n_files = len(buf["lines"]), len(buf["files"])
                if buf["lines"]:
                    digest = "\n".join(buf["lines"])
                    dc_msg_id = self.dc.send_text(dc_chat_id, digest)
                    if len(buf["lines"]) == 1:
                        # Единственная строка — фактически отдельное письмо,
                        # маппинг точный, свайп-ответ на него допустим.
                        self.db.save_msg_map(tg_chat_id, buf["line_ids"][0], dc_msg_id)
                    self.db.record_email_sent()
                    buf["lines"], buf["line_ids"] = [], []
                while buf["files"]:
                    item = buf["files"][0]
                    dc_msg_id = self.dc.send_file(dc_chat_id, item["path"],
                                                  item["caption"], item["viewtype"])
                    self.db.save_msg_map(tg_chat_id, item["msg_id"], dc_msg_id)
                    self.db.record_email_sent()
                    buf["files"].pop(0)
                    if item["cleanup"]:
                        try:
                            item["cleanup"]()
                        except Exception:
                            logger.exception("не удалось убрать файл из кэша TDLib")
                self.db.advance_cursor(tg_chat_id, buf["max_id"])
                del self._buffers[dc_chat_id]
                logger.info("flush: %d строк дайджестом и %d вложений в группу %s",
                            n_lines, n_files, dc_chat_id)

    def _maybe_resume_groups(self) -> None:
        """После сброса бюджета (новые сутки) дослать то, что копилось на паузе."""
        if self._groups_paused and self._interval(private=False) is not None:
            self._groups_paused = False
            self._budget_warned = False
            logger.info("бюджет писем сброшен — возобновляю пересылку групп")
            if self.on_groups_resumed:
                try:
                    self.on_groups_resumed()
                except Exception:
                    logger.exception("не удалось дослать пропущенное после паузы")
