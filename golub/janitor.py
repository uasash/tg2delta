"""Уборщик ящика пользователя: чистит старые служебные письма моста по IMAP.

Ядро Delta Chat 2.50+ не удаляет письма с сервера для «классических» почтовых
профилей — для ящика пользователя это приходится делать самим (DESIGN.md 10).
Удаляются только письма переписки с ботом (From/To адрес бота) старше
keep_days; личная почта не затрагивается.
"""

from __future__ import annotations

import imaplib
import logging
import threading
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

CLEAN_INTERVAL_SECONDS = 6 * 60 * 60


def _imap_date(days_ago: int) -> str:
    d = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return d.strftime("%d-%b-%Y")


def clean_mailbox(*, imap_server: str, addr: str, password: str,
                  bot_addr: str, keep_days: int) -> int:
    """Удалить письма моста старше keep_days. Возвращает число удалённых.

    keep_days=0 означает «удалять все письма моста сразу» (IMAP BEFORE
    исключает текущий день, поэтому нулевой срок обрабатывается отдельно).
    """
    age_criteria = [] if keep_days <= 0 else ["BEFORE", _imap_date(keep_days)]
    deleted = 0
    M = imaplib.IMAP4_SSL(imap_server, 993)
    try:
        M.login(addr, password)
        # Входящие от бота и серверные копии исходящих к боту.
        for folder, field in (("INBOX", "FROM"), ("Sent", "TO")):
            status, _ = M.select(f'"{folder}"')
            if status != "OK":
                continue
            status, nums = M.search(None, field, f'"{bot_addr}"', *age_criteria)
            if status != "OK" or not nums[0]:
                continue
            for num in nums[0].split():
                M.store(num, "+FLAGS", "\\Deleted")
                deleted += 1
            M.expunge()
    finally:
        try:
            M.logout()
        except Exception:
            pass
    return deleted


class Janitor(threading.Thread):
    """Фоновая периодическая чистка ящика пользователя."""

    def __init__(self, *, imap_server: str, addr: str, password: str,
                 bot_addr: str, keep_days: int) -> None:
        super().__init__(name="janitor", daemon=True)
        self._kwargs = {
            "imap_server": imap_server,
            "addr": addr,
            "password": password,
            "bot_addr": bot_addr,
            "keep_days": keep_days,
        }
        self._stop = threading.Event()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                deleted = clean_mailbox(**self._kwargs)
                if deleted:
                    logger.info("уборщик: удалено %d старых писем моста из ящика пользователя",
                                deleted)
            except Exception:
                logger.exception("уборщик: не удалось почистить ящик пользователя")
            self._stop.wait(CLEAN_INTERVAL_SECONDS)

    def stop(self) -> None:
        self._stop.set()
