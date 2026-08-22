"""Prometheus metrics for caia-pr-lifecycle-guard."""
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

PRS_MERGED_TOTAL = Counter("guard_prs_merged_total", "Total PRs auto-merged", ["repo"])
PRS_ESCALATED_TOTAL = Counter("guard_prs_escalated_total", "Total PRs escalated to Discord", ["repo", "severity"])
BRANCHES_DELETED_TOTAL = Counter("guard_branches_deleted_total", "Total branches auto-deleted", ["repo"])
CIRCUIT_BREAKER_TRIPS_TOTAL = Counter("guard_circuit_breaker_trips_total", "Mass-duplicate circuit breaker trips", ["repo"])
PR_MEDIAN_AGE_SECONDS = Gauge("guard_pr_median_age_seconds", "Median age (seconds) of currently open PRs")
PR_OLDEST_AGE_SECONDS = Gauge("guard_pr_oldest_age_seconds", "Age (seconds) of the oldest open PR")
POLL_RUNS_TOTAL = Counter("guard_poll_runs_total", "Total poll cycles", ["status"])
LAST_POLL_EPOCH = Gauge("guard_last_poll_epoch", "Unix epoch of the last completed poll")
OPEN_PRS_GAUGE = Gauge("guard_open_prs", "Currently open PRs", ["repo"])
GUARD_AUTO_CLOSED_TOTAL = Counter("guard_auto_closed_total", "Total stale bot/chore PRs auto-closed", ["repo", "reason"])
GUARD_REBASED_TOTAL = Counter("guard_rebased_total", "Total PRs auto-rebased (update-branch) before merge", ["repo"])
GUARD_P1_ESCALATED_TOTAL = Counter("guard_p1_escalated_total", "Total 48h+ stale-PR P1 escalations", ["repo"])
GUARD_ADMIN_MERGED_TOTAL = Counter("guard_admin_merged_total", "Total safe-pattern admin merges (security-red bypass)", ["repo"])


def render() -> tuple:
    return generate_latest(), CONTENT_TYPE_LATEST
