from __future__ import annotations

import http.client
import ipaddress
import queue
import re
import socket
import string
import threading
import time
import xml.etree.ElementTree as XML
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import escape
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import AbstractHTTPHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import __version__
from .config import NetworkConfig, timezone_for, valid_http_url

ATOM = "{http://www.w3.org/2005/Atom}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
DC = "{http://purl.org/dc/elements/1.1/}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
MAX_FEED_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 5
_RETRYABLE = {429, 500, 502, 503, 504}


class SourceError(RuntimeError):
    def __init__(self, status: str, code: str, message: str, retry_after_seconds: int | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after_seconds = retry_after_seconds


class FeedParseError(SourceError):
    def __init__(self, message: str):
        super().__init__("source_error", "FEED_PARSE_ERROR", message)


@dataclass(frozen=True)
class FeedItem:
    title: str
    url: str
    account: str
    published_at: str
    published_valid: bool
    html: str
    summary_only: bool
    summary: str = ""


def _plain(node, tag: str) -> str:
    elem = node.find(tag)
    return "".join(elem.itertext()).strip() if elem is not None else ""


def _content(node, tag: str) -> str:
    elem = node.find(tag)
    if elem is None:
        return ""
    text = elem.text or ""
    if elem.get("type") == "text":
        text = escape(text)
    return (text + "".join(XML.tostring(child, encoding="unicode") for child in elem)).strip()


def _rss_html(node, tag: str) -> str:
    elem = node.find(tag)
    if elem is None:
        return ""
    return ((elem.text or "") + "".join(XML.tostring(child, encoding="unicode") for child in elem)).strip()


def _atom_html(node, tag: str) -> str:
    elem = node.find(tag)
    if elem is None:
        return ""
    if elem.get("type") == "xhtml":
        for child in elem.iter():
            if child is not elem:
                child.tag = child.tag.rsplit("}", 1)[-1]
    if elem.get("type", "text") == "text" and elem.get("type") is None:
        elem.set("type", "text")
    return _content(node, tag)


def _published(value: str, zone) -> tuple[str, bool]:
    try:
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            stamp = parsedate_to_datetime(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=zone)
        return stamp.astimezone(zone).replace(tzinfo=None).isoformat(sep=" ", timespec="minutes"), True
    except (ValueError, TypeError, IndexError, OverflowError):
        return "", False


def _absolute_url(base: str, link: str) -> str:
    if not link:
        return ""
    try:
        return urljoin(base, link)
    except ValueError:
        return ""


def parse_feed(payload: bytes | str, *, source_url: str = "", timezone_name: str = "Asia/Shanghai") -> list[FeedItem]:
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    if len(raw) > MAX_FEED_BYTES:
        raise FeedParseError("订阅 XML 超出大小上限")
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)\b", raw.replace(b"\0", b""), re.I):
        raise FeedParseError("订阅 XML 含有不支持的文档类型或实体定义")
    try:
        root = XML.fromstring(payload)
    except (XML.ParseError, LookupError, ValueError) as exc:
        raise FeedParseError("订阅 XML 无法解析：" + str(exc)) from exc
    zone = timezone_for(timezone_name)
    items = []
    root_base = _absolute_url(source_url, root.get(XML_BASE, "")) or source_url
    if root.tag == "rss":
        channel = root.find("channel")
        if channel is None:
            raise FeedParseError("RSS 缺少 channel")
        base = _absolute_url(root_base, channel.get(XML_BASE, "")) or root_base
        account = _plain(channel, "title")
        for node in channel.findall("item"):
            full = _rss_html(node, CONTENT + "encoded")
            summary = _rss_html(node, "description")
            link = _plain(node, "link")
            guid = node.find("guid")
            if not link and guid is not None and guid.get("isPermaLink", "true").lower() == "true":
                link = _plain(node, "guid")
            item_base = _absolute_url(base, node.get(XML_BASE, "")) or base
            stamp, valid = _published(_plain(node, "pubDate") or _plain(node, DC + "date"), zone)
            items.append(FeedItem(
                _plain(node, "title"), _absolute_url(item_base, link),
                _plain(node, "author") or _plain(node, DC + "creator") or account,
                stamp, valid, full or summary, not bool(full), summary,
            ))
    elif root.tag == ATOM + "feed":
        account = _plain(root, ATOM + "title")
        for node in root.findall(ATOM + "entry"):
            item_base = _absolute_url(root_base, node.get(XML_BASE, "")) or root_base
            links = [link for link in node.findall(ATOM + "link") if link.get("rel", "alternate") == "alternate"]
            link = ""
            for element in links:
                local_base = _absolute_url(item_base, element.get(XML_BASE, "")) or item_base
                link = _absolute_url(local_base, element.get("href", ""))
                if link:
                    break
            if not link:
                atom_id = _plain(node, ATOM + "id")
                if atom_id.startswith(("https://", "http://")):
                    link = atom_id
            full = _atom_html(node, ATOM + "content")
            summary = _atom_html(node, ATOM + "summary")
            stamp, valid = _published(_plain(node, ATOM + "published") or _plain(node, ATOM + "updated"), zone)
            items.append(FeedItem(
                _plain(node, ATOM + "title"), link,
                _plain(node, ATOM + "author/" + ATOM + "name") or account,
                stamp, valid, full or summary, not bool(full), summary,
            ))
    else:
        raise FeedParseError("仅支持 RSS 2.0 和 Atom 1.0")
    return sorted(items, key=lambda item: item.published_at if item.published_valid else "", reverse=True)


class LimitedRedirectHandler(HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        location = headers.get("Location") or headers.get("URI")
        if not location:
            return None
        try:
            count = getattr(req, "redirect_count", 0)
            if count >= MAX_REDIRECTS:
                raise SourceError("source_error", "REDIRECT_LIMIT", f"HTTP 重定向超过 {MAX_REDIRECTS} 次")
            try:
                url = urljoin(req.full_url, quote(location, safe=string.punctuation, encoding="iso-8859-1"))
            except ValueError as exc:
                raise SourceError("source_error", "INVALID_REDIRECT", "HTTP 重定向目标无效") from exc
            if not valid_http_url(url) or urlsplit(url).username is not None:
                raise SourceError("source_error", "INVALID_REDIRECT", "HTTP 重定向目标无效")
            # Older Python 3.9 releases recognize only 307 for method-preserving redirects.
            redirected = self.redirect_request(req, fp, 307 if code == 308 else code, msg, headers, url)
            redirected.remove_header("Proxy-authorization")
            redirected.redirect_count = count + 1
        finally:
            fp.close()
        return self.parent.open(redirected, timeout=req.timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _check_public_ip(ip):
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast:
        raise SourceError("source_error", "PRIVATE_NETWORK_BLOCKED", "已禁止访问私有网络或其他非公网地址")


def _public_addresses(url):
    parts = urlsplit(url)
    try:
        literal = ipaddress.ip_address(parts.hostname)
    except ValueError:
        pass
    else:
        _check_public_ip(literal)
    port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
    addresses = socket.getaddrinfo(parts.hostname, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    for _, _, _, _, address in addresses:
        _check_public_ip(ipaddress.ip_address(address[0]))
    return addresses


class PublicNetworkHandler(AbstractHTTPHandler):
    # Run after proxy selection and before the standard HTTP(S) handlers.
    handler_order = 400

    def _open(self, request, connection_type):
        addresses = _public_addresses(request.full_url)
        if request.has_proxy() or request._tunnel_host:
            return self.do_open(connection_type, request)

        def connect(_, timeout, source_address):
            last_error = OSError("目标没有可连接的公网地址")
            for family, kind, proto, _, address in addresses:
                connection = socket.socket(family, kind, proto)
                try:
                    connection.settimeout(timeout)
                    if source_address:
                        connection.bind(source_address)
                    connection.connect(address)
                    return connection
                except OSError as exc:
                    connection.close()
                    last_error = exc
            raise last_error

        def connection_factory(host, **kwargs):
            connection = connection_type(host, **kwargs)
            # Preserve the original hostname for Host and TLS, without resolving it twice.
            connection._create_connection = connect
            return connection

        return self.do_open(connection_factory, request)

    def http_open(self, request):
        return self._open(request, http.client.HTTPConnection)

    def https_open(self, request):
        return self._open(request, http.client.HTTPSConnection)


def make_opener(network: NetworkConfig):
    handlers = [LimitedRedirectHandler()]
    if not network.allow_private_network:
        handlers.append(PublicNetworkHandler())
    if network.proxy_mode == "direct":
        handlers.append(ProxyHandler({}))
    if network.proxy_mode == "custom":
        handlers.append(ProxyHandler(dict.fromkeys(("http", "https"), network.proxy_url)))
    return build_opener(*handlers)


def _retry_after(value: str | None) -> int | None:
    if not value:
        return None
    try:
        value = value.strip()
        if re.fullmatch(r"\d{1,12}", value):
            return int(value)
        when = parsedate_to_datetime(value)
        return max(0, int((when - datetime.now(timezone.utc)).total_seconds() + 0.999))
    except (ValueError, TypeError, IndexError, OverflowError):
        return None


def _http_error(exc: HTTPError) -> tuple[SourceError, bool]:
    code = exc.code
    if code in (401, 403):
        return SourceError("auth_required", "HTTP_" + str(code), "订阅源拒绝认证（HTTP " + str(code) + "）"), False
    if code == 429:
        wait = _retry_after(exc.headers.get("Retry-After")) if exc.headers is not None else None
        return SourceError("rate_limited", "HTTP_429", "订阅源限频（HTTP 429）", wait), True
    return SourceError("source_error", "HTTP_" + str(code), "订阅源返回 HTTP " + str(code)), code in _RETRYABLE


def _retryable_connection(exc: BaseException) -> bool:
    if isinstance(exc, URLError):
        exc = exc.reason
    return isinstance(exc, (TimeoutError, OSError, http.client.IncompleteRead, http.client.RemoteDisconnected))


def _open_with_deadline(open_request, request: Request, timeout: float, read_response):
    """Bound the caller's wait even during DNS, redirects, or incremental reads."""
    result = queue.Queue(maxsize=1)

    def fetch():
        try:
            with open_request(request, timeout=timeout) as response:
                payload = read_response(response)
        except Exception as exc:
            result.put((None, exc))
        else:
            result.put((payload, None))

    threading.Thread(target=fetch, daemon=True).start()
    try:
        payload, error = result.get(timeout=timeout)
    except queue.Empty as exc:
        raise TimeoutError("订阅源请求超时") from exc
    if error is not None:
        raise error
    return payload


def fetch_http(
    url: str, network: NetworkConfig, *, accept: str, read_response,
    opener=None, transport=None, clock=time.monotonic, sleep=time.sleep, deadline=None,
    max_retries: int | None = None,
):
    if not valid_http_url(url):
        raise SourceError("source_error", "INVALID_URL", "请求地址必须是有效的 HTTP(S) URL")
    if transport is None:
        opener = opener if opener is not None else make_opener(network)
    headers = {
        "User-Agent": f"wechat-collector/{__version__}",
        "Accept": accept,
    }
    request_deadline = clock() + network.total_budget_sec
    deadline = request_deadline if deadline is None else min(request_deadline, deadline)
    max_retries = network.max_retries if max_retries is None else max_retries
    budget_error = SourceError("source_error", "SOURCE_BUDGET_EXCEEDED", "请求用尽时间预算")
    for attempt in range(max_retries + 1):
        remaining = deadline - clock()
        if remaining <= 0:
            raise budget_error
        timeout = min(network.timeout_sec, remaining, threading.TIMEOUT_MAX - 1)
        request = Request(url, headers=headers)
        try:
            if transport is None:
                payload = _open_with_deadline(opener.open, request, timeout, read_response)
            else:
                payload = transport(request, timeout=timeout)
            if clock() >= deadline:
                raise budget_error
            return payload
        except HTTPError as exc:
            last_error, retry = _http_error(exc)
            exc.close()
        except (OSError, http.client.HTTPException) as exc:
            if clock() >= deadline:
                raise budget_error from exc
            retry = _retryable_connection(exc)
            last_error = SourceError("source_error", "CONNECTION_ERROR", "订阅源连接失败：" + str(exc))

        if not retry or attempt == max_retries:
            raise last_error
        wait = last_error.retry_after_seconds
        if wait is None:
            wait = min(0.5 * (2 ** attempt), 4.0)
        if wait >= deadline - clock():
            raise last_error
        if wait:
            sleep(wait)
    raise budget_error


def fetch_feed(
    url: str, network: NetworkConfig, *, timezone_name: str = "Asia/Shanghai",
    opener=None, transport=None, clock=time.monotonic, sleep=time.sleep,
) -> list[FeedItem]:
    payload = fetch_http(
        url, network, accept="application/rss+xml, application/atom+xml, application/xml, text/xml",
        read_response=lambda response: response.read(MAX_FEED_BYTES + 1),
        opener=opener, transport=transport, clock=clock, sleep=sleep,
    )
    return parse_feed(payload, source_url=url, timezone_name=timezone_name)
