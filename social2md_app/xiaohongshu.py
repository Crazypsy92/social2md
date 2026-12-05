from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

SHANGHAI_TZ = timezone(timedelta(hours=8))

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.xiaohongshu.com/",
}


def canonical_url(url: str) -> str:
    """只接受小红书作者主页或单篇笔记链接，保留必要的 xsec_token 参数。"""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("小红书链接必须使用 HTTP 或 HTTPS")
    if parsed.hostname not in {"www.xiaohongshu.com", "xiaohongshu.com"}:
        raise ValueError("请提供小红书作者主页或笔记链接（www.xiaohongshu.com）")

    query = parse_qs(parsed.query)
    kept: dict[str, str] = {}
    for key in ("xsec_token", "xsec_source"):
        val = query.get(key, [""])[0].strip()
        if val:
            kept[key] = val
    suffix = f"?{urlencode(kept)}" if kept else ""

    profile_match = re.fullmatch(r"/user/profile/([0-9A-Za-z]+)/?", parsed.path)
    if profile_match:
        return f"https://www.xiaohongshu.com/user/profile/{profile_match[1]}{suffix}"

    note_match = re.fullmatch(r"/(?:explore|discovery/item)/([0-9A-Za-z]+)/?", parsed.path)
    if note_match:
        return f"https://www.xiaohongshu.com/explore/{note_match[1]}{suffix}"

    raise ValueError("请提供小红书作者主页（/user/profile/...）或笔记链接（/explore/...）")


def is_profile_url(url: str) -> bool:
    parsed = urlparse(canonical_url(url))
    return parsed.path.startswith("/user/profile/")


def extract_note_id_from_url(url: str) -> str | None:
    parsed = urlparse(canonical_url(url))
    match = re.fullmatch(r"/explore/([0-9A-Za-z]+)", parsed.path)
    return match[1] if match else None


def load_cookie(cookie_path: Path | None = None, project_root: Path | None = None) -> str:
    """按优先级加载小红书 Cookie，绝不打印或记录凭证内容。"""
    env_cookie = os.environ.get("XHS_COOKIE", "").strip()
    if env_cookie:
        return _clean_cookie_text(env_cookie)

    env_file = os.environ.get("XHS_COOKIE_FILE", "").strip()
    if env_file:
        path = Path(env_file).expanduser()
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise RuntimeError("无法读取 XHS_COOKIE_FILE 指定的凭证文件") from exc
        cleaned = _clean_cookie_text(content)
        if not cleaned:
            raise RuntimeError("XHS_COOKIE_FILE 指定的凭证文件为空")
        return cleaned

    candidates = []
    if cookie_path is not None:
        candidates.append(cookie_path.expanduser())
    if project_root is not None:
        candidates.append(project_root / "xhs_cookie.txt")

    for candidate in candidates:
        if candidate.is_file():
            try:
                content = candidate.read_text(encoding="utf-8")
            except OSError as exc:
                raise RuntimeError("无法读取小红书 Cookie 文件") from exc
            cleaned = _clean_cookie_text(content)
            if cleaned:
                return cleaned
    return ""


def _clean_cookie_text(text: str) -> str:
    lines = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    joined = "; ".join(lines).strip()
    if joined.lower().startswith("cookie:"):
        joined = joined.split(":", 1)[1].strip()
    return joined


def extract_initial_state(html: str) -> dict[str, Any]:
    """从小红书 SSR HTML 中解析 window.__INITIAL_STATE__。"""
    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not match:
        raise RuntimeError("页面中未找到小红书初始化数据，可能触发了登录拦截或风控校验")
    raw = match.group(1)
    # 仅将 JSON 值位置上的裸 undefined 及空 Map/Set 构造器替换为合法 JSON。
    sanitized = re.sub(r"(?<=[:\[,])\s*undefined\b", " null", raw)
    sanitized = re.sub(r"(?<=[:\[,])\s*new\s+Map\(\s*\[\s*\]\s*\)", " {}", sanitized)
    sanitized = re.sub(r"(?<=[:\[,])\s*new\s+Set\(\s*\[\s*\]\s*\)", " []", sanitized)
    try:
        data = json.loads(sanitized)
    except json.JSONDecodeError as exc:
        raise RuntimeError("小红书页面数据解析失败，站点结构可能已变化") from exc
    if not isinstance(data, dict):
        raise RuntimeError("小红书页面数据结构异常")
    return data


def _format_timestamp(ms: Any) -> str:
    if not ms:
        return ""
    try:
        value = int(ms)
        if value > 10**12:
            value = value / 1000.0
        return datetime.fromtimestamp(value, tz=SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return ""


def _normalize_image_url(url: str) -> str:
    url = (url or "").strip()
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def parse_profile_notes(state_data: dict[str, Any]) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """解析作者基础信息与主页笔记列表。"""
    user_section = state_data.get("user") or {}
    basic = (user_section.get("userPageData") or {}).get("basicInfo") or {}
    author_info = {
        "nickname": str(basic.get("nickname") or "").strip(),
        "desc": str(basic.get("desc") or "").strip(),
        "ip_location": str(basic.get("ipLocation") or "").strip(),
    }

    raw_notes = user_section.get("notes") or []
    flat_items: list[dict[str, Any]] = []
    for group in raw_notes:
        if isinstance(group, list):
            flat_items.extend(item for item in group if isinstance(item, dict))
        elif isinstance(group, dict):
            flat_items.append(group)

    entries: list[dict[str, Any]] = []
    missing_id_count = 0
    for item in flat_items:
        card = item.get("noteCard") if isinstance(item.get("noteCard"), dict) else item
        note_id = str(item.get("id") or card.get("noteId") or "").strip()
        xsec_token = str(item.get("xsecToken") or card.get("xsecToken") or "").strip()
        if not note_id:
            missing_id_count += 1
            continue
        query = {"xsec_source": "pc_user"}
        if xsec_token:
            query["xsec_token"] = xsec_token
        note_url = f"https://www.xiaohongshu.com/explore/{note_id}?{urlencode(query)}"
        interact = card.get("interactInfo") or {}
        cover = card.get("cover") or {}
        entries.append({
            "note_id": note_id,
            "xsec_token": xsec_token,
            "title": str(card.get("displayTitle") or note_id).strip(),
            "type": str(card.get("type") or "normal").strip(),
            "liked_count": str(interact.get("likedCount") or "0"),
            "cover_url": _normalize_image_url(cover.get("urlDefault") or cover.get("urlPre") or ""),
            "note_url": note_url,
            "author": author_info["nickname"],
        })

    if flat_items and not entries and missing_id_count > 0:
        raise RuntimeError(
            "小红书未登录或 Cookie 已失效：主页返回了笔记卡片但 noteId 全部为空，"
            "请在 xhs_cookie.txt 或环境变量 XHS_COOKIE 中配置已登录的小红书网页版 Cookie。"
        )
    return author_info, entries


def _parse_comment_item(raw: dict[str, Any]) -> dict[str, Any]:
    user = raw.get("userInfo") or raw.get("user_info") or {}
    sub_raw = raw.get("subComments") or raw.get("sub_comments") or []
    sub_comments = []
    for sub in sub_raw:
        if not isinstance(sub, dict):
            continue
        sub_user = sub.get("userInfo") or sub.get("user_info") or {}
        target_comment = sub.get("targetComment") or sub.get("target_comment") or {}
        target_user = target_comment.get("userInfo") or target_comment.get("user_info") or {}
        sub_comments.append({
            "id": str(sub.get("id") or ""),
            "author": str(sub_user.get("nickname") or "匿名用户").strip(),
            "reply_to": str(target_user.get("nickname") or "").strip(),
            "content": str(sub.get("content") or "").strip(),
            "like_count": str(sub.get("likeCount") or sub.get("like_count") or "0"),
            "ip_location": str(sub.get("ipLocation") or sub.get("ip_location") or "").strip(),
            "create_time": _format_timestamp(sub.get("createTime") or sub.get("create_time")),
        })
    return {
        "id": str(raw.get("id") or ""),
        "author": str(user.get("nickname") or "匿名用户").strip(),
        "content": str(raw.get("content") or "").strip(),
        "like_count": str(raw.get("likeCount") or raw.get("like_count") or "0"),
        "ip_location": str(raw.get("ipLocation") or raw.get("ip_location") or "").strip(),
        "create_time": _format_timestamp(raw.get("createTime") or raw.get("create_time")),
        "sub_comments": sub_comments,
    }


def parse_note_detail(
    state_data: dict[str, Any],
    note_id: str | None = None,
    source_url: str = "",
) -> dict[str, Any]:
    """解析单篇笔记的正文、图片列表与评论。"""
    note_section = state_data.get("note") or {}
    detail_map = note_section.get("noteDetailMap") or {}
    if not isinstance(detail_map, dict) or not detail_map:
        raise RuntimeError(
            "未能提取小红书笔记详情（noteDetailMap 为空），可能是 Cookie 失效、xsec_token 过期或笔记不可见。"
        )

    entry = detail_map.get(note_id) if note_id and note_id in detail_map else None
    if not isinstance(entry, dict) or not entry.get("note"):
        for candidate in detail_map.values():
            if isinstance(candidate, dict) and candidate.get("note"):
                entry = candidate
                break

    if not isinstance(entry, dict) or not isinstance(entry.get("note"), dict) or not entry["note"]:
        raise RuntimeError("小红书笔记详情为空，请检查登录态或链接是否有效。")

    note = entry["note"]
    resolved_id = str(note.get("noteId") or note_id or "").strip()
    user = note.get("user") or {}
    interact = note.get("interactInfo") or {}
    tags = [
        str(tag.get("name") or "").strip()
        for tag in (note.get("tagList") or [])
        if isinstance(tag, dict) and str(tag.get("name") or "").strip()
    ]

    image_urls: list[str] = []
    for img in note.get("imageList") or []:
        if not isinstance(img, dict):
            continue
        chosen = img.get("urlDefault") or ""
        if not chosen:
            for info in img.get("infoList") or []:
                if isinstance(info, dict) and info.get("imageScene") == "WB_DFT" and info.get("url"):
                    chosen = info["url"]
                    break
        if not chosen:
            chosen = img.get("urlPre") or img.get("url") or ""
        chosen = _normalize_image_url(chosen)
        if chosen and chosen not in image_urls:
            image_urls.append(chosen)

    raw_comments = (entry.get("comments") or {}).get("list") or []
    comments = [_parse_comment_item(c) for c in raw_comments if isinstance(c, dict)]

    return {
        "note_id": resolved_id,
        "source_url": source_url or f"https://www.xiaohongshu.com/explore/{resolved_id}",
        "title": str(note.get("title") or resolved_id).strip(),
        "desc": str(note.get("desc") or "").strip(),
        "type": str(note.get("type") or "normal").strip(),
        "author": str(user.get("nickname") or "").strip(),
        "author_id": str(user.get("userId") or "").strip(),
        "time": _format_timestamp(note.get("time")),
        "ip_location": str(note.get("ipLocation") or "").strip(),
        "tags": tags,
        "interact": {
            "liked_count": str(interact.get("likedCount") or "0"),
            "collected_count": str(interact.get("collectedCount") or "0"),
            "comment_count": str(interact.get("commentCount") or "0"),
            "share_count": str(interact.get("shareCount") or "0"),
        },
        "image_urls": image_urls,
        "comments": comments,
        "comments_has_more": bool((entry.get("comments") or {}).get("hasMore")),
    }


def render_note_markdown(
    note: dict[str, Any],
    local_images: list[str] | None = None,
    image_texts: list[str] | None = None,
) -> str:
    """将小红书图文笔记、图片 OCR 文字及评论渲染为标准 Markdown。"""
    title = note.get("title") or note.get("note_id") or "未命名笔记"
    lines = [f"# {title}", ""]

    meta_lines = []
    if note.get("source_url"):
        meta_lines.append(f"- 来源：{note['source_url']}")
    if note.get("author"):
        meta_lines.append(f"- 作者：{note['author']}")
    if note.get("time"):
        meta_lines.append(f"- 发布时间：{note['time']}")
    if note.get("ip_location"):
        meta_lines.append(f"- IP 属地：{note['ip_location']}")
    interact = note.get("interact") or {}
    if interact:
        meta_lines.append(
            f"- 互动：点赞 {interact.get('liked_count', '0')} · "
            f"收藏 {interact.get('collected_count', '0')} · "
            f"评论 {interact.get('comment_count', '0')}"
        )
    tags = note.get("tags") or []
    if tags:
        meta_lines.append("- 标签：" + " ".join(f"#{t}" for t in tags))
    if meta_lines:
        lines.extend(meta_lines)
        lines.append("")

    lines.append("## 正文")
    lines.append("")
    desc = (note.get("desc") or "").strip()
    lines.append(desc if desc else "（无正文文字，见下方图片文字提取与配图）")
    lines.append("")

    if image_texts:
        non_empty = [(idx, txt.strip()) for idx, txt in enumerate(image_texts, 1) if txt and txt.strip()]
        if non_empty:
            lines.append("## 图片文字提取")
            lines.append("")
            for idx, txt in non_empty:
                lines.append(f"### 图 {idx}")
                lines.append("")
                lines.append(txt)
                lines.append("")

    images = local_images if local_images else (note.get("image_urls") or [])
    if images:
        lines.append("## 配图")
        lines.append("")
        for idx, img_ref in enumerate(images, 1):
            lines.append(f"![图{idx}]({img_ref})")
        lines.append("")

    lines.append("## 评论区")
    lines.append("")
    comments = note.get("comments") or []
    if not comments:
        lines.append("（暂无公开评论）")
    else:
        for idx, c in enumerate(comments, 1):
            header_parts = [f"**{c['author']}**"]
            if c.get("ip_location"):
                header_parts.append(c["ip_location"])
            if c.get("create_time"):
                header_parts.append(c["create_time"])
            header_parts.append(f"赞 {c.get('like_count', '0')}")
            lines.append(f"{idx}. {' · '.join(header_parts)}")
            lines.append(f"   {c.get('content') or '（图片/表情评论）'}")
            for sub in c.get("sub_comments") or []:
                reply_prefix = f"回复 @{sub['reply_to']}：" if sub.get("reply_to") else ""
                sub_parts = [f"**{sub['author']}**"]
                if sub.get("ip_location"):
                    sub_parts.append(sub["ip_location"])
                if sub.get("create_time"):
                    sub_parts.append(sub["create_time"])
                sub_parts.append(f"赞 {sub.get('like_count', '0')}")
                lines.append(f"   - {' · '.join(sub_parts)}：{reply_prefix}{sub.get('content') or '（图片/表情评论）'}")
    lines.append("")
    return "\n".join(lines)


def access_error(exc: Exception) -> str:
    message = str(exc)
    if any(k in message for k in ("Cookie", "未登录", "noteId", "noteDetailMap", "初始化数据")):
        return message
    if "403" in message or "401" in message:
        return "小红书拒绝访问（HTTP 401/403），请检查 xhs_cookie.txt 或 XHS_COOKIE 是否有效"
    if "429" in message or "461" in message:
        return "小红书触发限流或风控校验，请稍后重试"
    return f"小红书采集失败：{message}"


class XiaohongshuAdapter:
    """小红书作者主页、图文笔记及评论适配器。"""

    def __init__(self, cookie: str = "", timeout: float = 30.0, retries: int = 2):
        self.cookie = cookie.strip()
        self.timeout = timeout
        self.retries = max(0, retries)

    def _headers(self, referer: str = "https://www.xiaohongshu.com/") -> dict[str, str]:
        headers = dict(DEFAULT_HEADERS)
        headers["Referer"] = referer
        if self.cookie:
            headers["Cookie"] = self.cookie
        return headers

    def _get_html(self, url: str, referer: str = "https://www.xiaohongshu.com/") -> str:
        last_exc: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                with httpx.Client(follow_redirects=True, timeout=self.timeout) as client:
                    resp = client.get(url, headers=self._headers(referer=referer))
                    resp.raise_for_status()
                    return resp.text
            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt >= self.retries:
                    raise
        raise last_exc or RuntimeError("请求失败")

    def fetch_profile(self, url: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
        target = canonical_url(url)
        html = self._get_html(target)
        state_data = extract_initial_state(html)
        return parse_profile_notes(state_data)

    def fetch_note(
        self,
        url: str,
        note_id: str | None = None,
        referer: str = "https://www.xiaohongshu.com/",
    ) -> dict[str, Any]:
        target = canonical_url(url)
        resolved_id = note_id or extract_note_id_from_url(target)
        html = self._get_html(target, referer=referer)
        state_data = extract_initial_state(html)
        return parse_note_detail(state_data, note_id=resolved_id, source_url=target)

    def download_images(
        self,
        image_urls: list[str],
        target_dir: Path,
        guard,
    ) -> list[Path]:
        if not image_urls:
            return []
        target_dir.mkdir(parents=True, exist_ok=True)
        saved: list[Path] = []
        with httpx.Client(follow_redirects=True, timeout=self.timeout) as client:
            for idx, img_url in enumerate(image_urls, 1):
                guard.assert_can_start()
                resp = client.get(img_url, headers={"User-Agent": DEFAULT_HEADERS["User-Agent"], "Referer": "https://www.xiaohongshu.com/"})
                resp.raise_for_status()
                content_type = resp.headers.get("content-type", "").lower()
                ext = ".jpg"
                if "webp" in content_type or "webp" in img_url.lower():
                    ext = ".webp"
                elif "png" in content_type or ".png" in img_url.lower():
                    ext = ".png"
                dest = target_dir / f"{idx:02d}{ext}"
                tmp = target_dir / f".{dest.name}.tmp"
                tmp.write_bytes(resp.content)
                os.replace(tmp, dest)
                saved.append(dest)
        return saved
