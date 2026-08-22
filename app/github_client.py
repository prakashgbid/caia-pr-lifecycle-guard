"""GitHub REST client for caia-pr-lifecycle-guard.

REST-only (no `gh` CLI in the image). Reuses GITHUB_TOKEN from
/home/s903/.config/caia/github.env (same token already used by
caia-hourly-reporter / STOL-1177) -- zero new secrets.
"""
import logging
from typing import Optional

import httpx

from app import config

logger = logging.getLogger("caia-pr-lifecycle-guard.github")

API = "https://api.github.com"


def _headers() -> dict:
    h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if config.GITHUB_TOKEN:
        h["Authorization"] = f"Bearer {config.GITHUB_TOKEN}"
    return h


def list_open_prs(client: httpx.Client, repo: str) -> list:
    prs = []
    page = 1
    while True:
        resp = client.get(
            f"{API}/repos/{repo}/pulls",
            headers=_headers(),
            params={"state": "open", "per_page": 100, "page": page},
        )
        resp.raise_for_status()
        batch = resp.json()
        prs.extend(batch)
        if len(batch) < 100:
            break
        page += 1
        if page > 10:  # 1000 PRs hard cap -- sanity guard
            break
    return prs


def get_combined_status(client: httpx.Client, repo: str, sha: str) -> str:
    """Returns 'success' | 'failure' | 'pending' | 'unknown', combining the
    legacy commit-status API and the newer check-runs API (GitHub Actions
    checks show up only in check-runs, not commit-status)."""
    statuses = []
    try:
        resp = client.get(f"{API}/repos/{repo}/commits/{sha}/status", headers=_headers())
        resp.raise_for_status()
        state = resp.json().get("state")
        if state:
            statuses.append(state)
    except Exception as exc:
        logger.debug("commit status lookup failed repo=%s sha=%s: %s", repo, sha, exc)

    try:
        resp = client.get(f"{API}/repos/{repo}/commits/{sha}/check-runs", headers=_headers())
        resp.raise_for_status()
        runs = resp.json().get("check_runs", [])
        if runs:
            all_completed = all(r.get("status") == "completed" for r in runs)
            conclusions = [r.get("conclusion") for r in runs]
            if any(c in ("failure", "cancelled", "timed_out", "action_required") for c in conclusions):
                statuses.append("failure")
            elif all_completed and all(c in ("success", "skipped", "neutral") for c in conclusions):
                statuses.append("success")
            else:
                statuses.append("pending")
    except Exception as exc:
        logger.debug("check-runs lookup failed repo=%s sha=%s: %s", repo, sha, exc)

    if not statuses:
        return "unknown"  # no checks configured at all -> treated like green by caller policy
    if "failure" in statuses:
        return "failure"
    if "pending" in statuses:
        return "pending"
    if "success" in statuses:
        return "success"
    return "unknown"


def merge_pr(client: httpx.Client, repo: str, pr_number: int) -> tuple:
    resp = client.put(
        f"{API}/repos/{repo}/pulls/{pr_number}/merge",
        headers=_headers(),
        json={"merge_method": "squash"},
    )
    ok = resp.status_code == 200
    return ok, resp.text


def delete_branch(client: httpx.Client, repo: str, branch: str) -> bool:
    resp = client.delete(f"{API}/repos/{repo}/git/refs/heads/{branch}", headers=_headers())
    return resp.status_code in (200, 204, 422)  # 422 == already gone


def branch_exists(client: httpx.Client, repo: str, branch: str) -> bool:
    resp = client.get(f"{API}/repos/{repo}/git/refs/heads/{branch}", headers=_headers())
    return resp.status_code == 200


def add_labels(client: httpx.Client, repo: str, pr_number: int, labels: list) -> None:
    try:
        resp = client.post(
            f"{API}/repos/{repo}/issues/{pr_number}/labels",
            headers=_headers(),
            json={"labels": labels},
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("add_labels failed repo=%s pr=%s: %s", repo, pr_number, exc)


def add_comment(client: httpx.Client, repo: str, pr_number: int, body: str) -> None:
    try:
        resp = client.post(
            f"{API}/repos/{repo}/issues/{pr_number}/comments",
            headers=_headers(),
            json={"body": body},
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("add_comment failed repo=%s pr=%s: %s", repo, pr_number, exc)


def get_pr(client: httpx.Client, repo: str, pr_number: int) -> dict:
    """Single-PR detail fetch -- the list endpoint does not reliably
    populate mergeable/mergeable_state; those are computed async by GitHub
    and only guaranteed fresh on the single-PR GET."""
    resp = client.get(f"{API}/repos/{repo}/pulls/{pr_number}", headers=_headers())
    resp.raise_for_status()
    return resp.json()


def update_branch(client: httpx.Client, repo: str, pr_number: int) -> bool:
    """PUT .../update-branch -- GitHub's actual 'rebase this PR onto base'
    primitive (updates the head branch with the latest base-branch
    changes). 202 = update accepted/queued; GitHub recomputes
    mergeable_state asynchronously afterward, so callers must not assume
    the PR is immediately mergeable -- the next poll cycle re-checks."""
    try:
        resp = client.put(
            f"{API}/repos/{repo}/pulls/{pr_number}/update-branch",
            headers=_headers(),
        )
        return resp.status_code == 202
    except Exception as exc:
        logger.warning("update_branch failed repo=%s pr=%s: %s", repo, pr_number, exc)
        return False


def close_pr(client: httpx.Client, repo: str, pr_number: int) -> bool:
    resp = client.patch(
        f"{API}/repos/{repo}/pulls/{pr_number}",
        headers=_headers(),
        json={"state": "closed"},
    )
    return resp.status_code == 200


def list_check_runs(client: httpx.Client, repo: str, sha: str) -> list:
    try:
        resp = client.get(f"{API}/repos/{repo}/commits/{sha}/check-runs", headers=_headers())
        resp.raise_for_status()
        return resp.json().get("check_runs", [])
    except Exception as exc:
        logger.debug("list_check_runs failed repo=%s sha=%s: %s", repo, sha, exc)
        return []


def list_code_scanning_alert_severities(client: httpx.Client, repo: str, pr_number: int):
    """Open code-scanning alert severities for this PR's head ref.

    Returns None on any error/unsupported-repo -- callers MUST treat None
    as 'unknown' and fail safe (do not admin-merge), never fail open.
    """
    try:
        resp = client.get(
            f"{API}/repos/{repo}/code-scanning/alerts",
            headers=_headers(),
            params={"state": "open", "ref": f"refs/pull/{pr_number}/head", "per_page": 100},
        )
        if resp.status_code != 200:
            return None
        alerts = resp.json()
        return [
            (a.get("rule", {}).get("security_severity_level") or "unknown").lower()
            for a in alerts
        ]
    except Exception as exc:
        logger.warning("code_scanning alert lookup failed repo=%s pr=%s: %s", repo, pr_number, exc)
        return None


def set_enforce_admins(client: httpx.Client, repo: str, branch: str, enabled: bool) -> bool:
    """Toggle branch-protection 'include administrators' -- the documented
    GitHub mechanism for a scoped, auditable admin-merge bypass. Callers
    MUST restore enabled=True in a finally block; never leave it disabled."""
    url = f"{API}/repos/{repo}/branches/{branch}/protection/enforce_admins"
    try:
        if enabled:
            resp = client.post(url, headers=_headers())
        else:
            resp = client.delete(url, headers=_headers())
        return resp.status_code in (200, 204)
    except Exception as exc:
        logger.error("set_enforce_admins(%s) failed repo=%s branch=%s: %s", enabled, repo, branch, exc)
        return False
