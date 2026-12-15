"""LIVE integration tests — issue: "pr node has a github link to PR, implement
node needs something similar. It needs commit link to github."

What only a RUNNING system proves (CI's unit suite cannot see any of this):

- the REAL OpenCode client's ``run_shell_command`` round-trip (HTTP to the
  mock server) feeds ``git rev-parse HEAD`` into the commit-link helper — the
  URL lands in the thread state (``implement_commit_url``) and rides the
  implement timeline event (``commit`` delta key, the pr node's ``pr``
  analogue);
- the RESUME-push path (the git_resume marker) records the same link over the
  real stack — its resume branch computes the URL through the real dev client,
  and the failed run leaves NO link behind (the link only exists once the push
  landed);
- degradation over the real stack: GitHub unconfigured → the stage still
  completes (the push falls back to plain ``origin``) and the URL is None —
  never a failure;
- ``git rev-parse HEAD`` failing over the wire → the URL is None and the stage
  is unaffected (a branch the unit mock never reaches — it always answers
  HEAD);
- the dashboard's implement panel renders "View commit <sha7> on GitHub ↗"
  from the state field (full URL in the title attribute) NEXT TO the
  branch-history link — both present, the additive design — and omits it when
  the field is absent; at a ~360px viewport the page keeps no horizontal
  scroll (dashboard/AGENTS.md mobile rules).

Boot the stack per :mod:`tests.live.conftest` (Postgres 5433, mock OpenCode
4100, Aegra 2097), THEN the dashboard from the checkout under test, pointed
at the SAME stack (port 3123). Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run pytest tests/live -q

Store hygiene: the Aegra store PERSISTS across tests (the ``stack`` fixture
only resets the mock), and ``pipeline/github`` is a shared config item — the
github-needing tests seed it and the unconfigured test deletes it up front
(the same convention test_retry_adopts_old_session.py follows).
"""

from __future__ import annotations

import os
import re

import httpx
import pytest

from tests.live.conftest import (  # noqa: E402
    REPO,
    STACK_URL as STACK,
    dashboard_gate,
)

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

ISSUE = "The implement node needs a commit link to github"
PLAN_STAGE = {"id": "plan", "kind": "plan"}
GATE1 = {"id": "gate1", "kind": "gate"}
IMPLEMENT_STAGE = {"id": "implement", "kind": "implement"}

OWNER = "octo"
# The mock's deterministic default HEAD (tests/mock_opencode.py ``head_sha``)
# — what ``git rev-parse HEAD`` answers over the wire. Only used to build the
# seeded dashboard URLs; the pipeline tests derive the expected URL from the
# rev-parse the mock actually answered (see ``_rev_parse_heads``).
MOCK_HEAD_SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
COMMIT_URL = f"https://github.com/{OWNER}/{REPO}/commit/{MOCK_HEAD_SHA}"

# A PERMANENT push failure (fails fast — no retry burn): the resume contract's
# trigger (same shape test_git_resume.py scripts).
PUSH_FAILURE = {
    "command_contains": "HEAD:refs/heads/",
    "exit": 1,
    "output": "remote: error: failed to push some refs (mock failure)",
}
# ``git rev-parse HEAD`` dies over the wire — the commit-link helper must
# swallow it (None, never a failed stage).
REV_PARSE_FAILURE = {
    "command_contains": "git rev-parse HEAD",
    "exit": 1,
    "output": "fatal: bad revision",
}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _seed_github(client: httpx.Client) -> None:
    r = client.put(
        f"{STACK}/store/items",
        json={
            "namespace": ["pipeline", "github"],
            "key": "config",
            "value": {"owner": OWNER, "token": "ghp_fake_token"},
        },
    )
    assert r.status_code < 300, f"github seed failed: {r.status_code} {r.text}"


def _drop_github(client: httpx.Client) -> None:
    """Remove the shared github config item (best effort — a missing item is
    the state we want for the unconfigured test). NOTE: ``request("DELETE",
    ...)`` — httpx's ``delete()`` takes no ``json=`` body in this version."""
    try:
        client.request(
            "DELETE",
            f"{STACK}/store/items",
            json={"namespace": ["pipeline", "github"], "key": "config"},
        )
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _rev_parse_heads(stack) -> list[dict]:
    """The recorded ``git rev-parse HEAD`` shells — the commit-link helper's
    over-the-wire call (the ONLY code path in src/ that runs it)."""
    return [
        s
        for s in stack.mock_state()["shells"].values()
        if (s.get("command") or "").strip() == "git rev-parse HEAD"
    ]


def _timeline_events(values: dict, node: str) -> list[dict]:
    return [e for e in (values.get("timeline") or []) if e.get("node") == node]


@pytest.fixture
def github_clean(_client):
    """Teardown for the pipeline tests: the Aegra store PERSISTS across
    tests and ``pipeline/github`` is shared — a leaked seed would flip later
    suites' "no GitHub" expectations (test_pr_gate_release's
    test_pr_stage_without_github_escalates_via_work_router asserts the
    pr stage escalates on a MISSING config). The dashboard module's own
    fixture seeds + removes the item itself, so it does not use this."""
    yield
    _drop_github(_client)
    # Verify the delete landed — a SILENTLY failing teardown leaks the seed
    # into later suites (httpx's delete() takes no json= body in this
    # version; that exact bug bit this suite once).
    r = _client.post(
        f"{STACK}/store/items/search",
        json={"namespace_prefix": ["pipeline", "github"], "limit": 10},
    )
    assert r.status_code < 300 and not r.json().get("items"), (
        f"github config leaked after teardown: {r.status_code} {r.text[:200]}"
    )


# --------------------------------------------------------------------------
# 1. The pipeline over the real stack: state + timeline
# --------------------------------------------------------------------------


def test_implement_records_commit_url_and_timeline(stack, github_clean):
    """THE issue, live: after the implement stage pushes, the thread state
    carries the GitHub commit URL of the pushed HEAD — built from the
    ``git rev-parse HEAD`` the REAL client ran over HTTP — and the timeline
    event carries it under ``commit`` (the pr node's ``pr`` analogue)."""
    _seed_github(stack.client)
    config = stack.put_config(
        "it-commit-link", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    stack.resume(tid, {"action": "approve", "note": None})
    values = stack.values(tid)
    assert values["status"] == "done", values.get("stage_error")
    assert values["implement_summary"] == "Implemented the change and committed."

    # The helper ran git rev-parse HEAD over the wire (the real client's
    # run_shell_command -> the mock server's /api/shell).
    revs = _rev_parse_heads(stack)
    assert revs, "the commit-link helper never ran git rev-parse HEAD"
    assert all(s["exit"] == 0 for s in revs), revs
    sha = revs[-1]["output"].strip()
    assert sha == MOCK_HEAD_SHA, sha
    assert values["implement_commit_url"] == (
        f"https://github.com/{OWNER}/{REPO}/commit/{sha}"
    )

    # The timeline event carries the same URL under ``commit``.
    events = [
        e for e in _timeline_events(values, "implement") if e["delta"].get("commit")
    ]
    assert events, "no implement timeline event carries the commit link"
    assert events[-1]["delta"]["commit"] == values["implement_commit_url"]


def test_implement_commit_url_none_when_github_unconfigured(stack, github_clean):
    """Degradation, live: with NO ``pipeline/github`` config the stage still
    completes (the push falls back to plain ``origin``) and the commit URL is
    None — decorative metadata never fails the stage."""
    _drop_github(stack.client)  # hermetic: the store persists across tests
    config = stack.put_config(
        "it-commit-link-nogithub", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    stack.resume(tid, {"action": "approve", "note": None})

    values = stack.values(tid)
    assert values["status"] == "done", values.get("stage_error")
    assert values["implement_summary"] == "Implemented the change and committed."
    assert values.get("implement_commit_url") is None
    # The helper stayed silent: no github config -> no rev-parse, no URL.
    assert not _rev_parse_heads(stack)


def test_implement_commit_url_none_when_rev_parse_fails(stack, github_clean):
    """The ``code != 0`` branch, live: ``git rev-parse HEAD`` dies over the
    wire — the URL is None and the stage is unaffected (the unit mock always
    answers HEAD, so CI never reaches this branch)."""
    _seed_github(stack.client)
    stack.mock_shell_script([REV_PARSE_FAILURE])
    config = stack.put_config(
        "it-commit-link-revparse", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    stack.resume(tid, {"action": "approve", "note": None})

    values = stack.values(tid)
    assert values["status"] == "done", values.get("stage_error")
    assert values["implement_summary"] == "Implemented the change and committed."
    assert values.get("implement_commit_url") is None
    # The failure really happened over the wire (the helper saw it).
    revs = _rev_parse_heads(stack)
    assert revs and all(s["exit"] == 1 for s in revs), revs


def test_implement_resume_push_records_commit_url(stack, github_clean):
    """The resume-push path, live: a failed push escalates with NO commit link
    (the failed run's updates never commit), and ``continue`` — which re-runs
    ONLY the push — records the URL in state AND in the resumed timeline
    event, through the real dev client."""
    _seed_github(stack.client)
    stack.mock_shell_script([PUSH_FAILURE])
    config = stack.put_config(
        "it-commit-link-resume", [PLAN_STAGE, GATE1, IMPLEMENT_STAGE]
    )
    tid = stack.create_thread()
    stack.start(tid, ISSUE, config_name=config["name"], config=config)
    stack.resume(tid, {"action": "approve", "note": None})

    # The push failed -> escalation; no link exists yet.
    values = stack.values(tid)
    assert values["status"] == "escalated", values.get("status")
    assert values.get("implement_commit_url") is None

    # Heal the network, then continue: ONLY the push re-runs.
    stack.mock_shell_script([])
    stack.resume(tid, {"action": "continue"})

    values = stack.values(tid)
    assert values["status"] == "done", values.get("status")
    revs = _rev_parse_heads(stack)
    assert revs and revs[-1]["exit"] == 0, revs
    sha = revs[-1]["output"].strip()
    expected = f"https://github.com/{OWNER}/{REPO}/commit/{sha}"
    assert values["implement_commit_url"] == expected
    # The resumed timeline event carries the link under ``commit``.
    events = [
        e
        for e in _timeline_events(values, "implement")
        if e["delta"].get("resumed_push")
    ]
    assert events and events[-1]["delta"]["commit"] == expected


# --------------------------------------------------------------------------
# 2. The dashboard: the implement panel renders the link (browser)
# --------------------------------------------------------------------------

TITLE = "IT implement commit link"
BRANCH = "issue/implement-commit-link"


@pytest.fixture(scope="module")
def seeded(_client: httpx.Client) -> dict:
    """Two threads pinned to an implement-only config: one WITH
    ``implement_commit_url`` in the state, one without. Seeded the way the
    dashboard's own flows write it — direct state write (terminal status, so
    the page's run poller stays off) + a pin-embedded config snapshot + the
    github config (the branch-history link's owner). Teardown removes
    everything it created."""
    _seed_github(_client)
    tids: list[str] = []
    try:
        for with_url in (True, False):
            r = _client.post(
                f"{STACK}/threads",
                json={"metadata": {"graph": "pipeline", "graph_id": "pipeline"}},
            )
            assert r.status_code < 300, f"thread create failed: {r.status_code} {r.text}"
            tid = r.json()["thread_id"]
            tids.append(tid)
            values: dict = {
                "title": TITLE,
                "issue": f"{TITLE} — seeded for the commit-link suite.",
                "repo": REPO,
                "plan": "",
                "gate": None,
                "feedback": None,
                "round": 1,
                "status": "done",
                "branch": BRANCH,
                "implement_summary": "Implemented the change and committed.",
                "timeline": [],
            }
            if with_url:
                values["implement_commit_url"] = COMMIT_URL
            s = _client.post(
                f"{STACK}/threads/{tid}/state", json={"values": values}
            )
            assert s.status_code < 300, f"state write failed: {s.status_code} {s.text}"
            pin = _client.put(
                f"{STACK}/store/items",
                json={
                    "namespace": ["pipeline", "pins"],
                    "key": tid,
                    "value": {
                        "name": "it-commit-link-dash",
                        "config": {
                            "name": "it-commit-link-dash",
                            "stages": [IMPLEMENT_STAGE],
                        },
                    },
                },
            )
            assert pin.status_code < 300, f"pin put failed: {pin.status_code} {pin.text}"
        yield {"with_url": tids[0], "without_url": tids[1]}
    finally:
        for tid in tids:
            try:
                # request("DELETE", ...) — httpx's delete() takes no json= body.
                _client.request(
                    "DELETE",
                    f"{STACK}/store/items",
                    json={"namespace": ["pipeline", "pins"], "key": tid},
                )
            except Exception:  # noqa: BLE001
                pass
            try:
                _client.delete(f"{STACK}/threads/{tid}")
            except Exception:  # noqa: BLE001
                pass
        _drop_github(_client)


@pytest.fixture(scope="module")
def page(seeded):
    """One logged-in browser page for the module. The shared gate FAILS
    (never skips) when the dashboard setup is missing — see the conftest
    docstring, boot step 4."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(15_000)
    # Log in through the real login form (the proxy gates every other route).
    pg.goto(f"{DASHBOARD_URL}/login")
    pg.fill("#password", DASHBOARD_PASSWORD)
    pg.click('button[type=submit]')
    try:
        pg.wait_for_url("**/issues", timeout=20_000)
    except Exception as exc:  # noqa: BLE001
        browser.close()
        driver.stop()
        pytest.fail(f"dashboard login failed at {DASHBOARD_URL}: {exc}")
    yield pg
    ctx.close()
    browser.close()
    driver.stop()


def _open_thread(page, seeded, key: str = "with_url") -> None:
    page.goto(f"{DASHBOARD_URL}/issues/{seeded[key]}")
    page.wait_for_selector("#panel-implement summary", timeout=30_000)


def _open_panel(page, stage: str) -> None:
    page.click(f"#panel-{stage} > summary")
    page.wait_for_selector(f"#panel-{stage}[open]", timeout=5_000)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def test_issue_page_shows_commit_link_beside_branch_link(page, seeded):
    """THE dashboard change, live: the implement panel renders "View commit
    <sha7> on GitHub ↗" from ``implement_commit_url`` (full URL in the title,
    new-tab safe), NEXT TO the branch-history link — both present (the
    additive design: the branch link stays accurate for later test-stage
    commits)."""
    _open_thread(page, seeded)
    _open_panel(page, "implement")
    panel = page.locator("#panel-implement")

    commit_link = panel.locator(f'a[href="{COMMIT_URL}"]')
    commit_link.wait_for(state="visible", timeout=10_000)
    text = _norm(commit_link.inner_text())
    assert "View commit" in text and "GitHub" in text, text
    # The short sha disambiguates the link from the plural branch link.
    assert MOCK_HEAD_SHA[:7] in text, text
    assert commit_link.get_attribute("title") == COMMIT_URL
    assert commit_link.get_attribute("target") == "_blank"
    assert commit_link.get_attribute("rel") == "noreferrer"

    # The branch-history link STILL renders (github configured -> owner set).
    branch_link = panel.locator(
        f'a[href="https://github.com/{OWNER}/{REPO}/commits/{BRANCH.replace("/", "%2F")}"]'
    )
    branch_link.wait_for(state="visible", timeout=10_000)
    assert "View commits on GitHub" in _norm(branch_link.inner_text())


def test_issue_page_omits_commit_link_when_field_absent(page, seeded):
    """Regression guard: with NO ``implement_commit_url`` in the state the
    commit link is absent — and the branch-history link (state/store driven,
    independent of the new field) still renders."""
    _open_thread(page, seeded, key="without_url")
    _open_panel(page, "implement")
    panel = page.locator("#panel-implement")

    assert panel.locator(f'a[href^="https://github.com/{OWNER}/{REPO}/commit/"]').count() == 0
    branch_link = panel.locator(
        f'a[href="https://github.com/{OWNER}/{REPO}/commits/{BRANCH.replace("/", "%2F")}"]'
    )
    branch_link.wait_for(state="visible", timeout=10_000)


def test_commit_link_no_horizontal_scroll_at_360px(page, seeded):
    """dashboard/AGENTS.md mobile rule: at ~360px the page NEVER scrolls
    sideways — the new inline link wraps naturally instead of widening the
    layout."""
    page.set_viewport_size({"width": 360, "height": 844})
    try:
        _open_thread(page, seeded)
        _open_panel(page, "implement")

        scroll = page.evaluate(
            "() => ({w: document.documentElement.scrollWidth, "
            "c: document.documentElement.clientWidth})"
        )
        assert scroll["w"] <= scroll["c"] + 1, f"horizontal page scroll: {scroll}"

        # The link is visible (wrapped inline, not clipped away).
        commit_link = page.locator(f'#panel-implement a[href="{COMMIT_URL}"]')
        commit_link.wait_for(state="visible", timeout=10_000)
        box = commit_link.bounding_box()
        assert box is not None and box["x"] + box["width"] <= 360 + 1, box
    finally:
        page.set_viewport_size({"width": 1280, "height": 800})