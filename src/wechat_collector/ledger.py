from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import check_local_path, valid_http_url
from .contract import diagnostic
from .lock import atomic_write_text
from .state import (
    article_path, canonicalize_url, make_item_hash, make_item_id, portable_path_key,
    sorted_items, valid_stamp,
)

LEDGER_NAME = "公众号收藏记录.md"
HEADERS = ("序号", "标题", "链接", "公众号", "发布时间", "文档路径")
_SPLIT_CELLS = re.compile(r"\\([\\|])|(?P<separator>\|)")
_IMAGE = re.compile(r"!\[[^\]\n]*\]\(\s*(?:<([^>\n]+)>|([^\s)]+))")
_IMAGE_META = re.compile(r"^\s*(?:-\s*)?(image_count|proxy_image_count)\s*[:：]\s*(.*?)\s*$")


def _cell(value) -> str:
    return re.sub(r"[\r\n]+", " ", str(value)).replace("\\", "\\\\").replace("|", r"\|")


def render_ledger(items) -> str:
    rows = ["# 公众号收藏记录", "", "| " + " | ".join(HEADERS) + " |", "| --- | --- | --- | --- | --- | --- |"]
    values = items.values() if isinstance(items, dict) else items
    for number, item in enumerate(sorted_items(values), 1):
        fields = (number, item["title"], item["url"], item["account"], item["published_at"], item["path"])
        rows.append("| " + " | ".join(map(_cell, fields)) + " |")
    return "\n".join(rows) + "\n"


def write_ledger(path: Path, items) -> None:
    atomic_write_text(path, render_ledger(items))


def _cells(line: str) -> list[str]:
    if not line.startswith("|") or not line.endswith("|"):
        raise ValueError("表格行缺少首尾分隔符")
    parts = [""]
    cursor = 0
    for match in _SPLIT_CELLS.finditer(line[1:-1]):
        parts[-1] += line[1:-1][cursor:match.start()]
        if match["separator"]:
            parts.append("")
        else:
            parts[-1] += match[1]
        cursor = match.end()
    parts[-1] += line[1:-1][cursor:]
    if len(parts) != 6:
        raise ValueError("表格行必须有 6 列")
    return [part.strip() for part in parts]


def _legacy_path(raw: str, data_dir: Path) -> tuple[str, Path]:
    raw = raw.replace("\\", "/")
    alternatives = [raw]
    prefix = data_dir.name + "/"
    if raw.startswith(prefix):
        alternatives.append(raw[len(prefix):])
    if raw.startswith("交付物/") and prefix != "交付物/":
        alternatives.append(raw[len("交付物/"):])
    matches = []
    for relative in alternatives:
        target = article_path(data_dir, relative)
        check_local_path(target)
        if target.is_file():
            matches.append((target.relative_to(data_dir).as_posix(), target))
    if len(matches) != 1:
        raise ValueError("正文文件缺失或路径有歧义")
    return matches[0]


def _body_details(path: Path, canonical_url: str) -> tuple[int, int, int]:
    document = path.read_text(encoding="utf-8-sig")
    header, separator, body = document.partition("\n---\n")
    if not separator:
        header, body = "", document
    metadata = {}
    for line in header.splitlines():
        match = _IMAGE_META.fullmatch(line)
        if match:
            key, value = match.groups()
            if not re.fullmatch(r"\d{1,10}", value) or key in metadata:
                raise ValueError(f"正文 {key} 元数据无效")
            metadata[key] = int(value)
        for label in ("- 原文链接：", "- 原文链接:"):
            if line.startswith(label) and canonicalize_url(line[len(label):].strip()) != canonical_url:
                raise ValueError("正文原文链接与台账不一致")
    images = [match[1] or match[2] for match in _IMAGE.finditer(body)]
    count = len(images)
    proxy_count = sum("img-proxy" in url.casefold() for url in images)
    for key, actual in (("image_count", count), ("proxy_image_count", proxy_count)):
        if key in metadata and metadata[key] != actual:
            raise ValueError(f"正文 {key} 与图片引用数不一致")
    return len(body.strip()), count, proxy_count


@dataclass
class LegacyLedger:
    items: dict[str, dict] = field(default_factory=dict)
    warnings: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)


def parse_legacy_ledger(ledger_path: Path, data_dir: Path) -> LegacyLedger:
    result = LegacyLedger()
    data_dir = data_dir.resolve()
    try:
        check_local_path(ledger_path)
        if ledger_path.is_symlink():
            raise ValueError("旧台账不得是符号链接")
        lines = ledger_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, ValueError) as exc:
        result.errors.append(diagnostic("LEGACY_READ_ERROR", str(exc)))
        return result
    table_start = None
    for index, line in enumerate(lines):
        if line.lstrip().startswith("|"):
            table_start = index
            break
    try:
        if table_start is None or tuple(_cells(lines[table_start].strip())) != HEADERS:
            raise ValueError("旧台账缺少规范的六列表头")
        if table_start + 1 >= len(lines) or not all(
            re.fullmatch(r":?-{3,}:?", cell) for cell in _cells(lines[table_start + 1].strip())
        ):
            raise ValueError("旧台账表头分隔行无效")
    except ValueError as exc:
        result.errors.append(diagnostic("LEGACY_TABLE_INVALID", str(exc)))
        return result

    paths = set()
    for index, line in enumerate(lines[table_start + 2:], table_start + 3):
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ">")):
            continue
        try:
            number, title, url, account, stamp, raw_path = _cells(stripped)
            if not number.isdecimal() or not title or not valid_http_url(url) or not valid_stamp(stamp):
                raise ValueError("序号、标题、链接或发布时间无效")
            canonical = canonicalize_url(url)
            item_id = make_item_id(canonical)
            relative, path = _legacy_path(raw_path, data_dir)
            char_count, images, proxies = _body_details(path, canonical)
            if item_id in result.items:
                existing = result.items[item_id]
                if existing["canonical_url"] != canonical or existing["path"] != relative:
                    raise ValueError("文章标识或正文路径冲突")
                result.warnings.append(diagnostic("LEGACY_DUPLICATE", f"第 {index} 行重复"))
                continue
            path_key = portable_path_key(relative)
            if path_key in paths:
                raise ValueError("多个条目指向同一正文")
            paths.add(path_key)
            result.items[item_id] = {
                "item_id": item_id, "item_hash": make_item_hash(canonical), "title": title,
                "url": url, "canonical_url": canonical, "account": account, "published_at": stamp,
                "published_valid": True, "path": relative, "char_count": char_count,
                "image_count": images, "proxy_image_count": proxies, "body_quality": "full",
                "legacy": True,
            }
        except (OSError, ValueError) as exc:
            result.errors.append(diagnostic("LEGACY_ROW_INVALID", f"第 {index} 行：{exc}"))
    return result
