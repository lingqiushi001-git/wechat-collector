from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wechat_collector import cli
from wechat_collector.config import ConfigError, default_home_dir, load_config, parse_simple_yaml
from wechat_collector.contract import EXIT_STATUSES, REQUIRED_FIELDS, STATUSES, build_envelope, validate_envelope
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
            self.assertEqual(self.invoke("--home", home, "subscribe", "remove", "示例", "--json")[0], 0)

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
                                        "WECHAT_COLLECTOR_DATA_DIR": str(root / "env")}):
                if os.name != "nt":
                    self.assertEqual(default_home_dir(), root / "wechat-collector")
                cfg = load_config(home=home, profile="alpha", data_dir=root / "cli")
                self.assertEqual(cfg.data_dir, root / "cli")
                self.assertEqual(cfg.network.timeout_sec, 6)
                self.assertEqual(cfg.network.max_retries, 0)
                self.assertEqual(cfg.feeds["测试"].url, "https://example.test:8080/feed?id=2")
                self.assertNotEqual(cfg.state_path, load_config(home=home).state_path)
            self.assertEqual(load_config(home=home, profile="alpha").data_dir, root / "文件目录")
            parsed = parse_simple_yaml("data_dir: '中文 文件:下级'\nfeeds:\n  测试:\n    url: https://example.test:8080/feed?part=a:b#section\n    enabled: true\n")
            self.assertEqual(parsed["data_dir"], "中文 文件:下级")
            self.assertEqual(parsed["feeds"]["测试"]["url"], "https://example.test:8080/feed?part=a:b#section")
            with self.assertRaises(ConfigError):
                parse_simple_yaml("feeds:\n    bad: true\n")
            with self.assertRaises(ConfigError):
                load_config(home=home, profile="../outside")
