"""Links in SKILL.md files and use cases must resolve.

Assistants other than Claude Code install each skill as its own package, and
awesome-copilot's valid-refs check rejects links that leave the skill directory
(outside-skill-dir) or point at files that don't exist. Name a sibling skill in
prose instead of linking into it.
"""

import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SKILLS = os.path.join(_ROOT, "skills")
_LINK = re.compile(r"\]\(([^)\s]+)\)")


def _skill_links():
    """Yield (location, target, resolved path, skill dir) for each relative SKILL.md link."""
    for skill in sorted(os.listdir(_SKILLS)):
        skill_dir = os.path.join(_SKILLS, skill)
        path = os.path.join(skill_dir, "SKILL.md")
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                for target in _LINK.findall(line):
                    if re.match(r"[a-z]+:|#", target):
                        continue
                    resolved = os.path.normpath(
                        os.path.join(skill_dir, target.split("#")[0].split("?")[0])
                    )
                    yield f"skills/{skill}/SKILL.md:{lineno}", target, resolved, skill_dir


def test_no_links_outside_skill_dir():
    """No SKILL.md link may resolve outside its own skill directory."""
    offenders = [
        f"{loc} -> {target}"
        for loc, target, resolved, skill_dir in _skill_links()
        if os.path.commonpath([resolved, skill_dir]) != skill_dir
    ]
    assert not offenders, f"links leave the skill directory: {offenders}"


def test_link_targets_exist():
    """Every SKILL.md link must point at a file or directory that exists."""
    offenders = [
        f"{loc} -> {target}"
        for loc, target, resolved, _ in _skill_links()
        if not os.path.exists(resolved)
    ]
    assert not offenders, f"links point at missing files: {offenders}"


_USE_CASES = os.path.join(_ROOT, "use-cases")
# A code-span path a use case resolves relative to its own directory: one that
# climbs out with ../, or one that starts with references/ or examples/ (neither
# exists under use-cases/, so it is always a path written as if from a skill
# dir). A repo-root path such as skills/authoring/examples/... isn't matched.
_RELATIVE_SPAN = re.compile(r"`((?:\.\./|references/|examples/)[^`\s]+\.(?:md|ya?ml))`")


def _use_case_paths():
    """Yield (location, target, resolved path) for each relative link or path in use-cases/*.md."""
    for name in sorted(os.listdir(_USE_CASES)):
        if not name.endswith(".md"):
            continue
        with open(os.path.join(_USE_CASES, name), encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                targets = [t for t in _LINK.findall(line) if not re.match(r"[a-z]+:|#", t)]
                targets += _RELATIVE_SPAN.findall(line)
                for target in targets:
                    resolved = os.path.normpath(
                        os.path.join(_USE_CASES, target.split("#")[0].split("?")[0])
                    )
                    yield f"use-cases/{name}:{lineno}", target, resolved


def test_use_case_relative_paths_exist():
    """A use case's links and ../ paths resolve from use-cases/, so a path written
    as if from a skill directory (references/x.md) is caught."""
    offenders = [
        f"{loc} -> {target}"
        for loc, target, resolved in _use_case_paths()
        if not os.path.exists(resolved)
    ]
    assert not offenders, f"use-case paths point at missing files: {offenders}"
