#!/usr/bin/env python3
"""Check local Markdown link destinations and retired commands across tracked docs.

Checks file existence, including image/reference links; remote URLs and heading
anchors are outside this offline check. Fenced examples are not live links.
Also rejects retired ``/opsx:*`` OpenSpec slash commands in live docs (dated
records such as ``CHANGELOG.md``, ``docs/handover-*.md``, and
``openspec/changes/archive/**`` are exempt).
"""

import argparse
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote, urlsplit

_DATED_DOC_PREFIXES = ("openspec/changes/archive/", "docs/handover-")
_DATED_DOC_FILES = frozenset({"CHANGELOG.md"})
_RETIRED_COMMAND_RE = re.compile(r"/opsx:[a-z0-9-]+")


def is_dated_record(relative):
    return relative in _DATED_DOC_FILES or relative.startswith(_DATED_DOC_PREFIXES)


def retired_commands(text):
    for number, line in enumerate(text.splitlines(), 1):
        for match in _RETIRED_COMMAND_RE.finditer(line):
            yield number, match.group(0)


def link_target(value):
    if value.startswith("<"):
        end = value.find(">")
        return value[1:end] if end >= 0 else ""
    result, depth, escaped = [], 0, False
    for char in value:
        if escaped:
            result.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "(":
            depth += 1
            result.append(char)
        elif char == ")":
            if depth == 0:
                break
            depth -= 1
            result.append(char)
        elif char.isspace():
            break
        else:
            result.append(char)
    return "".join(result)


def destinations(text):
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            token = marker[1]
            if fence is None:
                fence = token
            elif token[0] == fence[0] and len(token) >= len(fence):
                fence = None
            continue
        if fence:
            continue
        line = re.sub(r"(`+).*?\1", "", line)
        for match in re.finditer(r"(?<!\\)\[[^\]]*\]\(\s*", line):
            yield number, link_target(line[match.end():])
        definition = re.match(r"^\s*\[[^\]]+\]:\s*", line)
        if definition:
            yield number, link_target(line[definition.end():])


def links_to_tracked_file(root, source, tracked):
    try:
        target = source.resolve()
    except (OSError, RuntimeError):  # link loop
        return False
    if not target.is_relative_to(root) or not target.is_file():
        return False
    return target.relative_to(root).as_posix() in tracked


def check(root):
    root = root.resolve()
    files = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).split(b"\0")
    tracked = {raw.decode("utf-8") for raw in files if raw}
    errors = []
    for relative in sorted(tracked):
        source = root / relative
        if source.suffix != ".md":
            continue
        if source.is_symlink():
            # A link to a tracked regular file in this repository is skipped: the
            # target is inspected under its own name. Any other link is never read.
            if not links_to_tracked_file(root, source, tracked):
                errors.append(f"{relative}: symlink documentation is not inspected")
            continue
        if not source.is_file():
            continue
        content = source.read_text(encoding="utf-8")
        for line, target in destinations(content):
            url = urlsplit(target)
            if url.scheme or url.netloc or not url.path:
                continue
            # Leading slash in repository Markdown resolves from the repo root.
            path = unquote(url.path)
            destination = (root / path.lstrip("/")) if path.startswith("/") else (source.parent / path)
            if not destination.exists():
                errors.append(f"{relative}:{line}: missing link destination: {target}")
        if not is_dated_record(relative):
            for line, cmd in retired_commands(content):
                errors.append(
                    f"{relative}:{line}: retired command {cmd}; use /openspec-* instead"
                )
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    errors = check(args.root)
    for error in errors:
        print(error)
    print(f"Documentation links: {'FAIL' if errors else 'PASS'}")
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
