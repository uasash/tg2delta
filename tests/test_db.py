import unittest

from golub.db import BridgeDB


class BridgeDBTest(unittest.TestCase):
    def setUp(self):
        self.db = BridgeDB(":memory:")

    def tearDown(self):
        self.db.close()

    def test_chat_map(self):
        self.assertIsNone(self.db.get_dc_chat(100))
        self.db.map_chats(100, 7, "Alice")
        self.assertEqual(self.db.get_dc_chat(100), 7)
        self.assertEqual(self.db.get_tg_chat(7), 100)
        self.assertIsNone(self.db.get_tg_chat(8))
        self.assertEqual(self.db.all_mappings(), [(100, 7, "Alice")])

    def test_cursor_moves_only_forward(self):
        self.assertEqual(self.db.get_cursor(100), 0)
        self.db.advance_cursor(100, 50)
        self.assertEqual(self.db.get_cursor(100), 50)
        self.db.advance_cursor(100, 40)  # назад не двигается
        self.assertEqual(self.db.get_cursor(100), 50)
        self.db.advance_cursor(100, 60)
        self.assertEqual(self.db.get_cursor(100), 60)

    def test_dc_seen_dedup(self):
        self.assertFalse(self.db.is_dc_seen(1))
        self.db.mark_dc_seen(1)
        self.assertTrue(self.db.is_dc_seen(1))
        self.db.mark_dc_seen(1)  # повторная пометка безвредна
        self.assertTrue(self.db.is_dc_seen(1))
        self.assertFalse(self.db.is_dc_seen(2))

    def test_msg_map(self):
        self.db.save_msg_map(100, 45, 900)
        self.assertEqual(self.db.get_dc_msg(100, 45), 900)
        self.assertEqual(self.db.get_tg_msg(900), (100, 45))
        self.assertIsNone(self.db.get_dc_msg(100, 46))
        self.assertIsNone(self.db.get_tg_msg(901))
        # TDLib заменил временный id настоящим.
        self.db.update_tg_msg_id(100, 45, 46)
        self.assertEqual(self.db.get_tg_msg(900), (100, 46))
        # Чистка: свежие записи остаются.
        self.db.prune_msg_map(keep_days=14)
        self.assertEqual(self.db.get_dc_msg(100, 46), 900)
        self.db.prune_msg_map(keep_days=0)
        self.assertIsNone(self.db.get_dc_msg(100, 46))

    def test_contacts_cache(self):
        self.assertIsNone(self.db.get_contact_name(5))
        self.db.save_contact_name(5, "Bob")
        self.assertEqual(self.db.get_contact_name(5), "Bob")


if __name__ == "__main__":
    unittest.main()
