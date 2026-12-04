from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
from dataclasses import replace
from functools import partial
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from wechat_collector import cli, rss_source, sync_service
from wechat_collector.config import FeedConfig, NetworkConfig, load_config
from wechat_collector.doctor import doctor
from wechat_collector.image_assets import MAX_IMAGE_BYTES, ImageDownloader
from wechat_collector.ledger import LEDGER_NAME, render_ledger
from wechat_collector.rss_source import SourceError, fetch_feed
from wechat_collector.state import make_item_id, read_state
from wechat_collector.sync_service import import_legacy, sync

EMPTY_FEED = b"<rss><channel /></rss>"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/f1sAAAAASUVORK5CYII=")


@contextmanager
def http_fixture(routes):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            status, headers, body = routes.get(self.path, (404, {}, b""))
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", 0), Handler)
    except PermissionError:
        # Keep HTTP serialization and handling real on systems that disallow listening sockets.
        with HTTPServer(("127.0.0.1", 0), Handler, bind_and_activate=False) as server:
            workers = []

            def connect(connection):
                client, peer = socket.socketpair()
                connection.sock = client
                client.settimeout(connection.timeout)

                def handle():
                    with peer:
                        Handler(peer, ("127.0.0.1", 0), server)

                thread = threading.Thread(target=handle, daemon=True)
                workers.append(thread)
                thread.start()

            try:
                with patch.object(http.client.HTTPConnection, "connect", connect):
                    yield "http://127.0.0.1:38800", requests
            finally:
                for thread in workers:
                    thread.join(timeout=3)
    else:
        with server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}", requests
            finally:
                server.shutdown()
                thread.join(timeout=3)


def article_feed(html, *, older_html=None):
    def article(path, date, body):
        return (f'<item><title>文章</title><link>https://example.test/{path}</link><pubDate>{date}</pubDate>'
                f'<content:encoded><![CDATA[<p>正文</p>{body}]]></content:encoded></item>')

    items = article("article", "2026-01-02T00:00:00Z", html)
    if older_html is not None:
        items += article("older", "2026-01-01T00:00:00Z", older_html)
    return ('<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>测试公众号</title>'
            + items + '</channel></rss>').encode("utf-8")


def image_response(payload=PNG):
    response = io.BytesIO(payload)
    response.headers = {"Content-Type": "image/png"}
    return response


class ImageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.root = Path(temp.name).resolve()

    def config(self, url):
        return load_config(home=self.root / "home", data_dir=self.root / "归档", settings={
            "assets": {"download_images": True}, "network": {"max_retries": 0},
            "feeds": {"测试": {"url": url + "/rss"}},
        })

    def article(self, config):
        item, = read_state(config.state_path, config.data_dir)["items"].values()
        return item, (config.data_dir / item["path"]).read_text(encoding="utf-8")

    def test_images_are_downloaded_and_links_are_relative(self):
        routes = {
            "/img-proxy": (302, {"Location": "/image"}, b""),
            "/image": (200, {"Content-Type": "image/png; parameter=value"}, PNG),
            "/second.png": (200, {"Content-Type": "application/octet-stream"}, PNG),
        }
        with http_fixture(routes) as (url, requests):
            routes["/rss"] = 200, {}, article_feed(
                f'<img data-src="{url}/img-proxy" alt="示例"><img src="{url}/second.png">',
            )
            config = self.config(url)
            result = sync(config)
            self.assertEqual(requests[0], "/rss")
            self.assertCountEqual(requests[1:], ["/img-proxy", "/image", "/second.png"])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["warnings"], [])
        item, markdown = self.article(config)
        for index in (1, 2):
            relative = f"assets/images/{item['item_id']}/{index}.png"
            self.assertEqual((config.data_dir / relative).read_bytes(), PNG)
            self.assertIn(f"(<../{relative}>)", markdown)
        self.assertEqual((item["image_count"], item["proxy_image_count"]), (2, 0))
        self.assertIs(doctor(config)[0]["download_images"], True)

    def test_four_downloads_overlap_on_a_single_host(self):
        urls = [f"https://images.test/{index}" for index in range(1, 5)]
        config = self.config("https://example.test")
        feed = article_feed("".join(f'<img src="{url}" alt="图{index}">' for index, url in enumerate(urls, start=1)))
        started = threading.Barrier(4, timeout=3)
        last_received = threading.Event()

        def open_image(request, timeout):
            index = urls.index(request.full_url) + 1
            started.wait()
            if index == 1:
                self.assertTrue(last_received.wait(timeout=3))
            response = image_response(PNG + bytes([index]))
            if index == 4:
                last_received.set()
            return response

        result = sync(config, opener=SimpleNamespace(open=open_image), transport=lambda request, timeout: feed)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["warnings"], [])
        item, markdown = self.article(config)
        positions = []
        for index in range(1, 5):
            relative = f"assets/images/{item['item_id']}/{index}.png"
            self.assertEqual((config.data_dir / relative).read_bytes(), PNG + bytes([index]))
            positions.append(markdown.index(f"![图{index}](<../{relative}>)"))
        self.assertEqual(positions, sorted(positions))

    def test_image_retries_are_independent_of_feeds(self):
        config = self.config("https://example.test")
        config = replace(config, network=replace(config.network, max_retries=2))
        image_url = "https://images.test/broken.png"
        feed = article_feed(f'<img src="{image_url}">')
        feed_transport = Mock(side_effect=[ConnectionRefusedError(), ConnectionRefusedError(), feed])
        open_image = Mock(side_effect=ConnectionRefusedError())
        with patch.object(sync_service, "fetch_feed", partial(fetch_feed, sleep=lambda _: None)):
            result = sync(config, opener=SimpleNamespace(open=open_image), transport=feed_transport)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(feed_transport.call_count, 3)
        self.assertEqual(open_image.call_count, 1)
        self.assertEqual(result["warnings"][0]["reasons"], {"CONNECTION_ERROR": 1})

    def test_completed_images_are_stored_without_waiting_for_earlier_indexes(self):
        config = self.config("https://example.test")
        config = replace(config, assets=replace(config.assets, image_workers=2))
        urls = [f"https://images.test/{index}" for index in range(1, config.assets.image_workers + 2)]
        feed = article_feed("".join(f'<img src="{url}">' for url in urls))
        first_started, release_first, last_started = (threading.Event() for _ in range(3))
        image_dir = config.data_dir / "assets" / "images" / make_item_id("https://example.test/article")

        def open_image(request, timeout):
            index = urls.index(request.full_url) + 1
            if index == 1:
                first_started.set()
                release_first.wait(timeout=10)
            if request.full_url == urls[-1]:
                last_started.set()
            return image_response(PNG + bytes([index]))

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(sync, config, opener=SimpleNamespace(open=open_image),
                                 transport=lambda request, timeout: feed)
            try:
                self.assertTrue(first_started.wait(timeout=3))
                self.assertTrue(last_started.wait(timeout=3))
                self.assertEqual((image_dir / "2.png").read_bytes(), PNG + b"\x02")
                self.assertFalse((image_dir / "1.png").exists())
            finally:
                release_first.set()
        self.assertEqual(result.result()["warnings"], [])
        self.assertEqual((image_dir / "1.png").read_bytes(), PNG + b"\x01")
        self.assertEqual((image_dir / "3.png").read_bytes(), PNG + b"\x03")

    def test_budget_timeout_is_not_reported_as_connection_error(self):
        config = self.config("https://example.test")
        config = replace(config, network=replace(config.network, total_budget_sec=0.2),
                         assets=replace(config.assets, image_host_failure_limit=1))
        slow = "https://images.test/slow.png"
        healthy = "https://images.test/healthy.png"
        feed = article_feed(f'<img src="{slow}">', older_html=f'<img src="{healthy}">')
        release = threading.Event()
        requested = []

        def open_image(request, timeout):
            requested.append(request.full_url)
            if request.full_url == slow:
                release.wait(timeout=5)
            return image_response()

        try:
            result = sync(config, opener=SimpleNamespace(open=open_image), transport=lambda request, timeout: feed)
        finally:
            release.set()
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(requested, [slow, healthy])
        warning, = result["warnings"]
        self.assertEqual(warning["reasons"], {"IMAGE_BUDGET_EXCEEDED": 1})

    def test_article_budget_preserves_unfinished_and_unstarted_image_urls(self):
        urls = [f"https://images.test/{index}" for index in range(6)]
        config = self.config("https://example.test")
        feed = article_feed("".join(f'<img src="{url}">' for url in urls))
        release = threading.Event()
        slow_requests = []

        def open_image(request, timeout):
            if request.full_url != urls[0]:
                slow_requests.append((request.full_url, timeout))
                release.wait(timeout=5)
            return image_response()

        started = time.monotonic()
        try:
            shorter_budget = partial(ImageDownloader, budget_sec=0.25)
            with patch.object(sync_service, "ImageDownloader", shorter_budget):
                result = sync(config, opener=SimpleNamespace(open=open_image), transport=lambda request, timeout: feed)
        finally:
            release.set()
        self.assertLess(time.monotonic() - started, 2)
        self.assertCountEqual([url for url, _ in slow_requests], urls[1:5])
        self.assertTrue(all(0 < timeout <= 0.25 for _, timeout in slow_requests))
        self.assertEqual(result["status"], "ok", result)
        warning, = result["warnings"]
        self.assertEqual(warning["reasons"], {"IMAGE_BUDGET_EXCEEDED": 5})
        item, markdown = self.article(config)
        self.assertIn(f"../assets/images/{item['item_id']}/1.png", markdown)
        for url in urls[1:]:
            self.assertIn(f"(<{url}>)", markdown)
        self.assertEqual([path.name for path in (config.data_dir / "assets" / "images" / item["item_id"]).iterdir()], ["1.png"])

    def test_article_budget_respects_run_budget(self):
        config = self.config("https://example.test")
        first = "https://images.test/first.png"
        second = "https://images.test/second.png"
        feed = article_feed(f'<img src="{first}">', older_html=f'<img src="{second}">')
        release = threading.Event()
        requests = []

        def open_image(request, timeout):
            requests.append((request.full_url, timeout))
            release.wait(timeout=5)
            return image_response()

        started = time.monotonic()
        try:
            downloader = partial(ImageDownloader, budget_sec=10, run_budget_sec=0.25)
            with patch.object(sync_service, "ImageDownloader", downloader):
                result = sync(config, opener=SimpleNamespace(open=open_image), transport=lambda request, timeout: feed)
        finally:
            release.set()
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual([url for url, _ in requests], [first])
        self.assertTrue(0 < requests[0][1] <= 0.25)
        self.assertEqual([warning["reasons"] for warning in result["warnings"]], [
            {"IMAGE_BUDGET_EXCEEDED": 1}, {"IMAGE_BUDGET_EXCEEDED": 1},
        ])
        for item in read_state(config.state_path, config.data_dir)["items"].values():
            markdown = (config.data_dir / item["path"]).read_text(encoding="utf-8")
            url = second if item["url"].endswith("/older") else first
            self.assertIn(f"(<{url}>)", markdown)
        self.assertFalse((config.data_dir / "assets").exists())

    def test_two_connection_failures_open_the_host_circuit_across_articles(self):
        config = self.config("https://example.test")
        urls = [f"https://broken.test/{index}" for index in range(2)]
        older_broken = "https://BROKEN.test.:443/older"
        healthy = "https://healthy.test/image"
        feed = article_feed("".join(f'<img src="{url}">' for url in urls),
                            older_html=f'<img src="{older_broken}"><img src="{healthy}">')
        requested = []

        def open_image(request, timeout):
            url = request.full_url
            requested.append(url)
            if url == urls[0]:
                raise ConnectionRefusedError("模拟连接被拒绝")
            if url == urls[1]:
                raise TimeoutError("模拟请求超时")
            return image_response()

        result = sync(config, opener=SimpleNamespace(open=open_image), transport=lambda request, timeout: feed)
        self.assertEqual(result["status"], "ok", result)
        self.assertCountEqual(requested, [*urls, healthy])
        self.assertEqual([warning["reasons"] for warning in result["warnings"]], [
            {"CONNECTION_ERROR": 2}, {"IMAGE_HOST_CIRCUIT_OPEN": 1},
        ])
        for item in read_state(config.state_path, config.data_dir)["items"].values():
            markdown = (config.data_dir / item["path"]).read_text(encoding="utf-8")
            if item["url"].endswith("/older"):
                self.assertIn(f"(<{older_broken}>)", markdown)
                self.assertIn(f"../assets/images/{item['item_id']}/2.png", markdown)
            else:
                for url in urls:
                    self.assertIn(f"(<{url}>)", markdown)

    def test_circuit_opens_only_for_the_failing_origin(self):
        config = self.config("https://example.test")
        broken = [f"https://broken.test:8443/{index}" for index in range(2)]
        skipped = "https://broken.test:8443/older.png"
        healthy = "https://broken.test/older.png"
        feed = article_feed("".join(f'<img src="{url}">' for url in broken),
                            older_html=f'<img src="{skipped}"><img src="{healthy}">')
        requested = []

        def open_image(request, timeout):
            requested.append(request.full_url)
            if request.full_url in broken:
                raise ConnectionRefusedError("模拟连接被拒绝")
            return image_response()

        result = sync(config, opener=SimpleNamespace(open=open_image), transport=lambda request, timeout: feed)
        self.assertEqual(result["status"], "ok", result)
        self.assertCountEqual(requested, [*broken, healthy])
        self.assertEqual([warning["reasons"] for warning in result["warnings"]], [
            {"CONNECTION_ERROR": 2}, {"IMAGE_HOST_CIRCUIT_OPEN": 1},
        ])
        older = next(item for item in read_state(config.state_path, config.data_dir)["items"].values()
                     if item["url"].endswith("/older"))
        markdown = (config.data_dir / older["path"]).read_text(encoding="utf-8")
        self.assertIn(f"(<{skipped}>)", markdown)
        self.assertIn(f"../assets/images/{older['item_id']}/2.png", markdown)
        self.assertNotIn(healthy, markdown)

    def test_refresh_images_backfills_existing_articles(self):
        config = self.config("https://example.test")
        url = "https://images.test/img-proxy/one"
        payload = article_feed(f'<img src="{url}" alt="图">').replace(b"content:encoded", b"description")
        requested_images = []

        def open_image(request, timeout):
            requested_images.append(request.full_url)
            return image_response()

        def invoke(*args):
            output = io.StringIO()
            offline_sync = partial(sync, opener=SimpleNamespace(open=open_image),
                                   transport=lambda request, timeout: payload)
            with patch.object(cli, "sync", side_effect=offline_sync), redirect_stdout(output):
                code = cli.main(("--home", str(config.home), "--data-dir", str(config.data_dir), "sync", "--json", *args))
            return code, json.loads(output.getvalue())

        def snapshot():
            return {path.relative_to(self.root): path.read_bytes() if path.is_file() else None
                    for path in self.root.rglob("*")}

        with patch.dict(os.environ, {"WECHAT_COLLECTOR_FEEDS": '{"测试": {"url": "https://example.test/rss"}}'}):
            code, result = invoke("--refresh-images")
            self.assertEqual((code, result["status"], result["code"]), (50, "invalid", "DOWNLOAD_IMAGES_DISABLED"))
            self.assertEqual(invoke()[0], 0)
            before, original = self.article(config)
            self.assertEqual(before["body_quality"], "summary_only")
            self.assertEqual(before["proxy_image_count"], 1)
            with patch.dict(os.environ, {"WECHAT_COLLECTOR_ASSETS_DOWNLOAD_IMAGES": "true"}):
                files = snapshot()
                payload = payload.replace(b"/article", b"/new")
                _, plan = invoke("--refresh-images", "--dry-run", "--limit", "1")
                self.assertEqual((plan["metrics"]["new"], plan["metrics"]["images_refreshed"]), (1, 0))

                payload = EMPTY_FEED
                code, plan = invoke("--refresh-images", "--dry-run", "--limit", "1")
                self.assertEqual((code, plan["status"], plan["metrics"]["images_refreshed"]), (0, "ok", 1))
                self.assertEqual([a for a in plan["artifacts"] if a["type"] == "article"],
                                 [{"type": "article", "path": before["path"], "planned": True}])
                self.assertEqual(snapshot(), files)
                self.assertEqual(requested_images, [])

                code, result = invoke("--refresh-images", "--limit", "1")
                self.assertEqual((code, result["status"], result["metrics"]["images_refreshed"]), (0, "ok", 1))
                self.assertTrue(result["metrics"]["state_committed"])
                after, markdown = self.article(config)
                relative = f"assets/images/{before['item_id']}/1.png"
                self.assertEqual(markdown, original.replace(url, f"../{relative}").replace(
                    "- proxy_image_count: 1", "- proxy_image_count: 0",
                ))
                self.assertEqual((config.data_dir / relative).read_bytes(), PNG)
                self.assertEqual((after["path"], after["body_quality"]), (before["path"], before["body_quality"]))
                self.assertEqual(after["proxy_image_count"], 0)
                self.assertEqual(after["body_digest"], hashlib.sha256(markdown.encode("utf-8")).hexdigest())
                self.assertEqual(list((config.profile_dir / "pending").glob("*.json")), [])

                code, result = invoke("--refresh-images")
                self.assertEqual((code, result["status"], result["metrics"]["images_refreshed"]), (0, "no_change", 0))
                self.assertEqual(self.article(config), (after, markdown))
                self.assertEqual(requested_images, [url])

    def test_refresh_recovers_written_markdown_without_fetching_the_image_again(self):
        config = self.config("https://example.test")
        url = "https://images.test/img-proxy/legacy"
        feed = article_feed(f'<img src="{url}">')
        disabled = replace(config, assets=replace(config.assets, download_images=False))
        self.assertEqual(sync(disabled, transport=lambda request, timeout: feed)["status"], "ok")
        before, markdown = self.article(config)
        path = config.data_dir / before["path"]
        inline = f'![]({url} "旧图")'
        markdown = markdown.replace(f"![](<{url}>)", inline) + f"\n~~~md\n{inline}\n~~~\n"
        path.write_text(markdown, encoding="utf-8")
        config = replace(config, feeds={})
        open_image = Mock(return_value=image_response())
        opener = SimpleNamespace(open=open_image)
        save_json = sync_service.write_json

        def fail_state_commit(target, data):
            if target == config.state_path:
                raise OSError("模拟状态提交中断")
            save_json(target, data)

        with patch.object(sync_service, "write_json", side_effect=fail_state_commit):
            self.assertEqual(sync(config, refresh_images=True, opener=opener)["code"], "COMMIT_BLOCKED")
        self.assertEqual(self.article(config)[0], before)
        self.assertEqual(list((config.profile_dir / "pending").glob("*.json"))[0].stem, before["item_id"])

        recovered = sync(config, refresh_images=True, opener=opener)
        self.assertEqual((recovered["status"], recovered["metrics"]["recovered"]), ("ok", 1))
        after, content = self.article(config)
        relative = f"../assets/images/{before['item_id']}/1.png"
        self.assertEqual(content, markdown.replace(url, relative, 1).replace(
            "- proxy_image_count: 1", "- proxy_image_count: 0",
        ))
        self.assertEqual(after["proxy_image_count"], 0)
        self.assertEqual(list((config.profile_dir / "pending").glob("*.json")), [])
        self.assertEqual(sync(config, refresh_images=True, opener=opener)["status"], "no_change")
        self.assertEqual(open_image.call_count, 1)

    def test_headerless_legacy_with_bom_keeps_no_bom_and_no_scaffold(self):
        config = replace(self.config("https://example.test"), feeds={})
        config.data_dir.mkdir()
        url = "https://images.test/img-proxy/legacy.png"
        markdown = f"# 原标题\n\n![](local.png)\n![]({url})\n"
        article = config.data_dir / "旧正文.md"
        article.write_bytes(markdown.replace("\n", "\r\n").encode("utf-8-sig"))
        ledger = render_ledger([{
            "title": "原标题", "url": "https://example.test/article", "account": "示例", "path": article.name,
            "published_at": "2026-01-02 08:00", "published_valid": True, "item_id": "example",
        }])
        (config.data_dir / LEDGER_NAME).write_text(ledger, encoding="utf-8")
        self.assertEqual(import_legacy(config)["status"], "ok")

        opener = SimpleNamespace(open=Mock(return_value=image_response()))
        output = io.StringIO()
        with patch.dict(os.environ, {"WECHAT_COLLECTOR_ASSETS_DOWNLOAD_IMAGES": "true"}), \
                patch.object(cli, "sync", side_effect=partial(sync, opener=opener)), redirect_stdout(output):
            code = cli.main(("--home", str(config.home), "--data-dir", str(config.data_dir), "sync",
                             "--refresh-images", "--json"))
        self.assertEqual(code, 0, output.getvalue())
        self.assertEqual(json.loads(output.getvalue())["metrics"]["images_refreshed"], 1)
        item, content = self.article(config)
        relative = f"assets/images/{item['item_id']}/2.png"
        self.assertNotIn("\ufeff", content)
        self.assertEqual(content.splitlines()[0], "# 原标题")
        self.assertEqual(article.read_bytes(), markdown.replace(url, relative).encode("utf-8"))
        self.assertEqual((config.data_dir / relative).read_bytes(), PNG)
        self.assertEqual((item["image_count"], item["proxy_image_count"]), (2, 0))

    def test_failed_images_keep_their_original_links_and_do_not_block_article(self):
        routes = {
            "/valid": (200, {"Content-Type": "image/png"}, PNG),
            "/bad-type": (200, {"Content-Type": "text/html"}, b"<html></html>"),
            "/too-large": (200, {"Content-Type": "image/png", "Content-Length": str(MAX_IMAGE_BYTES + 1)}, b""),
            "/img-proxy-error": (404, {}, b""),
        }
        with http_fixture(routes) as (url, _):
            routes["/rss"] = 200, {}, article_feed("".join(f'<img src="{url}{path}">' for path in routes))
            config = self.config(url)
            result = sync(config)
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["errors"], [])
        warning, = result["warnings"]
        self.assertEqual(warning["code"], "IMAGE_DOWNLOAD_FALLBACK")
        self.assertEqual(warning["count"], 3)
        self.assertEqual(warning["reasons"], {"IMAGE_TYPE_UNSUPPORTED": 1, "IMAGE_TOO_LARGE": 1, "HTTP_404": 1})
        item, markdown = self.article(config)
        self.assertEqual(item["proxy_image_count"], 1)
        self.assertIn(f"../assets/images/{item['item_id']}/1.png", markdown)
        for path in ("/bad-type", "/too-large", "/img-proxy-error"):
            self.assertIn(f"(<{url}{path}>)", markdown)
        self.assertEqual([path.name for path in (config.data_dir / "assets" / "images" / item["item_id"]).iterdir()], ["1.png"])

    def test_dry_run_and_disabled_images_do_not_request_assets(self):
        routes = {}
        with http_fixture(routes) as (url, requests):
            routes["/rss"] = 200, {}, article_feed(f'<img src="{url}/image">')
            config = self.config(url)
            self.assertEqual(sync(config, dry_run=True)["status"], "ok")
            self.assertFalse(config.data_dir.exists())
            config = replace(config, assets=replace(config.assets, download_images=False))
            self.assertEqual(sync(config)["status"], "ok")
            self.assertEqual(requests, ["/rss", "/rss"])
        self.assertFalse((config.data_dir / "assets").exists())
        self.assertIn(f"(<{url}/image>)", self.article(config)[1])
        metrics, warnings, _ = doctor(config)
        self.assertIs(metrics["download_images"], False)
        self.assertEqual(warnings, [])

    def test_private_image_is_skipped_under_restricted_network_policy(self):
        config = self.config("https://example.test")
        config = replace(config, network=replace(config.network, allow_private_network=False))
        url = "http://127.0.0.1/image.png"
        result = sync(config, transport=lambda request, timeout: article_feed(f'<img src="{url}">'))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["warnings"][0]["reasons"], {"PRIVATE_NETWORK_BLOCKED": 1})
        self.assertIn(f"(<{url}>)", self.article(config)[1])

    def test_all_private_feeds_return_the_network_policy_code_and_source_errors(self):
        config = self.config("http://127.0.0.1")
        config = replace(config, network=replace(config.network, allow_private_network=False), feeds={
            "本机": FeedConfig("http://127.0.0.1/rss"), "内网": FeedConfig("http://10.0.0.1/rss"),
        })
        result = sync(config)
        self.assertEqual(result["status"], "blocked", result)
        self.assertEqual(result["code"], "PRIVATE_NETWORK_BLOCKED")
        self.assertEqual(result["next"], {"action": "doctor"})
        self.assertCountEqual([(error["source"], error["code"]) for error in result["errors"]],
                              [(name, "PRIVATE_NETWORK_BLOCKED") for name in config.feeds])

    def test_interrupted_article_upgrade_preserves_images_of_the_committed_version(self):
        updated_image = PNG + b"updated"
        routes = {"/image": (200, {"Content-Type": "image/png"}, PNG)}
        with http_fixture(routes) as (url, _):
            feed = article_feed(f'<img src="{url}/image">')
            routes["/rss"] = 200, {}, feed.replace(b"content:encoded", b"description")
            config = self.config(url)
            self.assertEqual(sync(config)["status"], "ok")
            item, original = self.article(config)
            images = config.data_dir / "assets" / "images" / item["item_id"]
            self.assertEqual(item["body_quality"], "summary_only")
            routes["/rss"] = 200, {}, feed
            routes["/image"] = 200, {"Content-Type": "image/png"}, updated_image
            with patch.object(sync_service, "atomic_write_text", side_effect=OSError("模拟正文提交中断")):
                self.assertEqual(sync(config)["status"], "partial")
            self.assertEqual(self.article(config)[1], original)
            self.assertEqual((images / "1.png").read_bytes(), PNG)
            self.assertEqual(sync(config)["status"], "ok")
        item, markdown = self.article(config)
        self.assertEqual(item["body_quality"], "full")
        self.assertIn(f"../assets/images/{item['item_id']}/2.png", markdown)
        self.assertEqual((images / "2.png").read_bytes(), updated_image)


class HttpSafetyTests(unittest.TestCase):
    def test_redirect_hop_limit_counts_repeated_targets_and_rejects_non_http(self):
        routes = {f"/{i}": (302, {"Location": f"/{i + 1}"}, b"") for i in range(6)}
        routes["/6"] = 200, {}, EMPTY_FEED
        routes["/loop"] = 308, {"Location": "/loop"}, b""
        routes["/invalid"] = 301, {"Location": "file:///example"}, b""
        with http_fixture(routes) as (url, requests):
            network = NetworkConfig(max_retries=0)
            self.assertEqual(fetch_feed(f"{url}/1", network), [])
            self.assertEqual(requests, [f"/{i}" for i in range(1, 7)])
            for path, code, expected_count in (("/0", "REDIRECT_LIMIT", 6), ("/loop", "REDIRECT_LIMIT", 6),
                                               ("/invalid", "INVALID_REDIRECT", 1)):
                with self.subTest(path=path):
                    requests.clear()
                    with self.assertRaises(SourceError) as caught:
                        fetch_feed(url + path, network)
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(len(requests), expected_count)

    def test_private_destinations_are_denied_before_connection(self):
        network = NetworkConfig(allow_private_network=False, max_retries=0)
        for host in ("127.0.0.1", "10.0.0.1", "169.254.1.1", "[::1]", "[::ffff:127.0.0.1]", "[fe80::1]"):
            with self.subTest(host=host), self.assertRaises(SourceError) as caught:
                fetch_feed(f"http://{host}/rss", network)
            self.assertEqual(caught.exception.code, "PRIVATE_NETWORK_BLOCKED")
        answers = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, 80))
                   for ip in ("8.8.8.8", "192.168.1.1")]
        with patch.object(socket, "getaddrinfo", return_value=answers):
            with self.assertRaises(SourceError) as caught:
                fetch_feed("http://example.test/rss", network)
        self.assertEqual(caught.exception.code, "PRIVATE_NETWORK_BLOCKED")

    def test_private_redirect_target_is_checked_before_following(self):
        routes = {"/entry": (302, {"Location": "http://127.0.0.2/private"}, b"")}
        with http_fixture(routes) as (url, requests):
            entry = url + "/entry"
            public_addresses = rss_source._public_addresses

            def allow_fixture_only(target):
                if target == entry:
                    return socket.getaddrinfo("127.0.0.1", int(url.rsplit(":", 1)[1]), type=socket.SOCK_STREAM)
                return public_addresses(target)

            with patch.object(rss_source, "_public_addresses", side_effect=allow_fixture_only):
                with self.assertRaises(SourceError) as caught:
                    fetch_feed(entry, NetworkConfig(allow_private_network=False, max_retries=0))
            self.assertEqual(requests, ["/entry"])
            self.assertEqual(caught.exception.code, "PRIVATE_NETWORK_BLOCKED")
