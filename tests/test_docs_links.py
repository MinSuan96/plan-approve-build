"""Link-integrity guard for the repo's documentation (issue #40).

The docs restructure moved SETUP.md -> docs/setup.md and ARCHITECTURE.md ->
docs/architecture.md and rewired every cross-link (the README table of
contents, setup <-> architecture section anchors, the docs/todo
cross-references). Nothing else in the repo checks that a doc link still
resolves — a future move or rename would silently 404 on GitHub. This test
pins the invariant for every markdown file in the repo's documentation set:

- every relative link target points at an existing file, with the exact
  casing GitHub's Linux renderer requires (a ``docs/Setup.md`` link passes
  on a Windows checkout but 404s on GitHub — the walk below compares
  against the real directory entries instead of trusting ``Path.resolve()``,
  which rewrites the case of existing segments on Windows);
- every ``#anchor`` resolves to a real heading in the target file using
  GitHub's slug rules: lowercase, punctuation/symbols stripped (unicode
  letters, digits, ``_`` and ``-`` kept), every space -> one hyphen (no
  collapsing, so "Entry point & config resolution" slugs to
  ``2-entry-point--config-resolution``), code-span CONTENT kept in the slug
  ("### Deploy checkout sync (`sync_deploy_checkout`)" ->
  ``#deploy-checkout-sync-sync_deploy_checkout``), duplicate headings
  suffixed ``-1``/``-2``.

Scope notes:

- ``.agents/skills/**`` is third-party skill content managed by the skills
  CLI and ``dashboard/node_modules`` is build state — neither is repo
  documentation, so neither is checked. ``docs/report/`` (incident reports)
  IS checked — it is documentation like any other.
- Fenced code blocks and inline code spans never contain real links (GitHub
  doesn't render them as links either) and are skipped for LINK extraction.
  Headings, however, are taken from fence-stripped text with code spans
  KEPT, because GitHub's slugger keeps code-span content in heading slugs.
- External targets (``http(s):``, ``mailto:``, ...) are not verifiable
  offline and are skipped — this guard is about the docs' internal wiring.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]

# The repo's documentation set (globs relative to the repo root).
_DOC_GLOBS = (
    "README.md",
    "AGENTS.md",
    "docs/**/*.md",
    "dashboard/*.md",
)

_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})[ \t]+(?P<text>.+?)[ \t#]*$", re.M)
_LINK_RE = re.compile(r"\[(?P<label>[^\]\n]*)\]\(\s*(?P<target>[^)\n]*?)\s*\)")
_BACKTICK_RUN_RE = re.compile(r"`+")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")

_SLUG_CACHE: dict[Path, set[str]] = {}


def _doc_files() -> list[Path]:
    """Every markdown file in the repo's documentation set."""
    files: list[Path] = []
    for pattern in _DOC_GLOBS:
        files.extend(_REPO.glob(pattern))
    return sorted(set(files))


def _blank_code_blocks(text: str) -> str:
    """Blank out fenced code blocks, preserving line count and offsets."""
    out: list[str] = []
    in_fence = False
    fence_char = ""
    for line in text.splitlines():
        m = re.match(r"^\s*(?P<f>```+|~~~+)(?P<info>\S.*)?$", line)
        if m and not in_fence:
            in_fence = True
            fence_char = m.group("f")[0]
            out.append("")
            continue
        if in_fence:
            if re.match(r"^\s*" + re.escape(fence_char * 3) + r"+\s*$", line):
                in_fence = False
            out.append("")
            continue
        out.append(line)
    return "\n".join(out)


def _strip_inline_code(text: str) -> str:
    """Blank inline code spans (a link inside ``code`` is not a link).

    CommonMark rules: a span opens with a run of N backticks and closes with
    the NEXT run of exactly N (spans may use double backticks so the content
    can contain single ones — e.g. ``` ``use `this` `` ```); an unmatched run
    is literal text. Offsets are preserved (spans become spaces) so reported
    line numbers stay correct.
    """
    out: list[str] = []
    pos = 0
    while pos < len(text):
        m = _BACKTICK_RUN_RE.search(text, pos)
        if m is None:
            out.append(text[pos:])
            break
        out.append(text[pos : m.start()])
        run_len = len(m.group(0))
        close: re.Match[str] | None = None
        scan = m.end()
        while scan < len(text):
            cm = _BACKTICK_RUN_RE.search(text, scan)
            if cm is None:
                break
            if len(cm.group(0)) == run_len:
                close = cm
                break
            scan = cm.end()
        if close is not None:
            out.append(" " * (close.end() - m.start()))
            pos = close.end()
        else:
            out.append(m.group(0))
            pos = m.end()
    return "".join(out)


def _slugify(heading_text: str) -> str:
    """GitHub's heading slug: inline formatting -> text, lowercase, strip
    everything that is not a unicode letter/digit/space/``_``/``-``, then
    every space -> one hyphen (consecutive spaces yield consecutive
    hyphens — no collapsing)."""
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading_text)
    t = t.replace("`", "")
    t = t.strip().lower()
    t = re.sub(r"[^\w\s-]", "", t, flags=re.UNICODE)
    return t.replace(" ", "-")


def _heading_slugs(path: Path) -> set[str]:
    """The set of anchor slugs a markdown file's headings produce (with
    GitHub's ``-1``/``-2`` disambiguation for duplicate headings)."""
    if path in _SLUG_CACHE:
        return _SLUG_CACHE[path]
    text = _blank_code_blocks(path.read_text(encoding="utf-8"))
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    for m in _HEADING_RE.finditer(text):
        slug = _slugify(m.group("text"))
        n = counts.get(slug, 0)
        counts[slug] = n + 1
        slugs.add(f"{slug}-{n}" if n else slug)
    _SLUG_CACHE[path] = slugs
    return slugs


def _walk_case_sensitive(base: Path, target: str):
    """Lexically walk a relative link target from ``base`` (no ``resolve()``:
    on Windows it rewrites the case of existing segments, hiding mismatches).
    Returns ``(ok, error, resolved_path)``."""
    cur = base
    walked: list[str] = []
    for seg in re.split(r"[\\/]+", target):
        if seg in ("", "."):
            continue
        if seg == "..":
            cur = cur.parent
            if walked:
                walked.pop()
            continue
        if not cur.is_dir():
            return False, f"'{'/'.join(walked) or base.name}' is not a directory", cur
        exact = next((e for e in cur.iterdir() if e.name == seg), None)
        if exact is not None:
            cur = exact
            walked.append(seg)
            continue
        fuzzy = next((e for e in cur.iterdir() if e.name.lower() == seg.lower()), None)
        if fuzzy is not None:
            return False, f"casing mismatch: '{seg}' exists as '{fuzzy.name}'", cur
        return False, f"missing: {'/'.join(walked + [seg])}", cur
    try:
        cur.relative_to(_REPO)
    except ValueError:
        return False, "link target escapes the repository", cur
    return True, "", cur


def _file_errors(path: Path) -> list[str]:
    """Every broken link/anchor in one markdown file, as readable strings."""
    raw = path.read_text(encoding="utf-8")
    no_fences = _blank_code_blocks(raw)
    # Links come from code-span-free text; headings from fence-stripped text
    # WITH code spans kept (GitHub keeps code-span content in heading slugs).
    text = _strip_inline_code(no_fences)
    own_slugs = _heading_slugs(path)
    errors: list[str] = []
    for m in _LINK_RE.finditer(text):
        target = m.group("target").strip()
        if target.startswith("<") and target.endswith(">"):
            target = target[1:-1]
        target = re.sub(r'\s+"[^"]*"$', "", target)  # drop a link "title"
        if not target or _SCHEME_RE.match(target):
            continue  # empty or external scheme — not verifiable offline
        line = text.count("\n", 0, m.start()) + 1
        where = f"{path.relative_to(_REPO)}:{line}"
        file_part, _, anchor = target.partition("#")
        if not file_part:
            if anchor and anchor not in own_slugs:
                errors.append(f"{where}: same-file anchor '#{anchor}' not found")
            continue
        if file_part.startswith("/"):
            errors.append(f"{where}: absolute link target '{file_part}'")
            continue
        ok, err, resolved = _walk_case_sensitive(path.parent, file_part)
        if not ok:
            errors.append(f"{where}: link '{file_part}' -> {err}")
            continue
        if anchor:
            if resolved.suffix.lower() != ".md":
                errors.append(f"{where}: anchor '#{anchor}' on non-markdown target '{file_part}'")
            elif anchor not in _heading_slugs(resolved):
                errors.append(f"{where}: anchor '#{anchor}' not found in {file_part}")
    return errors


def test_repo_doc_links_resolve() -> None:
    files = _doc_files()
    assert files, "no documentation markdown files found — the doc set moved?"
    errors: list[str] = []
    for path in files:
        errors.extend(_file_errors(path))
    assert not errors, (
        "broken documentation links (file missing, casing mismatch, or dead "
        "anchor — GitHub renders on Linux, so casing must match exactly):\n  "
        + "\n  ".join(errors)
    )
