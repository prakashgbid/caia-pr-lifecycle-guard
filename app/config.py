"""Runtime configuration for caia-pr-lifecycle-guard (CAIA-<TBD>, CP-17).

Enforces [[pr-branch-30min-lifecycle]]: every PR merges within 30 min of
open, branch deleted after. Pure config module -- env-overridable, no
secrets literal here ([[all-credentials-in-vault]]).
"""
import os


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPOS = [
    r.strip()
    for r in os.environ.get(
        "GITHUB_REPOS", "prakashgbid/caia,prakashgbid/caia-platform,prakashgbid/stolution"
    ).split(",")
    if r.strip()
]

DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL") or os.environ.get("DISCORD_WEBHOOK_INFO", "")
DISCORD_WEBHOOK_P1 = os.environ.get("DISCORD_WEBHOOK_P1") or DISCORD_WEBHOOK_URL

DATABASE_URL = os.environ.get("DATABASE_URL", "")

HTTP_TIMEOUT_SECONDS = _float("GUARD_HTTP_TIMEOUT_SECONDS", 30.0)

# Poll cadence (APScheduler interval trigger, minutes).
POLL_INTERVAL_MINUTES = _int("GUARD_POLL_INTERVAL_MINUTES", 5)
HOURLY_REPORT_MINUTE = os.environ.get("GUARD_HOURLY_REPORT_MINUTE", "0")

# Age thresholds (minutes) -- [[pr-branch-30min-lifecycle]].
AGE_SKIP_BELOW_MIN = _int("GUARD_AGE_SKIP_BELOW_MIN", 20)
AGE_ESCALATE_MIN = _int("GUARD_AGE_ESCALATE_MIN", 25)
AGE_P1_MIN = _int("GUARD_AGE_P1_MIN", 30)

# Circuit breaker: >= this many open PRs in one repo sharing a
# normalized title within the lookback window is treated as a suspected
# runaway-loop signature (same 4-layer defense doctrine as
# [[runaway-loop-guard]]) -- auto-merge is suspended for the group and a
# single batched P1 escalation fires instead of N individual merges.
MASS_DUPLICATE_THRESHOLD = _int("GUARD_MASS_DUPLICATE_THRESHOLD", 8)

# OpenRouter delegation (mandatory -- [[event-driven-orchestration-preference]]
# code-first-ai-only-for-decisions): LLM is a leaf decision call, never the
# orchestrator. Used only to classify CI failures (retry-worth-a-fix vs
# escalate) in the 20-25min age band.
OR_DELEGATE_CI_CLASSIFY_MODEL = os.environ.get("GUARD_CI_CLASSIFY_MODEL", "deepseek-r1-free")
OR_DELEGATE_CODE_FIX_MODEL = os.environ.get("GUARD_CODE_FIX_MODEL", "qwen-coder-free")

# Jira
JIRA_BASE_URL = os.environ.get("JIRA_BASE_URL", "https://thivaan.atlassian.net")
JIRA_PROJECT_KEY = os.environ.get("JIRA_PROJECT_KEY", "CAIA")
ATLASSIAN_EMAIL = os.environ.get("ATLASSIAN_EMAIL", "")
ATLASSIAN_API_TOKEN = os.environ.get("ATLASSIAN_API_TOKEN", "")

API_PORT = _int("GUARD_API_PORT", 9170)
LOG_LEVEL = os.environ.get("GUARD_LOG_LEVEL", "INFO")

# Shared-secret gate on mutating endpoints (/sweep) -- this service binds
# 0.0.0.0 under network_mode: host (required for LiteLLM ClusterIP + peer
# service reachability, same as matrix-view); this is the cheap mitigation
# for that exposure until a proper internal-mTLS/ingress story lands.
GUARD_INTERNAL_TOKEN = os.environ.get("GUARD_INTERNAL_TOKEN", "")

# --- CP-17 enhancement (2026-08-22): janitorial + admin-merge automation.
# Each behavior is behind its own flag for safe incremental rollout --
# defaults reflect the safest posture (destructive/bypass actions default
# OFF; non-destructive automation defaults ON).
GUARD_ENABLE_AUTO_CLOSE_STALE = os.environ.get("GUARD_ENABLE_AUTO_CLOSE_STALE", "true").lower() == "true"
GUARD_ENABLE_AUTO_REBASE = os.environ.get("GUARD_ENABLE_AUTO_REBASE", "true").lower() == "true"
GUARD_ENABLE_P1_STALE_ESCALATION = os.environ.get("GUARD_ENABLE_P1_STALE_ESCALATION", "true").lower() == "true"
# Bypasses branch-protection enforce_admins for a narrow safe-pattern window
# -- defaults OFF until proven in shadow mode (highest-blast-radius addition
# in this batch).
GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED = os.environ.get("GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED", "false").lower() == "true"
GUARD_ENABLE_HOURLY_SWEEP = os.environ.get("GUARD_ENABLE_HOURLY_SWEEP", "true").lower() == "true"

GUARD_STALE_AUTOCLOSE_HOURS = _float("GUARD_STALE_AUTOCLOSE_HOURS", 24.0)
GUARD_STALE_P1_HOURS = _float("GUARD_STALE_P1_HOURS", 48.0)

AUTOCLOSE_AUTHORS = [
    a.strip() for a in os.environ.get("GUARD_AUTOCLOSE_AUTHORS", "dependabot[bot]").split(",") if a.strip()
]
AUTOCLOSE_BRANCH_PREFIXES = [
    p.strip() for p in os.environ.get("GUARD_AUTOCLOSE_BRANCH_PREFIXES", "chore/,branch-age-cleanup/").split(",")
    if p.strip()
]

ADMIN_MERGE_AUTHORS = [
    a.strip() for a in os.environ.get("GUARD_ADMIN_MERGE_AUTHORS", "prakashgbid").split(",") if a.strip()
]
ADMIN_MERGE_BRANCH_PREFIXES = [
    p.strip() for p in os.environ.get("GUARD_ADMIN_MERGE_BRANCH_PREFIXES", "feat/caia-,fix/caia-").split(",")
    if p.strip()
]
SECURITY_CHECK_SUBSTRINGS = [
    s.strip().lower() for s in os.environ.get("GUARD_SECURITY_CHECK_SUBSTRINGS", "codeql,trivy,semgrep").split(",")
    if s.strip()
]
ADMIN_MERGE_BLOCK_SEVERITIES = {
    s.strip().lower()
    for s in os.environ.get("GUARD_ADMIN_MERGE_BLOCK_SEVERITIES", "critical,high").split(",")
    if s.strip()
}

GUARD_HOURLY_SWEEP_MINUTE = _int("GUARD_HOURLY_SWEEP_MINUTE", 0)

# File-drop mirror of P1 stale escalations, consumed by caia-hourly-reporter's
# monitor_alerts.py novelty-dedup scanner (2026-08-21 monitor-noise-fix
# pattern). Best-effort secondary channel only -- primary channel is the
# direct Discord webhook post in discord_client.py, which this service
# already has via Vault (unlike the Cowork monitors that pattern was built
# for). Silently no-ops if the mount isn't present.
MONITOR_ALERTS_DIR = os.environ.get("MONITOR_ALERTS_DIR", "/monitor-alerts")
