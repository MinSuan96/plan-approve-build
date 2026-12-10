"""Synchronous OpenCode HTTP client (verified against opencode v2.4.5).

Covers the routes the pipeline needs:

- sessions: create (idempotent via client-chosen ``id``), prompt (async agent
  run), wait-until-idle, message history, delete
- shell: run a command, poll status, read output (CI verify + deploy stages)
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
        self, shell_id: str, *, cursor: int | None = None
    ) -> tuple[str, int | None, int]:
        """One page of a shell's output: ``(text, next_cursor, total_size)``.

        The API returns at most ~64KB per call and keeps the FULL output in
        the (exited) shell: ``next_cursor`` is the position to request next
        (None when exhausted), ``total_size`` the complete output length.
        Older/mock servers without pagination simply return no cursor.
        """
        path = f"/api/shell/{shell_id}/output"
        if cursor is not None:
            path += f"?cursor={cursor}"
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

    def shell_output_full(self, shell_id: str, cap: int = SHELL_OUTPUT_COLLECT_CAP) -> str:
        """The shell's COMPLETE output, following cursor pages (~64KB each).

        Stops at ``cap`` characters — bounded memory for runaway logs; the
        store-side cap below then marks the overflow.
        """
        parts: list[str] = []
        total = 0
        cursor: int | None = None
        while True:
            text, nxt, size = self.shell_output(shell_id, cursor=cursor)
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