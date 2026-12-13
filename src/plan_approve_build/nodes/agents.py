"""Shared helpers for work-stage nodes: sessions, worktrees, error wrapping.

Session semantics (README): each stage creates a FRESH OpenCode session on
its first run and RESUMES that same session on every retry — the agent
remembers what it already did, with feedback/errors/findings appended as new
prompts. Retries ALWAYS use the old session: a node that fails hard never
RETURNS, so its session id never reaches ``state.sessions`` — the store-side
tracking (``pipeline/sessions/<thread_id>``, written before the wait) is what
the retry adopts it from. Session ids live in ``state.sessions`` keyed by
stage id (review uses ``<stage>:<reviewer>`` keys for its parallel sessions).

THE SUMMARY FILE IS THE OUTPUT (and the completion signal): every agent
prompt carries the summary contract (:func:`plan_approve_build.nodes.prompts.
summary_contract`, appended by :func:`run_stage_agent`); the agent writes its
summary to ``.pab/<thread>/<stage>/output<n>.md`` and the node POLLS for that
file — the session going idle is NOT the signal (an agent that delegates to a
background agent leaves the session idle while the work runs, which used to
complete nodes wrongly). Missing file at the deadline is a loud escalation,
never a silent fallback to the final message. :func:`persist_summaries` keeps
the committed file committed (Phase-1 ownership: agents with shell commit
their own; the pipeline commits for the shell-less plan stage and the parallel
reviewers) and best-effort pushes.

Worktrees: every dev-server stage runs in the issue's own worktree on branch
``issue/<slug>``, created once (by the first dev stage to run) and reused.

Hard failures are caught by :func:`work_node` and converted into escalation
state (``stage_error`` + escalation context) so a crashed agent surfaces at
the escalation decision point instead of killing the run. When the failure is
a pipeline-owned git op AFTER the agent's work was done
(:class:`PipelineGitError`), the escalation carries a ``resume`` payload and
"continue" retries ONLY the git step (``state.git_resume``) — the agent is
never re-prompted for work it already completed.
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import uuid4

from langchain_core.runnables import RunnableLambda

from plan_approve_build.nodes import prompts
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.opencode.client import OpenCodeError, parse_model_ref
from plan_approve_build.state import PipelineState

FEEDBACK_TRUNCATE_CHARS = 2_000

# -- the summary-file contract (the agent output channel) -------------------------
#
# Every agent stage's output is a markdown file the agent writes and the node
# POLLS for — the completion signal (see the module docstring). The path is
# attempt-numbered so a rerun never collides with a previous attempt's file;
# the pre-send delete (run_stage_agent) keeps the CURRENT attempt's path free
# of stale content (an escalation `continue` resets the attempt count, so `n`
# can repeat).

SUMMARY_POLL_INTERVAL = 3.0  # seconds between polls (tests patch this)
# Content cap on the read-back — matches the store's side-item cap, so a
# pathological summary can't bloat the checkpoint beyond what the store holds.
SUMMARY_READ_CAP = 2_000_000
# Consecutive probe errors before a loud failure: a transient blip must not
# escalate a node whose agent finished, but a dead server must not poll
# forever either (20 ticks ≈ 60s at the default interval).
_SUMMARY_PROBE_FAILURE_CAP = 20
# Idle outcomes that mean the agent run DIED — the file will not come, so the
# poll fails fast instead of burning the deadline. Deliberately CONSERVATIVE:
# anything not listed (including unknown future outcomes) keeps polling.
_SUMMARY_ERROR_OUTCOMES = frozenset({"error", "failed", "aborted"})


def summary_rel_path(
    thread_id: str, stage_id: str, attempt: int, *, reviewer: int | None = None
) -> str:
    """The stage's summary-file path (worktree-relative):
    ``.pab/<thread_id>/<stage_id>/output<n>.md`` — ``n`` is the ATTEMPT number
    (computed BEFORE the prompt: ``attempts.get(stage, 0) + 1``). Parallel
    reviewers sub-key (``reviewer=i``): ``output<n>-<i>.md``."""
    suffix = f"-{reviewer}" if reviewer is not None else ""
    return f".pab/{thread_id}/{stage_id}/output{attempt}{suffix}.md"


# -- small utilities ----------------------------------------------------------


def slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:60]


def tail(text: str, limit: int = FEEDBACK_TRUNCATE_CHARS) -> str:
    text = text or ""
    return text if len(text) <= limit else "…" + text[-limit:]


def bump_attempts(state: PipelineState, stage_id: str) -> dict[str, int]:
    attempts = dict(state.get("attempts") or {})
    attempts[stage_id] = attempts.get(stage_id, 0) + 1
    return attempts


def effective_timeout(
    value: int | None, services: Any, fallback: float | None = None
) -> float | None:
    """Timeout resolution for AGENT stages: ``work.timeout`` -> the services'
    default timeout (pipeline/meta -> default_timeout) -> ``fallback`` ->
    ``None`` (the client's own cap)."""
    if value:
        return float(value)
    default = getattr(services, "default_timeout", None) if services is not None else None
    if default:
        return float(default)
    return float(fallback) if fallback is not None else None


def effective_shell_timeout(
    value: int | None, services: Any, fallback: float = 900
) -> float:
    """Timeout resolution for SHELL command stages (verify/deploy):
    ``work.timeout`` -> the services' default shell timeout (pipeline/meta ->
    default_shell_timeout) -> ``fallback`` (900s). Always a number — shell
    commands never run uncapped."""
    if value:
        return float(value)
    default = (
        getattr(services, "default_shell_timeout", None) if services is not None else None
    )
    if default:
        return float(default)
    return float(fallback)


# Cap on the full-output side items the work stages write to the store (~2MB:
# a runaway CI log must not bloat the store; the item carries a "truncated"
# marker when this cap bites).
FULL_OUTPUT_STORE_CAP = 2_000_000

# Work kinds whose node body writes its OWN full-output side item (the RAW
# command output + exit code — richer than the state field's truncated tail):
# the ``work_node`` wrapper must not overwrite those with the tail text.
_SHELL_OUTPUT_KINDS = frozenset({"verify", "deploy"})


def store_full_output(
    services: Any,
    thread_id: str,
    stage_id: str,
    *,
    command: str | None,
    exit_code: int | None,
    output: str,
    run: int | None = None,
) -> None:
    """Best-effort side-item write of a work stage's FULL output.

    The graph state keeps only the truncated tail/preview (feedback +
    checkpoints stay small); the dashboard's "view full output" reads these
    items back (``pipeline/outputs/<thread_id>``):

    - key ``<stage_id>``: the LATEST run (overwritten each run — what the
      live node panel's "Full output" disclosure loads);
    - key ``<stage_id>#<run>`` (when ``run`` is given): THIS run's full
      output, kept per run so superseded runs stay viewable from the node
      card's "Previous runs" list — ``stage_history`` entries carry their
      ``run`` number.

    A failed write never fails the stage — the panel just won't offer the
    full text.
    """
    store = getattr(services, "store", None) if services is not None else None
    ns = getattr(services, "outputs_ns", None) if services is not None else None
    if store is None or not ns:
        return
    item = {
        "stage": stage_id,
        "command": command,
        "exit": exit_code,
        "output": output[:FULL_OUTPUT_STORE_CAP],
        "truncated": len(output) > FULL_OUTPUT_STORE_CAP,
        "chars": len(output),
    }
    try:
        store.put(tuple(ns) + (str(thread_id),), stage_id, item)
        if run:
            store.put(tuple(ns) + (str(thread_id),), f"{stage_id}#{run}", item)
    except Exception:  # best-effort by contract
        pass


def load_full_output(
    services: Any, thread_id: str | None, stage_id: str | None
) -> str | None:
    """Read a work stage's FULL output back from its store side item — the
    read half of :func:`store_full_output` (``pipeline/outputs/<thread_id>``
    -> ``<stage_id>``, the latest run's item).

    Best-effort by contract, mirroring the write: ``None`` on any failure (no
    store configured, item missing, store down), so callers fall back to what
    the checkpoint state carries (the short preview tail)."""
    if not thread_id or not stage_id:
        return None
    store = getattr(services, "store", None) if services is not None else None
    ns = getattr(services, "outputs_ns", None) if services is not None else None
    if store is None or not ns:
        return None
    try:
        # Per-run keys accumulate (stages × rounds + the latest-run items),
        # so the limit must cover the whole namespace or the wanted item can
        # be missed entirely.
        for item in store.search(tuple(ns) + (str(thread_id),), limit=500):
            if (item.key or "") != stage_id:
                continue
            value = item.value
            if isinstance(value, dict) and isinstance(value.get("output"), str):
                return value["output"]
            return None
        return None
    except Exception:  # noqa: BLE001 - best-effort by contract
        return None


# -- stage output history -------------------------------------------------------

# Per-entry output cap + per-stage entry cap: a node card shows the latest run
# live and the SUPERSEDED runs collapsed, so history is bounded (checkpoints
# stay lean).
HISTORY_OUTPUT_CAP = 4_000
HISTORY_KEEP = 6


def _archive_stage_output(
    state: PipelineState,
    stage_id: str,
    archive_fields: tuple[str, ...],
    clear_fields: tuple[str, ...],
) -> dict:
    """Archive a stage's CURRENT output before it reruns, so the node card
    minimizes the old output the MOMENT a rerun is in flight — not when the
    new output lands.

    The live fields named in ``archive_fields`` (the stage's output text,
    first non-empty wins) are pushed into ``stage_history[stage_id]`` and
    cleared; ``clear_fields`` are cleared without archiving (e.g. review's
    findings list). Each entry carries the run's FULL-output pointer —
    ``run`` (the attempt count that produced it: the store side item
    ``<stage_id>#<run>`` holds the full text the dashboard lazy-loads), plus
    ``chars``/``truncated`` describing the inline PREVIEW. Dedup guard: a
    thread checkpointed under the older snapshot-on-completion model may
    already hold this exact output as its last history entry — skip the
    append then (the fields still clear)."""
    updates: dict = {}
    output = None
    for key in archive_fields:
        value = state.get(key)
        if isinstance(value, str) and value.strip():
            output = value
            break
    if output is not None:
        history = {k: list(v) for k, v in (state.get("stage_history") or {}).items()}
        entries = history.setdefault(stage_id, [])
        archived = output[:HISTORY_OUTPUT_CAP]
        if not (entries and entries[-1].get("output") == archived):
            entries.append(
                {
                    "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    # Which completed run PRODUCED this output (0 on threads
                    # checkpointed before attempts tracking — the dashboard
                    # then offers no full-output disclosure for the entry).
                    "run": (state.get("attempts") or {}).get(stage_id, 0),
                    "output": archived,
                    "chars": len(output),
                    "truncated": len(output) > len(archived),
                }
            )
            del entries[:-HISTORY_KEEP]  # keep the newest HISTORY_KEEP
        updates["stage_history"] = history
    for key in (*archive_fields, *clear_fields):
        if state.get(key) is not None:
            updates[key] = None
    return updates


# Which state fields hold each work stage's output — the single source of truth
# for archiving. ``archive_fields``: the output text (archived into history +
# cleared on a rerun). ``clear_fields``: cleared without archiving (review's /
# test's findings lists). The pr stage archives NOTHING: its description is PR metadata
# (re-fetched from GitHub on the create path, untouched on conflict resolution),
# not a per-run output. The internal merge node has no stage output either.
_STAGE_OUTPUT_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "plan": (("plan",), ()),
    "implement": (("implement_summary",), ()),
    "verify": (("verify_output",), ()),
    "review": (("review_summary",), ("review_findings",)),
    "test": (("test_output",), ("test_findings",)),
    "pr": ((), ()),
    "deploy": (("deploy_output",), ()),
}


def stage_output_fields(kind: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(archive_fields, clear_fields) for a stage kind — empty for kinds with
    no per-run output (pr, gate, merge, escalated, ...)."""
    return _STAGE_OUTPUT_FIELDS.get(kind, ((), ()))


def _store_run_output(
    services: Any,
    config: dict,
    stage_id: str,
    archive_fields: tuple[str, ...],
    state: PipelineState,
    result: dict,
) -> None:
    """Best-effort per-run store write of an AGENT work stage's full output.

    Shell stages (verify/deploy) write their own raw command output (with the
    exit code) inside the node body; every other work stage's output IS its
    state field's text, so :func:`work_node` writes it here as the run
    completes: the first non-empty ``archive_fields`` value from the result,
    keyed ``<stage_id>#<run>`` (run = the attempt count this run just bumped
    to, falling back to the state's count + 1) alongside the plain
    ``<stage_id>`` latest-run item. A superseded run then stays viewable from
    ``stage_history`` (its entries carry their ``run`` number) after the live
    field moves on. Best-effort by contract — a failed write never fails the
    stage.
    """
    if services is None:
        return
    thread_id = (config or {}).get("configurable", {}).get("thread_id", "local")
    attempts = result.get("attempts")
    run = (attempts or {}).get(stage_id) or (
        (state.get("attempts") or {}).get(stage_id, 0) + 1
    )
    output = None
    for key in archive_fields:
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            output = value
            break
    if output is None:
        return
    store_full_output(
        services, thread_id, stage_id, command=None, exit_code=None, output=output, run=run
    )


# A verdict contract's machine-read feedback lives in a ``# Feedback``
# section: the header (any level, case-insensitive) GATES the machine-read
# region — the content runs to the next header or the end of the message.
# Stray bullets in the report prose are the old ``- ``-line convention's
# failure mode; the header makes them inert. BOTH contracts share it: a
# review's (clean/findings) and a test's (pass/fail) — one parser
# (_parse_verdict below), one section shape.
_FEEDBACK_SECTION = re.compile(
    r"^#{1,6}[ \t]*feedback[ \t]*$(.*?)(?=^#{1,6}[ \t]|\Z)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)


def _feedback_items(section_body: str) -> list[str]:
    """Split a ``# Feedback`` section body into items.

    ``- `` bullets start items (the prefix stripped — the bullet IS the
    contract's item marker); a following non-bullet line folds into the item
    above it (an explanation may span lines); text before any bullet becomes
    an item of its own. Forgiving by design: nothing inside the section is
    dropped, and nothing outside it ever reaches here."""
    items: list[str] = []
    for line in section_body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("- "):
            items.append(stripped[2:].strip())
        elif items:
            items[-1] = f"{items[-1]} {stripped}"
        else:
            items.append(stripped)
    return [item for item in items if item]


def _parse_verdict(text: str, clean: str, findings: str) -> tuple[str, list[str], str]:
    """ONE verdict-contract parser, shared by both stages — review
    (``clean``/``findings``) and test (``pass``/``fail``) differ ONLY in the
    verdict words. The contract: the verdict line, then the items in a
    ``# Feedback`` section (bullets = items; explanations fold into the item
    above); the summary is the report prose with the section removed.

    The safe side, twice over: an unparseable verdict takes the ``findings``
    answer (the loop bounces rather than shipping an unreviewed change or an
    untested one), and a ``findings`` verdict with no (or an empty) section
    falls back to a snippet of the whole answer — the loop still bounces,
    and the raw text still reaches the stage the items go to."""
    match = re.search(rf"VERDICT:\s*({clean}|{findings})", text or "", re.IGNORECASE)
    if not match:
        return findings, [f"(verdict missing) {(text or '').strip()[:800]}"], ""
    rest = (text or "")[match.end() :]
    if match.group(1).lower() == clean:
        return clean, [], rest.strip()
    section = _FEEDBACK_SECTION.search(rest)
    if not section:
        return findings, [(text or "").strip()[:800]], ""
    items = _feedback_items(section.group(1))
    summary = (rest[: section.start()] + "\n" + rest[section.end() :]).strip()
    return findings, items or [(text or "").strip()[:800]], summary


def parse_review(text: str) -> tuple[str, list[str], str]:
    """Reviewer output contract -> ("clean"|"findings", feedback items, summary)."""
    return _parse_verdict(text, "clean", "findings")


def parse_test(text: str) -> tuple[str, list[str], str]:
    """Test-stage output contract -> ("pass"|"fail", failed checks, summary).

    The failed checks ride ``feedback`` into the implement stage — each
    carrying its error/exit code and the key output (the contract's content
    requirement; the implement stage debugs from them)."""
    return _parse_verdict(text, "pass", "fail")


# -- permissions ------------------------------------------------------------------


def permissions_for(kind: str) -> list[dict] | None:
    """Per-session permission rulesets (applied on top of the agent's rules).

    Headless pipeline: questions are denied (nobody can answer them). Shell is
    allowed everywhere except plan, which is pure reading; review keeps shell
    so the reviewer can run ``git diff`` itself (edits stay denied — the
    review prompt says read-only). test keeps shell AND its edits are allowed:
    the test stage authors live tests and commits them (PAB pushes) — the
    "test files only, never product code" scope is prompt-enforced.
    ``.env`` reads are allowed for the stages that need them (implement/pr run
    in the sandbox worktree) and denied for the others (plan/review are pure
    reading; the test stage's committed tests must never embed secrets).

    THE SUMMARY FILE: every session writes its output to
    ``.pab/<thread>/<stage>/output<n>.md`` (the contract appended to its
    prompt). The edit-allowing kinds need no rule for it; the read-only kinds
    (plan, review) get ONE path-scoped exception — ``edit *.pab/* allow``
    AFTER the broad deny (OpenCode rules are last-match-wins, and ``*``
    crosses ``/``, so the pattern matches both the worktree-relative and the
    canonical-absolute form). Everything outside ``.pab/`` stays denied:
    reviewers review, planners plan — the summary file is the only writable
    path.

    The pr session's shell/edit access serves the merge-conflict resolution
    path (round 2+: local merge, ``make test``, commit); its drafting round
    uses neither. No session EVER receives the GitHub token — PAB owns all
    network git (clone/fetch/push) and creates the PR itself.
    """
    deny_env = [
        {"action": "read", "resource": "*.env", "effect": "deny"},
        {"action": "read", "resource": "*.env.*", "effect": "deny"},
    ]
    allow_env = [
        {"action": "read", "resource": "*.env", "effect": "allow"},
        {"action": "read", "resource": "*.env.*", "effect": "allow"},
    ]
    no_questions = [{"action": "question", "resource": "*", "effect": "deny"}]
    deny_edit = {"action": "edit", "resource": "*", "effect": "deny"}
    deny_shell = {"action": "shell", "resource": "*", "effect": "deny"}
    # The summary-file exception (last-match-wins: it must come AFTER deny).
    allow_summary = {"action": "edit", "resource": "*.pab/*", "effect": "allow"}

    if kind == "plan":
        return [deny_edit, deny_shell, *deny_env, *no_questions, allow_summary]
    if kind == "review":
        # Shell allowed (the reviewer runs git diff itself); edits denied
        # except the summary file.
        return [deny_edit, *deny_env, *no_questions, allow_summary]
    if kind == "test":
        # Edits ALLOWED — the test stage authors live tests and commits them
        # (PAB pushes); the "test files only, never product code" scope is
        # prompt-enforced. Secrets stay out: .env reads remain denied.
        return [*deny_env, *no_questions]
    if kind in ("implement", "pr"):
        return [*allow_env, *no_questions]
    return None  # default policy


# -- git credentials (PAB-only) --------------------------------------------------
#
# Agents NEVER hold git credentials: the token appears only inside one-shot
# command texts PAB builds (clone/fetch/push), never persisted in .git/config,
# session env, or prompts. Trade-off (sloppy-agent threat model): the token is
# visible in the OpenCode server's shell-command log while those commands run.


def _github_url(services: Any, state: PipelineState, *, auth: bool) -> str | None:
    """The issue repo's clone URL — tokenized when ``auth`` and GitHub is
    configured, neutral otherwise (None when there is no GitHub config)."""
    gh = getattr(services, "github", None) if services is not None else None
    if gh is None:
        return None
    name = repo_name(state)
    if auth:
        return f"https://x-access-token:{gh.token}@github.com/{gh.owner}/{name}.git"
    return f"https://github.com/{gh.owner}/{name}.git"


def _scrub(text: str | None, services: Any) -> str:
    """Strip the token from command output before it reaches state/logs (git
    error messages echo the URL they were given)."""
    text = text or ""
    gh = getattr(services, "github", None)
    if gh is not None and getattr(gh, "token", None):
        text = text.replace(gh.token, "***")
    return text


# -- network git retry (PAB-only ops) -------------------------------------------

# Bounded transient retry for PAB's network git ops (fetch/push): a flaky
# network/GitHub blip self-heals instead of escalating a node whose work is
# already done. The pattern list is CONSERVATIVE — anything else (403/auth
# failures, `rejected ... non-fast-forward`, 404s) fails fast on the first
# attempt: retries must never mask real errors. The PERMANENT list wins over
# the transient one: real git wraps BOTH transient and permanent HTTP errors
# in "fatal: unable to access ...", so a 403 ("... returned error: 403")
# must not retry just because the wrapper matched.
GIT_RETRY_ATTEMPTS = 3
GIT_RETRY_BACKOFF = (2.0, 5.0, 10.0)  # sleeps between attempts (seconds)
_TRANSIENT_GIT_PATTERNS = (
    "empty reply from server",
    "could not resolve host",
    "connection reset",
    "connection timed out",
    "unable to access",
    "rpc failed",
    "early eof",
    "the requested url returned error: 5",
)
_PERMANENT_GIT_PATTERNS = (
    "the requested url returned error: 4",
    "authentication failed",
    "access denied",
    "forbidden",
    "rejected",  # non-fast-forward / pre-receive hooks: a real decision
    "not found",  # 404 / missing ref: nothing a retry fixes
)


def _is_transient_git_failure(text: str | None) -> bool:
    """Whether a failed network git op looks like a transient network/GitHub
    blip worth retrying (case-insensitive substring match). Permanent
    indicators (auth failures, 4xx, rejected refs) veto the transient match —
    retries must never mask real errors."""
    hay = (text or "").lower()
    if any(pattern in hay for pattern in _PERMANENT_GIT_PATTERNS):
        return False
    return any(pattern in hay for pattern in _TRANSIENT_GIT_PATTERNS)


def _run_network_git(
    client: Any, command: str, cwd: str, services: Any
) -> tuple[int, str, int]:
    """Run a network git command with the bounded transient retry.

    Returns ``(exit_code, output, attempts)``. A non-zero exit is retried
    ONLY when the (token-scrubbed) output matches a transient pattern — any
    other failure returns after the first attempt: retries must never mask
    real errors (auth, rejected pushes, missing refs). The caller builds the
    failure message and appends the retry-exhausted suffix from ``attempts``
    (> 1 means the schedule was burned)."""
    attempts = 1
    code, out = client.run_shell_command(command, cwd=cwd)
    while (
        code != 0
        and attempts < GIT_RETRY_ATTEMPTS
        and _is_transient_git_failure(_scrub(out, services))
    ):
        time.sleep(GIT_RETRY_BACKOFF[min(attempts - 1, len(GIT_RETRY_BACKOFF) - 1)])
        code, out = client.run_shell_command(command, cwd=cwd)
        attempts += 1
    return code, out, attempts


def _retries_exhausted_suffix(attempts: int) -> str:
    """The failure-message suffix noting the retry schedule was burned."""
    return f" — retries exhausted after {attempts} attempts" if attempts > 1 else ""


class PipelineGitError(RuntimeError):
    """A pipeline-owned git op failed AFTER the node's agent work was already
    done (committed in the worktree).

    Carries the ``resume`` payload (``{stage, op, role}``) so the escalation
    decision point can retry ONLY the git step on "continue" — the agent's
    completed work is kept, never re-prompted. :func:`work_node` lifts
    ``resume`` into the escalation context; the named stage's resume path
    (implement/test/pr-conflict) consumes it via ``state.git_resume``. A
    plain :class:`RuntimeError` stays correct for every other git failure
    (the agent hasn't run — a full-node retry IS the pipeline-only retry)."""

    def __init__(self, message: str, resume: dict):
        super().__init__(message)
        self.resume = resume


def _fetch_origin(client: Any, services: Any, state: PipelineState, directory: str) -> None:
    """Fetch origin's branches into ``refs/remotes/origin/*`` (fresh remote
    refs for branch creation / sync). One-shot authenticated URL when GitHub
    is configured; the plain neutral origin otherwise (public repos).

    Transient network/GitHub failures retry within the bounded schedule
    (:func:`_run_network_git`) before escalating."""
    url = _github_url(services, state, auth=True)
    if url:
        code, out, attempts = _run_network_git(
            client,
            f'git fetch "{url}" "+refs/heads/*:refs/remotes/origin/*"',
            directory,
            services,
        )
    else:
        code, out, attempts = _run_network_git(client, "git fetch origin", directory, services)
    if code != 0:
        raise RuntimeError(
            f"git fetch failed (exit {code}): {tail(_scrub(out, services), 400)}"
            + _retries_exhausted_suffix(attempts)
        )


def sync_worktree(
    services: Any, role: str, state: PipelineState, directory: str, branch: str
) -> None:
    """Fetch origin and fast-forward the checkout to ``origin/<branch>``.

    Runs at the START of every work node: between nodes a human may push
    commits to the issue branch (fixups, web-UI edits) that the worktree has
    not seen. The fetch is one-shot-authenticated (nothing persisted); the
    fast-forward is ``--ff-only`` — a diverged or dirty worktree fails loudly
    (stage escalation) instead of silently merging human history.
    """
    client = services.client_for(role)
    _fetch_origin(client, services, state, directory)
    if not branch:
        return
    # Defense in depth: the worktree must be on the branch here too — this
    # runs at every work node, covering retries (where ensure_worktree
    # early-returns) and detachments that happened mid-run.
    _ensure_checkout_branch(client, directory, branch)
    if not _ref_exists(client, directory, f"remotes/origin/{branch}"):
        return  # the branch is not on origin (yet) — nothing to sync
    code, out = client.run_shell_command(
        f"git merge --ff-only origin/{branch}", cwd=directory
    )
    if code != 0:
        raise RuntimeError(
            f"worktree at {directory} is diverged from or dirty against "
            f"origin/{branch} — resolve it manually (git fetch && git status "
            f"in the worktree): {tail(_scrub(out, services), 400)}"
        )


def sync_deploy_checkout(
    services: Any, role: str, state: PipelineState, directory: str
) -> None:
    """Bring a deploy target's checkout up to date with its target branch.

    The deploy runs its command on the target server's checkout — without
    this sync the checkout may trail the just-merged PR (the deploy would
    ship stale code). Fetch origin (one-shot authenticated, the same pattern
    as every other network git op — the token never persists), then
    fast-forward the target branch: ``git checkout <branch>`` +
    ``git merge --ff-only origin/<branch>``. A diverged or dirty checkout
    FAILS LOUDLY (stage escalation) instead of silently merging or resetting
    — resolving it is a human decision (the same contract as
    :func:`sync_worktree`).

    The target branch resolves like the pr stage's base: the issue's
    ``target_branch`` selection, then auto-detection (main/master). A
    directory that is NOT a git repo (an explicit ``work.cwd`` pointing
    elsewhere) is skipped — the deploy command handles its own checkout. A
    target branch that is not on origin (yet) also deploys the checkout
    as-is: the fetch happened, there is simply nothing to pull.
    """
    client = services.client_for(role)
    if _is_git_repo(client, directory) is not True:
        return
    _fetch_origin(client, services, state, directory)
    branch = (state.get("target_branch") or "").strip()
    if not branch:
        branch = detect_base_branch(client, directory)
    if not _ref_exists(client, directory, f"remotes/origin/{branch}"):
        return  # the branch is not on origin (yet) — nothing to pull
    _ensure_checkout_branch(client, directory, branch)
    code, out = client.run_shell_command(
        f"git merge --ff-only origin/{branch}", cwd=directory
    )
    if code != 0:
        raise RuntimeError(
            f"deploy checkout at {directory} is diverged from or dirty against "
            f"origin/{branch} — resolve it manually (git fetch && git status "
            f"in the checkout): {tail(_scrub(out, services), 400)}"
        )


def push_branch(
    services: Any,
    role: str,
    state: PipelineState,
    branch: str,
    directory: str,
    *,
    resume: dict | None = None,
) -> None:
    """Push HEAD to ``origin/<branch>`` — PAB-only credential use (one-shot
    authenticated URL; the neutral origin when GitHub is unconfigured, which
    fails loudly for private repos).

    Transient network/GitHub failures retry within the bounded schedule
    (:func:`_run_network_git`) before escalating.

    ``resume`` (set by the three post-agent push sites — implement, test,
    pr-conflict): when the push fails, the error is a
    :class:`PipelineGitError` carrying this payload, so the escalation's
    "continue" retries ONLY the push (the agent's completed work is kept).
    Every other caller keeps the plain ``RuntimeError`` — a full-node retry
    is the correct pipeline-only retry there (the agent hasn't run)."""
    client = services.client_for(role)
    url = _github_url(services, state, auth=True) or "origin"
    code, out, attempts = _run_network_git(
        client, f'git push "{url}" HEAD:refs/heads/{branch}', directory, services
    )
    if code != 0:
        message = (
            f"push of {branch} failed (exit {code}): {tail(_scrub(out, services), 400)}"
            + _retries_exhausted_suffix(attempts)
        )
        if resume is not None:
            raise PipelineGitError(message, resume)
        raise RuntimeError(message)


# -- worktrees -------------------------------------------------------------------


def detect_base_branch(client: Any, repo_dir: str) -> str:
    for candidate in ("main", "master"):
        code, _ = client.run_shell_command(
            f"git rev-parse --verify --quiet {candidate}", cwd=repo_dir
        )
        if code == 0:
            return candidate
    raise RuntimeError(f"no base branch found (tried main, master) in {repo_dir}")


def _ref_exists(client: Any, repo_dir: str, ref: str) -> bool:
    """``ref`` is a git ref path without the ``refs/`` prefix
    (``heads/issue/x`` or ``remotes/origin/issue/x``)."""
    code, _ = client.run_shell_command(
        f"git show-ref --verify --quiet refs/{ref}", cwd=repo_dir
    )
    return code == 0


def _branch_exists(client: Any, repo_dir: str, branch: str) -> bool:
    return _ref_exists(client, repo_dir, f"heads/{branch}")


def _join_path(workspace: str, repo: str) -> str:
    """workspace + repo (relative, slashes either way) -> one path. The
    separator follows the workspace's own style (Windows vs POSIX)."""
    ws = workspace.rstrip("\\/")
    rel = repo.strip().strip("\\/").replace("\\", "/")
    sep = "\\" if "\\" in workspace else "/"
    return f"{ws}{sep}{rel.replace('/', sep)}"


def repo_dir(services: Any, role: str, state: PipelineState) -> str:
    """The issue's repo checkout directory on a server role's workspace.

    A bare repo name (what the picker stores) resolves in order: the workspace
    root (``workspace/<name>``, where auto-clones land), then the ``repo/``
    subfolder (``workspace/repo/<name>``, where hand-cloned repos live) — the
    first that is a git repo wins. If neither exists the clone target
    (``workspace/<name>``) is returned so ``ensure_checkout`` can clone it.
    A repo value containing a slash is a legacy relative path, used as-is.
    Raises when the repo/workspace is missing — a run without a repo fails
    loudly, never in a wrong directory.
    """
    if services is None:
        raise RuntimeError("OpenCode services not configured")
    repo = (state.get("repo") or "").strip()
    if not repo:
        raise RuntimeError(
            "issue has no repo — pick one when creating the issue (the "
            "new-issue page repo picker sets state.repo)"
        )
    info = services.registry.get(role)
    if not info.workspace:
        raise RuntimeError(
            f"{role} server has no workspace configured (pipeline/servers -> {role})"
        )
    if "/" in repo or "\\" in repo:
        return _join_path(info.workspace, repo)
    client = services.client_for(role)
    flat = _join_path(info.workspace, repo)
    if _is_git_repo(client, flat) is True:
        return flat
    nested = _join_path(info.workspace, f"repo/{repo}")
    if _is_git_repo(client, nested) is True:
        return nested
    return flat  # clone target: neither checkout exists yet


def repo_name(state: PipelineState) -> str:
    """The GitHub repo name for this issue: the basename of the picked repo
    path — the merge/PR target is the same identity the issue picked locally."""
    repo = (state.get("repo") or "").strip().replace("\\", "/").rstrip("/")
    if not repo:
        raise RuntimeError(
            "issue has no repo — pick one when creating the issue (the "
            "new-issue page repo picker sets state.repo)"
        )
    return repo.split("/")[-1]


def repo_command(services: Any, state: PipelineState, kind: str) -> str | None:
    """The per-repo command override for a stage kind (``pipeline/repo_commands``
    -> repo name -> {verify, test, deploy}), curated on the Settings page.

    Resolution (the caller chains the fallbacks): repo override -> the
    config's ``work.command`` -> the built-in default. The override BEATS
    ``work.command`` — otherwise a config that already ships a command would
    never see its repo-specific one. Returns ``None`` when there is no
    override (services/overrides missing, the issue has no repo — the nodes'
    own error paths still fire — or the repo has no entry for ``kind``).
    Overrides are keyed by the repo BASENAME (legacy slash paths match too),
    and are not pinned: an edit takes effect from the next node run."""
    overrides = getattr(services, "repo_commands", None) if services is not None else None
    if not overrides:
        return None
    repo = (state.get("repo") or "").strip().replace("\\", "/").rstrip("/")
    if not repo:
        return None
    entry = overrides.get(repo.split("/")[-1])
    if entry is None:
        return None
    command = getattr(entry, kind, None)
    return command if isinstance(command, str) and command.strip() else None


def _is_git_repo(client: Any, directory: str) -> bool | None:
    """``True`` (git repo), ``False`` (exists, not a repo), ``None`` (the
    directory is missing — spawning a shell there fails on the server)."""
    try:
        code, out = client.run_shell_command(
            "git rev-parse --is-inside-work-tree", cwd=directory
        )
    except Exception:  # noqa: BLE001 - spawn failure == directory missing
        return None
    return code == 0 and (out or "").strip().lower() == "true"


def ensure_checkout(services: Any, role: str, state: PipelineState) -> str:
    """The issue's repo checkout on a server role's workspace — cloning it
    from GitHub when it isn't there yet (token from ``pipeline/github``).

    The picker lists GitHub repos; a picked repo may not exist on the server
    yet, so the first stage that needs it clones it into ``workspace + repo``.
    """
    directory = repo_dir(services, role, state)
    client = services.client_for(role)
    present = _is_git_repo(client, directory)
    if present is True:
        return directory
    if present is False:
        raise RuntimeError(
            f"'{directory}' exists but is not a git repository — pick a repo, "
            f"not a plain folder"
        )
    if services.github is None:
        raise RuntimeError(
            f"repo '{(state.get('repo') or '').strip()}' is not in the {role} "
            f"server's workspace and pipeline/github is not configured — "
            f"clone it manually or configure the GitHub settings"
        )
    name = repo_name(state)
    url = (
        f"https://x-access-token:{services.github.token}"
        f"@github.com/{services.github.owner}/{name}.git"
    )
    code, out = client.run_shell_command(f'git clone "{url}" "{directory}"')
    if code != 0:
        raise RuntimeError(
            f"git clone of {name} failed (exit {code}): {tail(_scrub(out, services), 400)}"
        )
    if _is_git_repo(client, directory) is not True:
        raise RuntimeError(
            f"clone of {name} produced no usable git repo at {directory}"
        )
    # Neutralize origin: the token must NOT persist in .git/config — every
    # shell-capable stage could read it there. Network git runs through PAB's
    # one-shot URLs instead (see _fetch_origin / push_branch).
    client.run_shell_command(
        f'git remote set-url origin "https://github.com/{services.github.owner}/{name}.git"',
        cwd=directory,
    )
    return directory


def _shell_worktree(client: Any, repo_dir: str, branch: str, workspace: str) -> str:
    """Worktree for a checkout with no OpenCode project registration (a fresh
    clone): plain ``git worktree add`` under ``<workspace>/.worktrees/``.
    Sessions don't need project registration — only the worktree API does."""
    # Reuse an existing worktree for this branch, if one is already there.
    code, out = client.run_shell_command("git worktree list --porcelain", cwd=repo_dir)
    if code == 0:
        current: str | None = None
        for line in (out or "").splitlines():
            if line.startswith("worktree "):
                current = line[len("worktree ") :].strip()
            elif line.startswith("branch ") and current:
                ref = line[len("branch ") :].strip()
                if ref == f"refs/heads/{branch}":
                    return current
                current = None
    name = repo_dir.replace("\\", "/").rstrip("/").split("/")[-1]
    slug = branch.replace("/", "-")
    target = _join_path(_join_path(workspace, ".worktrees"), f"{name}--{slug}")
    code, out = client.run_shell_command(
        f'git worktree add "{target}" "{branch}"', cwd=repo_dir
    )
    if code != 0:
        raise RuntimeError(
            f"git worktree add failed (exit {code}): {tail(out, 400)}"
        )
    return target


def issue_branch_candidates(title: str, issue: str, thread_id: str) -> list[str]:
    """The issue's branch-name candidates, primary first: ``issue/<slug>``
    (slug from the title, or the issue's first line) and — when the thread id
    is known — the thread-suffixed variant ``issue/<slug>-<8 chars>`` used on
    a same-title collision. The restart/cancel cleanup reuses them to sweep
    the issue's branch FAMILY (the suffixed variant is derived from the
    thread's id, so only that thread's cleanup may delete it)."""
    slug = slugify(title or (issue or "").split("\n")[0]) or "issue"
    candidates = [f"issue/{slug}"]
    if thread_id:
        candidates.append(f"issue/{slug}-{str(thread_id).replace('-', '')[:8]}")
    return candidates


def _issue_branch(
    client: Any,
    services: Any,
    state: PipelineState,
    repo_dir: str,
    title: str,
    issue: str,
    thread_id: str,
) -> tuple[str, bool]:
    """Pick the issue's branch — ``(branch, reset)``, never raises.

    The first candidate that does not exist locally wins: a fresh issue gets
    the primary ``issue/<slug>``; a same-title collision (the primary belongs
    to another issue) falls back to the thread-suffixed variant.

    When ALL candidates exist, this is the issue's OWN leftover from earlier
    runs — a restart whose cleanup missed one (best-effort: an unreachable
    GitHub, a locked worktree) must not wedge the next run. Self-heal:
    delete every candidate but the primary (the suffixed variant's hash
    derives from THIS thread's id, so only this thread could have created
    it) and return ``(primary, True)`` — ``ensure_worktree`` then RESETS the
    primary to the base, so a restarted pipeline converges to the single
    branch ``issue/<slug>`` pointing at the base. Caveat: when the primary
    genuinely belongs to a DIFFERENT issue with the same title, the
    both-exist state is still treated as this issue's leftover per the
    restart contract (the collision fallback covers the common case where
    only the primary exists).
    """
    candidates = issue_branch_candidates(title, issue, thread_id)
    for candidate in candidates:
        if not _branch_exists(client, repo_dir, candidate):
            return candidate, False
    # All candidates exist — self-heal down to the primary.
    primary = candidates[0]
    for leftover in candidates[1:]:
        try:
            _delete_local_branch(client, services, repo_dir, leftover)
        except RuntimeError as exc:
            # A lingering worktree holds the branch — a genuinely stuck
            # state: fail loudly with the worktree listing (the same idiom
            # as _ensure_checkout_branch) so the escalation shows who holds it.
            _code, listing = client.run_shell_command(
                "git worktree list --porcelain", cwd=repo_dir
            )
            raise RuntimeError(
                f"{exc} — the branch is likely held by another worktree:\n"
                f"{tail(listing, 800)}"
            ) from exc
        # Best-effort: sweep the leftover on origin too (an earlier run may
        # have pushed it); failures ride along — the local branch is the blocker.
        try:
            url = _github_url(services, state, auth=True) or "origin"
            code, out = client.run_shell_command(
                f'git ls-remote --heads "{url}" refs/heads/{leftover}', cwd=repo_dir
            )
            if code == 0 and (out or "").strip():
                client.run_shell_command(
                    f'git push "{url}" --delete refs/heads/{leftover}', cwd=repo_dir
                )
        except Exception:  # noqa: BLE001 - best-effort
            pass
    return primary, True


def _issue_branch_start_ref(
    client: Any, services: Any, state: PipelineState, directory: str
) -> str:
    """The ref a fresh issue branch is cut from — shared by the create and
    the reset paths so both agree.

    Explicit ``base_branch``: STRICT — the fresh remote ref must exist (a
    typo fails loudly, never a silent fallback). Otherwise auto-detect
    (``main``, then ``master``) → ``origin/<base>`` when the remote ref is
    there, else the LOCAL base ref (fetch failed / detached — the create
    path's branch cut falls back the same way). Callers fetch origin first
    (``_fetch_origin``): a stale local base would diverge and conflict on
    merge (the README-rewrite bug)."""
    explicit_base = (state.get("base_branch") or "").strip()
    if explicit_base:
        # Explicit issue selection: STRICT — the ref must exist on origin.
        code, _ = client.run_shell_command(
            f"git rev-parse --verify --quiet origin/{explicit_base}",
            cwd=directory,
        )
        if code != 0:
            raise RuntimeError(
                f"base branch '{explicit_base}' not found on origin — "
                "check the issue's base branch selection"
            )
        return f"origin/{explicit_base}"
    base = detect_base_branch(client, directory)
    if _ref_exists(client, directory, f"remotes/origin/{base}"):
        return f"origin/{base}"
    return base


def _ensure_checkout_branch(client: Any, directory: str, branch: str) -> None:
    """Postcondition: ``directory`` is checked out on ``branch``.

    OpenCode's worktree API lands a worktree on a DETACHED HEAD when the
    branch cannot be applied there (e.g. it is already checked out in
    another worktree) — the stage's agent would then commit into a detached
    HEAD (the push still publishes via ``HEAD:refs/heads/<branch>``, but the
    local checkout stays wrong for every later run). Verify, repair with a
    checkout, re-verify; an unrepairable state fails loudly with the
    worktree list so the escalation shows who holds the branch.
    """
    code, out = client.run_shell_command("git branch --show-current", cwd=directory)
    if code == 0 and (out or "").strip() == branch:
        return
    ccode, cout = client.run_shell_command(f"git checkout {branch}", cwd=directory)
    code, out = client.run_shell_command("git branch --show-current", cwd=directory)
    if code == 0 and (out or "").strip() == branch:
        return
    _code, listing = client.run_shell_command(
        "git worktree list --porcelain", cwd=directory
    )
    raise RuntimeError(
        f"worktree at {directory} is not checked out on branch {branch} "
        f"(HEAD: {(out or '').strip()[:80]!r}); checkout repair failed "
        f"(exit {ccode}): {tail(cout, 200)} — the branch is likely held by "
        f"another worktree:\n{tail(listing, 800)}"
    )


def _find_worktree(client: Any, project_id: str, repo_dir: str, branch: str) -> str | None:
    repo_norm = repo_dir.replace("\\", "/").rstrip("/").lower()
    for directory in client.list_worktrees(project_id):
        if directory.replace("\\", "/").rstrip("/").lower() == repo_norm:
            continue  # the main checkout itself
        try:
            code, out = client.run_shell_command("git branch --show-current", cwd=directory)
        except Exception:  # noqa: BLE001 - stale worktree listing (dir gone): skip it
            continue
        if code == 0 and out.strip() == branch:
            return directory
    return None


def ensure_worktree(
    state: PipelineState,
    services: Any,
    *,
    role: str,
    thread_id: str,
    title: str,
    issue: str,
) -> dict:
    """The issue's branch + worktree on a server role (idempotent).

    - ``dev``: branch created from the repo's base branch and pushed
      best-effort (so the testing server can fetch it); a leftover that
      collides with ALL of the issue's branch candidates is self-healed —
      the leftovers go and the primary is RESET to the base (``git branch
      -f``) instead of crashing the run; returns ``{branch, worktree}``.
    - ``test``: the branch must exist on origin (the dev stage pushed it);
      fetched, materialized locally, and checked out in its own worktree;
      returns ``{branch, test_worktree}``.

    Empty when already set up. A missing repo/workspace/registration is an
    actionable error, never a silent wrong-directory run.
    """
    dev = role == "dev"
    if dev and state.get("branch") and state.get("worktree"):
        return {}
    if not dev and state.get("branch") and state.get("test_worktree"):
        return {}
    if services is None:
        raise RuntimeError("OpenCode services not configured — cannot set up the issue worktree")
    directory = ensure_checkout(services, role, state)
    client = services.client_for(role)
    project = client.find_project(directory)

    branch = state.get("branch")
    reset = False
    if dev:
        if not branch:
            branch, reset = _issue_branch(
                client, services, state, directory, title, issue, thread_id
            )
        if not _branch_exists(client, directory, branch):
            # Fetch first and branch from the FRESH remote ref (a stale local
            # base would diverge and conflict on merge); the start ref resolves
            # the same way on the reset path below.
            _fetch_origin(client, services, state, directory)
            start = _issue_branch_start_ref(client, services, state, directory)
            code, _ = client.run_shell_command(
                f"git branch {branch} {start}", cwd=directory
            )
            if code != 0 and not (state.get("base_branch") or "").strip():
                # No remote-tracking ref (fetch failed / detached): fall
                # back to the local base rather than failing the stage.
                base = detect_base_branch(client, directory)
                client.run_shell_command(f"git branch {branch} {base}", cwd=directory)
            try:
                push_branch(services, "dev", state, branch, directory)
            except RuntimeError:
                pass  # best-effort (the pr stage fails loudly if it's needed)
        elif reset:
            # Self-heal (the both-candidates-exist leftover the selection
            # just swept): RESET the primary to the base — a restarted
            # pipeline cuts a FRESH branch, never carries the previous run's
            # commits. Same start-ref resolution as the create path.
            _fetch_origin(client, services, state, directory)
            start = _issue_branch_start_ref(client, services, state, directory)
            code, out = client.run_shell_command(
                f"git branch -f {branch} {start}", cwd=directory
            )
            if code != 0:
                # The branch is checked out in a lingering worktree (or
                # otherwise held): a genuinely stuck state — fail loudly with
                # the worktree listing so the escalation shows who holds it.
                _code, listing = client.run_shell_command(
                    "git worktree list --porcelain", cwd=directory
                )
                raise RuntimeError(
                    f"git branch -f {branch} {start} failed (exit {code}): "
                    f"{tail(_scrub(out, services), 200)} — the branch is likely "
                    f"held by another worktree:\n{tail(listing, 800)}"
                )
            # Converge origin best-effort: drop any stale origin/<branch> from
            # previous runs, then re-push the reset branch so the testing
            # server fetches a clean one (same swallow as the create path).
            try:
                url = _github_url(services, state, auth=True) or "origin"
                code, out = client.run_shell_command(
                    f'git ls-remote --heads "{url}" refs/heads/{branch}', cwd=directory
                )
                if code == 0 and (out or "").strip():
                    client.run_shell_command(
                        f'git push "{url}" --delete refs/heads/{branch}', cwd=directory
                    )
            except Exception:  # noqa: BLE001 - best-effort
                pass
            try:
                push_branch(services, "dev", state, branch, directory)
            except RuntimeError:
                pass  # best-effort (the pr stage fails loudly if it's needed)
    else:
        if not branch:
            raise RuntimeError(
                "no issue branch in state — the dev stages create it before testing"
            )
        _fetch_origin(client, services, state, directory)
        if not _ref_exists(client, directory, f"remotes/origin/{branch}"):
            raise RuntimeError(
                f"origin/{branch} not found on the {role} server — the branch was "
                f"never pushed (check the dev server's remote)"
            )
        if not _branch_exists(client, directory, branch):
            client.run_shell_command(f"git branch {branch} origin/{branch}", cwd=directory)

    if project is not None:
        worktree = _find_worktree(client, project["id"], directory, branch)
        if worktree is None:
            worktree = client.create_worktree(project["id"], branch=branch)
    else:
        # Fresh clone: no OpenCode project registration — plain git worktree.
        worktree = _shell_worktree(client, directory, branch, _workspace_of(services, role))
    # The worktree must actually BE on the branch (the API can land a detached
    # HEAD when the branch cannot be applied) — verify/repair before any agent
    # runs in it.
    _ensure_checkout_branch(client, worktree, branch)
    return {"branch": branch, ("worktree" if dev else "test_worktree"): worktree}


def _workspace_of(services: Any, role: str) -> str:
    info = services.registry.get(role)
    if not info.workspace:
        raise RuntimeError(
            f"{role} server has no workspace configured (pipeline/servers -> {role})"
        )
    return info.workspace


def _worktree_still_listed(client: Any, repo: str, directory: str) -> bool:
    """Whether ``git worktree list`` still shows ``directory`` (path
    comparison normalizes separators/case, as in :func:`_find_worktree`).
    Unreadable listings count as "still present" — never claim a removal
    that can't be verified."""
    try:
        code, out = client.run_shell_command("git worktree list --porcelain", cwd=repo)
    except Exception:  # noqa: BLE001
        return True
    if code != 0:
        return True
    target = directory.replace("\\", "/").rstrip("/").lower()
    for line in (out or "").splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :].strip().replace("\\", "/").rstrip("/").lower()
            if path == target:
                return True
    return False


def _remove_worktree(
    services: Any, role: str, state: PipelineState, field: str
) -> tuple[bool, str | None]:
    """Force-remove one issue worktree on a server role (best-effort).

    Prefers the OpenCode worktree API when the repo has a project
    registration (how the worktree was created — the DELETE also drops any
    server-side registration); otherwise a plain ``git worktree remove
    --force`` through the shell (fresh-clone shell worktrees). Returns
    ``(removed, error)`` — never raises.
    """
    directory = state.get(field)
    if not directory:
        return True, None
    try:
        repo = repo_dir(services, role, state)
        client = services.client_for(role)
    except Exception as exc:  # noqa: BLE001 - missing repo/workspace/server: report
        return False, f"{role}: {exc}"
    api_error: str | None = None
    try:
        project = client.find_project(repo)
    except Exception:  # noqa: BLE001 - API unreachable: the shell path may still work
        project = None
    if project is not None:
        try:
            client.remove_worktree(project["id"], directory, force=True)
            return True, None
        except Exception as exc:  # noqa: BLE001 - fall through to plain git
            api_error = str(exc)
    try:
        code, out = client.run_shell_command(
            f'git worktree remove --force "{directory}"', cwd=repo
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"{role} ({directory}): {api_error or exc}"
    if code == 0:
        return True, None
    # Idempotency: a worktree already gone (removed/pruned by a crashed
    # earlier attempt) counts as removed; anything else (locked, ...) is a
    # real failure worth reporting.
    if not _worktree_still_listed(client, repo, directory):
        return True, None
    return False, (
        f"{role} ({directory}): git worktree remove failed (exit {code}): "
        f"{tail(_scrub(out, services), 200)}"
    )


def cleanup_worktrees(services: Any, state: PipelineState) -> tuple[dict, str]:
    """Delete the issue's dev + test worktrees — called at terminal states.

    The worktrees are disposable: when an issue ends (done / cancelled /
    terminal escalated) its checkout on the dev server and on the testing
    server is removed, so the VMs don't accumulate one per issue forever.
    (``cleanup_branches`` deletes the issue's branch next — the merged PR is
    the record.) Removal is FORCED: uncommitted edits are lost by design —
    committed+pushed work lives on the branch.

    Best-effort — never raises: failures come back in the outcome string
    (the terminal node puts it on the timeline), so a cleanup problem can
    never break the terminal transition. Returns ``(updates, outcome)``: the
    updates clear the fields of worktrees that are gone, so a later re-run
    recreates them instead of syncing to a dead directory.
    """
    if services is None:
        return {}, "none (no OpenCode services configured)"
    updates: dict = {}
    removed: list[str] = []
    failed: list[str] = []
    for role, field, label in (
        ("dev", "worktree", "dev"),
        ("test", "test_worktree", "test"),
    ):
        if not state.get(field):
            continue
        ok, error = _remove_worktree(services, role, state, field)
        if ok:
            updates[field] = None
            removed.append(label)
        else:
            failed.append(error or f"{role}: unknown error")
    if not removed and not failed:
        return {}, "none"
    parts: list[str] = []
    if removed:
        parts.append("removed " + " + ".join(removed))
    if failed:
        parts.append("failed: " + "; ".join(failed))
    return updates, "; ".join(parts)


def _delete_local_branch(client: Any, services: Any, repo: str, branch: str) -> None:
    """``git branch -D`` in the repo dir; raises on a real failure.

    Idempotent: a branch that no longer exists counts as deleted (a prior
    cleanup or a manual delete got there first) — mirrors the worktree
    cleanup's "already gone == removed" check (``_branch_exists`` via
    ``git show-ref``)."""
    code, out = client.run_shell_command(f"git branch -D {branch}", cwd=repo)
    if code == 0:
        return
    if not _branch_exists(client, repo, branch):
        return  # already gone — idempotent success
    raise RuntimeError(
        f"git branch -D {branch} failed (exit {code}): {tail(_scrub(out, services), 200)}"
    )


def cleanup_branches(
    services: Any,
    state: PipelineState,
    extra_branches: list[str] | None = None,
) -> tuple[dict, str]:
    """Delete the issue's branch — called at terminal states, AFTER
    :func:`cleanup_worktrees` (the worktrees are gone, so the branch is not
    checked out anywhere and deletes cleanly).

    ``extra_branches``: the rest of the issue's branch FAMILY (the restart /
    cancel path passes the title's thread-suffixed candidates,
    :func:`issue_branch_candidates`) — each goes through the same
    best-effort dev-local + origin + test-local steps. The canonical primary
    is deliberately NOT an extra: it may belong to another issue with the
    same title, so it is deleted only as ``state.branch`` (the main target).

    Same best-effort contract — never raises, failures come back in the
    outcome string (the terminal node puts it on the timeline). The record of
    a finished issue is the MERGED PR, not the branch: the local branch goes
    on the dev server (plus its origin branch, when the remote still lists it
    — never pushed / already auto-deleted counts as gone) and on the testing
    server (local only — origin is the same GitHub repo, so dev already
    deleted it).

    ``state.branch`` is deliberately NOT cleared: the dashboard's PR panel
    renders it after the issue is done. Returns ``(updates, outcome)`` —
    ``updates`` is always empty (nothing to clear).
    """
    if services is None:
        return {}, "none (no OpenCode services configured)"
    branch = (state.get("branch") or "").strip()
    targets = [branch] if branch else []
    for extra in extra_branches or []:
        extra = (extra or "").strip()
        if extra and extra not in targets:
            targets.append(extra)
    if not targets:
        return {}, "none"
    removed: list[str] = []
    failed: list[str] = []

    # dev: the local branches + the origin branches (independent best-effort
    # steps — a locked worktree holding the local branch must not spare the
    # remote one).
    try:
        repo = repo_dir(services, "dev", state)
        client = services.client_for("dev")
        for target in targets:
            try:
                _delete_local_branch(client, services, repo, target)
                removed.append("dev")
            except Exception as exc:  # noqa: BLE001
                failed.append(f"dev: {exc}")
            try:
                url = _github_url(services, state, auth=True) or "origin"
                code, out = client.run_shell_command(
                    f'git ls-remote --heads "{url}" refs/heads/{target}', cwd=repo
                )
                if code != 0:
                    raise RuntimeError(
                        f"git ls-remote failed (exit {code}): {tail(_scrub(out, services), 200)}"
                    )
                if (out or "").strip():
                    # The remote still lists the branch — delete it there too.
                    # Empty output = already gone (never pushed, or GitHub
                    # auto-deleted after merge): idempotent success.
                    code, out = client.run_shell_command(
                        f'git push "{url}" --delete refs/heads/{target}', cwd=repo
                    )
                    if code != 0:
                        raise RuntimeError(
                            f"origin branch deletion failed (exit {code}): "
                            f"{tail(_scrub(out, services), 200)}"
                        )
                removed.append("origin")
            except Exception as exc:  # noqa: BLE001
                failed.append(f"origin: {exc}")
    except Exception as exc:  # noqa: BLE001 - missing repo/workspace/server: report
        failed.append(f"dev: {exc}")

    # test: the LOCAL branches only. They exist only when the test stage ran —
    # guarded by the test worktree field, like cleanup_worktrees (the field
    # is still set here: callers pass the pre-cleanup state).
    if state.get("test_worktree"):
        try:
            repo = repo_dir(services, "test", state)
            client = services.client_for("test")
            for target in targets:
                try:
                    _delete_local_branch(client, services, repo, target)
                    removed.append("test")
                except Exception as exc:  # noqa: BLE001
                    failed.append(f"test: {exc}")
        except Exception as exc:  # noqa: BLE001
            failed.append(f"test: {exc}")

    if not removed and not failed:
        return {}, "none"
    parts: list[str] = []
    if removed:
        # Family branches repeat the labels — report each once.
        parts.append("removed " + " + ".join(dict.fromkeys(removed)))
    if failed:
        parts.append("failed: " + "; ".join(failed))
    return {}, "; ".join(parts)


# -- agent runs ---------------------------------------------------------------------


def _snapshot_message_ids(client: Any, session_id: str) -> set[str]:
    """The session's message ids BEFORE the send — the poll's fail-fast check
    reads only NEW idle messages (a resumed session carries previous runs'
    idles; those must not fail this run out). Best-effort: an unreadable
    history degrades to deadline-only waiting."""
    try:
        return {
            str(m.get("id"))
            for m in client.get_messages(session_id)
            if m.get("id")
        }
    except Exception:  # noqa: BLE001 — best effort
        return set()


def _summary_diagnostics(client: Any, session_id: str) -> str:
    """Best-effort context for the missing-summary escalation: the latest idle
    outcome + the last assistant message's tail. The final text may be EMPTY
    (the agent can end on a tool call) — ``get_final_text`` raises then, and
    the diagnostics degrade to the outcome alone. Never raises."""
    try:
        text, outcome = client.get_final_text(session_id)
    except Exception:  # noqa: BLE001
        text, outcome = "", None
    return (
        f"last idle outcome: {outcome or 'unknown'}; "
        f"last assistant message: {tail(text or '', 300)!r}"
    )


def _ps_quote(value: str) -> str:
    """A single-quoted PowerShell literal (embedded quotes doubled)."""
    return "'" + value.replace("'", "''") + "'"


def _summary_probe_command(path: str, family: str) -> str:
    """The size probe: prints the file's byte size or ``MISSING`` — and ALWAYS
    exits 0, so a non-zero exit means the PROBE broke (wrong shell family,
    quoting), never "file not there". The families disagree on syntax: a bare
    ``wc -c < f`` is a PARSE ERROR under PowerShell (the Windows dev server's
    shell) — it exited 1 on every tick while the file sat there, and the poll
    mistook that for "not yet" forever."""
    if family == "powershell":
        p = _ps_quote(path)
        return (
            f"if (Test-Path -LiteralPath {p}) "
            f"{{ (Get-Item -LiteralPath {p}).Length }} else {{ 'MISSING' }}"
        )
    return f'if [ -f "{path}" ]; then wc -c < "{path}"; else echo MISSING; fi'


def _summary_read_command(path: str, family: str) -> str:
    """The content read-back. PowerShell's ``cat`` alias is Get-Content, which
    decodes BOM-less UTF-8 as ANSI (mojibake) and whose console encoding may
    not be UTF-8 — the PS form sets the output encoding and reads explicitly
    as UTF-8 (verified byte-exact through the client's httpx)."""
    if family == "powershell":
        return (
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
            f"Get-Content -LiteralPath {_ps_quote(path)} -Raw -Encoding UTF8"
        )
    return f'cat "{path}"'


def _summary_delete_command(path: str, family: str) -> str:
    """The pre-send freshness delete (``rm -f`` semantics: a missing file is
    fine). ``rm -f`` is NOT portable — PowerShell rejects ``-f`` as an
    ambiguous parameter (Force vs Filter) and leaves the file IN PLACE, which
    would let a stale file read as fresh output after an attempt-reset."""
    if family == "powershell":
        return (
            f"Remove-Item -LiteralPath {_ps_quote(path)} "
            f"-Force -ErrorAction SilentlyContinue"
        )
    return f'rm -f "{path}"'


def _wait_for_summary(
    client: Any,
    services: Any,
    session_id: str,
    directory: str,
    path: str,
    *,
    deadline: float,
    seen_message_ids: set[str],
) -> str:
    """Poll for the agent's summary file; return its (token-scrubbed) content.

    THE COMPLETION SIGNAL: the file exists, is non-empty, and its size is
    STABLE across two consecutive probes (the agent's write has settled) —
    the session going idle is deliberately NOT the signal (a delegated
    background agent leaves the session idle while the work runs). A NEW idle
    message with an error outcome fails fast (the run died; the file will not
    come); a new idle with any other outcome keeps the poll going (the run
    finished — delegated work may still write the file). Probe failures (a
    non-zero exit counts too — the probe ALWAYS exits 0 with either the size
    or the ``MISSING`` sentinel, so anything else means the probe BROKE) are
    tolerated up to ``_SUMMARY_PROBE_FAILURE_CAP`` consecutive failures (a
    transient blip must not escalate a finished agent; a dead or
    wrong-shell-family probe must not poll forever).

    The deadline passing raises a RuntimeError carrying diagnostics —
    :func:`work_node` turns it into the ``stage_error`` escalation. There is
    NO fallback to the final message: an unprovable completion never ships.
    """
    family = client.shell_family()
    probe_cmd = _summary_probe_command(path, family)
    read_cmd = _summary_read_command(path, family)
    last_size = -1
    probe_failures = 0
    last_probe_error = ""
    while True:
        # Fail fast on a NEW idle message with an error outcome (newest-first:
        # the first idle not in the pre-send snapshot is this run's).
        try:
            messages = client.get_messages(session_id)
        except Exception:  # noqa: BLE001 — diagnostics are best-effort
            messages = []
        for message in messages:
            if message.get("type") != "idle":
                continue
            if str(message.get("id")) in seen_message_ids:
                break  # older history — nothing new to react to
            outcome = str(message.get("outcome") or "").lower()
            if outcome in _SUMMARY_ERROR_OUTCOMES:
                raise RuntimeError(
                    f"agent run failed (idle outcome '{outcome}') before "
                    f"writing the summary file {path} — "
                    f"{_summary_diagnostics(client, session_id)}"
                )
            break  # a new non-error idle: the run finished; keep polling for
            # the file (delegated work may still write it) until the deadline
        # Probe the file's size (one shell per tick). The probe is
        # shell-family specific and ALWAYS exits 0 with either the byte size
        # or the MISSING sentinel — so a non-zero exit or unparseable output
        # means the PROBE broke (a wrong-family command once polled forever:
        # every probe "succeeded" with empty stdout and read as "not yet").
        try:
            code, out = client.run_shell_command(probe_cmd, cwd=directory, timeout=60)
            if code != 0:
                raise RuntimeError(f"probe exited {code}: {(out or '').strip()[:160]}")
            stripped = (out or "").strip()
            token = stripped.split()[-1] if stripped else ""
            if token.upper() == "MISSING":
                size = 0  # legitimately absent: keep polling, NOT a failure
            else:
                size = int(token)  # ValueError → probe failure
            probe_failures = 0
        except Exception as exc:  # noqa: BLE001 — transient: retry until the cap
            probe_failures += 1
            last_probe_error = f"{type(exc).__name__}: {exc}"
            if probe_failures >= _SUMMARY_PROBE_FAILURE_CAP:
                # The executable rides the diagnostic: a misclassified shell
                # (cmd.exe, fish — neither is a happy-path family) is obvious
                # at a glance instead of needing log archaeology.
                executable = str(getattr(client, "shell_path", "") or "")
                raise RuntimeError(
                    f"summary file probe failed {_SUMMARY_PROBE_FAILURE_CAP} "
                    f"time(s) in a row ({path}, shell family '{family}'"
                    + (f", executable {executable!r}" if executable else "")
                    + f"): {last_probe_error}"
                )
            size = 0
        if size > 0 and size == last_size:
            # Stable and non-empty: read the content back (bounded by the
            # client's shell-output collection cap; sliced to the store's).
            # Whitespace-only content IS accepted — a settled file is the
            # agent's output, even a degenerate one (the verdict parsers'
            # safe sides handle it: a missing verdict bounces, never ships).
            # Only a MISSING/EMPTY file keeps the poll going.
            try:
                code, content = client.run_shell_command(
                    read_cmd, cwd=directory, timeout=120
                )
                if code == 0:
                    return _scrub(content[:SUMMARY_READ_CAP], services)
            except Exception:  # noqa: BLE001 — fall through to the next tick
                pass
        last_size = size
        if time.monotonic() > deadline:
            raise RuntimeError(
                f"summary file {path} did not appear within the stage timeout "
                f"— the agent finished (or stalled) without writing it. "
                f"{_summary_diagnostics(client, session_id)}"
            )
        time.sleep(SUMMARY_POLL_INTERVAL)


def _persist_summaries_shell(
    client: Any,
    directory: str,
    paths: list[str],
    *,
    thread_id: str,
    stage_id: str,
) -> str | None:
    """Commit summary files that are NOT committed yet (Phase-1 ownership:
    the pipeline commits for the shell-less plan stage and the parallel
    reviewers). Returns a timeline-note string, or None when nothing was
    committed / the check could not run."""
    uncommitted: list[str] = []
    for path in paths:
        try:
            code, out = client.run_shell_command(
                f'git log -1 --format=%H -- "{path}"', cwd=directory, timeout=60
            )
        except Exception:  # noqa: BLE001 — best effort: the note says so
            return "summary-commit check failed (server unreachable)"
        if code != 0 or not (out or "").strip():
            uncommitted.append(path)
    if not uncommitted:
        return None
    try:
        added = " ".join(f'"{p}"' for p in uncommitted)
        client.run_shell_command(f"git add -- {added}", cwd=directory, timeout=120)
        code, out = client.run_shell_command(
            f'git commit -m "pab({thread_id}): {stage_id} summary"',
            cwd=directory,
            timeout=120,
        )
        if code == 0:
            return "pipeline committed the agent's summary file"
        return f"could not commit the summary file (exit {code}): {tail(out, 200)}"
    except Exception as exc:  # noqa: BLE001
        return f"could not commit the summary file: {tail(str(exc), 200)}"


def persist_summaries(
    services: Any,
    role: str,
    state: PipelineState,
    directory: str | None,
    paths: list[str],
    *,
    thread_id: str,
    stage_id: str,
    branch: str = "",
    push: bool = True,
) -> dict:
    """Phase-1 summary-file bookkeeping (pre-proxy): keep the committed file
    committed, and publish it.

    - verify each summary file is COMMITTED; the uncommitted ones are committed
      on the agent's behalf (loud via the returned delta — a contract violation,
      not fatal: the output text is already in hand);
    - ``push`` (default): best-effort push so the commit reaches origin even
      when the stage has no push site of its own (plan, review, pr-draft).
      ``push=False`` leaves the push to the node's own site (implement/test/
      pr-conflict carry resume markers right after).

    Best-effort throughout — a bookkeeping failure never fails the node.
    Returns a DELTA FRAGMENT to merge into the node's OWN timeline event
    (keys ``summary_commit`` / ``summary_push``, present only when there is
    something to report) — the timeline stays curated: one event per node
    run, no bookkeeping events of its own.
    """
    delta: dict = {}
    if not paths or not directory or services is None:
        return delta
    client = services.client_for(role)
    note = _persist_summaries_shell(
        client, directory, paths, thread_id=thread_id, stage_id=stage_id
    )
    if note:
        delta["summary_commit"] = note
    if push and branch:
        try:
            push_branch(services, role, state, branch, directory)
        except Exception as exc:  # noqa: BLE001 — best effort by contract
            delta["summary_push"] = f"best-effort push failed: {tail(str(exc), 200)}"
    return delta


def _track_session(
    services: Any,
    thread_id: str | None,
    stage_key: str,
    session_id: str,
    role: str,
    run_id: str | None = None,
    message_id: str | None = None,
    summary_path: str | None = None,
    summary_directory: str | None = None,
) -> None:
    """Record a stage's session id in the store the moment it exists.

    Graph state only commits when a node RETURNS — a run cancelled mid-stage
    loses the session id, and the stop path (which reads ``state.sessions``)
    then could not interrupt the orphan: the agent kept working after Stop.
    The store copy (``pipeline/sessions/<thread_id>`` -> ``<stage_key>``) is
    written here, before the wait, so Stop can always find the session.

    With ``run_id``/``message_id`` the item doubles as the run's IN-FLIGHT
    intent marker: the work this run started (the agent prompt / shell
    command, identified by its message id). A crash re-run of the SAME run
    (Aegra's lease reaper re-enqueues a run whose worker died; the ``run_id``
    is stable across the re-queue and new for a new run) reads the marker and
    RECOVERS the work instead of starting it twice — see
    :func:`run_stage_agent` / :func:`run_stage_shell`. Omitting ``run_id``
    (re)writes the item WITHOUT the intent fields — that is also how a run
    consumes its marker once the work is in hand.

    ``summary_path``/``summary_directory`` ride alongside (NOT intent fields —
    they survive the consume rewrite): the ``git_resume`` recovery reads the
    agent's summary file back through them when a pipeline push failed AFTER
    the agent's work was done.
    Best-effort: a store failure never breaks the agent run.
    """
    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is None or ns is None or not thread_id:
        return
    value: dict[str, Any] = {"session": session_id, "role": role}
    if run_id:
        value["run_id"] = run_id
        value["message_id"] = message_id
    if summary_path:
        value["summary_path"] = summary_path
        value["summary_directory"] = summary_directory
    try:
        store.put(tuple(ns) + (str(thread_id),), stage_key, value)
    except Exception:  # noqa: BLE001 — best effort
        pass


def _tracked_session(
    services: Any, thread_id: str | None, stage_key: str
) -> dict | None:
    """The store-side tracking item for a stage key (None when untracked or
    unavailable) — the read half of :func:`_track_session`. A crash re-run
    uses it to find the session the died node created (its id never reached
    ``state.sessions``). Best-effort: a store failure means no recovery,
    never a broken run."""
    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is None or ns is None or not thread_id:
        return None
    try:
        for item in store.search(tuple(ns) + (str(thread_id),), limit=50):
            if (item.key or "") == stage_key:
                value = item.value
                return value if isinstance(value, dict) else None
    except Exception:  # noqa: BLE001 — best effort
        pass
    return None


def clear_tracked_sessions(services: Any, thread_id: str | None) -> None:
    """Wipe the thread's store-side session tracking (``pipeline/sessions/
    <thread_id>``) — the escalation ``restart``'s half of the fresh-start
    contract.

    Retries always ADOPT the old session from the tracking (see
    :func:`run_stage_agent`), so clearing ``state.sessions`` alone would
    still resurrect the previous run's sessions: the trail goes too, and the
    restarted pipeline's stages create genuinely fresh sessions.

    Every item under the thread's namespace is deleted when the store exposes
    a ``delete``; otherwise each item is tombstoned (``{"session": None,
    "role": ""}`` — the established sync-write pattern the nodes use; every
    reader treats a falsy session as "no session"). Best-effort by contract —
    never raises, mirroring :func:`cleanup_worktrees`: a tracking-cleanup
    failure must never block the restart (a stale item degrades to resuming
    the old session on the next retry, never to a crash).
    """
    if services is None or not thread_id:
        return
    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is None or ns is None:
        return
    namespace = tuple(ns) + (str(thread_id),)
    delete = getattr(store, "delete", None)
    try:
        for item in store.search(namespace, limit=50):
            key = item.key or ""
            if callable(delete):
                try:
                    delete(namespace, key)
                    continue
                except Exception:  # noqa: BLE001 — fall back to tombstoning
                    pass
            store.put(namespace, key, {"session": None, "role": ""})
    except Exception:  # noqa: BLE001 — best effort by contract
        pass


def _session_alive(client: Any, session_id: str) -> bool:
    """Whether the session still exists. A 404 means it is GONE (recreate);
    transient errors conservatively count as alive (never churn on a flaky
    server) — the send itself fails loudly if the session really is gone."""
    try:
        client.get_session(session_id)
    except OpenCodeError as exc:
        return exc.status != 404
    except Exception:  # noqa: BLE001 — be conservative on unknown failures
        return True
    return True


def _recover_agent_text(
    services: Any,
    thread_id: str | None,
    stage_id: str,
    *,
    role: str = "dev",
    state: PipelineState | None = None,
) -> str | None:
    """Read back a stage agent's output after the node died on a pipeline
    git op (the ``state.git_resume`` path's only input).

    The failed run's updates never committed to the graph state — but
    :func:`_track_session` wrote the session id AND the summary-file pointers
    to the store (``pipeline/sessions/<thread>/<stage>``) BEFORE the wait, so
    both are findable there (``state.sessions`` is the fallback for threads
    whose tracking predates that).

    PREFERENCE: the SUMMARY FILE on disk (the agent's official output — the
    git_resume path runs after a failed push, so the agent's work is done and
    its file is the authoritative text), then the session's final message
    (legacy fallback — sessions whose tracking predates the summary pointers,
    or a file that went missing). Returns ``None`` when neither is readable —
    the caller then falls back to a full node run, never crashes."""
    if services is None:
        return None
    session_id: str | None = None
    tracked = _tracked_session(services, thread_id, stage_id) or {}
    if tracked.get("session"):
        session_id = str(tracked["session"])
        role = str(tracked.get("role") or role)
    elif state is not None:
        session_id = (state.get("sessions") or {}).get(stage_id)

    # The summary file first (the tracking item carries its pointers — they
    # survive the consume rewrite precisely for this path).
    summary_path = tracked.get("summary_path")
    summary_dir = tracked.get("summary_directory")
    if summary_path and summary_dir:
        try:
            client = services.client_for(role)
            code, content = client.run_shell_command(
                _summary_read_command(summary_path, client.shell_family()),
                cwd=summary_dir,
                timeout=60,
            )
            if code == 0 and (content or "").strip():
                return _scrub(content[:SUMMARY_READ_CAP], services)
        except Exception:  # noqa: BLE001 — file gone/unreadable: fall through
            pass

    if not session_id:
        return None
    try:
        text, _outcome = services.client_for(role).get_final_text(session_id)
    except Exception:  # noqa: BLE001 — session gone/unreadable: caller falls back
        return None
    return text or None


def run_stage_agent(
    state: PipelineState,
    services: Any,
    *,
    role: str,
    stage_id: str,
    prompt: str,
    summary_path: str,
    summary_commit: str = "",
    model: str | dict | None = None,
    directory: str | None = None,
    permissions: list[dict] | None = None,
    env: dict[str, str] | None = None,
    session_key: str | None = None,
    timeout: float | None = None,
    thread_id: str | None = None,
    retry_prompt: str | None = None,
    run_id: str | None = None,
) -> tuple[str, str | None, dict]:
    """Run (or resume) the stage's agent session; returns (text, outcome, updates).

    THE RETURNED ``text`` IS THE SUMMARY FILE'S CONTENT — the agent's official
    output (module docstring). ``summary_path`` (worktree-relative,
    ``.pab/<thread>/<stage>/output<n>.md``) is the COMPLETION SIGNAL: this
    function appends the summary contract
    (:func:`plan_approve_build.nodes.prompts.summary_contract`) to the prompt
    it sends and POLLS for the file instead of waiting for the session to go
    idle — idle is not a trustworthy signal (an agent that delegates to a
    background agent leaves the session idle while the work runs). Missing
    file at the deadline → a loud escalation (via :func:`work_node`), NEVER a
    fallback to the final message. ``summary_commit`` is the contract's
    commit instruction (a ``prompts.SUMMARY_COMMIT_*`` constant — the nodes
    pass the one their stage's ownership calls for).

    The contract is appended to EVERY sent prompt — CONTINUE continuations
    included: the attempt number is IN the path, so a retry always points at
    the CURRENT attempt's file. The current attempt's path is cleared
    (``rm -f``) before the send, so a stale file there (an escalation
    ``continue`` resets the attempt count — ``n`` can repeat) is never read
    as fresh output.

    Round 1 creates the session (with model/permissions/env); retries resume
    the SAME session — README: "retries resume the old session" — UNLESS the
    resolved model changed since creation (OpenCode pins a session's model and
    ignores patches): the session is then recreated on the new model. The model
    resolves as: explicit ``model`` argument -> ``services.default_model`` ->
    the server's own default (unset model).

    RETRY ADOPTION: a node that fails hard never RETURNS, so its session id
    never reaches ``state.sessions`` — when a retry (a NEW run, or a bare
    re-invocation without a ``run_id``) finds no session in state for this
    key, it ADOPTS the store-tracked one (the failed attempt's trail): the
    retry continues the old session with the continuation, never a fresh
    template run. A tracked session exists only when this thread's stage
    actually ran, and the one intentional fresh start (an escalation
    ``restart``) wipes the tracking first (:func:`clear_tracked_sessions`) —
    so a surviving tracked session is always safe to resume. A tracked
    session gone server-side (404) falls back to fresh creation, and an
    adopted session is interrupted best-effort first (a dead run's agent
    generation may still be in flight).

    A RESUMED session already carries the full stage brief, so it gets
    ``retry_prompt`` (the continuation: only what is new) when the node
    provides one; a (re)created session — a fresh run, or a model change that
    recreated it — always gets the full ``prompt``, never the continuation
    (the new session would have no context).

    ``thread_id`` enables the store-side session tracking (see
    :func:`_track_session`) so a cancelled run's session stays interruptible.

    CRASH RECOVERY (``run_id``): a run that died mid-stage is re-enqueued by
    Aegra's lease reaper and the graph resumes at the last checkpoint — the
    node runs again and must NOT start a second agent run for the stage: the
    original prompt may still be generating (or have finished during the
    outage). The store tracking doubles as the in-flight intent marker: when
    it carries the CURRENT ``run_id`` (stable across the re-queue, new for a
    new run) and the recorded prompt message exists, the run POLLS THE SUMMARY
    FILE instead of sending anything — no pre-delete, no re-send: a file
    already on disk is THIS attempt's work (it may even have been written
    during the outage). A prompt that never landed (message 404) or an intent
    from ANOTHER run falls through to the normal send. Recovery takes
    precedence over the adoption above; without a ``run_id`` the adoption
    applies unchanged.
    """
    if services is None:
        raise RuntimeError("OpenCode services not configured")
    if not directory:
        raise RuntimeError(
            "run_stage_agent needs the worktree directory — the summary-file "
            "poll reads and pre-deletes through it"
        )
    if not summary_path:
        raise RuntimeError(
            "run_stage_agent needs a summary_path — the polled output file "
            "(nodes/agents.summary_rel_path)"
        )
    contract = prompts.summary_contract(summary_path, summary_commit)
    key = session_key or stage_id
    client = services.client_for(role)
    if model is None:
        model = getattr(services, "default_model", None)
    sessions = dict(state.get("sessions") or {})
    session_id = sessions.get(key)
    # The store tracking doubles as the in-flight intent marker — read it for
    # EVERY run: THIS run's work may be in flight in the session the state
    # carries (a later round), the session itself may be missing (the crash
    # happened before the node committed), or a RETRY of a failed attempt (a
    # new run) needs to adopt the session the failed run left behind.
    tracked = _tracked_session(services, thread_id, key) or {}
    recovered = False
    adopted = False
    if (
        not session_id
        and run_id
        and tracked.get("run_id") == run_id
        and tracked.get("session")
    ):
        # Crash re-run: this run's session never reached the state — the
        # intent marker (written BEFORE the wait) identifies it. ONLY a
        # matching intent recovers; anything else falls through to adoption.
        session_id = str(tracked["session"])
        recovered = True
    elif not session_id and tracked.get("session"):
        # Retry adoption: a NEW run (another run_id, or no run id at all)
        # with no session in state for this stage — the failed attempt's node
        # never RETURNED, so its session id only ever lived in the store
        # tracking. Retries always use the old session; the one intentional
        # fresh start (an escalation `restart`) wipes the tracking first
        # (clear_tracked_sessions), so a surviving tracked session is always
        # the right one to resume — with the feedback-only continuation,
        # never the full template.
        session_id = str(tracked["session"])
        adopted = True
    if (recovered or adopted) and not _session_alive(client, session_id):
        # The tracked session is gone (deleted server-side): forget it — the
        # normal flow below creates a fresh one (never a 404 loop).
        session_id = None
        recovered = False
        adopted = False
        tracked = {}
    resumed = session_id is not None
    if session_id and not _session_model_matches(client, session_id, model):
        # The resolved model changed since the session was created (settings
        # default, pin edit). OpenCode pins a session's model at creation and
        # ignores model patches, so resuming would keep the stale model —
        # recreate the session on the new one instead.
        try:
            client.delete_session(session_id)
        except Exception:  # noqa: BLE001 — best effort; creation below fixes state
            pass
        session_id = None
        resumed = False
        recovered = False
        adopted = False
    if not session_id:
        session_id = client.create_session(
            title=stage_id,
            directory=directory,
            model=model,
            permissions=permissions,
            metadata={"pipeline_stage": stage_id, "thread_id": thread_id},
        )
        sessions[key] = session_id
        if env:
            client.set_session_environment(session_id, env)
        resumed = False
        recovered = False
    # A recovered/adopted session rides the result too: from the next round
    # on it is tracked through the state (the store copy stays for the stop
    # path).
    sessions.setdefault(key, session_id)
    if adopted:
        # The previous run may have died while its agent generation was still
        # in flight (the orphan the Stop path handles): interrupt
        # best-effort so this run's prompt never collides with it.
        # Interrupting a completed/idle session is a no-op.
        try:
            client.interrupt_session(session_id)
        except Exception:  # noqa: BLE001 — best effort; the send below decides
            pass
    # Timeout resolution: work.timeout -> services.default_timeout -> the
    # client's own cap. The deadline bounds the SUMMARY poll (the completion
    # signal) — idle is diagnostic only.
    wait_timeout = effective_timeout(timeout, services)
    wait_cap = wait_timeout if wait_timeout is not None else client.wait_timeout
    if run_id and tracked.get("run_id") == run_id and tracked.get("message_id"):
        # This run already sent its prompt (the intent marker carries the
        # current run_id — the session may be the state's own (a later
        # round) or the one just recovered): the agent run is in flight — or
        # finished during the outage. Poll the summary file out; never send
        # twice, never pre-delete (a file on disk is THIS attempt's work).
        message_id = str(tracked["message_id"])
        try:
            landed = client.get_message(session_id, message_id) is not None
        except Exception:  # noqa: BLE001 — conservative: assume landed; never double-send
            landed = True
        if landed:
            text = _wait_for_summary(
                client,
                services,
                session_id,
                directory,
                summary_path,
                deadline=time.monotonic() + wait_cap,
                seen_message_ids=_snapshot_message_ids(client, session_id),
            )
            # The marker is consumed: a later round of the SAME run must send
            # its own prompt, not recover this one. The summary pointers ride
            # on (a later git_resume recovery reads them back).
            _track_session(
                services,
                thread_id,
                key,
                session_id,
                role,
                summary_path=summary_path,
                summary_directory=directory,
            )
            return text, "succeeded", {"sessions": sessions}
        # 404: the intent was written but the prompt never landed — fall
        # through and send it fresh (the marker is rewritten below).
    # Freshness: clear the CURRENT attempt's path before the send — a stale
    # file there (an escalation `continue` reset the attempt count, so `n`
    # can repeat) must never be read as fresh output. Delete semantics: a
    # missing file is fine — the command is shell-family specific because
    # ``rm -f`` is an AMBIGUOUS parameter under PowerShell (Force vs Filter)
    # and would leave the file IN PLACE. An unreachable server raises loudly
    # (the send below would fail the same way).
    client.run_shell_command(
        _summary_delete_command(summary_path, client.shell_family()),
        cwd=directory,
        timeout=60,
    )
    # Track the session BEFORE the wait: a cancel during the wait would
    # otherwise leave it untracked and unstoppable. With ``run_id`` the
    # intent marker (this run + the prompt's message id) rides the same item
    # — a crash re-run recovers THIS prompt instead of sending a second one.
    # The send is idempotent on that message id (the client's contract): a
    # re-run that somehow re-sends gets the original message back.
    prompt_message_id = f"msg_pab_{uuid4().hex}" if run_id else None
    _track_session(
        services,
        thread_id,
        key,
        session_id,
        role,
        run_id=run_id,
        message_id=prompt_message_id,
        summary_path=summary_path,
        summary_directory=directory,
    )
    client.send_prompt(
        session_id,
        ((retry_prompt or prompt) if resumed else prompt) + contract,
        message_id=prompt_message_id,
    )
    # THE COMPLETION SIGNAL: the summary file — not the session going idle
    # (a delegated background agent leaves the session idle while the work
    # runs; the poll is what makes completion trustworthy). Missing at the
    # deadline → RuntimeError with diagnostics → work_node's escalation.
    text = _wait_for_summary(
        client,
        services,
        session_id,
        directory,
        summary_path,
        deadline=time.monotonic() + wait_cap,
        seen_message_ids=_snapshot_message_ids(client, session_id),
    )
    if run_id:
        # The work is in hand: clear the intent marker (the summary pointers
        # ride on — the git_resume recovery reads them back).
        _track_session(
            services,
            thread_id,
            key,
            session_id,
            role,
            summary_path=summary_path,
            summary_directory=directory,
        )
    return text, "succeeded", {"sessions": sessions}


def run_stage_shell(
    state: PipelineState,
    services: Any,
    *,
    stage_id: str,
    role: str,
    command: str,
    cwd: str | None,
    timeout: float,
    thread_id: str | None = None,
    run_id: str | None = None,
) -> tuple[int, str, dict]:
    """Run a SHELL stage's (verify/deploy) command in a tracked OpenCode
    session; returns ``(exit_code, output, updates)``.

    Non-agentic stages still get a session so the command — and its live
    progress — is visible in the OpenCode web UI through the dashboard's
    session link. One session per shell stage per issue:
    ``state.sessions[stage_id]`` is REUSED across rounds (every CI/deploy
    round accumulates in the same session — the agent stages' resume model),
    recreated when the resolved ``cwd`` no longer matches the session's
    working directory (the session-scoped shell route runs the command THERE
    — it takes no cwd of its own).

    No agent is involved and nothing is ever prompted: the exit code and the
    full output come straight from the shell. The session is tracked in the
    store BEFORE the command runs (see :func:`_track_session`), so the
    dashboard shows the link while the command is in flight and a cancelled
    run's session stays findable. ``updates`` carries the ``sessions`` map
    for the node to merge into its result.

    RETRY ADOPTION: same rule as :func:`run_stage_agent` — a failed attempt
    never committed its session to state, so a retry (a new run, or a bare
    re-invocation) with no session in state adopts the store-tracked one:
    every round of the shell stage keeps accumulating in ONE session (the UI
    continuity the resume model is about). A dead run's command may still be
    executing in that session, so an adopted session's running shells are
    killed best-effort before the new command runs. An escalation ``restart``
    wipes the tracking first, so a surviving tracked session is always safe.

    CRASH RECOVERY (``run_id``): same contract as :func:`run_stage_agent` —
    a re-run of a run that died mid-command recovers the command's result
    through the intent marker instead of running the command a second time:
    a STILL-RUNNING command is polled to completion, one that FINISHED
    during the outage is read back (exit code + full output). That is what
    makes a self-deploy survivable: the deploy recreates the orchestrator's
    own container, and the re-enqueued run picks the finished deploy up
    instead of starting it again. Recovery takes precedence over the adoption
    above; without a ``run_id`` the adoption applies unchanged.
    """
    if services is None:
        raise RuntimeError("OpenCode services not configured")
    client = services.client_for(role)
    sessions = dict(state.get("sessions") or {})
    session_id = sessions.get(stage_id)
    # The store tracking doubles as the in-flight intent marker — read it for
    # every run (see run_stage_agent): crash recovery for a matching intent,
    # retry adoption otherwise.
    tracked = _tracked_session(services, thread_id, stage_id) or {}
    adopted = False
    if (
        not session_id
        and run_id
        and tracked.get("run_id") == run_id
        and tracked.get("session")
    ):
        # Crash re-run: this run's session never reached the state — the
        # intent marker (written BEFORE the wait) identifies it.
        session_id = str(tracked["session"])
    elif not session_id and tracked.get("session"):
        # Retry adoption (as in run_stage_agent): the failed attempt's shell
        # stage never committed its session — retries run in the OLD session
        # (nothing is prompted; the rounds keep accumulating in one session).
        # An escalation `restart` wipes the tracking first, so a surviving
        # tracked session is always safe.
        session_id = str(tracked["session"])
        adopted = True
    if session_id and not _session_directory_matches(client, session_id, cwd):
        # The cwd changed under the stage (a work.cwd edit, a new worktree) —
        # or the tracked session is GONE (a 404 reads as a mismatch; this
        # guards the adopted/recovered session the same way run_stage_agent's
        # liveness check guards the agent path): resuming would run the
        # command in the OLD directory.
        try:
            client.delete_session(session_id)
        except Exception:  # noqa: BLE001 — best effort; creation below fixes state
            pass
        session_id = None
        adopted = False
    if not session_id:
        session_id = client.create_session(
            title=stage_id,
            directory=cwd,
            metadata={"pipeline_stage": stage_id, "thread_id": thread_id},
        )
        sessions[stage_id] = session_id
    # A recovered/adopted session rides the result too (as above).
    sessions.setdefault(stage_id, session_id)
    if adopted:
        # A dead run's command may STILL be executing in this session (the
        # state copy died with the run): kill any running shell best-effort
        # so this run's command starts clean — a no-op when nothing runs.
        try:
            client.kill_running_session_shells(session_id)
        except Exception:  # noqa: BLE001 — best effort; the command below runs
            pass
    # Crash recovery: this run's command may already exist — the intent
    # marker carries the current run_id + the shell message id (the session
    # may be the state's own (a later round) or the one just recovered). The
    # client GETs the message FIRST: it recovers the recorded command's
    # result when the message exists (running -> poll; exited/killed -> read
    # back) and only POSTs when it does not (the POST never landed).
    message_id: str | None = None
    if run_id and tracked.get("run_id") == run_id and tracked.get("message_id"):
        message_id = str(tracked["message_id"])
    elif run_id:
        message_id = f"msg_shell_{uuid4().hex}"
        # The intent is written BEFORE the POST: a crash in between leaves
        # the marker, and the re-run recovers (GET-first) instead of running
        # the command twice.
        _track_session(
            services,
            thread_id,
            stage_id,
            session_id,
            role,
            run_id=run_id,
            message_id=message_id,
        )
    if not run_id:
        # Track BEFORE the command runs (no intent marker without a run): the
        # link shows while CI/deploy is in flight, and a cancelled run's
        # session stays interruptible.
        _track_session(services, thread_id, stage_id, session_id, role)
    exit_code, output = client.run_session_shell_command(
        session_id, command, cwd=cwd, timeout=timeout, message_id=message_id
    )
    if run_id:
        # The result is in hand: clear the intent marker — a later round of
        # the SAME run must run its own command, not recover this one.
        _track_session(services, thread_id, stage_id, session_id, role)
    return exit_code, output, {"sessions": sessions}


def _session_directory_matches(client: Any, session_id: str, cwd: str | None) -> bool:
    """True when the existing session's working directory is ``cwd`` (the
    session-scoped shell route runs the command there — a resumed session
    pointing elsewhere would silently run in the wrong directory).

    Unset ``cwd`` always matches. Transient API errors count as a match
    (never churn on a flaky server); a 404 means the session is gone, so
    recreate it; a session whose location the server doesn't report also
    matches (older servers)."""
    if not cwd:
        return True
    try:
        sess = client.get_session(session_id)
    except OpenCodeError as exc:
        return exc.status != 404
    except Exception:  # noqa: BLE001 — be conservative on unknown failures
        return True
    directory = str((sess.get("location") or {}).get("directory") or "")
    if not directory:
        return True

    def _norm(path: str) -> str:
        return path.replace("\\", "/").rstrip("/").lower()

    return _norm(directory) == _norm(cwd)


def _session_model_matches(client: Any, session_id: str, model: Any) -> bool:
    """True when the existing session's pinned model equals the resolved model.

    ``model`` unset (server default) always matches — there is nothing to
    reconcile. Transient API errors count as a match (never churn on a flaky
    server); a 404 means the session is gone, so recreate it.
    """
    want = parse_model_ref(model) if model else None
    if want is None:
        return True
    try:
        sess = client.get_session(session_id)
    except OpenCodeError as exc:
        return exc.status != 404
    except Exception:  # noqa: BLE001 — be conservative on unknown failures
        return True
    cur = sess.get("model") or {}
    return (
        str(cur.get("providerID") or "") == str(want.get("providerID") or "")
        and str(cur.get("id") or "") == str(want.get("id") or "")
    )


def run_parallel(
    prompts: list[tuple[str, Callable[[], tuple[str, str | None, dict]]]],
) -> list[tuple[str, str | None, dict]]:
    """Run ``(session_key, fn)`` pairs concurrently (parallel reviewers)."""
    if len(prompts) == 1:
        return [prompts[0][1]()]
    with ThreadPoolExecutor(max_workers=len(prompts)) as executor:
        futures = [executor.submit(fn) for _, fn in prompts]
        return [future.result() for future in futures]


# -- error wrapping -------------------------------------------------------------------


def _interrupt_stage_sessions(
    services: Any,
    state: PipelineState,
    stage_id: str,
    thread_id: str | None = None,
) -> None:
    """Best-effort interrupt of a stopped stage's OpenCode session(s).

    Cancelling the Aegra run kills the waiting coroutine, not the agent: the
    session keeps generating (and may keep editing files). Stopping should
    stop the work, so the stage's sessions — ``stage_id`` itself plus any
    ``stage_id:<reviewer>`` parallel keys — get an interrupt. Shell stages
    (verify/deploy) run their command in a session too: the interrupt pass
    also KILLS the session's running shell commands (``kill_running_session_
    shells``) — OpenCode's interrupt stops agent runs but not a session
    shell's process (verified against v2.5.0), so without the kill a stopped
    deploy's command would run to completion.

    Candidates come from BOTH ``state.sessions`` and the store-side tracking
    (``pipeline/sessions/<thread_id>``): a run cancelled mid-stage never
    committed its session id to state, so the store copy is what makes that
    orphan interruptible (the orphan-stop bug).
    """
    if services is None:
        return
    registry = getattr(services, "registry", None)
    roles = list(getattr(registry, "keys", lambda: [])() or ["dev"])

    def _belongs(key: str) -> bool:
        return key == stage_id or str(key).startswith(f"{stage_id}:")

    candidates: list[str] = []
    for key, session_id in (state.get("sessions") or {}).items():
        if session_id and _belongs(key) and session_id not in candidates:
            candidates.append(session_id)

    store = getattr(services, "store", None)
    ns = getattr(services, "sessions_ns", None)
    if store is not None and ns is not None and thread_id:
        try:
            for item in store.search(tuple(ns) + (str(thread_id),), limit=50):
                if not _belongs(item.key or ""):
                    continue
                value = item.value or {}
                session_id = value.get("session") if isinstance(value, dict) else None
                if session_id and session_id not in candidates:
                    candidates.append(session_id)
        except Exception:  # noqa: BLE001 — best effort; state copy still applies
            pass

    # A session id lives on exactly one server — try each role until one
    # answers (404 elsewhere, best-effort failures alike).
    for session_id in candidates:
        for role in roles:
            try:
                client = services.client_for(role)
                client.interrupt_session(session_id)
            except Exception:  # noqa: BLE001 — best effort; the stop still escalates
                continue
            # The session lives on THIS server: kill any RUNNING shell command
            # of it too — the interrupt alone cannot stop a session shell
            # (verified against v2.5.0), so a stopped shell stage's CI/deploy
            # command would otherwise run to completion.
            try:
                client.kill_running_session_shells(session_id)
            except Exception:  # noqa: BLE001 — best effort; the interrupt landed
                pass
            break


def work_node(
    stage_id: str,
    fn: Callable[[PipelineState, dict], dict],
    services: Any = None,
    *,
    kind: str | None = None,
) -> RunnableLambda:
    """Wrap a work-node body: hard failures become escalation state.

    A crashed agent (API error, timeout, missing config) must not kill the
    run — it lands at the escalation decision point with the triggering node
    recorded, so "continue" retries exactly that node.

    A RERUN archives the stage's CURRENT output first (``kind`` names its
    output fields): the old output collapses into ``stage_history`` and the
    live field clears, so the node card minimizes it the moment the rerun is
    in flight — not when the new output lands. (A gate reject ALSO archives
    the target up front, so the collapse is committed before the target even
    starts; this is the catch-all for the other rerun paths.)

    On SUCCESS an agent stage's full output also lands in the store as a
    per-run side item (``<stage_id>#<run>``), so a superseded run stays
    viewable from ``stage_history`` (whose entries carry their ``run``
    number); shell stages write their own raw-output item in the body.

    A STOP request (``state.stop_request == stage_id``, set by the dashboard's
    stop button on the follow-up run it starts after cancelling the running
    one) bails before any work: the stage's sessions are interrupted and the
    node escalates with reason "stopped" — the same decision point, so the
    human gets continue (fresh budget) / restart / cancel as always. A flag
    naming a DIFFERENT stage (a stop that raced past its node) is cleared so
    it can never fire on an unrelated later run.
    """
    archive_fields, clear_fields = stage_output_fields(kind) if kind else ((), ())

    def node(state: PipelineState, config: dict) -> dict:
        if state.get("stop_request") == stage_id:
            thread_id = (config or {}).get("configurable", {}).get("thread_id")
            _interrupt_stage_sessions(services, state, stage_id, thread_id)
            error = "stopped by user"
            return {
                "stage_error": {"node": stage_id, "error": error},
                "escalation": {"node": stage_id, "reason": "stopped", "error": error},
                "status": "escalated",
                "stop_request": None,
                "timeline": [
                    timeline_event(stage_id, {"status": "escalated", "error": error})
                ],
            }
        # A rerun supersedes the current output: archive it NOW (the node card
        # minimizes it while the new run is in flight). The body still runs on
        # the full original state; the fresh result overwrites the cleared
        # fields when it returns.
        archived = _archive_stage_output(state, stage_id, archive_fields, clear_fields)
        try:
            result = fn(state, config) or {}
        except Exception as exc:  # noqa: BLE001 - any failure escalates, not crashes
            error = f"{type(exc).__name__}: {exc}"
            escalation: dict = {"node": stage_id, "reason": "stage_error", "error": error}
            resume = getattr(exc, "resume", None)
            if resume:
                # PipelineGitError: a pipeline-owned git op failed AFTER the
                # agent's work was done — carry the resume point into the
                # escalation so "continue" retries ONLY the git step (the
                # agent's completed work is kept).
                escalation["resume"] = resume
            return {
                "stage_error": {"node": stage_id, "error": error},
                "escalation": escalation,
                "status": "escalated",
                "stop_request": None,
                "timeline": [
                    timeline_event(stage_id, {"status": "escalated", "error": tail(error, 300)})
                ],
                # The rerun failed: keep the superseded output archived rather
                # than resurrecting it as the live output.
                **archived,
            }
        # Clear any stale error from a previous failed attempt of this node,
        # and any stop flag that raced past its target stage.
        result.setdefault("stage_error", None)
        result.setdefault("stop_request", None)
        # Agent stages: persist THIS run's full output as a per-run store side
        # item (``<stage_id>#<run>``) — the choke point for every non-shell
        # work kind; shell bodies write their own raw-output item instead.
        # Best-effort by contract.
        if archive_fields and kind not in _SHELL_OUTPUT_KINDS:
            _store_run_output(services, config, stage_id, archive_fields, state, result)
        # The archived (superseded) output stays archived; this run's fresh
        # output wins on the fields it produced.
        return {**archived, **result}

    return RunnableLambda(node)