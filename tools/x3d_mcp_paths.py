# SPDX-FileCopyrightText: 2026 HagopJay
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Find places in this repository that reach x3d_mcp through a path it no longer has.

    python3 tools/x3d_mcp_paths.py [<x3d_mcp checkout>]

x3d_mcp moved its package from src/ to src/x3d_mcp/ on 15 December 2026. Here nothing turned red: the tests that read
its schemas skip when the file is missing, so they stopped checking without saying so.

Without a checkout, only the old layout is reported. With one, every named path must exist in it, so the next move is
reported too. A copy vendored inside another repository (vendor/x3d_mcp) has its own layout and is left alone, and so
is a file that imports from both layouts. Reads text only. Exit 0 clean, 1 findings, 2 the check could not run.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUFFIXES = {".py", ".sh", ".yml", ".yaml", ".toml"}
SKIP = {".git", "node_modules", "vendor", "__pycache__", ".venv", "venv"}
SELF = {"tools/x3d_mcp_paths.py", "tests/test_x3d_mcp_paths.py"}   # both quote the old layout on purpose

JOIN = r"""(?:/|["']\s*[/,]\s*["'])"""   # a/b, "a" / "b" and "a", "b" all name the same path
PATH = re.compile(rf"(?<!vendor/)\bx3d_mcp{JOIN}(src(?:{JOIN}[\w.-]+)+)")
OLD_IMPORT = re.compile(r"^\s*(?:from|import)\s+(?:src\.)?(validation|x3d_utils)\b")
NEW_IMPORT = re.compile(r"^\s*(?:from|import)\s+x3d_mcp\.(?:validation|x3d_utils)\b", re.M)


def findings(repo: Path, checkout: Path | None = None) -> tuple[int, list[str]]:
    """Return how many files were read and one line per stale reference."""
    read, stale = 0, []
    for path in sorted(repo.rglob("*")):
        name = path.relative_to(repo)
        if path.suffix not in SUFFIXES or SKIP & set(name.parts) or name.as_posix() in SELF or not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        read += 1
        both_layouts = NEW_IMPORT.search(text)
        for number, line in enumerate(text.splitlines(), 1):
            for match in PATH.finditer(line):
                named = re.sub(JOIN, "/", match.group(1))
                gone = not (checkout / named).exists() if checkout else not named.startswith("src/x3d_mcp")
                if gone:
                    stale.append(f"{name.as_posix()}:{number} names {named}")
            if OLD_IMPORT.match(line) and not both_layouts:
                stale.append(f"{name.as_posix()}:{number} imports from the old layout: {line.strip()}")
    return read, stale


def load_schema(path):
    """Compile an x3d_mcp XSD without the network: it imports the XML-signature schema from w3.org, bundled beside it."""
    from lxml import etree

    class Bundled(etree.Resolver):
        def resolve(self, url, public_id, context):
            copy = Path(path).with_name(url.rsplit("/", 1)[-1])
            return self.resolve_filename(str(copy), context) if url.startswith("http") and copy.is_file() else None

    parser = etree.XMLParser()
    parser.resolvers.add(Bundled())
    return etree.XMLSchema(etree.parse(str(path), parser))


def main(argv: list[str]) -> int:
    checkout = Path(argv[0]) if argv else None
    if checkout and not (checkout / "src").is_dir():
        print(f"{checkout} is not an x3d_mcp checkout (no src/ folder)")
        return 2
    read, stale = findings(ROOT, checkout)
    print("\n".join([*stale, f"read {read} files, {len(stale)} stale references"]))
    return 2 if not read else 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
