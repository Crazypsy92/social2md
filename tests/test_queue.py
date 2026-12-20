from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from social2md_app import queue as queue_mod


class QueueEntryTest(unittest.TestCase):
    def test_accepts_bilibili_space_url(self):
        entry = queue_mod.QueueEntry(url="https://space.bilibili.com/123456/video")
        entry.validate()  # 不抛异常即通过

    def test_accepts_douyin_url(self):
        queue_mod.QueueEntry(url="https://www.douyin.com/user/abcdef").validate()

    def test_accepts_xiaohongshu_url(self):
        queue_mod.QueueEntry(url="https://www.xiaohongshu.com/user/profile/xyz").validate()

    def test_rejects_unknown_scheme(self):
        with self.assertRaises(ValueError):
            queue_mod.QueueEntry(url="ftp://example.com/video").validate()

    def test_rejects_unknown_host(self):
        with self.assertRaises(ValueError):
            queue_mod.QueueEntry(url="https://example.com/watch").validate()

    def test_to_dict_omits_empty_optional_fields(self):
        entry = queue_mod.QueueEntry(url="https://space.bilibili.com/1/video")
        self.assertEqual(entry.to_dict(), {"url": "https://space.bilibili.com/1/video", "enabled": True})

    def test_to_dict_keeps_custom_blogger_and_note(self):
        entry = queue_mod.QueueEntry(
            url="https://space.bilibili.com/1/video",
            blogger="某某UP主",
            note="优先处理",
        )
        self.assertEqual(entry.to_dict(), {
            "url": "https://space.bilibili.com/1/video",
            "blogger": "某某UP主",
            "enabled": True,
            "note": "优先处理",
        })


class QueueFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "up_queue.yaml"

    def tearDown(self):
        self._tmp.cleanup()

    def _seed(self):
        queue_mod.add_entry(self.path, "https://space.bilibili.com/1/video", "UP一号")
        queue_mod.add_entry(self.path, "https://space.bilibili.com/2/video", "UP二号")
        queue_mod.add_entry(self.path, "https://www.douyin.com/user/abc", "抖音号")

    def test_add_appends_and_detects_duplicate(self):
        queue_mod.add_entry(self.path, "https://space.bilibili.com/1/video", "UP一号")
        with self.assertRaises(ValueError):
            queue_mod.add_entry(self.path, "https://space.bilibili.com/1/video", "重复")
        entries = queue_mod.load_entries(self.path)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].blogger, "UP一号")

    def test_remove_by_1based_index(self):
        self._seed()
        removed = queue_mod.remove_entry(self.path, 2)
        self.assertEqual(removed.blogger, "UP二号")
        entries = queue_mod.load_entries(self.path)
        self.assertEqual([e.blogger for e in entries], ["UP一号", "抖音号"])

    def test_remove_out_of_range(self):
        self._seed()
        with self.assertRaises(IndexError):
            queue_mod.remove_entry(self.path, 99)

    def test_move_reorders_queue(self):
        self._seed()
        # 把第 3 条（抖音号）移到第 1 位
        entries = queue_mod.move_entry(self.path, 3, 1)
        self.assertEqual([e.blogger for e in entries], ["抖音号", "UP一号", "UP二号"])

    def test_toggle_flips_enabled(self):
        self._seed()
        entry = queue_mod.toggle_entry(self.path, 2)
        self.assertFalse(entry.enabled)
        # 持久化验证
        entries = queue_mod.load_entries(self.path)
        self.assertFalse(entries[1].enabled)

    def test_load_empty_queue(self):
        entries = queue_mod.load_entries(self.path)
        self.assertEqual(entries, [])

    def test_format_listing_shows_status(self):
        self._seed()
        queue_mod.toggle_entry(self.path, 2)
        listing = queue_mod.format_listing(queue_mod.load_entries(self.path))
        self.assertIn("UP一号", listing)
        self.assertIn("UP二号", listing)
        # 禁用条目应带 ✗ 标记
        self.assertIn("✗", listing)


if __name__ == "__main__":
    unittest.main()
