"""Decision engine -- [[pr-branch-30min-lifecycle]] enforcement.

Deterministic Python only; LLM is invoked (via llm_client) solely as a
leaf classification call for the 20-25min-age + red-CI band
([[code-first-ai-only-for-decisions]]).

Safety addition beyond the literal brief: a mass-duplicate circuit
breaker. If a repo has >= MASS_DUPLICATE_THRESHOLD open PRs sharing a
normalized title in one poll, that is treated as a suspected runaway
generator (same failure mode already documented for STOL-6799 -- a
factory loop that filed 5,600+ duplicate tickets/PRs). Auto-merge is
withheld for that whole group; a single batched P1 fires instead of N
individual auto-merges of near-duplicate branches into main. This
mirrors the mandatory 4-layer defense in [[runaway-loop-guard]].

CP-17 enhancement (2026-08-22) -- adds four independently-flagged
janitorial behaviors observed as recurring manual-cleanup patterns
(42->1 PR cleanup across 3 repos):
  1. auto-close stale dependabot/chore/branch-age-cleanup PRs after
     GUARD_STALE_AUTOCLOSE_HOURS (default 24h)
  2. auto-rebase (update-branch) PRs whose mergeable_state is 'behind'
     before attempting a merge, instead of taking the 405 on the chin
  3. Discord P1 escalation once a PR has been open
     GUARD_STALE_P1_HOURS (default 48h), deduped via a label
  4. age-based admin merge for a narrow safe-pattern set (author
     prakashgbid or branch feat/caia-*|fix/caia-*) when every
     NON-security check is green and the ONLY red checks are
     CodeQL/Trivy/Semgrep AND their open code-scanning severities are
     all below the block-list (default: below high/critical) -- gated
     OFF by default pending shadow-mode validation.
All four are deterministic Python; none is an LLM decision.
"""
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from app import config, db, discord_client, github_client, llm_client, metrics

logger = logging.getLogger("caia-pr-lifecycle-guard.rules")

_TICKET_RE = re.compile(r"\[?(?:STOL|CAIA)-\d+\]?", re.IGNORECASE)


def _normalize_title(title: str) -> str:
    return _TICKET_RE.sub("", title or "").strip().lower()


def _age_seconds(created_at_iso: str, now: datetime) -> int:
    created = datetime.fromisoformat(created_at_iso.replace("Z", "+00:00"))
    return int((now - created).total_seconds())


def detect_mass_duplicates(repo: str, prs: list) -> set:
    """Returns the set of PR numbers that belong to a suspected
    runaway-duplicate group for this repo (title-normalized clustering)."""
    groups: dict = defaultdict(list)
    for pr in prs:
        groups[_normalize_title(pr.get("title", ""))].append(pr["number"])
    flagged = set()
    for norm_title, numbers in groups.items():
        if norm_title and len(numbers) >= config.MASS_DUPLICATE_THRESHOLD:
            flagged.update(numbers)
            metrics.CIRCUIT_BREAKER_TRIPS_TOTAL.labels(repo=repo).inc()
            db.trip_circuit_breaker(repo, norm_title, len(numbers))
            logger.warning(
                "circuit breaker tripped repo=%s pattern=%r count=%d numbers=%s",
                repo, norm_title, len(numbers), sorted(numbers)[:10],
            )
    return flagged


# --------------------------------------------------------------------------
# CP-17 enhancement: janitorial helpers
# --------------------------------------------------------------------------

def _is_autoclose_candidate(pr: dict):
    author = (pr.get("user") or {}).get("login", "")
    branch = pr["head"]["ref"]
    if author in config.AUTOCLOSE_AUTHORS:
        return True, f"author={author}"
    for prefix in config.AUTOCLOSE_BRANCH_PREFIXES:
        if branch.startswith(prefix):
            return True, f"branch_prefix={prefix}"
    return False, ""


def _maybe_autoclose(client, repo: str, pr: dict, age_s: int, created_dt: datetime, branch: str):
    if not config.GUARD_ENABLE_AUTO_CLOSE_STALE:
        return None
    is_candidate, reason = _is_autoclose_candidate(pr)
    if not is_candidate:
        return None
    hours = age_s / 3600.0
    if hours < config.GUARD_STALE_AUTOCLOSE_HOURS:
        return None

    number = pr["number"]
    detail = f"auto-closed: {reason}, age={hours:.1f}h >= {config.GUARD_STALE_AUTOCLOSE_HOURS:.0f}h threshold"
    github_client.add_comment(
        client, repo, number,
        f"**caia-pr-lifecycle-guard**: auto-closing -- {detail}. Re-open (or re-push a fresh branch) if this is still needed.",
    )
    closed = github_client.close_pr(client, repo, number)
    if closed:
        github_client.delete_branch(client, repo, branch)
        deleted = not github_client.branch_exists(client, repo, branch)
        metrics.GUARD_AUTO_CLOSED_TOTAL.labels(repo=repo, reason=reason.split("=")[0]).inc()
        if deleted:
            metrics.BRANCHES_DELETED_TOTAL.labels(repo=repo).inc()
        action = "auto_close_stale"
    else:
        action = "auto_close_failed"
    db.log_action(repo, number, branch, created_dt, age_s, "n/a", action, "close_and_delete_branch", detail)
    return {"number": number, "decision": action, "action": "close_and_delete_branch", "detail": detail}


def _file_drop_alert(repo: str, number: int, title: str, hours: float, url: str) -> None:
    """Best-effort mirror into caia-hourly-reporter's file-drop pattern
    (monitor_alerts.py). No-ops silently if the mount isn't present --
    the direct Discord post is the guaranteed-delivery channel."""
    try:
        d = Path(config.MONITOR_ALERTS_DIR)
        if not d.exists():
            return
        payload = {
            "cycle": "pr-lifecycle-guard",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "severity": "alert",
            "findings": [f"{repo}#{number} \"{title}\" stale {hours:.1f}h -- {url}"],
        }
        fname = d / f"pr-lifecycle-stale-{repo.replace('/', '-')}-{number}-{int(datetime.now(timezone.utc).timestamp())}.json"
        fname.write_text(json.dumps(payload))
    except Exception as exc:
        logger.debug("file-drop alert write failed repo=%s pr=%s: %s", repo, number, exc)


def _maybe_p1_stale_escalate(client, repo: str, pr: dict, age_s: int, created_dt: datetime, branch: str) -> None:
    """Non-terminal: fires a Discord P1 once a PR crosses
    GUARD_STALE_P1_HOURS, deduped via the 'stale-48h-escalated' label so
    it fires exactly once per PR, not every poll cycle. Does not affect
    the rest of evaluate_pr's decision."""
    if not config.GUARD_ENABLE_P1_STALE_ESCALATION:
        return
    hours = age_s / 3600.0
    if hours < config.GUARD_STALE_P1_HOURS:
        return
    labels = {l.get("name") for l in pr.get("labels", [])}
    if "stale-48h-escalated" in labels:
        return

    number = pr["number"]
    title = pr.get("title", "")
    url = pr.get("html_url", "")
    msg = (
        f"PR lifecycle guard: `{repo}` #{number} \"{title}\" has been open {hours:.1f}h "
        f"(>= {config.GUARD_STALE_P1_HOURS:.0f}h stale threshold). Needs human triage.\n{url}"
    )
    github_client.add_labels(client, repo, number, ["stale-48h-escalated"])
    discord_client.post_p1(msg)
    _file_drop_alert(repo, number, title, hours, url)
    metrics.GUARD_P1_ESCALATED_TOTAL.labels(repo=repo).inc()
    db.log_action(repo, number, branch, created_dt, age_s, "n/a", "stale_p1_escalated", "escalate_discord_p1", msg)


def _is_admin_merge_candidate(pr: dict) -> bool:
    author = (pr.get("user") or {}).get("login", "")
    branch = pr["head"]["ref"]
    if author in config.ADMIN_MERGE_AUTHORS:
        return True
    return any(branch.startswith(p) for p in config.ADMIN_MERGE_BRANCH_PREFIXES)


def _is_security_check(name: str) -> bool:
    n = (name or "").lower()
    return any(s in n for s in config.SECURITY_CHECK_SUBSTRINGS)


def _maybe_admin_merge(client, repo: str, pr: dict, sha: str, age_s: int, created_dt: datetime, branch: str):
    """Safe-pattern admin merge: only fires when every NON-security check
    is green, the ONLY red checks are security scanners, and their open
    code-scanning severities are all below the block-list. enforce_admins
    is toggled off only for the merge call and always restored (finally),
    so the bypass window is scoped to a single API call."""
    if not config.GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED:
        return None
    if not _is_admin_merge_candidate(pr):
        return None

    number = pr["number"]
    runs = github_client.list_check_runs(client, repo, sha)
    if not runs:
        return None  # nothing to evaluate here -- normal age-band logic handles it

    non_security = [r for r in runs if not _is_security_check(r.get("name"))]
    security = [r for r in runs if _is_security_check(r.get("name"))]
    if not security:
        return None  # no security checks at all -- not this path's job

    non_security_ok = all(
        r.get("status") == "completed" and r.get("conclusion") in ("success", "skipped", "neutral")
        for r in non_security
    )
    if not non_security_ok:
        return None  # a non-security check is red or still running -- not eligible

    security_red = [
        r for r in security
        if r.get("status") == "completed" and r.get("conclusion") not in ("success", "skipped", "neutral")
    ]
    if not security_red:
        return None  # security all green too -- the normal merge path already handles this PR

    severities = github_client.list_code_scanning_alert_severities(client, repo, number)
    if severities is None:
        detail = "admin-merge eligible pattern but code-scanning severity lookup failed -- failing safe, not merging"
        db.log_action(repo, number, branch, created_dt, age_s, "failure", "admin_merge_skipped", "severity_unknown", detail)
        return {"number": number, "decision": "admin_merge_skipped", "action": "severity_unknown", "detail": detail}

    if any(sev in config.ADMIN_MERGE_BLOCK_SEVERITIES for sev in severities):
        detail = (
            f"admin-merge blocked: open severities {sorted(set(severities))} intersect "
            f"block-list {sorted(config.ADMIN_MERGE_BLOCK_SEVERITIES)}"
        )
        db.log_action(repo, number, branch, created_dt, age_s, "failure", "admin_merge_skipped", "severity_too_high", detail)
        return {"number": number, "decision": "admin_merge_skipped", "action": "severity_too_high", "detail": detail}

    base_branch = pr.get("base", {}).get("ref", "main")
    disabled = github_client.set_enforce_admins(client, repo, base_branch, enabled=False)
    try:
        if not disabled:
            detail = "admin-merge eligible but failed to toggle enforce_admins off -- not merging"
            db.log_action(repo, number, branch, created_dt, age_s, "failure", "admin_merge_skipped", "enforce_admins_toggle_failed", detail)
            return {"number": number, "decision": "admin_merge_skipped", "action": "enforce_admins_toggle_failed", "detail": detail}

        ok, resp_text = github_client.merge_pr(client, repo, number)
        if ok:
            metrics.GUARD_ADMIN_MERGED_TOTAL.labels(repo=repo).inc()
            github_client.delete_branch(client, repo, branch)
            still_there = github_client.branch_exists(client, repo, branch)
            if not still_there:
                metrics.BRANCHES_DELETED_TOTAL.labels(repo=repo).inc()
            detail = (
                f"safe-pattern admin merge: only security checks red "
                f"({sorted({r.get('name') for r in security_red})}), severities "
                f"{sorted(set(severities)) or ['none']} below block-list; enforce_admins "
                f"toggled off for the merge call and restored"
            )
            discord_client.post_info(f"caia-pr-lifecycle-guard: admin-merged `{repo}` #{number} -- {detail}")
            db.log_action(repo, number, branch, created_dt, age_s, "failure", "admin_merge", "merge_bypass_enforce_admins", detail)
            return {"number": number, "decision": "admin_merge", "action": "merge_bypass_enforce_admins", "detail": detail}

        detail = f"admin-merge attempt failed even after enforce_admins toggle: {resp_text[:300]}"
        db.log_action(repo, number, branch, created_dt, age_s, "failure", "admin_merge_failed", "merge_api_error", detail)
        return {"number": number, "decision": "admin_merge_failed", "action": "merge_api_error", "detail": detail}
    finally:
        github_client.set_enforce_admins(client, repo, base_branch, enabled=True)


# --------------------------------------------------------------------------
# Main per-PR decision matrix
# --------------------------------------------------------------------------

def evaluate_pr(client, repo: str, pr: dict, now: datetime, mass_duplicate_numbers: set) -> dict:
    """Apply the age+CI decision matrix to a single PR. Returns a dict
    describing the decision + action taken, for logging/testing."""
    number = pr["number"]
    branch = pr["head"]["ref"]
    sha = pr["head"]["sha"]
    created_iso = pr["created_at"]
    age_s = _age_seconds(created_iso, now)
    age_min = age_s / 60.0
    created_dt = datetime.fromisoformat(created_iso.replace("Z", "+00:00"))
    title = pr.get("title", "")

    if pr.get("draft"):
        decision, action, detail = "skip_draft", "skip", "PR is in draft state; not merge-eligible until marked ready"
        db.log_action(repo, number, branch, created_dt, age_s, "n/a", decision, action, detail)
        return {"number": number, "decision": decision, "action": action, "detail": detail}

    if number in mass_duplicate_numbers:
        decision, action, detail = "mass_duplicate_suspected", "skip_circuit_open", (
            f"withheld from auto-merge: title cluster >= {config.MASS_DUPLICATE_THRESHOLD} "
            f"open PRs in {repo} -- suspected runaway generator, human triage required"
        )
        db.log_action(repo, number, branch, created_dt, age_s, "n/a", decision, action, detail)
        return {"number": number, "decision": decision, "action": action, "detail": detail}

    # CP-17: 48h+ stale P1 -- non-terminal, does not short-circuit the rest.
    _maybe_p1_stale_escalate(client, repo, pr, age_s, created_dt, branch)

    # CP-17: 24h+ stale bot/chore auto-close -- terminal if it fires.
    autoclose_result = _maybe_autoclose(client, repo, pr, age_s, created_dt, branch)
    if autoclose_result is not None:
        return autoclose_result

    # CP-17: safe-pattern admin merge -- terminal if it fires (flag-gated, default off).
    admin_merge_result = _maybe_admin_merge(client, repo, pr, sha, age_s, created_dt, branch)
    if admin_merge_result is not None:
        return admin_merge_result

    ci_status = github_client.get_combined_status(client, repo, sha)
    ci_green = ci_status in ("success", "unknown")  # no checks configured == don't block
    ci_failed = ci_status == "failure"

    def _do_merge(reason: str) -> dict:
        # CP-17: auto-rebase before attempting merge if GitHub reports the
        # branch as behind base -- avoids the 405 Method Not Allowed loop
        # observed in the manual 42->1 cleanup. update-branch is async, so
        # we defer the merge to the next poll cycle rather than racing it.
        if config.GUARD_ENABLE_AUTO_REBASE:
            try:
                detail_pr = github_client.get_pr(client, repo, number)
                if detail_pr.get("mergeable_state") == "behind":
                    rebased = github_client.update_branch(client, repo, number)
                    if rebased:
                        metrics.GUARD_REBASED_TOTAL.labels(repo=repo).inc()
                        rebase_detail = "PR behind base; requested update-branch, deferring merge to next cycle"
                        db.log_action(repo, number, branch, created_dt, age_s, ci_status, "auto_rebase", "update_branch", rebase_detail)
                        return {"number": number, "decision": "auto_rebase_pending", "action": "update_branch", "detail": rebase_detail}
            except Exception as exc:
                logger.warning("auto-rebase pre-check failed repo=%s pr=%s: %s", repo, number, exc)

        ok, resp_text = github_client.merge_pr(client, repo, number)
        if ok:
            metrics.PRS_MERGED_TOTAL.labels(repo=repo).inc()
            deleted = github_client.delete_branch(client, repo, branch)
            still_there = github_client.branch_exists(client, repo, branch)
            if still_there:
                deleted = github_client.delete_branch(client, repo, branch)
                still_there = github_client.branch_exists(client, repo, branch)
            if not still_there:
                metrics.BRANCHES_DELETED_TOTAL.labels(repo=repo).inc()
            action = "auto_merge"
            detail = f"{reason}; branch_deleted={not still_there}"
            db.log_action(repo, number, branch, created_dt, age_s, ci_status, "merge", action, detail)
            if not still_there:
                db.log_action(repo, number, branch, created_dt, age_s, ci_status, "merge", "branch_delete", "verified deleted")
            return {"number": number, "decision": "merge", "action": action, "detail": detail}
        else:
            detail = f"merge attempt failed: {resp_text[:300]}"
            db.log_action(repo, number, branch, created_dt, age_s, ci_status, "merge_failed", "merge_api_error", detail)
            return {"number": number, "decision": "merge_failed", "action": "merge_api_error", "detail": detail}

    def _escalate(severity: str, reason: str) -> dict:
        github_client.add_labels(client, repo, number, ["age-escalated"])
        msg = (
            f"PR lifecycle guard: `{repo}` #{number} \"{title}\" is {age_min:.0f}min old, "
            f"CI={ci_status}. {reason}\n{pr.get('html_url', '')}"
        )
        if severity == "p1":
            discord_client.post_p1(msg)
        else:
            discord_client.post_info(msg)
        metrics.PRS_ESCALATED_TOTAL.labels(repo=repo, severity=severity).inc()
        db.log_action(repo, number, branch, created_dt, age_s, ci_status, f"escalate_{severity}", "escalate_discord", reason)
        return {"number": number, "decision": f"escalate_{severity}", "action": "escalate_discord", "detail": reason}

    # --- age > 30min: P1 regardless of CI, plus refuse-new-PRs-from-branch-pattern is
    # handled by the mass-duplicate breaker above (same branch-pattern class).
    if age_min > config.AGE_P1_MIN:
        if ci_green:
            merge_result = _do_merge(f"age>{config.AGE_P1_MIN}min, CI green -> immediate merge per policy")
            _escalate("p1", "PR exceeded 30min lifecycle SLA before merge completed (now merged)")
            return merge_result
        return _escalate("p1", f"PR exceeded {config.AGE_P1_MIN}min SLA with CI={ci_status}")

    # --- age 25-30min
    if age_min >= config.AGE_ESCALATE_MIN:
        if ci_green:
            return _do_merge(f"age>={config.AGE_ESCALATE_MIN}min, CI green -> immediate merge, no wait")
        return _escalate("high", f"CI failing at age>={config.AGE_ESCALATE_MIN}min")

    # --- age 20-25min
    if age_min >= config.AGE_SKIP_BELOW_MIN:
        if ci_green:
            return _do_merge(f"age {config.AGE_SKIP_BELOW_MIN}-{config.AGE_ESCALATE_MIN}min, CI green -> auto-merge")
        if ci_failed:
            check_summary = f"combined CI status={ci_status} for {repo}#{number} at {sha[:8]}"
            verdict = llm_client.classify_ci_failure(repo, number, title, check_summary)
            github_client.add_comment(
                client, repo, number,
                f"**caia-pr-lifecycle-guard**: CI failure triage ({verdict['action']}) -- {verdict['root_cause']}",
            )
            if verdict["action"] == "retry":
                db.log_action(repo, number, branch, created_dt, age_s, ci_status, "llm_retry", "comment_root_cause", verdict["root_cause"])
                return {"number": number, "decision": "llm_retry", "action": "comment_root_cause", "detail": verdict["root_cause"]}
            return _escalate("medium", f"CI failing, LLM triage=escalate: {verdict['root_cause']}")
        # pending
        db.log_action(repo, number, branch, created_dt, age_s, ci_status, "skip_pending", "skip", "CI still running")
        return {"number": number, "decision": "skip_pending", "action": "skip", "detail": "CI still running"}

    # --- age < 20min
    db.log_action(repo, number, branch, created_dt, age_s, ci_status, "skip_young", "skip", "under 20min lifecycle grace period")
    return {"number": number, "decision": "skip_young", "action": "skip", "detail": "under 20min grace period"}
