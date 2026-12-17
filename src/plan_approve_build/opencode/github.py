"""Minimal GitHub REST client for the release flow (the pr gate's merge step).

The pipeline merges PRs itself (deterministic, auditable) and CREATES them
from the pr stage agent's drafted body — agents never see the token. The
AGENT resolves the branch's conflicts (rebase + target merge) in the pr
stage; the pipeline verifies the created PR's mergeability and retries the
agent through the pr node when GitHub reports it dirty. Routes used:

- ``POST /repos/{o}/{r}/pulls``           — create the PR (from the drafted body)
- ``GET  /repos/{o}/{r}/pulls/{n}``        — PR state (``mergeable_state``)
- ``PATCH /repos/{o}/{r}/pulls/{n}``       — edit the body / close (cancel)
- ``PUT  /repos/{o}/{r}/pulls/{n}/merge`` — merge (merge commit / squash / rebase)
- ``GET  /repos/{o}/{r}/pulls``           — find the PR for a branch

Auth: ``Authorization: Bearer <token>`` (token from the ``pipeline/github``
store config — owner + token only; the REPO is passed per call, since each
issue picks its own repo). Errors raise :class:`GitHubApiError` with status +
message.
"""

from __future__ import annotations

import time
from typing import Any

import httpx

API_ROOT = "https://api.github.com"


class GitHubApiError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"github API error {status}: {message}")
        self.status = status
        self.message = message


class MergeConflictError(GitHubApiError):
    """The PR cannot be merged without conflicts (405/409 from the merge API)."""


class GitHubClient:
    def __init__(
        self,
        owner: str,
        token: str,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ):
        self.owner = owner
        self._http = httpx.Client(
            base_url=API_ROOT,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=timeout,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def _request(self, method: str, path: str, *, json: Any = None, params: dict | None = None) -> Any:
        try:
            response = self._http.request(method, path, json=json, params=params)
        except httpx.HTTPError as exc:
            raise GitHubApiError(0, f"{method} {path} failed: {exc}") from exc
        if response.status_code >= 400:
            try:
                body = response.json()
                message = body.get("message") or str(body)
            except Exception:  # noqa: BLE001 - non-JSON error body
                message = response.text[:300]
            raise GitHubApiError(response.status_code, message)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    # -- pulls ---------------------------------------------------------------

    def create_pull(self, repo: str, title: str, head: str, base: str, body: str) -> dict:
        """Open a PR — the pipeline creates it (the pr-stage agent only drafts
        the body). The response carries the PR number/url directly."""
        return self._request(
            "POST",
            f"/repos/{self.owner}/{repo}/pulls",
            json={"title": title, "head": head, "base": base, "body": body},
        )

    def get_pull(self, repo: str, number: int) -> dict:
        return self._request("GET", f"/repos/{self.owner}/{repo}/pulls/{number}")

    def update_pull(self, repo: str, number: int, body: str) -> dict:
        """Edit the PR's body — the agent resubmitted it after a fix round
        (the re-sync retry), so GitHub shows the CURRENT draft."""
        return self._request(
            "PATCH", f"/repos/{self.owner}/{repo}/pulls/{number}", json={"body": body}
        )

    def close_pull(self, repo: str, number: int) -> dict:
        """Close the PR WITHOUT merging. GitHub has no PR delete — closing is
        the terminal state; the escalation's cancel branch is the only caller
        (the branch cleanup deletes the head)."""
        return self._request(
            "PATCH", f"/repos/{self.owner}/{repo}/pulls/{number}", json={"state": "closed"}
        )

    def mergeable_state(self, repo: str, number: int, *, settle_timeout: float = 60.0) -> str:
        """``clean`` / ``dirty`` / ``merged`` / ... — GitHub computes
        mergeability async; ``mergeable`` is null until it settles. Poll
        until it does. An ALREADY-MERGED PR answers ``merged`` (crash
        recovery: the merge node must not merge a second time — GitHub 405s
        it; a merged PR's ``mergeable`` stays null, so the check leads)."""
        deadline = time.monotonic() + settle_timeout
        while True:
            pull = self.get_pull(repo, number)
            if pull.get("state") == "merged" or pull.get("merged"):
                return "merged"
            if pull.get("mergeable") is not None:
                return str(pull.get("mergeable_state") or ("clean" if pull["mergeable"] else "dirty"))
            if time.monotonic() > deadline:
                return "unknown"
            time.sleep(2.0)

    def merge_pull(self, repo: str, number: int, *, method: str = "merge", commit_title: str | None = None) -> dict:
        """Merge the PR. Raises :class:`MergeConflictError` when GitHub reports
        the merge would conflict (405 with a conflict message, or 409)."""
        body: dict[str, Any] = {"merge_method": method}
        if commit_title:
            body["commit_title"] = commit_title
        try:
            return self._request("PUT", f"/repos/{self.owner}/{repo}/pulls/{number}/merge", json=body)
        except GitHubApiError as exc:
            if exc.status in (405, 409) and any(
                word in exc.message.lower() for word in ("conflict", "merge conflict", "clean merge")
            ):
                raise MergeConflictError(exc.status, exc.message) from exc
            raise

    def find_pull_by_branch(self, repo: str, branch: str, *, state: str = "open") -> dict | None:
        """The PR whose head branch is ``branch`` (None when there is none)."""
        pulls = self._request(
            "GET",
            f"/repos/{self.owner}/{repo}/pulls",
            params={"state": state, "head": f"{self.owner}:{branch}"},
        )
        if isinstance(pulls, list) and pulls:
            return pulls[0]
        return None