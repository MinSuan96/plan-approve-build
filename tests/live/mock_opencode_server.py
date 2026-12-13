"""Standalone mock OpenCode server for the LIVE integration tests.

Wraps :class:`tests.mock_opencode.MockOpenCode` (the in-process httpx
transport mock the unit suite uses) in a real HTTP server, so the pipeline
running inside a REAL Aegra server talks to it over the network — the
client code (URL building, auth, envelopes, timeouts) runs for real; only
the OpenCode server itself is faked.

Run it (from the repo root)::

    uv run python tests/live/mock_opencode_server.py --port 4100

OpenCode API routes are delegated to ``MockOpenCode.handle`` verbatim.
Three CONTROL endpoints (underscore-prefixed so they never collide with
the OpenCode API) drive the tests:

- ``GET  /_mock/state``  — dump of everything the assertions read:
  sessions (prompts/responses per session), removed worktrees/branches,
  branch sets, worktree->branch map, shells, interrupts, active rules.
- ``POST /_mock/script`` — ``{"rules": [...]}`` replaces the reply
  scripting. A rule is ``{"contains": str, "ordinal": int, "response":
  str}``: it fires when the session's FIRST prompt (the template —
  round 2+ prompts are CONTINUE continuations) contains ``contains``
  AND the prompt being answered is the ``ordinal``-th (1-based) in that
  session. First match wins; no match falls through to
  ``MockOpenCode.default_respond``.
- ``POST /_mock/shell`` — ``{"rules": [...]}`` replaces the SHELL
  scripting (what the verify/deploy stages run via ``/api/shell`` and
  ``/api/session/{id}/shell``). A rule is ``{"command_contains": str,
  "exit": int, "output": str}``: it fires when the command CONTAINS
  ``command_contains``; first match wins; no match falls through to
  ``MockOpenCode.default_shell`` (the git plumbing keeps its real
  answers). An empty rules list clears the scripting. Two OPTIONAL
  firing-window fields make one-off failures scriptable (the pipeline's
  transient-retry / resume-marker tests need a command that fails a
  bounded number of times, then succeeds): ``times`` (int) — the rule
  fires for the FIRST N matching commands only; ``ordinal`` (int, 1-based)
  — the rule fires for the Nth matching command only. Both count every
  match (even ones the other window skips); rules without either field
  fire on every match, exactly as before.
- ``POST /_mock/fail``  — ``{"prompts": N, "shells": M}``: the next N agent
  prompts (or N session-shell commands) die like a crashed OpenCode server
  (hard-failure / stage_error escalation tests); the per-test reset zeroes both.
- ``POST /_mock/seed``   — ``{"branches": [...], "remote_branches": [...]}``
  seeds refs the pipeline did not cut (leftover branch families from earlier
  runs — the collision self-heal / restart sweep tests stage them here).
- ``POST /_mock/reset``  — clear all recorded state + rules (the
  per-test fixture calls it so tests never see each other's sessions).

``GET /health`` answers 200 for the boot scripts' readiness check.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx
import uvicorn

# Make the parent tests/ dir importable when run as a script
# (``python tests/live/mock_opencode_server.py``); pytest already puts
# both dirs on sys.path via its conftest handling.
_TESTS_DIR = Path(__file__).resolve().parent.parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from mock_opencode import MockOpenCode  # noqa: E402


def build_respond(mock: MockOpenCode, rules: list[dict]):
    """A ``respond`` hook implementing the rule matching (see module doc)."""

    def respond(text: str, session_id: str) -> str:
        sess = mock.sessions.get(session_id, {})
        prompts = sess.get("prompts") or []
        first = prompts[0] if prompts else text
        ordinal = len(prompts)  # the prompt just appended (1-based)
        for rule in rules:
            needle = rule.get("contains") or ""
            if needle and needle in first and rule.get("ordinal") == ordinal:
                return rule.get("response", "")
        return mock.default_respond(text, sid=session_id)

    return respond


def build_shell_handler(mock: MockOpenCode, rules: list[dict]):
    """A ``shell_handler`` implementing the command scripting (see module doc).

    The mock's own dispatch falls through to ``default_shell`` when the
    handler answers ``None`` — so unmatched commands (the git plumbing) keep
    their real answers. Optional per-rule firing windows: ``times`` (first N
    matches fire) and ``ordinal`` (only the Nth match fires) — both count
    EVERY match, so a rule that falls through still consumes its window."""

    counts: dict[int, int] = {}

    def handler(command, cwd):
        c = (command or "").strip()
        for index, rule in enumerate(rules):
            needle = rule.get("command_contains") or ""
            if not needle or needle not in c:
                continue
            counts[index] = counts.get(index, 0) + 1
            times = rule.get("times")
            if times is not None and counts[index] > times:
                continue  # the bounded schedule is burned — fall through
            ordinal = rule.get("ordinal")
            if ordinal is not None and counts[index] != ordinal:
                continue
            return (rule.get("exit", 0), rule.get("output", ""))
        return None

    return handler


class MockServerApp:
    """Raw ASGI app: control endpoints + delegation to the mock."""

    def __init__(self, mock: MockOpenCode):
        self.mock = mock
        self.rules: list[dict] = []

    # -- control endpoints ----------------------------------------------------

    def _state(self) -> dict:
        m = self.mock
        return {
            "sessions": {
                sid: {
                    "prompts": s.get("prompts", []),
                    "responses": s.get("responses", []),
                    "directory": s.get("directory"),
                    "model": s.get("model"),
                }
                for sid, s in m.sessions.items()
            },
            "removed_worktrees": list(m.removed_worktrees),
            "removed_branches": list(m.removed_branches),
            "branches": sorted(m.branches),
            "remote_branches": sorted(m.remote_branches),
            "worktrees": list(m.worktrees),
            "worktree_branches": dict(m.worktree_branches),
            "shells": {
                shid: {
                    "command": s.get("command"),
                    "session": s.get("session"),
                    "exit": s.get("exit"),
                    "output": s.get("output"),
                }
                for shid, s in m.shells.items()
            },
            "interrupts": list(m.interrupts),
            "rules": self.rules,
            "files": dict(m.files),
            "committed_files": sorted(m.committed_files),
            "commits": list(m.commits),
        }

    def _reset(self) -> None:
        m = self.mock
        m.sessions = {}
        m.shells = {}
        m.shell_messages = {}
        m.prompt_messages = {}
        m.worktrees = []
        m.worktree_branches = {}
        m.removed_worktrees = []
        m.removed_branches = []
        m.branches = set()
        m.remote_branches = set()
        m.interrupts = []
        m.fail_worktree_removal = False
        m.fail_branch_removal = False
        m.fail_prompts_remaining = 0
        m.fail_shells_remaining = 0
        m.commit_count = 1
        m.respond = None
        m.shell_handler = None
        m.files = {}
        m.staged = set()
        m.committed_files = set()
        m.commits = []
        m.write_summaries = True
        self.rules = []

    def _set_rules(self, rules: list[dict]) -> None:
        self.rules = rules
        if rules:
            self.mock.respond = build_respond(self.mock, rules)
        else:
            self.mock.respond = None

    # -- ASGI entry ------------------------------------------------------------

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            raise RuntimeError("mock server handles HTTP only")
        method = scope["method"]
        path = scope["path"]

        # control endpoints
        if path == "/health" and method == "GET":
            await self._send_json(send, 200, {"status": "ok"})
            return
        if path == "/_mock/state" and method == "GET":
            await self._send_json(send, 200, self._state())
            return
        if path == "/_mock/seed" and method == "POST":
            body = await self._read_body(receive)
            try:
                payload = json.loads(body) if body else {}
            except json.JSONDecodeError:
                await self._send_json(send, 400, {"error": "invalid JSON"})
                return
            self.mock.branches.update(payload.get("branches") or [])
            self.mock.remote_branches.update(payload.get("remote_branches") or [])
            await self._send_json(send, 200, {"ok": True})
            return
        if path == "/_mock/reset" and method == "POST":
            self._reset()
            await self._send_json(send, 200, {"ok": True})
            return
        if path == "/_mock/fail" and method == "POST":
            # Hard-failure scripting: the NEXT N agent prompts (or the next N
            # session-shell commands) die like a crashed OpenCode server —
            # the stage's hard-failure (stage_error escalation) tests. The
            # failed prompt/command is NOT recorded (the real server dies
            # before answering). ``{"prompts": 1, "shells": 0}`` — either key
            # optional; the per-test reset zeroes both.
            body = await self._read_body(receive)
            try:
                payload = json.loads(body) if body else {}
            except json.JSONDecodeError:
                await self._send_json(send, 400, {"error": "invalid JSON"})
                return
            self.mock.fail_prompts_remaining = int(payload.get("prompts") or 0)
            self.mock.fail_shells_remaining = int(payload.get("shells") or 0)
            await self._send_json(
                send,
                200,
                {
                    "ok": True,
                    "prompts": self.mock.fail_prompts_remaining,
                    "shells": self.mock.fail_shells_remaining,
                },
            )
            return
        if path == "/_mock/script" and method == "POST":
            body = await self._read_body(receive)
            try:
                rules = (json.loads(body) if body else {}).get("rules", [])
            except json.JSONDecodeError:
                await self._send_json(send, 400, {"error": "invalid JSON"})
                return
            if not isinstance(rules, list):
                await self._send_json(send, 400, {"error": "rules must be a list"})
                return
            self._set_rules(rules)
            await self._send_json(send, 200, {"ok": True, "rules": len(rules)})
            return
        if path == "/_mock/shell" and method == "POST":
            body = await self._read_body(receive)
            try:
                payload = json.loads(body) if body else {}
            except json.JSONDecodeError:
                await self._send_json(send, 400, {"error": "invalid JSON"})
                return
            rules = payload.get("rules", [])
            if not isinstance(rules, list):
                await self._send_json(send, 400, {"error": "rules must be a list"})
                return
            if rules:
                self.mock.shell_handler = build_shell_handler(self.mock, rules)
            else:
                self.mock.shell_handler = None
            await self._send_json(send, 200, {"ok": True, "rules": len(rules)})
            return

        # OpenCode API — delegate to the mock (same routing the unit
        # suite exercises, over real HTTP).
        body = await self._read_body(receive)
        headers = {
            k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]
        }
        url = f"http://mock{path}"
        if scope["query_string"]:
            url += "?" + scope["query_string"].decode("latin-1")
        request = httpx.Request(method, url, headers=headers, content=body)
        try:
            response = self.mock.handle(request)
        except Exception as exc:  # noqa: BLE001 - surface as a 500 to the client
            response = httpx.Response(500, json={"error": str(exc)})
        out_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in response.headers.multi_items()]
        await send(
            {
                "type": "http.response.start",
                "status": response.status_code,
                "headers": out_headers,
            }
        )
        await send({"type": "http.response.body", "body": response.content})

    # -- helpers ------------------------------------------------------------------

    @staticmethod
    async def _read_body(receive) -> bytes:
        body = b""
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                break
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        return body

    @staticmethod
    async def _send_json(send, status: int, payload: dict) -> None:
        data = json.dumps(payload).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(data)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": data})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=4100)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--project-dir", default="/repo/demo")
    args = parser.parse_args()
    app = MockServerApp(MockOpenCode(project_dir=args.project_dir))
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
