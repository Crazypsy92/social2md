import json
import tempfile
import unittest
from pathlib import Path

from social2md_app.archive import (
    INDEX_RELATIVE_PATH,
    is_archived_completed,
    load_archive_index,
    scan_archive,
)
from social2md_app.state import TaskState


VALID_MARKDOWN = "# 标题\n\n## 原文案\n\n原文案\n\n## 口播转录\n\n有效的转录内容。\n"


class ArchiveIndexTests(unittest.TestCase):
    def test_scan_registers_outputs_and_survives_local_deletion(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output" / "测试博主" / "2026-12-25"
            output.mkdir(parents=True)
            video_md = output / "标题_BV1xx411c7mD.md"
            video_md.write_text(VALID_MARKDOWN, encoding="utf-8")
            review_md = output / "待复核_BV1yy411c7mE.md"
            review_md.write_text(VALID_MARKDOWN, encoding="utf-8")
            note_md = output / "图文_0123456789abcdef01234567.md"
            note_md.write_text(VALID_MARKDOWN, encoding="utf-8")
            state_dir = root / "state"
            with TaskState(state_dir / "bilibili_test.sqlite3") as state:
                state.mark_work(
                    "BV1xx411c7mD", "COMPLETED", title="标题",
                    md_path=r"D:\old-machine\missing\标题_BV1xx411c7mD.md",
                    platform="bilibili",
                )
                state.mark_work(
                    "BV1yy411c7mE", "REVIEW_REQUIRED", title="待复核",
                    md_path=str(review_md),
                    platform="bilibili",
                )

            payload = scan_archive(root, timestamp="2026-12-25T00:00:00+00:00")

            self.assertEqual(payload["count"], 2)
            self.assertTrue((root / INDEX_RELATIVE_PATH).is_file())
            indexed = load_archive_index(root)
            self.assertEqual(set(indexed), {
                ("bilibili", "BV1xx411c7mD"),
                ("xiaohongshu", "0123456789abcdef01234567"),
            })
            entry = indexed[("bilibili", "BV1xx411c7mD")]
            self.assertEqual(entry["md_path"], "output/测试博主/2026-12-25/标题_BV1xx411c7mD.md")
            self.assertEqual(entry["blogger"], "测试博主")
            self.assertTrue(is_archived_completed(root, "bilibili", "BV1xx411c7mD"))
            self.assertFalse(is_archived_completed(root, "bilibili", "BV1yy411c7mE"))

            video_md.unlink()
            note_md.write_text("# 已损坏\n", encoding="utf-8")
            self.assertTrue(is_archived_completed(root, "bilibili", "BV1xx411c7mD"))
            self.assertFalse(is_archived_completed(root, "xiaohongshu", "0123456789abcdef01234567"))

    def test_scan_ignores_auxiliary_backup_invalid_and_unsafe_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = root / "output" / "博主"
            (base / "2026-12-25").mkdir(parents=True)
            (base / "2026-12-25" / "正常_BV1xx411c7mD.md").write_text(VALID_MARKDOWN, encoding="utf-8")
            (base / "2026-12-25" / "损坏_BV1xx411c7mE.md").write_text("# 空\n", encoding="utf-8")
            backup = root / "output" / "博主 - 副本" / "2026-12-25"
            backup.mkdir(parents=True)
            (backup / "备份_BV1zz411c7mF.md").write_text(VALID_MARKDOWN, encoding="utf-8")
            work = base / "_work"
            work.mkdir()
            (work / "0123456789012345678_临时.md").write_text(VALID_MARKDOWN, encoding="utf-8")
            state_dir = root / "state"
            with TaskState(state_dir / "escape.sqlite3") as state:
                state.mark_work(
                    "BV1ab411c7mG", "COMPLETED", title="越界",
                    md_path="../outside.md", platform="bilibili",
                )
            outside = root / "outside.md"
            outside.write_text(VALID_MARKDOWN, encoding="utf-8")

            payload = scan_archive(root, timestamp="2026-12-25T00:00:00+00:00")

            self.assertEqual(payload["count"], 1)
            self.assertEqual(payload["works"][0]["content_id"], "BV1xx411c7mD")

    def test_missing_or_malformed_index_is_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertFalse(is_archived_completed(root, "bilibili", "BV1xx411c7mD"))
            index = root / INDEX_RELATIVE_PATH
            index.parent.mkdir(parents=True)
            index.write_text("not json", encoding="utf-8")
            self.assertFalse(is_archived_completed(root, "bilibili", "BV1xx411c7mD"))
            index.write_text(json.dumps({
                "version": 1,
                "works": [{
                    "platform": "bilibili", "content_id": "BV1xx411c7mD",
                    "md_path": "../outside.md", "size": 1, "sha256": "0" * 64,
                }],
            }), encoding="utf-8")
            self.assertFalse(is_archived_completed(root, "bilibili", "BV1xx411c7mD"))


if __name__ == "__main__":
    unittest.main()
