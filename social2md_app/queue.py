from __future__ import annotations

"""多平台链接队列管理。

队列文件默认位于 ``state/up_queue.yaml``，支持所有平台来源
（Douyin 主页、Bilibili 空间/视频、小红书主页/笔记），由 CLI
子命令负责读写，也允许人工直接编辑。

队列条目结构::

    queue:
      - url: https://space.bilibili.com/123/video
        blogger: 某某UP主
        enabled: true
        note: 可选备注

设计原则：
- 顺序 = YAML 列表顺序；``queue move`` 通过重排实现"排序"。
- 条目仅做 URL 格式校验，不访问平台，避免破坏队列。
- 所有写操作都先读、改、原子写回，避免并发破坏。
"""

from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


SUPPORTED_HOSTS = {
    "douyin.com",
    "www.douyin.com",
    "b23.tv",
    "bilibili.com",
    "www.bilibili.com",
    "space.bilibili.com",
    "xiaohongshu.com",
    "www.xiaohongshu.com",
    "xhslink.com",
}


@dataclass
class QueueEntry:
    url: str
    blogger: str = "未分类"
    enabled: bool = True
    note: str = ""

    def validate(self) -> None:
        parsed = urlparse(self.url)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(f"链接必须以 http(s) 开头：{self.url}")
        if not parsed.hostname:
            raise ValueError(f"链接缺少域名：{self.url}")
        if parsed.hostname not in SUPPORTED_HOSTS:
            raise ValueError(
                f"不支持的来源域名 {parsed.hostname}；"
                f"仅支持 Douyin / Bilibili / 小红书链接"
            )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if not data["note"]:
            data.pop("note")
        if data["blogger"] == "未分类":
            data.pop("blogger")
        return data


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"queue": []}
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - 依赖缺失兜底
        raise RuntimeError("队列读写需要 PyYAML，请先安装 requirements.txt") from exc
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        raise RuntimeError(f"队列文件解析失败：{path}\n{exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("queue"), list):
        raise RuntimeError(f"队列文件格式不正确，期望顶层为 {{queue: [...]}}：{path}")
    return raw


def _dump_yaml(path: Path, data: dict[str, Any]) -> None:
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("队列读写需要 PyYAML，请先安装 requirements.txt") from exc
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    temp.replace(path)


def _entries_from_raw(raw: dict[str, Any]) -> list[QueueEntry]:
    entries: list[QueueEntry] = []
    for idx, item in enumerate(raw.get("queue", [])):
        if not isinstance(item, dict) or not item.get("url"):
            raise RuntimeError(f"队列第 {idx + 1} 条缺少 url 字段")
        entries.append(QueueEntry(
            url=str(item["url"]).strip(),
            blogger=str(item.get("blogger") or "未分类").strip(),
            enabled=bool(item.get("enabled", True)),
            note=str(item.get("note") or "").strip(),
        ))
    return entries


def load_entries(path: Path) -> list[QueueEntry]:
    return _entries_from_raw(_load_yaml(path))


def save_entries(path: Path, entries: list[QueueEntry]) -> None:
    _dump_yaml(path, {"queue": [e.to_dict() for e in entries]})


def add_entry(path: Path, url: str, blogger: str, note: str = "") -> QueueEntry:
    """追加到队列末尾，返回新建条目。"""
    entry = QueueEntry(url=url.strip(), blogger=blogger.strip() or "未分类", note=note.strip())
    entry.validate()
    entries = load_entries(path)
    if any(e.url == entry.url for e in entries):
        raise ValueError(f"队列中已存在相同链接：{entry.url}")
    entries.append(entry)
    save_entries(path, entries)
    return entry


def remove_entry(path: Path, index: int) -> QueueEntry:
    """按 1-based 序号删除条目。"""
    entries = load_entries(path)
    _check_index(entries, index)
    removed = entries.pop(index - 1)
    save_entries(path, entries)
    return removed


def move_entry(path: Path, index: int, new_position: int) -> list[QueueEntry]:
    """把 1-based ``index`` 移到 1-based ``new_position``。"""
    entries = load_entries(path)
    _check_index(entries, index)
    _check_index(entries, new_position)
    item = entries.pop(index - 1)
    entries.insert(new_position - 1, item)
    save_entries(path, entries)
    return entries


def toggle_entry(path: Path, index: int) -> QueueEntry:
    """切换 1-based 条目的 enabled 状态。"""
    entries = load_entries(path)
    _check_index(entries, index)
    entries[index - 1].enabled = not entries[index - 1].enabled
    save_entries(path, entries)
    return entries[index - 1]


def _check_index(entries: list[QueueEntry], index: int) -> None:
    if index < 1 or index > len(entries):
        raise IndexError(
            f"序号 {index} 超出范围；当前队列共 {len(entries)} 条（1..{len(entries)}）"
        )


def format_listing(entries: list[QueueEntry]) -> str:
    if not entries:
        return "队列为空。使用 `queue add <url> -b <博主名>` 添加。"
    lines = ["#  状态  博主              链接"]
    for idx, entry in enumerate(entries, start=1):
        status = "✓" if entry.enabled else "✗"
        blogger = entry.blogger[:16].ljust(16)
        lines.append(f"{idx:<3} {status}    {blogger}  {entry.url}")
        if entry.note:
            lines.append(f"    备注：{entry.note}")
    return "\n".join(lines)
