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
- ``mock.files`` — the virtual filesystem for the summary-file contract:
  normalized-absolute path -> content. Every prompt whose text carries the
  summary contract (``Write your summary to `<path>``` ) gets the reply
  WRITTEN to that path (session-directory-relative) — simulating a
  contract-following agent — and the node's poll finds it. Set
  ``mock.write_summaries = False`` to simulate agents that don't write
  (the missing-file escalation tests);
- ``mock.staged`` / ``mock.committed_files`` / ``mock.commits`` — commit
  bookkeeping for ``persist_summaries`` (``git add`` / ``git commit`` /
  ``git log -1 -- <path>`` simulation);
- ``mock.fail_prompts_remaining`` — next N prompts raise (hard-failure tests);
- ``mock.fail_worktree_removal`` — worktree removals fail (cleanup tests);
  ``mock.removed_worktrees`` records what the cleanup deleted;
- ``mock.fail_branch_removal`` — branch removals (``git branch -D`` /
  ``git push --delete``) fail (cleanup tests); ``mock.removed_branches``
  records what the cleanup deleted;
- ``gh.merge_state_script(n, check_index) -> state`` — PR mergeability
  scripting (``"dirty"``/``"clean"``/...) for conflict-loop tests.
"""

from __future__ import annotations

import json
import re

import httpx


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
        # The executable the shell status response names — the client's
        # shell-family fingerprint reads it ("/bin/sh" -> posix). Tests set a
        # powershell.exe path to exercise the Windows-server probe forms.
        self.shell_path = "/bin/sh"
        self.respond = None  # callable(prompt_text, session_id) -> str | None
        self.fail_prompts_remaining = 0
        # -- the summary-file virtual FS (the agent output contract) ----------
        # Normalized ABSOLUTE path (cwd + "/" + worktree-relative path) ->
        # content. The prompt handler WRITES the reply to the contract's path
        # (a contract-following agent); the shell handler answers the poll's
        # probes (wc -c / cat) and the pre-delete (rm -f).
        self.files: dict[str, str] = {}
        # Set False: agents that DON'T write their summary file (the
        # missing-file escalation tests).
        self.write_summaries = True
        # Commit bookkeeping for persist_summaries: staged (git add),
        # committed (git commit / git log -1 -- <path>), and the messages.
        self.staged: set[str] = set()
        self.committed_files: set[str] = set()
        self.commits: list[str] = []
        # Next N SHELL runs raise (the verify/deploy hard-failure tests): the
        # shell endpoints answer 500 like a dead OpenCode server mid-command.
        self.fail_shells_remaining = 0
        # What `git rev-list --count <base>..HEAD` reports (the implement
        # artifact guard): default 1 (the agent committed); tests set 0 to
        # simulate a stalled agent that made no changes.
        self.commit_count = 1
        # Session ids the pipeline interrupted (the stop button's cleanup):
        # tests assert the stopped stage's session(s) got the interrupt.
        self.interrupts: list[str] = []
        self._sid = 0
        self._shid = 0

    # -- virtual filesystem helpers -------------------------------------------

    @staticmethod
    def _abs(cwd: str | None, rel: str) -> str:
        """Normalize (cwd, worktree-relative path) -> the virtual-FS key.

        Separators normalize to slashes; a missing cwd keys the path alone
        (the shell probes always carry the session's worktree as cwd)."""
        base = (cwd or "").replace("\\", "/").rstrip("/")
        rel = (rel or "").replace("\\", "/").lstrip("/")
        return f"{base}/{rel}" if base else rel

    def _simulate_agent_summary(self, text: str, session_id: str, response: str) -> None:
        """A contract-following agent: the summary file named in the prompt's
        contract appears, holding the reply. Prompts without the contract
        (raw ``client.send_prompt`` in tests) write nothing."""
        if not self.write_summaries:
            return
        match = re.search(r"Write your summary to `([^`]+)`", text or "")
        directory = (self.sessions.get(session_id) or {}).get("directory")
        if match and directory:
            self.files[self._abs(directory, match.group(1))] = response

    # -- default scripted behavior ------------------------------------------

    def default_respond(self, text: str, session_id: str) -> str:
        # The conflict-resolution prompt is NEW information in the pr session
        # (its first prompt is the PR template) — check it before stage
        # resolution. Round 2+ prompts elsewhere are CONTINUE continuations
        # (no template markers) — resolve the stage from the session's FIRST
        # prompt instead.
        if "merge conflicts" in text:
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
        # -- summary-file probes (the agent output contract) ------------------
        # The poll's size probe / read-back and the pre-send delete, in BOTH
        # shell families. The family-aware size probes ALWAYS exit 0 with
        # either the byte size or the MISSING sentinel (a non-zero exit means
        # the PROBE broke — the real Windows server answered `wc -c < f` with
        # a PowerShell parse error, which used to read as "file not there"
        # forever). The bare POSIX forms below keep the legacy semantics (a
        # missing file exits 1, like the real `wc -c < missing` / `cat missing`).
        m = re.fullmatch(
            r'if \[ -f "([^"]+)" \]; then wc -c < "\1"; else echo MISSING; fi', cmd
        )
        if m:
            content = self.files.get(self._abs(cwd, m.group(1)))
            return (0, f"{len(content)}\n") if content is not None else (0, "MISSING\n")
        m = re.fullmatch(
            r"if \(Test-Path -LiteralPath '(.+)'\) "
            r"\{ \(Get-Item -LiteralPath '\1'\)\.Length \} "
            r"else \{ 'MISSING' \}",
            cmd,
        )
        if m:
            content = self.files.get(self._abs(cwd, m.group(1).replace("''", "'")))
            return (0, f"{len(content)}\n") if content is not None else (0, "MISSING\n")
        m = re.fullmatch(
            r"\[Console\]::OutputEncoding=\[Text\.Encoding\]::UTF8; "
            r"Get-Content -LiteralPath '(.+)' -Raw -Encoding UTF8",
            cmd,
        )
        if m:
            content = self.files.get(self._abs(cwd, m.group(1).replace("''", "'")))
            return (0, content) if content is not None else (1, "")
        m = re.fullmatch(
            r"Remove-Item -LiteralPath '(.+)' -Force -ErrorAction SilentlyContinue",
            cmd,
        )
        if m:
            self.files.pop(self._abs(cwd, m.group(1).replace("''", "'")), None)
            return (0, "")
        if cmd == "echo pab-shell-fingerprint":
            # The shell-family fingerprint (the ONLY echo the pipeline issues —
            # a generic `echo` handler would swallow the catch-all's "ok" that
            # unmatched commands (like DEPLOY_PLACEHOLDER) rely on).
            return (0, "pab-shell-fingerprint\n")
        m = re.fullmatch(r'wc -c < "([^"]+)"', cmd)
        if m:
            content = self.files.get(self._abs(cwd, m.group(1)))
            return (0, str(len(content))) if content is not None else (1, "")
        m = re.fullmatch(r'cat "([^"]+)"', cmd)
        if m:
            content = self.files.get(self._abs(cwd, m.group(1)))
            return (0, content) if content is not None else (1, "")
        m = re.fullmatch(r'rm -f "([^"]+)"', cmd)
        if m:
            self.files.pop(self._abs(cwd, m.group(1)), None)
            return (0, "")
        # -- commit bookkeeping (persist_summaries) ---------------------------
        if cmd.startswith("git add -- "):
            for path in re.findall(r'"([^"]+)"', cmd):
                self.staged.add(self._abs(cwd, path))
            return (0, "")
        m = re.fullmatch(r'git commit -m "([^"]*)"', cmd)
        if m:
            self.committed_files |= self.staged
            self.staged = set()
            self.commits.append(m.group(1))
            return (0, "")
        m = re.fullmatch(r'git log -1 --format=%H -- "([^"]+)"', cmd)
        if m:
            # Committed -> the sha; uncommitted -> exit 0 with NO output (the
            # real git shape persist_summaries checks).
            if self._abs(cwd, m.group(1)) in self.committed_files:
                return (0, "0" * 40)
            return (0, "")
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
            # one-shot URL pushes carry HEAD:refs/heads/<branch>; the legacy
            # `git push -u origin <branch>` form is handled too.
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
            return (0, str(self.commit_count))
        return (0, "ok")

    # -- HTTP handling ---------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        try:
            body = json.loads(request.content) if request.content else {}
        except json.JSONDecodeError:
            body = {}

        # sessions
        if method == "POST" and path == "/api/session":
            self._sid += 1
            sid = f"ses_mock_{self._sid}"
            location = body.get("location") or {}
            self.sessions[sid] = {
                "prompts": [],
                "responses": [],
                "env": {},
                "directory": location.get("directory"),
                "model": body.get("model"),  # Model.Ref or None (server default)
            }
            return self._json({"data": {"id": sid, "projectID": self.project_id}})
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
            # The contract-following agent writes its summary file (the node's
            # poll finds it); see the module docstring.
            self._simulate_agent_summary(text, sid, response)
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
                        # The real status response names the shell executable —
                        # the client's shell_family() fingerprint reads it.
                        "shell": self.shell_path,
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
        self.merge_state_script = None  # callable(n, check_index) -> state | None
        self.merge_check_counts: dict[int, int] = {}
        self.repo_calls: list[str] = []  # repos hit by requests (per-call repo)
        self.create_calls: list[dict] = []  # bodies of POST /pulls (create assertions)

    def add_pull(self, number: int, head: str, *, state: str = "clean") -> dict:
        pull = {
            "number": number,
            "head": head,
            "html_url": f"https://github.com/octo/repo/pull/{number}",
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


# -- services wiring -----------------------------------------------------------------


def mock_services(
    project_dir: str = "/repo/demo",
    workspace: str = "/repo",
    github: bool = True,
):
    """PipelineServices wired to mock transports (all roles -> one mock server).

    The mock project is ``project_dir`` (inside ``workspace``) so
    ``ensure_worktree`` finds it; seed ``gh`` with a pull whose head matches
    the issue branch for PR/merge flows.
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
    )
    return services, mock, gh