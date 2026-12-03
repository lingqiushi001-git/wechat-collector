from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import quote, urljoin

from .config import valid_http_url

_IGNORED = {"script", "style", "noscript", "iframe"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_HEADINGS = {f"h{level}" for level in range(1, 7)}
_BLOCK = _HEADINGS | {"article", "aside", "blockquote", "div", "figure", "hr", "li", "ol", "p", "pre", "section", "table", "ul"}
_DATETIME = r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?"
_NAME = r"[\w·\-]{1,24}"
_SIGNATURE = re.compile(
    r"(?:(?:原创\s+)?(?:(?:作者|来源|公众号)\s*[:：]\s*)?"
    + _NAME + r"\s+(?:" + _NAME + r"\s+)?" + _DATETIME
    + r"|原创\s+(?:(?:作者|公众号)\s*[:：]\s*)?" + _NAME
    + r"|" + _DATETIME + r")"
)


@dataclass(frozen=True)
class ConversionResult:
    markdown: str
    char_count: int
    body_quality: str
    image_count: int
    proxy_image_count: int
    image_urls: tuple[str, ...] = ()


@dataclass
class Node:
    tag: str = ""
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)


class ArticleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.ignored = []

    def handle_starttag(self, tag, attrs):
        if tag in _IGNORED:
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag in _BLOCK and self.stack[-1].tag == "p":
            self.stack.pop()
        if tag == "li":
            for node in reversed(self.stack[1:]):
                if node.tag in ("ol", "ul"):
                    break
                if node.tag == "li":
                    self.handle_endtag("li")
                    break
        node = Node(tag, dict(attrs))
        self.stack[-1].children.append(node)
        if tag not in _VOID:
            if len(self.stack) >= 120:
                raise ValueError("文章 HTML 嵌套层数超出上限")
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.ignored:
            if tag in self.ignored:
                while self.ignored.pop() != tag:
                    pass
            return
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if not self.ignored:
            self.stack[-1].children.append(data)


def _visible(node) -> str:
    if isinstance(node, str):
        return node
    if node.tag == "br":
        return "\n"
    return "".join(_visible(child) for child in node.children)


def _first_tag(node: Node, tag: str):
    for child in node.children:
        if isinstance(child, Node):
            if child.tag == tag:
                return node, child
            found = _first_tag(child, tag)
            if found is not None:
                return found
    return None


def _drop_signature(root: Node) -> None:
    found = _first_tag(root, "p")
    if found:
        parent, paragraph = found
        text = " ".join(_visible(paragraph).split())
        if len(text) <= 80 and _SIGNATURE.fullmatch(text) and not _first_tag(paragraph, "img"):
            parent.children.remove(paragraph)


def _fence(text: str) -> str:
    longest = max((len(match[0]) for match in re.finditer(r"\x60+", text)), default=0)
    return chr(96) * max(3, longest + 1)


class MarkdownRenderer:
    def __init__(self, base_url: str, image_url=None):
        self.base_url = base_url
        self.image_url = image_url
        self.image_urls = []
        self.proxy_image_count = 0

    def url(self, value: str) -> str:
        value = value.strip()
        if not value:
            return ""
        try:
            result = urljoin(self.base_url, value)
        except ValueError:
            return ""
        return quote(result, safe="%:/?#[]@!$&'()*+,;=~-._") if valid_http_url(result) else ""

    def blocks(self, children) -> str:
        parts = []
        inline = []
        for child in children:
            if isinstance(child, Node) and child.tag in _BLOCK:
                self.flush(parts, inline)
                value = self.render(child)
                if value:
                    parts.append(value)
            else:
                inline.append(self.render(child))
        self.flush(parts, inline)
        return "\n\n".join(parts)

    @staticmethod
    def flush(parts, inline):
        piece = "".join(inline).strip()
        if piece:
            parts.append(piece)
        inline.clear()

    def inline(self, children) -> str:
        return "".join(self.render(child) for child in children)

    def list_items(self, node: Node) -> str:
        ordered = node.tag == "ol"
        start = node.attrs.get("start") or "1"
        number = int(start) if re.fullmatch(r"\d{1,8}", start) else 1
        lines = []
        for item in node.children:
            if not isinstance(item, Node) or item.tag != "li":
                continue
            marker = f"{number}. " if ordered else "- "
            nested = []
            paragraph = []
            for child in item.children:
                if isinstance(child, Node) and child.tag in ("ol", "ul"):
                    paragraph.append(("\n", self.list_items(child)))
                elif isinstance(child, Node) and child.tag in _BLOCK:
                    paragraph.append(("\n\n", self.render(child)))
                else:
                    paragraph.append(("", self.render(child)))
            for separator, piece in paragraph:
                if piece:
                    nested.append((separator if nested else "", piece))
            text = "".join(separator + piece for separator, piece in nested).strip(" \n")
            first, _, remainder = text.partition("\n")
            lines.append((marker + first).rstrip())
            if remainder:
                lines.extend(" " * len(marker) + line if line else "" for line in remainder.split("\n"))
            number += 1
        return "\n".join(lines)

    def render(self, node) -> str:
        if isinstance(node, str):
            return re.sub(r"\s+", " ", node).replace("<", "&lt;").replace(">", "&gt;")
        tag = node.tag
        if tag == "br":
            return "  \n"
        if tag == "hr":
            return "---"
        if tag == "img":
            url = self.url(node.attrs.get("data-src") or "") or self.url(node.attrs.get("src") or "")
            if not url:
                return ""
            self.image_urls.append(url)
            if self.image_url is not None:
                url = self.image_url(url, len(self.image_urls))
            self.proxy_image_count += "img-proxy" in url.casefold()
            alt = re.sub(r"\s+", " ", node.attrs.get("alt") or "").replace("[", r"\[").replace("]", r"\]")
            return f"![{alt}](<{url}>)"
        if tag == "pre":
            text = _visible(node).replace("\r\n", "\n").replace("\r", "\n")
            fence = _fence(text)
            return fence + "\n" + text + ("" if text.endswith("\n") else "\n") + fence
        if tag == "code":
            text = _visible(node)
            longest = max((len(match[0]) for match in re.finditer(r"\x60+", text)), default=0)
            fence = chr(96) * (longest + 1)
            pad = " " if text.startswith((chr(96), " ")) or text.endswith((chr(96), " ")) else ""
            return fence + pad + text + pad + fence if text else ""
        if tag in ("ol", "ul"):
            return self.list_items(node)
        if tag == "blockquote":
            text = self.blocks(node.children)
            return "\n".join("> " + line if line else ">" for line in text.split("\n")) if text else ""
        if tag in _BLOCK - _HEADINGS:
            return self.blocks(node.children)
        text = self.inline(node.children)
        if tag in _HEADINGS:
            return "#" * int(tag[1]) + " " + text.strip() if text.strip() else ""
        if tag == "a":
            url = self.url(node.attrs.get("href") or "")
            if url:
                label = text.strip().replace("[", r"\[").replace("]", r"\]")
                return f"[{label or url}](<{url}>)"
        if text.strip() and tag in ("strong", "b", "em", "i", "del", "s"):
            marker = {"strong": "**", "b": "**", "em": "*", "i": "*", "del": "~~", "s": "~~"}[tag]
            return text[:len(text) - len(text.lstrip())] + marker + text.strip() + marker + text[len(text.rstrip()):]
        return text


def convert_html(html: str, *, summary_only: bool = False, base_url: str = "", image_url=None) -> ConversionResult:
    parser = ArticleParser()
    parser.feed(html)
    parser.close()
    _drop_signature(parser.root)
    renderer = MarkdownRenderer(base_url, image_url)
    markdown = renderer.blocks(parser.root.children).strip()
    count = len(re.sub(r"\s", "", _visible(parser.root)))
    quality = "empty"
    if markdown and (count or renderer.image_urls):
        quality = "summary_only" if summary_only else "full"
    else:
        markdown = ""
    return ConversionResult(markdown, count, quality, len(renderer.image_urls), renderer.proxy_image_count,
                            tuple(renderer.image_urls))
