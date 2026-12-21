#!/usr/bin/env python3
from __future__ import annotations

import argparse
import html
from html.parser import HTMLParser
from pathlib import Path
import re
import shlex
import sys
from urllib.parse import unquote, urlsplit


PLATFORM_ROOT = Path(__file__).resolve().parents[1]
DOCS_ROOT = PLATFORM_ROOT / "docs"
REPO_ROOT = PLATFORM_ROOT.parent
SKILLS_ROOT = REPO_ROOT / ".agents" / "skills"
MARKDOWN_LINK = re.compile(r"(?<!!)\[[^]]+\]\(([^)]+)\)")
FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
FENCE_CLOSE = re.compile(r"^\s*(`{3,}|~{3,})\s*$")
ATX_HEADING = re.compile(r"^ {0,3}#{1,6}(?:[ \t]+|$)(.*?)\s*#*\s*$")
SKILL_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_DOCUMENT_LINES = 600
MAX_SKILL_LINES = 500
GH_API_UNSUPPORTED_OPTIONS = {"--repo", "-R", "--output", "-o"}
GH_API_COMMAND_SEPARATORS = {";", "&&", "||", "|"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Validate the platform documentation index and local links."
    )
    parser.add_argument("--docs-root", type=Path, default=DOCS_ROOT)
    return parser.parse_args()


def _local_link(source: Path, raw_target: str) -> tuple[Path, str | None] | None:
    target = raw_target.strip().strip("<>")
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc:
        return None
    path = unquote(parsed.path)
    destination = source if not path else (source.parent / path).resolve()
    fragment = unquote(parsed.fragment) or None
    return destination, fragment


def markdown_without_fences(markdown: str) -> str:
    """Keep document prose while blanking fenced code, preserving line numbers."""
    output: list[str] = []
    fence_char: str | None = None
    fence_length = 0
    for line in markdown.splitlines():
        if fence_char is None:
            opening = FENCE_OPEN.match(line)
            if opening is not None:
                fence_char = opening.group(1)[0]
                fence_length = len(opening.group(1))
                output.append("")
                continue
            output.append(line)
            continue
        closing = FENCE_CLOSE.match(line)
        if (closing is not None and closing.group(1)[0] == fence_char
                and len(closing.group(1)) >= fence_length):
            fence_char = None
            fence_length = 0
        output.append("")
    return "\n".join(output)


def markdown_links(markdown: str) -> list[str]:
    """Return inline links outside fenced and inline code examples."""
    prose = markdown_without_fences(markdown)
    links: list[str] = []
    for match in MARKDOWN_LINK.finditer(prose):
        prefix = prose[:match.start()]
        ticks = re.findall(r"(?<!\\)`+", prefix)
        if len(ticks) % 2:
            continue
        links.append(match.group(1))
    return links


def _heading_text_for_slug(heading: str) -> str:
    heading = re.sub(r"!\[([^]]*)\]\([^)]*\)", r"\1", heading)
    heading = re.sub(r"\[([^]]+)\]\([^)]*\)", r"\1", heading)
    heading = re.sub(r"<[^>]*>", "", heading)
    heading = re.sub(r"(`+)(.*?)\1", r"\2", heading)
    heading = html.unescape(heading)
    return heading.strip().lower()


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for key, value in attrs:
            if value and (key == "id" or (tag == "a" and key == "name")):
                self.anchors.add(value)


def markdown_anchors(markdown: str) -> set[str]:
    """Collect GitHub-style ATX heading slugs and explicit HTML anchors."""
    prose = markdown_without_fences(markdown)
    parser = _AnchorParser()
    parser.feed(prose)
    parser.close()
    anchors = parser.anchors
    used_slugs: dict[str, int] = {}
    for line in prose.splitlines():
        heading = ATX_HEADING.match(line)
        if heading is None:
            continue
        label = _heading_text_for_slug(heading.group(1))
        slug = re.sub(r"[^\w -]", "", label, flags=re.UNICODE)
        slug = re.sub(r"\s", "-", slug).strip("-")
        occurrence = used_slugs.get(slug, 0)
        used_slugs[slug] = occurrence + 1
        anchors.add(slug if occurrence == 0 else f"{slug}-{occurrence}")
    return anchors


def _local_target_issue(target: Path, fragment: str | None, raw_target: str,
                        label: str, allowed_link_root: Path) -> list[str]:
    try:
        target.relative_to(allowed_link_root)
    except ValueError:
        return [f"{label}: local link escapes repository docs scope: {raw_target}"]
    if not target.exists():
        return [f"{label}: missing local link target: {raw_target}"]
    if fragment is None or target.suffix.lower() != ".md":
        return []
    anchors = markdown_anchors(target.read_text(encoding="utf-8"))
    if fragment not in anchors:
        return [f"{label}: missing local link fragment: {raw_target}"]
    return []


def bash_fenced_blocks(markdown: str) -> list[str]:
    blocks: list[str] = []
    fence_char: str | None = None
    fence_length = 0
    current: list[str] = []
    for line in markdown.splitlines():
        if fence_char is None:
            match = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
            if match is None:
                continue
            info = match.group(2).strip().split(maxsplit=1)
            if not info or info[0].lower() not in {"bash", "sh", "shell"}:
                continue
            fence_char = match.group(1)[0]
            fence_length = len(match.group(1))
            current = []
            continue
        closing = re.match(r"^\s*(`{3,}|~{3,})\s*$", line)
        if (closing is not None and closing.group(1)[0] == fence_char
                and len(closing.group(1)) >= fence_length):
            blocks.append("\n".join(current))
            fence_char = None
            fence_length = 0
            current = []
        else:
            current.append(line)
    return blocks


def markdown_headings(markdown: str) -> list[str]:
    headings: list[str] = []
    fence_char: str | None = None
    fence_length = 0
    for line in markdown.splitlines():
        if fence_char is not None:
            closing = re.match(r"^\s*(`{3,}|~{3,})\s*$", line)
            if (closing is not None and closing.group(1)[0] == fence_char
                    and len(closing.group(1)) >= fence_length):
                fence_char = None
                fence_length = 0
            continue
        opening = re.match(r"^\s*(`{3,}|~{3,})(.*)$", line)
        if opening is not None:
            fence_char = opening.group(1)[0]
            fence_length = len(opening.group(1))
            continue
        if line.startswith("# "):
            headings.append(line)
    return headings


def _command_substitution_command(command: str, match_start: int) -> str | None:
    """Return the command suffix inside the innermost matching ``$(...)``."""
    search_end = match_start
    while True:
        opener = command.rfind("$(", 0, search_end)
        if opener < 0:
            return None

        depth = 1
        quote: str | None = None
        escaped = False
        index = opener + 2
        while index < len(command):
            char = command[index]
            if escaped:
                escaped = False
            elif char == "\\" and quote != "'":
                escaped = True
            elif quote == "'":
                if char == "'":
                    quote = None
            elif quote == '"':
                if char == '"':
                    quote = None
                elif command.startswith("$(", index):
                    depth += 1
                    index += 1
                elif char == ")":
                    depth -= 1
                    if depth == 0:
                        if opener < match_start < index:
                            return command[match_start:index]
                        break
            elif char in "'\"":
                quote = char
            elif command.startswith("$(", index):
                depth += 1
                index += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    if opener < match_start < index:
                        return command[match_start:index]
                    break
            index += 1
        else:
            raise ValueError("unclosed Bash command substitution")

        search_end = opener


def unsupported_gh_api_options(block: str) -> set[str]:
    unsupported: set[str] = set()
    lines = block.splitlines()
    for index, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        match = re.search(r"\bgh\s+api\b", line)
        if match is None:
            continue
        command = line
        continuation = index
        while command.rstrip().endswith("\\") and continuation + 1 < len(lines):
            command = command.rstrip()[:-1] + " " + lines[continuation + 1].lstrip()
            continuation += 1
        match = re.search(r"\bgh\s+api\b", command)
        assert match is not None
        command = _command_substitution_command(command, match.start()) or command[match.start():]
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = "#"
        tokens = list(lexer)
        for token in tokens[2:]:
            if token in GH_API_COMMAND_SEPARATORS:
                break
            if (token in GH_API_UNSUPPORTED_OPTIONS
                    or token.startswith(("--repo=", "--output="))):
                unsupported.add(token)
    return unsupported


def _frontmatter(skill: Path) -> tuple[dict[str, str], list[str]]:
    lines = skill.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---":
        return {}, ["missing frontmatter"]
    try:
        end = lines.index("---", 1)
    except ValueError:
        return {}, ["unterminated frontmatter"]
    values: dict[str, str] = {}
    issues: list[str] = []
    for line in lines[1:end]:
        if not line.strip():
            continue
        key, separator, value = line.partition(":")
        if not separator:
            issues.append(f"invalid frontmatter line: {line}")
            continue
        key = key.strip()
        value = value.strip()
        if key not in {"name", "description"}:
            issues.append(f"unsupported frontmatter key: {key}")
        if not value:
            issues.append(f"empty frontmatter value: {key}")
        values[key] = value
    for required in ("name", "description"):
        if required not in values:
            issues.append(f"missing frontmatter field: {required}")
    return values, issues


def _check_skill(skill: Path, skills_root: Path) -> list[str]:
    relative = skill.parent.relative_to(skills_root)
    label = f"skills/{relative}"
    issues: list[str] = []
    values, frontmatter_issues = _frontmatter(skill)
    issues.extend(f"{label}: {issue}" for issue in frontmatter_issues)
    name = values.get("name", "")
    if name and (name != skill.parent.name or not SKILL_NAME.fullmatch(name)):
        issues.append(f"{label}: name must match its directory and use lowercase hyphens")
    lines = skill.read_text(encoding="utf-8").splitlines()
    if len(lines) > MAX_SKILL_LINES:
        issues.append(f"{label}: {len(lines)} lines exceeds the {MAX_SKILL_LINES}-line limit")
    if len(lines) <= 3 or not any(line.startswith("# ") for line in lines[3:]):
        issues.append(f"{label}: body must contain a heading after frontmatter")
    for raw_target in markdown_links(skill.read_text(encoding="utf-8")):
        local_link = _local_link(skill, raw_target)
        if local_link is None:
            continue
        target, fragment = local_link
        skill_root = skill.parent.resolve()
        try:
            target.relative_to(skill_root)
        except ValueError:
            issues.append(f"{label}: local link escapes skill directory: {raw_target}")
            continue
        if not target.exists():
            issues.append(f"{label}: missing local link target: {raw_target}")
        elif fragment is not None and target.suffix.lower() == ".md":
            if fragment not in markdown_anchors(target.read_text(encoding="utf-8")):
                issues.append(f"{label}: missing local link fragment: {raw_target}")

    interface = skill.parent / "agents" / "openai.yaml"
    if interface.is_file() and name:
        interface_text = interface.read_text(encoding="utf-8")
        if "default_prompt:" not in interface_text:
            issues.append(f"{label}: agents/openai.yaml is missing default_prompt")
        elif f"${name}" not in interface_text:
            issues.append(f"{label}: default_prompt must mention ${name}")
    return issues


def _check_skills(skills_root: Path = SKILLS_ROOT) -> list[str]:
    if not skills_root.is_dir():
        return [".agents/skills is missing"]
    issues: list[str] = []
    for directory in sorted(path for path in skills_root.iterdir() if path.is_dir()):
        skill = directory / "SKILL.md"
        if skill.is_file():
            issues.extend(_check_skill(skill, skills_root))
    return issues


def collect_issues(docs_root: Path) -> list[str]:
    root = docs_root.resolve()
    allowed_link_root = REPO_ROOT if root == DOCS_ROOT.resolve() else root
    documents = sorted(root.rglob("*.md"))
    index = root / "README.md"
    issues: list[str] = []
    if not index.is_file():
        return ["docs/README.md is missing"]

    index_text = index.read_text(encoding="utf-8")
    indexed_top_level = {
        path.name
        for path in documents
        if path.parent == root and path != index and path.name in index_text
    }
    for document in documents:
        relative = document.relative_to(root)
        text = document.read_text(encoding="utf-8")
        lines = text.splitlines()
        headings = markdown_headings(text)
        if len(headings) != 1:
            issues.append(f"{relative}: expected exactly one H1, found {len(headings)}")
        if len(lines) > MAX_DOCUMENT_LINES:
            issues.append(
                f"{relative}: {len(lines)} lines exceeds the {MAX_DOCUMENT_LINES}-line limit"
            )
        for raw_target in markdown_links(text):
            local_link = _local_link(document, raw_target)
            if local_link is None:
                continue
            target, fragment = local_link
            issues.extend(
                _local_target_issue(target, fragment, raw_target, str(relative), allowed_link_root)
            )

        for block_number, block in enumerate(bash_fenced_blocks(text), 1):
            try:
                options = unsupported_gh_api_options(block)
            except ValueError:
                issues.append(f"{relative} bash block {block_number}: malformed gh api command")
                continue
            if options:
                issues.append(
                    f"{relative} bash block {block_number}: unsupported gh api options: "
                    f"{', '.join(sorted(options))}"
                )

    for document in documents:
        if document.parent == root and document != index and document.name not in indexed_top_level:
            issues.append(f"README.md: top-level document is not indexed: {document.name}")
    issues.extend(_check_skills())
    # Keep orchestrator role/skill/ownership contracts on the canonical docs
    # gate.  The module is repository-local and has no optional dependencies.
    try:
        if str(PLATFORM_ROOT) not in sys.path:
            sys.path.insert(0, str(PLATFORM_ROOT))
        from tools.platform_orchestrator import check_contracts

        issues.extend(check_contracts(REPO_ROOT))
    except Exception as exc:
        issues.append(f"orchestrator contract check failed: {type(exc).__name__}: {exc}")
    return issues


def main() -> int:
    args = parse_args()
    issues = collect_issues(args.docs_root)
    if issues:
        for issue in issues:
            print(issue)
        return 1
    print("platform docs: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
