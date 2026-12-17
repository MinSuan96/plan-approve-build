"""Static pin for the node-output copy buttons + the raw-markdown view.

The live suite (``tests/live/test_dashboard_node_output_copy.py``) proves the
rendered behavior against a running stack; this test pins the source-level
contract so the wiring cannot drift when the live gate is closed:

- the five agentic kinds (plan/implement/review/test/pr) render their output
  through ``MarkdownOutput`` (copy button + Show raw/Show rendered toggle),
  while the issue description and the "Previous runs" entries' FALLBACK
  render keep the plain ``Markdown`` renderer (untouched on purpose);
- the "Previous runs" entries show the run's FULL output DIRECTLY: each
  entry lazy-loads its run's store side item on expand (``PreviousRunEntry``
  + ``useFullOutput`` — the old nested ``FullOutputSection`` is gone),
  agent kinds render through ``Markdown`` and shell kinds through a wrapping
  ``<pre>``, the metadata line carries command/chars/exit, and the
  "(capped at 2MB)" marker survives ONLY for legacy truncated items;
- ``useFullOutput`` guards the in-flight race: the hook resets when the
  requested storeKey changes under the instance (an entry's identity can
  transform in place — stale in-flight -> archived), and ``load`` drops its
  result (no state commit) when a key change happened since it started, so a
  stale fetch can neither render under the new key nor block the fresh
  fetch's idle gate;
- ``copy-button.tsx`` is the shared ``CopyButton``: a real ``<button>`` with
  the ``role="status"`` live region (announcing success AND failure),
  IconCopy/IconCheck feedback, the >=40px touch target, and the clipboard
  API + execCommand fallback (``copyText``);
- ``markdown-output.tsx`` defaults to rendered mode, toggles with
  ``aria-pressed``, and shows the raw source in a WRAPPING ``<pre>`` (partial
  copy without sideways scroll at ~360px);
- ``ShellOutputToggle`` (verify/deploy) carries the "Copy full output"
  button that stops propagation (the whole block is clickable), is disabled
  while loading, announces the missing-item failure, and copies the FULL
  store side item — ``useFullOutput``'s ``load()`` resolves to the item (or
  null) so the copy awaits the fresh text, never the truncated preview.
"""

from __future__ import annotations

import re
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"
_COPY_BUTTON = _DASHBOARD / "components" / "copy-button.tsx"
_MARKDOWN_OUTPUT = _DASHBOARD / "components" / "markdown-output.tsx"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_agentic_panels_render_markdown_output() -> None:
    """Each agentic kind's output goes through MarkdownOutput (copy + raw
    view) — the state field carries the FULL output, so the copy button's
    source is the complete text, never a truncated view."""
    page = _read(_PAGE)
    assert 'import { MarkdownOutput } from "@/components/markdown-output";' in page
    for field in (
        "plan",
        "implement_summary",
        "review_summary",
        "test_output",
        "pr_description",
    ):
        assert f"<MarkdownOutput content={{values.{field}}} />" in page, (
            f"the {field} output must render through MarkdownOutput — the "
            "agentic-node copy button + raw-markdown toggle"
        )


def test_issue_description_and_history_keep_plain_markdown() -> None:
    """Out of scope on purpose: the issue-description panel and the
    "Previous runs" entries' FALLBACK render (preview shown while loading
    and when the full text is unavailable) keep the plain Markdown renderer."""
    page = _read(_PAGE)
    assert "<Markdown content={values.issue} />" in page
    assert "<Markdown content={entry.output} />" in page
    # MarkdownOutput is used for exactly the five agentic outputs — no more.
    assert page.count("<MarkdownOutput") == 5, (
        "MarkdownOutput belongs to the five agentic panels only"
    )


def test_previous_runs_entry_lazy_loads_full_output() -> None:
    """The previous-run cards show the FULL output directly: each entry
    lazy-loads its run's store side item on expand (per-run key
    ``<stage_id>#<run>``, the plain ``<stage_id>`` key for the stale
    in-flight entry), agent kinds render through ``Markdown`` and shell
    kinds through a WRAPPING ``<pre>`` (no sideways scroll at ~360px), the
    metadata line carries command/chars/exit, the "(capped at 2MB)" marker
    stays ONLY for legacy truncated items, the old nested
    ``FullOutputSection`` disclosure is gone, and an entry whose identity
    TRANSFORMS in place (stale in-flight -> archived at the same index when
    the rerun completes) RESETS its loaded state — it never renders the
    superseded run's full text under the transformed entry."""
    page = _read(_PAGE)
    assert "function PreviousRunEntry" in page
    assert "function FullOutputSection" not in page, (
        "the nested Full output disclosure must not survive — the entry "
        "shows the full output directly"
    )
    # Lazy-load wiring: the entry mirrors its <details> open state and an
    # effect keyed on (open, storeKey) drives the load — so a transformed
    # entry refetches under its NEW key right away.
    assert "useFullOutput(threadId, storeKey ?? \"\")" in page
    assert "`${stageId}#${entry.run}`" in page
    assert re.search(
        r"if \(open && status === \"idle\" && storeKey\) void load\(\);", page
    ), "the load rides an effect on (open, storeKey), not the toggle event"
    # The transformation reset: the hook tracks the key its state belongs to
    # and resets to idle when the requested key changes under the instance.
    assert "storeKey !== trackedKey" in page, (
        "a transformed entry (stale in-flight -> archived) must reset its "
        "loaded state — the superseded run's item must never render under it"
    )
    # The stale in-flight (unarchived) entry lazy-loads the PLAIN
    # <stage_id> key — the superseded run's item (the archive + the new
    # latest-run item only land when the node RETURNS).
    assert re.search(r"entry\.unarchived\s*\?\s*stageId\b", page), (
        "the unarchived (stale in-flight) entry must lazy-load the plain "
        "<stage_id> key — the superseded run's full output"
    )
    assert "kind={stage.kind}" in page, "the stage kind picks the renderer"
    assert "AGENT_STAGE_KINDS.has(kind)" in page
    assert "whitespace-pre-wrap" in page, (
        "the shell-kind full-output <pre> must wrap — no horizontal scroll"
    )
    # The honest fallback notes survive (preview + note when the full text
    # is unavailable or the entry is legacy-truncated).
    assert "Loading full output…" in page
    assert "Full output not available for this run." in page
    assert "Preview truncated — the full output of this run is not" in page
    # The metadata line: command + chars + exit; the cap marker is for
    # LEGACY truncated items only.
    assert "item.chars.toLocaleString()" in page
    assert "(capped at 2MB)" in page


def test_full_output_load_drops_stale_results() -> None:
    """The in-flight race guard (stale-window transformation): a load started
    under one storeKey must NEVER commit its result after the instance's key
    changed under it — the entry's fetch can still be running when the rerun
    completes and the entry transforms. ``useFullOutput`` bumps a generation
    counter on the key-change reset, and ``load`` captures it at start and
    drops ALL state commits (item / status / error) when it is no longer
    current — a stale result can neither render under the new key nor occupy
    the 'loaded' state that would block the fresh fetch's idle gate."""
    page = _read(_PAGE)
    # The generation ref, bumped by the render-time key-change reset.
    assert "const generation = useRef(0);" in page
    assert "generation.current += 1;" in page, (
        "the key-change reset must bump the generation — in-flight loads from "
        "the old key are stale the moment the entry transforms"
    )
    # The load captures its generation and drops the result when stale ...
    assert "const gen = generation.current;" in page
    assert "const dropped = () => gen !== generation.current;" in page
    # ... in BOTH continuations: the success path (after the store search)
    # AND the error path (a stale failure must not commit either).
    assert page.count("if (dropped()) return null;") == 2, (
        "both the success and the error continuation must drop a stale result"
    )
    # The guard sits BEFORE the commits: the store search's result is checked
    # before it is looked up/committed (the anchor is the hook's OWN outputs-
    # namespace search — the page has other storeSearch calls).
    search_at = page.index('await storeSearch(["pipeline", "outputs", threadId], 500)')
    guard_at = page.index("if (dropped()) return null;", search_at)
    set_item_at = page.index("setItem(found);", search_at)
    assert search_at < guard_at < set_item_at, (
        "the stale check must run after the fetch and before the commit"
    )


def test_copy_button_live_region_touch_target_and_fallback() -> None:
    """The shared CopyButton: real <button>, role="status" live region
    (success AND failure), IconCopy -> IconCheck feedback, >=40px touch
    target, unmount timer cleanup, and the clipboard fallback."""
    src = _read(_COPY_BUTTON)
    assert 'type="button"' in src
    assert 'role="status"' in src
    assert "IconCopy" in src and "IconCheck" in src
    assert "min-h-10" in src, "copy button must keep the >=40px touch target"
    assert "copyText" in src, "must go through copyText (clipboard API + execCommand fallback)"
    assert "clearTimeout" in src, "the feedback timer must be cleaned up on unmount"
    # getText returning null == unavailable text -> the failure message.
    assert "failureMessage" in src


def test_markdown_output_raw_toggle() -> None:
    """MarkdownOutput: rendered by default, aria-pressed toggle, raw mode is
    a WRAPPING pre (partial copy, no horizontal scroll at ~360px), and the
    view falls back to rendered when the content changes (a new run lands) —
    raw mode remembers its content, no reset effect."""
    src = _read(_MARKDOWN_OUTPUT)
    assert "Show raw" in src and "Show rendered" in src
    assert "aria-pressed" in src
    assert "min-h-10" in src
    assert "whitespace-pre-wrap" in src and "break-words" in src, (
        "the raw view must wrap — no sideways scroll on narrow viewports"
    )
    assert "Markdown" in src, "rendered mode reuses the shared Markdown renderer"
    assert "rawFor" in src, (
        "raw mode must remember its content — a new run's text falls back "
        "to the rendered view"
    )
    # The copy button copies the full content string.
    assert "CopyButton" in src and "content" in src


def test_shell_toggle_copies_full_output_not_preview() -> None:
    """ShellOutputToggle (verify/deploy): the "Copy full output" button is
    visible in both states, stops propagation (the block toggles on click),
    is disabled while loading, announces the missing-item failure, and copies
    the FULL store side item via load()'s resolved value — never the preview."""
    page = _read(_PAGE)
    assert 'import { CopyButton } from "@/components/copy-button";' in page
    assert 'label={loading ? "Loading…" : "Copy full output"}' in page
    assert "stopPropagation" in page, (
        "the copy click must not also toggle the clickable output block"
    )
    assert 'failureMessage="Full output not available for this run"' in page
    assert "disabled={loading}" in page
    # load() resolves to the item (or null) so the copy awaits fresh text.
    assert "Promise<FullOutputItem | null>" in page
    assert "async function getFullOutput" in page
    assert "return item.output" in page, (
        "the loaded item's FULL output is the copy source"
    )