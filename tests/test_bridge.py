import unittest
from types import SimpleNamespace
from unittest import mock

from golub import bridge as bridge_module
from golub.bridge import HELP_TEXT, Bridge
from golub.db import BridgeDB


class FakeTelegram:
    def __init__(self):
        self.sent = []  # (chat_id, text)
        self.sent_files = []  # (chat_id, path, caption, viewtype)
        self.replies = []  # reply_to_msg_id каждой отправки (None = без reply)
        self.titles = {}
        self.users = {}
        self.history = {}  # chat_id -> list[message]
        self.msg_texts = {}  # (chat_id, msg_id) -> text (для message_exists/get_message_text)
        self.channels = set()
        self.secret_chats = set()
        self.contacts = {}  # query -> user_id (для search_contact)
        self.created_secret = []  # user_id созданных секретных чатов
        self.secret_fails = False
        self.files = {}  # file_id -> path
        self.deleted_files = []
        self.download_fails = False
        self._next_id = 5000
        self._next_secret_chat = -2000000000100

    def send_text(self, chat_id, text, reply_to_msg_id=None):
        self.sent.append((chat_id, text))
        self.replies.append(reply_to_msg_id)
        self._next_id += 1
        return self._next_id

    def send_file(self, chat_id, path, caption="", viewtype=None, reply_to_msg_id=None):
        self.sent_files.append((chat_id, path, caption, viewtype))
        self.replies.append(reply_to_msg_id)
        self._next_id += 1
        return self._next_id

    def message_exists(self, chat_id, msg_id):
        return (chat_id, msg_id) in self.msg_texts

    def get_message_text(self, chat_id, msg_id):
        return self.msg_texts.get((chat_id, msg_id))

    def download_file(self, file_id):
        if self.download_fails:
            raise RuntimeError("сеть упала")
        return self.files.get(file_id, f"/tmp/tdlib/{file_id}.bin")

    def delete_file(self, file_id):
        self.deleted_files.append(file_id)

    def is_channel(self, chat_id):
        return chat_id in self.channels

    def is_secret_chat(self, chat_id):
        return chat_id in self.secret_chats

    def search_contact(self, query):
        return self.contacts.get(query)

    def create_secret_chat(self, user_id):
        if self.secret_fails:
            raise RuntimeError("user is not online")
        self.created_secret.append(user_id)
        self._next_secret_chat -= 1
        self.secret_chats.add(self._next_secret_chat)
        return self._next_secret_chat

    def get_chat_title(self, chat_id):
        return self.titles.get(chat_id)

    def get_user_name(self, user_id):
        return self.users.get(user_id)

    def get_messages_after(self, chat_id, after_message_id, limit=100):
        return [m for m in self.history.get(chat_id, []) if m["id"] > after_message_id]


class FakeDelta:
    def __init__(self, user_ok=True):
        self.sent = []  # (dc_chat_id, text)
        self.sent_files = []  # (dc_chat_id, path, text, viewtype)
        self.quotes = []  # quoted_msg_id каждой отправки (None = без цитаты)
        self.groups = []  # titles
        self.accepted = []
        self.user_ok = user_ok
        self._next_chat_id = 700
        self._next_msg_id = 1000

    def send_text(self, dc_chat_id, text, quoted_msg_id=None):
        self.sent.append((dc_chat_id, text))
        self.quotes.append(quoted_msg_id)
        self._next_msg_id += 1
        return self._next_msg_id

    def send_file(self, dc_chat_id, path, text="", viewtype=None, quoted_msg_id=None):
        self.sent_files.append((dc_chat_id, path, text, viewtype))
        self.quotes.append(quoted_msg_id)
        self._next_msg_id += 1
        return self._next_msg_id

    def create_group_for_dialog(self, title):
        self.groups.append(title)
        self._next_chat_id += 1
        return self._next_chat_id

    def accept_chat(self, dc_chat_id):
        self.accepted.append(dc_chat_id)

    def is_from_user(self, snapshot):
        return self.user_ok


def tg_message(chat_id, msg_id, text, outgoing=False, sender_user=None):
    msg = {
        "chat_id": chat_id,
        "id": msg_id,
        "is_outgoing": outgoing,
        "content": {"@type": "messageText", "text": {"text": text}},
    }
    if sender_user is not None:
        msg["sender_id"] = {"@type": "messageSenderUser", "user_id": sender_user}
    return msg


def dc_snapshot(msg_id, chat_id, text, file=None, view_type=None, quote_msg_id=None):
    kwargs = {"id": msg_id, "chat_id": chat_id, "text": text}
    if file is not None:
        kwargs["file"] = file
        kwargs["view_type"] = view_type
    if quote_msg_id is not None:
        kwargs["quote"] = SimpleNamespace(message_id=quote_msg_id)
    return SimpleNamespace(**kwargs)


def tg_photo_message(chat_id, msg_id, caption="", size=1000):
    return {
        "chat_id": chat_id,
        "id": msg_id,
        "is_outgoing": False,
        "content": {
            "@type": "messagePhoto",
            "caption": {"text": caption},
            "photo": {"sizes": [
                {"photo": {"id": 41, "size": 100}},
                {"photo": {"id": 42, "size": size}},
            ]},
        },
    }


class BridgeTgToDcTest(unittest.TestCase):
    def setUp(self):
        self.db = BridgeDB(":memory:")
        self.tg = FakeTelegram()
        self.dc = FakeDelta()
        self.bridge = Bridge(self.db, self.tg, self.dc)

    def tearDown(self):
        self.db.close()

    def test_incoming_creates_group_and_forwards(self):
        self.tg.titles[100] = "Alice"
        self.bridge.on_tg_message(tg_message(100, 1, "привет"))
        self.assertEqual(self.dc.groups, ["Alice"])
        self.assertEqual(self.dc.sent, [(701, "привет")])
        self.assertEqual(self.db.get_cursor(100), 1)
        # Вторая доставка того же сообщения — дедуп по курсору.
        self.bridge.on_tg_message(tg_message(100, 1, "привет"))
        self.assertEqual(len(self.dc.sent), 1)

    def test_existing_mapping_reused(self):
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_tg_message(tg_message(100, 2, "снова я"))
        self.assertEqual(self.dc.groups, [])
        self.assertEqual(self.dc.sent, [(55, "снова я")])

    def test_outgoing_skipped(self):
        self.bridge.on_tg_message(tg_message(100, 3, "моё", outgoing=True))
        self.assertEqual(self.dc.sent, [])

    def test_group_chat_sender_prefixed(self):
        self.tg.titles[-200] = "Работа"
        self.tg.users[42] = "Вася"
        self.bridge.on_tg_message(tg_message(-200, 5, "созвон?", sender_user=42))
        self.assertEqual(self.dc.sent[-1][1], "Вася: созвон?")
        # Имя закэшировано в contacts.
        self.assertEqual(self.db.get_contact_name(42), "Вася")

    def test_unsupported_content_advances_cursor(self):
        msg = {
            "chat_id": 100, "id": 9, "is_outgoing": False,
            "content": {"@type": "messageChatSetTheme"},
        }
        self.bridge.on_tg_message(msg)
        self.assertEqual(self.dc.sent, [])
        self.assertEqual(self.db.get_cursor(100), 9)

    def test_media_placeholder(self):
        msg = {
            "chat_id": 100, "id": 10, "is_outgoing": False,
            "content": {"@type": "messagePhoto", "caption": {"text": "закат"}},
        }
        self.tg.titles[100] = "Alice"
        self.bridge.on_tg_message(msg)
        self.assertEqual(self.dc.sent[-1][1], "[фото] закат")

    def test_photo_downloaded_and_forwarded(self):
        self.tg.titles[100] = "Alice"
        self.tg.files[42] = "/tmp/tdlib/photo.jpg"
        self.bridge.on_tg_message(tg_photo_message(100, 11, caption="закат"))
        self.assertEqual(self.dc.sent_files,
                         [(701, "/tmp/tdlib/photo.jpg", "закат", "Image")])
        self.assertEqual(self.db.get_cursor(100), 11)
        self.assertEqual(self.tg.deleted_files, [42])  # кэш TDLib почищен

    def test_oversized_media_falls_back_to_placeholder(self):
        self.tg.titles[100] = "Alice"
        big = 100 * 1024 * 1024
        self.bridge.on_tg_message(tg_photo_message(100, 12, caption="огромное", size=big))
        self.assertEqual(self.dc.sent_files, [])
        self.assertEqual(self.dc.sent[-1][1], "[фото] огромное")

    def test_failed_download_falls_back_to_placeholder(self):
        self.tg.titles[100] = "Alice"
        self.tg.download_fails = True
        self.bridge.on_tg_message(tg_photo_message(100, 13, caption="сорри"))
        self.assertEqual(self.dc.sent_files, [])
        self.assertEqual(self.dc.sent[-1][1], "[фото] сорри")

    def test_voice_note_converted_for_deltachat(self):
        """Голосовое из TG перекодируется в M4A и уходит как Voice."""
        self.tg.titles[100] = "Alice"
        self.tg.files[42] = "/tmp/tdlib/voice.oga"
        msg = {
            "chat_id": 100, "id": 15, "is_outgoing": False,
            "content": {
                "@type": "messageVoiceNote",
                "caption": {"text": ""},
                "voice_note": {"voice": {"id": 42, "size": 1000}},
            },
        }
        with mock.patch.object(bridge_module.audio, "for_deltachat",
                               side_effect=lambda p: p + ".m4a"), \
             mock.patch.object(bridge_module.audio, "cleanup_converted") as cleanup:
            self.bridge.on_tg_message(msg)
        self.assertEqual(self.dc.sent_files[-1],
                         (701, "/tmp/tdlib/voice.oga.m4a", "", "Voice"))
        # После отправки: кэш TDLib почищен, временный m4a удалён.
        self.assertEqual(self.tg.deleted_files, [42])
        cleanup.assert_called_once_with("/tmp/tdlib/voice.oga.m4a", "/tmp/tdlib/voice.oga")

    def test_group_photo_caption_prefixed(self):
        self.tg.titles[-200] = "Работа"
        self.tg.users[42] = "Вася"
        msg = tg_photo_message(-200, 14, caption="отчёт")
        msg["sender_id"] = {"@type": "messageSenderUser", "user_id": 42}
        self.bridge.on_tg_message(msg)
        self.assertEqual(self.dc.sent_files[-1][2], "Вася: отчёт")

    def test_channel_skipped(self):
        self.tg.channels.add(-300)
        self.bridge.on_tg_message(tg_message(-300, 5, "пост из канала"))
        self.assertEqual(self.dc.sent, [])
        self.assertEqual(self.db.get_cursor(-300), 5)

    def test_groups_disabled_only_private_forwarded(self):
        bridge = Bridge(self.db, self.tg, self.dc, forward_groups=False)
        bridge.on_tg_message(tg_message(-200, 5, "групповое"))
        self.assertEqual(self.dc.sent, [])
        self.assertEqual(self.db.get_cursor(-200), 5)  # курсор двигается, дублей потом не будет
        self.tg.titles[100] = "Alice"
        bridge.on_tg_message(tg_message(100, 1, "личное"))
        self.assertEqual(self.dc.sent, [(701, "личное")])

    def test_secret_chat_forwarded_like_private(self):
        """Секретный чат — личный диалог: идёт даже при выключенных группах."""
        secret_id = -2000000000555
        self.tg.secret_chats.add(secret_id)
        self.tg.titles[secret_id] = "Вася"
        bridge = Bridge(self.db, self.tg, self.dc, forward_groups=False)
        bridge.on_tg_message(tg_message(secret_id, 1, "шёпотом"))
        # Группа в Delta Chat создана с замком, текст без имени отправителя.
        self.assertEqual(self.dc.groups, ["🔒 Вася"])
        self.assertEqual(self.dc.sent, [(701, "шёпотом")])

    def test_secret_command_creates_chat(self):
        self.tg.contacts["Вася"] = 42
        self.tg.titles[-2000000000101] = "Вася"
        self.bridge.on_dc_message(dc_snapshot(1, 99, "секрет Вася"))
        self.assertEqual(self.tg.created_secret, [42])
        self.assertIn("🔒 Вася", self.dc.sent[-1][1])
        # Маппинг создан заранее: группа уже ждёт в Delta Chat.
        self.assertEqual(self.dc.groups, ["🔒 Вася"])

    def test_secret_command_unknown_contact(self):
        self.bridge.on_dc_message(dc_snapshot(1, 99, "секрет Незнакомец"))
        self.assertEqual(self.tg.created_secret, [])
        self.assertIn("Не нашёл", self.dc.sent[-1][1])

    def test_secret_command_create_failure(self):
        self.tg.contacts["Вася"] = 42
        self.tg.secret_fails = True
        self.bridge.on_dc_message(dc_snapshot(1, 99, "секрет Вася"))
        self.assertIn("Не удалось", self.dc.sent[-1][1])

    def test_paused_bridge_drops_and_advances_cursor(self):
        self.db.set_setting("bridge_paused", "1")
        self.tg.titles[100] = "Alice"
        self.bridge.on_tg_message(tg_message(100, 1, "мимо"))
        self.assertEqual(self.dc.sent, [])
        self.assertEqual(self.db.get_cursor(100), 1)
        # После включения новые сообщения идут, пропущенные не хлынут.
        self.db.set_setting("bridge_paused", "0")
        self.bridge.on_tg_message(tg_message(100, 2, "снова тут"))
        self.assertEqual(self.dc.sent, [(701, "снова тут")])

    def test_tg_reply_to_mapped_message_quoted(self):
        """Ответ на сообщение, ушедшее отдельным письмом, — настоящая цитата."""
        self.tg.titles[100] = "Alice"
        self.bridge.on_tg_message(tg_message(100, 1, "оригинал"))
        dc_id = self.db.get_dc_msg(100, 1)
        self.assertIsNotNone(dc_id)
        msg = tg_message(100, 2, "ответ")
        msg["reply_to"] = {"@type": "messageReplyToMessage", "chat_id": 100, "message_id": 1}
        self.bridge.on_tg_message(msg)
        self.assertEqual(self.dc.sent[-1][1], "ответ")  # чистый текст, без ↩
        self.assertEqual(self.dc.quotes[-1], dc_id)

    def test_tg_reply_to_unmapped_gets_text_ref(self):
        """Ответ на строку дайджеста (маппинга нет) — текстовая ссылка ↩#id «...»."""
        self.tg.titles[-200] = "Работа"
        self.tg.users[42] = "Вася"
        self.tg.msg_texts[(-200, 45)] = "созвон завтра?"
        msg = tg_message(-200, 46, "да, буду", sender_user=42)
        msg["reply_to"] = {"@type": "messageReplyToMessage", "chat_id": -200, "message_id": 45}
        self.bridge.on_tg_message(msg)
        self.assertEqual(self.dc.sent[-1][1], "Вася ↩#45 «созвон завтра?»: да, буду")
        self.assertIsNone(self.dc.quotes[-1])

    def test_catch_up_after_restart(self):
        self.db.map_chats(100, 55, "Alice")
        self.db.advance_cursor(100, 10)
        self.tg.history[100] = [
            tg_message(100, 9, "старое"),
            tg_message(100, 11, "пропущенное"),
            tg_message(100, 12, "ещё одно"),
        ]
        self.bridge.catch_up()
        self.assertEqual(self.dc.sent, [(55, "пропущенное"), (55, "ещё одно")])
        self.assertEqual(self.db.get_cursor(100), 12)


class BridgeDcToTgTest(unittest.TestCase):
    def setUp(self):
        self.db = BridgeDB(":memory:")
        self.tg = FakeTelegram()
        self.dc = FakeDelta()
        self.bridge = Bridge(self.db, self.tg, self.dc)

    def tearDown(self):
        self.db.close()

    def test_reply_goes_to_mapped_tg_chat(self):
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_dc_message(dc_snapshot(1, 55, "ответ"))
        self.assertEqual(self.tg.sent, [(100, "ответ")])

    def test_duplicate_email_deduplicated(self):
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_dc_message(dc_snapshot(1, 55, "ответ"))
        self.bridge.on_dc_message(dc_snapshot(1, 55, "ответ"))
        self.assertEqual(len(self.tg.sent), 1)

    def test_foreign_sender_ignored(self):
        self.dc.user_ok = False
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_dc_message(dc_snapshot(1, 55, "чужое"))
        self.assertEqual(self.tg.sent, [])

    def test_unmapped_chat_gets_help(self):
        self.bridge.on_dc_message(dc_snapshot(2, 99, "ping"))
        self.assertEqual(self.tg.sent, [])
        self.assertEqual(self.dc.accepted, [99])
        self.assertEqual(self.dc.sent, [(99, HELP_TEXT)])

    def test_dc_file_sent_to_telegram(self):
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_dc_message(
            dc_snapshot(3, 55, "смотри", file="/blobs/pic.jpg", view_type="Image"))
        self.assertEqual(self.tg.sent_files, [(100, "/blobs/pic.jpg", "смотри", "Image")])
        self.assertEqual(self.tg.sent, [])

    def test_off_and_on_commands(self):
        self.bridge.on_dc_message(dc_snapshot(1, 99, "выкл"))
        self.assertTrue(self.bridge.is_paused())
        self.assertIn("выключен", self.dc.sent[-1][1])
        self.bridge.on_dc_message(dc_snapshot(2, 99, "ВКЛ"))
        self.assertFalse(self.bridge.is_paused())
        self.assertIn("включён", self.dc.sent[-1][1])

    def test_status_command(self):
        self.db.record_email_sent()
        self.bridge.on_dc_message(dc_snapshot(3, 99, "статус"))
        reply = self.dc.sent[-1][1]
        self.assertIn("включён", reply)
        self.assertIn("1", reply)

    def test_unknown_text_gets_help(self):
        self.bridge.on_dc_message(dc_snapshot(4, 99, "привет бот"))
        self.assertEqual(self.dc.sent[-1][1], HELP_TEXT)

    def test_dc_marker_reply_sent_as_tg_reply(self):
        """«#45 текст» -> настоящий reply на сообщение 45, маркер отрезан."""
        self.db.map_chats(100, 55, "Alice")
        self.tg.msg_texts[(100, 45)] = "оригинал"
        self.bridge.on_dc_message(dc_snapshot(1, 55, "#45 давай в среду"))
        self.assertEqual(self.tg.sent, [(100, "давай в среду")])
        self.assertEqual(self.tg.replies[-1], 45)

    def test_dc_marker_to_missing_message_plain(self):
        """Маркер на несуществующее сообщение — обычная отправка, текст не тронут."""
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_dc_message(dc_snapshot(1, 55, "#999 привет"))
        self.assertEqual(self.tg.sent, [(100, "#999 привет")])
        self.assertIsNone(self.tg.replies[-1])

    def test_dc_swipe_reply_on_mapped_letter(self):
        """Свайп-ответ на письмо с маппингом — настоящий reply в Telegram."""
        self.db.map_chats(100, 55, "Alice")
        self.db.save_msg_map(100, 45, 900)  # tg msg 45 ушло письмом dc 900
        self.bridge.on_dc_message(dc_snapshot(1, 55, "согласен", quote_msg_id=900))
        self.assertEqual(self.tg.replies[-1], 45)

    def test_dc_swipe_reply_unmapped_plain(self):
        """Свайп-ответ на дайджест (маппинга нет) — обычное сообщение без reply."""
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_dc_message(dc_snapshot(1, 55, "согласен", quote_msg_id=901))
        self.assertIsNone(self.tg.replies[-1])

    def test_dc_outgoing_mapped_for_future_replies(self):
        """Своё сообщение мапится: ответ на него в Telegram придёт с цитатой."""
        self.db.map_chats(100, 55, "Alice")
        self.bridge.on_dc_message(dc_snapshot(7, 55, "моё сообщение"))
        tg_id = 5001  # первый id FakeTelegram
        self.assertEqual(self.db.get_tg_msg(7), (100, tg_id))
        # TDLib подтвердил отправку и заменил временный id настоящим.
        self.db.update_tg_msg_id(100, tg_id, 46)
        self.assertEqual(self.db.get_tg_msg(7), (100, 46))
        self.assertEqual(self.db.get_dc_msg(100, 46), 7)

    def test_failed_tg_send_not_marked_seen(self):
        """Если отправка в Telegram упала, сообщение не должно помечаться
        обработанным — иначе оно молча потеряется после рестарта."""
        self.db.map_chats(100, 55, "Alice")
        self.tg.send_text = lambda *a: (_ for _ in ()).throw(RuntimeError("сеть упала"))
        self.bridge.on_dc_message(dc_snapshot(7, 55, "важное"))
        self.assertFalse(self.db.is_dc_seen(7))


if __name__ == "__main__":
    unittest.main()
