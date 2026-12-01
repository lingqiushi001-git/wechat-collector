from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import check_local_path, valid_http_url
from .lock import atomic_write_text, lock_name

_TRACKING = frozenset(
    "chksm scene mpshare from source spm fbclid gclid isappinstalled clicktime "
    "enterid ascene sessionid subscene pass_ticket share_token sharer_shareid "
    "sharer_sharetime wxtoken key uin exportkey".split()
)
_WECHAT_KEYS = ("__biz", "mid", "idx", "sn")
_ID = re.compile(r"[0-9a-f]{12}")
STAMP_FORMAT = "%Y-%m-%d %H:%M"


class StateError(ValueError):
    pass


def canonicalize_url(url: str) -> str:
    url = url.strip()
    if not valid_http_url(url):
        raise ValueError("条目没有有效的 HTTP(S) 链接")
    parts = urlsplit(url)
    if parts.username is not None or parts.password is not None:
        raise ValueError("文章链接不得包含用户信息")
    host = parts.hostname
    authority = f"[{host}]" if ":" in host else host
    if parts.port is not None and (parts.scheme, parts.port) not in (("http", 80), ("https", 443)):
        authority += f":{parts.port}"
    path = parts.path or "/"
    query = parse_qsl(parts.query, keep_blank_values=True)
    if host == "mp.weixin.qq.com" and path.rstrip("/") == "/s":
        path = "/s"
        values = dict(query)
        query = [(key, values[key]) for key in _WECHAT_KEYS if key in values]
    else:
        query = sorted(
            (key, value) for key, value in query
            if key.casefold() not in _TRACKING and not key.casefold().startswith("utm_")
        )
    return urlunsplit((parts.scheme, authority, path, urlencode(query), ""))


def make_item_hash(canonical_url: str) -> str:
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def make_item_id(canonical_url: str) -> str:
    return make_item_hash(canonical_url)[:12]


def portable_path_key(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def allocate_filename(
    title: str, item_id: str, existing_paths, prefer_legacy_name: str | None = None,
) -> str:
    if prefer_legacy_name is not None:
        return prefer_legacy_name
    occupied = {portable_path_key(str(path)) for path in existing_paths}
    title = unicodedata.normalize("NFC", title)
    title = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', " ", title)
    title = re.sub(r"\s+", " ", title).strip(" .")
    # Leave room for the prefix, ID, extension and collision suffix on UTF-8 filesystems.
    title = title.encode("utf-8")[:150].decode("utf-8", errors="ignore").rstrip(" .") or "未命名"
    for length in (8, 12):
        candidate = f"【文章】{title}-{item_id[:length]}.md"
        if portable_path_key(candidate) not in occupied:
            return candidate
    index = 2
    while True:
        candidate = f"【文章】{title}-{item_id}-{index}.md"
        if portable_path_key(candidate) not in occupied:
            return candidate
        index += 1


def article_path(data_dir: Path, relative: str) -> Path:
    if not isinstance(relative, str) or "\\" in relative or "\x00" in relative:
        raise StateError("正文路径无效")
    path = PurePosixPath(relative)
    if (not path.parts or path.is_absolute() or ".." in path.parts
            or any(":" in part for part in path.parts) or path.suffix.lower() != ".md"):
        raise StateError("正文必须使用数据目录内的相对 Markdown 路径")
    target = data_dir.joinpath(*path.parts)
    if target.resolve() != target:
        raise StateError("正文路径不得通过符号链接重定向")
    return target


def valid_stamp(value) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", value):
        return False
    try:
        datetime.strptime(value, STAMP_FORMAT)
    except ValueError:
        return False
    return True


def sorted_items(items) -> list:
    ordered = sorted(items, key=lambda item: item["item_id"])
    return sorted(
        ordered,
        key=lambda item: item.get("published_at", "") if item.get("published_valid", True) else "",
        reverse=True,
    )


def empty_state() -> dict:
    return {"schema_version": 1, "feeds": {}, "items": {}}


def check_item(item_id: str, item: dict) -> None:
    if not isinstance(item, dict) or not _ID.fullmatch(item_id) or item.get("item_id") != item_id:
        raise StateError("state.json 包含无效文章标识")
    for key in ("title", "url", "canonical_url", "account", "published_at", "path", "body_quality"):
        if not isinstance(item.get(key), str):
            raise StateError(f"state.json 文章字段无效：{key}")
    if not valid_http_url(item["url"]) or not valid_http_url(item["canonical_url"]):
        raise StateError("state.json 包含无效链接")
    if make_item_id(item["canonical_url"]) != item_id or item.get("item_hash") != make_item_hash(item["canonical_url"]):
        raise StateError("state.json 的文章标识与链接不一致")
    for key in ("char_count", "image_count", "proxy_image_count"):
        if type(item.get(key)) is not int or item[key] < 0:
            raise StateError(f"state.json 文章计数无效：{key}")
    if item["proxy_image_count"] > item["image_count"] or item["body_quality"] not in ("full", "summary_only", "empty"):
        raise StateError("state.json 的文章质量或图片计数无效")
    if type(item.get("published_valid")) is not bool or (
        item["published_valid"] and not valid_stamp(item["published_at"])
    ):
        raise StateError("state.json 包含无效的发布时间")


def data_identity(data_dir: Path) -> str:
    return lock_name(data_dir).removesuffix(".lock")


def read_state(path: Path, data_dir: Path) -> dict:
    try:
        check_local_path(path)
        if path.is_symlink():
            raise StateError("state.json 不得是符号链接")
        if not path.exists():
            return empty_state()
        state = json.loads(path.read_text(encoding="utf-8-sig"))
        if (not isinstance(state, dict) or type(state.get("schema_version")) is not int
                or state["schema_version"] != 1 or not isinstance(state.get("feeds"), dict)
                or not isinstance(state.get("items"), dict)
                or type(state.get("ledger_managed", False)) is not bool):
            raise StateError("state.json 结构或版本无效")
        if state.get("data_dir_id", data_identity(data_dir)) != data_identity(data_dir):
            raise StateError("profile 状态绑定了其他交付目录")
        paths = set()
        for item_id, item in state["items"].items():
            check_item(item_id, item)
            target = article_path(data_dir, item["path"])
            key = portable_path_key(target.relative_to(data_dir).as_posix())
            if key in paths:
                raise StateError("state.json 中多个条目使用相同正文路径")
            paths.add(key)
        for window in state["feeds"].values():
            if not isinstance(window, dict) or not isinstance(window.get("last_seen_ids", []), list):
                raise StateError("state.json 的订阅源水位无效")
            if any(not isinstance(value, str) or not _ID.fullmatch(value) for value in window.get("last_seen_ids", [])):
                raise StateError("state.json 的订阅源文章标识无效")
            for name in ("last_window_oldest", "last_window_newest"):
                if window.get(name) is not None and not valid_stamp(window[name]):
                    raise StateError("state.json 的订阅源时间无效")
        return state
    except (OSError, ValueError) as exc:
        raise StateError("无法读取状态：" + str(exc)) from exc


def write_json(path: Path, value: dict) -> None:
    atomic_write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
