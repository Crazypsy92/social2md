from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


INDEX_RELATIVE_PATH = Path("state") / "archive_index.json"
INDEX_VERSION = 1

_BILIBILI_ID = re.compile(r"_(BV[0-9A-Za-z]{10})\.md$")
_DOUYIN_PREFIX = re.compile(r"^(\d{19})_")
_XIAOHONGSHU_SUFFIX = re.compile(r"_([0-9a-f]{24})\.md$")
_INDEX_CACHE: dict[str, object] = {}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_safe_index_path(value: object) -> bool:
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        return False
    parts = PurePosixPath(value).parts
    if ".." in parts or "." in parts:
        return False
    if parts[:1] == ("output",):
        return len(parts) >= 3
    return parts[:2] == ("docs", "archives") and len(parts) >= 4


def _is_valid_markdown(path: Path) -> bool:
    # Import lazily: cli imports the archive helpers while handling tasks.
    from .cli import is_valid_markdown

    return is_valid_markdown(path)


def _candidate_markdown(project_root: Path, folder: str) -> list[Path]:
    base = project_root / folder
    if not base.is_dir():
        return []
    candidates: list[Path] = []
    for path in base.rglob("*.md"):
        relative = path.relative_to(project_root).as_posix()
        if not _is_safe_index_path(relative):
            continue
        parts = PurePosixPath(relative).parts
        # _work, quality reports and backup copies are not publishable works.
        if any(part.startswith("_") for part in parts[1:]):
            continue
        if any("副本" in part for part in parts[:-1]):
            continue
        candidates.append(path)
    return sorted(candidates, key=lambda path: path.relative_to(project_root).as_posix())


def _candidate_rank(relative: str) -> tuple[int, int, str]:
    parts = PurePosixPath(relative).parts
    return (0 if parts[0] == "output" else 1, len(parts), relative)


def _pick_candidate(paths: list[Path]) -> Path | None:
    if not paths:
        return None
    return min(paths, key=lambda path: _candidate_rank(path.as_posix()))


def _infer_identity(filename: str) -> tuple[str, str] | None:
    match = _BILIBILI_ID.search(filename)
    if match:
        return "bilibili", match.group(1)
    match = _DOUYIN_PREFIX.match(filename)
    if match:
        return "douyin", match.group(1)
    match = _XIAOHONGSHU_SUFFIX.search(filename)
    if match:
        return "xiaohongshu", match.group(1)
    return None


def scan_archive(
    project_root: str | Path,
    *,
    state_dir: str | Path | None = None,
    timestamp: str | None = None,
    write: bool = True,
) -> dict:
    """Build a portable index of verified Markdown works without downloading media.

    Existing COMPLETED SQLite records and Markdown are matched by title, ID and
    basename so old absolute build-machine paths are converted to repository-
    relative paths. Publishable Markdown whose work ID is encoded in its file
    name is registered even when no SQLite record is available.
    """
    root = Path(project_root).resolve()
    candidates = _candidate_markdown(root, "output")
    candidates += _candidate_markdown(root, "docs/archives")
    by_basename: dict[str, list[Path]] = {}
    for path in candidates:
        by_basename.setdefault(path.name, []).append(path)

    entries: dict[tuple[str, str], dict] = {}
    known_statuses: dict[tuple[str, str], set[str]] = {}

    def add_entry(platform: str, content_id: str, title: str, path: Path) -> None:
        relative = path.relative_to(root).as_posix()
        if not _is_safe_index_path(relative) or not _is_valid_markdown(path):
            return
        key = (str(platform), str(content_id))
        existing = entries.get(key)
        if existing and _candidate_rank(existing["md_path"]) <= _candidate_rank(relative):
            return
        parts = PurePosixPath(relative).parts
        blogger = parts[1] if parts[0] == "output" and len(parts) >= 3 else ""
        entries[key] = {
            "platform": key[0],
            "content_id": key[1],
            "blogger": blogger,
            "title": str(title or path.stem),
            "md_path": relative,
            "size": path.stat().st_size,
            "sha256": _sha256(path),
        }

    def locate_record(stored_path: str, platform: str, content_id: str) -> Path | None:
        stored_path = stored_path or ""
        normalized = stored_path.replace("\\", "/")
        if normalized and not os.path.isabs(stored_path) and not re.match(r"^[A-Za-z]:/", normalized):
            candidate = (root / normalized).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                candidate = None  # type: ignore[assignment]
            if candidate is not None and candidate.is_file() and _is_safe_index_path(
                candidate.relative_to(root).as_posix()
            ):
                return candidate
        basename = normalized.rsplit("/", 1)[-1] if normalized else ""
        matched_by_name = by_basename.get(basename, [])
        if matched_by_name:
            return _pick_candidate(matched_by_name)
        matched_by_id = [
            path for path in candidates
            if (platform == "bilibili" and path.stem.endswith(f"_{content_id}"))
            or (platform == "douyin" and path.name.startswith(f"{content_id}_"))
            or (platform == "xiaohongshu" and path.stem.endswith(f"_{content_id}"))
        ]
        return _pick_candidate(matched_by_id)

    databases = Path(state_dir or (root / "state"))
    if databases.is_dir():
        for database in sorted(databases.glob("*.sqlite3")):
            try:
                connection = sqlite3.connect(
                    f"{database.resolve().as_uri()}?mode=ro", uri=True
                )
                connection.row_factory = sqlite3.Row
                table = connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='works'"
                ).fetchone()
                if not table:
                    connection.close()
                    continue
                rows = connection.execute(
                    "SELECT platform, content_id, status, title, md_path FROM works"
                ).fetchall()
                connection.close()
            except sqlite3.Error:
                continue
            for row in rows:
                platform = str(row["platform"] or "")
                content_id = str(row["content_id"] or "")
                if not platform or not content_id:
                    continue
                key = (platform, content_id)
                known_statuses.setdefault(key, set()).add(str(row["status"]))
                if row["status"] != "COMPLETED":
                    continue
                located = locate_record(str(row["md_path"] or ""), platform, content_id)
                if located is not None:
                    add_entry(platform, content_id, str(row["title"] or ""), located)

    # Also register publishable outputs whose state database is not present.
    for path in candidates:
        identity = _infer_identity(path.name)
        if not identity or identity in entries or identity in known_statuses:
            continue
        platform, content_id = identity
        title = path.stem
        if platform == "bilibili":
            title = title[: -len(f"_{content_id}")] or content_id
        elif platform == "douyin":
            title = title[len(content_id) + 1 :] or content_id
        elif platform == "xiaohongshu":
            title = title[: -len(f"_{content_id}")] or content_id
        add_entry(platform, content_id, title, path)

    payload = {
        "version": INDEX_VERSION,
        "generated_at": timestamp or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "count": len(entries),
        "works": sorted(entries.values(), key=lambda item: (item["platform"], item["content_id"])),
    }
    if write:
        destination = root / INDEX_RELATIVE_PATH
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(destination.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(temporary, destination)
        _INDEX_CACHE.clear()
    return payload


def load_archive_index(project_root: str | Path) -> dict[tuple[str, str], dict]:
    path = Path(project_root) / INDEX_RELATIVE_PATH
    try:
        stat = path.stat()
    except OSError:
        return {}
    cache_key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    if _INDEX_CACHE.get("key") == cache_key:
        return _INDEX_CACHE["works"]  # type: ignore[return-value]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != INDEX_VERSION:
            return {}
        works = {
            (str(item["platform"]), str(item["content_id"])): item
            for item in payload.get("works", [])
            if isinstance(item, dict) and item.get("platform") and item.get("content_id")
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}
    _INDEX_CACHE["key"] = cache_key
    _INDEX_CACHE["works"] = works
    return works


def is_archived_completed(project_root: str | Path, platform: str, content_id: str) -> bool:
    """Return whether the published index already contains this completed work.

    A present local Markdown copy must still match the indexed size and SHA-256;
    an altered or truncated copy is not accepted. A missing copy is still
    considered completed because the verified Markdown lives in the repository,
    which lets users delete local output after pushing and avoid re-downloading.
    """
    entry = load_archive_index(project_root).get((str(platform), str(content_id)))
    if not entry:
        return False
    relative = entry.get("md_path")
    if not _is_safe_index_path(relative):
        return False
    target = Path(project_root) / str(relative)
    try:
        if not target.exists():
            return True
        if target.stat().st_size != int(entry["size"]):
            return False
        return _sha256(target) == str(entry["sha256"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
