"""ESCALATION decision point — how the issue proceeds after an escalation.

Instead of dead-ending, the pipeline pauses here and asks how to proceed.
The decision arrives as ``Command(resume=...)``:

- ``retry`` — retry the TRIGGERING node: automatic escalations carry
  ``escalation.node`` (the stage to retry — implement for CI/findings caps,
  pr for merge conflicts, the failed stage for hard errors); manual gate
  escalations carry ``gate`` and go back to the gate itself. The retry does
  NOT consume a round: the attempt counters are NOT reset, so the retried
  node runs as the NEXT round (3 -> 4 -> 5…) — if it fails again the
  already-exhausted cap re-fires and the human is asked again (each retry
  buys exactly one more round/cycle). The escalation's ``error`` (when it
  carries one — a hard failure) is injected into ``state.feedback`` FIRST,
  then any user ``feedback`` (like a gate-reject note), so the retried node
  sees why it is retried. A shell-stage escalation (verify/deploy) may also
  carry a ``command``: it rides as ``state.retry_command`` and the retried
  shell stage runs it (the card's "command for the retry");
- ``restart`` — full pipeline restart from the first stage: rounds, plan,
  gate, feedback, attempts, **sessions, worktrees, and the issue branch**
  reset — the restarted pipeline cuts a fresh branch from the base and every
  stage starts a fresh session; optionally carries a rewritten ``issue``
  and/or ``title``, the ``repo``, and the base/target branch selections (the
  dashboard's edit-issue page collects them);
- ``cancel`` — soft-close the issue (terminal ``cancelled`` status; history
  kept, excluded from needs-attention). The terminal cancel branch also
  deletes the issue's worktrees AND branch (disposable — the merged PR is
  the record);
- ``done`` — mark the issue done from the escalation (terminal ``done``
  status — the pipeline counts it COMPLETE). Like cancel it deletes the
  issue's worktrees, but RETAINS the branch (the work may be wanted).

The compiler's post-escalation router reads ``state["escalation_choice"]``
(+ ``escalation.node`` / ``gate`` / ``previous``) to pick the target.

Side-effect free before the interrupt: resume replays the node from the top.
"""

from __future__ import annotations

from langgraph.types import interrupt

from plan_approve_build.nodes.agents import cleanup_branches, cleanup_worktrees
from plan_approve_build.nodes.events import timeline_event
from plan_approve_build.state import PipelineState

VALID_ACTIONS = ("retry", "restart", "cancel", "done")
# ``continue`` was renamed to ``retry`` (the action retries the triggering
# node). Threads checkpointed at an escalation BEFORE the rename resume with
# the old name — accept it as a deprecated alias, normalized to "retry" so
# ``escalation_choice`` and the router only ever see the new one.
_DEPRECATED_ALIASES = {"continue": "retry"}


def make_escalation_node(first_stage: str, services=None):
    """Build the escalation decision executor. ``first_stage`` is the restart
    target (the pipeline's first stage); ``services`` lets the terminal
    ``cancel`` branch delete the issue's worktrees AND branch (disposable —
    the merged PR is the record) and the terminal ``done`` branch delete the
    worktrees while RETAINING the branch. ``retry`` keeps the worktrees and
    branch (the retry needs the checkout); ``restart`` deletes them —
    the restarted pipeline starts fresh."""

    def escalation(state: PipelineState) -> dict:
        context = state.get("escalation") or {}
        decision = interrupt(
            {
                "kind": "escalation",
                "gate": context.get("gate"),
                "previous": context.get("previous"),
                "node": context.get("node"),
                "reason": context.get("reason"),
                "error": context.get("error"),
                "issue": state.get("issue", ""),
                # The SOURCE round: the round the escalation came from,
                # recorded at the escalation site (the cap sites / work_node /
                # gate). The plan pass counter (state.round) is only the
                # legacy fallback — it sits at 1 through non-plan loops.
                "round": context.get("round", state.get("round", 0)),
            }
        )

        if not isinstance(decision, dict):
            raise ValueError(
                f"Invalid escalation decision (expected an object): {decision!r}"
            )
        action = decision.get("action")
        # Deprecated alias (pre-rename checkpoints resumed by old clients).
        if isinstance(action, str):
            action = _DEPRECATED_ALIASES.get(action, action)
        if action not in VALID_ACTIONS:
            raise ValueError(
                f"Invalid escalation action: {action!r} "
                f"(expected one of {', '.join(VALID_ACTIONS)})"
            )

        if action == "cancel":
            # Terminal: the issue's worktrees and branch are disposable (the
            # merged PR is the record) — delete them so the VMs don't keep the
            # checkout / the branch doesn't linger. Best-effort: a cleanup
            # failure rides the timeline, never blocks the cancellation.
            updates, outcome = cleanup_worktrees(services, state)
            branch_updates, branch_outcome = cleanup_branches(services, state)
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

        # Retry retries the triggering target — WITHOUT resetting the attempt
        # counters: the retry does not consume a round, it RUNS as the next
        # round (the count keeps climbing: 3 -> 4 -> 5…). If the retry fails,
        # the already-exhausted cap re-fires and the human is asked again —
        # each retry click buys exactly one more round/cycle. WHERE it lands
        # decides the status:
        # - a work-node escalation (context carries "node" — stop /
        #   stage_error / verify / review / merge-conflict cap): retry runs
        #   that node NOW, so mark it "running" — the gate's own pattern — or
        #   the dashboard shows a stale "waiting" while the agent works (the
        #   node overwrites the status when it completes);
        # - a manual gate escalation (context carries "gate", no "node"):
        #   retry returns to the gate, which pauses again — "awaiting_gate".
        # Restart hands off to the first stage, which sets its own status.
        if action == "retry":
            status = "awaiting_gate" if not context.get("node") else "running"
        else:
            status = "running"
        updates: dict = {
            "status": status,
            "escalation_choice": action,
            "timeline": [timeline_event("escalated", {"status": status})],
        }
        if action == "retry":
            # The retried node must see WHY it is retried: a stage-error (or
            # stopped) escalation carries the failure's error text — it joins
            # the feedback channel FIRST, then the user's own guidance. Both
            # channels ride as today: ``feedback`` is what the retried agent
            # stages render (the retry prompt), ``gate_note`` is what
            # the review stage consumes. Gate escalations carry no ``error``
            # (their retry path is unchanged); an escalation with neither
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
            # A shell-stage escalation may carry a command override (the card's
            # "command for the retry"): it rides into ``retry_command`` for the
            # verify/deploy stage that runs next (consumed on its success).
            new_command = decision.get("command")
            if isinstance(new_command, str) and new_command.strip():
                updates["retry_command"] = new_command.strip()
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
                    "gate_attempts": {},
                    # Full reset (unlike retry): the round budget starts over
                    # with the fresh pipeline.
                    "attempts": {},
                    # Fresh sessions: with no session ids the restarted
                    # pipeline's stages CREATE new sessions and get the FULL
                    # template — never a CONTINUE continuation of the old
                    # run's sessions (a restart is a fresh start, not a retry).
                    "sessions": {},
                }
            )
            # Fresh checkout too: the worktrees and the issue branch go (the
            # same best-effort helpers the terminals use — worktrees FIRST,
            # then the branch, which is then not checked out anywhere), and
            # ``branch`` clears as well (cleanup_branches never clears it —
            # the terminals keep it for the PR panel — but a restart must:
            # ``ensure_worktree`` keys its idempotency off branch+worktree,
            # and with all three cleared the restarted plan stage cuts a
            # fresh branch from the freshly fetched origin/<base>). Removal
            # failures ride the timeline and never block the restart; a
            # lingering worktree/branch degrades to ensure_worktree's
            # existing collision/reuse logic. Runs after the interrupt, so a
            # resume replay stops at the checkpointed interrupt and the
            # side effect executes exactly once (the cancel branch's shape).
            wt_updates, wt_outcome = cleanup_worktrees(services, state)
            br_updates, br_outcome = cleanup_branches(services, state)
            updates.update(wt_updates)
            updates.update(br_updates)
            updates["branch"] = None
            updates["timeline"] = [
                timeline_event(
                    "escalated",
                    {
                        "status": status,
                        "worktrees": wt_outcome,
                        "branches": br_outcome,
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