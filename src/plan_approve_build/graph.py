"""Graph entrypoint for Aegra: a factory graph compiled from pipeline config.

The pipeline is data, not code: named ``PipelineConfig`` items (JSON in the
Aegra store) are compiled per request. ``pipeline/meta.default`` names the
config used when a run doesn't choose one; each thread pins its config on
first run — name plus a snapshot of it — so later edits never change a paused
thread's graph and checkpoint resumes stay consistent.

Store namespaces are RELATIVE: the store injected into a factory graph is NOT
auto-scoped like the HTTP API (which prefixes everything under
``users/<user_id>``). Every store call here prefixes ``("users", <user_id>)``
explicitly via :func:`user_scoped`, so factory reads/writes land in exactly
the same items the dashboard writes through the API.

Legacy data from the version-number era is still read (``pipeline/versions``
keys ``v{n}``, ``pipeline/meta.latest``, pins with a ``version`` field) so
threads pinned before the rename keep working; the dashboard offers an
explicit migration to named configs.

With an empty store the built-in ``DEFAULT_PIPELINE_CONFIG`` is used (the full
pipeline: plan → gate → implement → verify → test → review → gate → pr →
gate → merge → deploy — the gate after pr merges the PR on approve; skipping
it ships nothing and leaves the PR open); work stages need OpenCode servers
configured in ``pipeline/servers`` (without them, a run fails per-thread at
the escalation decision point with an actionable message).
"""

from __future__ import annotations

from langgraph_sdk.runtime import ServerRuntime

from plan_approve_build.compiler import compile_pipeline
from plan_approve_build.opencode.services import PipelineServices
from plan_approve_build.pipeline_schema import DEFAULT_PIPELINE_CONFIG, PipelineConfig

# Relative namespaces (the user prefix is added by ``user_scoped``).
CONFIGS_NS = ("pipeline", "configs")  # key: config name -> PipelineConfig JSON
META_NS = ("pipeline", "meta")  # key "default" -> {"name": ...}; legacy "latest" -> {"version": n}
PINS_NS = ("pipeline", "pins")  # key: thread_id -> {"name", "config"?} (legacy: {"version"})
VERSIONS_NS = ("pipeline", "versions")  # legacy: key "v{n}" -> config JSON

DEFAULT_USER = "anonymous"


def user_scoped(user_id: str | None, relative: tuple[str, ...]) -> tuple[str, ...]:
    """Prefix a relative store namespace with the user's root, mirroring the
    scoping the Aegra HTTP API applies automatically."""
    return ("users", str(user_id or DEFAULT_USER), *relative)


def _user_id(config: dict, runtime: ServerRuntime) -> str:
    """The authenticated user for this run: the configurable key Aegra sets,
    then runtime.user (dict/str), then anonymous (single-tenant deployments)."""
    configurable = (config or {}).get("configurable") or {}
    uid = configurable.get("langgraph_auth_user_id")
    if uid:
        return str(uid)
    user = getattr(runtime, "user", None)
    if isinstance(user, str):
        return user
    if isinstance(user, dict):
        return str(user.get("user_id") or user.get("id") or DEFAULT_USER)
    for attr in ("user_id", "id"):
        value = getattr(user, attr, None)
        if value:
            return str(value)
    return DEFAULT_USER


def build_graph(checkpointer=None, config: PipelineConfig | None = None, services=None):
    """Compile a config (default: the built-in pipeline). Used by tests and
    local runs; the Aegra server uses the ``graph`` factory below. ``services``
    carries the OpenCode clients + GitHub config the work stages need."""
    return compile_pipeline(
        config or DEFAULT_PIPELINE_CONFIG, checkpointer=checkpointer, services=services
    )


async def _resolve_config(
    store, thread_id: str | None, user_id: str, *, pin_writes: bool = True
) -> PipelineConfig:
    """The config this thread runs: pinned snapshot, pinned name, legacy pin,
    then the store's default, then the legacy default, then built-in.

    Whenever a config is resolved from the store for a thread that had no
    usable pin, the result is pinned as {name, config snapshot} — so later
    edits (and default switches) can never change a paused thread's graph.
    ``pin_writes=False`` (state reads / updates, NOT real runs) resolves the
    config without writing pins: a read must never (re-)create a pin — the
    dashboard polls thread state every few seconds, and a force-deleted
    thread's pin would otherwise spring back to the default instantly.
    Invalid stored configs propagate: a bad save must fail loudly on the next
    run, not silently swap in the built-in pipeline.
    """
    configs_ns = user_scoped(user_id, CONFIGS_NS)
    meta_ns = user_scoped(user_id, META_NS)
    pins_ns = user_scoped(user_id, PINS_NS)
    versions_ns = user_scoped(user_id, VERSIONS_NS)

    if thread_id:
        pin = await store.aget(pins_ns, str(thread_id))
        if pin is not None:
            value = pin.value or {}
            if "config" in value:
                return PipelineConfig.model_validate(value["config"])
            if "name" in value:
                item = await store.aget(configs_ns, str(value["name"]))
                if item is not None:
                    # Snapshot on first run: later edits can't change this
                    # thread's graph mid-flight.
                    if pin_writes:
                        await store.aput(
                            pins_ns,
                            str(thread_id),
                            {"name": value["name"], "config": item.value},
                        )
                    return PipelineConfig.model_validate(item.value)
            elif "version" in value:  # legacy pin from the version era
                item = await store.aget(versions_ns, f"v{value['version']}")
                if item is not None:
                    # Upgrade the legacy pin to the snapshot format.
                    if pin_writes:
                        await store.aput(
                            pins_ns,
                            str(thread_id),
                            {"name": f"v{value['version']}", "config": item.value},
                        )
                    return PipelineConfig.model_validate(item.value)

        # No usable pin: resolve via the default pointer and pin the result.
        default_meta = await store.aget(meta_ns, "default")
        if default_meta is not None:
            name = (default_meta.value or {}).get("name")
            if name:
                item = await store.aget(configs_ns, str(name))
                if item is not None:
                    if pin_writes:
                        await store.aput(
                            pins_ns,
                            str(thread_id),
                            {"name": str(name), "config": item.value},
                        )
                    return PipelineConfig.model_validate(item.value)

        # Legacy default pointer (version era).
        latest = await store.aget(meta_ns, "latest")
        if latest is not None:
            version = (latest.value or {}).get("version")
            if version is not None:
                item = await store.aget(versions_ns, f"v{version}")
                if item is not None:
                    if pin_writes:
                        await store.aput(
                            pins_ns,
                            str(thread_id),
                            {"name": f"v{version}", "config": item.value},
                        )
                    return PipelineConfig.model_validate(item.value)

    return DEFAULT_PIPELINE_CONFIG


async def _load_config(runtime: ServerRuntime, config: dict) -> PipelineConfig:
    store = getattr(runtime, "store", None)
    if store is None:
        return DEFAULT_PIPELINE_CONFIG

    thread_id = ((config or {}).get("configurable") or {}).get("thread_id")
    # Only real runs (threads.create_run) write pins. The server also builds
    # the graph for state reads/updates (threads.read / threads.update) — the
    # dashboard polls thread state every few seconds — and a pin write there
    # would resurrect pins that were just deleted (force-delete, issue delete).
    # Unknown/missing access context defaults to pinning (conservative).
    access_context = getattr(runtime, "access_context", "threads.create_run")
    return await _resolve_config(
        store, thread_id, _user_id(config or {}, runtime), pin_writes=access_context == "threads.create_run"
    )


async def _load_services(runtime: ServerRuntime, config: dict) -> PipelineServices | None:
    """OpenCode server registry + GitHub config from the store (user-scoped).
    An empty store yields an empty registry: the graph still compiles, and
    work stages fail per-thread at the escalation decision point with an
    actionable message instead of crashing the run."""
    store = getattr(runtime, "store", None)
    if store is None:
        return None
    return await PipelineServices.from_store(store, _user_id(config or {}, runtime))


async def graph(config: dict, runtime: ServerRuntime):
    """Aegra factory graph: compile the thread's pinned (or default) config."""
    cfg = await _load_config(runtime, config)
    services = await _load_services(runtime, config)
    return compile_pipeline(cfg, services=services)