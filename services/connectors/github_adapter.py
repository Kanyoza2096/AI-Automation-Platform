"""GitHub enterprise adapter for governed repository and CI/CD operations.

Read operations are available by default. Mutations require allow_mutations=True;
high-risk workflow dispatch, workflow-run control, and PR merges also require
allow_high_risk=True and confirm=True at the call site.

v1.1 (2026-11-01):
  Added list_repos() read method. The /api/v1/repos endpoint previously had
  no way to enumerate repositories from the adapter — only get_repository()
  for a known owner/name pair. The stub in routes/cp_gap_routes.py returned
  a hardcoded empty list because the adapter lacked enumeration capability.
  This adds the missing method so the endpoint can return real repositories
  when GITHUB_TOKEN is configured.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote, urlsplit
import httpx
from services.connectors.enterprise_provider_base import EnterpriseProviderAdapter, ProviderAdapterError


class GitHubAdapter(EnterpriseProviderAdapter):
    provider = "github"
    API_BASE = "https://api.github.com"

    def __init__(self, *, token: Optional[str] = None, base_url: str = API_BASE,
                 client: Optional[httpx.Client] = None, timeout: float = 20.0,
                 allow_mutations: bool = False, allow_high_risk: bool = False):
        super().__init__(token=token or os.getenv("GITHUB_TOKEN", ""), base_url=base_url,
                         client=client, timeout=timeout, allow_mutations=allow_mutations,
                         allow_high_risk=allow_high_risk)

    def _headers(self):
        h = super()._headers()
        h.update({"X-GitHub-Api-Version": "2022-11-28"})
        return h

    @staticmethod
    def _repo(owner: str, repo: str) -> str:
        if not owner or not repo or "/" in owner or "/" in repo:
            raise ValueError("owner and repo must be non-empty path segments")
        return f"repos/{owner}/{repo}"

    def health(self) -> dict[str, Any]:
        code, data, headers = self._request("GET", "user")
        return {"ok": code == 200, "provider": self.provider,
                "login": data.get("login") if isinstance(data, dict) else None,
                "request_id": headers.get("X-GitHub-Request-Id")}

    def get_repository(self, owner: str, repo: str) -> dict[str, Any]:
        _, data, _ = self._request("GET", self._repo(owner, repo))
        return data

    @staticmethod
    def _repository_segment(value: str, field: str) -> str:
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", value)
            or value in {".", ".."}
        ):
            raise ValueError(f"invalid_{field}")
        return value

    def resolve_commit(self, owner: str, repo: str, ref: str) -> dict[str, Any]:
        """Resolve a branch/tag/ref to the exact immutable Git commit SHA."""
        owner = self._repository_segment(owner, "repository_owner")
        repo = self._repository_segment(repo, "repository_name")
        if (
            not isinstance(ref, str)
            or not ref.strip()
            or len(ref) > 255
            or "\x00" in ref
            or ref.startswith("-")
            or any(part in {"", ".", ".."} for part in ref.strip().split("/"))
        ):
            raise ValueError("repository_ref_invalid")
        _, data, _ = self._request(
            "GET",
            f"{self._repo(owner, repo)}/commits/{quote(ref.strip(), safe='')}",
        )
        if not isinstance(data, dict) or not isinstance(data.get("sha"), str):
            raise ProviderAdapterError(self.provider, "GitHub commit response lacked a SHA")
        sha = data["sha"].lower()
        if not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise ProviderAdapterError(self.provider, "GitHub commit SHA was invalid")
        return {
            "repository": f"{owner}/{repo}",
            "requested_ref": ref.strip(),
            "commit_sha": sha,
        }

    def download_repository_archive(
        self,
        owner: str,
        repo: str,
        commit_sha: str,
        *,
        max_bytes: int = 15_000_000,
    ) -> bytes:
        """Download a bounded source archive without forwarding auth to codeload.

        GitHub API auth is used only for the initial tarball request. The redirect
        must target the exact codeload.github.com host and the repository path;
        the signed redirect URL is then fetched with no Authorization header.
        """
        owner = self._repository_segment(owner, "repository_owner")
        repo = self._repository_segment(repo, "repository_name")
        if not isinstance(commit_sha, str) or not re.fullmatch(
            r"[0-9a-fA-F]{40,64}", commit_sha
        ):
            raise ValueError("repository_commit_sha_invalid")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not 1 <= max_bytes <= 50_000_000
        ):
            raise ValueError("repository_archive_size_limit_invalid")

        endpoint = f"{self.base_url}/{self._repo(owner, repo)}/tarball/{commit_sha}"
        api_headers = self._headers()
        api_headers["Accept"] = "application/vnd.github+json"
        try:
            with self.client.stream(
                "GET", endpoint, headers=api_headers, timeout=self.timeout,
                follow_redirects=False,
            ) as response:
                if response.status_code not in {301, 302, 303, 307, 308}:
                    raise ProviderAdapterError(
                        self.provider,
                        f"GitHub archive endpoint returned HTTP {response.status_code}",
                        status_code=response.status_code,
                    )
                location = response.headers.get("location")
        except ProviderAdapterError:
            raise
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            raise ProviderAdapterError(
                self.provider, "GitHub archive redirect request failed"
            ) from exc
        if not isinstance(location, str) or not location:
            raise ProviderAdapterError(self.provider, "GitHub archive redirect missing")
        try:
            redirect = urlsplit(location)
            port = redirect.port
        except ValueError as exc:
            raise ProviderAdapterError(self.provider, "GitHub archive redirect invalid") from exc
        expected_prefix = f"/{owner}/{repo}/"
        if (
            redirect.scheme != "https"
            or redirect.hostname != "codeload.github.com"
            or redirect.username is not None
            or redirect.password is not None
            or port is not None
            or not redirect.path.startswith(expected_prefix)
            or redirect.fragment
        ):
            raise ProviderAdapterError(self.provider, "GitHub archive redirect host or path rejected")

        # Deliberately omit GitHub's bearer token from the codeload request.
        archive_headers = {"Accept": "application/octet-stream", "User-Agent": "KDO-Connector-Fabric/1.0"}
        data = bytearray()
        try:
            with self.client.stream(
                "GET", location, headers=archive_headers, timeout=self.timeout,
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
                length = response.headers.get("content-length")
                if length is not None:
                    try:
                        if int(length) > max_bytes or int(length) < 0:
                            raise ProviderAdapterError(
                                self.provider, "GitHub repository archive exceeded size limit"
                            )
                    except ValueError as exc:
                        raise ProviderAdapterError(
                            self.provider, "GitHub repository archive length invalid"
                        ) from exc
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(data) + len(chunk) > max_bytes:
                        raise ProviderAdapterError(
                            self.provider, "GitHub repository archive exceeded size limit"
                        )
                    data.extend(chunk)
        except ProviderAdapterError:
            raise
        except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as exc:
            raise ProviderAdapterError(
                self.provider, "GitHub repository archive download failed",
                status_code=getattr(getattr(exc, "response", None), "status_code", None),
            ) from exc
        if not data:
            raise ProviderAdapterError(self.provider, "GitHub repository archive was empty")
        return bytes(data)

    def create_repository(
        self,
        name: str,
        *,
        owner: str | None = None,
        owner_type: str = "user",
        private: bool = True,
        description: str = "",
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Create a repository only after explicit caller confirmation.

        Personal repositories are created for the authenticated user. Organization
        repositories require an explicit organization owner. No repository is
        created as a side effect of reading or preparing an engineering task.
        """
        if confirm is not True:
            raise PermissionError("repository creation requires explicit confirm=True")
        self._require_mutation(high_risk=True, confirm=True)
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name)
            or name in {".", ".."}
        ):
            raise ValueError("repository_name_invalid")
        if owner_type not in {"user", "organization"}:
            raise ValueError("repository_owner_type_invalid")
        if owner_type == "organization":
            owner = self._repository_segment(owner or "", "organization_owner")
            endpoint = f"orgs/{owner}/repos"
        else:
            if owner is not None:
                raise ValueError("personal_repository_owner_must_be_authenticated_user")
            endpoint = "user/repos"
        if not isinstance(private, bool) or not isinstance(description, str) or len(description) > 350:
            raise ValueError("repository_creation_parameters_invalid")
        payload = {
            "name": name,
            "private": private,
            "description": description.strip(),
            "auto_init": True,
        }
        try:
            _, data, headers = self._request(
                "POST", endpoint, json=payload, mutation=True,
            )
        except ProviderAdapterError as exc:
            return self._handle_mutation_error(exc)
        if not isinstance(data, dict) or not data.get("id") or not data.get("full_name"):
            return self._receipt(
                status="uncertain",
                request_id=headers.get("X-GitHub-Request-Id"),
                error="Repository creation response lacked authoritative repository identity",
                metadata={"name": name, "reconciliation_required": True},
            )
        return self._receipt(
            status="succeeded",
            object_id=data["id"],
            request_id=headers.get("X-GitHub-Request-Id"),
            metadata={
                "repository": data["full_name"],
                "html_url": data.get("html_url"),
                "private": data.get("private"),
                "default_branch": data.get("default_branch"),
            },
        )

    def list_repos(self, *, visibility: str = "all",
                   affiliation: str = "owner,collaborator,organization_member",
                   per_page: int = 100, page: int = 1, sort: str = "updated",
                   direction: str = "desc") -> list[dict[str, Any]]:
        """List repositories visible to the configured token.

        Reads from GitHub's /user/repos endpoint, which returns all repos the
        authenticated user has access to (owned, collaborator, or via org
        membership). Read-only — no mutation flag required.

        Args:
            visibility: "all" | "public" | "private"
            affiliation: comma-separated list of "owner", "collaborator", "organization_member"
            per_page: 1-100
            page: 1-based page number
            sort: "created" | "updated" | "pushed" | "full_name"
            direction: "asc" | "desc"
        """
        if visibility not in {"all", "public", "private"}:
            raise ValueError("visibility must be all, public, or private")
        if not 1 <= per_page <= 100:
            raise ValueError("per_page must be 1..100")
        if page < 1:
            raise ValueError("page must be >= 1")
        if sort not in {"created", "updated", "pushed", "full_name"}:
            raise ValueError("invalid sort")
        if direction not in {"asc", "desc"}:
            raise ValueError("direction must be asc or desc")

        params: dict[str, Any] = {
            "visibility": visibility,
            "affiliation": affiliation,
            "per_page": per_page,
            "page": page,
            "sort": sort,
            "direction": direction,
        }
        _, data, _ = self._request("GET", "user/repos", params=params)
        return data or []

    def list_issues(self, owner: str, repo: str, *, state: str = "open", per_page: int = 30,
                    page: int = 1, labels: Optional[list[str]] = None) -> list[dict[str, Any]]:
        if state not in {"open", "closed", "all"}: raise ValueError("invalid issue state")
        if not 1 <= per_page <= 100 or page < 1: raise ValueError("invalid pagination")
        params: dict[str, Any] = {"state": state, "per_page": per_page, "page": page}
        if labels: params["labels"] = ",".join(labels)
        _, data, _ = self._request("GET", f"{self._repo(owner, repo)}/issues", params=params)
        return [x for x in (data or []) if "pull_request" not in x]

    def get_issue(self, owner: str, repo: str, issue_number: int) -> dict[str, Any]:
        _, data, _ = self._request("GET", f"{self._repo(owner, repo)}/issues/{int(issue_number)}")
        return data

    def create_issue(self, owner: str, repo: str, *, title: str, body: str = "",
                     labels: Optional[list[str]] = None, assignees: Optional[list[str]] = None) -> dict[str, Any]:
        self._require_mutation()
        if not title.strip(): raise ValueError("issue title is required")
        payload: dict[str, Any] = {"title": title.strip(), "body": body}
        if labels: payload["labels"] = labels
        if assignees: payload["assignees"] = assignees
        try:
            _, data, headers = self._request("POST", f"{self._repo(owner, repo)}/issues", json=payload, mutation=True)
            if not isinstance(data, dict) or not data.get("id"):
                return self._receipt(status="uncertain", request_id=headers.get("X-GitHub-Request-Id"),
                    error="GitHub accepted/returned a response without an authoritative issue ID",
                    metadata={"operation": "create_issue", "reconciliation_required": True})
            return self._receipt(status="succeeded", object_id=data["id"],
                request_id=headers.get("X-GitHub-Request-Id"), metadata={"issue_number": data.get("number"), "html_url": data.get("html_url"), "node_id": data.get("node_id")})
        except ProviderAdapterError as exc: return self._handle_mutation_error(exc)

    def add_issue_comment(self, owner: str, repo: str, issue_number: int, *, body: str) -> dict[str, Any]:
        self._require_mutation()
        if not body.strip(): raise ValueError("comment body is required")
        try:
            _, data, headers = self._request("POST", f"{self._repo(owner, repo)}/issues/{int(issue_number)}/comments", json={"body": body}, mutation=True)
            if not isinstance(data, dict) or not data.get("id"):
                return self._receipt(status="uncertain", request_id=headers.get("X-GitHub-Request-Id"), error="Comment response lacked an authoritative ID", metadata={"reconciliation_required": True})
            return self._receipt(status="succeeded", object_id=data["id"], request_id=headers.get("X-GitHub-Request-Id"), metadata={"issue_number": issue_number, "html_url": data.get("html_url")})
        except ProviderAdapterError as exc: return self._handle_mutation_error(exc)

    def list_pull_requests(self, owner: str, repo: str, *, state: str = "open", per_page: int = 30) -> list[dict[str, Any]]:
        if state not in {"open", "closed", "all"}: raise ValueError("invalid pull request state")
        if not 1 <= per_page <= 100: raise ValueError("per_page must be 1..100")
        _, data, _ = self._request("GET", f"{self._repo(owner, repo)}/pulls", params={"state": state, "per_page": per_page})
        return data or []

    def get_workflow_run(self, owner: str, repo: str, run_id: int) -> dict[str, Any]:
        _, data, _ = self._request("GET", f"{self._repo(owner, repo)}/actions/runs/{int(run_id)}")
        return data

    def list_workflow_runs(self, owner: str, repo: str, *, workflow_id: Optional[str] = None,
                           branch: Optional[str] = None, event: Optional[str] = None,
                           per_page: int = 30) -> list[dict[str, Any]]:
        if not 1 <= per_page <= 100: raise ValueError("per_page must be 1..100")
        path = f"{self._repo(owner, repo)}/actions/runs" if workflow_id is None else f"{self._repo(owner, repo)}/actions/workflows/{workflow_id}/runs"
        params: dict[str, Any] = {"per_page": per_page}
        if branch: params["branch"] = branch
        if event: params["event"] = event
        _, data, _ = self._request("GET", path, params=params)
        return (data or {}).get("workflow_runs", [])

    def dispatch_workflow(self, owner: str, repo: str, *, workflow_id: str,
                          ref: str, inputs: Optional[dict[str, str]] = None,
                          confirm: bool = False) -> dict[str, Any]:
        self._require_mutation(high_risk=True, confirm=confirm)
        if not workflow_id or not ref: raise ValueError("workflow_id and ref are required")
        try:
            code, _, headers = self._request("POST", f"{self._repo(owner, repo)}/actions/workflows/{workflow_id}/dispatches",
                json={"ref": ref, "inputs": inputs or {}}, mutation=True)
            return self._receipt(status="uncertain", request_id=headers.get("X-GitHub-Request-Id"),
                error="Workflow dispatch accepted but run ID is not returned; reconcile workflow runs",
                metadata={"http_status": code, "workflow_id": workflow_id, "ref": ref, "reconciliation_required": True})
        except ProviderAdapterError as exc: return self._handle_mutation_error(exc)

    def rerun_workflow(self, owner: str, repo: str, run_id: int, *, confirm: bool = False) -> dict[str, Any]:
        self._require_mutation(high_risk=True, confirm=confirm)
        try:
            code, _, headers = self._request("POST", f"{self._repo(owner, repo)}/actions/runs/{int(run_id)}/rerun", mutation=True)
            return self._receipt(status="uncertain", object_id=run_id, request_id=headers.get("X-GitHub-Request-Id"),
                error="Rerun accepted/requested; inspect workflow run state before recording terminal success",
                metadata={"http_status": code, "operation": "rerun_workflow", "reconciliation_required": True})
        except ProviderAdapterError as exc: return self._handle_mutation_error(exc)

    def cancel_workflow_run(self, owner: str, repo: str, run_id: int, *, confirm: bool = False) -> dict[str, Any]:
        self._require_mutation(high_risk=True, confirm=confirm)
        try:
            code, _, headers = self._request("POST", f"{self._repo(owner, repo)}/actions/runs/{int(run_id)}/cancel", mutation=True)
            return self._receipt(status="uncertain", object_id=run_id, request_id=headers.get("X-GitHub-Request-Id"),
                error="Cancellation requested; inspect workflow run state before recording terminal success",
                metadata={"http_status": code, "operation": "cancel_workflow_run", "reconciliation_required": True})
        except ProviderAdapterError as exc: return self._handle_mutation_error(exc)

    def merge_pull_request(self, owner: str, repo: str, pull_number: int, *,
                           merge_method: str = "squash", commit_title: Optional[str] = None,
                           confirm: bool = False) -> dict[str, Any]:
        self._require_mutation(high_risk=True, confirm=confirm)
        if merge_method not in {"merge", "squash", "rebase"}: raise ValueError("invalid merge_method")
        payload: dict[str, Any] = {"merge_method": merge_method}
        if commit_title: payload["commit_title"] = commit_title
        try:
            _, data, headers = self._request("PUT", f"{self._repo(owner, repo)}/pulls/{int(pull_number)}/merge", json=payload, mutation=True)
            if isinstance(data, dict) and data.get("sha"):
                return self._receipt(status="succeeded", object_id=data["sha"], request_id=headers.get("X-GitHub-Request-Id"), metadata={"pull_number": pull_number, "merged": data.get("merged"), "message": data.get("message")})
            return self._receipt(status="uncertain", request_id=headers.get("X-GitHub-Request-Id"), error="Merge response lacked authoritative merge commit SHA", metadata={"pull_number": pull_number, "reconciliation_required": True})
        except ProviderAdapterError as exc: return self._handle_mutation_error(exc)

    def reconcile_workflow(self, owner: str, repo: str, *, workflow_id: str,
                           ref: str, started_after: datetime, per_page: int = 100) -> dict[str, Any]:
        if started_after.tzinfo is None: started_after = started_after.replace(tzinfo=timezone.utc)
        runs = self.list_workflow_runs(owner, repo, workflow_id=workflow_id, branch=ref, per_page=per_page)
        threshold = started_after.astimezone(timezone.utc)
        matches = []
        for run in runs:
            created = run.get("created_at")
            try: created_at = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
            except (TypeError, ValueError): continue
            if created_at >= threshold and run.get("head_branch") == ref:
                matches.append(run)
        return {"provider": self.provider, "status": "matched" if matches else "inconclusive",
                "matches": matches, "authoritative_absence": False,
                "message": "No matching run is not proof that dispatch failed; provider visibility may lag." if not matches else None}
