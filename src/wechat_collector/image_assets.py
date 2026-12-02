from __future__ import annotations

import posixpath
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from .config import check_local_path
from .lock import atomic_write_bytes, discard_interrupted_writes
from .rss_source import SourceError, fetch_http

MAX_IMAGE_BYTES = 10 * 1024 * 1024
_IMAGE_EXTENSIONS = {
    "jpeg": ".jpg", "png": ".png", "gif": ".gif", "webp": ".webp", "avif": ".avif",
    "bmp": ".bmp", "x-icon": ".ico", "vnd.microsoft.icon": ".ico", "tiff": ".tiff",
    "svg+xml": ".svg", "apng": ".apng", "heic": ".heic", "heif": ".heif", "jxl": ".jxl",
}
_COMMON_SUFFIXES = {*_IMAGE_EXTENSIONS.values(), ".jpeg", ".tif"}


def _read_image(response, original_url):
    mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
    main_type, _, subtype = mime.partition("/")
    extension = _IMAGE_EXTENSIONS.get(subtype) if main_type == "image" else None
    if not extension:
        for url in (response.geturl(), original_url):
            suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
            if suffix in _COMMON_SUFFIXES:
                extension = suffix
                break
    if not extension:
        if main_type != "image" or not subtype:
            raise SourceError("source_error", "IMAGE_TYPE_UNSUPPORTED", "响应未标识为受支持的图片")
        extension = ".img"

    length = response.headers.get("Content-Length", "")
    if length.isascii() and length.isdecimal() and int(length) > MAX_IMAGE_BYTES:
        raise SourceError("source_error", "IMAGE_TOO_LARGE", "图片超过 10 MB")
    payload = response.read(MAX_IMAGE_BYTES + 1)
    if len(payload) > MAX_IMAGE_BYTES:
        raise SourceError("source_error", "IMAGE_TOO_LARGE", "图片超过 10 MB")
    if not payload or (length.isascii() and length.isdecimal() and len(payload) != int(length)):
        raise SourceError("source_error", "IMAGE_INCOMPLETE", "图片响应为空或内容不完整")
    return extension, payload


def localize_image(config, item, index, url, *, opener=None):
    if urlsplit(url).username is not None:
        raise SourceError("source_error", "INVALID_IMAGE_URL", "图片地址不得包含用户凭据")
    extension, payload = fetch_http(
        url, config.network, accept="image/*", read_response=lambda response: _read_image(response, url),
        opener=opener,
    )
    directory = PurePosixPath("assets", "images", item["item_id"])
    while True:
        relative = directory / f"{index}{extension}"
        target = config.data_dir.joinpath(*relative.parts)
        check_local_path(target)
        if target.resolve() != target or target.is_symlink():
            raise ValueError("图片路径不得通过符号链接重定向")
        if not target.exists():
            discard_interrupted_writes(target.parent, target)
            atomic_write_bytes(target, payload)
            break
        if not target.is_file():
            raise ValueError("图片路径不是普通文件")
        # Keep paths used by the previous article valid even if updating it is interrupted.
        with target.open("rb") as handle:
            if handle.read(len(payload) + 1) == payload:
                break
        index += 1
    return posixpath.relpath(relative.as_posix(), start=PurePosixPath(item["path"]).parent.as_posix())
