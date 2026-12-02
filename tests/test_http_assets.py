from __future__ import annotations

import base64
import http.client
import os
import socket
import tempfile
import threading
import unittest
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from wechat_collector import rss_source, sync_service
from wechat_collector.config import NetworkConfig, load_config
from wechat_collector.doctor import doctor
from wechat_collector.image_assets import MAX_IMAGE_BYTES
from wechat_collector.rss_source import SourceError, fetch_feed
from wechat_collector.state import read_state
from wechat_collector.sync_service import sync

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


def article_feed(html):
    return (
        '<rss xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>测试公众号</title>'
        '<item><title>文章</title><link>https://example.test/article</link>'
        f'<content:encoded><![CDATA[<p>正文</p>{html}]]></content:encoded></item></channel></rss>'
    ).encode("utf-8")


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
            self.assertEqual(requests, ["/rss", "/img-proxy", "/image", "/second.png"])
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["warnings"], [])
        item, markdown = self.article(config)
        for index in (1, 2):
            relative = f"assets/images/{item['item_id']}/{index}.png"
            self.assertEqual((config.data_dir / relative).read_bytes(), PNG)
            self.assertIn(f"(<../{relative}>)", markdown)
        self.assertEqual((item["image_count"], item["proxy_image_count"]), (2, 0))
        self.assertIs(doctor(config)[0]["download_images"], True)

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
            config = replace(config, download_images=False)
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
