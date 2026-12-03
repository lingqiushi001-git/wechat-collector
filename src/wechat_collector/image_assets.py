from __future__ import annotations

import posixpath
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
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
_CONNECTION_FAILURES = {"CONNECTION_ERROR", "REQUEST_TIMEOUT", "SOURCE_BUDGET_EXCEEDED"}


def _origin(url: str) -> str:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname.lower().rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port is None:
        port = 80 if scheme == "http" else 443
    return f"{scheme}://{host}:{port}"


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


def _download_image(url, network, deadline, opener):
    try:
        if urlsplit(url).username is not None:
            raise SourceError("source_error", "INVALID_IMAGE_URL", "图片地址不得包含用户凭据")
        image = fetch_http(
            url, network, accept="image/*", read_response=lambda response: _read_image(response, url),
            opener=opener, deadline=deadline,
        )
        return time.monotonic(), image, None
    except SourceError as exc:
        return time.monotonic(), None, exc.code
    except (OSError, ValueError):
        return time.monotonic(), None, "IMAGE_WRITE_FAILED"


def _store_image(config, item, index, image):
    extension, payload = image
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


class ImageDownloader:
    """Share origin failure counts and the download budget across one sync."""

    def __init__(self, config, *, opener=None, budget_sec=None, run_budget_sec=None):
        self.config = config
        # fetch_http builds an independent default opener per image.
        # Injected openers must support concurrent calls.
        self.opener = opener
        self.budget_sec = config.assets.image_budget_sec if budget_sec is None else budget_sec
        run_budget_sec = config.assets.image_run_budget_sec if run_budget_sec is None else run_budget_sec
        self.run_deadline = time.monotonic() + run_budget_sec
        self.max_workers = config.assets.image_workers
        self.failure_limit = config.assets.image_host_failure_limit
        self.origin_failures = Counter()

    def _downloads(self, urls):
        started = time.monotonic()
        deadline = min(started + self.budget_sec, self.run_deadline)
        if started >= deadline:
            for _ in urls:
                yield None, "IMAGE_BUDGET_EXCEEDED"
            return
        pending = {}
        ready = {}
        pool = ThreadPoolExecutor(max_workers=self.max_workers)
        try:
            for index in range(len(urls)):
                while index not in ready:
                    completed = [
                        (future.result(), i, origin) for i, (origin, future) in pending.items() if future.done()
                    ]
                    completed.sort(key=lambda entry: entry[0][0])
                    for (finished_at, image, reason), i, origin in completed:
                        del pending[i]
                        if finished_at >= deadline:
                            ready[i] = (None, "IMAGE_BUDGET_EXCEEDED")
                        else:
                            ready[i] = (image, reason)
                            if self.origin_failures[origin] < self.failure_limit:
                                if reason in _CONNECTION_FAILURES:
                                    self.origin_failures[origin] += 1
                                else:
                                    self.origin_failures.pop(origin, None)
                    if index in ready:
                        break
                    if time.monotonic() >= deadline:
                        for i in range(index, len(urls)):
                            yield ready.pop(i, (None, "IMAGE_BUDGET_EXCEEDED"))
                        return

                    active = Counter(origin for origin, _ in pending.values())
                    # Bound the number of payloads waiting to be written in original index order.
                    for i in range(index, min(index + self.max_workers, len(urls))):
                        if i in pending or i in ready:
                            continue
                        origin = _origin(urls[i])
                        if self.origin_failures[origin] >= self.failure_limit:
                            ready[i] = (None, "IMAGE_HOST_CIRCUIT_OPEN")
                        elif len(pending) < self.max_workers and active[origin] < self.max_workers:
                            future = pool.submit(_download_image, urls[i], self.config.network, deadline, self.opener)
                            pending[i] = (origin, future)
                            active[origin] += 1
                    if index not in ready:
                        wait([future for _, future in pending.values()],
                             timeout=max(0, deadline - time.monotonic()), return_when=FIRST_COMPLETED)
                yield ready.pop(index)
        finally:
            # Running requests are bounded by the same deadline and cannot write files or update the circuit.
            pool.shutdown(wait=False, cancel_futures=True)

    def localize(self, item, urls):
        links = list(urls)
        failures = Counter()
        for index, (image, reason) in enumerate(self._downloads(urls), start=1):
            if image is not None:
                try:
                    links[index - 1] = _store_image(self.config, item, index, image)
                except (OSError, ValueError):
                    reason = "IMAGE_WRITE_FAILED"
            if reason:
                failures[reason] += 1
        return links, dict(failures)
