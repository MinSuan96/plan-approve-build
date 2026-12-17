"""Static pin for the thread page's pipeline-config resolution (issue #19).

The thread page must show the SAME pipeline a draft/queued issue will run.
Its resolution used to be ONE broad, CAPPED store search (namespace prefix
``pipeline``, limit 300) that looked for the thread's pin AND — for the
NAME-only pins the new-issue page writes for drafts — the config the pin
points at, INSIDE those ≤300 results. Under ``pipeline/*`` live unbounded
namespaces (``outputs/<thread>/<stage>#<run>`` accumulates per run, sessions
and pins hold one item per thread ever created), so on a real deployment the
pin or the config could fall outside the returned page and the display
silently degraded to the ``[plan]`` stub / the default pipeline — and because
the server only upgrades a name-only pin to a {name, config} snapshot when
the issue STARTS, the pipeline "only loaded when they start".

The fix: a targeted, server-mirroring resolver (``lib/thread-config.ts`` —
exact mirror of the server's ``_resolve_config`` in
``src/plan_approve_build/graph.py``, ending at the built-in
``DEFAULT_PIPELINE_CONFIG``, writing NOTHING) plus a targeted ``storeGet``
helper, and the thread page's effect rewritten on top of them.

The live suite (``tests/live/test_draft_queued_pipeline_display.py``) proves
the rendered behavior against a running stack — seeded with >300 filler items
under the ``pipeline`` prefix so the OLD capped search misses the pin/config
(red on origin/main, green with the resolver). This test pins the
source-level contract so the resolver cannot drift back while the live gate
is closed:

- the thread page resolves through ``resolveThreadConfig`` and never runs the
  broad ``storeSearch(["pipeline"], ...)`` scan again, and never treats a
  null ``stages`` as a post-resolution state (the ``[plan]`` stub survives
  ONLY as the transient pre-load placeholder);
- ``lib/thread-config.ts`` mirrors the server's resolution order, ends its
  chain at ``DEFAULT_PIPELINE_CONFIG`` (no stub), and performs NO store
  writes — a read must never (re-)create a pin (the server's
  ``_resolve_config(pin_writes=False)`` contract);
- ``lib/store.ts`` carries the targeted single-item GET helper (404 -> null).
"""

from __future__ import annotations

import re
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_THREAD_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"
_THREAD_CONFIG = _DASHBOARD / "lib" / "thread-config.ts"
_STORE = _DASHBOARD / "lib" / "store.ts"


def test_thread_page_resolves_through_the_shared_resolver() -> None:
    page = _THREAD_PAGE.read_text(encoding="utf-8")
    assert 'import { resolveThreadConfig } from "@/lib/thread-config";' in page, (
        "the thread page must resolve its pipeline through lib/thread-config "
        "(the server-mirroring resolver) — a local resolution copy is what "
        "drifted from the server and broke draft/queued display"
    )
    assert "await resolveThreadConfig(threadId)" in page, (
        "the config effect must call resolveThreadConfig(threadId)"
    )
    assert "setStages(resolved.config.stages ?? null)" in page, (
        "stages must come from the resolver's config (never null after the "
        "first resolution — the resolver ends at the built-in default)"
    )
    assert "setConfigName(resolved.label)" in page, (
        "the header chip's config name must come from the resolver"
    )
    # The broad, capped pipeline-prefix scan is GONE: every remaining
    # storeSearch call on the page is namespace-targeted (pins/configs/meta/
    # queue/outputs/<thread>/...). The bare ["pipeline"] prefix is what made
    # the old resolution order-dependent on unrelated accumulated items.
    assert not re.search(r'storeSearch\(\s*\[\s*"pipeline"\s*\]', page), (
        "the broad storeSearch([\"pipeline\"], ...) scan must not come back — "
        "unbounded pipeline/* namespaces push the pin/config outside its "
        "capped page (issue #19's root cause)"
    )


def test_thread_page_has_no_post_resolution_stub_state() -> None:
    page = _THREAD_PAGE.read_text(encoding="utf-8")
    assert "setStages(null)" not in page, (
        "a null `stages` must never be a post-resolution state — the old "
        "error path re-stubbed the page to the [plan] placeholder, which "
        "matched no runnable pipeline; the resolver degrades to the built-in "
        "DEFAULT_PIPELINE_CONFIG instead"
    )
    # The stub survives ONLY as the transient pre-load placeholder: the
    # loading window and the panel mapping keep their `?? FALLBACK_STAGES`
    # fallbacks (stageList + the panel list), and the comment says so.
    assert "const stageList = stages ?? FALLBACK_STAGES;" in page, (
        "FALLBACK_STAGES must remain the transient pre-load placeholder for "
        "the derived stage list"
    )
    assert "{(stages ?? FALLBACK_STAGES).map((stage) => {" in page, (
        "the node panels must keep the transient pre-load fallback"
    )


def test_thread_config_resolver_mirrors_the_server_and_writes_nothing() -> None:
    src = _THREAD_CONFIG.read_text(encoding="utf-8")
    assert "export async function resolveThreadConfig" in src, (
        "lib/thread-config.ts must export resolveThreadConfig"
    )
    assert "export interface ResolvedThreadConfig" in src, (
        "the resolver's result shape (config/label/builtin) is part of its "
        "contract"
    )
    # The mirror: the server's resolution order, step for step (the pin's
    # snapshot/name/legacy-version, the default pointer, the legacy latest
    # pointer) — and the built-in baseline as the LAST resort.
    assert '["pipeline", "pins"]' in src, "the resolver must read the thread's pin"
    assert '["pipeline", "configs"]' in src, (
        "a name-only pin must resolve its config by an exact targeted GET"
    )
    assert '["pipeline", "versions"]' in src, "legacy version pins must still resolve"
    assert '["pipeline", "meta"]' in src, (
        "the default/latest pointer fallbacks must still resolve"
    )
    assert "_resolve_config" in src, (
        "the resolver must document the server function it mirrors "
        "(src/plan_approve_build/graph.py::_resolve_config)"
    )
    assert "return { config: DEFAULT_PIPELINE_CONFIG" in src, (
        "the chain must END at the built-in DEFAULT_PIPELINE_CONFIG — the "
        "[plan] stub matched no runnable pipeline"
    )
    # No store writes: a read must never (re-)create a pin (the server's
    # pin_writes=False contract). The module only GETs.
    assert "storePut" not in src, "the resolver must not write to the store"
    assert "storeDelete" not in src, "the resolver must not delete from the store"
    assert "storeSearch" not in src, (
        "the resolver must use targeted GETs, not namespace searches"
    )
    assert not re.search(r'method:\s*"(PUT|POST|DELETE|PATCH)"', src), (
        "the resolver must not issue any non-GET store call"
    )


def test_store_get_helper_targets_a_single_item() -> None:
    src = _STORE.read_text(encoding="utf-8")
    assert "export async function storeGet" in src, (
        "lib/store.ts must carry the targeted single-item GET helper — the "
        "resolver's cap-free alternative to the broad searches"
    )
    assert "res.status === 404" in src, (
        "storeGet must resolve a missing item to null (404), not throw — a "
        "404 at any resolution step degrades to the next step"
    )
