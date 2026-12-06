"""Graph entrypoint for Aegra: a factory graph compiled from pipeline config.

The pipeline is data, not code: a ``PipelineConfig`` (JSON in the Aegra store,
namespace ``pipeline/versions``) is compiled per request. Each thread pins its
config version on first run (store namespace ``pipeline/pins``, keyed by
thread_id), so later config edits never change a paused thread's graph and
checkpoint resumes stay consistent.

With an empty store the built-in ``DEFAULT_PIPELINE_CONFIG`` — the original
hardcoded one-gate pipeline — is used, so a fresh checkout behaves exactly
like the skeleton did before configs existed.
"""

from __future__ import annotations

import structlog
from langgraph_sdk.runtime import ServerRuntime

from plan_approve_build.compiler import compile_pipeline
from plan_approve_build.pipeline_schema import DEFAULT_PIPELINE_CONFIG, PipelineConfig

logger = structlog.get_logger(__name__)

VERSIONS_NS = ("pipeline", "versions")  # key: "v{n}" -> PipelineConfig JSON
META_NS = ("pipeline", "meta")  # key: "latest" -> {"version": n}
PINS_NS = ("pipeline", "pins")  # key: thread_id -> {"version": n}


def build_graph(checkpointer=None, config: PipelineConfig | None = None):
    """Compile a config (default: the built-in pipeline). Used by tests and
    local runs; the Aegra server uses the ``graph`` factory below."""
    return compile_pipeline(config or DEFAULT_PIPELINE_CONFIG, checkpointer=checkpointer)


async def _resolve_version(store, thread_id: str | None) -> int | None:
    """Pinned version for this thread, else the store's latest, else None.

    Pins are written on first sight of a thread so later config edits can't
    change an in-flight thread's graph.
    """
    if thread_id:
        pin = await store.aget(PINS_NS, str(thread_id))
        if pin is not None:
            return pin.value.get("version")

    latest = await store.aget(META_NS, "latest")
    version = latest.value.get("version") if latest is not None else None

    if version is not None and thread_id:
        await store.aput(PINS_NS, str(thread_id), {"version": version})
    return version


async def _load_config(runtime: ServerRuntime, config: dict) -> PipelineConfig:
    store = getattr(runtime, "store", None)
    if store is None:
        return DEFAULT_PIPELINE_CONFIG

    thread_id = (config or {}).get("configurable", {}).get("thread_id")
    try:
        version = await _resolve_version(store, thread_id)
    except Exception:  # store unavailable -> fall back, don't kill the run
        logger.warning("pipeline config store read failed; using default", exc_info=True)
        return DEFAULT_PIPELINE_CONFIG

    if version is None:
        return DEFAULT_PIPELINE_CONFIG

    item = await store.aget(VERSIONS_NS, f"v{version}")
    if item is None:
        logger.warning("pinned pipeline version missing from store; using default", version=version)
        return DEFAULT_PIPELINE_CONFIG

    # Validation errors intentionally propagate: a bad config must fail the
    # run loudly, never silently fall back.
    return PipelineConfig.model_validate(item.value)


async def graph(config: dict, runtime: ServerRuntime):
    """Aegra factory graph: compile the pinned (or latest) pipeline config."""
    cfg = await _load_config(runtime, config)
    return compile_pipeline(cfg)