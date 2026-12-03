from __future__ import annotations

import ast
import importlib.util
import os
import re
import sys
import sysconfig
import unittest
from pathlib import Path

from wechat_collector.config import redact_text
from wechat_collector.contract import build_envelope

ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_NAMES = {"." + "venv", "wx" + ".lic", "db" + ".db", "config" + ".yaml"}
PRIVATE_PATHS = ("/" + "Users/ap" + "ollo", "C:\\" + "Users\\ling" + "q")
FORBIDDEN_LITERALS = (*PRIVATE_PATHS, "com." + "ap" + "ollo")


class SecurityTests(unittest.TestCase):
    def test_repository_is_clean_utf8_and_lf(self):
        token_shapes = (
            r"\bgh[pousr]_[A-Za-z0-9]{32,}\b", r"\bgithub_pat_[A-Za-z0-9_]{30,}\b",
            r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", r"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}\b",
            r"\bxox[baprs]-[A-Za-z0-9-]{18,}\b", r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----",
            r"\b(?:secre[t]|lic[_]key)\b",
        )
        for path in sorted(ROOT.rglob("*")):
            if ".git" in path.parts:
                continue
            with self.subTest(path=path.relative_to(ROOT).as_posix()):
                self.assertNotIn(path.name.casefold(), FORBIDDEN_NAMES)
                self.assertNotIn(path.suffix.casefold(), {".db", ".lic", ".png"})
                if not path.is_file() or path.suffix == ".pyc":
                    continue
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
                self.assertNotIn(b"\r", raw)
                contents = raw.decode("utf-8")
                if path.name == ".gitignore":
                    self.assertIn("." + "venv/", contents.splitlines())
                    contents = "\n".join(line for line in contents.splitlines() if line != "." + "venv/")
                for name in ("." + "venv", "wx" + ".lic", "db" + ".db", *FORBIDDEN_LITERALS):
                    self.assertNotIn(name.casefold(), contents.casefold())
                for pattern in token_shapes:
                    self.assertIsNone(re.search(pattern, contents, re.I), pattern)
                if path.suffix == ".ps1":
                    self.assertTrue(contents.isascii())
                if path.name == "install.sh":
                    self.assertIn("unset HTTP_PROXY HTTPS_PROXY http_proxy https_proxy", contents)

    def test_imports_use_only_stdlib_and_package(self):
        standard = {Path(sysconfig.get_path(name)).resolve() for name in ("stdlib", "platstdlib")}
        if os.name == "nt":
            standard.update((Path(prefix) / "DLLs").resolve() for prefix in (sys.prefix, sys.base_prefix))
        excluded = {"site-packages", "dist-packages"}
        for path in sorted(ROOT.rglob("*.py")):
            if ".git" in path.parts:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=path.name, feature_version=(3, 9))
            first = tree.body[0]
            self.assertIsInstance(first, ast.ImportFrom, path.name)
            self.assertEqual((first.module, [item.name for item in first.names]), ("__future__", ["annotations"]))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    modules = [item.name.split(".")[0] for item in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    modules = [node.module.split(".")[0]]
                else:
                    continue
                for module in set(modules) - {"wechat_collector", "fcntl", "msvcrt"}:
                    spec = importlib.util.find_spec(module)
                    self.assertIsNotNone(spec, module)
                    if spec.origin in ("built-in", "frozen"):
                        continue
                    location = Path(spec.origin).resolve()
                    self.assertTrue(any(location.is_relative_to(root) for root in standard), module)
                    self.assertFalse(excluded.intersection(part.casefold() for part in location.parts), module)

    def test_redacts_headers_queries_env_and_personal_paths(self):
        query_name = "secre" + "t"
        content = (
            "https://example.test/feed?token=demo-one&key=demo-two&" + query_name + "=demo-three&cookie=demo-four&keep=yes\n"
            "Authorization: Bearer demo-five\nCookie: a=demo-six; b=demo-seven\n"
            "Token: Bearer demo-eight\nPassword='demo nine'\nWECHAT_COLLECTOR_PROXY_URL=demo-ten\n"
            f"{PRIVATE_PATHS[0]}/Private Folder/file.md\n{PRIVATE_PATHS[1]}\\Personal\\file.md\n"
            "https://demo-user:demo-pass@example.test/?%74oken=demo-eleven"
        )
        clean = redact_text(content)
        for value in ("demo", "Private Folder", "Personal", *PRIVATE_PATHS):
            self.assertNotIn(value, clean)
        self.assertIn("keep=yes", clean)
        self.assertIn("[REDACTED_PATH]", clean)
        windows_repr = repr(PRIVATE_PATHS[1] + r"\Personal\file.md")
        self.assertEqual(redact_text(windows_repr), "'[REDACTED_PATH]'")
        self.assertEqual(redact_text(clean), clean)
        envelope = build_envelope("invalid", "TEST", content, errors=[{"code": "E", "message": content}])
        self.assertEqual(envelope["message"], clean)
        self.assertEqual(envelope["errors"][0]["message"], clean)
        protected = build_envelope("ok", "TEST", "ok", metrics={"Authorization": "demo-twelve"})
        self.assertEqual(protected["metrics"]["Authorization"], "[REDACTED]")
