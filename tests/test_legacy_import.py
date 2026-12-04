from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

from wechat_collector import cli
from wechat_collector.config import load_config
from wechat_collector.ledger import LEDGER_NAME, parse_legacy_ledger
from wechat_collector.state import read_state
from wechat_collector.sync_service import import_legacy, sync

ROOT = Path(__file__).resolve().parents[1]
LEGACY = ROOT.parent / "交付物"
LEDGER_HEADER = "| 序号 | 标题 | 链接 | 公众号 | 发布时间 | 文档路径 |\n| --- | --- | --- | --- | --- | --- |\n"


def digest_files(directory: Path) -> dict:
    return {path.relative_to(directory).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in directory.rglob("*.md")}


def write_sample_archive(directory: Path, account: str) -> None:
    directory.mkdir()
    rows = []
    for number in range(1, 21):
        title = f"示例文章 {number}"
        path = f"正文 {number}.md"
        url = f"https://example.test/article/{number}"
        rows.append(f"| {number} | {title} | {url} | {account} | 2026-11-29 09:00 | {path} |\n")
        image_count = 5 if number <= 4 else 4
        images = "\n".join(f"![](https://example.test/img-proxy/{number}/{image})" for image in range(image_count))
        (directory / path).write_text(
            f"# {title}\n- image_count: {image_count}\n- proxy_image_count: {image_count}\n\n---\n\n{images}\n",
            encoding="utf-8",
        )
    (directory / LEDGER_NAME).write_text(LEDGER_HEADER + "".join(rows), encoding="utf-8")


class LegacyTests(unittest.TestCase):
    def test_import_ignores_images_inside_fences_and_inline_code(self):
        with tempfile.TemporaryDirectory() as name, patch.dict(os.environ, {}, clear=True):
            root = Path(name)
            data_dir = root / "归档"
            data_dir.mkdir()
            (data_dir / LEDGER_NAME).write_text(
                LEDGER_HEADER + "| 1 | 示例 | https://example.test/article | 示例 | 2026-11-29 09:00 | 正文.md |\n",
                encoding="utf-8",
            )
            code_image = "![](https://example.test/img-proxy/code.png)"
            (data_dir / "正文.md").write_text(
                "# 示例\n- image_count: 1\n- proxy_image_count: 1\n\n---\n\n"
                f"未闭合的反引号 `\n\n```md\n`\n{code_image}\n```~\n{code_image}\n````\n\n"
                f"~~~md\n{code_image}\n~~~\n\n"
                f"行内示例 ``{code_image} ` ``。\n\n"
                "![图](<https://example.test/img-proxy/real.png>)\n",
                encoding="utf-8",
            )
            config = load_config(home=root / "home", data_dir=data_dir, settings={})
            result = import_legacy(config)
            self.assertEqual(result["status"], "ok", result)
            self.assertEqual((result["metrics"]["image_count"], result["metrics"]["proxy_image_count"]), (1, 1))
            item, = read_state(config.state_path, config.data_dir)["items"].values()
            self.assertEqual((item["image_count"], item["proxy_image_count"]), (1, 1))

    def test_archive_roundtrip_is_read_only_and_idempotent(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as name, patch.dict(os.environ, {}, clear=True):
            root = Path(name)
            source = LEGACY
            account = "猫笔刀"
            if not source.is_dir():
                source = root / "样本旧归档"
                account = "示例公众号"
                write_sample_archive(source, account)
            self.assertTrue((source / LEDGER_NAME).is_file(), "缺少旧台账")
            original = digest_files(source)
            self.assertEqual(len(original), 21)
            home = root / "local"
            data_dir = root / "副本"
            shutil.copytree(source, data_dir)
            args = ("--home", str(home), "--data-dir", str(data_dir), "import-legacy", "--json")

            def invoke():
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    code = cli.main(args)
                self.assertEqual(code, 0, output.getvalue())
                return json.loads(output.getvalue())

            first = invoke()
            self.assertEqual(first["metrics"]["new"], 20)
            self.assertEqual(first["metrics"]["proxy_image_count"], 84)
            self.assertEqual(invoke()["metrics"]["new"], 0)
            config = load_config(home=home, data_dir=data_dir, settings={"feeds": {
                account: {"url": "https://example.test/legacy-feed"},
            }})
            state = read_state(config.state_path, data_dir)
            items = state["items"]
            self.assertEqual(len(set(items)), 20)
            paths = {item["path"] for item in items.values()}
            self.assertEqual(len(paths), 20)
            self.assertTrue(all((data_dir / path).is_file() for path in paths))
            rows = (
                "<item><title>" + escape(item["title"]) + "</title><link>"
                + escape(item["url"]) + "</link><pubDate>" + item["published_at"].replace(" ", "T")
                + ":00+08:00</pubDate><description>仅提供摘要</description></item>"
                for item in items.values()
            )
            payload = (f"<rss version='2.0'><channel><title>{escape(account)}</title>"
                       + "".join(rows) + "</channel></rss>").encode("utf-8")
            report = sync(config, transport=lambda request, timeout: payload)
            self.assertEqual(report["status"], "no_change", report)
            self.assertEqual((report["metrics"]["new"], report["metrics"]["duplicates"]), (0, 20))
            self.assertEqual({item["path"] for item in read_state(config.state_path, data_dir)["items"].values()}, paths)
            self.assertEqual(digest_files(data_dir), original)
            self.assertEqual(digest_files(source), original)

    def test_bom_crlf_and_strict_rows_and_metadata(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as name:
            root = Path(name)
            body = root / "正文.md"
            rows = (
                r"| 1 | 带\|分隔符 | https://example.test/good | 示例 | 2026-11-29 09:00 | 正文.md |" + "\n"
                "| 2 | 缺列 | 示例 |\n"
                "| 3 | 目录逃逸 | https://example.test/outside | 示例 | 2026-11-29 09:00 | ../外部.md |\n"
                "| 4 | 坏链接 | javascript:alert(1) | 示例 | 2026-11-29 09:00 | 正文.md |\n"
                "| 5 | 缺正文 | https://example.test/missing | 示例 | 2026-11-29 09:00 | 不存在.md |\n"
            )
            ledger = root / LEDGER_NAME
            ledger.write_bytes((LEDGER_HEADER + rows).replace("\n", "\r\n").encode("utf-8-sig"))
            source = "# 正文\r\n- image_count: 1\r\n- proxy_image_count: 1\r\n\r\n---\r\n\r\n![](https://example.test/img-proxy/one)\r\n"
            body.write_bytes(source.encode("utf-8-sig"))
            result = parse_legacy_ledger(ledger, root)
            self.assertEqual(len(result.items), 1)
            self.assertEqual(next(iter(result.items.values()))["title"], "带|分隔符")
            self.assertEqual(len(result.errors), 4)
            body.write_bytes(source.replace("proxy_image_count: 1", "proxy_image_count: 2").encode("utf-8-sig"))
            result = parse_legacy_ledger(ledger, root)
            self.assertFalse(result.items)
            self.assertIn("proxy_image_count", result.errors[0]["message"])
