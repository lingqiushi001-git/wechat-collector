from __future__ import annotations

import json
import math
import os
import re
import stat
from dataclasses import dataclass, replace
from datetime import timedelta, timezone
from pathlib import Path
from urllib.parse import unquote_plus, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ENV_PREFIX = "WECHAT_COLLECTOR_"
DEFAULT_PROFILE = "default"
DEFAULT_TIMEZONE = "Asia/Shanghai"
_SENSITIVE = r"(?:access[_-]?token|refresh[_-]?token|token|api[_-]?key|lic[_-]?key|key|client[_-]?secre[t]|secre[t]|password|passwd|authorization|cookie|auth|signature)"
_PRIVATE_PATH = re.compile(
    r"""(?i)(?:(?<!\w)/(?:Users|home)/|[a-z]:[\\/]+Users[\\/]+)[^<>"'\r\n|,;]+"""
)
_QUERY_VALUE = re.compile(r"""([?&;])([^=?&#;\s"'<>]+)=[^&#;\s"'<>]*""")
_SENSITIVE_NAME = re.compile(_SENSITIVE, re.I)
_USER_INFO = re.compile(r"(https?://)[^/@\s]+@", re.I)
_HEADER_VALUE = re.compile(
    r"""(\b(?:authorization|cookie|set-cookie)[ \t]*:[ \t]*)(?![ \t]*\[REDACTED\])[^\r\n]*""",
    re.I,
)
_ASSIGNMENT = re.compile(
    r"""(?<![\w?&;])((?:[A-Z][A-Z0-9_]*_[A-Z0-9_]+|"""
    + _SENSITIVE + r""")["']?[ \t]*[=:][ \t]*)(?![ \t]*\[REDACTED\])"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|(?:(?:Bearer|Basic)[ \t]+)?[^\s,;&"'<>]+)""",
    re.I,
)


class ConfigError(ValueError):
    pass


def redact_text(text: str) -> str:
    def redact_query(match):
        if _SENSITIVE_NAME.fullmatch(unquote_plus(match[2])):
            return f"{match[1]}{match[2]}=[REDACTED]"
        return match[0]

    text = _USER_INFO.sub(r"\1[REDACTED]@", text)
    text = _QUERY_VALUE.sub(redact_query, text)
    text = _HEADER_VALUE.sub(r"\1[REDACTED]", text)
    text = _PRIVATE_PATH.sub("[REDACTED_PATH]", text)
    return _ASSIGNMENT.sub(r"\1[REDACTED]", text)


def redact_data(value):
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            redact_text(key): "[REDACTED]" if _SENSITIVE_NAME.fullmatch(key) else redact_data(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact_data(item) for item in value]
    return value


def default_home_dir() -> Path:
    if os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local) / "wechat-collector"
        return Path(os.environ.get("USERPROFILE") or Path.home()) / ".wechat-collector"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "wechat-collector"


def validate_profile(profile: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", profile, flags=re.ASCII):
        raise ConfigError("profile 只允许字母、数字、下划线与连字符")
    if re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", profile):
        raise ConfigError("profile 使用了系统保留名称")
    return profile


def timezone_for(name: str):
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        if name == DEFAULT_TIMEZONE:
            return timezone(timedelta(hours=8), DEFAULT_TIMEZONE)
        if name == "UTC":
            return timezone.utc
        raise ConfigError("timezone 不可用") from exc


def valid_http_url(url: str) -> bool:
    try:
        if not isinstance(url, str) or re.search(r"[\s\x00-\x1f\x7f<>\\]", url):
            return False
        parts = urlsplit(url)
        _ = parts.port
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def is_placeholder(path: Path) -> bool:
    """Inspect offline flags without reading file data."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return False
    mac_dataless = getattr(stat, "SF_DATALESS", 0x40000000)
    windows_offline_flags = 0x1000 | 0x40000 | 0x400000
    return bool(getattr(info, "st_flags", 0) & mac_dataless
                or getattr(info, "st_file_attributes", 0) & windows_offline_flags)


def check_local_path(path: Path) -> None:
    if any(is_placeholder(part) for part in reversed((path, *path.parents))):
        raise ConfigError("目录或文件尚未下载到本机")


def _yaml_scalar(text: str):
    text = text.strip()
    if text[0] == '"':
        value, end = json.JSONDecoder().raw_decode(text)
        remainder = text[end:].strip()
        if remainder and not remainder.startswith("#"):
            raise ConfigError("YAML 引号后有无效内容")
        return value
    if text[0] == "'":
        match = re.fullmatch(r"'((?:[^']|'')*)'\s*(?:#.*)?", text)
        if not match:
            raise ConfigError("YAML 单引号未闭合")
        return match[1].replace("''", "'")
    text = re.split(r"\s+#", text, maxsplit=1)[0].rstrip()
    if text in ("true", "false", "null", "{}"):
        return json.loads(text)
    if re.fullmatch(r"-?\d+(?:\.\d+)?", text):
        return float(text) if "." in text else int(text)
    if text.startswith(("[", "{", "&", "*", "!", "|", ">", "- ")):
        raise ConfigError("YAML 仅支持简单映射与标量")
    return text


def parse_simple_yaml(text: str) -> dict:
    result = {}
    frames = [(-1, result)]
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        match = re.fullmatch(
            r"""(?P<key>"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^:#\t]+?):(?:[ \t]+(?P<value>.*))?""",
            line[indent:],
        )
        if not match or "\t" in line[:indent + 1] or indent % 2:
            raise ConfigError(f"YAML 第 {number} 行格式无效（使用两空格缩进）")
        key = _yaml_scalar(match["key"].strip()) if match["key"].lstrip().startswith(("'", '"')) else match["key"].strip()
        while frames[-1][0] >= indent:
            frames.pop()
        previous, parent = frames[-1]
        if not key or indent != (previous + 2 if previous >= 0 else 0) or key in parent:
            raise ConfigError(f"YAML 第 {number} 行缩进或键无效")
        value = (match["value"] or "").strip()
        if not value or value.startswith("#"):
            parent[key] = {}
            frames.append((indent, parent[key]))
        else:
            parent[key] = _yaml_scalar(value)
    return result


def read_profile_settings(profile_dir: Path) -> dict:
    json_path = profile_dir / "config.json"
    yaml_path = profile_dir / "config.yaml"
    try:
        check_local_path(json_path)
        if json_path.exists():
            result = json.loads(json_path.read_text(encoding="utf-8-sig"))
        else:
            check_local_path(yaml_path)
            if not yaml_path.exists():
                return {}
            result = parse_simple_yaml(yaml_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ConfigError("无法读取 profile 配置：" + str(exc)) from exc
    if not isinstance(result, dict):
        raise ConfigError("profile 配置必须是对象")
    return result


@dataclass(frozen=True)
class NetworkConfig:
    proxy_mode: str = "direct"
    proxy_url: str = ""
    timeout_sec: float = 10.0
    total_budget_sec: float = 30.0
    max_retries: int = 2
    allow_private_network: bool = True


@dataclass(frozen=True)
class FeedConfig:
    url: str
    enabled: bool = True


@dataclass(frozen=True)
class AssetsConfig:
    download_images: bool = False
    image_workers: int = 4
    image_budget_sec: float = 60.0
    image_run_budget_sec: float = 300.0
    image_host_failure_limit: int = 2


@dataclass(frozen=True)
class Config:
    home: Path
    profile: str
    data_dir: Path
    timezone: str
    network: NetworkConfig
    download_images: bool
    feeds: dict[str, FeedConfig]
    assets: AssetsConfig = AssetsConfig()

    def __post_init__(self):
        # Keep existing constructors and dataclasses.replace(download_images=...) working.
        if self.assets.download_images != self.download_images:
            object.__setattr__(self, "assets", replace(self.assets, download_images=self.download_images))

    @property
    def profile_dir(self) -> Path:
        return self.home / "profiles" / self.profile

    @property
    def state_path(self) -> Path:
        return self.profile_dir / "state.json"

    @property
    def log_dir(self) -> Path:
        return self.profile_dir / "logs"

    @property
    def lock_dir(self) -> Path:
        return self.profile_dir / "locks"


def _object(value, field: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{field} 必须是对象")
    return value


def _boolean(value, field: str) -> bool:
    if type(value) is bool:
        return value
    if isinstance(value, str) and value.lower() in ("true", "false", "1", "0"):
        return value.lower() in ("true", "1")
    raise ConfigError(f"{field} 必须是布尔值")


def _seconds(value, field: str) -> float:
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ConfigError(f"{field} 必须是正数") from exc
    if type(value) is bool or not math.isfinite(result) or result <= 0:
        raise ConfigError(f"{field} 必须是有限正数")
    return result


def _bounded_integer(value, field: str, maximum: int) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,2}", value):
        value = int(value)
    if type(value) is not int or not 1 <= value <= maximum:
        raise ConfigError(f"{field} 必须是 1 至 {maximum} 的整数")
    return value


def _bounded_seconds(value, field: str, maximum: int) -> float:
    result = _seconds(value, field)
    if not 1 <= result <= maximum:
        raise ConfigError(f"{field} 必须在 1 至 {maximum} 秒之间")
    return result


def resolve_home(home=None) -> Path:
    return Path(home or os.environ.get(ENV_PREFIX + "HOME") or default_home_dir()).expanduser().resolve()


def resolve_profile(profile=None) -> str:
    return validate_profile(profile if profile is not None else os.environ.get(ENV_PREFIX + "PROFILE", DEFAULT_PROFILE))


def load_config(*, home=None, profile=None, data_dir=None, settings=None) -> Config:
    home = resolve_home(home)
    profile = resolve_profile(profile)
    profile_dir = home / "profiles" / profile
    if profile_dir.resolve() != profile_dir:
        raise ConfigError("profile 目录不得通过符号链接重定向")
    if settings is None:
        settings = read_profile_settings(profile_dir)
    network = _object(settings.get("network", {}), "network")
    assets = _object(settings.get("assets", {}), "assets")

    def setting(env: str, source: dict, key: str, default):
        return os.environ.get(ENV_PREFIX + env, source.get(key, default))

    raw_dir = data_dir if data_dir is not None else setting("DATA_DIR", settings, "data_dir", profile_dir / "data")
    if not isinstance(raw_dir, (str, Path)) or not str(raw_dir).strip():
        raise ConfigError("data_dir 必须是非空目录路径")
    target = Path(raw_dir).expanduser().resolve()
    if target == home or target in home.parents or target in profile_dir.parents or target == profile_dir:
        raise ConfigError("data_dir 不能包含本机配置目录")
    if target.is_relative_to(home) and not target.is_relative_to(profile_dir / "data"):
        raise ConfigError("data_dir 与本机 profile 存储重叠")
    zone = setting("TIMEZONE", settings, "timezone", DEFAULT_TIMEZONE)
    if not isinstance(zone, str) or not zone:
        raise ConfigError("timezone 必须是非空字符串")
    timezone_for(zone)

    mode = setting("NETWORK_PROXY_MODE", network, "proxy_mode", "direct")
    proxy = setting("NETWORK_PROXY_URL", network, "proxy_url", "")
    if mode not in ("direct", "system", "custom"):
        raise ConfigError("network.proxy_mode 无效")
    if not isinstance(proxy, str) or (proxy and not valid_http_url(proxy)) or (mode == "custom" and not proxy):
        raise ConfigError("network.proxy_url 无效")
    retries = setting("NETWORK_MAX_RETRIES", network, "max_retries", 2)
    if not (type(retries) is int or isinstance(retries, str) and re.fullmatch(r"\d{1,2}", retries)):
        raise ConfigError("network.max_retries 必须是 0 至 10 的整数")
    retries = int(retries)
    if not 0 <= retries <= 10:
        raise ConfigError("network.max_retries 必须是 0 至 10 的整数")
    net = NetworkConfig(
        mode, proxy,
        _seconds(setting("NETWORK_TIMEOUT_SEC", network, "timeout_sec", 10), "network.timeout_sec"),
        _seconds(setting("NETWORK_TOTAL_BUDGET_SEC", network, "total_budget_sec", 30), "network.total_budget_sec"),
        retries,
        _boolean(setting("NETWORK_ALLOW_PRIVATE_NETWORK", network, "allow_private_network", True),
                 "network.allow_private_network"),
    )
    feeds_env = os.environ.get(ENV_PREFIX + "FEEDS")
    try:
        raw_feeds = json.loads(feeds_env) if feeds_env is not None else settings.get("feeds", {})
    except ValueError as exc:
        raise ConfigError("订阅源环境变量必须是 JSON 对象") from exc
    feeds = {}
    for name, value in _object(raw_feeds, "feeds").items():
        if not isinstance(name, str) or not name.strip():
            raise ConfigError("订阅源名称不能为空")
        feed = _object(value, "feed")
        url = feed.get("url")
        if not valid_http_url(url):
            raise ConfigError("订阅源地址必须是有效的 HTTP(S) URL")
        feeds[name] = FeedConfig(url, _boolean(feed.get("enabled", True), "feed.enabled"))

    defaults = AssetsConfig()

    def asset(key):
        return setting("ASSETS_" + key.upper(), assets, key, getattr(defaults, key))

    image_options = AssetsConfig(
        download_images=_boolean(asset("download_images"), "assets.download_images"),
        image_workers=_bounded_integer(asset("image_workers"), "assets.image_workers", 8),
        image_budget_sec=_bounded_seconds(asset("image_budget_sec"), "assets.image_budget_sec", 600),
        image_run_budget_sec=_bounded_seconds(asset("image_run_budget_sec"), "assets.image_run_budget_sec", 3600),
        image_host_failure_limit=_bounded_integer(asset("image_host_failure_limit"), "assets.image_host_failure_limit", 10),
    )
    return Config(home, profile, target, zone, net, image_options.download_images, feeds, image_options)


def validate_data_dir(path: Path) -> None:
    check_local_path(path)
    parent = path
    while not parent.exists():
        if parent.is_symlink():
            raise ConfigError("data_dir 包含失效的符号链接")
        parent = parent.parent
    if not parent.is_dir() or not os.access(parent, os.R_OK | os.W_OK | os.X_OK):
        raise ConfigError("data_dir 必须是可读写的目录，或位于可写目录下")
