"""Minimal GitHub REST client for the GitOps repo.

The agent only ever writes to branches named fix/...; main changes only through the merge of a
PR that a human approved in Slack (merge_pr is called from the Approve button only).
"""

from __future__ import annotations

import base64
import logging

import httpx

log = logging.getLogger(__name__)

API = "https://api.github.com"
FIX_PREFIX = "fix/"


class GitHubError(RuntimeError):
    pass


def _check_fix_branch(branch: str, base: str) -> None:
    if not branch.startswith(FIX_PREFIX) or branch == base:
        raise GitHubError(f"refusing to write to branch {branch!r}: only {FIX_PREFIX}* branches")


class GitHub:
    def __init__(self, token: str, repo: str, base: str = "main", transport: httpx.BaseTransport | None = None):
        self.repo = repo
        self.base = base
        self._http = httpx.Client(
            base_url=f"{API}/repos/{repo}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "kubesentinel-agent",
            },
            timeout=20,
            transport=transport,
        )

    def _req(self, method: str, url: str, **kw) -> httpx.Response:
        resp = self._http.request(method, url, **kw)
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("message", "")
            except ValueError:
                msg = resp.text[:200]
            raise GitHubError(f"{method} {url}: {resp.status_code} {msg}")
        return resp

    # --- read -------------------------------------------------------------------------------
    def base_sha(self) -> str:
        return self._req("GET", f"/git/ref/heads/{self.base}").json()["object"]["sha"]

    def list_dir(self, path: str, ref: str) -> list[str]:
        items = self._req("GET", f"/contents/{path}", params={"ref": ref}).json()
        return [i["path"] for i in items if i["type"] == "file"]

    def get_file(self, path: str, ref: str) -> tuple[str, str] | None:
        """(text, blob sha), or None if the file does not exist at ref."""
        resp = self._http.get(f"/contents/{path}", params={"ref": ref})
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise GitHubError(f"GET contents/{path}: {resp.status_code}")
        data = resp.json()
        return base64.b64decode(data["content"]).decode(), data["sha"]

    def open_prs(self) -> list[dict]:
        return self._req("GET", "/pulls", params={"state": "open", "base": self.base, "per_page": 100}).json()

    def get_pr(self, number: int) -> dict:
        return self._req("GET", f"/pulls/{number}").json()

    def pr_files(self, number: int) -> list[str]:
        return [f["filename"] for f in self._req("GET", f"/pulls/{number}/files").json()]

    # --- write (fix branches only) ----------------------------------------------------------
    def create_branch(self, branch: str, sha: str) -> None:
        _check_fix_branch(branch, self.base)
        self._req("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha})

    def put_file(self, path: str, text: str, blob_sha: str, branch: str, message: str) -> str:
        """Commit one file on a fix branch. Returns the new commit sha."""
        _check_fix_branch(branch, self.base)
        body = {
            "message": message,
            "content": base64.b64encode(text.encode()).decode(),
            "sha": blob_sha,
            "branch": branch,
        }
        return self._req("PUT", f"/contents/{path}", json=body).json()["commit"]["sha"]

    def open_pr(self, branch: str, title: str, body: str) -> dict:
        _check_fix_branch(branch, self.base)
        pr = self._req("POST", "/pulls", json={"title": title, "head": branch, "base": self.base, "body": body}).json()
        return {"number": pr["number"], "url": pr["html_url"], "branch": branch, "head_sha": pr["head"]["sha"]}

    def merge_pr(self, number: int, head_sha: str, title: str) -> str:
        """Squash-merge; fails if the branch moved since the PR was shown in Slack."""
        pr = self.get_pr(number)
        if pr["state"] != "open":
            raise GitHubError(f"PR #{number} is not open any more; nothing was merged")
        _check_fix_branch(pr["head"]["ref"], self.base)
        resp = self._req(
            "PUT",
            f"/pulls/{number}/merge",
            json={"merge_method": "squash", "sha": head_sha, "commit_title": title},
        )
        return resp.json()["sha"]

    def close_pr(self, number: int) -> None:
        self._req("PATCH", f"/pulls/{number}", json={"state": "closed"})

    def delete_branch(self, branch: str) -> None:
        _check_fix_branch(branch, self.base)
        resp = self._http.delete(f"/git/refs/heads/{branch}")
        if resp.status_code not in (204, 422):  # 422: already gone
            raise GitHubError(f"DELETE ref {branch}: {resp.status_code}")
