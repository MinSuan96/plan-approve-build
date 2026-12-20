"""The auto-model resolver: system-chosen ("auto") model selection.

When a stage's ``work.model`` is the ``"auto"`` sentinel, the SYSTEM picks
the model — not the user. The choice comes from the Settings-curated ORDERED
priority list (``pipeline/meta`` -> ``models``; first entry = most priority /
most used):

1. Empty list -> the server's own default (:func:`resolve_auto_model`
   returns ``(None, None)``; the UI hides the "auto" option then).
2. Exactly one model -> it, NO probes (nothing to choose — issue point 9).
3. More than one, in order (D6):
   a. IN-USE probe on the stage's ROLE server: ``GET /api/session/active``
      lists the sessions whose agent is running right now; each one's pinned
      model is read (``GET /api/session/{id}`` — the active listing carries
      no model) and counted per model. A model with a running session is
      BUSY. Sessions without an explicit model are not attributed (a
      server-default session cannot be assigned to a model — documented
      limitation).
   b. Idle models (no running session): AVAILABILITY probe on the idle set
       (``POST /api/experimental/generate/text`` with a tiny prompt —
       ``GET /api/model`` lists REGISTERED models, which does NOT mean
       usable). The probe runs whenever the idle set is NON-EMPTY — even
       for EXACTLY ONE idle model: the probe result decides whether the
       resolution is healthy (usable -> it wins, no note) or degraded
       (unusable -> the even-split fallback below, whose note is the
       warning banner the thread page shows):
       - more than one idle -> probed CONCURRENTLY; the FIRST usable model
         in priority order wins.
       - none usable (every idle model's probe failed) -> even-split
         fallback below.
   c. EVEN-SPLIT fallback (no usable idle model — every model in use, or
      every idle model unavailable): the model with the FEWEST active
      sessions wins, ties broken by priority order (issue point 10 —
      "evenly split the load ... but prioritize according to the ordered
      list"). The fallback returns a NOTE (reason + model + active count)
      so the caller can surface it as a warning on the thread page (D8).

Both probes target the stage's ROLE server ONLY (``services.client_for(role)``
— the server that will host the session: plan/implement/review/pr -> dev,
test -> test). Deploy/verify are shell stages (no agent), so the resolver
never runs for them and the production server is never probed.

EVERY probe is best effort: a probing failure degrades gracefully — the
model simply stays a candidate (in-use) / counts as unusable for THIS
resolution (availability) and is reconsidered at the next one ("will be back
online later"). :func:`resolve_auto_model` never raises: auto selection must
not introduce a new failure mode for stages.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

# The sentinel a stage's ``work.model`` carries to ask the system to pick.
AUTO_MODEL = "auto"

# The availability probe: a tiny one-shot generation (the reply text is
# ignored — success is all that matters). The timeout caps a hung provider
# (a timed-out model counts as unusable THIS resolution; the next resolution
# probes again).
PROBE_PROMPT = "ping"
MODEL_PROBE_TIMEOUT_SECS = 30.0


def is_auto_model(model: Any) -> bool:
    """True when the stage's model option is the ``"auto"`` sentinel
    (string, stripped, case-insensitive — anything else, including a
    ``{providerID, id}`` object, is not)."""
    return isinstance(model, str) and model.strip().lower() == AUTO_MODEL


def _ref_of(model: Any) -> str | None:
    """A session's ``model`` object ({providerID, id}) -> "provider/id", or
    None when it carries no explicit model (server-default session — cannot
    be attributed to a curated model)."""
    if not isinstance(model, dict):
        return None
    provider = model.get("providerID") or model.get("provider")
    model_id = model.get("id") or model.get("model")
    if not provider or not model_id:
        return None
    return f"{provider}/{model_id}"


def _ordered_models(services: Any) -> list[str]:
    """The Settings priority list as clean strings, deduped defensively
    (keep the FIRST occurrence — the earlier position IS the priority)."""
    raw = getattr(services, "auto_models", None) or []
    ordered: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            ordered.append(text)
    return ordered


def _in_use_counts(client: Any, ordered: list[str]) -> dict[str, int]:
    """Active-session counts per curated model on the stage's server.

    Best effort: an unreachable server (or a session that cannot be read)
    means "no in-use information" — every model simply stays a candidate."""
    try:
        active = client.list_active_sessions()
    except Exception:  # noqa: BLE001 — probing never fails the stage
        return {}
    wanted = set(ordered)
    counts: dict[str, int] = {}
    for sid in active or {}:
        try:
            sess = client.get_session(sid)
        except Exception:  # noqa: BLE001 — a session we cannot read contributes nothing
            continue
        ref = _ref_of(sess.get("model"))
        if ref and ref in wanted:
            counts[ref] = counts.get(ref, 0) + 1
    return counts


def _probe_one(client: Any, model: str) -> bool:
    """Usability of ONE idle model: a short one-shot generation against it.
    ANY error (OpenCodeError — incl. 404/422/502/503 — OpenCodeTimeout,
    transport failure) marks it unusable for THIS resolution."""
    try:
        client.generate_text(
            PROBE_PROMPT, model=model, timeout=MODEL_PROBE_TIMEOUT_SECS
        )
        return True
    except Exception:  # noqa: BLE001 — unusable for this resolution; reconsidered next time
        return False


def _usable_in_priority_order(client: Any, idle: list[str]) -> list[str]:
    """Availability-probe the idle candidates CONCURRENTLY (wall time is ~one
    probe, not N — the ``run_parallel`` pattern) and return the USABLE ones
    in PRIORITY order (the caller takes the first). Exactly one candidate:
    probed inline (nothing to parallelize) — the probe result is what decides
    whether the single-idle resolution is healthy or degraded (warning note)."""
    if len(idle) == 1:
        return list(idle) if _probe_one(client, idle[0]) else []
    with ThreadPoolExecutor(max_workers=len(idle)) as executor:
        futures = {model: executor.submit(_probe_one, client, model) for model in idle}
        return [model for model in idle if futures[model].result()]


def resolve_auto_model(services: Any, role: str) -> tuple[str | None, dict | None]:
    """Resolve the stage's ``"auto"`` model; returns ``(model, note)``.

    ``model`` is a concrete ``"provider/model-id"`` (or ``None`` = the
    server's own default — empty priority list). ``note`` is set ONLY when
    the even-split fallback fired (no usable idle model): ``{"reason":
    "all_in_use" | "idle_unavailable", "model": chosen, "active": count}`` —
    the caller carries it into ``PipelineState.model_warning`` so the thread
    page can notify the user (D8). Never raises (D4)."""
    ordered = _ordered_models(services)
    if not ordered:
        # Nothing curated: the server's own default (the UI hides "auto"
        # then — issue point 8; defensive here either way).
        return None, None
    if len(ordered) == 1:
        # No choice to make — NO probes (issue point 9).
        return ordered[0], None

    client = services.client_for(role)
    # (a) In-use probe: which curated models have running sessions HERE.
    counts = _in_use_counts(client, ordered)
    idle = [m for m in ordered if m not in counts]
    if idle:
        # (b) Availability probe on the idle set (registered != usable). It
        # runs whenever the idle set is NON-EMPTY — even for EXACTLY ONE idle
        # model: the probe result decides whether the resolution is healthy
        # (usable -> it wins, no note) or degraded (unusable -> the fallback
        # below carries the warning note the thread page shows). More than
        # one idle: probed CONCURRENTLY; the first usable in priority order
        # wins.
        usable = _usable_in_priority_order(client, idle)
        if usable:
            return usable[0], None
    # (c) Even-split fallback: no usable idle model — every model in use
    # (idle empty -> "all_in_use") or every idle model's probe failed
    # ("idle_unavailable"). Fewest active sessions wins, ties broken by
    # priority order (issue point 10). No availability probe here. With
    # exactly one (unusable) idle model it wins the fallback too (zero
    # active sessions — the fewest): the model does not change, the WARNING
    # is what the probe bought.
    chosen = min(ordered, key=lambda m: (counts.get(m, 0), ordered.index(m)))
    note = {
        "reason": "all_in_use" if not idle else "idle_unavailable",
        "model": chosen,
        "active": counts.get(chosen, 0),
    }
    return chosen, note
