from __future__ import annotations

import unittest
from pathlib import Path

from wechat_collector.converter import convert_html
from wechat_collector.rss_source import parse_feed

FIXTURE = Path(__file__).resolve().parents[1] / "contracts" / "collector" / "v1" / "fixtures" / "sample_rss.xml"


class ConverterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.items = {item.title: item for item in parse_feed(FIXTURE.read_bytes())}

    def convert(self, title):
        item = self.items[title]
        return convert_html(item.html, base_url=item.url, summary_only=item.summary_only)

    def test_removes_only_signatures(self):
        self.assertEqual(self.convert("署名文章").markdown, "保留这段可读正文。")
        self.assertTrue(self.convert("原创讨论").markdown.startswith("原创是这篇文章讨论的主题"))
        self.assertEqual(convert_html("<p>原创<br>测试号</p><p>正文</p>").markdown, "正文")
        short = "原创 带来什么变化？"
        self.assertEqual(convert_html(f"<p>{short}</p>").markdown, short)

    def test_lazy_images_and_proxy_count(self):
        result = self.convert("懒加载图")
        self.assertEqual((result.image_count, result.proxy_image_count), (2, 1))
        self.assertIn("https://example.test/img-proxy/one", result.markdown)
        self.assertNotIn("placeholder", result.markdown)
        self.assertEqual(convert_html("<img><a>文字</a>", base_url="https://example.test/").image_count, 0)
        self.assertIn("https://example.test/img-proxy/relative", convert_html(
            '<img src="/img-proxy/relative">', base_url="https://example.test/a",
        ).markdown)

    def test_structure_hard_breaks_and_code_whitespace(self):
        markdown = self.convert("排版示例").markdown
        for fragment in ("## 标题", "第一行  \n第二行", "1. 外层\n   - 内层\n2. 另一项", "> 引用",
                         "def hello():\n    return 1\n\n    # 缩进保留"):
            self.assertIn(fragment, markdown)
        self.assertNotIn("DO_NOT_KEEP", markdown)

    def test_empty_and_summary(self):
        empty = convert_html("<p> &nbsp; <br></p><script>文本</script><iframe><p>文本</p></iframe>")
        self.assertEqual((empty.markdown, empty.body_quality, empty.char_count), ("", "empty", 0))
        result = self.convert("摘要 | 专题")
        self.assertEqual(result.body_quality, "summary_only")
        self.assertGreater(result.char_count, 0)

    def test_unclosed_blocks_and_unsafe_urls(self):
        html = '<p>第一段<p>第二段<a href="javascript:alert(1)">链接</a><img src="data:text/html,unsafe">'
        actual = convert_html(html, base_url="https://example.test")
        self.assertEqual(actual.markdown, "第一段\n\n第二段链接")
        self.assertEqual(actual.image_count, 0)
