"""Mock OpenCode server + GitHub API for deterministic tests.

httpx.MockTransport intercepts at the transport level: the real client code
(URL building, auth headers, JSON envelopes) runs, but no real server or
agent is needed. Script the behavior via the hooks:

- ``mock.respond(prompt, session_id) -> str`` — agent replies (default:
  sensible per-stage answers);
- ``mock.shell_handler(command, cwd) -> (exit, output)`` — shell commands
  (default: git-aware simulator); the session-scoped shell route
  (``POST /api/session/{id}/shell``, what the verify/deploy stages run) goes
  through the SAME handler and records the shell message in
  ``mock.shell_messages`` (shells also land in ``mock.shells``, tagged with
  their ``session``);
- ``mock.fail_prompts_remaining`` — next N prompts raise (hard-failure tests);
- ``mock.fail_worktree_removal`` — worktree removals fail (cleanup tests);
  ``mock.removed_worktrees`` records what the cleanup deleted;
- ``mock.fail_branch_removal`` — branch removals (``git branch -D`` /
  ``git push --delete``) fail (cleanup tests); ``mock.removed_branches``
  records what the cleanup deleted;
- ``mock.unusable_models`` (+ ``mock.set_unusable(...)``) — the
  availability probe (``POST /api/experimental/generate/text``) fails for
  these "provider/id" models (temporarily unavailable); ``mock.model_probes``
  records every probe's model body (which models were probed — the gating);
- ``mock.running_sessions`` (+ ``mock.mark_running(sid)``) — the in-use probe
  (``GET /api/session/active``) reports these sessions as running (inject
  their record with a ``model`` via ``mock.sessions[sid]`` so the resolver
  can attribute the model);
- ``mock.requests`` — every request handled, IN ORDER, as ``"METHOD
  host/path"`` (the host shows which role's server it landed on —
  ``mock-dev`` / ``mock-test`` / ``mock-production``);
- ``mock.models`` (+ ``mock.set_models(...)``) — the REGISTERED models
  ``GET /api/model`` lists (the Settings page's checkbox source via the
  dashboard proxy; empty by default, tests script the curated set);
- ``gh.merge_state_script(n, check_index) -> state`` — PR mergeability
  scripting (``"dirty"``/``"clean"``/...) for conflict-loop tests.

The SIGNAL BUS (``SignalBus``) simulates the pipeline MCP server: when the
mocked agent answers a prompt, it "calls its stage tool" — the report lands
as a store signal item (the registry entry ``run_stage_agent`` wrote before
the send says WHO is reporting and WHAT shape the payload has). The mocked
agent's replies stay the old free-form verdict texts; the bus converts them
to the structured payloads the tools deliver (test-only fidelity to what a
well-behaved agent submits). ``mock_services`` wires the bus to the
services' store — swapping ``services.store`` in a test keeps the simulation
on the swapped store (the bus resolves it per report).
"""

from __future__ import annotations

import json
import re
import threading
from types import SimpleNamespace
from typing import Any

import httpx

from plan_approve_build.mcp_signals import complete_payload, event_channel, poke_message


class MockOpenCode:
    """Scriptable OpenCode server stand-in (one instance can serve all roles)."""

    def __init__(self, project_dir: str = "/repo", project_id: str = "proj-1"):
        self.project_dir = project_dir
        self.project_id = project_id
        self.sessions: dict[str, dict] = {}  # sid -> prompts/responses/env/directory
        self.shells: dict[str, dict] = {}  # shid -> command/cwd/exit/output/session
        # Session shell messages (POST /api/session/{sid}/shell): message id ->
        # the shell message the real API exposes via the session's history.
        self.shell_messages: dict[str, dict] = {}
        # Prompt messages (POST /api/session/{sid}/prompt with a client-chosen
        # id): message id -> the user message. The send is IDEMPOTENT on the
        # id (the real API's contract the crash-recovery path relies on):
        # re-sending the same id returns the original message instead of
        # queueing a second prompt.
        self.prompt_messages: dict[str, dict] = {}
        self.worktrees: list[str] = []
        self.worktree_branches: dict[str, str | None] = {}
        # The ``name`` the pipeline requested per POST /api/worktree, IN
        # ORDER — the worktree DIRECTORY identity (the branch name with the
        # slash flattened). The mock's own directories stay ``/wt/N`` (the
        # shape the assertions read); this records what was ASKED for, so the
        # flat-name contract is pinnable (a slashed name would nest the
        # directory on the real server).
        self.worktree_names: list[str] = []
        # Worktrees the pipeline removed (DELETE /api/worktree or shell
        # `git worktree remove`) — cleanup-on-terminal assertions read this.
        self.removed_worktrees: list[str] = []
        # Set to make worktree removals fail (best-effort cleanup tests).
        self.fail_worktree_removal = False
        # Branches the pipeline removed (`git branch -D` / `git push --delete`)
        # — cleanup-on-terminal assertions read this.
        self.removed_branches: list[str] = []
        # Set to make branch removals fail (best-effort cleanup tests).
        self.fail_branch_removal = False
        self.branches: set[str] = set()  # existing refs/heads names
        self.remote_branches: set[str] = set()  # refs/remotes/origin names
        self.base_branches = {"main", "master"}
        self.shell_handler = None  # callable(command, cwd) -> (exit, output) | None
        self.respond = None  # callable(prompt_text, session_id) -> str | None
        # The signal-bus hook (mock_services wires the SignalBus): called
        # with (session_id, response_text) once the mocked agent has answered
        # a prompt — the bus resolves the session through the pipeline MCP
        # registry and records the stage's signal.
        self.on_prompt = None
        self.fail_prompts_remaining = 0
        # Next N SHELL runs raise (the verify/deploy hard-failure tests): the
        # shell endpoints answer 500 like a dead OpenCode server mid-command.
        self.fail_shells_remaining = 0
        # What `git rev-list --count <base>..HEAD` reports (the implement
        # artifact guard): default 1 (the agent committed); tests set 0 to
        # simulate a stalled agent that made no changes.
        self.commit_count = 1
        # What `git rev-list --count HEAD..origin/<target>` reports (the merge
        # node's behind-check: how many commits the TARGET has that the issue
        # branch hasn't seen): default 0 (not behind — the happy path merges
        # directly); tests set > 0 to drive the rebase-on-divergence flow.
        self.behind_count = 0
        # `git rebase` scripting: default None (the rebase applies cleanly,
        # exit 0); set True to make the rebase exit 1 with a CONFLICT
        # signature (the pr stage's agent-resolution path).
        self.rebase_conflict = False
        # Force-pushes the pipeline ran (`git push --force-with-lease ...`) —
        # the rebase/reset paths record here for assertions.
        self.force_pushes: list[str] = []
        # What `git rev-parse HEAD` reports (the implement stage's commit
        # link): a deterministic fake HEAD; tests can override per-case.
        self.head_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        # Session ids the pipeline interrupted (the stop button's cleanup):
        # tests assert the stopped stage's session(s) got the interrupt.
        self.interrupts: list[str] = []
        # -- auto-model probe scripting (the resolver's two probes) ----------
        # Scripted "provider/id" strings whose availability probe (the
        # generate/text one-shot) must FAIL — "temporarily unavailable"
        # models (the resolver skips them; a later resolution probes again).
        self.unusable_models: set[str] = set()
        # Every generate/text request's model body recorded ("provider/id"
        # or None) — assertions prove WHICH models were probed (the gating).
        self.model_probes: list[str | None] = []
        # Session ids the in-use probe reports as RUNNING (GET
        # /api/session/active). Inject the session record too
        # (``sessions[sid]`` with a "model") so the resolver can attribute
        # the model to a curated entry.
        self.running_sessions: set[str] = set()
        # Every request handled, IN ORDER, as "METHOD host/path" — the URL
        # HOST is included so tests can assert which role's server a probe
        # landed on (mock-dev vs mock-test vs mock-production) and the
        # in-use-before-availability order.
        self.requests: list[str] = []
        # The REGISTERED models ``GET /api/model`` lists — the Settings page's
        # checkbox list reads them through the dashboard's proxy (the only
        # model-API call in the dashboard). Scriptable via the live server's
        # ``/_mock/models`` control: a list of ``{"providerID", "id",
        # "name"?}`` dicts. Empty by default (the route answers an empty
        # list); tests script the set they curate.
        self.models: list[dict] = []
        self._sid = 0
        self._shid = 0
        # Serializes id allocation: parallel reviewer sessions are created
        # from threads (run_parallel) — two increments must never hand out
        # the same session id.
        self._lock = threading.Lock()

    # -- scripting helpers --------------------------------------------------

    def set_unusable(self, *ids: str) -> None:
        """Script the availability probe to FAIL for these "provider/id"
        models (they answer like a temporarily-unavailable provider — the
        resolver skips them for THIS resolution)."""
        self.unusable_models = set(ids)

    def mark_running(self, session_id: str) -> None:
        """Report the session as RUNNING to the in-use probe (GET
        /api/session/active). Inject its record (``sessions[sid]`` carrying
        a ``model``) first so the resolver can attribute the model."""
        self.running_sessions.add(session_id)

    def set_models(self, *models: dict) -> None:
        """Script the REGISTERED model list (``GET /api/model``): each dict
        carries ``providerID`` + ``id`` (and optionally ``name``). The
        Settings page offers these as checkboxes to curate into the priority
        list — a curated model the server does not list gets pruned there."""
        self.models = [dict(m) for m in models]

    # -- default scripted behavior ------------------------------------------

    def default_respond(self, text: str, session_id: str) -> str:
        # The conflict-resolution prompt is NEW information in the pr session
        # (its first prompt is the PR template) — check it before stage
        # resolution. Round 2+ prompts elsewhere are CONTINUE continuations
        # (no template markers) — resolve the stage from the session's FIRST
        # prompt instead.
        if "merge conflicts" in (text or "").lower():
            return "Resolved the conflicts, tests pass, pushed."
        prompts_seen = self.sessions.get(session_id, {}).get("prompts") or []
        marker = prompts_seen[0] if prompts_seen else text
        if "PLANNING stage" in marker:
            return "1. Read the code.\n2. Make the smallest change.\n3. Verify with make test."
        if "IMPLEMENTATION stage" in marker:
            return "Implemented the change and committed."
        if "READ-ONLY" in marker:
            # Reviewer sessions — the implement-diff reviewer ("READ-ONLY
            # code reviewer") AND the plan reviewer ("READ-ONLY plan
            # reviewer"): both answer with the verdict contract.
            return (
                "VERDICT: clean\n\n"
                "## Reviewed\n"
                "The limiter change end to end — the diff, the touched files, and "
                "the plan's acceptance criteria.\n\n"
                "## Conclusion\n"
                "The diff is small and follows the plan; no issues found."
            )
        if "TESTING stage" in marker:
            return (
                "VERDICT: pass\n\n"
                "## Checked\n"
                "- Booted the system from the branch; the health endpoint "
                "responds at http://localhost:8080.\n"
                "- Integration probes on the changed surfaces pass; logs clean.\n\n"
                "## Conclusion\n"
                "The booted system behaves as the issue promises; no regressions found.\n\n"
                "## Teardown\n"
                "System stopped, port 8080 freed."
            )
        if "PULL REQUEST stage" in marker:
            # The node posts this verbatim as the PR body.
            return (
                "## Plan\n- Add rate limiting to the build endpoint\n\n"
                "## Changes\n- limiter middleware, config flag\n\n"
                "## Evidence\n- CI: passed\n- Review: clean\n- Testing: verified"
            )
        return "done"

    def default_shell(self, command: str, cwd: str | None) -> tuple[int, str]:
        cmd = (command or "").strip()
        if cmd.startswith("git show-ref"):
            ref = cmd.split("refs/")[-1].strip()
            if ref.startswith("heads/"):
                return (0, "") if ref[len("heads/"):] in self.branches else (1, "")
            if ref.startswith("remotes/"):
                name = ref[len("remotes/"):]
                if name.startswith("origin/"):
                    name = name[len("origin/"):]
                return (0, "") if name in self.remote_branches else (1, "")
            return (1, "")
        if cmd.startswith("git rev-parse --is-inside-work-tree"):
            return (0, "true")
        if cmd.startswith("git rev-parse"):
            ref = cmd.split()[-1]
            if ref == "HEAD":
                return (0, self.head_sha)
            if ref.startswith("origin/"):
                name = ref[len("origin/") :]
                known = name in self.base_branches or name in self.remote_branches
                return (0, ref) if known else (1, "")
            return (0, ref) if ref in self.base_branches else (1, "")
        if cmd.startswith("git branch --show-current"):
            return (0, self.worktree_branches.get(cwd) or "HEAD")
        if cmd.startswith("git branch -D"):
            # ``git branch -D <name>`` — delete the local branch. A missing
            # branch exits 1 (like real git); the cleanup helper then counts
            # it as removed via show-ref (idempotency).
            name = cmd.split()[-1]
            if self.fail_branch_removal:
                return (1, f"error: cannot delete branch '{name}' (mock failure)")
            if name not in self.branches:
                return (1, f"error: branch '{name}' not found.")
            self.branches.discard(name)
            self.removed_branches.append(name)
            return (0, "")
        if cmd.startswith("git branch -f"):
            # ``git branch -f <name> <start>`` — force-reset the branch to
            # <start> (the collision self-heal / restart reset). Real git
            # REFUSES when the branch is checked out in a worktree — the
            # lingering-worktree failure the reset path fails loudly on.
            parts = cmd.split()
            if len(parts) >= 4:
                name = parts[3]  # parts[2] is the -f flag, not the branch
                holder = next(
                    (p for p, br in self.worktree_branches.items() if br == name),
                    None,
                )
                if holder is not None:
                    return (
                        1,
                        f"fatal: cannot force update branch '{name}' "
                        f"checked out at '{holder}'",
                    )
                self.branches.add(name)  # present, at the new start
            return (0, "")
        if cmd.startswith("git branch "):
            parts = cmd.split()
            if len(parts) >= 3:
                self.branches.add(parts[2])
            return (0, "")
        if cmd.startswith("git ls-remote --heads"):
            # ``git ls-remote --heads <url> refs/heads/<name>`` — report from
            # the recorded remote branches (empty output = ref not on origin;
            # the cleanup helper reads that as "already gone").
            ref = cmd.split()[-1]
            if ref.startswith("refs/heads/"):
                name = ref[len("refs/heads/") :]
                if name in self.remote_branches:
                    return (0, f"{'0' * 40}\trefs/heads/{name}")
            return (0, "")
        if cmd.startswith("git push"):
            # record what landed on origin (the test stage fetches it back):
            # the provisioning publishes carry <branch>:refs/heads/<branch>;
            # the `git push -u origin <branch>` form is handled too.
            if "--force-with-lease" in cmd:
                # The rebase/reset paths' history-rewriting push — recorded
                # for assertions (the refspec scan below still lands it).
                self.force_pushes.append(cmd)
            if "--delete" in cmd:
                # ``git push <url> --delete refs/heads/<name>`` — delete the
                # remote branch (a missing one exits 1, like real git).
                name = cmd.split()[-1]
                if name.startswith("refs/heads/"):
                    name = name[len("refs/heads/") :]
                if self.fail_branch_removal:
                    return (1, f"error: could not delete '{name}' (mock failure)")
                if name not in self.remote_branches:
                    return (1, "error: remote ref does not exist")
                self.remote_branches.discard(name)
                self.removed_branches.append(name)
                return (0, "")
            tokens = cmd.split()
            for tok in tokens:
                if "refs/heads/" in tok:
                    self.remote_branches.add(tok.split("refs/heads/")[-1])
                    break
            else:
                if "origin" in tokens:
                    idx = tokens.index("origin")
                    if idx + 1 < len(tokens) and not tokens[idx + 1].startswith("-"):
                        self.remote_branches.add(tokens[idx + 1])
            return (0, "")
        if cmd.startswith("git worktree add"):
            # ``git worktree add <path> <branch>`` checks the branch out at
            # <path> — record it (the checkout postcondition verifies it).
            parts = cmd.split()
            if len(parts) >= 5 and cwd is not None:
                target = parts[3].strip('"')
                self.worktree_branches[target] = parts[4].strip('"')
            return (0, "")
        if cmd.startswith("git worktree remove"):
            if self.fail_worktree_removal:
                return (1, "fatal: cannot remove worktree (mock failure)")
            # ``git worktree remove [--force] <path>`` — forget the worktree.
            path: str | None = None
            if '"' in cmd:
                path = cmd.rsplit('"', 2)[-2].strip()
            else:
                parts = cmd.split()
                if len(parts) >= 3 and not parts[-1].startswith("-"):
                    path = parts[-1]
            if path:
                self.worktree_branches.pop(path, None)
                self.removed_worktrees.append(path)
            return (0, "")
        if cmd.startswith("git worktree list"):
            # Porcelain listing: the main checkout plus every recorded
            # worktree (what `_shell_worktree`'s reuse check and the cleanup
            # helper's idempotency check parse).
            paths = [self.project_dir] + [
                d for d in self.worktree_branches if d != self.project_dir
            ]
            lines: list[str] = []
            for path in paths:
                br = self.worktree_branches.get(path)
                lines.append(f"worktree {path}")
                lines.append("HEAD " + "0" * 40)
                lines.append(f"branch refs/heads/{br}" if br else "detached")
                lines.append("")
            return (0, "\n".join(lines))
        if cmd.startswith("git checkout"):
            parts = cmd.split()
            if len(parts) >= 3 and cwd is not None:
                self.worktree_branches[cwd] = parts[-1]
            return (0, "")
        if cmd.startswith(("git fetch", "git merge")):
            return (0, "")
        if cmd.startswith("git diff"):
            return (0, "diff --git a/src/demoapp/app.py b/src/demoapp/app.py\n+rate limiting")
        if cmd.startswith("git rev-list --count"):
            # Two shapes: the implement artifact guard (`<base>..HEAD` ->
            # commit_count) and the merge node's behind-check (`HEAD..origin/
            # <target>` -> behind_count).
            arg = cmd.split()[-1]
            if arg.startswith("HEAD.."):
                return (0, str(self.behind_count))
            return (0, str(self.commit_count))
        if cmd.startswith("git rebase"):
            # `git rebase origin/<ref>` (the pr stage's divergence flow):
            # clean by default; scripted CONFLICT when rebase_conflict is set.
            # `git rebase --abort` always succeeds (the worktree returns to
            # its pre-rebase state).
            if cmd.endswith("--abort"):
                return (0, "")
            if self.rebase_conflict:
                return (
                    1,
                    "CONFLICT (content): Merge conflict in src/demoapp/app.py\n"
                    "error: could not apply 1a2b3c4... some change\n"
                    "Resolve all conflicts manually, mark them with git add/rm "
                    "git -c core.editor=true rebase --continue",
                )
            return (0, "Successfully rebased and updated refs/heads/issue-branch.")
        return (0, "ok")

    # -- HTTP handling ---------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        # Every request, in order, with its HOST — the auto-model tests
        # assert which role's server a probe landed on + probe ordering.
        self.requests.append(f"{method} {request.url.host}{path}")
        try:
            body = json.loads(request.content) if request.content else {}
        except json.JSONDecodeError:
            body = {}

        # sessions
        if method == "POST" and path == "/api/session":
            with self._lock:
                self._sid += 1
                sid = f"ses_mock_{self._sid}"
            location = body.get("location") or {}
            self.sessions[sid] = {
                "prompts": [],
                "responses": [],
                "env": {},
                "directory": location.get("directory"),
                "model": body.get("model"),  # Model.Ref or None (server default)
                # The pipeline's stage identity (run_stage_agent puts
                # pipeline_stage/session_key/thread_id/kind there) — the
                # signal bus resolves reports through the registry, the
                # metadata is what the real OpenCode UI would show.
                "metadata": body.get("metadata") or {},
            }
            return self._json({"data": {"id": sid, "projectID": self.project_id}})
        # The in-use probe: the sessions whose agent is running right now.
        # CRITICAL ordering: this MUST be checked BEFORE the
        # /api/session/{id} GET route below — "active" would otherwise be
        # captured as a session id and answer 404.
        if method == "GET" and path == "/api/session/active":
            return self._json(
                {
                    "data": {
                        sid: {"type": "running"}
                        for sid in sorted(self.running_sessions)
                    }
                }
            )
        m = re.fullmatch(r"/api/session/([^/]+)", path)
        if m and method == "GET":
            sess = self.sessions.get(m.group(1))
            if sess is None:
                return self._json({"error": "session not found"}, 404)
            # The real API carries the model pinned at creation; the pipeline
            # reconciles it against the resolved model before resuming.
            return self._json(
                {"data": {"id": m.group(1), "model": sess.get("model")}}
            )
        if m and method == "DELETE":
            self.sessions.pop(m.group(1), None)
            return self._json(None, 204)
        m = re.fullmatch(r"/api/session/([^/]+)/prompt", path)
        if m and method == "POST":
            sid = m.group(1)
            sess = self.sessions.setdefault(
                sid, {"prompts": [], "responses": [], "env": {}}
            )
            # Generated ids are GLOBALLY unique (like the real API's): the
            # dedup below is keyed on the id alone, so two sessions' default
            # ids must never collide.
            message_id = body.get("id") or f"msg_u{len(self.prompt_messages) + 1}"
            # Idempotent send (the real API's contract): re-sending the SAME
            # client-chosen id returns the original message instead of
            # queueing a second prompt — a crash re-run must not double-send.
            existing = self.prompt_messages.get(message_id)
            if existing is not None:
                return self._json({"data": existing})
            if self.fail_prompts_remaining > 0:
                self.fail_prompts_remaining -= 1
                raise RuntimeError("agent exploded (mock failure)")
            text = body.get("text", "")
            sess["prompts"].append(text)
            response = self.respond(text, sid) if self.respond else self.default_respond(text, sid)
            sess["responses"].append(response)
            # The mocked agent "reports through MCP": the signal bus converts
            # the reply into the stage's signal item (a no-op for sessions the
            # pipeline never registered — stray agents cannot signal).
            if self.on_prompt is not None:
                self.on_prompt(sid, response)
            message = {
                "id": message_id,
                "session": sid,
                "type": "user",
                "payload": {"text": text},
            }
            self.prompt_messages[message_id] = message
            return self._json({"data": message})
        m = re.fullmatch(r"/api/experimental/session/([^/]+)/wait", path)
        if m and method == "POST":
            return self._json({})
        # The availability probe: stateless one-shot generation. The model
        # body is RECORDED (which models were probed — proves the gating:
        # probe only when there is a real choice); a scripted-unusable model
        # answers like the real API's ProviderRequestError (502 —
        # "temporarily unavailable"). No model ref in the body = the server
        # default — the resolver never probes that way; the route just
        # answers with the default text.
        if method == "POST" and path == "/api/experimental/generate/text":
            model = body.get("model")
            ref: str | None = None
            if isinstance(model, dict):
                provider = model.get("providerID") or model.get("provider")
                model_id = model.get("id") or model.get("model")
                if provider and model_id:
                    ref = f"{provider}/{model_id}"
            elif isinstance(model, str) and model.strip():
                ref = model.strip()
            self.model_probes.append(ref)
            if ref and ref in self.unusable_models:
                return self._json({"error": "provider request failed"}, 502)
            return self._json({"data": {"text": "pong"}})
        m = re.fullmatch(r"/api/session/([^/]+)/message/([^/]+)", path)
        if m and method == "GET":
            # One message by id — the shell stages read their session shell's
            # result (exit + shellID) back this way; the crash-recovery path
            # checks a PROMPT message the same way (did the send land?).
            message = self.shell_messages.get(m.group(2)) or self.prompt_messages.get(
                m.group(2)
            )
            if message is None:
                return self._json({"error": "message not found"}, 404)
            return self._json({"data": message})
        m = re.fullmatch(r"/api/session/([^/]+)/message", path)
        if m and method == "GET":
            sess = self.sessions.get(m.group(1), {"prompts": [], "responses": []})
            messages = [{"id": "msg_idle", "type": "idle", "outcome": "succeeded"}]
            if sess.get("responses"):
                messages.append(
                    {
                        "id": "msg_a1",
                        "type": "assistant",
                        "content": [{"type": "text", "text": sess["responses"][-1]}],
                    }
                )
            for i, prompt in enumerate(sess.get("prompts", [])):
                messages.append({"id": f"msg_u{i}", "type": "user", "text": prompt})
            # The session's shell messages (what the shell stages ran) are
            # part of the history too — the stop path scans it for RUNNING
            # shells to kill (the real API lists them alongside the rest).
            sid = m.group(1)
            messages.extend(
                msg
                for msg in self.shell_messages.values()
                if msg.get("session") == sid
            )
            return self._json({"data": messages})
        m = re.fullmatch(r"/api/session/([^/]+)/environment", path)
        if m and method == "PUT":
            self.sessions.setdefault(
                m.group(1), {"prompts": [], "responses": [], "env": {}}
            )["env"] = body.get("variables", {})
            return self._json({})
        m = re.fullmatch(r"/api/session/([^/]+)/interrupt", path)
        if m and method == "POST":
            self.interrupts.append(m.group(1))
            return self._json({})
        m = re.fullmatch(r"/api/session/([^/]+)/shell", path)
        if m and method == "POST":
            # Session-scoped shell (the CI verify / deploy stages run HERE so
            # the command shows in the web UI): the real endpoint BLOCKS until
            # the command exits and answers 204 — the run appears as a shell
            # message of the session (the client picks the message id via the
            # body). The command runs in the session's working directory (the
            # body's cwd is ignored by the real API); the mock runs it through
            # the same shell handler as /api/shell, so GET /api/shell/{id}
            # and /output keep working on the result.
            sid = m.group(1)
            command = body.get("command", "")
            # Hard-failure scripting: the shell endpoint dies like an OpenCode
            # server that crashed mid-command (the shell stages' stage_error
            # tests) — the command is NOT recorded.
            if self.fail_shells_remaining > 0:
                self.fail_shells_remaining -= 1
                raise RuntimeError("shell exploded (mock failure)")
            self._shid += 1
            shid = f"sh_mock_{self._shid}"
            message_id = body.get("id") or f"msg_shell_mock_{self._shid}"
            result = self.shell_handler(command, None) if self.shell_handler else None
            if result is None:
                result = self.default_shell(command, None)
            exit_code, output = result
            self.shells[shid] = {
                "command": command,
                "cwd": None,
                "session": sid,
                "exit": exit_code,
                "output": output,
            }
            self.shell_messages[message_id] = {
                "id": message_id,
                "session": sid,
                "type": "shell",
                "shellID": shid,
                "command": command,
                "status": "exited",
                "exit": exit_code,
                "output": {
                    "output": output,
                    "cursor": len(output),
                    "size": len(output),
                    "truncated": False,
                },
            }
            return self._json(None, 204)

        # shell
        if method == "POST" and path == "/api/shell":
            self._shid += 1
            shid = f"sh_mock_{self._shid}"
            command = body.get("command", "")
            cwd = body.get("cwd")
            result = self.shell_handler(command, cwd) if self.shell_handler else None
            if result is None:
                result = self.default_shell(command, cwd)
            exit_code, output = result
            self.shells[shid] = {
                "command": command,
                "cwd": cwd,
                "exit": exit_code,
                "output": output,
            }
            return self._json({"data": {"id": shid, "status": "exited", "exit": exit_code}})
        m = re.fullmatch(r"/api/shell/([^/]+)/output", path)
        if m and method == "GET":
            # Emulate the real API: ~64KB pages, cursor + size fields.
            full = self.shells.get(m.group(1), {}).get("output", "")
            try:
                cursor = int(request.url.params.get("cursor", 0))
            except ValueError:
                cursor = 0
            chunk = full[cursor : cursor + 65536]
            nxt = cursor + len(chunk)
            return self._json(
                {
                    "data": {
                        "output": chunk,
                        "cursor": nxt if nxt < len(full) else None,
                        "size": len(full),
                        "truncated": False,
                    }
                }
            )
        m = re.fullmatch(r"/api/shell/([^/]+)", path)
        if m and method == "GET":
            shell = self.shells.get(m.group(1), {})
            return self._json(
                {
                    "data": {
                        "id": m.group(1),
                        "status": shell.get("status", "exited"),
                        "exit": shell.get("exit", 0),
                    }
                }
            )
        if m and method == "DELETE":
            # Kill a shell (the client's timeout path and the stop path). The
            # real API also kills SESSION shells this way — their message then
            # reads "killed", the shell resource is gone (its output route
            # 404s), and the message carries a "no longer available" note.
            shell = self.shells.get(m.group(1))
            if shell is not None:
                shell["status"] = "killed"
                shell["output"] = "Shell command output is no longer available."
                for msg in self.shell_messages.values():
                    if msg.get("shellID") == m.group(1):
                        msg["status"] = "killed"
                        msg.pop("exit", None)
            return self._json(None, 204)

        # The registered model list (the Settings page's checkbox source, via
        # the dashboard's /api/servers/models proxy). The real API answers its
        # registered set; the mock answers the scripted list (empty by
        # default — ``set_models`` / the live server's ``/_mock/models``).
        if method == "GET" and path == "/api/model":
            return self._json({"data": self.models})

        # projects
        if method == "GET" and path == "/api/project":
            return self._json({"data": [{"id": self.project_id, "canonical": self.project_dir}]})

        # worktrees
        if method == "GET" and path == "/api/worktree":
            dirs = [self.project_dir] + self.worktrees
            return self._json([{"directory": d} for d in dirs])
        if method == "POST" and path == "/api/worktree":
            wt_dir = f"/wt/{len(self.worktrees)}"
            self.worktrees.append(wt_dir)
            self.worktree_branches[wt_dir] = body.get("branch")
            self.worktree_names.append(body.get("name"))
            return self._json({"directory": wt_dir})
        if method == "DELETE" and path == "/api/worktree":
            if self.fail_worktree_removal:
                return self._json({"message": "worktree removal refused (mock failure)"}, 500)
            directory = body.get("directory")
            self.worktrees = [d for d in self.worktrees if d != directory]
            self.worktree_branches.pop(directory, None)
            if directory:
                self.removed_worktrees.append(directory)
            return self._json(None, 204)

        return self._json({"_tag": "NotFound", "message": f"unmocked route: {method} {path}"}, 404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # helpers for assertions -------------------------------------------------

    def session(self, key_or_id: str) -> dict:
        return self.sessions[key_or_id]

    def prompts_for(self, session_id: str) -> list[str]:
        return self.sessions.get(session_id, {}).get("prompts", [])

    @staticmethod
    def _json(payload, status: int = 200) -> httpx.Response:
        if payload is None:
            return httpx.Response(status)
        return httpx.Response(status, json=payload)


class MockGitHub:
    """Scriptable GitHub API stand-in for the release flow (pr + merge nodes)."""

    def __init__(self):
        self.pulls: dict[int, dict] = {}
        self.merged: list[int] = []
        self.closed: list[int] = []  # PATCH state=closed (the cancel cleanup)
        self.merge_state_script = None  # callable(n, check_index) -> state | None
        self.merge_check_counts: dict[int, int] = {}
        self.repo_calls: list[str] = []  # repos hit by requests (per-call repo)
        self.create_calls: list[dict] = []  # bodies of POST /pulls (create assertions)
        # Next N POST /pulls calls fail (5xx — the pr stage's create_pull
        # resume tests): the pipeline wraps the failure with the resume point.
        self.create_fail_remaining = 0
        # Next N PUT /pulls/{n}/merge calls fail (5xx — NOT a conflict: the
        # merge node's hard-failure escalation + router regression test).
        self.merge_fail_remaining = 0

    def add_pull(
        self, number: int, head: str, *, state: str = "clean", repo: str = "repo"
    ) -> dict:
        pull = {
            "number": number,
            "head": head,
            "html_url": f"https://github.com/octo/{repo}/pull/{number}",
            "body": f"PR {number} description: the plan summary, the diff summary, and the evidence.",
            "mergeable": state == "clean",
            "mergeable_state": state,
        }
        self.pulls[number] = pull
        return pull

    def _state(self, number: int, *, check: bool) -> str:
        pull = self.pulls.get(number)
        if self.merge_state_script:
            if check:
                self.merge_check_counts[number] = self.merge_check_counts.get(number, 0) + 1
            return self.merge_state_script(number, self.merge_check_counts.get(number, 0))
        if pull is None:
            return "unknown"
        return pull.get("mergeable_state", "unknown")

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        m_repo = re.match(r"/repos/([^/]+)/([^/]+)(/|$)", path)
        if m_repo:
            self.repo_calls.append(m_repo.group(2))
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls/(\d+)/merge", path)
        if m and method == "PUT":
            number = int(m.group(3))
            if self.merge_fail_remaining > 0:
                # Scripted hard failure (NOT a conflict): the merge node's
                # escalation carries node="merge" + error_class="github" —
                # the router regression test retries the merge node itself.
                self.merge_fail_remaining -= 1
                return self._json({"message": "Internal Server Error"}, 500)
            state = self._state(number, check=False)
            if state == "dirty":
                return self._json({"message": "Merge conflict: the base branch has diverged"}, 405)
            self.merged.append(number)
            # Like GitHub: the PR is now MERGED (a re-run of the merge node
            # must recognize that — the crash-recovery path).
            pull = self.pulls.get(number)
            if pull is not None:
                pull["state"] = "merged"
                pull["merged"] = True
            return self._json({"sha": f"merge{number}", "merged": True})
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls", path)
        if m and method == "POST":
            owner, repo = m.groups()
            req_body = json.loads(request.content) if request.content else {}
            self.create_calls.append(req_body)
            if self.create_fail_remaining > 0:
                # Scripted failure AFTER the agent drafted (the pr stage's
                # create_pull resume test): the pipeline wraps it with the
                # resume point; "continue" retries ONLY the create.
                self.create_fail_remaining -= 1
                return self._json({"message": "Internal Server Error"}, 500)
            number = max(self.pulls, default=0) + 1
            pull = {
                "number": number,
                "head": f"{owner}:{req_body.get('head', '')}",
                "html_url": f"https://github.com/{owner}/{repo}/pull/{number}",
                "body": req_body.get("body", ""),
                "mergeable": True,
                "mergeable_state": "clean",
            }
            self.pulls[number] = pull
            return self._json(pull)
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls/(\d+)", path)
        if m and method == "GET":
            number = int(m.group(3))
            pull = self.pulls.get(number)
            if pull is None:
                return self._json({"message": "Not found"}, 404)
            state = self._state(number, check=True)
            return self._json({**pull, "mergeable": state == "clean", "mergeable_state": state})
        if m and method == "PATCH":
            # Body edit (the pr stage's fix round resubmits the body) and
            # state=closed (the escalation's cancel cleanup — GitHub has no
            # PR delete; closing is the terminal state).
            number = int(m.group(3))
            pull = self.pulls.get(number)
            if pull is None:
                return self._json({"message": "Not found"}, 404)
            req_body = json.loads(request.content) if request.content else {}
            if "body" in req_body:
                pull["body"] = req_body["body"]
            if req_body.get("state") == "closed":
                pull["state"] = "closed"
                self.closed.append(number)
            return self._json(pull)
        if method == "GET" and re.fullmatch(r"/repos/([^/]+)/([^/]+)/pulls", path):
            head = request.url.params.get("head", "")
            # ``state`` filters like GitHub's (unset on a pull = "open").
            state_filter = request.url.params.get("state") or "open"
            matches = [
                p
                for p in self.pulls.values()
                if p.get("head") == head and p.get("state", "open") == state_filter
            ]
            return self._json(matches)
        return self._json({"message": f"unmocked route: {method} {path}"}, 404)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    @staticmethod
    def _json(payload, status: int = 200) -> httpx.Response:
        return httpx.Response(status, json=payload)


# -- the store / signal-bus doubles ------------------------------------------------


class FakeStore:
    """Minimal in-memory stand-in for the Aegra store: the sync API subset the
    nodes use (``put``/``get``/``search``/``delete``) — items keyed
    ``(namespace_tuple, key)``, ``search`` matches a namespace PREFIX.
    ``deleted`` records what ``delete`` removed (assertions)."""

    def __init__(self, items: dict | None = None):
        self.items: dict[tuple[tuple[str, ...], str], Any] = dict(items or {})
        self.deleted: list[tuple[tuple[str, ...], str]] = []

    def put(self, namespace, key, value):
        self.items[(tuple(namespace), key)] = value

    def get(self, namespace, key):
        value = self.items.get((tuple(namespace), key))
        if value is None:
            return None
        return SimpleNamespace(key=key, value=value)

    def search(self, namespace_prefix, limit=10, **_kwargs):
        prefix = tuple(namespace_prefix)
        out = [
            SimpleNamespace(key=key, value=value)
            for (ns, key), value in self.items.items()
            if ns[: len(prefix)] == prefix
        ]
        return out[:limit]

    def delete(self, namespace, key):
        self.deleted.append((tuple(namespace), key))
        self.items.pop((tuple(namespace), key), None)


class FakePubSub:
    """The subscriber half of :class:`FakeRedis`: drains the channel's queued
    pokes (``get_message`` returns the oldest, or ``None`` — the wait loop's
    "window ended" case; no real sockets, no timing, tests drive the loop)."""

    def __init__(self, redis: "FakeRedis"):
        self._redis = redis
        self.channel: str | None = None
        self.closed = False

    def subscribe(self, channel: str) -> None:
        self.channel = channel

    def get_message(self, timeout: float | None = None) -> dict | None:
        queue = self._redis.channels.get(self.channel or "", [])
        if queue:
            return {"type": "message", "channel": self.channel, "data": queue.pop(0)}
        return None

    def close(self) -> None:
        self.closed = True


class FakeRedis:
    """Stand-in for the event-bus Redis client: ``publish`` queues a poke on
    the thread's channel (subscribers drain it via :class:`FakePubSub`);
    ``published`` records every poke for assertions. The real pub/sub drops
    messages published with no subscriber — the wait loop never relies on
    that (it re-reads the store on its own cadence), so the double's simpler
    queueing is faithful enough: a lost poke is modeled by NOT publishing."""

    def __init__(self) -> None:
        self.channels: dict[str, list[Any]] = {}
        self.published: list[tuple[str, Any]] = []

    def publish(self, channel: str, message: Any) -> int:
        self.published.append((channel, message))
        self.channels.setdefault(channel, []).append(message)
        return 1

    def pubsub(self) -> FakePubSub:
        return FakePubSub(self)


# The old text-contract parsing, TEST-ONLY: the mocked agent still answers in
# the free-form verdict texts the tests script; the bus converts them to the
# structured payloads the real MCP tools deliver (the production parsers are
# gone — the tools' schemas ARE the contract now). Safe sides mirror the old
# parser's: an unusable verdict takes the bouncy answer.
_VERDICT_RE = re.compile(r"VERDICT:\s*(clean|findings|pass|fail)", re.IGNORECASE)
_FEEDBACK_RE = re.compile(
    r"^#{1,6}[ \t]*feedback[ \t]*$(.*?)(?=^#{1,6}[ \t]|\Z)",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)


def _feedback_items(section_body: str) -> list[str]:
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


def _verdict_payload(text: str, kind: str, identity: dict) -> dict:
    """The agent's free-form reply -> the structured submit-tool payload for
    ``kind`` ("review" / "test"); other kinds carry the text verbatim."""
    clean_word, findings_word = ("clean", "findings") if kind == "review" else ("pass", "fail")
    match = _VERDICT_RE.search(text or "")
    if not match:
        # Safe side: an unparseable verdict takes the bouncy answer.
        return complete_payload(
            (text or "").strip()[:800],
            verdict=findings_word,
            findings=[f"(verdict missing) {(text or '').strip()[:800]}"],
            **identity,
        )
    verdict = match.group(1).lower()
    rest = (text or "")[match.end() :]
    if verdict == clean_word:
        # Review panel: the report prose (the old summary semantics — the
        # report with the machine-read parts removed). Test panel: the FULL
        # report (the old test_output semantics — the VERDICT line is part
        # of the evidence the later stages see).
        output = rest.strip() if kind == "review" else text
        return complete_payload(output, verdict=verdict, findings=[], **identity)
    section = _FEEDBACK_RE.search(rest)
    if not section:
        return complete_payload(
            (text or "").strip()[:800], verdict=verdict, findings=[(text or "").strip()[:800]], **identity
        )
    items = _feedback_items(section.group(1))
    if kind == "review":
        # The review panel shows the report prose (the old summary semantics:
        # the report with the machine-read parts removed).
        summary = (rest[: section.start()] + "\n" + rest[section.end() :]).strip()
        output = summary
    else:
        # The test panel shows the FULL report (the old test_output semantics).
        output = text
    return complete_payload(
        output, verdict=verdict, findings=items or [(text or "").strip()[:800]], **identity
    )


class SignalBus:
    """Simulates the pipeline MCP server for tests.

    On every mocked agent reply (``mock.on_prompt``), the bus resolves the
    session through the registry ``run_stage_agent`` wrote BEFORE the send
    (the same lookup the real server does — an unregistered session is a
    no-op: stray agents cannot signal) and records the stage's signal item
    where the node polls. The store/namespaces resolve PER REPORT through the
    services, so a test that swaps ``services.store`` keeps the simulation on
    the swapped store.
    """

    def __init__(self, services):
        self._services = services

    def report(self, session_id: str, text: str) -> None:
        services = self._services
        store = getattr(services, "store", None)
        registry_ns = getattr(services, "mcp_registry_ns", None)
        signals_ns = getattr(services, "signals_ns", None)
        if store is None or not registry_ns or not signals_ns:
            return
        # No try/except around the store calls: a store double missing the
        # API FAILS LOUDLY here (a swallowed error would strand the stage in
        # its signal wait — the worst kind of test failure to diagnose). An
        # UNREGISTERED session is the one intentional no-op (stray agents
        # cannot signal — the real server rejects them too).
        item = store.get(tuple(registry_ns), session_id)
        reg = getattr(item, "value", None) if item is not None else None
        if not isinstance(reg, dict):
            return
        thread_id = reg.get("thread_id")
        stage_key = reg.get("stage_key")
        if not thread_id or not stage_key:
            return
        kind = reg.get("kind")
        identity = {
            "session_id": session_id,
            "stage_id": reg.get("stage_id"),
            "stage_key": stage_key,
        }
        if kind in ("review", "test"):
            payload = _verdict_payload(text or "", kind, identity)
        else:
            payload = complete_payload(text or "", **identity)
        store.put(tuple(signals_ns) + (str(thread_id),), str(stage_key), payload)
        # The event-bus poke — the real MCP server's second step: the marker
        # is in the store (the truth); the poke tells a waiting node "look
        # now". Best effort (a lost poke only costs the node its fallback
        # cadence) — and a test that wants the degradation path simply sets
        # ``services.redis = None``.
        redis = getattr(services, "redis", None)
        if redis is not None:
            try:
                redis.publish(
                    event_channel(str(thread_id)),
                    json.dumps(
                        poke_message(str(payload.get("status") or ""), str(stage_key))
                    ),
                )
            except Exception:  # noqa: BLE001 — best effort by contract
                pass


# -- services wiring -----------------------------------------------------------------


def mock_services(
    project_dir: str = "/repo/demo",
    workspace: str = "/repo",
    github: bool = True,
):
    """PipelineServices wired to mock transports (all roles -> one mock server).

    The mock project is ``project_dir`` (inside ``workspace``) so
    ``ensure_worktree`` finds it; seed ``gh`` with a pull whose head matches
    the issue branch for PR/merge flows. The signal bus is wired too: the
    services carry an in-memory store + the session/signal/registry
    namespaces, and every mocked agent reply is converted to the stage's
    signal (see :class:`SignalBus`).
    """
    from plan_approve_build.opencode.client import OpenCodeClient
    from plan_approve_build.opencode.github import GitHubClient
    from plan_approve_build.opencode.servers import ServerInfo, ServerRegistry
    from plan_approve_build.opencode.services import GitHubConfig, PipelineServices

    mock = MockOpenCode(project_dir=project_dir)
    gh = MockGitHub()
    registry = ServerRegistry(
        {
            role: ServerInfo(role=role, url=f"http://mock-{role}", workspace=workspace)
            for role in ("dev", "test", "production")
        }
    )
    services = PipelineServices(
        registry=registry,
        github=GitHubConfig("octo", "token") if github else None,
        client_factory=lambda info: OpenCodeClient(info.url, None, transport=mock.transport()),
        github_factory=lambda cfg: GitHubClient(
            cfg.owner, cfg.token, transport=gh.transport()
        ),
        # The signal bus (agent stages report through it — never optional).
        store=FakeStore(),
        user_id="anonymous",
        sessions_ns=("users", "anonymous", "pipeline", "sessions"),
        signals_ns=("users", "anonymous", "pipeline", "mcp", "signals"),
        mcp_registry_ns=("users", "anonymous", "pipeline", "mcp", "registry"),
        events_ns=("users", "anonymous", "pipeline", "events"),
        # The event bus's wake-up layer (Redis pub/sub double): the bus pokes
        # after every store write, so the waits run event-driven like
        # production. ``None`` -> the pure store-polling degradation path.
        redis=FakeRedis(),
    )
    mock.on_prompt = SignalBus(services).report
    return services, mock, gh