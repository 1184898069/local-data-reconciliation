"""验证公开 Skill 包的发现、安装、安全和文档合同。"""

from __future__ import annotations

import re
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
INSTALL_COMMAND = "npx skills add 1184898069/local-data-reconciliation -g -a codex -y"


def read(relative: str) -> str:
    """按 UTF-8 读取公开文件，使编码问题直接导致测试失败。"""
    return (ROOT / relative).read_text(encoding="utf-8")


class SkillContractTests(unittest.TestCase):
    """锁定 Agent 能否正确发现并安全执行该 Skill。"""

    def test_frontmatter_is_minimal_and_discriminating(self) -> None:
        content = read("SKILL.md")
        self.assertTrue(content.startswith("---\n"))
        frontmatter = content.split("---\n", 2)[1]
        keys = [line.split(":", 1)[0] for line in frontmatter.splitlines() if ":" in line]
        self.assertEqual(["name", "description"], keys)
        self.assertIn("name: local-data-reconciliation", frontmatter)
        description = next(line.split(":", 1)[1].strip() for line in frontmatter.splitlines() if line.startswith("description:"))
        self.assertTrue(description.startswith("Use when"))
        self.assertLess(len(description), 500)
        for trigger in ("CSV", "TSV", "JSONL", "reconcil"):
            self.assertIn(trigger.casefold(), description.casefold())

    def test_skill_requires_confirmation_and_preserves_local_inputs(self) -> None:
        content = read("SKILL.md").casefold()
        for phrase in (
            "obtain explicit confirmation",
            "read-only",
            "local",
            "report.json",
            "differences.jsonl",
            "python scripts/reconcile.py --spec",
        ):
            self.assertIn(phrase, content)
        for exclusion in ("xlsx", "database", "fuzzy"):
            self.assertIn(exclusion, content)
        self.assertIn("do not read sample values", content)
        self.assertNotIn("read a few rows", content)

    def test_reference_defines_all_supported_rules_and_exit_codes(self) -> None:
        content = read("references/spec-format.md")
        for token in (
            '"format": "csv"',
            '"format": "jsonl"',
            "maxInputBytesPerSide",
            "maxRowsPerSide",
            "maxTempBytes",
            "maxOutputRows",
            "maxRuntimeSeconds",
            "ROUND_HALF_EVEN",
            "duplicate-left",
            "failure.json",
            "Exit code `5`",
        ):
            self.assertIn(token, content)

    def test_openai_metadata_matches_skill(self) -> None:
        content = read("agents/openai.yaml")
        self.assertIn('display_name: "Local Data Reconciliation"', content)
        short_description = next(
            line.split(":", 1)[1].strip().strip('"')
            for line in content.splitlines()
            if line.strip().startswith("short_description:")
        )
        self.assertLessEqual(25, len(short_description))
        self.assertLessEqual(len(short_description), 64)
        self.assertIn("$local-data-reconciliation", content)

    def test_public_docs_share_install_and_first_run_contract(self) -> None:
        english = read("README.md")
        chinese = read("README.zh-CN.md")
        for content in (english, chinese):
            self.assertIn(INSTALL_COMMAND, content)
            self.assertIn("python scripts/reconcile.py --spec tests/fixtures/basic/spec.json --output reconciliation-output", content)
            self.assertIn("1,000,000", content)
            self.assertRegex(content.casefold(), r"not (a )?capacity claim|不是.*容量承诺")
            self.assertIn("MIT", content)

    def test_public_baseline_and_fixture_exist(self) -> None:
        for relative in (
            "tests/fixtures/basic/left.csv",
            "tests/fixtures/basic/right.jsonl",
            "tests/fixtures/basic/spec.json",
            "LICENSE",
            "SECURITY.md",
            ".gitignore",
            ".gitattributes",
        ):
            self.assertTrue((ROOT / relative).is_file(), relative)
        self.assertIn("MIT License", read("LICENSE"))
        self.assertIn("does not upload", read("SECURITY.md").casefold())

    def test_public_files_have_no_scaffold_placeholders(self) -> None:
        placeholders = re.compile(r"\b(TODO|TBD|FIXME|PLACEHOLDER)\b|待补充|待定", re.IGNORECASE)
        for relative in (
            "SKILL.md",
            "agents/openai.yaml",
            "references/spec-format.md",
            "README.md",
            "README.zh-CN.md",
            "SECURITY.md",
        ):
            self.assertIsNone(placeholders.search(read(relative)), relative)


if __name__ == "__main__":
    unittest.main()
