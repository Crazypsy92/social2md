"""一次性真扫登记脚本（不下载视频、不转录）。

逐页抓取抖音主页作品的 aweme_id + desc，与本地 output 里已有 md 的标题
做归一化匹配。命中且对应 md 校验有效者，以 platform=douyin 写进统一状态库
标为 COMPLETED；未命中的作品不写状态（仅打印），避免把未产出的作品误记为已完成。

状态库文件名按主页 URL 的 sha256[:20]，与 social2md.py 真扫时完全一致，
因此未来真扫同一主页能命中同一库，已登记作品会被识别为已处理而跳过。
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import sys
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[0]
sys.path.insert(0, str(PROJECT_ROOT))

from social2md_app.cli import load_cookie_and_settings, is_valid_markdown  # noqa: E402
from social2md_app.state import TaskState  # noqa: E402

# 只有标题、没有作品ID前缀的目标博主 -> 主页 sec_user_id（来自 douyin_users.db）
BLOGGERS = {
    "范不慌": "MS4wLjABAAAAwvxC6MPBZ9ls",  # 占位，运行时从 douyin_users.db 取完整值
}

ID_PREFIX = re.compile(r"^(\d{18,20})_")


def normalize_title(text: str) -> str:
    """归一化标题：去前后空白、去掉 .md 后缀、去掉 aweme_id 前缀、
    去掉末尾 _<8位hash>（input-dir 模式生成的 content_id 截短）、
    去掉所有 #话题 及其后的标签内容，只保留纯正文，便于和平台 desc 比对。"""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = text.rsplit(".md", 1)[0]
    # 去掉开头的 aweme_id 前缀（若有）
    text = ID_PREFIX.sub("", text)
    # 去掉末尾 _xxxxxxxx（8位hex，input-dir content_id 截短）
    text = re.sub(r"_[0-9a-fA-F]{8}$", "", text)
    # 去掉所有 # 话题标签（# 到下一个空白或结尾）
    text = re.sub(r"#[^\s#]*", "", text)
    text = text.replace("　", " ")
    text = re.sub(r"\s+", "", text)
    return text.strip().lower()


def extract_original_desc(md_path: Path) -> str:
    """从 md 文件内的「## 原文案」段落提取第一行完整作品描述。
    本地文件名往往被人为精简（含 ...... 截断），原文案段落才是平台原始 desc。"""
    try:
        content = md_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ""
    if "## 原文案" not in content:
        return ""
    seg = content.split("## 原文案", 1)[1]
    # 截到下一个 ## 标题
    seg = re.split(r"\n##\s", seg, maxsplit=1)[0]
    # 原文案段落的第一行非空行（可能以#话题开头，但那也是desc的一部分）
    for line in seg.splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def build_local_index(output_root: Path, blogger: str) -> dict[str, Path]:
    """建立 归一化标题 -> md路径 索引（覆盖该博主所有批次日期目录）。

    key 优先级：md 内部「## 原文案」第一行 > 文件名归一化。
    文件名可能被精简截断，原文案才是平台原始 desc。"""
    base = output_root / blogger
    index: dict[str, Path] = {}
    if not base.is_dir():
        return index
    for md in base.rglob("*.md"):
        if md.name.startswith("_"):  # 跳过 _低置信度清单.md 等辅助文件
            continue
        desc = extract_original_desc(md)
        key = normalize_title(desc) if desc else normalize_title(md.name)
        if key:
            index.setdefault(key, md)
    return index


async def scan_blogger(sec_user_id: str, blogger: str, batch_size: int = 30,
                        max_items: int = 0) -> None:
    url = f"https://www.douyin.com/user/{sec_user_id}"
    state_key = hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
    state_path = PROJECT_ROOT / "state" / f"{state_key}.sqlite3"

    cookie, settings = load_cookie_and_settings(PROJECT_ROOT / "douyin_cookie.yaml")
    from f2.apps.douyin.handler import DouyinHandler

    kwargs = {
        "headers": {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
            "Referer": "https://www.douyin.com/",
        },
        "proxies": {"http://": None, "https://": None},
        "cookie": cookie,
        "url": url,
        "path": str(PROJECT_ROOT / "videos" / blogger),
        "mode": "post",
        "naming": "{aweme_id}_{desc}",
        "desc": True, "cover": False, "music": False, "folderize": False,
        "interval": "all",
        "timeout": int(settings.get("timeout", 10)),
        "max_retries": int(settings.get("max_retries", 3)),
        "max_connections": 2, "max_tasks": 1,
        "page_counts": batch_size, "max_counts": batch_size,
    }
    handler = DouyinHandler(kwargs)
    local_index = build_local_index(PROJECT_ROOT / "output", blogger)
    print(f"[{blogger}] 本地 md 标题索引: {len(local_index)} 条；状态库: {state_path.name}")

    matched = unmatched = fuzzy = already = invalid = 0
    seen_ids: set[str] = set()
    matched_md_keys: set[str] = set()  # 记录被命中的本地md key，供最后对账
    cursor = 0
    exhausted = False

    with TaskState(state_path) as state:
        while not exhausted:
            async for page in handler.fetch_user_post_videos(
                sec_user_id, 0, cursor, batch_size, batch_size
            ):
                items = page._to_list()
                page_cursor = getattr(page, "max_cursor", None)
                has_more = bool(getattr(page, "has_more", False))
                for item in items:
                    aweme_id = str(item.get("aweme_id") or "")
                    if not aweme_id or aweme_id in seen_ids:
                        continue
                    seen_ids.add(aweme_id)
                    desc = str(item.get("desc") or "")
                    key = normalize_title(desc)
                    record = state.get_work(aweme_id)
                    if record and record.get("status") == "COMPLETED":
                        already += 1
                        continue
                    md_path = local_index.get(key)
                    match_source = "exact"
                    if md_path is None:
                        # 模糊兜底：仅在精确未命中时，从本地索引找最相似的
                        best_key, best_ratio = None, 0.0
                        for lk in local_index:
                            if lk in matched_md_keys:
                                continue  # 已被命中的md不再重复匹配
                            r = SequenceMatcher(None, key, lk).ratio()
                            if r > best_ratio:
                                best_ratio, best_key = r, lk
                        if best_key and best_ratio >= 0.85:
                            md_path = local_index[best_key]
                            match_source = "fuzzy"
                            fuzzy += 1
                        else:
                            unmatched += 1
                            if unmatched <= 10:
                                best = f"(最相似:{best_ratio:.0%})" if best_key else "(无相似)"
                                print(f"  未匹配: {aweme_id} | {desc[:40]} {best}")
                            continue
                    if not is_valid_markdown(md_path):
                        invalid += 1
                        print(f"  md无效: {md_path.name}")
                        continue
                    state.mark_work(
                        aweme_id, "COMPLETED", title=desc or aweme_id,
                        md_path=str(md_path),
                        error=None if match_source == "exact" else f"模糊匹配({best_ratio:.0%})",
                        platform="douyin",
                    )
                    matched_md_keys.add(key if match_source == "exact" else best_key)
                    matched += 1
                    if max_items and len(seen_ids) >= max_items:
                        exhausted = True
                        break
                if exhausted:
                    break
                if has_more:
                    if page_cursor is None or str(page_cursor) == str(cursor):
                        print("  分页游标未前进，停止。")
                        exhausted = True
                        break
                    cursor = int(page_cursor)
                    state.set_cursor(cursor)
                    print(f"  翻页 cursor={cursor}，已累计 {len(seen_ids)} 个作品")
                else:
                    exhausted = True
                    state.set_meta("exhausted", "1")
                if exhausted:
                    break
            if max_items and len(seen_ids) >= max_items:
                break

        print(f"[{blogger}] 完成: 平台作品 {len(seen_ids)} | "
              f"精确匹配 {matched - fuzzy} | 模糊匹配 {fuzzy} | 本地无对应md {unmatched} | "
              f"已登记跳过 {already} | md无效 {invalid}")
        # 对账：本地索引有多少 md 没被任何平台作品命中
        unmatched_local = [k for k in local_index if k not in matched_md_keys]
        print(f"  本地md对账: 本地索引 {len(local_index)} | 被命中 {len(matched_md_keys)} | 未命中 {len(unmatched_local)}")
        if unmatched_local:
            print(f"  未命中本地md样例(前5):")
            for k in unmatched_local[:5]:
                print(f"    - {k[:50]}")


def main() -> int:
    # 从 douyin_users.db 取完整 sec_user_id
    import sqlite3
    target = sys.argv[1] if len(sys.argv) > 1 else "范不慌"
    max_items = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    con = sqlite3.connect(PROJECT_ROOT / "douyin_users.db")
    con.row_factory = sqlite3.Row
    row = con.execute(
        "SELECT sec_user_id FROM user_info_web WHERE nickname LIKE ?",
        (f"%{target}%",),
    ).fetchone()
    con.close()
    if not row:
        print(f"未在 douyin_users.db 找到博主: {target}")
        return 2
    asyncio.run(scan_blogger(row["sec_user_id"], target, max_items=max_items))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
