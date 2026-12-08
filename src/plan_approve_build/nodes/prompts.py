"""Stage prompt templates.

Hardcoded per the pipeline's design (editable here, not in config — prompts
are part of the engine, not the topology). Variables are filled by the node
that runs them; every template states an explicit output contract where the
pipeline parses the result (review verdicts), or is free-form where a human
reads the output (plan, test report).

Injected content (issue, plan, feedback, evidence, commands) is wrapped in
XML tags (``<issue>``, ``<plan>``, ``<feedback>``, ``<evidence>``, …) so
markdown headings inside the content can't be confused with the prompt's own
structure. The templates' own sections stay plain markdown (``## Your task``)
and so do output contracts (``## Reviewed`` / ``## Conclusion``). The review
diff is NOT injected — the reviewer runs ``git diff`` in its worktree.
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
- Read the actual code first; the plan must reference real files and functions.
- Smallest change that satisfies the issue.
- State how the change will be verified (which tests prove it).
- Output ONLY the plan as markdown — a human approver sees it verbatim."""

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
- Smallest change that satisfies the issue and follows the plan.
- Run the test suite (make test) before finishing; fix failures.
- Commit your work with a descriptive message, then push (git push).
- Do NOT create a pull request.
- End with a short summary of what you changed."""

REVIEW = """You are a READ-ONLY code reviewer in an autonomous coding pipeline.
Your session is denied file edits — you review, you never change code.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>
{gate_feedback_section}

## Your task
The diff is NOT in this prompt — this worktree is already checked out to
{branch}, so get the changes against the base branch ({base}) yourself:

    git diff {base}...HEAD

(`git diff {base}...HEAD --stat` first for an overview of the touched files.)
Review the diff for correctness, safety, and adherence to the plan. Run read
commands only — never modify files.

Output contract — your FINAL message must start with exactly one verdict line:

VERDICT: clean

or

VERDICT: findings

After the verdict line, write a readable review summary in markdown with
these two sections:

## Reviewed
What you covered: the scope, the files/areas you looked at, and the aspects
you checked (correctness, safety, adherence to the plan). 2-4 sentences.

## Conclusion
Your overall assessment, and why it backs the verdict. 1-3 sentences.

When the verdict is "findings", list them AFTER those sections — one per
line, each prefixed with "- " and tagged
[security|correctness|performance|style|plan-drift]. Do NOT add a findings
header or list title; the dashboard renders the findings list itself.

Report only findings that genuinely matter (bugs, security issues, plan
violations) — no nitpicks. If the diff is fine, output VERDICT: clean."""

TEST = """You are the TESTING stage of an autonomous coding pipeline.
You are on the testing server. Your working directory is a git worktree that
is ALREADY checked out to the issue branch {branch} — do not switch branches.

<issue>
{issue}
</issue>
{command_section}

## Your task
Boot the system from this worktree and report how to reach it.

Rules:
- Boot the system in the background so it keeps running after you finish.
- Pick a FREE port (do not assume 8080 — check what is listening, or try
  successive ports until one binds).
- Verify it responds (curl the health endpoint or similar).
- Report: the access URL (including the port), how you booted it, and any
  caveats.
- Do NOT modify the code."""

PR = """You are the PULL REQUEST stage of an autonomous coding pipeline.
You work in a git worktree; branch {branch}, base {base}.

<issue>
{issue}
</issue>

<plan>
{plan}
</plan>

<evidence>
CI: {verify_summary}
Review: {review_summary}
Testing: {test_summary}
</evidence>

## Your task
1. Ensure the branch is pushed to origin (git push).
2. Create a pull request from {branch} to {base} via the GitHub API.
   The token is in the environment variable GITHUB_TOKEN. Example:
   curl -s -X POST "https://api.github.com/repos/{owner}/{repo}/pulls" \\
     -H "Authorization: Bearer $GITHUB_TOKEN" \\
     -H "Accept: application/vnd.github+json" \\
     -d '{{"title": "<issue title>", "head": "{branch}", "base": "{base}", "body": "<markdown body>"}}'
3. The PR body must contain: a summary of the plan, a summary of the diff,
   and the evidence above (CI result, review verdict, testing report).
4. End with a short message containing the PR URL."""

CONFLICT = """The pull request for branch {branch} cannot merge: the base
branch ({base}) has diverged and GitHub reports merge conflicts.

<issue>
{issue}
</issue>

## Your task
1. Fetch the base branch (git fetch origin) and merge it into this branch
   (git merge origin/{base}).
2. Resolve EVERY conflict — keep the intent of both sides, then re-run the
   test suite (make test) and fix anything it catches.
3. Commit the merge resolution and push (git push).
4. End with a short summary of what you resolved."""

DEPLOY_PLACEHOLDER = "echo 'no deploy command configured'"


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