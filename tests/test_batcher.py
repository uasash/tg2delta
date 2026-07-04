import unittest

from golub.batcher import Batcher
from golub.db import BridgeDB


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeDelta:
    def __init__(self):
        self.sent = []  # (dc_chat_id, text)
        self.sent_files = []  # (dc_chat_id, path, caption, viewtype)
        self.quotes = []  # quoted_msg_id каждой отправки
        self._next_msg_id = 1000

    def send_text(self, dc_chat_id, text, quoted_msg_id=None):
        self.sent.append((dc_chat_id, text))
        self.quotes.append(quoted_msg_id)
        self._next_msg_id += 1
        return self._next_msg_id

    def send_file(self, dc_chat_id, path, caption="", viewtype=None):
        self.sent_files.append((dc_chat_id, path, caption, viewtype))
        self._next_msg_id += 1
        return self._next_msg_id


class BatcherTest(unittest.TestCase):
    def setUp(self):
        self.db = BridgeDB(":memory:")
        self.dc = FakeDelta()
        self.clock = FakeClock()
        self.batcher = Batcher(self.db, self.dc, base_interval=15,
                               daily_budget=10, hard_cap=12, clock=self.clock)

    def tearDown(self):
        self.db.close()

    def submit(self, msg_id, line, private=False, dc_chat_id=700, tg_chat_id=-100):
        return self.batcher.submit_text(
            dc_chat_id=dc_chat_id, tg_chat_id=tg_chat_id, msg_id=msg_id,
            line=line, private=private)

    def test_idle_chat_sends_immediately(self):
        self.assertTrue(self.submit(1, "Вася: привет"))
        self.assertEqual(self.dc.sent, [(700, "Вася: привет")])
        self.assertEqual(self.db.get_cursor(-100), 1)
        self.assertEqual(self.db.emails_sent_today(), 1)

    def test_burst_becomes_digest(self):
        self.submit(1, "раз")
        self.assertTrue(self.submit(2, "два"))
        self.assertTrue(self.submit(3, "три"))
        # Внутри окна ничего не уходит.
        self.assertEqual(len(self.dc.sent), 1)
        self.batcher.flush_due()
        self.assertEqual(len(self.dc.sent), 1)
        # Окно истекло — накопленное уходит одним письмом-дайджестом,
        # каждая строка адресуема маркером #id.
        self.clock.advance(16)
        self.batcher.flush_due()
        self.assertEqual(self.dc.sent[-1], (700, "#2 два\n#3 три"))
        self.assertEqual(self.db.get_cursor(-100), 3)
        self.assertEqual(self.db.emails_sent_today(), 2)
        # Дайджест из нескольких строк НЕ мапится — reply на него невозможен.
        self.assertIsNone(self.db.get_dc_msg(-100, 2))
        self.assertIsNone(self.db.get_dc_msg(-100, 3))

    def test_quiet_again_sends_immediately(self):
        self.submit(1, "раз")
        self.clock.advance(20)
        self.submit(2, "два")
        self.assertEqual(len(self.dc.sent), 2)

    def test_chats_are_independent(self):
        self.submit(1, "группа А", dc_chat_id=700, tg_chat_id=-100)
        self.assertTrue(self.submit(5, "группа Б", dc_chat_id=701, tg_chat_id=-200))
        # Разные чаты не мешают друг другу — оба ушли сразу.
        self.assertEqual(len(self.dc.sent), 2)

    def test_groups_blocked_when_budget_exhausted(self):
        for _ in range(10):
            self.db.record_email_sent()
        self.assertFalse(self.submit(1, "не влезло"))
        self.assertEqual(self.dc.sent, [])
        self.assertEqual(self.db.get_cursor(-100), 0)  # курсор не сдвинут

    def test_private_priority_over_budget(self):
        for _ in range(10):
            self.db.record_email_sent()
        self.assertTrue(self.submit(1, "личное", private=True, dc_chat_id=800, tg_chat_id=100))
        self.assertEqual(self.dc.sent, [(800, "личное")])

    def test_interval_grows_as_budget_burns(self):
        for _ in range(6):  # 60% бюджета
            self.db.record_email_sent()
        self.submit(1, "раз")
        self.submit(2, "два")
        self.clock.advance(16)  # базовое окно прошло, но действует замедленное
        self.batcher.flush_due()
        self.assertEqual(len(self.dc.sent), 1)
        self.clock.advance(120)
        self.batcher.flush_due()
        self.assertEqual(self.dc.sent[-1], (700, "#2 два"))

    def submit_file(self, msg_id, private=False, dc_chat_id=700, tg_chat_id=-100,
                    album_id="", cleanup=None):
        return self.batcher.submit_file(
            dc_chat_id=dc_chat_id, tg_chat_id=tg_chat_id, msg_id=msg_id,
            path=f"/tmp/{msg_id}.jpg", caption="фото", viewtype="Image",
            private=private, album_id=album_id, cleanup=cleanup)

    def test_file_sent_when_idle_group(self):
        self.assertTrue(self.submit_file(1))
        self.assertEqual(self.dc.sent_files, [(700, "/tmp/1.jpg", "фото", "Image")])
        self.assertEqual(self.db.get_cursor(-100), 1)

    def test_group_file_queued_when_busy_then_flushed(self):
        """Занятое окно — файл не подменяется заглушкой, а ждёт очереди."""
        cleaned = []
        self.submit(1, "раз")  # чат теперь «занят» на 15 секунд
        self.assertTrue(self.submit_file(2, cleanup=lambda: cleaned.append(2)))
        self.assertEqual(self.dc.sent_files, [])   # пока ничего не ушло
        self.assertEqual(cleaned, [])              # и кэш TDLib не тронут
        self.clock.advance(16)
        self.batcher.flush_due()
        self.assertEqual(self.dc.sent_files, [(700, "/tmp/2.jpg", "фото", "Image")])
        self.assertEqual(cleaned, [2])             # кэш убран после отправки
        self.assertEqual(self.db.get_cursor(-100), 2)
        self.assertEqual(self.db.get_dc_msg(-100, 2), 1002)  # файл замаплен

    def test_flush_sends_digest_then_files(self):
        self.submit(1, "раз")           # мгновенно, занимает окно
        self.submit(2, "два")           # в дайджест
        self.submit_file(3)             # в очередь файлов
        self.submit(4, "четыре")        # в дайджест
        self.clock.advance(16)
        self.batcher.flush_due()
        self.assertEqual(self.dc.sent[-1], (700, "#2 два\n#4 четыре"))
        self.assertEqual(self.dc.sent_files, [(700, "/tmp/3.jpg", "фото", "Image")])
        self.assertEqual(self.db.get_cursor(-100), 4)
        self.assertEqual(self.db.emails_sent_today(), 3)  # раз + дайджест + файл

    def test_private_file_sent_even_when_busy(self):
        self.submit(1, "раз", private=True, dc_chat_id=800, tg_chat_id=100)
        self.assertTrue(self.submit_file(2, private=True, dc_chat_id=800, tg_chat_id=100))
        self.assertEqual(len(self.dc.sent_files), 1)

    def test_group_file_blocked_when_budget_exhausted(self):
        for _ in range(10):
            self.db.record_email_sent()
        self.assertFalse(self.submit_file(1))
        self.assertEqual(self.dc.sent_files, [])
        self.assertEqual(self.db.get_cursor(-100), 0)  # курсор не сдвинут

    def test_album_photos_bypass_busy_window(self):
        """Фото одного альбома идут файлами подряд, не дожидаясь окон."""
        self.assertTrue(self.submit_file(1, album_id="777"))  # чат тих — файлом
        self.assertTrue(self.submit_file(2, album_id="777"))  # тот же альбом — сразу
        self.assertTrue(self.submit_file(3, album_id="777"))
        self.assertEqual(len(self.dc.sent_files), 3)

    def test_different_album_queued_not_bypassed(self):
        self.assertTrue(self.submit_file(1, album_id="777"))
        # Другой альбом в занятое окно — в очередь, как обычный файл.
        self.assertTrue(self.submit_file(2, album_id="888"))
        self.assertEqual(len(self.dc.sent_files), 1)
        self.clock.advance(16)
        self.batcher.flush_due()
        self.assertEqual(len(self.dc.sent_files), 2)  # дошёл файлом, не заглушкой

    def test_text_breaks_album_series(self):
        self.assertTrue(self.submit_file(1, album_id="777"))
        self.clock.advance(16)
        self.submit(2, "текст между фото")  # мгновенный текст сбрасывает серию
        self.assertTrue(self.submit_file(3, album_id="777"))
        self.assertEqual(len(self.dc.sent_files), 1)  # третье фото ждёт очереди

    def test_immediate_send_saves_msg_map(self):
        self.submit(1, "привет")
        self.assertEqual(self.db.get_dc_msg(-100, 1), 1001)

    def test_single_line_flush_saves_msg_map(self):
        self.submit(1, "раз")            # мгновенно, занимает окно
        self.submit(2, "два")            # буферизуется
        self.clock.advance(16)
        self.batcher.flush_due()         # дайджест из одной строки
        self.assertEqual(self.db.get_dc_msg(-100, 2), 1002)

    def test_immediate_quote_passed_to_delta(self):
        self.assertTrue(self.batcher.submit_text(
            dc_chat_id=700, tg_chat_id=-100, msg_id=1,
            line="Вася ↩#40 «старое»: ответ", private=False,
            immediate_line="Вася: ответ", quoted_dc_msg_id=990))
        self.assertEqual(self.dc.sent[-1], (700, "Вася: ответ"))
        self.assertEqual(self.dc.quotes[-1], 990)

    def test_buffered_reply_uses_text_ref(self):
        self.submit(1, "раз")  # занять окно
        self.batcher.submit_text(
            dc_chat_id=700, tg_chat_id=-100, msg_id=2,
            line="Вася ↩#40 «старое»: ответ", private=False,
            immediate_line="Вася: ответ", quoted_dc_msg_id=990)
        self.clock.advance(16)
        self.batcher.flush_due()
        # В дайджесте — текстовая ссылка, настоящей цитаты нет.
        self.assertEqual(self.dc.sent[-1], (700, "#2 Вася ↩#40 «старое»: ответ"))
        self.assertIsNone(self.dc.quotes[-1])

    def test_resume_callback_after_budget_reset(self):
        for _ in range(10):
            self.db.record_email_sent()
        self.assertFalse(self.submit(1, "не влезло"))
        resumed = []
        self.batcher.on_groups_resumed = lambda: resumed.append(True)
        # Пока бюджет исчерпан — не возобновляемся.
        self.batcher._maybe_resume_groups()
        self.assertEqual(resumed, [])
        # Имитируем новые сутки: счётчик обнулился.
        self.db._conn.execute("DELETE FROM email_quota")
        self.batcher._maybe_resume_groups()
        self.assertEqual(resumed, [True])


if __name__ == "__main__":
    unittest.main()
