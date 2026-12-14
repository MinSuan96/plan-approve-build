"""Docs-integrity regression tests (gate: ``PAB_DOCS=1`` — see conftest.py).

These pin the invariants the docs-consolidation issue established, so a
later change cannot silently re-break them:

1. **No stale references** — the old root-level ``ARCHITECTURE.md`` /
   ``SETUP.md`` were moved into ``docs/``; every reference in the tree
   (README, compose comments, ``.env.example``, ``mcp_server.py``
   docstrings) was updated. A regression here means a doc link rot the
   next reader hits. (This module's own directory is exempt from that
   scan — the needles necessarily live in it; see the test.)
2. **Every local link/anchor resolves** — markdown links and heading
   anchors across every tracked ``.md`` file, using GitHub's slug rules
   (lowercase, punctuation stripped, EACH whitespace char -> one hyphen,
   no collapsing — em dashes are stripped, so ``todo — hardcoded`` slugs
   to ``todo--hardcoded``).
3. **The human/machine split survives** — every numbered section of
   ``docs/architecture.md`` keeps its ``### Overview`` (human) and
   ``### Details`` (machine) subsections, per the issue's requirement.
4. **The test table stays in sync** — ``docs/architecture.md`` §12's test
   table names every unit test module, and the live-suite module count it
   states matches ``tests/live/`` (the issue's own drift finding).
5. **The indexes are complete** — ``docs/README.md`` links every top-level
   doc; ``docs/todo/README.md`` links every todo document.
6. **setup.md covers the mandated topics** — unit tests, live tests, the
   dev/test/prod servers, OpenCode configuration, and the MCP servers.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DOCS = REPO / "docs"
ARCH = DOCS / "architecture.md"
SETUP = DOCS / "setup.md"

# This module's own directory. The stale-reference scan EXEMPTS it: the
# scan's needles necessarily live in it (the STALE_REFS constant below, this
# module's and conftest.py's docstrings), so scanning it would fail on
# itself — always, with the gate open. The invariant is about the tree, not
# the test that pins it.
SELF_DIR = Path(__file__).resolve().parent

# Tool-managed / generated directories — never scanned.
EXCLUDE_DIRS = {".agents", "node_modules", ".venv", ".git", "__pycache__", ".next"}

# The pre-consolidation doc names — the issue moved both into docs/.
STALE_REFS = ("ARCHITECTURE.md", "SETUP.md")

LINK_RE = re.compile(r"\[([^\]]*)\]\(([^)\s]+)\)")


def tracked_files() -> list[Path]:
    """Every tracked file outside the tool-managed/generated directories."""
    out = subprocess.run(
        ["git", "ls-files"],
        cwd=REPO,
        capture_output=True,
        encoding="utf-8",
        check=True,
    )
    files: list[Path] = []
    for rel in out.stdout.splitlines():
        if any(part in EXCLUDE_DIRS for part in Path(rel).parts):
            continue
        p = REPO / rel
        if p.is_file():
            files.append(p)
    return files


def markdown_files() -> list[Path]:
    return [p for p in tracked_files() if p.suffix == ".md"]


def strip_fences(text: str) -> str:
    """Drop fenced code blocks — a link inside them is an example, not a
    navigation target."""
    return re.sub(r"^```.*?^```", "", text, flags=re.S | re.M)


def slugify(heading: str) -> str:
    """GitHub's anchor slug: lowercase, strip everything that is not a word
    char, whitespace, or hyphen, then EACH whitespace char becomes one
    hyphen (no collapsing — two spaces yield two hyphens)."""
    s = heading.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    return re.sub(r"\s", "-", s)


def headings(text: str) -> set[str]:
    return {slugify(m.group(1)) for m in re.finditer(r"^#{1,6}\s+(.*)$", text, re.M)}


def local_links(doc: Path) -> list[tuple[str, str]]:
    """(raw target, path part, anchor part) for every non-external link in
    the doc, fences excluded."""
    text = strip_fences(doc.read_text(encoding="utf-8"))
    out: list[tuple[str, str, str]] = []
    for m in LINK_RE.finditer(text):
        target = m.group(2)
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        path_part, _, frag = target.partition("#")
        out.append((target, path_part, frag))
    return out


# -- 1. stale references --------------------------------------------------------


def test_no_stale_root_doc_references():
    """The old root-level ARCHITECTURE.md / SETUP.md must not be referenced
    anywhere in the tracked tree (they live at docs/architecture.md and
    docs/setup.md now).

    This module's own directory is exempt — the scan's needles live in it
    (the ``STALE_REFS`` constant, this module's and conftest.py's docstrings),
    so including it would fail on itself. Everything else is scanned, and a
    stale reference injected into ANY other tracked file fails this test."""
    hits: list[str] = []
    for p in tracked_files():
        if p.is_relative_to(SELF_DIR):
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary (lock images, compiled assets, ...)
        for needle in STALE_REFS:
            if needle in text:
                hits.append(f"{p.relative_to(REPO)}: references {needle}")
    assert not hits, (
        "stale references to the pre-consolidation docs:\n" + "\n".join(hits)
    )


# -- 2. links & anchors ---------------------------------------------------------


def test_all_local_links_and_anchors_resolve():
    """Every local link in every tracked markdown file resolves to an
    existing file, and every anchor fragment matches a heading slug
    (GitHub rules) in the target file."""
    errors: list[str] = []
    for doc in markdown_files():
        rel = doc.relative_to(REPO)
        anchors = headings(doc.read_text(encoding="utf-8"))
        for target, path_part, frag in local_links(doc):
            if path_part:
                resolved = (doc.parent / path_part).resolve()
                if not resolved.exists():
                    errors.append(f"{rel}: missing file -> {target}")
                    continue
                if frag and resolved.suffix == ".md":
                    other = headings(resolved.read_text(encoding="utf-8"))
                    if frag.lower() not in other:
                        errors.append(f"{rel}: missing anchor -> {target}")
            elif frag and frag.lower() not in anchors:
                errors.append(f"{rel}: missing self-anchor -> {target}")
    assert not errors, "broken links:\n" + "\n".join(errors)


# -- 3. the human/machine split ------------------------------------------------


def test_architecture_sections_have_overview_and_details():
    """Every numbered ``## N.`` section of docs/architecture.md carries a
    ``### Overview`` (human) and a ``### Details`` (machine) subsection —
    the issue's per-section requirement."""
    lines = ARCH.read_text(encoding="utf-8").splitlines()
    sections: list[tuple[int, str, str]] = []  # (start line, number, title)
    heading_re = re.compile(r"^## (\d+)\. (.+)$")
    for i, line in enumerate(lines):
        m = heading_re.match(line)
        if m:
            sections.append((i, m.group(1), m.group(2)))
    assert len(sections) >= 12, (
        f"expected 12 numbered sections, found {len(sections)}"
    )
    sub_re = re.compile(r"^### (.+)$")
    problems: list[str] = []
    for idx, (start, num, title) in enumerate(sections):
        end = sections[idx + 1][0] if idx + 1 < len(sections) else len(lines)
        subs = {m.group(1) for line in lines[start:end] if (m := sub_re.match(line))}
        if "Overview" not in subs or "Details" not in subs:
            problems.append(f"section {num} ({title}): has {sorted(subs)}")
    assert not problems, (
        "architecture sections missing the Overview/Details split:\n"
        + "\n".join(problems)
    )


# -- 4. the test table stays in sync -------------------------------------------


def test_architecture_test_table_covers_unit_suite():
    """§12's test table names every unit test module — the drift the issue
    itself found (three files missing from the old table) must not return."""
    text = ARCH.read_text(encoding="utf-8")
    unit = sorted(p.name for p in (REPO / "tests").glob("test_*.py"))
    unit.append("mock_opencode.py")
    missing = [name for name in unit if name not in text]
    assert not missing, f"architecture.md §12 does not mention: {missing}"


def test_architecture_live_suite_count_matches():
    """The live-suite module count stated in §12 matches tests/live/."""
    text = ARCH.read_text(encoding="utf-8")
    count = len(list((REPO / "tests" / "live").glob("test_*.py")))
    assert f"{count} modules" in text, (
        f"architecture.md does not state the live-suite count "
        f"({count} modules in tests/live/)"
    )


# -- 5. the indexes are complete ------------------------------------------------


def _link_targets(doc: Path) -> set[str]:
    return {target for target, _, _ in local_links(doc)}


def test_docs_index_lists_every_top_level_doc():
    """docs/README.md links architecture.md, setup.md, and the todo index."""
    targets = _link_targets(DOCS / "README.md")
    missing = [
        rel for rel in ("architecture.md", "setup.md", "todo/README.md")
        if rel not in targets
    ]
    assert not missing, f"docs/README.md does not link: {missing}"


def test_todo_index_lists_every_todo_doc():
    """docs/todo/README.md links every document in docs/todo/."""
    todo_dir = DOCS / "todo"
    targets = _link_targets(todo_dir / "README.md")
    missing = [
        p.name for p in sorted(todo_dir.glob("*.md"))
        if p.name != "README.md" and p.name not in targets
    ]
    assert not missing, f"docs/todo/README.md does not link: {missing}"


# -- 6. setup.md covers the mandated topics ------------------------------------


def test_setup_covers_required_topics():
    """The issue mandated setup.md cover: unit tests, live tests, the dev /
    test / production servers, OpenCode configuration, and the MCP servers.
    Pin their headings so a rewrite cannot drop a topic silently."""
    text = SETUP.read_text(encoding="utf-8")
    heads = "\n".join(
        m.group(1).lower() for m in re.finditer(r"^#{2,3}\s+(.*)$", text, re.M)
    )
    required = {
        "unit tests": "unit tests",
        "live tests": "live",
        "dev server": "dev server",
        "test server": "test server",
        "production server": "production server",
        "opencode configuration": "opencode",
        "mcp servers": "mcp",
    }
    missing = [topic for topic, needle in required.items() if needle not in heads]
    assert not missing, f"setup.md headings are missing the topics: {missing}"
