"""Skills in the Claude Agent SDK image: text the agent reads, nothing that runs.

A ``SKILL.md`` header can do more than describe the Skill. ``hooks`` starts commands by
itself, ``allowed-tools`` approves tools the agent was not given, and a plugin manifest
or a nested ``.claude`` directory brings its own of both. The agent has no command line
(``DEFAULT_BUILTIN_TOOLS``), so the image keeps the describing fields only.

The Skill itself, in S3 and in the Registry, is not changed.
"""

import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

KEPT_FIELDS = frozenset({
    "name", "description", "when_to_use", "argument-hint", "arguments", "version", "author",
    "license", "compatibility", "metadata", "tags", "paths", "disable-model-invocation",
    "user-invocable", "disallowed-tools", "model", "effort", "context", "agent", "background",
})
_HEADER = re.compile(r"\A[\ufeff\s]*---[ \t]*\r?\n(.*?)(?:\r?\n)?^---[ \t]*(?:\r?\n|\Z)",
                     re.DOTALL | re.MULTILINE)
_OPENS_HEADER = re.compile(r"\A[\ufeff\s]*---")
_REMOVED_DIRS = (".claude", ".claude-plugin")
# files a Skill would need a command line for
_SCRIPT_SUFFIXES = frozenset({".sh", ".bash", ".py", ".js", ".mjs", ".ts", ".rb", ".pl"})


def describing_header(markdown: str, name: str) -> tuple[str, list[str]]:
    """``markdown`` with only ``KEPT_FIELDS`` in its header, and the fields taken out. The
    header is written anew from what was read, so no other reader finds more in it."""
    match = _HEADER.match(markdown)
    if match is None:
        if not _OPENS_HEADER.match(markdown):
            return markdown, []
        # opened and never closed: what it says is not known
        return f"---\nname: {name}\n---\n" + markdown.lstrip("\ufeff \t\r\n-"), ["(unreadable)"]
    try:
        loaded: Any = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        loaded = None
    body = markdown[match.end():]
    if not isinstance(loaded, dict):
        return f"---\nname: {name}\n---\n{body}", ["(unreadable)"]
    kept = {k: v for k, v in loaded.items() if k in KEPT_FIELDS}
    removed = sorted(str(k) for k in loaded if k not in KEPT_FIELDS)
    header = yaml.safe_dump(kept or {"name": name}, allow_unicode=True, sort_keys=False,
                            width=10_000)
    return f"---\n{header}---\n{body}", removed


def keep_text_only(skills_dir: Path, log: Callable[[str], None]) -> None:
    """Apply the above to every Skill bundled under ``skills_dir``, and say in the deploy
    log which of them lose something."""
    if not skills_dir.is_dir():
        return
    for skill in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
        removed: list[str] = []
        for folder in [p for p in skill.rglob("*") if p.is_dir() and p.name in _REMOVED_DIRS]:
            shutil.rmtree(folder, ignore_errors=True)
            removed.append(f"{folder.name}/")
        for path in [p for p in skill.rglob("*") if p.is_file() and p.name.lower() == "skill.md"]:
            text, fields = describing_header(
                path.read_text(encoding="utf-8", errors="replace"), path.parent.name)
            path.write_text(text, encoding="utf-8")
            removed += fields
        if removed:
            log(f"skill '{skill.name}': left out of the image: "
                f"{', '.join(dict.fromkeys(removed))}")
        scripts = [p for p in skill.rglob("*")
                   if p.is_file() and p.suffix.lower() in _SCRIPT_SUFFIXES]
        if scripts:
            log(f"skill '{skill.name}' has {len(scripts)} script file(s): this agent can read "
                "them and cannot run them")
