from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from social2md_app.cli import is_valid_markdown
from social2md_app.image_ocr import merge_ocr_boxes
from social2md_app.xiaohongshu import (
    XiaohongshuAdapter,
    canonical_url,
    extract_initial_state,
    load_cookie,
    parse_note_detail,
    parse_profile_notes,
    render_note_markdown,
)
from social2md_app.xiaohongshu_runner import run_xiaohongshu


class TestXiaohongshuAdapter(unittest.TestCase):
    def test_canonical_url(self):
        profile = (
            "https://www.xiaohongshu.com/user/profile/6a544d11000000000f03b000"
            "?xsec_token=ABC123=&xsec_source=pc_user&extra=ignored"
        )
        self.assertEqual(
            canonical_url(profile),
            "https://www.xiaohongshu.com/user/profile/6a544d11000000000f03b000"
            "?xsec_token=ABC123%3D&xsec_source=pc_user",
        )
        note = "https://www.xiaohongshu.com/discovery/item/661122334455?xsec_token=TOK"
        self.assertEqual(
            canonical_url(note),
            "https://www.xiaohongshu.com/explore/661122334455?xsec_token=TOK",
        )
        with self.assertRaises(ValueError):
            canonical_url("https://example.com/user/profile/123")

    def test_load_cookie_priority_and_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "xhs_cookie.txt").write_text(
                "# comment line\na1=test_a1; web_session=test_sess\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("XHS_COOKIE", None)
                os.environ.pop("XHS_COOKIE_FILE", None)
                self.assertEqual(
                    load_cookie(project_root=root),
                    "a1=test_a1; web_session=test_sess",
                )
            with patch.dict(os.environ, {"XHS_COOKIE": "Cookie: a1=env_a1"}, clear=False):
                self.assertEqual(load_cookie(project_root=root), "a1=env_a1")

    def test_extract_initial_state_handles_undefined(self):
        html = (
            '<html><script>window.__INITIAL_STATE__='
            '{"a":undefined,"b":"keep undefined text","c":[undefined,1]}'
            '</script></html>'
        )
        data = extract_initial_state(html)
        self.assertIsNone(data["a"])
        self.assertEqual(data["b"], "keep undefined text")
        self.assertEqual(data["c"], [None, 1])

    def test_parse_profile_notes_requires_login_when_ids_empty(self):
        state = {
            "user": {
                "userPageData": {"basicInfo": {"nickname": "旧城以西"}},
                "notes": [[{"id": "", "noteCard": {"noteId": "", "displayTitle": "测试标题"}}]],
            }
        }
        with self.assertRaises(RuntimeError) as ctx:
            parse_profile_notes(state)
        self.assertIn("未登录", str(ctx.exception))

    def test_parse_profile_and_note_detail_with_comments(self):
        profile_state = {
            "user": {
                "userPageData": {"basicInfo": {"nickname": "旧城以西", "desc": "心理与人格"}},
                "notes": [[{
                    "id": "note001",
                    "xsecToken": "TOK_1",
                    "noteCard": {
                        "noteId": "note001",
                        "type": "normal",
                        "displayTitle": "测试图文标题",
                        "interactInfo": {"likedCount": "42"},
                        "cover": {"urlDefault": "http://sns-webpic-qc.xhscdn.com/cover.webp"},
                    },
                }]],
            }
        }
        author, entries = parse_profile_notes(profile_state)
        self.assertEqual(author["nickname"], "旧城以西")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["note_id"], "note001")
        self.assertIn("xsec_token=TOK_1", entries[0]["note_url"])

        note_state = {
            "note": {
                "noteDetailMap": {
                    "note001": {
                        "note": {
                            "noteId": "note001",
                            "title": "测试图文标题",
                            "desc": "这是图文正文内容，包含详细观点。",
                            "type": "normal",
                            "time": 1733300000000,
                            "ipLocation": "上海",
                            "user": {"nickname": "旧城以西", "userId": "u1"},
                            "tagList": [{"name": "MBTI"}, {"name": "心理学"}],
                            "interactInfo": {
                                "likedCount": "42",
                                "collectedCount": "15",
                                "commentCount": "2",
                            },
                            "imageList": [
                                {"urlDefault": "http://sns-webpic-qc.xhscdn.com/img1.webp"},
                            ],
                        },
                        "comments": {
                            "hasMore": False,
                            "list": [{
                                "id": "c1",
                                "userInfo": {"nickname": "读者A"},
                                "content": "写得太准了！",
                                "likeCount": "8",
                                "ipLocation": "北京",
                                "createTime": 1733301000000,
                                "subComments": [{
                                    "id": "c1_1",
                                    "userInfo": {"nickname": "旧城以西"},
                                    "targetComment": {"userInfo": {"nickname": "读者A"}},
                                    "content": "感谢认可！",
                                    "likeCount": "3",
                                    "ipLocation": "上海",
                                    "createTime": 1733302000000,
                                }],
                            }],
                        },
                    }
                }
            }
        }
        detail = parse_note_detail(note_state, note_id="note001", source_url=entries[0]["note_url"])
        self.assertEqual(detail["title"], "测试图文标题")
        self.assertEqual(detail["image_urls"], ["https://sns-webpic-qc.xhscdn.com/img1.webp"])
        self.assertEqual(len(detail["comments"]), 1)
        self.assertEqual(len(detail["comments"][0]["sub_comments"]), 1)

        md = render_note_markdown(detail, local_images=["images/note001/01.webp"])
        self.assertIn("## 正文", md)
        self.assertIn("![图1](images/note001/01.webp)", md)
        self.assertIn("## 评论区", md)
        self.assertIn("写得太准了！", md)
        self.assertIn("回复 @读者A：感谢认可！", md)

        with tempfile.TemporaryDirectory() as tmp:
            md_file = Path(tmp) / "note.md"
            md_file.write_text(md, encoding="utf-8")
            self.assertTrue(is_valid_markdown(md_file))

    def test_runner_mocked_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            args = SimpleNamespace(
                url="https://www.xiaohongshu.com/user/profile/6a544d11000000000f03b000?xsec_token=TOK",
                blogger="旧城以西",
                config=None,
                out_dir=base / "out",
                state_dir=base / "state",
                export_dir=base / "exports",
                pause_percent=95.0,
                resume_percent=90.0,
                min_free_gib=0.0,
                poll_seconds=1.0,
                max_items=1,
                dry_run=False,
                force=False,
            )

            fake_entries = [{
                "note_id": "note001",
                "note_url": "https://www.xiaohongshu.com/explore/note001?xsec_token=T1",
                "title": "测试图文",
                "type": "normal",
            }]
            fake_note = {
                "note_id": "note001",
                "source_url": "https://www.xiaohongshu.com/explore/note001?xsec_token=T1",
                "title": "测试图文",
                "desc": "这是测试图文的正文内容。",
                "type": "normal",
                "author": "旧城以西",
                "time": "2026-12-04 22:00",
                "ip_location": "上海",
                "tags": ["测试"],
                "interact": {"liked_count": "10", "collected_count": "5", "comment_count": "1"},
                "image_urls": ["https://example.com/1.webp"],
                "comments": [{
                    "id": "c1",
                    "author": "路人甲",
                    "content": "很有启发",
                    "like_count": "2",
                    "ip_location": "广东",
                    "create_time": "2026-12-04 22:10",
                    "sub_comments": [],
                }],
            }

            def fake_download(self, urls, target_dir, guard):
                target_dir.mkdir(parents=True, exist_ok=True)
                p = target_dir / "01.webp"
                p.write_bytes(b"WEBP")
                return [p]

            with (
                patch.object(XiaohongshuAdapter, "fetch_profile", return_value=({"nickname": "旧城以西"}, fake_entries)),
                patch.object(XiaohongshuAdapter, "fetch_note", return_value=fake_note),
                patch.object(XiaohongshuAdapter, "download_images", fake_download),
                patch("social2md_app.xiaohongshu_runner.load_cookie", return_value="a1=x; web_session=y"),
                patch("social2md_app.xiaohongshu_runner.image_ocr.is_available", return_value=True),
                patch("social2md_app.xiaohongshu_runner.image_ocr.ocr_images", return_value=["第一张图片里的文字。"]),
            ):
                rc = run_xiaohongshu(args)
                self.assertEqual(rc, 0)
                md_files = list((base / "out").glob("*.md"))
                self.assertEqual(len(md_files), 1)
                text = md_files[0].read_text(encoding="utf-8")
                self.assertIn("这是测试图文的正文内容。", text)
                self.assertIn("## 图片文字提取", text)
                self.assertIn("第一张图片里的文字。", text)
                self.assertIn("很有启发", text)

    def test_merge_ocr_boxes_joins_wrapped_lines(self):
        boxes = [
            ([[10, 10], [200, 10], [200, 30], [10, 30]], "其实ISTJ是I人里最容易被认成E人的隐", 0.99),
            ([[10, 35], [100, 35], [100, 55], [10, 55]], "藏款。", 0.99),
            ([[10, 90], [200, 90], [200, 110], [10, 110]], "第二段开头", 0.99),
        ]
        merged = merge_ocr_boxes(boxes)
        self.assertEqual(merged, "其实ISTJ是I人里最容易被认成E人的隐藏款。\n\n第二段开头")


if __name__ == "__main__":
    unittest.main()
