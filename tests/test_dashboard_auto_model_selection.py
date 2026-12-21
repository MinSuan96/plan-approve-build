"""Static pins for the auto-model selection surfaces (issue #28).

The live suite (``tests/live/``) is gated behind ``PAB_LIVE``; these source-
level pins keep the dashboard contract verifiable server-free, exactly how
the other dashboard changes are protected (see
``tests/test_dashboard_issue_pipeline_label.py``):

- Settings: the "Default model" select is GONE (the system picks from the
  priority list); the curated list renders as an ORDERED list with per-row
  reorder controls; save writes the ordered ``models`` array; the stale
  ``default_model`` item is deleted on save (one-time migration);
- ``model-select.tsx``: the "Auto — system picks" option is gated on a
  NON-EMPTY curated list (issue point 8) and skipped when the current model
  already IS "auto"; ``AUTO_MODEL`` is exported;
- ``model-select.tsx`` (issue #32): the default (empty-value) option shows
  the selected model/config when there is one and renders EMPTY otherwise —
  the misleading "Keep current config" label is gone;
- ``model-select.tsx`` (issue #34): ``hideEmptyHint`` suppresses the
  built-in empty-list hint — the create-issue page renders its OWN warning
  in that state, the gate/escalation cards keep the hint;
- create page (issue #34): an UNTOUCHED picker defaults to "auto" once the
  Settings priority list loads (guarded: create flow only, never a
  deliberate choice, never in edit mode), and an EMPTY list renders the
  "no model selected" warning with the warning palette;
- create page + thread page: no ``default_model`` store reads remain (the
  store default is dead — D3);
- thread page: ``ThreadState.values`` carries ``model_warning`` and the
  warning banner renders from it with the warning palette + both reason
  strings (D8 — the degraded-load notification);
- ``node-drawer.tsx``: the per-node model field's datalist offers the
  "auto" sentinel and the hint explains it (the system picks from the
  Settings priority list).
"""

from __future__ import annotations

import re
from pathlib import Path

_DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"
_SETTINGS_PAGE = _DASHBOARD / "app" / "settings" / "page.tsx"
_MODEL_SELECT = _DASHBOARD / "components" / "model-select.tsx"
_GATE_CARD = _DASHBOARD / "components" / "gate-card.tsx"
_ESCALATION_CARD = _DASHBOARD / "components" / "escalation-card.tsx"
_CREATE_PAGE = _DASHBOARD / "app" / "issues" / "new" / "page.tsx"
_ISSUES_PAGE = _DASHBOARD / "app" / "issues" / "page.tsx"
_THREAD_PAGE = _DASHBOARD / "app" / "issues" / "[id]" / "page.tsx"
_NODE_DRAWER = _DASHBOARD / "components" / "node-drawer.tsx"
_STAGE_SESSIONS = _DASHBOARD / "components" / "stage-sessions.tsx"
_MODEL_WARNING = _DASHBOARD / "lib" / "model-warning.ts"
_ACTIVE_SESSIONS_ROUTE = (
    _DASHBOARD / "app" / "api" / "servers" / "active-sessions" / "route.ts"
)


def test_settings_default_model_select_is_gone() -> None:
    """The standalone default-model setting dies completely (D3): no select,
    no state, no store write for ``default_model`` — the system picks from
    the priority list for "auto" instead."""
    page = _SETTINGS_PAGE.read_text(encoding="utf-8")
    assert 'label="Default model"' not in page
    assert "defaultModel" not in page, (
        "the defaultModel state must be gone — the default-model setting is removed"
    )
    # The save path no longer WRITES the item ...
    assert 'storePut(META_NS, "default_model"' not in page
    # ... and best-effort DELETES the stale one (one-time migration; the
    # backend never reads it anyway).
    assert 'storeDelete(META_NS, "default_model")' in page


def test_settings_auto_model_priority_ordered_list() -> None:
    """The curated list is an ORDERED priority list with per-row reorder
    controls (up/down/remove — phone-safe touch targets), and save writes
    the ordered ``models`` array to pipeline/meta (same key + shape)."""
    page = _SETTINGS_PAGE.read_text(encoding="utf-8")
    assert "Auto model priority" in page, (
        "the section is renamed: the user curates the pool the SYSTEM picks from"
    )
    # The ordered list + the reorder controls.
    assert "moveModel(index, -1)" in page
    assert "moveModel(index, 1)" in page
    assert 'aria-label={`Move ${id} up in priority`}' in page
    assert 'aria-label={`Move ${id} down in priority`}' in page
    # Touch targets >= ~40px (dashboard/AGENTS.md mobile rules).
    assert "min-h-10 min-w-10" in page
    # Save writes the ORDERED array under the existing key + shape.
    assert 'storePut(META_NS, "models", { models: modelSelection })' in page


def test_model_select_auto_option_gating() -> None:
    """The "auto" option appears ONLY when a priority list is curated (issue
    point 8 — hidden when the user picked no models) and is skipped when the
    current model already IS "auto" (no duplicate)."""
    source = _MODEL_SELECT.read_text(encoding="utf-8")
    assert 'export const AUTO_MODEL = "auto"' in source
    # Gated on a NON-EMPTY curated list + not-currently-auto.
    assert "models.length > 0 && currentModel !== AUTO_MODEL" in source
    assert '<option value={AUTO_MODEL}>Auto — system picks</option>' in source
    # The hint copy points at the renamed Settings section.
    assert "Auto model priority" in source
    assert "Issue model picker" not in source


def test_model_select_default_option_is_empty_without_a_current_model() -> None:
    """Issue #32: an untouched picker shows the SELECTED config/model when
    one exists and EMPTY otherwise — the misleading "Keep current config"
    label is gone. The ``value=""`` option itself stays (empty = follow the
    issue's pinned config at all three call sites), and the selected-model
    branch (``${currentModel} (${suffix})``) is unchanged. Issue #34 keeps
    this component contract: the CREATE page no longer DEFAULTS its selection
    to "" (it lifts it to "auto" — see the create-page pin below); the empty
    option remains as the escape hatch and still serves the gate/escalation
    legacy case (a pin with no agent-stage ``work.model``)."""
    source = _MODEL_SELECT.read_text(encoding="utf-8")
    # The misleading label is gone entirely ...
    assert "Keep current config" not in source, (
        "issue #32: the default option must not offer 'Keep current config'"
    )
    # ... the empty-value option remains, showing the selected model when
    # set ...
    assert '<option value="">' in source
    assert "${currentModel} (${suffix})" in source
    # ... and an EMPTY label when no current model is selected (issue: "when
    # no selected config, show empty") — the ternary's other branch.
    assert ': ""' in source


def test_create_page_defaults_the_picker_to_auto_and_warns_when_empty() -> None:
    """Issue #34: the create-issue page's picker no longer sits on a blank
    default — once the Settings priority list loads, an UNTOUCHED create-page
    picker defaults to "auto" (the system picks the least-loaded curated
    model); when the list is EMPTY the page warns ("no model selected")
    instead of offering an "auto" option with no pool to pick from. Edit
    mode is exempt (D1 — resubmitting preserves the thread's pin), and a
    deliberate choice (including a deliberate "") is never overwritten."""
    page = _CREATE_PAGE.read_text(encoding="utf-8")
    # The page reads the curated list itself (the picker's own hook) ...
    assert "useCuratedModels()" in page
    # ... and lifts the default selection to the AUTO_MODEL sentinel, guarded
    # so it only applies to the CREATE flow (edit preserves the pin) and
    # never fights a deliberate user choice.
    assert "setModelChoice(AUTO_MODEL)" in page
    assert "!editId" in page
    assert "!modelTouched" in page
    # The picker's built-in empty hint is suppressed at this call site (the
    # page renders its own warning in that state).
    assert "hideEmptyHint" in page
    # The warning copy (issue: "no model selected please select model in the
    # setting page") + the warning palette (ModelWarningBanner's).
    assert "No model selected" in page
    assert "please select a model in the settings page" in page
    assert "border-warning/40 bg-warning/5" in page
    # The old hint's claim is GONE — the default no longer follows the
    # config; the new copy says the default IS "auto".
    assert "The default follows the config" not in page


def test_gate_and_escalation_cards_keep_the_builtin_empty_hint() -> None:
    """Issue #34 (D3): the hint suppression is scoped to the create page —
    the gate/escalation cards keep the picker's built-in "No other models
    curated" hint (a live test waits for that string on the gate card)."""
    for card in (_GATE_CARD, _ESCALATION_CARD):
        source = card.read_text(encoding="utf-8")
        assert "hideEmptyHint" not in source, (
            f"{card.name}: the cards must NOT suppress the built-in hint"
        )


def test_create_and_thread_pages_drop_the_store_default_read() -> None:
    """The store default is dead (D3): neither page reads ``default_model``
    from pipeline/meta any more — the create page's picker follows the
    config, the thread page's current model comes from the pin only."""
    create = _CREATE_PAGE.read_text(encoding="utf-8")
    thread = _THREAD_PAGE.read_text(encoding="utf-8")
    assert "default_model" not in create
    assert "default_model" not in thread


def test_thread_page_model_warning_banner() -> None:
    """D8: the thread page renders the degraded-load warning from the
    polled state — ``ThreadState.values`` carries ``model_warning``, the
    banner uses the warning palette, and both fallback reasons have their
    own copy."""
    page = _THREAD_PAGE.read_text(encoding="utf-8")
    # The state channel is typed ...
    assert "model_warning?:" in page
    # ... and rendered from it (live indicator, no extra plumbing).
    assert "values.model_warning" in page
    assert "ModelWarningBanner" in page
    # The warning palette (the queue-paused banner's) + mobile wrapping.
    assert "border-warning/40 bg-warning/5" in page
    assert "min-w-0" in page
    # Both reasons carry their own copy.
    assert "every model on the server is busy" in page
    assert "no idle model is usable right now" in page
    assert "all_in_use" in page


def test_thread_page_dismisses_and_rechecks_the_model_warning() -> None:
    """Issue #45: a manual model choice and the interval re-check both write
    the store-backed dismissal; the re-check is ACTIVE-check only and never
    calls a model-generation endpoint."""
    page = _THREAD_PAGE.read_text(encoding="utf-8")
    assert "dismissModelWarning(" in page
    assert "MODEL_RECHECK_INTERVAL_MS" in page
    assert "/api/servers/active-sessions" in page
    assert '"user_choice"' in page
    assert '"recheck_cleared"' in page
    assert "MODEL_WARNING_NS" in page
    assert "removeSideItems([...MODEL_WARNING_NS])" in page
    # The banner's controls are human- AND machine-readable: the button's
    # visible text is a literal ampersand (not a JSX entity) and the compact
    # picker carries an aria-label (no visible label in the control row).
    assert '"Apply & dismiss"' in page
    assert 'ariaLabel="Model to apply to this issue\'s agent stages"' in page


def test_issues_page_delete_sweeps_the_model_warning_dismissal() -> None:
    """The consolidated /issues page deletes threads through its own
    ``deleteThreadSafely`` (single + bulk paths), so its side-item sweep must
    include ``pipeline/model_warnings`` too — otherwise list-page deletions
    orphan the dismissal item."""
    source = _ISSUES_PAGE.read_text(encoding="utf-8")
    start = source.index("async function deleteThreadSafely")
    end = source.index("async function confirmDelete", start)
    segment = source[start:end]
    assert re.search(
        r'\[\s*"pipeline",\s*"model_warnings"\s*\]', segment
    ), segment
    # The existing per-thread namespaces stay in the same sweep.
    for namespace in ("sessions", "outputs", "events", "nodes"):
        assert re.search(
            rf'\[\s*"pipeline",\s*"{namespace}"\s*\]', segment
        ), namespace


def test_thread_page_model_metadata_merges_live_tracking() -> None:
    """The metadata row merges the live ``pipeline/sessions`` model with the
    completed ``stage_models`` state, newest ``at`` wins."""
    page = _THREAD_PAGE.read_text(encoding="utf-8")
    assert "mergeLatestStageModel(" in page
    assert "sessionData.sessions" in page
    assert "values.stage_models" in page


def test_model_select_supports_an_aria_label() -> None:
    source = _MODEL_SELECT.read_text(encoding="utf-8")
    assert "ariaLabel?: string" in source
    assert "aria-label={ariaLabel}" in source


def test_active_sessions_route_uses_basic_auth_and_session_routes_only() -> None:
    """The re-check proxy authenticates with HTTP Basic and lists active
    sessions (+ each session's pinned model). It must NEVER expose the
    expensive availability probe — that stays backend-only and idle-gated."""
    source = _ACTIVE_SESSIONS_ROUTE.read_text(encoding="utf-8")
    assert "Basic ${Buffer.from(`opencode:${password}`)" in source
    assert "/api/session/active" in source
    assert "/api/session/" in source
    assert "AbortSignal.timeout(8000)" in source
    assert "cache: \"no-store\"" in source
    assert "generate/text" not in source
    assert "experimental" not in source


def test_model_warning_helper_is_keyed_by_warning_at() -> None:
    source = _MODEL_WARNING.read_text(encoding="utf-8")
    assert "MODEL_WARNING_NS" in source
    assert "dismissed_warning_at" in source
    assert "warningAt === dismissedAt" in source
    assert "storePut(" in source


def test_stage_sessions_parse_the_live_model() -> None:
    source = _STAGE_SESSIONS.read_text(encoding="utf-8")
    assert "model?: string" in source
    assert "at?: string" in source
    assert "typeof v.model === \"string\"" in source
    assert "typeof v.at === \"string\"" in source


def test_node_drawer_offers_auto_in_the_model_datalist() -> None:
    """The pipeline page's node drawer (the per-node ``work.model`` override)
    offers the "auto" sentinel: the model datalist carries an ``auto`` option
    and the hint explains it (the system picks from the Settings priority
    list). The field is free-text, so "auto" passes schema validation — the
    datalist is the discoverability affordance."""
    source = _NODE_DRAWER.read_text(encoding="utf-8")
    # The datalist is always attached and carries the "auto" option ...
    assert 'list="nd-models"' in source
    assert '<option value="auto">' in source
    assert "system picks from the Settings priority list" in source
    # ... and the hint + placeholder point at it (empty = server default,
    # "auto" = the system picks).
    assert "Empty = the server default." in source
    assert "auto" in source
    assert "empty = server default, or auto" in source
