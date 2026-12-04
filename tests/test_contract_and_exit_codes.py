from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from wechat_collector import cli
from wechat_collector.config import AssetsConfig, ConfigError, default_home_dir, load_config, parse_simple_yaml
from wechat_collector.contract import EXIT_STATUSES, REQUIRED_FIELDS, STATUSES, build_envelope, validate_envelope
from wechat_collector.ledger import LEDGER_NAME
from wechat_collector.sync_service import sync

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "collector" / "v1"


class ContractTests(unittest.TestCase):
    def test_contract_matches_schema_and_exit_table(self):
        schema = json.loads((CONTRACT / "output.schema.json").read_text(encoding="utf-8"))
        exits = json.loads((CONTRACT / "exit_codes.json").read_text(encoding="utf-8"))
        self.assertEqual(exits, {str(int(key)): list(values) for key, values in EXIT_STATUSES.items()})
        self.assertEqual(set(schema["required"]), REQUIRED_FIELDS)
        self.assertEqual(set(schema["properties"]), REQUIRED_FIELDS)
        self.assertEqual(set(schema["properties"]["status"]["enum"]), set(STATUSES))
        self.assertEqual(schema["properties"]["platform"]["const"], "wechat")
        self.assertEqual(schema["properties"]["schema_version"]["const"], "collector/v1")
        for status, code in STATUSES.items():
            envelope = build_envelope(status, "CHECK", "测试")
            validate_envelope(envelope)
            self.assertIs(envelope["ok"], code == 0)
            envelope["ok"] = not envelope["ok"]
            with self.assertRaises(ValueError):
                validate_envelope(envelope)
        for details in ({"warnings": [{"message": "缺少代码"}]}, {"artifacts": [{"type": "ledger", "path": "台账.md", "planned": 1}]},
                        {"next_step": {"retry_after_seconds": -1}}):
            with self.assertRaises(ValueError):
                build_envelope("ok", "OK", "测试", **details)

    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = cli.main(args)
        raw = output.getvalue()
        self.assertEqual(len(raw.splitlines()), 1, raw)
        self.assertEqual(errors.getvalue(), "")
        payload = json.loads(raw)
        validate_envelope(payload)
        self.assertEqual(code, STATUSES[payload["status"]])
        return code, payload

    def test_every_cli_verb_produces_one_json_object(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, patch.dict(os.environ, {}, clear=True):
            home = str(Path(temp) / "home")
            data_dir = str(Path(temp) / "交付")
            self.assertEqual(self.invoke("--home", home, "--data-dir", data_dir, "init", "--json")[0], 0)
            self.assertEqual(self.invoke("--json", "--home", home, "doctor")[0], 0)
            self.assertEqual(self.invoke("subscribe", "--home", home, "add", "示例", "https://example.test/feed", "--json")[0], 0)
            self.assertEqual(self.invoke("subscribe", "list", "--json", "--home", home)[1]["metrics"]["feeds"][0]["name"], "示例")
            payload = (CONTRACT / "fixtures" / "sample_atom.xml").read_bytes()

            def offline(config, **kwargs):
                return sync(config, transport=lambda request, timeout: payload, **kwargs)

            with patch.object(cli, "sync", side_effect=offline):
                status, preview = self.invoke("--json", "sync", "--dry-run", "--home", home)
                self.assertEqual(status, 0)
                self.assertTrue(preview["metrics"]["planned"])
            self.assertEqual(self.invoke("report", "--home", home, "--json")[0], 0)
            self.assertEqual(self.invoke("import-legacy", "--home", home, "--json")[0], 50)
            self.assertEqual(self.invoke("rebuild-ledger", "--home", home, "--json")[0], 50)
            self.assertEqual(self.invoke("--home", home, "subscribe", "remove", "示例", "--json")[0], 0)

    def test_version(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(cli.main(["--version"]), 0)
        self.assertEqual(output.getvalue(), "wechat-collector 0.2.3\n")
        self.assertEqual(self.invoke("--version", "--json")[1]["metrics"]["version"], "0.2.3")

    def test_unexpected_exception_still_emits_one_envelope(self):
        with patch.object(cli, "load_config", side_effect=RuntimeError("读写失败 /Users/example/private")):
            for args in (("sync", "--json"), ("sync",)):
                with self.subTest(args=args):
                    code, result = self.invoke(*args)
                    self.assertEqual((code, result["status"], result["code"]), (50, "invalid", "UNEXPECTED_ERROR"))
                    self.assertEqual(result["message"], "RuntimeError: 读写失败 [REDACTED_PATH]")
                    self.assertEqual(result["next"], {"action": "doctor"})
        for exception in (KeyboardInterrupt, SystemExit):
            with self.subTest(exception=exception), patch.object(cli, "load_config", side_effect=exception):
                with self.assertRaises(exception):
                    cli.main(("sync", "--json"))

    def test_image_workers_config_is_bounded(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {}, clear=True):
            defaults = load_config(home=home, settings={}).assets
            self.assertEqual(defaults.image_workers, 4)
            self.assertEqual(defaults.image_max_retries, 0)
            for value in (0, 9, 1.0, "1.5", True):
                with self.subTest(value=value), self.assertRaisesRegex(ConfigError, "assets.image_workers"):
                    load_config(home=home, settings={"assets": {"image_workers": value}})
            for value in (1, 8):
                with self.subTest(value=value):
                    self.assertEqual(
                        load_config(home=home, settings={"assets": {"image_workers": value}}).assets.image_workers,
                        value,
                    )
            with patch.dict(os.environ, {
                "WECHAT_COLLECTOR_ASSETS_DOWNLOAD_IMAGES": "true",
                "WECHAT_COLLECTOR_ASSETS_IMAGE_WORKERS": "6",
                "WECHAT_COLLECTOR_ASSETS_IMAGE_BUDGET_SEC": "1.5",
                "WECHAT_COLLECTOR_ASSETS_IMAGE_RUN_BUDGET_SEC": "3600",
                "WECHAT_COLLECTOR_ASSETS_IMAGE_HOST_FAILURE_LIMIT": "10",
                "WECHAT_COLLECTOR_ASSETS_IMAGE_MAX_RETRIES": "0",
            }):
                config = load_config(home=home, settings={"assets": {"image_workers": 2, "image_max_retries": 10}})
                self.assertEqual(config.assets.image_workers, 6)
                self.assertEqual(config.assets.image_budget_sec, 1.5)
                self.assertEqual(config.assets.image_run_budget_sec, 3600.0)
                self.assertEqual(config.assets.image_host_failure_limit, 10)
                self.assertEqual(config.assets.image_max_retries, 0)
                self.assertIs(config.download_images, True)
                self.assertIs(config.assets.download_images, True)
            for key, values in {
                "image_budget_sec": (0.5, 601, "nan", True),
                "image_run_budget_sec": (0, 3601, "inf", False),
                "image_host_failure_limit": (0, 11, 2.5, False),
                "image_max_retries": (-1, 11, 1.0, "1.5", True),
            }.items():
                for value in values:
                    with self.subTest(key=key, value=value), self.assertRaisesRegex(ConfigError, "assets." + key):
                        load_config(home=home, settings={"assets": {key: value}})
            config = load_config(home=home, settings={"assets": {"image_max_retries": 10}})
            self.assertEqual(config.assets.image_max_retries, 10)

    def test_config_assets_is_single_source_of_truth(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {}, clear=True):
            config = load_config(home=home, settings={})
            self.assertIs(config.download_images, False)
            self.assertIs(replace(config, assets=AssetsConfig(download_images=True)).download_images, True)

    def test_doctor_on_fresh_profile_does_not_warn_about_missing_data_dir(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            config = load_config(home=Path(temp) / "home", profile="fresh")
            self.assertFalse(config.data_dir.exists())
            code, result = self.invoke("--home", str(config.home), "--profile", "fresh", "doctor", "--json")
            self.assertEqual(code, 0, result)
            self.assertNotIn("DATA_SCAN_FAILED", {warning["code"] for warning in result["warnings"]})
            self.assertEqual(result["metrics"]["assets"], {
                "download_images": False, "image_workers": 4, "image_budget_sec": 60.0,
                "image_run_budget_sec": 300.0, "image_host_failure_limit": 2, "image_max_retries": 0,
            })
            self.assertFalse(config.data_dir.exists())

    def test_init_saves_directory_once_and_preserves_existing_settings(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            root = Path(temp).resolve()
            args = ("--home", str(root / "home"), "--json")
            data = str(root / "新交付")
            self.assertEqual(self.invoke(*args, "init")[1]["status"], "ok")
            self.invoke(*args, "subscribe", "add", "示例", "https://example.test/feed")
            self.assertEqual(self.invoke(*args, "init", "--data-dir", data)[1]["status"], "ok")
            config = load_config(home=root / "home")
            self.assertEqual(str(config.data_dir), data)
            self.assertIn("示例", config.feeds)
            self.assertEqual(self.invoke(*args, "init")[1]["status"], "no_change")
            self.assertEqual(self.invoke(*args, "init", "--data-dir", data)[1]["status"], "no_change")
            different = self.invoke(*args, "init", "--data-dir", str(root / "其他交付"))
            self.assertEqual(different[0], 50)
            self.assertIn("已绑定", different[1]["message"])
            self.assertEqual(load_config(home=root / "home").data_dir, config.data_dir)

    def test_init_rejects_binding_existing_state_without_saved_directory(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            root = Path(temp).resolve()
            home = root / "home"
            args = ("--home", str(home), "--json")
            self.invoke(*args, "init")
            self.invoke(*args, "subscribe", "add", "示例", "https://example.test/feed")
            config = load_config(home=home)
            payload = (CONTRACT / "fixtures" / "sample_atom.xml").read_bytes()
            self.assertEqual(sync(config, transport=lambda request, timeout: payload)["status"], "ok")
            before = (config.profile_dir / "config.json").read_bytes()
            code, result = self.invoke(*args, "init", "--data-dir", str(root / "其他交付"))
            self.assertEqual(code, 50)
            self.assertIn("已有归档状态", result["message"])
            self.assertEqual((config.profile_dir / "config.json").read_bytes(), before)

    def test_rebuild_ledger_uses_existing_state_without_network(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {}, clear=True):
            config = load_config(home=Path(temp).resolve() / "home")
            args = ("--home", str(config.home), "--json")
            self.invoke(*args, "init")
            self.invoke(*args, "subscribe", "add", "示例", "https://example.test/feed")
            payload = (CONTRACT / "fixtures" / "sample_atom.xml").read_bytes()
            self.assertEqual(sync(load_config(home=config.home), transport=lambda request, timeout: payload)["status"], "ok")
            ledger = config.data_dir / LEDGER_NAME
            expected = ledger.read_bytes()
            state = config.state_path.read_bytes()
            with patch("wechat_collector.sync_service.fetch_feed", side_effect=AssertionError("unexpected fetch")):
                for existing in (None, b"outdated ledger"):
                    if existing is None:
                        ledger.unlink()
                    else:
                        ledger.write_bytes(existing)
                    code, result = self.invoke(*args, "rebuild-ledger")
                    self.assertEqual(code, 0)
                    self.assertEqual(result["status"], "ok")
                    self.assertEqual(result["artifacts"], [{"type": "ledger", "path": LEDGER_NAME}])
                    self.assertEqual(ledger.read_bytes(), expected)
                    self.assertEqual(config.state_path.read_bytes(), state)
                self.assertEqual(self.invoke(*args, "rebuild-ledger")[1]["status"], "no_change")

    def test_invalid_limit_arguments_and_help(self):
        for args in (("sync", "--limit", "-1"), ("sync", "--limit", "wrong"), ("missing",)):
            self.assertEqual(self.invoke(*args, "--json")[0], 50)
        code, envelope = self.invoke("sync", "--help", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(envelope["code"], "HELP")

    def test_configuration_precedence_and_simple_yaml(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as temp, patch.dict(os.environ, {}, clear=True):
            root = Path(temp)
            home = root / "home"
            profile_dir = home / "profiles" / "alpha"
            profile_dir.mkdir(parents=True)
            (profile_dir / "config.json").write_text(json.dumps({
                "data_dir": str(root / "文件目录"), "network": {"timeout_sec": 4, "max_retries": 0},
                "feeds": {"测试": {"url": "https://example.test:8080/feed?id=2", "enabled": True}},
            }), encoding="utf-8")
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(root), "WECHAT_COLLECTOR_NETWORK_TIMEOUT_SEC": "6",
                                        "WECHAT_COLLECTOR_NETWORK_ALLOW_PRIVATE_NETWORK": "false",
                                        "WECHAT_COLLECTOR_DATA_DIR": str(root / "env")}):
                if os.name != "nt":
                    self.assertEqual(default_home_dir(), root / "wechat-collector")
                cfg = load_config(home=home, profile="alpha", data_dir=root / "cli")
                self.assertEqual(cfg.data_dir, root / "cli")
                self.assertEqual(cfg.network.timeout_sec, 6)
                self.assertEqual(cfg.network.max_retries, 0)
                self.assertFalse(cfg.network.allow_private_network)
                self.assertEqual(cfg.feeds["测试"].url, "https://example.test:8080/feed?id=2")
                self.assertNotEqual(cfg.state_path, load_config(home=home).state_path)
            cfg = load_config(home=home, profile="alpha")
            self.assertEqual(cfg.data_dir, root / "文件目录")
            self.assertTrue(cfg.network.allow_private_network)
            parsed = parse_simple_yaml("data_dir: '中文 文件:下级'\nfeeds:\n  测试:\n    url: https://example.test:8080/feed?part=a:b#section\n    enabled: true\n")
            self.assertEqual(parsed["data_dir"], "中文 文件:下级")
            self.assertEqual(parsed["feeds"]["测试"]["url"], "https://example.test:8080/feed?part=a:b#section")
            with self.assertRaises(ConfigError):
                parse_simple_yaml("feeds:\n    bad: true\n")
            with self.assertRaises(ConfigError):
                load_config(home=home, profile="../outside")
