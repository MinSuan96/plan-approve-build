"""LIVE integration tests — the auto-model DASHBOARD surfaces over real HTTP.

The implement stage's ``tests/live/test_auto_model_live.py`` proves the
RESOLVER end to end over real HTTP (the choice, the probe gating, the
busy-skip, the unusable-skip) and the ``all_in_use`` warning banner. These
tests cover the surfaces a resolver test cannot reach — the UI and the
migration paths only a RUNNING system + a browser expose:

- the Settings page's ORDERED priority list renders in the STORE's order,
  the per-row reorder buttons move a model, and "Save priority list"
  persists the NEW order (the list's order IS the priority — issue point 3);
- the standalone "Default model" select is GONE from the live Settings page
  (D3 — the system picks from the priority list for "auto");
- "Save defaults" DELETES the stale ``default_model`` store item (the
  one-time migration — the backend never reads it, but the item must not
  linger);
- the new-issue page's model picker offers "auto" when a priority list is
  curated, and choosing it pins ``work.model: "auto"`` onto the issue's
  agent stages (the create-page -> pin path, issue point 4);
- the create page's picker DEFAULTS to "auto" when UNTOUCHED (issue #34 —
  submitting without touching the picker still pins the sentinel), and when
  the curated list is EMPTY it renders the "no model selected" warning
  instead of offering "auto" (issue #34 point 1b — no pool to pick from);
- the gate card's picker HIDES the "auto" option when the curated list is
  EMPTY (issue point 8 — the option would promise a choice that isn't there);
- the ``idle_unavailable`` warning banner renders with its own copy (the
  implement stage proved ``all_in_use``; this is the OTHER fallback reason).

Boots per :mod:`tests.live.conftest` (isolated Postgres, mock OpenCode,
``aegra serve``, dashboard from the checkout under test). The mock's
``/_mock/models`` control scripts the registered model list the Settings
page's checkbox source reads (``GET /api/model`` via the dashboard proxy).

Run with the live gate open::

    $env:PAB_LIVE="1"; $env:PAB_DASHBOARD_URL="http://localhost:3123";
    $env:PAB_DASHBOARD_PASSWORD="<pw>";
    uv run --with playwright pytest tests/live/test_auto_model_dashboard_live.py -q
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

from tests.live.conftest import MOCK_URL, STACK_URL as STACK
from tests.live.conftest import dashboard_gate

PINS_NS = ["pipeline", "pins"]
CONFIGS_NS = ["pipeline", "configs"]
META_NS = ["pipeline", "meta"]

DASHBOARD_URL = os.environ.get("PAB_DASHBOARD_URL", "http://localhost:3123")
DASHBOARD_PASSWORD = os.environ.get("PAB_DASHBOARD_PASSWORD", "")

# The curated models the tests seed (the priority list's order IS the
# priority — first = most used).
MODEL_A = "acme/alpha"
MODEL_B = "acme/beta"
MODEL_C = "acme/gamma"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _put(client: httpx.Client, namespace: list[str], key: str, value: object) -> None:
    r = client.put(
        f"{STACK}/store/items", json={"namespace": namespace, "key": key, "value": value}
    )
    assert r.status_code < 300, f"store put {namespace}/{key} failed: {r.status_code} {r.text}"


def _delete(client: httpx.Client, namespace: list[str], key: str) -> None:
    try:
        client.request("DELETE", f"{STACK}/store/items", json={"namespace": namespace, "key": key})
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _delete_thread(client: httpx.Client, tid: str) -> None:
    """Best-effort thread cleanup (cancel live runs first, like the other
    live modules' drains)."""
    try:
        r = client.delete(f"{STACK}/threads/{tid}")
        if r.status_code >= 400:
            rr = client.get(f"{STACK}/threads/{tid}/runs")
            for run in (rr.json() if rr.status_code < 300 else []):
                client.post(f"{STACK}/threads/{tid}/runs/{run['run_id']}/cancel")
            time.sleep(1)
            client.delete(f"{STACK}/threads/{tid}")
    except Exception:  # noqa: BLE001 - teardown is best effort
        pass


def _mock_models(client: httpx.Client, models: list[dict]) -> None:
    """Script the REGISTERED model list (``GET /api/model``) — the Settings
    page's checkbox source via the dashboard proxy. A curated model the
    server does not list gets pruned there, so the tests script the set they
    curate."""
    r = client.post(f"{MOCK_URL}/_mock/models", json={"models": models})
    assert r.status_code == 200, r.text


def _mock_probe(client: httpx.Client, unusable: list[str]) -> None:
    """Script the AVAILABILITY probe: these models' generate/text one-shot
    fails (temporarily unavailable — the resolver skips them)."""
    r = client.post(f"{MOCK_URL}/_mock/probe", json={"unusable": unusable})
    assert r.status_code == 200, r.text


def _store_get(client: httpx.Client, namespace: list[str], key: str) -> object:
    """A single store item's value (None when absent) — the dot-separated
    namespace the Aegra store GET takes."""
    r = client.get(
        f"{STACK}/store/items",
        params={"namespace": ".".join(namespace), "key": key},
    )
    if r.status_code == 404:
        return None
    assert r.status_code < 300, f"store get {namespace}/{key} failed: {r.status_code} {r.text}"
    return (r.json() or {}).get("value")


def _run_to_gate(stack, config_name: str, stages: list[dict], tag: str) -> str:
    """Start a real issue (mock OpenCode) with ``stages`` and wait for its
    first gate interrupt — the thread page then renders the GateCard."""
    tid = stack.create_thread()
    config = stack.put_config(config_name, stages)
    stack.start(tid, f"Auto model dashboard {tag}", config_name=config_name, config=config)
    assert stack.interrupt_kind(tid) is not None, "the run must pause at the gate"
    return tid


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def page():
    """One logged-in browser page for the module. FAILS (never skips)
    without playwright, a password, or a reachable dashboard — same gate as
    the other dashboard live modules."""
    pw = dashboard_gate(DASHBOARD_URL, DASHBOARD_PASSWORD)

    driver = pw.sync_playwright().start()
    browser = driver.chromium.launch(headless=True)
    ctx = browser.new_context(viewport={"width": 1280, "height": 800})
    pg = ctx.new_page()
    pg.set_default_timeout(20_000)
    pg.goto(f"{DASHBOARD_URL}/login")
    pg.fill("#password", DASHBOARD_PASSWORD)
    pg.click("button[type=submit]")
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


@pytest.fixture
def cleanup(_client: httpx.Client):
    """Track the thread + the seeded store items for teardown."""
    threads: list[str] = []
    items: list[tuple[list[str], str]] = []
    yield threads, items
    for tid in threads:
        _delete_thread(_client, tid)
        _delete(_client, PINS_NS, tid)
    for namespace, key in items:
        _delete(_client, namespace, key)


# --------------------------------------------------------------------------
# 1. Settings — the ordered priority list (issue point 3) + the dead default
# --------------------------------------------------------------------------


def test_settings_priority_list_orders_reorders_and_saves(page, stack, _client, cleanup):
    """The Settings page renders the curated list as an ORDERED priority list
    in the STORE's order (first = most used), the per-row reorder buttons move
    a model, and "Save priority list" persists the NEW order. The standalone
    "Default model" select is GONE (D3)."""
    threads, items = cleanup
    # The dev server's registered models (the checkbox source) — must include
    # the curated ones or the prune effect drops them.
    _mock_models(
        _client,
        [
            {"providerID": "acme", "id": "alpha", "name": "Alpha"},
            {"providerID": "acme", "id": "beta", "name": "Beta"},
            {"providerID": "acme", "id": "gamma", "name": "Gamma"},
        ],
    )
    # Seed the curated list NOT in alphabetical order: the store's order IS
    # the priority (beta first) — the page must render it as-is, not sort it.
    _put(_client, META_NS, "models", {"models": [MODEL_B, MODEL_A]})
    items.append((META_NS, "models"))

    page.goto(f"{DASHBOARD_URL}/settings")
    page.wait_for_selector("text=Auto model priority", timeout=30_000)
    # The ordered list renders the curated models in the store's order.
    section = page.locator('section[aria-labelledby="auto-models-heading"]')
    rows = section.locator("ol li")
    rows.first.wait_for(timeout=30_000)
    page.wait_for_function(
        """() => {
            const sec = document.querySelector('section[aria-labelledby="auto-models-heading"]');
            const ol = sec && sec.querySelector('ol');
            return !!ol && ol.querySelectorAll('li').length === 2;
        }"""
    )
    order = page.evaluate(
        """() => {
            const sec = document.querySelector('section[aria-labelledby="auto-models-heading"]');
            const ol = sec && sec.querySelector('ol');
            if (!ol) return null;
            return Array.from(ol.querySelectorAll('li')).map((li) => {
                // The row's FIRST span is the index number; the model id
                // lives in the font-mono span.
                const span = li.querySelector('span.font-mono');
                return span ? span.textContent.trim() : "";
            });
        }"""
    )
    assert order == [MODEL_B, MODEL_A], (
        f"the priority list must render the store's order (beta first), got {order!r}"
    )

    # The standalone "Default model" select is gone (D3).
    assert page.locator("#model-list").count() == 0, "the Default model select must be gone"

    # Reorder: move beta (row 1) DOWN -> the order becomes [alpha, beta].
    page.click(f'button[aria-label="Move {MODEL_B} down in priority"]')
    page.wait_for_function(
        """(first) => {
            const sec = document.querySelector('section[aria-labelledby="auto-models-heading"]');
            const ol = sec && sec.querySelector('ol');
            if (!ol) return false;
            const rows = Array.from(ol.querySelectorAll('li'));
            const span = rows[0] && rows[0].querySelector('span.font-mono');
            return !!span && span.textContent.trim() === first;
        }""",
        arg=MODEL_A,
    )

    # Save the reordered list; the store must carry the NEW order.
    page.click('button:has-text("Save priority list")')
    deadline = time.time() + 15
    saved = None
    while time.time() < deadline:
        value = _store_get(_client, META_NS, "models")
        if isinstance(value, dict) and value.get("models") == [MODEL_A, MODEL_B]:
            saved = value["models"]
            break
        time.sleep(0.5)
    assert saved == [MODEL_A, MODEL_B], (
        f"the reorder must persist ([alpha, beta]), got {saved!r}"
    )


def test_settings_defaults_save_deletes_stale_default_model(page, stack, _client, cleanup):
    """The one-time migration (D3): the standalone default-model setting is
    gone, so "Save defaults" DELETES the stale ``default_model`` store item
    (the backend never reads it — but it must not linger)."""
    threads, items = cleanup
    # Seed the legacy item (as an older deployment would have left it).
    _put(_client, META_NS, "default_model", {"model": "acme/stale-default"})
    items.append((META_NS, "default_model"))
    # Precondition: the item exists.
    assert _store_get(_client, META_NS, "default_model") == {"model": "acme/stale-default"}

    page.goto(f"{DASHBOARD_URL}/settings")
    page.wait_for_selector("text=Defaults", timeout=30_000)
    page.click('button:has-text("Save defaults")')

    # The stale item is deleted (best-effort on the page — poll the store).
    deadline = time.time() + 15
    gone = False
    while time.time() < deadline:
        if _store_get(_client, META_NS, "default_model") is None:
            gone = True
            break
        time.sleep(0.5)
    assert gone, "Save defaults must delete the stale default_model item"


# --------------------------------------------------------------------------
# 2. Create page — the "auto" choice pins the sentinel (issue point 4)
# --------------------------------------------------------------------------


def test_create_page_auto_pins_the_sentinel_on_agent_stages(page, stack, _client, cleanup):
    """The new-issue page's model picker offers "auto" when a priority list
    is curated, and choosing it pins ``work.model: "auto"`` onto the issue's
    agent stages (the create-page -> pin path the resolver reads at run time)."""
    threads, items = cleanup
    # The repos + config + curated models the form needs.
    _put(_client, META_NS, "repos", {"names": ["demo"]})
    _put(_client, META_NS, "models", {"models": [MODEL_A, MODEL_B]})
    items.append((META_NS, "repos"))
    items.append((META_NS, "models"))
    config_name = "it-auto-model-create"
    stack.put_config(
        config_name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
        ],
    )

    page.goto(f"{DASHBOARD_URL}/issues/new")
    page.wait_for_selector("#issue-title", timeout=30_000)
    page.fill("#issue-title", "Auto model on the create page")
    page.fill("#issue", "Create an issue whose model choice is left to the system.")
    # The repo + config pickers load their options from the store (async) —
    # wait for the seeded entries before selecting them. (An <option> inside
    # a <select> is never "visible" to Playwright — wait for ATTACHED.)
    page.wait_for_selector('#issue-repo option[value="demo"]', state="attached", timeout=30_000)
    page.wait_for_selector(
        f'#config-choice option[value="{config_name}"]', state="attached", timeout=30_000
    )
    page.select_option("#issue-repo", "demo")
    page.select_option("#config-choice", config_name)
    # The curated list is non-empty -> the picker offers "auto".
    page.wait_for_selector('#model-choice option[value="auto"]', state="attached", timeout=30_000)
    page.select_option("#model-choice", "auto")
    page.click('button[type=submit]')
    # Submit pins the config + drafts the thread, then navigates to it. The
    # new-issue URL ("/issues/new") itself matches a loose "/issues/**" glob,
    # so wait for the pathname to become a NUMERIC thread id.
    page.wait_for_function(
        "() => /^\\/issues\\/\\d+$/.test(window.location.pathname)", timeout=30_000
    )
    tid = page.url.rsplit("/", 1)[-1]
    assert tid, f"the thread id is missing from the URL {page.url!r}"
    threads.append(tid)

    # The pin carries work.model="auto" on the agent stage (the resolver's
    # sentinel); the gate stage is untouched.
    pin = None
    deadline = time.time() + 15
    while time.time() < deadline:
        pin = _store_get(_client, PINS_NS, tid)
        if pin is not None:
            break
        time.sleep(0.5)
    assert pin is not None, "the create page never pinned the config"
    stages = (pin.get("config") or {}).get("stages") or []
    plan = next((s for s in stages if s.get("id") == "plan"), None)
    assert plan is not None, f"the plan stage is missing from the pin: {stages!r}"
    assert (plan.get("work") or {}).get("model") == "auto", (
        f'the plan stage must carry the "auto" sentinel, got {plan!r}'
    )


def test_create_page_untouched_default_pins_auto(page, stack, _client, cleanup):
    """Issue #34: the create page's picker DEFAULTS to "auto" — submitting
    WITHOUT touching the model picker pins ``work.model: "auto"`` onto the
    agent stages (the default is load-bearing, not cosmetic: the explicit
    select above and this untouched submit take the same path)."""
    threads, items = cleanup
    # The repos + config + curated models the form needs.
    _put(_client, META_NS, "repos", {"names": ["demo"]})
    _put(_client, META_NS, "models", {"models": [MODEL_A, MODEL_B]})
    items.append((META_NS, "repos"))
    items.append((META_NS, "models"))
    config_name = "it-auto-model-untouched"
    stack.put_config(
        config_name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
        ],
    )

    page.goto(f"{DASHBOARD_URL}/issues/new")
    page.wait_for_selector("#issue-title", timeout=30_000)
    page.fill("#issue-title", "Untouched model default on the create page")
    page.fill("#issue", "Create an issue and leave the model picker untouched.")
    page.wait_for_selector('#issue-repo option[value="demo"]', state="attached", timeout=30_000)
    page.wait_for_selector(
        f'#config-choice option[value="{config_name}"]', state="attached", timeout=30_000
    )
    page.select_option("#issue-repo", "demo")
    page.select_option("#config-choice", config_name)
    # The picker sits on "auto" WITHOUT any interaction (issue #34: the
    # default is the system's pick, not a blank option).
    page.wait_for_function(
        """() => document.querySelector('#model-choice').value === 'auto'""",
        timeout=30_000,
    )
    page.click('button[type=submit]')
    page.wait_for_function(
        "() => /^\\/issues\\/\\d+$/.test(window.location.pathname)", timeout=30_000
    )
    tid = page.url.rsplit("/", 1)[-1]
    assert tid, f"the thread id is missing from the URL {page.url!r}"
    threads.append(tid)

    # The UNTOUCHED default pinned the sentinel on the agent stage.
    pin = None
    deadline = time.time() + 15
    while time.time() < deadline:
        pin = _store_get(_client, PINS_NS, tid)
        if pin is not None:
            break
        time.sleep(0.5)
    assert pin is not None, "the create page never pinned the config"
    stages = (pin.get("config") or {}).get("stages") or []
    plan = next((s for s in stages if s.get("id") == "plan"), None)
    assert plan is not None, f"the plan stage is missing from the pin: {stages!r}"
    assert (plan.get("work") or {}).get("model") == "auto", (
        f'the untouched picker must default to the "auto" sentinel, got {plan!r}'
    )


def test_create_page_empty_curated_list_shows_warning(page, stack, _client, cleanup):
    """Issue #34 (point 1b): with NO model curated in Settings the create
    page cannot honestly offer "auto" (no pool to pick from) — it renders
    the "no model selected" warning instead, the "auto" option is absent,
    and the picker falls back to the empty (follow-the-config) default."""
    threads, items = cleanup
    # The repos + an explicitly EMPTY curated list.
    _put(_client, META_NS, "repos", {"names": ["demo"]})
    _put(_client, META_NS, "models", {"models": []})
    items.append((META_NS, "repos"))
    items.append((META_NS, "models"))

    page.goto(f"{DASHBOARD_URL}/issues/new")
    page.wait_for_selector("#model-choice", timeout=30_000)
    # The warning renders once the curated-list read lands ...
    warning = page.locator("p[role='status']", has_text="No model selected")
    warning.wait_for(state="visible", timeout=30_000)
    assert "please select a model in the settings page" in (warning.inner_text() or "")
    # ... the "auto" option is NOT offered (an empty list would make "auto"
    # promise a choice that isn't there) ...
    assert page.locator('#model-choice option[value="auto"]').count() == 0, (
        "the auto option must be hidden when the curated list is empty"
    )
    # ... and the picker sits on the empty (follow-the-config) default.
    select_value = page.evaluate(
        """() => document.querySelector('#model-choice').value"""
    )
    assert select_value == "", select_value


# --------------------------------------------------------------------------
# 3. The gate card — "auto" hidden when nothing is curated (issue point 8)
# --------------------------------------------------------------------------


def test_auto_option_hidden_when_curated_list_empty(page, stack, _client, cleanup):
    """With an EMPTY priority list the gate card's picker HIDES the "auto"
    option (issue point 8 — an empty list would make "auto" resolve to the
    server default; the option would promise a choice that isn't there)."""
    threads, items = cleanup
    # An explicitly EMPTY curated list.
    _put(_client, META_NS, "models", {"models": []})
    items.append((META_NS, "models"))
    config_name = "it-auto-model-empty"
    tid = _run_to_gate(
        stack,
        config_name,
        [
            {"id": "plan", "kind": "plan"},
            {"id": "gate1", "kind": "gate"},
        ],
        "empty-list",
    )
    threads.append(tid)

    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    page.wait_for_selector("#gate-model", timeout=30_000)
    # Wait for the curated-list hook to finish loading: with an empty list
    # the picker shows its "no other models curated" hint.
    page.wait_for_selector("text=No other models curated", timeout=30_000)
    # ...and the "auto" option is NOT offered.
    assert page.locator('#gate-model option[value="auto"]').count() == 0, (
        "the auto option must be hidden when the curated list is empty"
    )


# --------------------------------------------------------------------------
# 4. The degraded-load warning banner — idle_unavailable (D8's other branch)
# --------------------------------------------------------------------------


def test_idle_unavailable_warning_banner(page, stack, _client, cleanup):
    """Both curated models idle but their availability probes fail -> the
    even-split fallback fires with reason="idle_unavailable" and the thread
    page renders THAT banner's copy (the implement stage proved
    "all_in_use"; this is the other fallback reason)."""
    threads, items = cleanup
    _put(_client, META_NS, "models", {"models": [MODEL_A, MODEL_B]})
    items.append((META_NS, "models"))
    # Both models idle, but BOTH availability probes fail (unusable).
    _mock_probe(_client, [MODEL_A, MODEL_B])
    config_name = "it-auto-model-idle-unavailable"
    config = stack.put_config(
        config_name,
        [
            {"id": "plan", "kind": "plan", "work": {"model": "auto"}},
            {"id": "gate1", "kind": "gate"},
        ],
    )
    tid = stack.create_thread()
    threads.append(tid)
    stack.start(tid, "Auto model idle-unavailable banner", config_name=config_name, config=config)
    assert stack.interrupt_kind(tid) == "gate1"

    # The state carries the idle_unavailable warning (both idle, both probes
    # failed -> fallback; tie on active count -> priority order puts the stage
    # on the first model).
    values = stack.values(tid)
    warning = values.get("model_warning")
    assert warning is not None, values
    assert warning["node"] == "plan"
    assert warning["reason"] == "idle_unavailable"
    assert warning["model"] == MODEL_A
    assert warning["active"] == 0

    # The thread page renders the idle_unavailable banner's own copy.
    page.goto(f"{DASHBOARD_URL}/issues/{tid}")
    banner = page.locator("p[role='status']", has_text="Auto model selection")
    banner.wait_for(state="visible", timeout=30_000)
    text = banner.inner_text() or ""
    assert "no idle model is usable right now" in text
    assert "stage plan" in text
    assert MODEL_A in text