"""Synchronous OpenCode HTTP client (verified against opencode v2.5.0).

Covers the routes the pipeline needs:

- sessions: create (idempotent via client-chosen ``id``), prompt (async agent
  run), wait-until-idle, message history, delete, session-scoped shell (the
  CI verify / deploy stages run their command THROUGH a session so it shows
  in the web UI)
- shell: run a command, poll status, read output
- worktrees: per-issue checkouts (list/create/remove)
- projects: locate the repo on a server (worktree creation needs projectID)
- permissions: list pending requests, reply (orchestrator policy)

Auth is HTTP Basic with the server password (``opencode serve`` prints it at
startup). Every response is unwrapped from the API's ``{data: ...}`` envelope
where one exists; errors raise :class:`OpenCodeError` with the API's message.
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx


class OpenCodeError(RuntimeError):
    """A non-2xx response from the OpenCode API (status + message preserved)."""

    def __init__(self, status: int, message: str):
        super().__init__(f"opencode API error {status}: {message}")
        self.status = status
        self.message = message


class OpenCodeTimeout(RuntimeError):
    """The server did not finish within the allotted time."""


def parse_model_ref(value: str | dict | None) -> dict | None:
    """Stage-config model option -> OpenCode ``Model.Ref``.

    Accepts ``"provider/model-id"`` (split on the FIRST slash) or an object
    ``{"providerID": ..., "id": ...}``. ``None``/empty -> the server default.
    """
    if not value:
        return None
    if isinstance(value, dict):
        provider = value.get("providerID") or value.get("provider")
        model_id = value.get("id") or value.get("model")
        if not provider or not model_id:
            raise ValueError(f"model ref needs providerID and id: {value!r}")
        ref: dict[str, Any] = {"providerID": provider, "id": model_id}
        if value.get("variant"):
            ref["variant"] = value["variant"]
        return ref
    text = str(value).strip()
    if "/" not in text:
        raise ValueError(f"model must be 'provider/model-id', got: {text!r}")
    provider, _, model_id = text.partition("/")
    return {"providerID": provider.strip(), "id": model_id.strip()}


class OpenCodeClient:
    """Thin sync wrapper over one OpenCode server."""

    def __init__(
        self,
        base_url: str,
        password: str | None = None,
        *,
        username: str = "opencode",
        timeout: float = 30.0,
        wait_timeout: float = 6000.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        auth = httpx.BasicAuth(username, password) if password else None
        self._http = httpx.Client(
            base_url=self.base_url,
            auth=auth,
            timeout=timeout,
            transport=transport,
        )
        self._wait_timeout = wait_timeout
        self._shell_family: str | None = None
        self._shell_path: str = ""

    @property
    def wait_timeout(self) -> float:
        """The client's own wait cap (seconds) — the ceiling an agent stage's
        summary poll falls back to when neither ``work.timeout`` nor the
        services' default timeout resolves."""
        return self._wait_timeout

    # -- low-level ---------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict | None = None,
        timeout: float | None = None,
    ) -> Any:
        try:
            response = self._http.request(
                method, path, json=json, params=params, timeout=timeout
            )
        except httpx.TimeoutException as exc:
            raise OpenCodeTimeout(f"{method} {path} timed out") from exc
        except httpx.HTTPError as exc:
            raise OpenCodeError(0, f"{method} {path} failed: {exc}") from exc
        if response.status_code >= 400:
            try:
                body = response.json()
                message = body.get("message") or str(body)
            except Exception:  # noqa: BLE001 - non-JSON error body
                message = response.text[:300]
            raise OpenCodeError(response.status_code, message)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    @staticmethod
    def _unwrap(payload: Any) -> Any:
        """The API wraps most listings in ``{data: ...}``; some (worktrees)
        return bare values. Normalize to the payload."""
        if isinstance(payload, dict) and "data" in payload:
            return payload["data"]
        return payload

    def close(self) -> None:
        self._http.close()

    # -- sessions ------------------------------------------------------------

    def create_session(
        self,
        *,
        session_id: str | None = None,
        title: str | None = None,
        agent: str | None = None,
        model: str | dict | None = None,
        directory: str | None = None,
        permissions: list[dict] | None = None,
        metadata: dict | None = None,
    ) -> str:
        body: dict[str, Any] = {}
        if session_id:
            body["id"] = session_id  # idempotent: existing session returned unchanged
        if title:
            body["title"] = title
        if agent:
            body["agent"] = agent
        model_ref = parse_model_ref(model)
        if model_ref:
            body["model"] = model_ref
        if directory:
            body["location"] = {"directory": directory}
        if permissions:
            body["permissions"] = permissions
        if metadata:
            body["metadata"] = metadata
        result = self._request("POST", "/api/session", json=body)
        return self._unwrap(result)["id"]

    def get_session(self, session_id: str) -> dict:
        """The session object (carries ``model`` — the model pinned at
        creation; OpenCode ignores later model patches)."""
        result = self._request("GET", f"/api/session/{session_id}")
        return self._unwrap(result) or {}

    def delete_session(self, session_id: str) -> None:
        self._request("DELETE", f"/api/session/{session_id}")

    def send_prompt(self, session_id: str, text: str, *, message_id: str | None = None) -> dict:
        """Send a prompt and start the agent run (async — poll/wait for idle).

        ``message_id`` makes the send idempotent: re-sending the same id (a
        node re-run after a crash) returns the original message instead of
        queueing a second one.
        """
        body: dict[str, Any] = {"text": text}
        if message_id:
            body["id"] = message_id
        result = self._request("POST", f"/api/session/{session_id}/prompt", json=body)
        return self._unwrap(result) or {}

    def wait_until_idle(self, session_id: str, *, timeout: float | None = None) -> None:
        """Block until the session's agent stops running (empty response).

        Experimental endpoint — returns at once when already idle.
        """
        self._request(
            "POST",
            f"/api/experimental/session/{session_id}/wait",
            json={},
            timeout=timeout or self._wait_timeout,
        )

    def get_messages(self, session_id: str) -> list[dict]:
        result = self._request("GET", f"/api/session/{session_id}/message")
        return self._unwrap(result) or []

    def get_final_text(self, session_id: str) -> tuple[str, str | None]:
        """Return ``(assistant_text, idle_outcome)`` for the latest run.

        Messages come newest-first. The trailing ``idle`` message carries the
        run outcome ("succeeded"/...); the latest ``assistant`` message carries
        the text parts. Raises when the session never produced an assistant
        reply.
        """
        messages = self.get_messages(session_id)
        outcome: str | None = None
        text_parts: list[str] = []
        for message in messages:
            kind = message.get("type")
            if kind == "idle" and outcome is None:
                outcome = message.get("outcome")
            elif kind == "assistant" and not text_parts:
                for part in message.get("content") or []:
                    if part.get("type") == "text" and part.get("text"):
                        text_parts.append(part["text"])
        if not text_parts:
            raise OpenCodeError(0, f"session {session_id} produced no assistant text")
        return "\n".join(text_parts), outcome

    def interrupt_session(self, session_id: str) -> None:
        self._request("POST", f"/api/session/{session_id}/interrupt", json={})

    def set_session_environment(self, session_id: str, variables: dict[str, str]) -> None:
        """Replace the process environment used by this session's shell
        commands — how the GitHub token reaches the PR agent without ever
        appearing in prompt text or session history."""
        self._request("PUT", f"/api/session/{session_id}/environment", json={"variables": variables})

    # -- shell -----------------------------------------------------------------

    def shell_family(self) -> str:
        """The shell family this server executes commands in: ``"powershell"``
        or ``"posix"`` — fingerprinted ONCE per client and cached.

        The summary-file contract's probes (size / read-back / pre-delete) are
        shell-family specific: the two families disagree on syntax (``wc -c < f``
        is a PARSE ERROR in PowerShell; ``rm -f`` is an ambiguous parameter
        there — ``-f`` matches both -Force and -Filter), and a probe that fails
        for the wrong reason must never masquerade as "file not there". The
        fingerprint is a trivial ``echo`` whose shell STATUS response names the
        executable (verified against v2.5.0). Servers that report no shell
        (mocks, older versions) are POSIX — the universal default.

        COVERAGE: the posix bucket IS the Unix story (sh, bash, zsh, dash —
        every probe is POSIX-standard) and Windows' Git Bash (third in
        OpenCode v2's Windows discovery chain: pwsh → Windows PowerShell →
        Git Bash → cmd.exe); with the powershell bucket (5.1 AND 7) those
        cover every shell OpenCode finds on Windows EXCEPT its last-resort
        cmd.exe. cmd.exe (or a $SHELL of fish/csh) is deliberately NOT a
        third family: the probes fail there, every failure counts toward the
        cap, and the escalation names the executable (:attr:`shell_path`) —
        a loud, immediately diagnosable boundary instead of silent polling.
        (OpenCode's own cmd path mangles quoted arguments — e.g.
        anomalyco/opencode#64573 — so cmd is doubly unsuitable for probes.)

        A failed fingerprint is NOT cached (the next call retries): a transient
        blip must not pin a wrong family for the client's lifetime."""
        if self._shell_family is None:
            try:
                shell_id = self.run_shell("echo pab-shell-fingerprint")
                status: dict[str, Any] = {}
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    status = self.shell_status(shell_id)
                    if status.get("status") in ("exited", "killed"):
                        break
                    time.sleep(0.05)
                raw = str(status.get("shell") or "")
                path = raw.lower()
            except Exception:  # noqa: BLE001 — unreachable: don't cache a guess
                return "posix"
            self._shell_path = raw
            self._shell_family = (
                "powershell" if ("powershell" in path or "pwsh" in path) else "posix"
            )
        return self._shell_family

    @property
    def shell_path(self) -> str:
        """The executable the shell-family fingerprint saw (``""`` when
        unknown or the fingerprint failed) — escalation diagnostics name it so
        a misclassified shell (cmd.exe, fish) is obvious at a glance."""
        return self._shell_path

    def run_shell(self, command: str, *, cwd: str | None = None, timeout: int | None = None) -> str:
        """Start a shell command; returns the shell id (status: running)."""
        body: dict[str, Any] = {"command": command}
        if cwd:
            body["cwd"] = cwd
        if timeout:
            body["timeout"] = timeout
        result = self._request("POST", "/api/shell", json=body)
        return self._unwrap(result)["id"]

    def shell_status(self, shell_id: str) -> dict:
        result = self._request("GET", f"/api/shell/{shell_id}")
        return self._unwrap(result) or {}

    def shell_output(
        self,
        shell_id: str,
        *,
        cursor: int | None = None,
        location: str | None = None,
    ) -> tuple[str, int | None, int]:
        """One page of a shell's output: ``(text, next_cursor, total_size)``.

        The API returns at most ~64KB per call and keeps the FULL output in
        the (exited) shell: ``next_cursor`` is the position to request next
        (None when exhausted), ``total_size`` the complete output length.
        Older/mock servers without pagination simply return no cursor.

        ``location`` scopes the lookup to a directory — shell resources live
        under the location they were created in (a SESSION shell's lives in
        its session's working directory); omit it for the server's default
        location (what location-scoped ``POST /api/shell`` shells use).
        """
        path = f"/api/shell/{shell_id}/output"
        query: list[str] = []
        if cursor is not None:
            query.append(f"cursor={cursor}")
        if location:
            query.append(f"location[directory]={quote(location, safe='')}")
        if query:
            path += "?" + "&".join(query)
        result = self._request("GET", path)
        data = self._unwrap(result) or {}
        nxt = data.get("cursor")
        return (
            data.get("output", ""),
            nxt if isinstance(nxt, int) else None,
            int(data.get("size") or 0),
        )

    # Generous ceiling for output collection — above the store's side-item cap
    # (2MB in nodes/agents.py) so the store's "truncated" marker stays the
    # authoritative one for pathological logs.
    SHELL_OUTPUT_COLLECT_CAP = 4_000_000

    def shell_output_full(
        self,
        shell_id: str,
        cap: int = SHELL_OUTPUT_COLLECT_CAP,
        *,
        location: str | None = None,
    ) -> str:
        """The shell's COMPLETE output, following cursor pages (~64KB each).

        Stops at ``cap`` characters — bounded memory for runaway logs; the
        store-side cap below then marks the overflow. ``location`` scopes the
        lookup as in :meth:`shell_output` (session shells live in their
        session's working directory).
        """
        parts: list[str] = []
        total = 0
        cursor: int | None = None
        while True:
            text, nxt, size = self.shell_output(shell_id, cursor=cursor, location=location)
            parts.append(text)
            total += len(text)
            if (
                not text
                or nxt is None
                or nxt <= (cursor or 0)  # cursor not advancing: stop, never loop forever
                or total >= size  # everything the shell holds is in
                or total >= cap
            ):
                break
            cursor = nxt
        return "".join(parts)[:cap]

    def run_shell_command(
        self,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float = 900.0,
        poll_interval: float = 0.5,
    ) -> tuple[int, str]:
        """Run a command to completion; returns ``(exit_code, output)``.

        Raises :class:`OpenCodeTimeout` when the command outlives ``timeout``
        (the shell is then interrupted).
        """
        shell_id = self.run_shell(command, cwd=cwd)
        deadline = time.monotonic() + timeout
        while True:
            status = self.shell_status(shell_id)
            if status.get("status") == "exited":
                # The API caps each output page at ~64KB — collect the full
                # output via cursor pages (bounded by SHELL_OUTPUT_COLLECT_CAP).
                return int(status.get("exit", 0)), self.shell_output_full(shell_id)
            if time.monotonic() > deadline:
                self._request("DELETE", f"/api/shell/{shell_id}")
                raise OpenCodeTimeout(f"shell command timed out after {timeout:g}s: {command}")
            time.sleep(poll_interval)

    # Margin on the session shell's REQUEST timeout: the POST blocks until the
    # command exits (the request timeout IS the command timeout), so the margin
    # only covers server-side scheduling + the 204 that follows the command.
    SESSION_SHELL_TIMEOUT_MARGIN = 30.0

    def get_message(self, session_id: str, message_id: str) -> dict | None:
        """One message by id; ``None`` when it does not exist (404).

        The shell stages read their command's result back through this route,
        and the crash-recovery path checks a prompt message with it (did the
        send land?). ``None`` means the message was never created — the POST
        that would have created it did not land."""
        try:
            result = self._request(
                "GET", f"/api/session/{session_id}/message/{message_id}"
            )
        except OpenCodeError as exc:
            if exc.status == 404:
                return None
            raise
        return self._unwrap(result) or {}

    def run_session_shell_command(
        self,
        session_id: str,
        command: str,
        *,
        cwd: str | None = None,
        timeout: float = 900.0,
        message_id: str | None = None,
    ) -> tuple[int, str]:
        """Run one shell command IN a session; returns ``(exit_code, output)``.

        The session-scoped route (``POST /api/session/{id}/shell``) executes
        the command in the session's WORKING DIRECTORY (the body takes no cwd
        — create the session with ``directory=``) and BLOCKS until the command
        exits (204, no body); the run shows up in the OpenCode web UI as a
        shell message of the session — that is the point: the CI verify /
        deploy stages get a visible, linkable session without an agent.

        ``message_id`` is the client-chosen shell message id. When given, the
        message is checked FIRST (GET): if it already exists, the command is
        NOT run again — a still-running command is polled to completion and a
        finished one is read back (the crash-recovery path: Aegra's lease
        reaper re-enqueues a run whose worker died mid-command, and the
        command may have completed during the outage). A 404 (the POST that
        would have created the message never landed) falls through to a fresh
        POST under the same id.

        The result is read back from the shell message: the exit code + the
        shell id; the FULL output comes from the shell resource (same cursor
        pagination as :meth:`run_shell_command`). Shell resources live under
        the location they were created in, so ``cwd`` — the session's working
        directory — scopes the output lookup (and the timeout kill); omit it
        for the server's default location.

        Raises :class:`OpenCodeTimeout` when the command outlives ``timeout``
        — the shell is then killed (``DELETE /api/shell/{id}`` also kills a
        session shell) so nothing keeps running. Note: ``interrupt_session``
        does NOT kill a running session shell (verified against v2.5.0) — the
        stop path kills it via :meth:`kill_running_session_shells` instead.
        """
        if message_id:
            existing = self.get_message(session_id, message_id)
            if existing is not None:
                return self._read_shell_message(
                    session_id, message_id, existing, cwd=cwd, timeout=timeout
                )
        message_id = message_id or f"msg_shell_{uuid4().hex}"
        try:
            self._request(
                "POST",
                f"/api/session/{session_id}/shell",
                json={"id": message_id, "command": command},
                timeout=timeout + self.SESSION_SHELL_TIMEOUT_MARGIN,
            )
        except OpenCodeTimeout:
            self._kill_session_shell(session_id, message_id, cwd)
            raise
        message = self._unwrap(
            self._request("GET", f"/api/session/{session_id}/message/{message_id}")
        ) or {}
        return self._read_shell_message(
            session_id, message_id, message, cwd=cwd, timeout=timeout
        )

    def _read_shell_message(
        self,
        session_id: str,
        message_id: str,
        message: dict,
        *,
        cwd: str | None,
        timeout: float,
    ) -> tuple[int, str]:
        """The result a session shell's message carries.

        A message still ``running`` (the recovery path found the command
        mid-flight) is POLLED to completion under the same timeout a fresh
        POST gets — on timeout the shell is killed and
        :class:`OpenCodeTimeout` raised, like the fresh path."""
        shell_id = message.get("shellID")
        status = message.get("status")
        if shell_id and status == "running":
            deadline = time.monotonic() + timeout
            while True:
                time.sleep(0.5)
                message = self.get_message(session_id, message_id) or message
                status = message.get("status")
                shell_id = message.get("shellID") or shell_id
                if status != "running":
                    break
                if time.monotonic() > deadline:
                    self._kill_session_shell(session_id, message_id, cwd)
                    raise OpenCodeTimeout(
                        f"session shell command timed out after {timeout:g}s "
                        f"(message {message_id})"
                    )
        if shell_id and status != "killed":
            return int(message.get("exit") or 0), self.shell_output_full(
                shell_id, location=cwd
            )
        output = (message.get("output") or {}).get("output") or ""
        if status == "killed":
            # Killed (the stop path, or a manual kill): the shell resource is
            # GONE (its output route 404s) — the message carries the note
            # instead. A killed command did not complete: non-zero exit.
            return 1, output
        return int(message.get("exit") or 0), output

    def _kill_session_shell(
        self, session_id: str, message_id: str, cwd: str | None = None
    ) -> None:
        """Best-effort kill of a timed-out session shell: its message carries
        the ``shellID`` even while the command runs, and DELETE kills it (the
        message then reads "killed"; ``cwd`` scopes the lookup like in
        :meth:`shell_output`). A failure here never masks the timeout.
        """
        try:
            message = self._unwrap(
                self._request("GET", f"/api/session/{session_id}/message/{message_id}")
            ) or {}
            shell_id = message.get("shellID")
            if shell_id:
                self._request(
                    "DELETE",
                    f"/api/shell/{shell_id}"
                    + (
                        f"?location[directory]={quote(cwd, safe='')}"
                        if cwd
                        else ""
                    ),
                )
        except Exception:  # noqa: BLE001 — best effort; the timeout still raises
            pass

    def kill_running_session_shells(self, session_id: str) -> int:
        """Kill the session's RUNNING shell commands; returns how many died.

        ``interrupt_session`` stops agent runs but NOT a session shell's
        process (verified against v2.5.0), so the stop path needs this: the
        session's history carries every shell message; a ``running`` one's
        ``shellID`` goes to ``DELETE /api/shell/{id}`` (location-scoped to
        the session's working directory, like :meth:`shell_output`), which
        kills it — the message then reads "killed". Best-effort PER shell (one
        failure never masks the rest); raises only when the session itself is
        unreachable, so the caller can use that to try the next server role.
        """
        sess = self._unwrap(self._request("GET", f"/api/session/{session_id}")) or {}
        directory = str((sess.get("location") or {}).get("directory") or "")
        location = f"?location[directory]={quote(directory, safe='')}" if directory else ""
        killed = 0
        for message in self.get_messages(session_id):
            if message.get("type") != "shell" or message.get("status") != "running":
                continue
            shell_id = message.get("shellID")
            if not shell_id:
                continue
            try:
                self._request("DELETE", f"/api/shell/{shell_id}{location}")
                killed += 1
            except OpenCodeError:
                pass  # best effort per shell — keep killing the rest
        return killed

    def delete_shell(self, shell_id: str) -> None:
        self._request("DELETE", f"/api/shell/{shell_id}")

    # -- worktrees ---------------------------------------------------------------

    def list_worktrees(self, project_id: str) -> list[str]:
        result = self._request("GET", "/api/worktree", params={"projectID": project_id})
        items = self._unwrap(result) or []
        return [item["directory"] for item in items if isinstance(item, dict) and item.get("directory")]

    def create_worktree(self, project_id: str, *, branch: str | None = None, name: str | None = None) -> str:
        """Create a worktree for the project; returns its directory.

        ``branch`` must name an EXISTING ref (create the branch first, e.g.
        via :meth:`run_shell_command`); without it the worktree lands on a
        detached HEAD. ``name`` names the worktree directory.
        """
        body: dict[str, Any] = {"projectID": project_id}
        if branch:
            body["branch"] = branch
        if name:
            body["name"] = name
        result = self._request("POST", "/api/worktree", json=body)
        payload = self._unwrap(result)
        if isinstance(payload, dict) and payload.get("directory"):
            return payload["directory"]
        raise OpenCodeError(0, f"worktree create returned no directory: {payload!r}")

    def remove_worktree(self, project_id: str, directory: str, *, force: bool = False) -> None:
        self._request(
            "DELETE", "/api/worktree", json={"projectID": project_id, "directory": directory, "force": force}
        )

    # -- projects ------------------------------------------------------------------

    def list_projects(self) -> list[dict]:
        result = self._request("GET", "/api/project")
        return self._unwrap(result) or []

    def find_project(self, directory: str) -> dict | None:
        """The project whose canonical directory matches ``directory``."""
        target = directory.replace("\\", "/").rstrip("/").lower()
        for project in self.list_projects():
            canonical = str(project.get("canonical", "")).replace("\\", "/").rstrip("/").lower()
            if canonical == target:
                return project
        return None

    # -- permissions -----------------------------------------------------------------

    def list_permission_requests(self) -> list[dict]:
        result = self._request("GET", "/api/permission/request")
        return self._unwrap(result) or []

    def reply_permission(self, session_id: str, request_id: str, response: str) -> None:
        self._request(
            "POST",
            f"/api/session/{session_id}/permission/{request_id}/reply",
            json={"response": response},
        )