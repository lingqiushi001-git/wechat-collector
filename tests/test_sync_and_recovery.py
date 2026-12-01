from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.request
from dataclasses import replace
from pathlib import Path
from urllib.error import HTTPError, URLError
from unittest.mock import patch
from xml.sax.saxutils import escape

from wechat_collector import sync_service
from wechat_collector.config import FeedConfig, NetworkConfig, load_config
from wechat_collector.contract import STATUSES
from wechat_collector.ledger import LEDGER_NAME
from wechat_collector.lock import _temporary_prefix, data_lock
from wechat_collector.rss_source import FeedParseError, SourceError, fetch_feed, make_opener, parse_feed
from wechat_collector.state import allocate_filename, canonicalize_url, make_item_id, read_state
from wechat_collector.sync_service import sync

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "contracts" / "collector" / "v1" / "fixtures"
PRIMARY = "https://example.test/primary"
SECONDARY = "https://example.test/secondary"
EMPTY_FEED = b'<rss version="2.0"><channel><title>Empty</title></channel></rss>'


def feed(*records):
    pieces = []
    for title, url, date, body in records:
        pieces.append(
            f"<item><title>{escape(title)}</title><link>{escape(url)}</link>"
            f"<pubDate>{escape(date)}</pubDate><content:encoded><![CDATA[{body}]]></content:encoded></item>"
        )
    return ('<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>示例</title>'
            + "".join(pieces) + "</channel></rss>").encode("utf-8")


def http_error(request, status, headers=None):
    return HTTPError(request.full_url, status, "test", headers or {}, io.BytesIO())


class MockOpener:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def open(self, request, timeout):
        self.calls.append((request.full_url, timeout))
        result = self.responses[request.full_url]
        if type(result) is int:
            raise http_error(request, result)
        if isinstance(result, Exception):
            raise result
        return io.BytesIO(result)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.dict(os.environ, {}, clear=True).start()
        temp = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.rss = (FIXTURES / "sample_rss.xml").read_bytes()
        self.atom = (FIXTURES / "sample_atom.xml").read_bytes()
        self.config = load_config(home=self.root / "home", data_dir=self.root / "交付", settings={
            "network": {"max_retries": 0},
            "feeds": {"主源": {"url": PRIMARY}},
        })
        self.ledger = self.config.data_dir / LEDGER_NAME

    def assert_status(self, envelope, expected):
        self.assertEqual(STATUSES[envelope["status"]], expected, envelope)

    def archive_state(self):
        return read_state(self.config.state_path, self.config.data_dir)

    def snapshot(self):
        return {path.relative_to(self.root).as_posix(): None if path.is_dir() else path.read_bytes()
                for path in self.root.rglob("*")}

    def test_all_failed_preserves_ledger_and_state(self):
        self.ledger.parent.mkdir()
        self.ledger.write_bytes(b"prior ledger\r\n")
        for value, expected in ((URLError(ConnectionRefusedError()), 30), (429, 20), (401, 10), (403, 10),
                                (404, 30), ((FIXTURES / "sample_bad.xml").read_bytes(), 30)):
            with self.subTest(value=value):
                opener = MockOpener({PRIMARY: value})
                envelope = sync(self.config, opener=opener)
                self.assert_status(envelope, expected)
                self.assertEqual(self.ledger.read_bytes(), b"prior ledger\r\n")
                self.assertFalse(self.config.state_path.exists())
                if isinstance(value, bytes):
                    self.assertEqual(envelope["errors"][0]["code"], "FEED_PARSE_ERROR")
        self.assert_status(sync(replace(self.config, feeds={})), 30)

    def test_partial_source_and_mixed_total_failure(self):
        self.config = replace(self.config, feeds={"主源": FeedConfig(PRIMARY), "副源": FeedConfig(SECONDARY)})
        envelope = sync(self.config, opener=MockOpener({PRIMARY: self.atom, SECONDARY: 401}))
        self.assert_status(envelope, 40)
        self.assertEqual(envelope["metrics"]["sources_succeeded"], 1)
        self.assertEqual(envelope["metrics"]["new"], 2)
        previous = self.ledger.read_bytes()
        envelope = sync(self.config, opener=MockOpener({PRIMARY: 429, SECONDARY: 401}))
        self.assert_status(envelope, 30)
        self.assertEqual(self.ledger.read_bytes(), previous)

    def test_empty_successful_source_and_failed_source_is_partial(self):
        self.config = replace(self.config, feeds={"正常空订阅": FeedConfig(PRIMARY), "失败": FeedConfig(SECONDARY)})
        report = sync(self.config, opener=MockOpener({PRIMARY: EMPTY_FEED, SECONDARY: 404}))
        self.assert_status(report, 40)
        self.assertEqual(report["metrics"]["sources_succeeded"], 1)
        self.assertEqual(report["metrics"]["sources_empty"], 1)
        self.assertEqual(report["metrics"]["new"], 0)

    def test_rss_and_atom_parsing(self):
        items = parse_feed(self.atom)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].url, "https://example.test/atom-article")
        self.assertEqual(items[0].published_at, "2026-11-29 16:30")
        self.assertIn("<p>Atom 正文。</p>", items[0].html)
        self.assertFalse(items[0].summary_only)
        self.assertTrue(items[1].summary_only)
        self.assertFalse(parse_feed(self.rss)[-1].published_valid)
        for invalid in (b"<html/>", b"<rss/>", b'<!DOCTYPE rss [<!ENTITY x "data">]><rss/>'):
            with self.assertRaises(FeedParseError):
                parse_feed(invalid)

    def test_duplicate_quality_filename_collisions_and_ledger_escaping(self):
        duplicate = b'''<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><item><title>Cross source duplicate</title><link>https://mp.weixin.qq.com/s?mid=101&amp;idx=1&amp;sn=sample-a&amp;__biz=example</link><description>Short</description></item></channel></rss>'''
        extra = feed(("行一|字\n行二", "https://example.test/extra", "2026-11-29T10:15:00Z", "<p>正文</p>"))
        secondary = duplicate.removesuffix(b"</channel></rss>") + extra.split(b"<channel><title>")[1].split(b"</title>", 1)[1]
        self.config = replace(self.config, feeds={"主源": FeedConfig(PRIMARY), "副源": FeedConfig(SECONDARY)})
        envelope = sync(self.config, opener=MockOpener({PRIMARY: self.rss, SECONDARY: secondary}))
        self.assert_status(envelope, 0)
        self.assertEqual(envelope["metrics"]["duplicates"], 2)
        state = self.archive_state()
        self.assertEqual(len(state["items"]), 9)
        canonical = "https://mp.weixin.qq.com/s?__biz=example&mid=101&idx=1&sn=sample-a"
        self.assertEqual(state["items"][make_item_id(canonical)]["body_quality"], "full")
        same = [item for item in state["items"].values() if item["title"] == "同标题"]
        self.assertEqual(len({item["path"] for item in same}), 2)
        contents = [(self.config.data_dir / item["path"]).read_text(encoding="utf-8") for item in same]
        self.assertTrue(any("第一篇" in value for value in contents))
        self.assertTrue(any("第二篇" in value for value in contents))
        ledger = self.ledger.read_text(encoding="utf-8")
        self.assertIn(r"行一\|字 行二", ledger)
        self.assertIn(r"摘要 \| 专题", ledger)
        self.assertTrue(ledger.splitlines()[-1].endswith(".md |"))
        self.assertIn("摘要", ledger.splitlines()[-1])
        item_id = "a" * 12
        filename = allocate_filename("题目", item_id, [])
        longer = allocate_filename("题目", item_id, [filename])
        self.assertNotEqual(longer, filename)
        self.assertNotIn(allocate_filename("题目", item_id, [filename, longer]), (filename, longer))

    def test_limit_and_dry_run_without_writes(self):
        original = self.snapshot()
        report = sync(self.config, limit=2, dry_run=True, opener=MockOpener({PRIMARY: self.rss}))
        self.assert_status(report, 0)
        self.assertEqual(report["metrics"]["new"], 2)
        self.assertTrue(report["metrics"]["planned"])
        self.assertTrue(all(item["planned"] for item in report["artifacts"]))
        self.assertEqual(self.snapshot(), original)
        sync(self.config, limit=2, opener=MockOpener({PRIMARY: self.rss}))
        self.assertEqual(len(self.archive_state()["items"]), 2)
        populated = self.snapshot()
        sync(self.config, dry_run=True, opener=MockOpener({PRIMARY: self.rss}))
        self.assertEqual(self.snapshot(), populated)
        report = sync(self.config, limit=2, opener=MockOpener({PRIMARY: self.rss}))
        self.assertEqual(report["metrics"]["new"], 2)
        self.assertEqual(len(self.archive_state()["items"]), 4)

    def test_lock_busy_across_profiles_and_stable_name(self):
        with data_lock(self.config.data_dir, self.config.lock_dir, self.config.home / "locks"):
            self.config.data_dir.mkdir()
            for config in (self.config, replace(self.config, profile="other")):
                opener = MockOpener({PRIMARY: self.atom})
                report = sync(config, opener=opener)
                self.assert_status(report, 30)
                self.assertEqual(report["code"], "LOCK_BUSY")
                self.assertFalse(opener.calls)

    def test_article_failure_does_not_stop_remaining_writes(self):
        original = sync_service.atomic_write_text

        def fail_one(path, content):
            if "Atom 完整文章" in path.name:
                raise OSError("模拟正文写入失败")
            return original(path, content)

        with patch.object(sync_service, "atomic_write_text", side_effect=fail_one):
            report = sync(self.config, opener=MockOpener({PRIMARY: self.atom}))
        self.assert_status(report, 40)
        self.assertEqual(len(self.archive_state()["items"]), 1)
        self.assertEqual(report["errors"][0]["code"], "ARTICLE_WRITE_FAILED")
        report = sync(self.config, opener=MockOpener({PRIMARY: self.atom}))
        self.assert_status(report, 0)
        self.assertEqual(len(self.archive_state()["items"]), 2)
        self.assertEqual(len(list((self.config.data_dir / "文章类").glob("*.md"))), 2)

    def test_recovery_adopts_pending_body_even_after_feed_rolls_forward(self):
        original = sync_service.write_json

        def fail_state(path, value):
            if path == self.config.state_path:
                raise OSError("模拟状态提交失败")
            return original(path, value)

        with patch.object(sync_service, "write_json", side_effect=fail_state):
            failed = sync(self.config, opener=MockOpener({PRIMARY: self.atom}))
        self.assert_status(failed, 30)
        self.assertFalse(self.ledger.exists())
        before = {path.name: path.read_bytes() for path in (self.config.data_dir / "文章类").glob("*.md")}
        self.assertEqual(len(before), 2)
        recovery = sync(self.config, opener=MockOpener({PRIMARY: EMPTY_FEED}))
        self.assert_status(recovery, 0)
        self.assertEqual(recovery["metrics"]["recovered"], 2)
        self.assertEqual({path.name: path.read_bytes() for path in (self.config.data_dir / "文章类").glob("*.md")}, before)
        self.assertEqual(len(self.archive_state()["items"]), 2)
        self.assertEqual(list((self.config.profile_dir / "pending").glob("*")), [])
        self.assertIn("Atom 完整文章", self.ledger.read_text(encoding="utf-8"))

    def test_interrupted_temporary_write_is_cleaned_after_success(self):
        def interrupted(path, content):
            stale = path.with_name(_temporary_prefix(path) + "abcdefgh.tmp")
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_text("incomplete", encoding="utf-8")
            raise OSError("模拟进程中断留下未提交的临时文件")

        with patch.object(sync_service, "atomic_write_text", side_effect=interrupted):
            self.assert_status(sync(self.config, opener=MockOpener({PRIMARY: self.atom})), 30)
        folder = self.config.data_dir / "文章类"
        self.assertEqual(len(list(folder.glob("*.tmp"))), 2)
        unrelated = folder / "keep.tmp"
        unrelated.write_text("user file", encoding="utf-8")
        self.assert_status(sync(self.config, opener=MockOpener({PRIMARY: self.atom})), 0)
        self.assertEqual(list(folder.glob("*.tmp")), [unrelated])
        self.assertEqual(len(list(folder.glob("*.md"))), 2)

    def test_ledger_failure_is_repaired_only_after_successful_fetch(self):
        with patch.object(sync_service, "write_ledger", side_effect=OSError("模拟台账写入失败")):
            self.assert_status(sync(self.config, opener=MockOpener({PRIMARY: self.atom})), 30)
        self.assertEqual(len(self.archive_state()["items"]), 2)
        self.assertFalse(self.ledger.exists())
        self.assert_status(sync(self.config, opener=MockOpener({PRIMARY: 404})), 30)
        self.assertFalse(self.ledger.exists())
        report = sync(self.config, opener=MockOpener({PRIMARY: self.atom}))
        self.assert_status(report, 0)
        self.assertEqual(report["status"], "no_change")
        self.assertEqual(report["metrics"]["new"], 0)
        self.assertTrue(self.ledger.exists())

    def test_window_gap_and_invalid_dates(self):
        sync(self.config, opener=MockOpener({PRIMARY: self.atom}))
        checkpoint = self.archive_state()["feeds"]["主源"]["last_window_newest"]
        self.assertEqual(checkpoint, "2026-11-29 16:30")
        newer = feed(("后续文章", "https://example.test/new", "2026-12-01T06:00:00Z", "<p>正文</p>"),
                     ("日期未知", "https://example.test/undated", "bad date", "<p>正文</p>"))
        report = sync(self.config, opener=MockOpener({PRIMARY: newer}))
        self.assert_status(report, 0)
        self.assertIn("WINDOW_GAP_SUSPECTED", [warning["code"] for warning in report["warnings"]])
        water = self.archive_state()["feeds"]["主源"]
        self.assertEqual(water["last_window_newest"], water["last_window_oldest"])
        self.assertEqual(water["last_window_newest"], "2026-12-01 14:00")
        self.assertTrue(water["last_success_at"])
        self.assertEqual(len(water["last_seen_ids"]), 2)

    def test_canonicalize_wechat_long_and_short_urls(self):
        self.assertEqual(canonicalize_url(
            "https://MP.WEIXIN.QQ.COM:443/s?sn=z&scene=3&mid=2&idx=1&__biz=a&chksm=4#frag"),
            "https://mp.weixin.qq.com/s?__biz=a&mid=2&idx=1&sn=z")
        self.assertEqual(canonicalize_url("https://mp.weixin.qq.com/s/abc?z=1&from=share&a=二"),
                         "https://mp.weixin.qq.com/s/abc?a=%E4%BA%8C&z=1")


class NetworkTests(unittest.TestCase):
    def test_retry_policy_budget_and_retry_after(self):
        total = [0.0]
        sleeps = []
        calls = []
        statuses = iter((429, 503, None))
        requests = []

        def transport(request, timeout):
            requests.append(request)
            calls.append(timeout)
            status = next(statuses)
            if status:
                raise http_error(request, status, {"Retry-After": "2"})
            return EMPTY_FEED

        def sleep(seconds):
            total[0] += seconds
            sleeps.append(seconds)

        network = NetworkConfig(timeout_sec=3, total_budget_sec=4, max_retries=3)
        self.assertEqual(fetch_feed(PRIMARY, network, transport=transport, sleep=sleep, clock=lambda: total[0]), [])
        self.assertEqual(sleeps, [2, 1.0])
        self.assertEqual(calls, [3, 2, 1])
        self.assertEqual(len({id(request) for request in requests}), 3)
        for status in (400, 401, 403, 404, 501):
            calls = []

            def permanent(request, timeout):
                calls.append(timeout)
                raise http_error(request, status)

            with self.assertRaises(SourceError):
                fetch_feed(PRIMARY, network, transport=permanent, sleep=lambda seconds: self.fail("unexpected retry"))
            self.assertEqual(len(calls), 1)

        def cooldown(request, timeout):
            raise http_error(request, 429, {"Retry-After": "120"})

        with self.assertRaises(SourceError) as failure:
            fetch_feed(PRIMARY, network, transport=cooldown, sleep=lambda seconds: self.fail("overspent budget"))
        self.assertEqual(failure.exception.retry_after_seconds, 120)

    def test_proxy_modes(self):
        recorded = []
        original = urllib.request.ProxyHandler

        def handler(proxies):
            recorded.append(proxies)
            return original(proxies)

        with patch("wechat_collector.rss_source.ProxyHandler", side_effect=handler):
            make_opener(NetworkConfig())
            make_opener(NetworkConfig(proxy_mode="system"))
            make_opener(NetworkConfig(proxy_mode="custom", proxy_url="http://proxy.example.test:8080"))
        self.assertEqual(recorded, [{}, dict.fromkeys(("http", "https"), "http://proxy.example.test:8080")])
