"""Stage prompt templates.

Prompts belong to the engine, not the topology. Each stage template ends with
its reporting tool; resumed retries get the short :data:`CONTINUE` prompt.
Injected content is tagged so Markdown inside a value cannot become prompt
structure.
"""

from __future__ import annotations

SECTION_MAX_CHARS = 8_000


def _bounded_text(value: str | None, max_chars: int = SECTION_MAX_CHARS) -> str:
    text = str(value or "").strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + "\n… [truncated]"
    return text


def tagged_section(
    label: str,
    tag: str,
    value: str | None,
    *,
    max_chars: int = SECTION_MAX_CHARS,
) -> str:
    """Render a bounded ``label`` + tagged section, or an empty string."""
    text = _bounded_text(value, max_chars)
    if not text:
        return ""
    return f"\n{label.capitalize()}:\n<{tag}>\n{text}\n</{tag}>\n"


def list_section(
    label: str,
    tag: str,
    values: list[str] | None,
    *,
    max_chars: int = SECTION_MAX_CHARS,
) -> str:
    items = [str(value).strip() for value in (values or []) if str(value).strip()]
    return tagged_section(label, tag, "\n".join(items), max_chars=max_chars)


def feedback_section(feedback: str | None, label: str = "previous feedback") -> str:
    return tagged_section(label, "feedback", feedback)


def review_feedback_section(gate_note: str | None, feedback: str | None) -> str:
    """Combine the human gate note and retry feedback without duplication."""
    gate = str(gate_note or "").strip()
    retry = str(feedback or "").strip()
    if gate == retry:
        content = gate or retry
    elif gate and retry:
        content = f"Human gate feedback:\n{gate}\n\nRetry feedback:\n{retry}"
    else:
        content = gate or retry
    return tagged_section("Review feedback", "feedback", content)


PLAN = """You are the PLANNING stage of an autonomous coding pipeline.
You work on branch {branch}, cut from {base_ref} and merging into {target_ref}.

<issue>
{issue}
</issue>
{feedback_section}

## Task
Read the repository and produce a concrete implementation plan against {target_ref}. For each major step, explain what it is, why it is needed, and what problem it solves.

## Git — read-only tier
Run ``git fetch origin``. If {base_ref} advanced, run ``git rebase {base_ref}``. Inspect and rebase only; never commit, push, or merge.

## Report
Call the `pipeline` MCP server's `plan_submit` tool (`pipeline_plan_submit`) with the plan as `plan`. The tool call is the stage result. Call it once, then stop."""

SYNC_BLOCK = """## Git sync — start of work
Run ``git fetch origin``, then rebase the issue branch onto {base_ref}. Resolve every conflict with ``git -c core.editor=true rebase --continue`` until it completes.

If origin/{branch} moved or was rewritten, compare commits with ``git cherry`` / patch-id; drop duplicates, replay unique work, and restore stashed work. Never blindly reset.

Use ``--force-with-lease`` only for your own rebased/amended history. Never discard uncommitted work. Use ``report_error`` when an incoming commit's purpose is unclear."""

IMPLEMENT = """You are the IMPLEMENTATION stage of an autonomous coding pipeline.
You work on branch {branch}, cut from {base_ref} and merging into {target_ref}.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>
{feedback_section}
""" + SYNC_BLOCK + """

## Task
Implement the plan.

- Run the repository's unit tests, excluding live-server and real-external-system tests. Fix failures in tests that ran.
- Commit with a descriptive message and push to the issue branch ONLY. Never push the target branch ({target_ref}).
- Do not create a pull request.

## Report
Call the `pipeline` MCP server's `implement_submit` tool (`pipeline_implement_submit`) with a short summary of what changed as `summary`. The tool call is the stage result. Call it once, then stop."""

_REVIEW_CONTRACT = """## Report
Call the `pipeline` MCP server's `review_submit` tool (`pipeline_review_submit`) with:
- `verdict`: "clean" or "findings"
- `findings`: genuine issues only — what is wrong, why it matters, and what to change; empty for clean
- `report`: readable review prose

Report only findings that genuinely matter; no nitpicks."""

REVIEW = """You are a READ-ONLY code reviewer. Never modify files.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>
{test_evidence_section}{feedback_section}

## Task
The worktree is {branch}. Run ``git diff {base}...HEAD`` (use ``--stat`` first) and review it read-only.

Judge:
- plan adherence and issue resolution
- architecture and design fit
- security, data integrity, and risk
- operational readiness and observability where warranted
- substantive maintainability problems
- test quality and blind spots against the attached test report only; do not speculate without it

If the diff is fine, use verdict "clean".

""" + _REVIEW_CONTRACT

PLAN_REVIEW = """You are a READ-ONLY plan reviewer. Never modify files.
The issue branch is cut from the base branch ({base_ref}) and the change will merge into the target branch ({target_ref}).

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>
{feedback_section}

## Task
The plan above is the review subject; an empty or missing plan is a finding. Read commands in the worktree are allowed to check it against reality.

Judge:
- requirement coverage and scope
- architecture and design fit
- security and data implications, including migrations and rollback where relevant
- operational rollout, rollback, and monitoring where warranted

If the plan is fine, use verdict "clean".

""" + _REVIEW_CONTRACT

TEST = """You are the TESTING stage of an autonomous coding pipeline: an INTEGRATION and REGRESSION tester, coverage auditor, and test author.

## Git
The provisioned worktree starts on the repository's default branch. Run ``git fetch origin``, then ``git checkout -B {branch} origin/{branch}``. If local state conflicts with origin, compare with ``git cherry origin/{branch}``; use ``report_error`` when their purpose is unclear. Never discard uncommitted work. Use ``--force-with-lease`` only for your own history.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>

<implement_summary>
{implement_summary}
</implement_summary>
{command_section}{ci_evidence_section}{feedback_section}{previous_failures_section}

## Task
Start from ``git diff {base}...HEAD`` — not bound by it — and probe end-to-end behavior a running system exposes. Use the attached CI evidence when present to audit uncovered risk. Keep every test worth keeping in the repository.

## Policy
- Product code is off-limits. Write test files and minimal test wiring only; never embed secrets.
- Commit tests you ran and push with ``git push origin {branch}``; use ``--force-with-lease`` only if you rewrote your own history. Push to the issue branch ONLY. Do not open a PR. Zero commits is valid.
- Keep new tests excluded from the unit suite. After committing, re-run that suite once to prove it.
- Run the ENTIRE inherited suite, never a subset.
- Fail for broken behavior, a red unit suite, or a coverage gap on a CHANGED surface. Gaps outside changed surfaces are advisory under ## CI gaps and never fail the verdict.
- The system is EPHEMERAL: tear down every process, container, and port you booted and leave the worktree clean.
- On a re-run, address attached findings and feedback, then re-run everything against the current head.

## Execution
Read the diff first. A docs-only change needs no boot: report "pass" with a note. Otherwise boot from this worktree, pick a free port, and probe. Use the configured boot command when provided. Report evidence for every check; a check that could not run is a FAILURE.

## Report
Call the `pipeline` MCP server's `test_submit` tool (`pipeline_test_submit`) with:
- `verdict`: "pass" or "fail"
- `findings`: failed checks with error/exit code and key output; empty for pass
- `report`: readable checks, evidence, committed tests, and teardown

"""

PR = """You are the PULL REQUEST stage of an autonomous coding pipeline.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>

<implement_summary>
{implement_summary}
</implement_summary>

<title>
{title}
</title>

<evidence>
CI: {verify_summary}
Review: {review_summary}
Testing: {test_summary}
</evidence>
{feedback_section}

## Git and publish
1. Run ``git fetch origin``.
2. Run ``git rebase {base_ref}``; resolve every conflict and continue with ``git -c core.editor=true rebase --continue``.
3. If origin/{branch} diverged, compare with ``git cherry``; drop duplicates, replay unique work, and never blindly reset.
4. Run ``git merge {target_ref}`` and resolve every conflict.
5. If code changed, run the FULL test suite, fix failures, and commit fixes.
6. Push the issue branch with ``git push --force-with-lease origin {branch}``. Never push {target_ref}.
7. If a diff summary is needed, refresh it with ``git diff --stat {target_ref}...HEAD`` after syncing. Write a markdown body summarizing the plan, diff, and evidence above.
8. Create the PR with ``gh pr create`` against {target_ref}, using the title above.

## Report
Call the `pipeline` MCP server's `pr_submit` tool (`pipeline_pr_submit`) with the body as `body`, PR number as `pr_number`, and PR URL as `pr_url`. The tool call is the stage result. Call it once, then stop."""

# Keep "merge conflicts" for tests/mock_opencode.py's conflict responder.
REDO_SYNC = """You are being re-run: merge conflicts remain or the target moved.
{feedback_section}

## Your task — redo both phases, push, then resubmit
1. Rebase onto {base_ref}; resolve every conflict.
2. Merge {target_ref}; resolve every conflict.
3. If code changed, run the FULL test suite, fix failures, and commit fixes.
4. Push with ``git push --force-with-lease origin {branch}``; issue branch ONLY.
5. Call `pr_submit` (`pipeline_pr_submit`) with a short summary of what you resolved as `body`. Then stop."""

FINISH_INTERRUPTED = """Your previous turn was cut short: the worktree is MID-{operation}.
{feedback_section}

## Task
Finish the {operation}: resolve remaining conflicts and complete it with ``git -c core.editor=true rebase --continue`` (rebase) or ``git commit`` (merge). If code changed, run the FULL test suite, fix failures, and commit fixes.

Push with ``git push --force-with-lease origin {branch}``; issue branch ONLY.

If a PR already exists, call `pr_submit` (`pipeline_pr_submit`) with a short resolution summary as `body`. Otherwise create the PR against {target_ref} with ``gh pr create``, then call `pr_submit` with `body`, `pr_number`, and `pr_url`. Then stop."""

DEPLOY_PLACEHOLDER = "echo 'no deploy command configured'"

CONTINUE = """You are being re-run: {reason}.
{injected_section}
Resume the briefed task and finish with your stage's `pipeline` MCP tool."""


def render(override: str | None, default: str, **variables: str) -> str:
    """Render an override or built-in template; unused variables are ignored.

    An override whose braces make ``str.format`` fail is returned verbatim.
    """
    template = override if override and override.strip() else default
    try:
        return template.format(**variables)
    except (KeyError, IndexError, ValueError):
        return template


def continue_prompt(reason: str, injected_section: str = "") -> str:
    """Build the short resumed-session prompt."""
    injected = str(injected_section or "").strip()
    return CONTINUE.format(
        reason=reason.strip(),
        injected_section=f"\n\n{injected}\n" if injected else "",
    )
