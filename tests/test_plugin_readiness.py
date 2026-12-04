from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PluginReadinessTests(unittest.TestCase):
    def test_root_manifest_uses_only_allowed_fields(self):
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        required = {"name", "displayName", "version", "description", "logo", "suggestedPrompts"}
        self.assertLessEqual(required, manifest.keys())
        self.assertLessEqual(manifest.keys(), required | {"repository"})
        self.assertEqual(manifest["name"], "wechat-collector")
        self.assertEqual(manifest["version"], "0.2.3")
        self.assertEqual(manifest["logo"], "assets/logo.svg")
        for field in ("displayName", "description"):
            self.assertIsInstance(manifest[field], str)
            self.assertTrue(manifest[field].strip())
        if "repository" in manifest:
            self.assertIsInstance(manifest["repository"], str)
            self.assertTrue(manifest["repository"].strip())
        prompts = manifest["suggestedPrompts"]
        self.assertIsInstance(prompts, list)
        self.assertEqual(len(prompts), 3)
        self.assertTrue(all(isinstance(prompt, str) and prompt.strip() for prompt in prompts))

    def test_manifests_share_metadata_and_logo(self):
        manifest = json.loads((ROOT / "plugin.json").read_text(encoding="utf-8"))
        claude = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        for field in ("name", "displayName", "version", "description", "repository"):
            self.assertEqual(claude.get(field), manifest.get(field), field)
        self.assertEqual(claude["icon"], "./" + manifest["logo"])
        self.assertEqual(claude["metadata"]["suggestedPrompts"], manifest["suggestedPrompts"])
        logo = ROOT / manifest["logo"]
        self.assertTrue(logo.is_file())
        svg = ET.parse(logo).getroot()
        self.assertEqual(svg.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual((svg.get("width"), svg.get("height"), svg.get("viewBox")), ("128", "128", "0 0 128 128"))

    def test_rules_have_no_frontmatter(self):
        rules = (ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8-sig").lstrip()
        self.assertTrue(rules)
        self.assertNotIn(rules.splitlines()[0].strip(), {"---", "+++"})

    def test_skill_has_valid_frontmatter(self):
        skill_dir = ROOT / "skills" / "wechat-collector"
        content = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        # The skill uses two plain YAML scalars, so validation needs no YAML dependency.
        header = re.match(
            r"\A---\nname: ([a-z0-9]+(?:-[a-z0-9]+)*)\n"
            r"description: ([^\W\d_][^\n]*)\n---\n(?=\s*\S)",
            content,
        )
        self.assertIsNotNone(header)
        name, description = header.groups()
        self.assertEqual(name, skill_dir.name)
        self.assertLessEqual(len(name), 64)
        self.assertLessEqual(len(description), 1024)
        self.assertNotRegex(description, r":(?:\s|$)|\s#|[<>]")
        self.assertNotIn(description.strip().casefold(), {"null", "true", "false", "yes", "no", "on", "off", "y", "n"})

    def test_zero_install_help_runs_with_only_source_on_pythonpath(self):
        interpreter = sys.executable if os.name == "nt" else "python3"
        result = subprocess.run(
            [interpreter, "-S", "-B", "-m", "wechat_collector", "--help"],
            cwd=ROOT / "tests",
            env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONIOENCODING": "utf-8"},
            capture_output=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: wechat-collector", result.stdout)
        self.assertIn("doctor", result.stdout)
