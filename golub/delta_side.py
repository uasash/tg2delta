"""Delta-сторона relay: бот поверх deltachat-rpc-server."""

from __future__ import annotations

import logging
from typing import Callable, Optional

from deltachat_rpc_client import Chat, DeltaChat, Rpc
from deltachat_rpc_client.client import Client
from deltachat_rpc_client.events import NewMessage

logger = logging.getLogger(__name__)


class DeltaSide:
    """Почтовый бот: приём сообщений от пользователя и отправка ему сообщений Telegram."""

    def __init__(self, rpc: Rpc, user_addr: str, bot_addr: Optional[str] = None) -> None:
        self._manager = DeltaChat(rpc)
        self.user_addr = user_addr
        # Аккаунт ищем по адресу бота: при смене ящика (например, Яндекс ->
        # mailbox.org) старый аккаунт остаётся в каталоге, но не используется.
        self.account = None
        for acc in self._manager.get_all_accounts():
            addr = acc.get_config("addr")
            if bot_addr is None or (addr and addr.lower() == bot_addr.lower()):
                self.account = acc
                break
        if self.account is None:
            self.account = self._manager.add_account()

    def is_configured(self) -> bool:
        return self.account.is_configured()

    def configure(self, addr: str, password: str, *,
                  imap_server: Optional[str] = None, imap_port: Optional[int] = None,
                  smtp_server: Optional[str] = None, smtp_port: Optional[int] = None) -> None:
        """Настроить почтовый аккаунт бота (первый запуск).

        Чистку ящика (раздел 10 DESIGN.md) core 2.51+ делает сам: в
        однодевайсном режиме зашифрованные письма удаляются с сервера
        автоматически, опции delete_server_after больше нет.
        """
        self.account.set_config("bot", "1")
        params: dict = {"addr": addr, "password": password}
        if imap_server:
            params["imapServer"] = imap_server
        if imap_port:
            params["imapPort"] = int(imap_port)
        if smtp_server:
            params["smtpServer"] = smtp_server
        if smtp_port:
            params["smtpPort"] = int(smtp_port)
        logger.info("настраиваю почтовый аккаунт бота %s ...", addr)
        self.account.add_or_update_transport(params)
        logger.info("почтовый аккаунт бота настроен")

    def get_invite_qr(self) -> str:
        """Текст SecureJoin-приглашения (для QR или ссылки i.delta.chat).

        Сканирование телефоном устанавливает E2E-ключи и key-контакт
        пользователя — без этого бот не может добавлять его в группы.
        """
        return self.account.get_qr_code()

    def _user_contact(self):
        """Key-контакт пользователя (появляется после SecureJoin-рукопожатия).

        Core 2.x позволяет добавлять в зашифрованные группы только key-контакты,
        поэтому простой адресный контакт здесь не годится.
        """
        for snap in self.account.get_contacts(snapshot=True):
            if snap.address.lower() == self.user_addr.lower() and snap.get("is_key_contact"):
                return snap.contact
        raise RuntimeError(
            f"key-контакт {self.user_addr} ещё не установлен: "
            "отсканируйте QR-приглашение бота в Delta Chat на телефоне"
        )

    def is_from_user(self, snapshot) -> bool:
        """Пришло ли сообщение с адреса пользователя (единственного, кому доверяем)."""
        try:
            addr = snapshot.sender.get_snapshot().address
        except Exception:
            return False
        return bool(addr) and addr.lower() == self.user_addr.lower()

    def create_group_for_dialog(self, title: str) -> int:
        """Создать группу Delta Chat под телеграм-диалог и добавить туда пользователя."""
        chat = self.account.create_group(title)
        chat.add_contact(self._user_contact())
        return chat.id

    def send_text(self, dc_chat_id: int, text: str,
                  quoted_msg_id: Optional[int] = None) -> int:
        """Отправить текст (с цитатой, если указана); вернуть id письма для msg_map."""
        chat = Chat(self.account, dc_chat_id)
        if quoted_msg_id:
            msg = chat.send_message(text=text, quoted_msg=quoted_msg_id)
        else:
            msg = chat.send_text(text)
        return msg.id

    def send_file(self, dc_chat_id: int, path: str, text: str = "",
                  viewtype: Optional[str] = None,
                  quoted_msg_id: Optional[int] = None) -> int:
        msg = Chat(self.account, dc_chat_id).send_message(
            text=text or None, file=str(path), viewtype=viewtype,
            quoted_msg=quoted_msg_id,
        )
        return msg.id

    def accept_chat(self, dc_chat_id: int) -> None:
        Chat(self.account, dc_chat_id).accept()

    def get_chat_type(self, dc_chat_id: int) -> Optional[str]:
        try:
            return Chat(self.account, dc_chat_id).get_basic_snapshot().chat_type
        except Exception:
            return None

    def run_forever(self, on_message: Callable) -> None:
        """Слушать события; on_message получает snapshot каждого входящего сообщения.

        Блокируется навсегда; запускать в основном потоке.
        """
        client = Client(self.account, logger=logger)
        client.add_hook(lambda event: on_message(event.message_snapshot), NewMessage(is_info=False))
        client.run_forever()
