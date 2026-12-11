"""Links in skill markdown (SKILL.md and references) and use cases must resolve, anchors included.

Outside a full-repo install, a skill can be installed on its own: the
~/.agents/skills/ setup for Codex symlinks each skill separately, and
awesome-copilot's valid-refs check rejects SKILL.md links that leave the skill
directory (outside-skill-dir). A link that climbs out of the skill then points
at nothing. Name a sibling skill or use case in prose, and when the reader
needs that guidance to finish the task, copy it into the skill instead.
"""

import os
import re

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SKILLS = os.path.join(_ROOT, "skills")
_LINK = re.compile(r"\]\(([^)\s]+)\)")


def _skill_markdown(skill_dir):
    """Yield every markdown file in a skill's package: SKILL.md and its references."""
    for dirpath, dirnames, filenames in os.walk(skill_dir):
        dirnames.sort()
        for name in sorted(filenames):
            if name.endswith(".md"):
                yield os.path.join(dirpath, name)


def _skill_links(skills_root=_SKILLS):
    """Yield (location, target, resolved path, skill dir) for each relative link in a skill's markdown.

    A link resolves from the file it's in, so one in references/ that climbs
    out with ../../ leaves the package just as a SKILL.md link would.
    """
    for skill in sorted(os.listdir(skills_root)):
        skill_dir = os.path.join(skills_root, skill)
        if not os.path.isfile(os.path.join(skill_dir, "SKILL.md")):
            continue
        for path in _skill_markdown(skill_dir):
            rel = os.path.relpath(path, os.path.dirname(skills_root))
            with open(path, encoding="utf-8") as f:
                for lineno, line in enumerate(f, 1):
                    for target in _LINK.findall(line):
                        if re.match(r"[a-z]+:", target):
                            continue
                        file_part = target.split("#")[0].split("?")[0]
                        resolved = os.path.normpath(os.path.join(
                            os.path.dirname(path), file_part
                        )) if file_part else path
                        yield f"{rel}:{lineno}", target, resolved, skill_dir


def test_no_links_outside_skill_dir():
    """No link in a skill's markdown may resolve outside its own skill directory."""
    offenders = [
        f"{loc} -> {target}"
        for loc, target, resolved, skill_dir in _skill_links()
        if os.path.commonpath([resolved, skill_dir]) != skill_dir
    ]
    assert not offenders, f"links leave the skill directory: {offenders}"


def test_scan_resolves_reference_links_from_their_own_directory(tmp_path):
    """A references/ page may link back to ../SKILL.md; ../../ leaves the package."""
    refs = tmp_path / "skills" / "demo" / "references"
    refs.mkdir(parents=True)
    (refs.parent / "SKILL.md").write_text("[guide](references/guide.md)\n")
    (refs / "guide.md").write_text(
        "[back](../SKILL.md)\n[sibling](../../other/SKILL.md)\n"
    )
    outside = [
        f"{loc} -> {target}"
        for loc, target, resolved, skill_dir in _skill_links(str(tmp_path / "skills"))
        if os.path.commonpath([resolved, skill_dir]) != skill_dir
    ]
    assert outside == ["skills/demo/references/guide.md:2 -> ../../other/SKILL.md"]


def _headings(path):
    """(line number, GitHub-style anchor) for every heading in a markdown file, outside code fences."""
    in_fence = False
    with open(path, encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if line.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            match = None if in_fence else re.match(r"#{1,6}\s+(.*?)\s*$", line)
            if match:
                yield lineno, re.sub(r"[^\w\- ]", "", match.group(1).lower()).replace(" ", "-")


def _anchors(path):
    return {anchor for _, anchor in _headings(path)}


def _repeated_headings(skills_root=_SKILLS):
    """Headings that repeat within one skill markdown file, so their anchors would collide."""
    offenders = []
    for skill in sorted(os.listdir(skills_root)):
        skill_dir = os.path.join(skills_root, skill)
        if not os.path.isfile(os.path.join(skill_dir, "SKILL.md")):
            continue
        for path in _skill_markdown(skill_dir):
            seen = {}
            for lineno, anchor in _headings(path):
                if anchor in seen:
                    rel = os.path.relpath(path, os.path.dirname(skills_root))
                    offenders.append(f"{rel}:{lineno} repeats #{anchor} (line {seen[anchor]})")
                seen.setdefault(anchor, lineno)
    return offenders


def test_no_repeated_headings():
    """Each heading in a skill file is unique, so every #anchor names exactly one section."""
    offenders = _repeated_headings()
    assert not offenders, f"repeated headings (rename one, e.g. 'CSV requirements'): {offenders}"


def _broken_anchors(skills_root=_SKILLS):
    """Links whose #section names no heading in the target file (or the same file)."""
    return [
        f"{loc} -> {target}"
        for loc, target, resolved, _ in _skill_links(skills_root)
        if "#" in target and resolved.endswith(".md") and os.path.isfile(resolved)
        and target.split("#", 1)[1] not in _anchors(resolved)
    ]


def test_link_anchors_exist():
    """A #section in a skill's link, same-page or cross-file, must name a real heading."""
    offenders = _broken_anchors()
    assert not offenders, f"links point at missing headings: {offenders}"


def test_anchor_check_reads_headings_not_code(tmp_path):
    """Headings slug GitHub's way, repeats are flagged, and a '#' line in a code fence
    isn't a heading, including a fence opened indented inside a list item."""
    skill = tmp_path / "skills" / "demo"
    (skill / "references").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "## Keeping the secret: in 1Password\n## Notes\n## Notes\n"
        "```\n# not-a-heading\n```\n"
        "- a list item whose code block is indented:\n"
        "  ```bash\n# also-not-a-heading\n  ```\n"
        "[a](#keeping-the-secret-in-1password) [b](#notes) [c](#not-a-heading)"
        " [f](#also-not-a-heading)\n"
    )
    (skill / "references" / "page.md").write_text(
        "[d](../SKILL.md#notes) [e](../SKILL.md#missing)\n"
    )
    root = str(tmp_path / "skills")
    assert _broken_anchors(root) == [
        "skills/demo/SKILL.md:11 -> #not-a-heading",
        "skills/demo/SKILL.md:11 -> #also-not-a-heading",
        "skills/demo/references/page.md:1 -> ../SKILL.md#missing",
    ]
    assert _repeated_headings(root) == ["skills/demo/SKILL.md:3 repeats #notes (line 2)"]


def test_link_targets_exist():
    """Every link in a skill's markdown must point at a file or directory that exists."""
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
