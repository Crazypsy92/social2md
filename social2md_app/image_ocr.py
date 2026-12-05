from __future__ import annotations

from pathlib import Path
from typing import Any

_OCR_ENGINE: Any = None
_SENTENCE_END = ("。", "！", "？", "!", "?", "…", "；", ";")


def is_available() -> bool:
    """检查是否已安装图片 OCR 引擎（rapidocr-onnxruntime）。"""
    try:
        import rapidocr_onnxruntime  # noqa: F401
        return True
    except ImportError:
        return False


def get_image_ocr():
    """惰性加载 RapidOCR 单例（专用于图文笔记图片 OCR）。"""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except ImportError as exc:
            raise RuntimeError(
                "图片 OCR 需要安装可选依赖：pip install rapidocr-onnxruntime"
            ) from exc
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def merge_ocr_boxes(results: list[Any] | None) -> str:
    """将单张图片的 OCR 识别框按从上到下阅读顺序整理为自然段落。"""
    if not results:
        return ""

    items: list[tuple[float, float, float, str]] = []
    for entry in results:
        if not entry or len(entry) < 2:
            continue
        box, text = entry[0], str(entry[1] or "").strip()
        if not text:
            continue
        ys = [pt[1] for pt in box]
        xs = [pt[0] for pt in box]
        top, bottom = float(min(ys)), float(max(ys))
        left = float(min(xs))
        items.append((top, bottom, left, text))

    if not items:
        return ""

    # 按行顶坐标排序，同一水平带内按左坐标排序。
    items.sort(key=lambda it: (round(it[0] / 12.0), it[2]))

    paragraphs: list[str] = []
    current = ""
    prev_bottom = items[0][1]
    prev_height = max(items[0][1] - items[0][0], 10.0)

    for idx, (top, bottom, _left, text) in enumerate(items):
        height = max(bottom - top, 10.0)
        if idx == 0:
            current = text
            prev_bottom = bottom
            prev_height = height
            continue

        gap = top - prev_bottom
        line_break = gap > prev_height * 0.75 or current.endswith(_SENTENCE_END)
        if line_break:
            paragraphs.append(current)
            current = text
        else:
            # 英文/数字拼接处补空格，中文直接相连。
            if current[-1].isascii() and current[-1].isalnum() and text[0].isascii() and text[0].isalnum():
                current = f"{current} {text}"
            else:
                current = f"{current}{text}"
        prev_bottom = bottom
        prev_height = height

    if current:
        paragraphs.append(current)
    return "\n\n".join(paragraphs)


def ocr_image(image_path: Path) -> str:
    """对单张图片执行 OCR 并返回整理后的纯文本。"""
    engine = get_image_ocr()
    results, _ = engine(str(image_path))
    return merge_ocr_boxes(results)


def ocr_images(image_paths: list[Path]) -> list[str]:
    """按顺序对多张图文配图执行 OCR。"""
    if not image_paths:
        return []
    return [ocr_image(path) for path in image_paths]
