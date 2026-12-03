from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from . import __version__
from .config import (
    ConfigError, check_local_path, load_config, read_profile_settings, resolve_profile,
    validate_data_dir, valid_http_url,
)
from .contract import STATUSES, build_envelope, diagnostic, emit_json, make_run_id
from .doctor import doctor
from .lock import LockBusyError, file_lock
from .state import read_state, write_json
from .ledger import LEDGER_NAME
from .sync_service import import_legacy, rebuild_ledger, sync


class ArgumentError(ValueError):
    pass


class HelpRequested(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs, allow_abbrev=False)

    def error(self, message):
        raise ArgumentError(message)

    def print_help(self, file=None):
        raise HelpRequested(self.format_help())


def _globals(parser):
    options = {"default": argparse.SUPPRESS}
    parser.add_argument("--profile", **options)
    parser.add_argument("--home", **options)
    parser.add_argument("--data-dir", **options)
    parser.add_argument("--json", action="store_true", **options)


def _parser():
    root = Parser(prog="wechat-collector", description="归档微信公众号 RSS 与 Atom 订阅")
    _globals(root)
    root.add_argument("--version", action="store_true", help="显示版本号")
    verbs = root.add_subparsers(dest="verb")

    def command(parent, name, summary):
        parser = parent.add_parser(name, help=summary, description=summary)
        _globals(parser)
        return parser

    command(verbs, "init", "初始化本机 profile")
    command(verbs, "doctor", "检查配置、目录和本机运行环境")
    command(verbs, "import-legacy", "从旧台账导入正文索引")
    command(verbs, "rebuild-ledger", "从本机状态重建台账")
    command(verbs, "report", "读取归档状态与订阅源水位")
    synchronize = command(verbs, "sync", "抓取订阅源并归档")
    synchronize.add_argument("--limit", type=int, default=0, help="归档和补图共用的文章数上限，0 表示不限")
    synchronize.add_argument("--dry-run", action="store_true", help="预演同步并保持文件系统无写入")
    synchronize.add_argument("--refresh-images", action="store_true", help="下载既有文章中仍使用远程链接的图片")
    subs = command(verbs, "subscribe", "管理订阅源").add_subparsers(dest="subscription", required=True)
    add = command(subs, "add", "新增或更新订阅源")
    add.add_argument("name")
    add.add_argument("url")
    add.add_argument("--disabled", action="store_true")
    command(subs, "list", "查看订阅源")
    remove = command(subs, "remove", "移除订阅源")
    remove.add_argument("name")
    return root


def _config_options(args):
    return {key: getattr(args, key, None) for key in ("profile", "home", "data_dir")}


def _settings_lock(config):
    check_local_path(config.lock_dir)
    if config.lock_dir.resolve() != config.lock_dir:
        raise ConfigError("配置锁目录不得通过符号链接重定向")
    return file_lock(config.lock_dir / "config.lock")


def _init(args, config, finish):
    validate_data_dir(config.data_dir)
    path = config.profile_dir / "config.json"
    with _settings_lock(config):
        if path.is_symlink():
            raise ConfigError("本机配置不得是符号链接")
        exists = path.exists()
        if exists and not hasattr(args, "data_dir"):
            return finish("no_change", "NO_CHANGE", "本机 profile 已存在")
        settings = read_profile_settings(config.profile_dir)
        if hasattr(args, "data_dir"):
            if "data_dir" in settings:
                saved = settings["data_dir"]
                if not isinstance(saved, str) or not saved.strip():
                    raise ConfigError("data_dir 必须是非空目录路径")
                if Path(saved).expanduser().resolve() != config.data_dir:
                    raise ConfigError("本机 profile 已绑定其他交付目录，请使用原目录或新建 profile")
                if exists:
                    return finish("no_change", "NO_CHANGE", "本机 profile 已使用指定交付目录")
            else:
                with file_lock(config.lock_dir / "state.lock"):
                    check_local_path(config.state_path)
                    if config.state_path.exists() or config.state_path.is_symlink():
                        raise ConfigError("本机 profile 已有归档状态，无法重新绑定交付目录，请使用原目录或新建 profile")
                    settings["data_dir"] = str(config.data_dir)
                    _write_initial_settings(path, settings)
                return finish("ok", "OK", "本机 profile 的交付目录已保存")
        _write_initial_settings(path, settings)
    return finish("ok", "OK", "本机 profile 已初始化")


def _write_initial_settings(path, settings):
    settings.setdefault("timezone", "Asia/Shanghai")
    settings.setdefault("network", {"proxy_mode": "direct"})
    settings.setdefault("assets", {"download_images": False})
    settings.setdefault("feeds", {})
    write_json(path, settings)


def _subscribe(args, config, finish):
    if args.subscription == "list":
        feeds = [{"name": name, "url": feed.url, "enabled": feed.enabled}
                 for name, feed in sorted(config.feeds.items())]
        return finish("ok", "OK", "订阅源列表", metrics={"feeds": feeds, "sources_total": len(feeds)})
    path = config.profile_dir / "config.json"
    if not args.name.strip():
        raise ConfigError("订阅源名称不能为空")
    with _settings_lock(config):
        if path.is_symlink():
            raise ConfigError("本机配置不得是符号链接")
        settings = read_profile_settings(config.profile_dir)
        feeds = settings.setdefault("feeds", {})
        if not isinstance(feeds, dict):
            raise ConfigError("本机订阅源配置必须是对象")
        if args.subscription == "add":
            if not valid_http_url(args.url):
                raise ConfigError("订阅源地址必须是有效的 HTTP(S) URL")
            feed = {"url": args.url, "enabled": not args.disabled}
            if feeds.get(args.name) == feed:
                return finish("no_change", "NO_CHANGE", "订阅源配置无变化")
            feeds[args.name] = feed
        elif args.name not in feeds:
            return finish("no_change", "NO_CHANGE", "本机配置中没有此订阅源")
        else:
            del feeds[args.name]
        write_json(path, settings)
    warnings = []
    if config.feeds != load_config(**_config_options(args), settings=settings).feeds:
        return finish("ok", "OK", "本机订阅配置已保存")
    warnings.append(diagnostic("EFFECTIVE_FEEDS_UNCHANGED", "本机配置已保存，当前生效的订阅源未变"))
    return finish("ok", "OK", "本机订阅配置已保存", warnings=warnings)


def _report(config, finish):
    state = read_state(config.state_path, config.data_dir)
    items = state["items"]
    return finish("ok", "OK", "归档状态汇总", metrics={
        "total": len(items),
        "image_count": sum(item["image_count"] for item in items.values()),
        "proxy_image_count": sum(item["proxy_image_count"] for item in items.values()),
        "quality": {quality: sum(item["body_quality"] == quality for item in items.values())
                    for quality in ("full", "summary_only", "empty")},
        "feeds": state["feeds"],
    })


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    started = time.monotonic()
    run_id = make_run_id()
    machine = "--json" in argv
    profile = "default"

    def finish(status, code, message, **details):
        return build_envelope(
            status, code, message, profile=profile, run_id=run_id, started=started, **details,
        )

    try:
        args = _parser().parse_args(argv)
        machine = getattr(args, "json", False)
        if args.version:
            version = f"wechat-collector {__version__}"
            if machine:
                emit_json(finish("ok", "VERSION", version, metrics={"version": __version__}))
            else:
                print(version)
            return 0
        if args.verb is None:
            raise ArgumentError("请指定子命令，可通过 --help 查看用法")
        profile = resolve_profile(getattr(args, "profile", None))
        if args.verb == "sync" and args.limit < 0:
            raise ArgumentError("limit 必须是非负整数")
        config = load_config(**_config_options(args))
        if args.verb == "sync":
            envelope = sync(config, limit=args.limit, dry_run=args.dry_run, refresh_images=args.refresh_images,
                            run_id=run_id, started=started)
        elif args.verb == "import-legacy":
            envelope = import_legacy(config, run_id=run_id, started=started)
        elif args.verb == "rebuild-ledger":
            if rebuild_ledger(config):
                envelope = finish("ok", "OK", "台账已重建", artifacts=[{"type": "ledger", "path": LEDGER_NAME}])
            else:
                envelope = finish("no_change", "NO_CHANGE", "台账已与本机状态一致")
        elif args.verb == "doctor":
            metrics, warnings, errors = doctor(config)
            busy = any(error["code"] == "LOCK_BUSY" for error in errors)
            status, code = ("blocked", "LOCK_BUSY") if busy else (("invalid", "DOCTOR_FAILED") if errors else ("ok", "OK"))
            envelope = finish(status, code, "环境检查完成", metrics=metrics, warnings=warnings, errors=errors)
        elif args.verb == "init":
            envelope = _init(args, config, finish)
        elif args.verb == "subscribe":
            envelope = _subscribe(args, config, finish)
        else:
            envelope = _report(config, finish)
    except HelpRequested as exc:
        if not machine:
            print(exc, end="")
            return 0
        envelope = finish("ok", "HELP", str(exc))
    except ArgumentError as exc:
        envelope = finish("invalid", "INVALID_ARGUMENT", str(exc))
    except LockBusyError as exc:
        envelope = finish("blocked", "LOCK_BUSY", str(exc))
    except (OSError, ValueError) as exc:
        envelope = finish("invalid", "INVALID_CONFIGURATION", str(exc), next_step={"action": "doctor"})
    except Exception as exc:
        machine = True
        envelope = finish("invalid", "UNEXPECTED_ERROR", f"{type(exc).__name__}: {exc}", next_step={"action": "doctor"})

    if machine:
        emit_json(envelope)
    else:
        print(envelope["message"], file=sys.stderr)
        for item in envelope["warnings"] + envelope["errors"]:
            print(f"[{item['code']}] {item['message']}", file=sys.stderr)
        if envelope["metrics"]:
            emit_json(envelope)
    return int(STATUSES[envelope["status"]])
