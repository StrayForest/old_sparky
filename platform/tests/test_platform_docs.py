from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "tools" / "platform_docs_check.py"
SPEC = importlib.util.spec_from_file_location("platform_docs_check", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


class PlatformDocsTests(unittest.TestCase):
    def test_gh_api_command_substitution_is_tokenized_without_outer_quotes(self) -> None:
        valid = 'EXPECTED_TARGET_SHA="$(gh api repos/StrayForest/old_sparky/commits/dev --jq .sha)"'
        self.assertEqual(MODULE.unsupported_gh_api_options(valid), set())
        prefixed_valid = 'EXPECTED_TARGET_SHA="$(true && gh api repos/StrayForest/old_sparky/commits/dev --jq .sha)"'
        self.assertEqual(MODULE.unsupported_gh_api_options(prefixed_valid), set())

        unsupported = 'ARTIFACT_ID="$(gh api repos/StrayForest/old_sparky/actions/runs/1/artifacts --repo owner/repo --jq .artifacts[0].id)"'
        self.assertEqual(MODULE.unsupported_gh_api_options(unsupported), {"--repo"})
        prefixed_unsupported = 'ARTIFACT_ID="$(true && gh api repos/StrayForest/old_sparky/actions/runs/1/artifacts --repo owner/repo --jq .artifacts[0].id)"'
        self.assertEqual(MODULE.unsupported_gh_api_options(prefixed_unsupported), {"--repo"})

        with self.assertRaisesRegex(ValueError, "unclosed Bash command substitution"):
            MODULE.unsupported_gh_api_options('EXPECTED_TARGET_SHA="$(gh api repos/owner/repo/commits/dev --jq .sha"')

    def test_repository_documentation_is_indexed_and_linked(self) -> None:
        self.assertEqual(MODULE.collect_issues(MODULE.DOCS_ROOT), [])
        sample_markdown = (
            "Prose mentions gh api --repo, but is not an executable block.\n"
            "~~~bash\n"
            "# A comment mentioning gh api --repo is ignored.\n"
            "gh api --repo StrayForest/old_sparky \\\n  repos/StrayForest/old_sparky/actions/runs/1\n"
            "gh api \\\n  --output result.zip repos/StrayForest/old_sparky/actions/artifacts/2/zip\n"
            "gh run watch 3 --repo StrayForest/old_sparky --exit-status\n"
            "~~~\n"
        )
        sample_blocks = MODULE.bash_fenced_blocks(sample_markdown)
        self.assertEqual(len(sample_blocks), 1)
        self.assertEqual(
            MODULE.unsupported_gh_api_options(sample_blocks[0]),
            {"--repo", "--output"},
        )
        offenders = []
        for document in sorted(MODULE.DOCS_ROOT.rglob("*.md")):
            for number, block in enumerate(
                MODULE.bash_fenced_blocks(document.read_text(encoding="utf-8")), 1
            ):
                options = MODULE.unsupported_gh_api_options(block)
                if options:
                    offenders.append(
                        f"{document.relative_to(MODULE.DOCS_ROOT)} bash block {number}: "
                        f"{', '.join(sorted(options))}"
                    )
        self.assertEqual(offenders, [])

    def test_missing_local_target_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            (root / "README.md").write_text(
                "# Docs\n\n[Guide](guide.md)\n",
                encoding="utf-8",
            )
            (root / "guide.md").write_text(
                "# Guide\n\n[Missing](missing.md)\n",
                encoding="utf-8",
            )

            issues = MODULE.collect_issues(root)

        self.assertIn("guide.md: missing local link target: missing.md", issues)

    def test_local_fragments_resolve_headings_duplicates_unicode_and_html_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            (root / "README.md").write_text(
                "# Docs\n\n"
                "[Unicode](#caf%C3%A9-guide) [duplicate](#repeat-1) "
                "[named anchor](guide.md#named-anchor) "
                "[id anchor](guide.md#id-anchor)\n\n"
                "## Café guide\n\n## Repeat\n\n## Repeat\n",
                encoding="utf-8",
            )
            (root / "guide.md").write_text(
                '# Guide\n\n<a name="named-anchor"></a>\n<div id="id-anchor"></div>\n',
                encoding="utf-8",
            )

            issues = MODULE.collect_issues(root)

        self.assertEqual(issues, [])

    def test_missing_local_fragments_are_reported_for_same_and_other_documents(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            (root / "README.md").write_text(
                "# Docs\n\n[same](#absent) [other](guide.md#missing)\n"
                "[invalid anchor](#x)\n<div name='x'></div>\n",
                encoding="utf-8",
            )
            (root / "guide.md").write_text("# Guide\n", encoding="utf-8")

            issues = MODULE.collect_issues(root)

        self.assertIn("README.md: missing local link fragment: #absent", issues)
        self.assertIn("README.md: missing local link fragment: guide.md#missing", issues)
        self.assertIn("README.md: missing local link fragment: #x", issues)

    def test_fragment_links_in_fenced_or_inline_code_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            (root / "README.md").write_text(
                "# Docs\n\n"
                "Example: `[inline](#missing)`\n\n"
                "~~~markdown\n[code](guide.md#missing)\n~~~\n",
                encoding="utf-8",
            )
            (root / "guide.md").write_text("# Guide\n", encoding="utf-8")

            issues = MODULE.collect_issues(root)

        self.assertFalse(any("missing local link fragment" in issue for issue in issues))

    def test_malformed_gh_api_substitution_is_reported_by_docs_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            (root / "README.md").write_text(
                "# Docs\n\n~~~bash\nVALUE=\"$(gh api repos/owner/repo --jq .sha\"\n~~~\n",
                encoding="utf-8",
            )

            issues = MODULE.collect_issues(root)

        self.assertIn("README.md bash block 1: malformed gh api command", issues)

    def test_fenced_comments_do_not_count_as_document_headings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            (root / "README.md").write_text(
                "# Docs\n\n~~~bash\n# a shell comment, not a heading\n~~~\n",
                encoding="utf-8",
            )
            issues = MODULE.collect_issues(root)
        self.assertFalse(any("expected exactly one H1" in issue for issue in issues))

        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            (root / "README.md").write_text(
                "# Docs\n\n# Another real heading\n",
                encoding="utf-8",
            )
            issues = MODULE.collect_issues(root)
        self.assertIn("README.md: expected exactly one H1, found 2", issues)

if __name__ == "__main__":
    unittest.main()
