"""Stage prompt templates.

Hardcoded per the pipeline's design (editable here, not in config — prompts
are part of the engine, not the topology). Variables are filled by the node
that runs them; every template states an explicit output contract where the
pipeline parses the result (review verdicts, test verdicts), or is free-form
where a human reads the output (plan). A RETRY of a resumed session gets the
short :data:`CONTINUE` prompt instead — only what is new — not a re-brief.

EVERY agent prompt additionally carries the summary-file contract
(:func:`summary_contract`, appended by ``run_stage_agent`` — an override can't
drop it): the agent's OUTPUT is a markdown file it writes
(``.pab/<thread>/<stage>/output<n>.md``), which the pipeline POLLS for as its
completion signal and reads verbatim — the chat message is not consumed. The
verdict contracts below therefore describe the FILE's content.

Injected content (issue, plan, feedback, evidence, commands) is wrapped in
XML tags (``<issue>``, ``<plan>``, ``<feedback>``, ``<evidence>``, …) so
markdown headings inside the content can't be confused with the prompt's own
structure. The templates' own sections stay plain markdown (``## Your task``).
BOTH verdict contracts share ONE shape (and ONE parser): a verdict line
plus a ``# Feedback`` markdown section (bullets = items — the header gates
the machine-read region, so stray bullets in the report prose are ignored);
the report around them is free-form markdown. Review verdicts:
``clean``/``findings``; test verdicts: ``pass``/``fail``. The review DIFF
is NOT injected — the reviewer runs ``git diff`` in its worktree. The
exceptions: a PLAN review (:data:`PLAN_REVIEW` — the plan IS the subject,
injected tagged) and the test evidence that rides into an implement review
when a test stage precedes it (also injected tagged).
"""

from __future__ import annotations

PLAN = """You are the PLANNING stage of an autonomous coding pipeline.

<issue>
{issue}
</issue>
{feedback_section}

## Your task
Read the repository and produce a concrete implementation plan for this issue.

Rules:
The plan is delivered through the summary file (contract below) — write it
there, self-contained; a human approver reads it verbatim."""

IMPLEMENT = """You are the IMPLEMENTATION stage of an autonomous coding pipeline.
You work in a git worktree on branch {branch}.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>
{feedback_section}

## Your task
Implement the plan in this worktree.

Rules:
- Run the test suite (make test) before finishing; fix failures.
- Commit your work with a descriptive message. Do NOT push — the pipeline
  pushes your commits.
- Do NOT create a pull request.
- Write your summary of what changed into the summary file (contract below)."""

# The review output contract — ONE constant, composed into BOTH review
# templates (:data:`REVIEW` and :data:`PLAN_REVIEW`): the verdict contract
# is identical for both kinds so parse_review is kind-agnostic, and a shared
# constant is what keeps it that way (the two templates used to duplicate it
# and police the duplication with a comment).
_REVIEW_CONTRACT = """## Output contract
Your summary file starts with exactly one verdict line:

VERDICT: clean

or

VERDICT: findings

Then a readable report — the structure is yours (suggested: what you
covered, your conclusion). The only machine-read parts are the verdict
line and a section headed exactly:

# Feedback

placed at the end, one bullet (`- `) per feedback item, each carrying
enough detail to act on — what is wrong, why it matters, and what to
change (the implement stage reads these; the dashboard renders the list).
An item may span lines: a line that does not start a bullet folds into
the item above it. Everything outside the section is the human-facing
report — stray bullets in it are ignored. If the verdict is clean, omit
the section.

# Feedback
- app.py:42 logs the session token in plaintext — redact it before the log sink"""

# Implement review — the common kind (an implement stage precedes the
# review, so the compiler derives this one): the subject is the implement
# diff, which the reviewer fetches itself. ``test_evidence_section`` carries
# the test stage's report when a test stage ALSO precedes the review (the
# base flow: implement -> verify -> test -> review) — evidence about the
# change, not the subject; empty when there is none.
REVIEW = """You are a READ-ONLY code reviewer in an autonomous coding pipeline.
Your session is denied file edits — you review, you never change code (the
summary file in the contract below is the only writable path).

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>
{test_evidence_section}{gate_feedback_section}

## Your task
The diff is NOT in this prompt — this worktree is already checked out to
{branch}, so get the changes against the base branch ({base}) yourself:

    git diff {base}...HEAD

(`--stat` first for an overview of the touched files.) Review the diff —
read commands only, never modify files. Judge it on:

- Plan adherence — does the diff implement the approved plan: no scope
  drift, no skipped steps, no unplanned changes?
- Issue resolution — does the change actually SOLVE the issue, not just
  follow the plan?
- Architecture and design fit — does the code respect the repo's existing
  architecture, layering, and patterns?
- Security, data integrity, and risk — injection, authz gaps, plaintext
  secrets, races, corruption paths, unbounded operations.
- Operational readiness and observability — error handling, logging and
  metrics, resource safety, failure modes — where the change warrants.
- Readability and maintainability — substantive complexity traps, not
  style preferences.
- Test quality and blind spots — ONLY against the test report attached
  above, if one is: are the gaps it reports covered by the diff, and is
  any behavior of the change left unprobed? Never speculate about test
  coverage when no report is attached.

Report only findings that genuinely matter — no nitpicks. If the diff is
fine, output VERDICT: clean.

""" + _REVIEW_CONTRACT

# Plan review — derived when NO implement stage precedes the review (the
# review sits after plan): the plan stage's OUTPUT is the subject, injected
# into the prompt (there is no diff to run). Same output contract as
# REVIEW's (the shared constant above — parse_review is kind-agnostic); an
# empty/missing plan is itself a finding (the node injects a placeholder the
# reviewer must report).
PLAN_REVIEW = """You are a READ-ONLY plan reviewer in an autonomous coding
pipeline. Your session is denied file edits — you review, you never change
code (the summary file in the contract below is the only writable path).

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>
{gate_feedback_section}

## Your task
The plan above IS what is under review — there is no diff here, and an
empty or missing plan is itself a finding. You may run read commands in
the worktree (the repo as it stands) to check the plan against reality —
never modify files. Judge the plan on:

- Requirement coverage — does every requirement of the issue have a
  corresponding plan step? Nothing missed, nothing extra (scope creep).
- Architecture and design fit — is the proposed approach a fit for the
  repo's existing architecture, layering, and patterns?
- Security and data implications — does the plan account for the
  security / data-integrity implications the change carries (auth,
  secrets, migrations and rollback, PII)? A silent omission is a finding.
- Operational thinking — where the change warrants it, does the plan
  address rollout, rollback, and monitoring? Not demanded of trivial
  changes.

Report only findings that genuinely matter — no nitpicks. If the plan is
fine, output VERDICT: clean.

""" + _REVIEW_CONTRACT

TEST = """You are the TESTING stage of an autonomous coding pipeline.
You are on the testing server, in a git worktree already checked out to the
issue branch {branch} — do not switch branches.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>

<implement_summary>
{implement_summary}
</implement_summary>
{command_section}{ci_evidence_section}

## Your task
Test this change as an INTEGRATION and REGRESSION tester, coverage auditor,
and test author. The pipeline's verify stage already ran the repo's unit
suite — your job is what only a RUNNING system proves: the behaviors CI
cannot see. Start from the diff ({base}), not bound by it — probe
end-to-end, around the change, and wherever a running system exposes more
(a browser for UI flows if Playwright is available). Leave every test worth
keeping in the repo, so the next issue's testing stage inherits it.

## Policy
- Product code is off-limits. Test files and the minimal wiring to run them
  (markers, conftest, Makefile targets) are yours to write — never embed
  secrets.
- Commit the tests you ran; the pipeline pushes — you do NOT push and do NOT
  open a PR. Zero commits is a valid outcome. New tests must stay excluded
  from the unit suite (the repo's markers/profiles) — after committing,
  re-run the suite once to prove it.
- The repo may carry live-system tests from earlier testing stages: run the
  ENTIRE inherited suite, never a subset.
- A FAILED check is broken behavior, a red unit suite, or a coverage gap on
  a CHANGED surface (the implement stage adds the missing test — the
  behavior itself may be fine). Gaps found elsewhere are advisory — list
  them under ## CI gaps; they never fail the verdict.
- The system is EPHEMERAL: tear down everything you booted (processes,
  containers, ports) and leave the worktree clean — everything committed.
- On a re-run: previous findings must now be addressed, then re-run
  everything against the new head.

## How to run it
Read the diff first (`git diff {base}...HEAD`) — a docs-only change needs no
boot (report VERDICT: pass with a note). Boot the system from this worktree
(pick a free port; the boot command is above if configured), then probe.
Report every check with its evidence; a check you could not run is a
FAILURE, never a silent pass.

## Output contract
Your summary file starts with exactly one verdict line:

VERDICT: pass

or

VERDICT: fail

Then a readable report — the structure is yours (suggested: what you
checked, CI gaps, conclusion, committed tests, teardown). The only
machine-read parts are the verdict line and a section headed exactly:

# Feedback

placed at the end when the verdict is "fail" — one bullet (`- `) per
failed check, carrying its error/exit code and the key output (the
implement stage debugs from these; the dashboard renders the list). An
item may span lines: a line that does not start a bullet folds into the
item above it. Everything outside the section is the human-facing report —
stray bullets in it are ignored. If the verdict is pass, omit the section.

# Feedback
- POST /api/build returned 500 (exit 1) — expected 200"""

PR = """You are the PULL REQUEST stage of an autonomous coding pipeline.
Draft the pull request body — the pipeline creates the PR itself. You never
call the GitHub API and never push; your only file writes are the summary
file named in the contract below.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>

<implement_summary>
{implement_summary}
</implement_summary>

<diffstat>
{diffstat}
</diffstat>

<evidence>
CI: {verify_summary}
Review: {review_summary}
Testing: {test_summary}
</evidence>

## Your task
Write the pull request body as markdown into the summary file (contract
below) — the pipeline posts it verbatim. It must contain:
1. a summary of the plan,
2. a summary of the diff
3. the evidence above"""

CONFLICT = """The pull request for branch {branch} cannot merge: the base
branch ({base}) has diverged and GitHub reports merge conflicts. The base has
already been fetched into this worktree.

<issue>
{issue}
</issue>

## Your task
1. Merge the base branch into this branch.
2. Resolve EVERY conflict — keep the intent of both sides, then re-run the
   test suite (make test) and fix anything it catches.
3. Commit the merge resolution. Do NOT push — the pipeline pushes.
4. Write a short summary of what you resolved into the summary file
   (contract below)."""

DEPLOY_PLACEHOLDER = "echo 'no deploy command configured'"

# The retry prompt for a RESUMED session: only what is NEW (the reason +
# the injected content) — the full stage brief is already in the session
# history, and re-injecting it would re-brief an agent that never left.
# ``run_stage_agent`` sends this on resume; a (re)created session (a fresh
# run, or a model change that recreated the session) still gets the full
# template.
CONTINUE = """You are being re-run: {reason}.

{injected_section}
Continue the task exactly as briefed in your session history — same rules,
same output contract (your summary FILE is what the pipeline consumes)."""


# -- the summary-file contract ---------------------------------------------------
#
# Every agent stage's OUTPUT is a markdown file the pipeline polls for (the
# completion signal — see nodes/agents.py), not the agent's chat message.
# run_stage_agent APPENDS this contract to every prompt it sends (template,
# work.prompt override, or CONTINUE), so an override can't drop it — and the
# attempt-numbered path is always the CURRENT one (a retry re-sends it with
# the new attempt's path).
#
# The commit instruction varies by stage (Phase 1, pre-proxy ownership):
# agents with shell commit their own file; the shell-less plan stage has the
# pipeline commit for it; the parallel reviewers must NOT commit (they share
# one worktree's git index — the pipeline commits every reviewer's file once
# all reviewers finish).
SUMMARY_COMMIT_OWN = (
    "Commit the file with your work (`git add` + `git commit`; the pipeline "
    "pushes — you do NOT push)."
)
SUMMARY_COMMIT_PIPELINE = (
    "The pipeline commits this file for you — just write it (your session "
    "has no shell)."
)
SUMMARY_COMMIT_REVIEWERS = (
    "Do NOT commit it — parallel reviewers share the worktree's git index; "
    "the pipeline commits every reviewer's file once all reviewers finish."
)


def summary_contract(path: str, commit: str) -> str:
    """The summary-file contract appended to EVERY agent prompt.

    ``path`` is worktree-relative (``.pab/<thread>/<stage>/output<n>.md``);
    ``commit`` is one of the ``SUMMARY_COMMIT_*`` instructions. The mock test
    server extracts the path from the backticks — keep that shape stable."""
    return (
        "\n\n## Summary file — your official output\n"
        "\n"
        "The pipeline consumes a markdown FILE, not your chat message. "
        "When (and only when) your work is complete:\n"
        "\n"
        f"1. Write your summary to `{path}` (relative to this worktree).\n"
        f"2. {commit}\n"
        "3. End your turn. Do NOT delegate writing this file to a "
        "background task — the pipeline polls for the file, and the node "
        "completes when it appears.\n"
        "\n"
        "Everything the approver and the next stages need from you goes in "
        "this file — it is read verbatim as your output. Your final chat "
        "message is NOT consumed."
    )


def render(override: str | None, default: str, **variables: str) -> str:
    """Render a stage prompt: the config override (``work.prompt``) wins over
    the hardcoded template; variables are interpolated when the template
    contains them (unused variables are fine).

    An override with stray braces (e.g. a JSON example) would crash
    ``str.format`` — such an override is then used verbatim instead, so a
    misconfigured prompt degrades (the agent sees the raw text) rather than
    failing the stage. Dropping a CONTRACT variable (e.g. {branch} in review)
    changes what the agent sees — the config schema docs carry the warning.
    """
    template = override if override and override.strip() else default
    try:
        return template.format(**variables)
    except (KeyError, IndexError, ValueError):
        return template


def feedback_section(feedback: str | None, label: str = "previous feedback") -> str:
    if not feedback or not feedback.strip():
        return ""
    return f"\n{label.capitalize()}:\n<feedback>\n{feedback.strip()}\n</feedback>\n"


def continue_prompt(reason: str, injected_section: str = "") -> str:
    """Build a :data:`CONTINUE` retry prompt. ``reason`` is a phrase filling
    "You are being re-run: …"; ``injected_section`` carries what is new this
    round (feedback / the human gate note / the previous failed checks) and
    is empty when there is nothing to inject. Braces inside the VALUES are
    inert — only the template's own placeholders interpolate."""
    return CONTINUE.format(reason=reason, injected_section=injected_section)