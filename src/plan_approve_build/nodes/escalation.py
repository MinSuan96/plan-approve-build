"""ESCALATION decision point — how the issue proceeds after an escalation.

Instead of dead-ending, the pipeline pauses here and asks how to proceed.
The decision arrives as ``Command(resume=...)``:

- ``continue`` — retry the TRIGGERING node: automatic escalations carry
  ``escalation.node`` (the stage to retry — implement for CI/findings caps,
  pr for merge conflicts, merge for a failed merge op, the failed stage for
  hard errors); manual gate escalations carry ``gate`` and go back to the
  gate itself. The retry gets a FRESH bounce budget (attempts reset — the cap
  that triggered this escalation must not re-fire immediately), and the
  escalation's ``error`` (when it carries one — a hard failure) is injected
  into ``state.feedback`` FIRST, then any user ``feedback`` (like a gate-
  reject note), so the retried node sees why it is retried. The session the
  retry runs in follows the failure's ``error_class``:

  - a ``resume`` marker (a pipeline git/GitHub op failed AFTER the node's
    agent work was done) rides as ``state.git_resume`` — the named stage
    retries ONLY that op, the agent is never re-prompted;
  - ``"opencode"`` (the OpenCode server/session/agent runtime is the broken
    component) and the target is an AGENT stage: the stage's session key(s)
    are dropped from ``state.sessions`` and their store tracking tombstoned —
    the retried node creates a NEW session with the full template;
  - everything else (including shell stages, whose session is a command host,
    not an agent): the retried node RESUMES the triggering node's OLD session
    — including after a hard failure or a stop, whose session id never
    reached ``state.sessions`` (the failed node never returned): the store-
    side tracking is the recovery source — and it gets the feedback-only
    CONTINUE continuation, never the full template.

  A shell-stage escalation (verify/deploy) may also carry a ``command``: it
  rides as ``state.retry_command`` and the retried shell stage runs it (the
  card's "command for the retry").
- ``restart`` — full pipeline restart from the first stage: rounds, plan,
  gate, feedback, attempts, **sessions** reset (the store-side session
  tracking is wiped too — ``clear_tracked_sessions``: a retry adopts the old
  session from it, so the trail must go for a genuinely fresh start;
  ``git_resume`` clears too — a stale op marker must not fire in the fresh
  start). The workspace resets IN PLACE (``reset_issue_workspace``): every
  OpenCode session is force-stopped first, then origin is fetched and the
  CURRENT branch + worktree are hard-reset to the start ref (base → target →
  auto main/master — discarding every change: uncommitted edits AND the old
  run's commits) and the reset branch is force-pushed; the stale test
  checkout is removed. The branch and dev worktree SURVIVE (renaming is out
  of scope — a rewritten title keeps the old branch name): the restarted
  pipeline re-runs from the first stage with fresh sessions on a clean,
  not-behind checkout. Optionally carries a rewritten ``issue`` and/or
  ``title``, the ``repo``, and the base/target branch selections (the
  dashboard's edit-issue page collects them — the reset uses the NEW
  selections when carried);
- ``cancel`` — soft-close the issue (terminal ``cancelled`` status; history
  kept, excluded from needs-attention). EVERY OpenCode session the issue
  owns is force-stopped FIRST (the agents must stop editing before the
  checkout goes), then the terminal cancel branch deletes the worktrees AND
  the branch family (disposable — the merged PR is the record) and CLOSES
  the issue's PR when one is open (cancel is the only path that disposes of
  it; a round-cap escalation leaves the PR open);
- ``done`` — mark the issue done from the escalation (terminal ``done``
  status — the pipeline counts it COMPLETE). Like cancel it deletes the
  issue's worktrees, but RETAINS the branch (the work may be wanted).

The compiler's post-escalation router reads ``state["escalation_choice"]``
(+ ``escalation.node`` / ``gate`` / ``previous``) to pick the target.

Side-effect free before the interrupt: resume replays the node from the top.
"""

from __future__ import annotations

from langchain_core.runnables import RunnableConfig
from langgraph.types import interrupt

from plan_approve_build.nodes.agents import (
    SHELL_STAGE_KINDS,
    cleanup_branches,
    cleanup_worktrees,
    clear_tracked_sessions,
    family_branches,
    interrupt_all_sessions,
    repo_name,
    reset_issue_workspace,
    tracked_stage_keys,
)
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState

VALID_ACTIONS = ("continue", "restart", "cancel", "done")


def _close_open_pr(services, state: PipelineState) -> str:
    """Best-effort: close the issue's PR when one exists — CANCEL is the ONE
    path that disposes of the PR (GitHub has no PR delete: closing is the
    terminal state; the branch cleanup deletes the head). Never raises: a
    failure rides the timeline, never blocks the cancellation. Returns a
    short outcome for the timeline ("none" / "closed" / "failed")."""
    number = state.get("pr_number")
    if services is None or not number:
        return "none"
    try:
        services.github_client().close_pull(repo_name(state), number)
        return "closed"
    except Exception:  # noqa: BLE001 - best-effort by contract
        return "failed"


def make_escalation_node(first_stage: str, services=None, stage_kinds: dict | None = None):
    """Build the escalation decision executor. ``first_stage`` is the restart
    target (the pipeline's first stage); ``services`` lets the terminal
    branches clean up (cancel: worktrees AND branch, after force-stopping
    every session; done: worktrees only — the branch is retained; restart:
    the in-place workspace reset) and the ``continue`` policy read; ``stage_kinds``
    maps stage id -> kind (the new-session policy keeps SHELL stages on
    session reuse). ``continue`` keeps the worktrees and branch (the retry
    needs the checkout)."""
    kinds = stage_kinds or {}

    def escalation(state: PipelineState, config: RunnableConfig) -> dict:
        context = state.get("escalation") or {}
        thread_id = ((config or {}).get("configurable") or {}).get(
            "thread_id", "local"
        )
        decision = interrupt(
            {
                "kind": "escalation",
                "gate": context.get("gate"),
                "previous": context.get("previous"),
                "node": context.get("node"),
                "reason": context.get("reason"),
                "error": context.get("error"),
                # Pipeline-only op retry: set when the escalated failure was
                # a pipeline git/GitHub op after the node's agent work was
                # done — the dashboard hints that "continue" retries only
                # that op (the card renders it; the decision needs no new
                # action).
                "resume": context.get("resume"),
                "issue": state.get("issue", ""),
                "round": state.get("round", 0),
            }
        )

        if not isinstance(decision, dict):
            raise ValueError(
                f"Invalid escalation decision (expected an object): {decision!r}"
            )
        action = decision.get("action")
        if action not in VALID_ACTIONS:
            raise ValueError(
                f"Invalid escalation action: {action!r} "
                f"(expected one of {', '.join(VALID_ACTIONS)})"
            )

        if action == "cancel":
            # Force-stop every session the issue owns FIRST (the agents must
            # stop editing before the worktrees go), then the terminal
            # cleanup: the worktrees AND branch family are disposable (the
            # merged PR is the record) — delete them so the VMs don't keep
            # the checkout / the branches don't linger. The issue's PR is
            # CLOSED here — cancel is the one path that disposes of it (a
            # round-cap escalation leaves the PR open). Best-effort: a
            # cleanup failure rides the timeline, never blocks the
            # cancellation.
            interrupt_all_sessions(services, state, thread_id)
            updates, outcome = cleanup_worktrees(services, state)
            branch_updates, branch_outcome = cleanup_branches(
                services, state, extra_branches=family_branches(state, thread_id)
            )
            pr_outcome = _close_open_pr(services, state)
            return {
                "status": "cancelled",
                "escalation_choice": action,
                **updates,
                **branch_updates,
                "timeline": [
                    timeline_event(
                        "escalated",
                        {
                            "status": "cancelled",
                            "worktrees": outcome,
                            "branches": branch_outcome,
                            "pr": pr_outcome,
                        },
                    )
                ],
            }

        if action == "done":
            # Terminal as COMPLETE: the worktree is disposable, the BRANCH is
            # retained (unlike cancel — the work may be wanted). Best-effort
            # cleanup, never blocks the completion.
            updates, outcome = cleanup_worktrees(services, state)
            return {
                "status": "done",
                "escalation_choice": action,
                **updates,
                "timeline": [
                    timeline_event(
                        "done", {"status": "done", "worktrees": outcome}
                    )
                ],
            }

        # Continue retries the triggering target with a FRESH bounce budget
        # (the cap that triggered this escalation must not re-fire on the
        # retry's first bounce). WHERE it lands decides the status:
        # - a work-node escalation (context carries "node" — stop /
        #   stage_error / verify / review / merge-conflict cap): continue runs
        #   that node NOW, so mark it "running" — the gate's own pattern — or
        #   the dashboard shows a stale "waiting" while the agent works (the
        #   node overwrites the status when it completes);
        # - a manual gate escalation (context carries "gate", no "node"):
        #   continue returns to the gate, which pauses again — "awaiting_gate".
        # Restart hands off to the first stage, which sets its own status.
        if action == "continue":
            status = "awaiting_gate" if not context.get("node") else "running"
        else:
            status = "running"
        updates: dict = {
            "status": status,
            "escalation_choice": action,
            "attempts": {},
            # A platform-kill marker is consumed by the decision: continue
            # re-runs the killed node FOR REAL (a stale marker would
            # short-circuit it back here — an endless decision loop), and
            # restart is a fresh start (the marker names a run that no longer
            # exists). Both branches flow through this dict; cancel/done are
            # terminal above and never see it.
            "platform_kill": None,
            "timeline": [timeline_event("escalated", {"status": status})],
        }
        if action == "continue":
            # The retried node must see WHY it is retried: a stage-error (or
            # stopped) escalation carries the failure's error text — it joins
            # the feedback channel FIRST, then the user's own guidance. Both
            # channels ride as today: ``feedback`` is what the retried agent
            # stages render (the CONTINUE retry prompt), ``gate_note`` is what
            # the review stage consumes. Gate escalations carry no ``error``
            # (their continue path is unchanged); an escalation with neither
            # error nor feedback writes nothing.
            parts: list[str] = []
            error = context.get("error")
            if isinstance(error, str) and error.strip():
                parts.append(error.strip())
            new_feedback = decision.get("feedback")
            if isinstance(new_feedback, str) and new_feedback.strip():
                parts.append(new_feedback.strip())
            if parts:
                combined = "\n\n".join(parts)
                updates["feedback"] = combined
                updates["gate_note"] = combined
            # Pipeline-only op retry: when the escalation carried a resume
            # point (a pipeline git/GitHub op failed after the agent's work
            # was done), it rides into ``git_resume`` — the named stage retries
            # ONLY that op (the agent is never re-prompted). Set
            # unconditionally: an unrelated continue clears any stale marker.
            updates["git_resume"] = context.get("resume")
            # A shell-stage escalation may carry a command override (the card's
            # "command for the retry"): it rides into ``retry_command`` for the
            # verify/deploy stage that runs next (consumed on its success).
            new_command = decision.get("command")
            if isinstance(new_command, str) and new_command.strip():
                updates["retry_command"] = new_command.strip()
            # The new-session policy: an OPENCODE-class failure (the OpenCode
            # server/session/agent runtime is the broken component) retries an
            # AGENT stage in a NEW session — the old one may be wedged. The
            # stage's session key(s) go from the state map and their store
            # tracking is tombstoned (the retry's adoption source), so the
            # node creates a fresh session with the full template. Everything
            # else (a resume marker, a github/git/other failure, a stop, a
            # loop cap, a SHELL stage) keeps the old session.
            target = context.get("node")
            if (
                target
                and not updates.get("git_resume")
                and context.get("error_class") == "opencode"
                and kinds.get(target) not in SHELL_STAGE_KINDS
            ):
                sessions = dict(state.get("sessions") or {})
                dropped = [
                    key
                    for key in sessions
                    if key == target or str(key).startswith(f"{target}:")
                ]
                for key in dropped:
                    del sessions[key]
                updates["sessions"] = sessions
                # The tracking tombstone covers the state keys AND every
                # tracked <stage>:<reviewer> key (a cancelled run's parallel
                # reviewers never reached state.sessions). Best-effort — a
                # tracking failure degrades to resuming the old session.
                clear_tracked_sessions(
                    services, thread_id, keys=tracked_stage_keys(services, thread_id, target)
                )
        if action == "restart":
            updates.update(
                {
                    "round": 0,
                    "plan": "",
                    "gate": None,
                    "feedback": None,
                    "gate_note": None,
                    # Full reset: a shell retry's command override must not
                    # leak into the restarted pipeline's verify/deploy.
                    "retry_command": None,
                    # Full reset: a stale op resume marker must not fire in
                    # the restarted pipeline (a restart is a fresh start).
                    "git_resume": None,
                    "gate_attempts": {},
                    # Fresh sessions: with no session ids the restarted
                    # pipeline's stages CREATE new sessions and get the FULL
                    # template — never a CONTINUE continuation of the old
                    # run's sessions (a restart is a fresh start, not a
                    # retry). The store-side tracking is wiped alongside
                    # (clear_tracked_sessions below) — it is the retry's
                    # adoption source, so the trail must go too.
                    "sessions": {},
                }
            )
            # The workspace resets IN PLACE (the branch + dev worktree
            # SURVIVE — a restart is a reset, not a re-cut): force-stop every
            # session first (the old agents are about to be orphaned), then
            # fetch origin and hard-reset the current branch/worktree to the
            # start ref — discarding every change — and force-push the reset
            # branch. The NEW base/target selections (when the decision
            # carries them) drive the reset's ref resolution; a missing repo
            # / unreachable server / missing ref degrades with a timeline
            # note, never blocks the restart. Runs after the interrupt, so a
            # resume replay stops at the checkpointed interrupt and the side
            # effect executes exactly once (the cancel branch's shape).
            interrupt_all_sessions(services, state, thread_id)
            reset_state = dict(state)
            for field in ("base_branch", "target_branch"):
                value = decision.get(field)
                if isinstance(value, str):
                    reset_state[field] = value.strip() or None
            ws_updates, ws_outcome = reset_issue_workspace(services, reset_state, thread_id)
            updates.update(ws_updates)
            # Fresh session TRAIL too: the store-side tracking is what a
            # retry ADOPTS the old session from (retries use the old
            # session), so the cleared ``sessions`` above alone would still
            # resurrect the previous run's sessions — the tracking goes with
            # them (best-effort; never raises).
            clear_tracked_sessions(services, thread_id)
            updates["timeline"] = [
                timeline_event(
                    "escalated",
                    {
                        "status": status,
                        "workspace": ws_outcome,
                        "sessions": "cleared",
                    },
                )
            ]
            new_issue = decision.get("issue")
            if isinstance(new_issue, str) and new_issue.strip():
                updates["issue"] = new_issue.strip()
            new_title = decision.get("title")
            if isinstance(new_title, str) and new_title.strip():
                updates["title"] = new_title.strip()
            new_repo = decision.get("repo")
            if isinstance(new_repo, str) and new_repo.strip():
                updates["repo"] = new_repo.strip()
            # Branch selections ride the restart too; an empty value clears
            # back to auto-detect (main/master).
            for field in ("base_branch", "target_branch"):
                value = decision.get(field)
                if isinstance(value, str):
                    updates[field] = value.strip() or None
        return updates

    return escalation