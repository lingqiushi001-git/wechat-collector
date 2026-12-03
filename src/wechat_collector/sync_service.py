from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .config import Config, ConfigError, check_local_path, redact_data, valid_http_url, validate_data_dir
from .contract import build_envelope, diagnostic, make_run_id
from .converter import ConversionResult, convert_html
from .image_assets import ImageDownloader
from .ledger import LEDGER_NAME, parse_legacy_ledger, render_ledger, write_ledger
from .lock import LockBusyError, atomic_write_text, data_lock, discard_interrupted_writes
from .rss_source import SourceError, fetch_feed
from .state import (
    StateError, allocate_filename, article_path, canonicalize_url, check_item, data_identity,
    make_item_hash, make_item_id, portable_path_key, read_state, sorted_items, write_json,
)

ARTICLES = "文章类"
_QUALITY = {"empty": 0, "summary_only": 1, "full": 2}
# Match inline Markdown images in collector and legacy archives, skipping code examples.
_ARCHIVED_IMAGE = re.compile(
    r"^[ \t]{0,3}(?P<fence>\x60{3,}|~{3,})[^\n]*\n[\s\S]*?"
    r"(?:^[ \t]{0,3}(?P=fence)[\x60~]*[ \t]*(?=\n|$)|\Z)"
    r"|(?P<ticks>\x60+)(?!\x60)[\s\S]*?(?<!\x60)(?P=ticks)(?!\x60)"
    r"|(?<!\\)!\[(?:\\[^\n]|[^\]\\\n])*\]\([ \t]*"
    r"(?:<(?P<angle>[^<>\n]+)>|(?P<bare>(?:[^\s<>()\\]|\([^()\s]*\))+))"
    r"""(?:[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*\)""",
    re.MULTILINE,
)
_PROXY_IMAGE_META = re.compile(r"^[ \t]*(?:-[ \t]*)?proxy_image_count[ \t]*[:：][^\n]*$", re.MULTILINE)


class SafetyError(ValueError):
    pass


@dataclass
class Candidate:
    item: dict
    body: ConversionResult
    html: str


class Run:
    def __init__(self, config: Config, run_id: str, started: float, planned: bool):
        self.config = config
        self.run_id = run_id or make_run_id()
        self.started = started
        self.planned = planned
        self.metrics = dict(
            planned=planned, sources_total=0, sources_succeeded=0, sources_failed=0, sources_empty=0,
            matched=0, new=0, updated=0, duplicates=0, degraded=0, recovered=0,
            state_committed=False, ledger_committed=False,
        )
        self.artifacts = []
        self.warnings = []
        self.errors = []

    def finish(self, status: str, code: str, message: str, next_step=None) -> dict:
        return build_envelope(
            status, code, message, profile=self.config.profile, run_id=self.run_id, started=self.started,
            metrics=self.metrics, artifacts=self.artifacts, warnings=self.warnings,
            errors=self.errors, next_step=next_step,
        )

    def phase(self, stage: str, **details) -> None:
        if self.planned:
            return
        path = self.config.log_dir / (self.run_id + ".jsonl")
        entry = redact_data({
            "run_id": self.run_id, "phase": stage,
            "at": datetime.now(timezone.utc).isoformat(), **details,
        })
        try:
            check_local_path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink():
                raise SafetyError("阶段日志不得是符号链接")
            with path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + "\n")
        except (OSError, ValueError) as exc:
            if not any(entry["code"] == "LOG_WRITE_FAILED" for entry in self.warnings):
                self.warnings.append(diagnostic("LOG_WRITE_FAILED", str(exc)))

    def artifact(self, kind: str, path: str) -> None:
        artifact = {"type": kind, "path": path}
        if self.planned:
            artifact["planned"] = True
        self.artifacts.append(artifact)


def _fingerprint(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _file_fingerprint(path: Path) -> str | None:
    check_local_path(path)
    return _fingerprint(path.read_bytes()) if path.is_file() else None


def _locked(config: Config):
    for directory in (config.lock_dir, config.home / "locks"):
        check_local_path(directory)
        if directory.resolve() != directory:
            raise SafetyError("锁目录不得通过符号链接重定向")
    return data_lock(config.data_dir, config.lock_dir, config.home / "locks")


def _pending_records(config: Config, state: dict, dry_run: bool) -> tuple[list[Path], set[str]]:
    pending = config.profile_dir / "pending"
    check_local_path(pending)
    if pending.is_symlink():
        raise SafetyError("待提交目录不得是符号链接")
    if not dry_run:
        discard_interrupted_writes(pending)
    completed = []
    adopted = set()
    owners = {portable_path_key(item["path"]): key for key, item in state["items"].items()}
    for intent in sorted(pending.glob("*.json")):
        check_local_path(intent)
        if intent.is_symlink():
            raise SafetyError("待提交记录不得是符号链接")
        record = json.loads(intent.read_text(encoding="utf-8-sig"))
        if (not isinstance(record, dict) or not isinstance(record.get("item"), dict)
                or not isinstance(record.get("digest"), str)
                or record.get("data_dir_id") != data_identity(config.data_dir)):
            raise SafetyError("待提交记录格式无效")
        item = record["item"]
        item_id = intent.stem
        check_item(item_id, item)
        relative = item["path"]
        current = state["items"].get(item_id)
        if current and (current["canonical_url"] != item["canonical_url"] or current["path"] != relative):
            raise SafetyError("待提交文章与已提交状态冲突")
        if owners.get(portable_path_key(relative), item_id) != item_id:
            raise SafetyError("待提交正文路径已被其他文章占用")
        target = article_path(config.data_dir, relative)
        digest = _file_fingerprint(target)
        if digest == record["digest"]:
            if current != item:
                state["items"][item_id] = item
                owners[portable_path_key(relative)] = item_id
                adopted.add(item_id)
        elif digest is not None and digest != record.get("previous_digest"):
            raise SafetyError("待提交正文已改变，需先核对才能恢复")
        if not dry_run:
            discard_interrupted_writes(target.parent, target)
        completed.append(intent)
    return completed, adopted


def _localize_images(run: Run, item: dict, urls, images: ImageDownloader) -> list[str]:
    links, failures = images.localize(item, urls)
    if failures:
        count = sum(failures.values())
        run.warnings.append(diagnostic(
            "IMAGE_DOWNLOAD_FALLBACK", f"有 {count} 张图片未能本地化，已保留原链接",
            item_id=item["item_id"], count=count, reasons=failures,
        ))
    return links


def _localized_body(run: Run, candidate: Candidate, images: ImageDownloader) -> ConversionResult:
    item = candidate.item
    links = _localize_images(run, item, candidate.body.image_urls, images)
    return convert_html(
        candidate.html, summary_only=candidate.body.body_quality == "summary_only",
        base_url=item["canonical_url"],
        image_url=lambda url, index: links[index - 1] if 0 < index <= len(links) else url,
    )


def _write_article(run: Run, candidate: Candidate, previous: dict | None, images: ImageDownloader) -> Path:
    config = run.config
    item, body = candidate.item, candidate.body
    target = article_path(config.data_dir, item["path"])
    check_local_path(target)
    old_digest = _file_fingerprint(target)
    if target.exists() and (previous is None or old_digest != previous.get("body_digest") or old_digest is None):
        raise SafetyError("正文路径已被占用或原正文已被修改")
    if config.download_images and body.image_count:
        body = _localized_body(run, candidate, images)
        item["proxy_image_count"] = body.proxy_image_count
    title = " ".join(item["title"].split())
    account = " ".join(item["account"].split())
    content = (
        f"# {title}\n\n"
        f"- 公众号：{account}\n- 发布时间：{item['published_at']}\n"
        f"- 原文链接：{item['url']}\n- 字数：约 {item['char_count']}\n"
        f"- image_count: {item['image_count']}\n- proxy_image_count: {item['proxy_image_count']}\n"
        f"- body_quality: {item['body_quality']}\n\n---\n\n{body.markdown}\n"
    ).replace("\r\n", "\n").replace("\r", "\n")
    return _write_pending_article(config, item, target, content, old_digest)


def _write_pending_article(config: Config, item: dict, target: Path, content: str, old_digest: str | None) -> Path:
    digest = _fingerprint(content.encode("utf-8"))
    item["body_digest"] = digest
    intent = config.profile_dir / "pending" / (item["item_id"] + ".json")
    write_json(intent, {
        "item": item, "digest": digest, "previous_digest": old_digest,
        "data_dir_id": data_identity(config.data_dir),
    })
    if _file_fingerprint(target) != old_digest:
        raise SafetyError("正文在提交前已改变")
    atomic_write_text(target, content)
    return intent


def _gather(run: Run, state: dict, opener, transport) -> tuple[dict, dict, list[SourceError]]:
    config = run.config
    sources = {name: feed for name, feed in config.feeds.items() if feed.enabled}
    run.metrics["sources_total"] = len(sources)
    candidates = {}
    water = {}
    failures = []
    for name, feed in sorted(sources.items()):
        try:
            entries = fetch_feed(
                feed.url, config.network, timezone_name=config.timezone, opener=opener, transport=transport,
            )
        except SourceError as exc:
            failures.append(exc)
            run.errors.append(diagnostic(exc.code, str(exc), source=name, stage="fetch"))
            run.phase("source_failed", source=name, code=exc.code, message=str(exc))
            continue
        if not entries:
            run.metrics["sources_empty"] += 1
        seen_ids = set()
        dates = []
        for entry in entries:
            try:
                canonical = canonicalize_url(entry.url)
                item_id = make_item_id(canonical)
                seen_ids.add(item_id)
                if entry.published_valid:
                    dates.append(entry.published_at)
                html = entry.html
                body = convert_html(html, summary_only=entry.summary_only, base_url=canonical)
                if body.body_quality == "empty" and not entry.summary_only and entry.summary:
                    html = entry.summary
                    body = convert_html(html, summary_only=True, base_url=canonical)
                previous = candidates.get(item_id)
                existing = state["items"].get(item_id)
                if ((previous and previous.item["canonical_url"] != canonical)
                        or (existing and existing["canonical_url"] != canonical)):
                    raise SafetyError("不同链接产生了相同文章标识")
                if previous:
                    run.metrics["duplicates"] += 1
                    before = previous.item
                    if (_QUALITY[body.body_quality], entry.published_at) <= (
                        _QUALITY[before["body_quality"]], before["published_at"],
                    ):
                        continue
                item = {
                    "item_id": item_id, "item_hash": make_item_hash(canonical), "canonical_url": canonical,
                    "url": canonical, "title": entry.title or "未命名", "account": entry.account or name,
                    "published_at": entry.published_at, "published_valid": entry.published_valid,
                    "char_count": body.char_count, "image_count": body.image_count,
                    "proxy_image_count": body.proxy_image_count, "body_quality": body.body_quality,
                }
                candidates[item_id] = Candidate(item, body, html)
            except ValueError as exc:
                run.errors.append(diagnostic("ITEM_INVALID", str(exc), source=name, stage="convert"))
        previous = state["feeds"].get(name, {})
        oldest = min(dates, default=None)
        newest = max(dates, default=None)
        last = previous.get("last_window_newest")
        if last and oldest and oldest > last and seen_ids.isdisjoint(previous.get("last_seen_ids", [])):
            run.warnings.append(diagnostic(
                "WINDOW_GAP_SUSPECTED", f"旧窗口最新时间 {last}，新窗口最早时间 {oldest}，两批条目没有交集",
                source=name, previous_newest=last, current_oldest=oldest,
            ))
        water[name] = {
            "last_success_at": datetime.now(timezone.utc).isoformat(),
            "last_window_oldest": oldest if dates else previous.get("last_window_oldest"),
            "last_window_newest": newest if dates else last,
            "last_seen_ids": sorted(seen_ids) if dates or not last else previous.get("last_seen_ids", []),
        }
        run.phase("source_succeeded", source=name, entries=len(entries))
    run.metrics["sources_succeeded"] = len(water)
    run.metrics["sources_failed"] = len(failures)
    run.metrics["matched"] = len(candidates)
    return candidates, water, failures


def _all_sources_failed(run: Run, failures: list[SourceError]) -> dict:
    if not failures:
        run.errors.append(diagnostic("NO_ENABLED_SOURCES", "没有已启用的订阅源"))
        return run.finish("blocked", "NO_ENABLED_SOURCES", "没有已启用的订阅源", {"action": "subscribe"})
    if all(failure.code == "PRIVATE_NETWORK_BLOCKED" for failure in failures):
        return run.finish("blocked", "PRIVATE_NETWORK_BLOCKED", "订阅源被私网访问策略拦截", {"action": "doctor"})
    kinds = {failure.status for failure in failures}
    if kinds == {"auth_required"}:
        return run.finish("auth_required", "AUTH_REQUIRED", "所有订阅源均需重新认证", {"action": "reauthenticate"})
    if kinds == {"rate_limited"}:
        wait = max((failure.retry_after_seconds or 0 for failure in failures), default=0)
        next_step = {"action": "wait"}
        if wait:
            next_step["retry_after_seconds"] = wait
        return run.finish("rate_limited", "RATE_LIMITED", "所有订阅源均触发限频", next_step)
    return run.finish("blocked", "ALL_SOURCES_FAILED", "没有成功拉取的订阅源", {"action": "doctor"})


def _checked_ledger(config: Config) -> Path:
    ledger = config.data_dir / LEDGER_NAME
    check_local_path(ledger)
    if ledger.is_symlink() or (ledger.exists() and not ledger.is_file()):
        raise SafetyError("台账路径不是普通文件")
    return ledger


def _select_articles(run: Run, state: dict, candidates: dict) -> tuple[list, set[str]]:
    destination = article_path(run.config.data_dir, ARTICLES + "/check.md").parent
    check_local_path(destination)
    if destination.exists() and not destination.is_dir():
        raise SafetyError("文章归档目录被其他文件占用")
    occupied = {path.name for path in destination.iterdir()} if destination.is_dir() else set()
    occupied.update(
        Path(item["path"]).name for item in state["items"].values()
        if Path(item["path"]).parent.as_posix() == ARTICLES
    )

    selected = []
    for item in sorted_items(candidate.item for candidate in candidates.values()):
        item_id = item["item_id"]
        previous = state["items"].get(item_id)
        if previous is not None:
            if previous["canonical_url"] != item["canonical_url"]:
                raise SafetyError("条目与恢复后的文章标识冲突")
            if _QUALITY[item["body_quality"]] <= _QUALITY[previous["body_quality"]]:
                run.metrics["duplicates"] += 1
                continue
        selected.append((candidates[item_id], previous))
    run.phase("archive", candidates=len(selected))
    return selected, occupied


def _archive_articles(run: Run, state: dict, selected: list, occupied: set[str], pending: list, images: ImageDownloader) -> None:
    for candidate, previous in selected:
        item = candidate.item
        item_id = item["item_id"]
        relative = previous["path"] if previous else ARTICLES + "/" + allocate_filename(item["title"], item_id, occupied)
        item["path"] = relative
        try:
            if not run.planned:
                pending.append(_write_article(run, candidate, previous, images))
            state["items"][item_id] = item
            occupied.add(Path(relative).name)
            run.metrics["updated" if previous else "new"] += 1
            run.metrics["degraded"] += candidate.body.body_quality != "full"
            run.artifact("article", relative)
        except (OSError, ValueError) as exc:
            run.errors.append(diagnostic("ARTICLE_WRITE_FAILED", str(exc), item_id=item_id, stage="archive"))
            run.phase("article_failed", code="ARTICLE_WRITE_FAILED", item_id=item_id, message=str(exc))


def _archived_images(body: str):
    for match in _ARCHIVED_IMAGE.finditer(body):
        group = "angle" if match["angle"] is not None else "bare"
        if match[group] is not None:
            yield match.span(group), match[group]


def _refresh_article(run: Run, item: dict, body: str, header: str, remote: list, images: ImageDownloader) -> str | None:
    links = _localize_images(run, item, [url for _, url in remote], images)
    parts = []
    cursor = 0
    for ((start, end), url), link in zip(remote, links):
        if link != url:
            parts.extend((body[cursor:start], link))
            cursor = end
    if not parts:
        return None
    parts.append(body[cursor:])
    body = "".join(parts)
    item["proxy_image_count"] = sum("img-proxy" in url.casefold() for _, url in _archived_images(body))
    check_item(item["item_id"], item)
    metadata = f"- proxy_image_count: {item['proxy_image_count']}"
    header, replacements = _PROXY_IMAGE_META.subn(metadata, header, count=1)
    if not replacements:
        header = f"{header}\n{metadata}" if header else metadata + "\n"
    return header + "\n---\n" + body


def _refresh_articles(run: Run, state: dict, excluded: set[str], remaining: int | None,
                      pending: list, images: ImageDownloader) -> None:
    for previous in sorted_items(state["items"].values()):
        if remaining == 0:
            break
        item_id = previous["item_id"]
        if item_id in excluded:
            continue
        item = previous.copy()
        relative = item["path"]
        try:
            target = article_path(run.config.data_dir, relative)
            check_local_path(target)
            if not target.is_file():
                continue
            original = target.read_bytes()
            document = original.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            header, separator, body = document.partition("\n---\n")
            if not separator:
                header, body = "", document
            remote = [(span, url) for span, url in _archived_images(body) if valid_http_url(url)]
            if not remote:
                continue
            if remaining is not None:
                remaining -= 1
            if not run.planned:
                content = _refresh_article(run, item, body, header, remote, images)
                if content is None:
                    continue
                pending.append(_write_pending_article(run.config, item, target, content, _fingerprint(original)))
                state["items"][item_id] = item
            run.metrics["images_refreshed"] += 1
            run.artifact("article", relative)
        except (OSError, ValueError) as exc:
            run.errors.append(diagnostic("ARTICLE_WRITE_FAILED", str(exc), item_id=item_id, stage="refresh_images"))
            run.phase("article_failed", code="ARTICLE_WRITE_FAILED", item_id=item_id, message=str(exc))


def _commit_sync(run: Run, state: dict, ledger: Path, pending: list, water: dict, candidates: dict) -> dict:
    config = run.config
    changed = any(run.metrics[key] for key in ("new", "updated", "recovered", "images_refreshed"))
    has_errors = bool(run.errors)
    completed = changed or run.metrics["sources_empty"] or state["items"].keys() & candidates.keys()
    if has_errors and not completed:
        return run.finish("blocked", "NO_USABLE_ITEMS", "订阅结果没有可提交的文章")
    if not (changed or water or pending):
        return run.finish("no_change", "NO_CHANGE", "同步预演无变更" if run.planned else "同步完成，归档无变化")
    expected = render_ledger(state["items"])
    render = changed or not ledger.exists()
    if not run.planned and not render and state.get("ledger_managed"):
        render = ledger.read_bytes() != expected.encode("utf-8")
    if render:
        state["ledger_managed"] = True
    state["feeds"].update(water)
    if not run.planned:
        run.phase("state_commit")
        state["data_dir_id"] = data_identity(config.data_dir)
        discard_interrupted_writes(config.profile_dir, config.state_path)
        discard_interrupted_writes(config.data_dir, ledger)
        write_json(config.state_path, state)
        run.metrics["state_committed"] = True
        if render:
            run.phase("ledger_commit")
            write_ledger(ledger, state["items"])
            run.metrics["ledger_committed"] = True
        for intent in set(pending):
            intent.unlink(missing_ok=True)
    if render:
        run.artifact("ledger", LEDGER_NAME)
    if has_errors:
        return run.finish("partial", "PARTIAL_SUCCESS", "同步有部分失败，详见错误明细")
    if changed:
        return run.finish("ok", "OK", "同步预演完成" if run.planned else "文章归档完成")
    return run.finish("no_change", "NO_CHANGE", "同步预演无变更" if run.planned else "同步完成，归档无变化")


def _sync_locked(run: Run, limit: int, refresh_images: bool, opener, transport) -> dict:
    config = run.config
    state = read_state(config.state_path, config.data_dir)
    run.phase("preflight")
    candidates, water, failures = _gather(run, state, opener, transport)
    if not water and (failures or not refresh_images):
        return _all_sources_failed(run, failures)

    ledger = _checked_ledger(config)
    if ledger.exists() and not config.state_path.exists():
        raise SafetyError("发现既有台账，请先执行 import-legacy 建立状态")
    pending, recovered = _pending_records(config, state, run.planned)
    run.metrics["recovered"] = len(recovered)
    selected, occupied = _select_articles(run, state, candidates)
    selected = selected[:limit or None]
    images = ImageDownloader(config, opener=opener)
    _archive_articles(run, state, selected, occupied, pending, images)
    if refresh_images:
        excluded = recovered | {candidate.item["item_id"] for candidate, _ in selected}
        _refresh_articles(run, state, excluded, limit - len(selected) if limit else None, pending, images)
    return _commit_sync(run, state, ledger, pending, water, candidates)


def sync(
    config: Config, *, limit: int = 0, dry_run: bool = False, refresh_images: bool = False,
    opener=None, transport=None,
    run_id: str = "", started: float | None = None,
) -> dict:
    run = Run(config, run_id, time.monotonic() if started is None else started, dry_run)
    run.metrics["images_refreshed"] = 0
    if type(limit) is not int or limit < 0:
        return run.finish("invalid", "INVALID_LIMIT", "limit 必须是非负整数")
    if refresh_images and not config.download_images:
        return run.finish("invalid", "DOWNLOAD_IMAGES_DISABLED", "补图前请先启用 assets.download_images")
    try:
        validate_data_dir(config.data_dir)
        check_local_path(config.profile_dir)
        check_local_path(config.lock_dir)
        check_local_path(config.home / "locks")
    except (OSError, ConfigError) as exc:
        run.errors.append(diagnostic("INVALID_DATA_DIR", str(exc)))
        return run.finish("invalid", "INVALID_DATA_DIR", "交付目录或 profile 不可用", {"action": "doctor"})
    if dry_run:
        return _run_sync(run, limit, refresh_images, opener, transport)
    try:
        with _locked(config):
            return _run_sync(run, limit, refresh_images, opener, transport)
    except LockBusyError as exc:
        run.errors.append(diagnostic("LOCK_BUSY", str(exc)))
        return run.finish("blocked", "LOCK_BUSY", "另一个进程正在写入此目录")
    except (OSError, ValueError) as exc:
        run.errors.append(diagnostic("LOCK_ERROR", str(exc)))
        return run.finish("blocked", "LOCK_ERROR", "无法取得交付目录的写锁")


def _run_sync(run: Run, limit: int, refresh_images: bool, opener, transport) -> dict:
    try:
        result = _sync_locked(run, limit, refresh_images, opener, transport)
    except (SafetyError, StateError, ConfigError, OSError, ValueError) as exc:
        run.errors.append(diagnostic("COMMIT_BLOCKED", str(exc)))
        result = run.finish("blocked", "COMMIT_BLOCKED", "同步安全检查或提交失败", {"action": "doctor"})
    run.phase("finished", status=result["status"], code=result["code"])
    return result


def rebuild_ledger(config: Config) -> bool:
    validate_data_dir(config.data_dir)
    with _locked(config):
        state = read_state(config.state_path, config.data_dir)
        if not config.state_path.is_file():
            raise ConfigError("缺少 state.json，请先同步或导入旧台账")
        ledger = _checked_ledger(config)
        expected = render_ledger(state["items"]).encode("utf-8")
        if ledger.exists() and ledger.read_bytes() == expected:
            return False
        discard_interrupted_writes(config.data_dir, ledger)
        write_ledger(ledger, state["items"])
        return True


def import_legacy(config: Config, *, run_id: str = "", started: float | None = None) -> dict:
    run = Run(config, run_id, time.monotonic() if started is None else started, False)
    try:
        validate_data_dir(config.data_dir)
        with _locked(config):
            state = read_state(config.state_path, config.data_dir)
            legacy = parse_legacy_ledger(config.data_dir / LEDGER_NAME, config.data_dir)
            run.errors.extend(legacy.errors)
            run.warnings.extend(legacy.warnings)
            items = copy.copy(state["items"])
            occupied = {portable_path_key(item["path"]) for item in items.values()}
            for item_id, item in legacy.items.items():
                if item_id in items:
                    current = items[item_id]
                    if (item["canonical_url"], item["path"]) != (current["canonical_url"], current["path"]):
                        run.errors.append(diagnostic("LEGACY_ITEM_CONFLICT", "旧条目与已提交状态冲突", item_id=item_id))
                    continue
                key = portable_path_key(item["path"])
                if key in occupied:
                    run.errors.append(diagnostic("LEGACY_PATH_CONFLICT", "旧正文路径已用于另一条目", item_id=item_id))
                    continue
                items[item_id] = item
                occupied.add(key)
            added = len(items) - len(state["items"])
            if added:
                state["items"] = items
                state["data_dir_id"] = data_identity(config.data_dir)
                write_json(config.state_path, state)
            run.metrics.update(
                new=added, matched=len(legacy.items), total=len(items),
                image_count=sum(item["image_count"] for item in items.values()),
                proxy_image_count=sum(item["proxy_image_count"] for item in items.values()),
            )
            if run.errors:
                status, code = ("partial", "LEGACY_PARTIAL") if legacy.items and items else ("invalid", "LEGACY_INVALID")
                return run.finish(status, code, "旧台账导入有错误，详见错误明细")
            return run.finish("ok" if added else "no_change", "OK" if added else "NO_CHANGE", "旧台账导入完成")
    except LockBusyError as exc:
        run.errors.append(diagnostic("LOCK_BUSY", str(exc)))
        return run.finish("blocked", "LOCK_BUSY", "另一个进程正在写入此目录")
    except (OSError, ValueError) as exc:
        run.errors.append(diagnostic("LEGACY_IMPORT_FAILED", str(exc)))
        return run.finish("invalid", "LEGACY_IMPORT_FAILED", "无法导入旧台账")
