"""Tests for the CP-17 enhancement (2026-08-22): auto-close-stale,
auto-rebase, P1-stale-escalate, and safe-pattern admin-merge.

Test-case scaffolding drafted via OpenRouter (openrouter-nemotron-super-free,
free tier, cost=0 -- qwen-coder-free/llama-3.3-free are no longer live in
the LiteLLM free catalog as of 2026-08-22; nemotron-super was the working
substitute per /v1/models) then hand-verified/finalized here, since the
delegation call was interrupted by an SSH/network drop mid-session and a
correct, deterministic test suite matters more than the exact model used
to draft it ([[code-first-ai-only-for-decisions]]: the LLM is a drafting
leaf, not the source of truth -- every assertion below was reviewed).

No real HTTP/DB -- app.rules.github_client/discord_client/db/metrics are
monkeypatched to MagicMocks.
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from app import rules


def _pr(**overrides):
    base = {
        "number": 101,
        "title": "Some PR",
        "user": {"login": "someone-else"},
        "head": {"ref": "feat/other-thing", "sha": "deadbeef"},
        "base": {"ref": "main"},
        "labels": [],
        "html_url": "https://github.com/prakashgbid/caia-platform/pull/101",
        "created_at": "2026-08-20T00:00:00Z",
        "draft": False,
    }
    base.update(overrides)
    return base


@pytest.fixture
def fake_gh(monkeypatch):
    fake = MagicMock()
    fake.close_pr.return_value = True
    fake.delete_branch.return_value = True
    fake.branch_exists.return_value = False
    fake.merge_pr.return_value = (True, "ok")
    fake.set_enforce_admins.return_value = True
    monkeypatch.setattr(rules, "github_client", fake)
    return fake


@pytest.fixture
def fake_discord(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(rules, "discord_client", fake)
    return fake


@pytest.fixture
def fake_db(monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(rules, "db", fake)
    return fake


@pytest.fixture
def fake_metrics(monkeypatch):
    fake = MagicMock()
    # emulate labels(...).inc() chain
    fake.GUARD_AUTO_CLOSED_TOTAL.labels.return_value.inc = MagicMock()
    fake.GUARD_REBASED_TOTAL.labels.return_value.inc = MagicMock()
    fake.GUARD_P1_ESCALATED_TOTAL.labels.return_value.inc = MagicMock()
    fake.GUARD_ADMIN_MERGED_TOTAL.labels.return_value.inc = MagicMock()
    fake.BRANCHES_DELETED_TOTAL.labels.return_value.inc = MagicMock()
    monkeypatch.setattr(rules, "metrics", fake)
    return fake


@pytest.fixture(autouse=True)
def _wire(fake_gh, fake_discord, fake_db, fake_metrics):
    yield


CREATED = datetime(2026, 8, 20, 0, 0, 0, tzinfo=timezone.utc)


# --------------------------------------------------------------------
# 1. Auto-close: dependabot / chore / branch-age-cleanup after 24h
# --------------------------------------------------------------------

def test_is_autoclose_candidate_dependabot():
    pr = _pr(user={"login": "dependabot[bot]"})
    ok, reason = rules._is_autoclose_candidate(pr)
    assert ok is True
    assert reason.startswith("author=")


def test_is_autoclose_candidate_chore_branch():
    pr = _pr(head={"ref": "chore/bump-deps", "sha": "x"})
    ok, reason = rules._is_autoclose_candidate(pr)
    assert ok is True
    assert reason.startswith("branch_prefix=")


def test_is_autoclose_candidate_normal_feat_branch_is_not_a_candidate():
    pr = _pr(head={"ref": "feat/some-feature", "sha": "x"}, user={"login": "prakashgbid"})
    ok, reason = rules._is_autoclose_candidate(pr)
    assert ok is False
    assert reason == ""


def test_maybe_autoclose_dependabot_older_than_24h_closes(fake_gh, fake_db, fake_metrics):
    pr = _pr(user={"login": "dependabot[bot]"}, head={"ref": "dependabot/pip/foo", "sha": "x"})
    result = rules._maybe_autoclose(client=object(), repo="prakashgbid/caia", pr=pr,
                                     age_s=90000, created_dt=CREATED, branch="dependabot/pip/foo")
    assert result is not None
    assert result["decision"] == "auto_close_stale"
    fake_gh.close_pr.assert_called_once()
    fake_gh.delete_branch.assert_called_once()
    fake_metrics.GUARD_AUTO_CLOSED_TOTAL.labels.assert_called_once()


def test_maybe_autoclose_chore_branch_younger_than_24h_is_noop(fake_gh):
    pr = _pr(head={"ref": "chore/bump-deps", "sha": "x"})
    result = rules._maybe_autoclose(client=object(), repo="prakashgbid/caia", pr=pr,
                                     age_s=3600, created_dt=CREATED, branch="chore/bump-deps")
    assert result is None
    fake_gh.close_pr.assert_not_called()


def test_maybe_autoclose_disabled_flag_is_noop(monkeypatch, fake_gh):
    monkeypatch.setattr(rules.config, "GUARD_ENABLE_AUTO_CLOSE_STALE", False)
    pr = _pr(user={"login": "dependabot[bot]"})
    result = rules._maybe_autoclose(client=object(), repo="prakashgbid/caia", pr=pr,
                                     age_s=999999, created_dt=CREATED, branch="dependabot/pip/foo")
    assert result is None
    fake_gh.close_pr.assert_not_called()


# --------------------------------------------------------------------
# 2. P1 stale escalation at 48h, deduped via label
# --------------------------------------------------------------------

def test_p1_stale_escalation_fires_once_without_label(fake_gh, fake_discord, fake_metrics):
    pr = _pr(labels=[])
    rules._maybe_p1_stale_escalate(client=object(), repo="prakashgbid/stolution", pr=pr,
                                    age_s=180000, created_dt=CREATED, branch="feat/other-thing")
    fake_discord.post_p1.assert_called_once()
    fake_gh.add_labels.assert_called_once()
    call_args = fake_gh.add_labels.call_args[0]
    assert call_args[1:] == ("prakashgbid/stolution", 101, ["stale-48h-escalated"])
    fake_metrics.GUARD_P1_ESCALATED_TOTAL.labels.assert_called_once()


def test_p1_stale_escalation_deduped_when_already_labeled(fake_discord):
    pr = _pr(labels=[{"name": "stale-48h-escalated"}])
    rules._maybe_p1_stale_escalate(client=object(), repo="prakashgbid/stolution", pr=pr,
                                    age_s=200000, created_dt=CREATED, branch="feat/other-thing")
    fake_discord.post_p1.assert_not_called()


def test_p1_stale_escalation_below_threshold_is_noop(fake_discord):
    pr = _pr(labels=[])
    rules._maybe_p1_stale_escalate(client=object(), repo="prakashgbid/stolution", pr=pr,
                                    age_s=3600, created_dt=CREATED, branch="feat/other-thing")
    fake_discord.post_p1.assert_not_called()


# --------------------------------------------------------------------
# 3. Safe-pattern admin merge (security-red only, severity below block-list)
# --------------------------------------------------------------------

def test_is_admin_merge_candidate_author_match():
    assert rules._is_admin_merge_candidate(_pr(user={"login": "prakashgbid"})) is True


def test_is_admin_merge_candidate_branch_prefix_match():
    pr = _pr(user={"login": "someone-else"}, head={"ref": "feat/caia-foo", "sha": "x"})
    assert rules._is_admin_merge_candidate(pr) is True


def test_is_admin_merge_candidate_no_match():
    pr = _pr(user={"login": "someone-else"}, head={"ref": "feat/other", "sha": "x"})
    assert rules._is_admin_merge_candidate(pr) is False


def _security_red_checkruns():
    return [
        {"name": "ci", "status": "completed", "conclusion": "success"},
        {"name": "CodeQL", "status": "completed", "conclusion": "failure"},
    ]


def test_admin_merge_disabled_by_default_flag_is_noop(monkeypatch, fake_gh):
    # default posture: flag OFF
    assert rules.config.GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED is False
    pr = _pr(user={"login": "prakashgbid"})
    result = rules._maybe_admin_merge(client=object(), repo="prakashgbid/caia", pr=pr, sha="x",
                                       age_s=100, created_dt=CREATED, branch="feat/other-thing")
    assert result is None
    fake_gh.merge_pr.assert_not_called()


def test_admin_merge_low_severity_merges_and_restores_enforce_admins(monkeypatch, fake_gh, fake_metrics):
    monkeypatch.setattr(rules.config, "GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED", True)
    fake_gh.list_check_runs.return_value = _security_red_checkruns()
    fake_gh.list_code_scanning_alert_severities.return_value = ["low"]

    pr = _pr(user={"login": "prakashgbid"})
    result = rules._maybe_admin_merge(client=object(), repo="prakashgbid/caia", pr=pr, sha="x",
                                       age_s=100, created_dt=CREATED, branch="feat/other-thing")

    assert result is not None
    assert result["decision"] == "admin_merge"
    fake_gh.merge_pr.assert_called_once()
    enforce_calls = [c.kwargs.get("enabled", c.args[-1] if c.args else None) for c in fake_gh.set_enforce_admins.call_args_list]
    assert enforce_calls[0] is False
    assert enforce_calls[-1] is True
    fake_metrics.GUARD_ADMIN_MERGED_TOTAL.labels.assert_called_once()


def test_admin_merge_high_severity_blocks_merge(monkeypatch, fake_gh):
    monkeypatch.setattr(rules.config, "GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED", True)
    fake_gh.list_check_runs.return_value = _security_red_checkruns()
    fake_gh.list_code_scanning_alert_severities.return_value = ["critical"]

    pr = _pr(user={"login": "prakashgbid"})
    result = rules._maybe_admin_merge(client=object(), repo="prakashgbid/caia", pr=pr, sha="x",
                                       age_s=100, created_dt=CREATED, branch="feat/other-thing")

    assert result is not None
    assert result["decision"] == "admin_merge_skipped"
    fake_gh.merge_pr.assert_not_called()


def test_admin_merge_unknown_severity_fails_safe(monkeypatch, fake_gh):
    monkeypatch.setattr(rules.config, "GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED", True)
    fake_gh.list_check_runs.return_value = _security_red_checkruns()
    fake_gh.list_code_scanning_alert_severities.return_value = None

    pr = _pr(user={"login": "prakashgbid"})
    result = rules._maybe_admin_merge(client=object(), repo="prakashgbid/caia", pr=pr, sha="x",
                                       age_s=100, created_dt=CREATED, branch="feat/other-thing")

    assert result["decision"] == "admin_merge_skipped"
    fake_gh.merge_pr.assert_not_called()


def test_admin_merge_non_security_check_red_returns_none(monkeypatch, fake_gh):
    monkeypatch.setattr(rules.config, "GUARD_ENABLE_ADMIN_MERGE_SECURITY_RED", True)
    fake_gh.list_check_runs.return_value = [
        {"name": "ci", "status": "completed", "conclusion": "failure"},
        {"name": "CodeQL", "status": "completed", "conclusion": "failure"},
    ]

    pr = _pr(user={"login": "prakashgbid"})
    result = rules._maybe_admin_merge(client=object(), repo="prakashgbid/caia", pr=pr, sha="x",
                                       age_s=100, created_dt=CREATED, branch="feat/other-thing")

    assert result is None
    fake_gh.merge_pr.assert_not_called()


def test_admin_merge_no_candidate_is_none(fake_gh):
    pr = _pr(user={"login": "someone-else"}, head={"ref": "feat/other", "sha": "x"})
    result = rules._maybe_admin_merge(client=object(), repo="prakashgbid/caia", pr=pr, sha="x",
                                       age_s=100, created_dt=CREATED, branch="feat/other")
    assert result is None
