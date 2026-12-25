from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import time
from datetime import date
from pathlib import Path

from .archive import is_archived_completed
from . import image_ocr
from .filelock import lock_exclusive
from .state import TaskState
from .storage import StorageGuard, StorageLimitExceeded
from .xiaohongshu import (
    XiaohongshuAdapter,
    access_error,
    canonical_url,
    extract_note_id_from_url,
    is_profile_url,
    load_cookie,
    render_note_markdown,
)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def run_xiaohongshu(args) -> int:
    from .cli import _project_path, _safe_name

    try:
        source_url = canonical_url(args.url)
    except ValueError as exc:
        print(exc)
        return 2

    project_root = Path(__file__).resolve().parents[1]
    source_key = hashlib.sha256(source_url.encode("utf-8")).hexdigest()[:20]
    label = _safe_name(args.blogger if args.blogger != "未分类" else f"xhs_{source_key}")
    state_dir = _project_path(args.state_dir, project_root / "state")
    export_dir = _project_path(args.export_dir, project_root / "exports" / label)
    state_dir.mkdir(parents=True, exist_ok=True)
    export_dir.mkdir(parents=True, exist_ok=True)

    # 批次日期：首次启动时写入状态库，后续重跑复用同一日期目录。
    # 兼容旧状态库：若 metadata 中没有 batch_date，则按今天写入（不会追溯旧目录）。
    state_db_path = state_dir / f"xiaohongshu_{source_key}.sqlite3"
    if state_db_path.is_file():
        conn = sqlite3.connect(state_db_path)
        row = conn.execute(
            "SELECT value FROM metadata WHERE key = 'batch_date'"
        ).fetchone()
        conn.close()
        batch_date = str(row[0]) if row else None
    else:
        batch_date = None
    if not batch_date:
        batch_date = date.today().isoformat()

    out_dir = _project_path(args.out_dir, project_root / "output" / label / batch_date)
    out_dir.mkdir(parents=True, exist_ok=True)

    guard = StorageGuard(
        [project_root, out_dir, state_dir, export_dir, Path(tempfile.gettempdir())],
        pause_percent=args.pause_percent,
        resume_percent=args.resume_percent,
        min_free_bytes=int(args.min_free_gib * 1024**3),
        poll_seconds=args.poll_seconds,
    )

    if args.dry_run:
        guard.assert_can_start()
        print("DRY RUN：小红书链接与磁盘检查通过；未联网、未读取 Cookie、未下载。")
        print(StorageGuard.format_snapshot(guard.snapshot()))
        return 0

    try:
        cookie = load_cookie(project_root=project_root)
    except RuntimeError as exc:
        print(exc)
        return 2

    with (state_dir / f"xiaohongshu_{source_key}.lock").open("a") as lock:
        try:
            lock_exclusive(lock)
        except BlockingIOError:
            print("该小红书来源已有任务运行，请等待现有任务结束。")
            return 2
        with TaskState(state_dir / f"xiaohongshu_{source_key}.sqlite3") as state:
            try:
                guard.assert_can_start(was_paused=state.get_meta("paused", "0") == "1")
                state.set_meta("paused", "0")
                state.set_meta("batch_date", batch_date)
                return _run_items(args, state, guard, out_dir, export_dir, label, source_url, cookie)
            except StorageLimitExceeded as exc:
                state.set_meta("paused", "1")
                print(f"PAUSED_STORAGE: {exc}")
                return 75
            except KeyboardInterrupt:
                print("已中断；笔记状态及扫描位置已保留。")
                return 130
            except Exception as exc:
                message = access_error(exc)
                state.set_meta("last_error", message)
                print(message)
                return 1


def _run_items(args, state, guard, out_dir: Path, export_dir: Path, label: str, source_url: str, cookie: str) -> int:
    from .cli import _safe_name, export_markdown_checkpoint, is_valid_markdown

    adapter = XiaohongshuAdapter(cookie=cookie)
    project_root = Path(__file__).resolve().parents[1]
    processed = 0
    seen: set[str] = set()
    state.set_meta("scan_complete", "0")

    try:
        if is_profile_url(source_url):
            author_info, entries = adapter.fetch_profile(source_url)
            author_name = author_info.get("nickname") or label
            print(f"小红书作者：{author_name}，本页发现笔记：{len(entries)}")
        else:
            note_id = extract_note_id_from_url(source_url) or ""
            entries = [{
                "note_id": note_id,
                "note_url": source_url,
                "title": note_id,
                "type": "normal",
            }]

        for index, entry in enumerate(entries, 1):
            guard.assert_can_start()
            content_id = str(entry.get("note_id") or "").strip()
            if not content_id or content_id in seen:
                continue
            seen.add(content_id)

            if args.max_items and processed >= args.max_items:
                return 0

            # 当前聚焦图文笔记；视频笔记记录提示并跳过（后续可接入视频下载与 ASR）。
            if entry.get("type") == "video":
                print(f"⏭ 跳过视频笔记（当前仅处理图文笔记）：{entry.get('title') or content_id}")
                continue

            state.set_cursor(index)
            state.set_meta("last_content_id", content_id)
            if not args.force and is_archived_completed(
                project_root, "xiaohongshu", content_id
            ):
                processed += 1
                continue
            record = state.get_work(content_id, platform="xiaohongshu")
            if record and not args.force:
                if (
                    record["status"] == "COMPLETED"
                    and record.get("md_path")
                    and is_valid_markdown(Path(record["md_path"]))
                ):
                    processed += 1
                    continue

            state.mark_work(
                content_id,
                "PENDING_DOWNLOAD",
                title=str(entry.get("title") or content_id),
                platform="xiaohongshu",
            )
            note = adapter.fetch_note(entry["note_url"], note_id=content_id, referer=source_url)

            title_stem = _safe_name(note.get("title") or content_id).encode("utf-8")[:160]
            title_stem = title_stem.decode("utf-8", errors="ignore").rstrip("._-") or content_id
            md_path = out_dir / f"{title_stem}_{content_id}.md"

            img_dir = out_dir / "images" / content_id
            saved_images = adapter.download_images(note.get("image_urls") or [], img_dir, guard)
            rel_images = [p.relative_to(out_dir).as_posix() for p in saved_images]

            image_texts: list[str] = []
            if saved_images and image_ocr.is_available():
                image_texts = image_ocr.ocr_images(saved_images)

            md_text = render_note_markdown(note, local_images=rel_images, image_texts=image_texts)
            _atomic_write_text(md_path, md_text)
            if not is_valid_markdown(md_path):
                state.mark_work(
                    content_id,
                    "FAILED",
                    title=note.get("title") or content_id,
                    md_path=str(md_path),
                    error="生成的 Markdown 未通过有效性检查",
                    platform="xiaohongshu",
                )
                return 1

            ocr_chars = sum(len(t) for t in image_texts)
            state.set_meta(f"source:{content_id}", json.dumps({
                "content_id": content_id,
                "source_url": note.get("source_url", ""),
                "title": note.get("title", ""),
                "author": note.get("author", ""),
                "image_count": len(saved_images),
                "ocr_chars": ocr_chars,
                "comment_count": len(note.get("comments") or []),
            }, ensure_ascii=False))
            state.mark_work(
                content_id,
                "COMPLETED",
                title=note.get("title") or content_id,
                md_path=str(md_path),
                platform="xiaohongshu",
            )
            print(
                f"✅ {md_path.name}  "
                f"(正文 {len(note.get('desc') or '')} 字 / 图片文字 {ocr_chars} 字 / "
                f"配图 {len(saved_images)} 张 / 评论 {len(note.get('comments') or [])} 条)"
            )
            processed += 1
            if index < len(entries):
                time.sleep(0.8)

        state.set_meta("scan_complete", "1")
        state.set_meta("last_error", "")
        return 0
    finally:
        print(f"本次处理小红书图文数：{processed}；状态统计：{state.status_counts('xiaohongshu')}")
        size = sum(path.stat().st_size for path in out_dir.rglob("*.md"))
        guard.assert_can_start(extra_bytes=size)
        checkpoint = export_markdown_checkpoint(out_dir, export_dir, label)
        if checkpoint:
            print(f"Markdown 检查点：{checkpoint}")
