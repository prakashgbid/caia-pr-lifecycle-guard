"""caia-pr-lifecycle-guard -- CP-17.

Enforces [[pr-branch-30min-lifecycle]] across prakashgbid/caia,
prakashgbid/caia-platform, prakashgbid/stolution. Polls every
GUARD_POLL_INTERVAL_MINUTES (default 5), applies the deterministic
age+CI decision matrix in rules.py, logs every decision to
guard.pr_action, and exposes Prometheus metrics + an hourly-summary
endpoint that caia-hourly-reporter calls into.

No LLM in the control loop -- only a leaf classification call for CI
failures ([[code-first-ai-only-for-decisions]]).
"""
import logging
import statistics
import time
from datetime import datetime, timezone

import httpx
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse

from app import config, db, github_client, metrics, rules

logging.basicConfig(level=config.LOG_LEVEL)
logger = logging.getLogger("caia-pr-lifecycle-guard")

app = FastAPI(title="caia-pr-lifecycle-guard")
scheduler = BackgroundScheduler()

_last_poll = {"epoch": 0.0, "result": None}


def run_poll_cycle() -> dict:
    now = datetime.now(timezone.utc)
    per_repo_results = {}
    all_ages = []
    oldest = {"age_s": -1, "repo": None, "number": None}
    try:
        with httpx.Client(timeout=config.HTTP_TIMEOUT_SECONDS) as client:
            for repo in config.GITHUB_REPOS:
                try:
                    prs = github_client.list_open_prs(client, repo)
                    metrics.OPEN_PRS_GAUGE.labels(repo=repo).set(len(prs))
                    mass_dupes = rules.detect_mass_duplicates(repo, prs)
                    results = []
                    for pr in prs:
                        age_s = (now - datetime.fromisoformat(pr["created_at"].replace("Z", "+00:00"))).total_seconds()
                        all_ages.append(age_s)
                        if age_s > oldest["age_s"]:
                            oldest = {"age_s": age_s, "repo": repo, "number": pr["number"]}
                        results.append(rules.evaluate_pr(client, repo, pr, now, mass_dupes))
                    per_repo_results[repo] = {
                        "open_count": len(prs),
                        "mass_duplicates_flagged": len(mass_dupes),
                        "decisions": results,
                    }
                except Exception as exc:
                    logger.exception("poll failed for repo=%s", repo)
                    per_repo_results[repo] = {"error": str(exc)}
        if all_ages:
            metrics.PR_MEDIAN_AGE_SECONDS.set(statistics.median(all_ages))
            metrics.PR_OLDEST_AGE_SECONDS.set(max(all_ages))
        else:
            metrics.PR_MEDIAN_AGE_SECONDS.set(0)
            metrics.PR_OLDEST_AGE_SECONDS.set(0)
        metrics.POLL_RUNS_TOTAL.labels(status="ok").inc()
        metrics.LAST_POLL_EPOCH.set(time.time())
        result = {"ok": True, "at": now.isoformat(), "repos": per_repo_results, "oldest_open": oldest}
        _last_poll["epoch"] = time.time()
        _last_poll["result"] = result
        logger.info("poll cycle complete: %s", {r: v.get("open_count") for r, v in per_repo_results.items() if isinstance(v, dict)})
        return result
    except Exception as exc:
        logger.exception("poll cycle failed")
        metrics.POLL_RUNS_TOTAL.labels(status="error").inc()
        return {"ok": False, "error": str(exc)}


def run_hourly_sweep() -> dict:
    """CP-17 enhancement: cross-repo hourly sweep. Runs the same
    poll-and-decide cycle as run_poll_cycle, but as its own scheduled job
    so the janitorial rules (auto-close-stale, P1-stale-escalate,
    admin-merge) get a guaranteed hourly pass across all
    config.GITHUB_REPOS independent of the 5-min fast-lifecycle cadence
    (previously this class of cleanup only happened when a human ran it
    manually, repo by repo)."""
    logger.info("hourly cross-repo sweep starting across %s", config.GITHUB_REPOS)
    result = run_poll_cycle()
    logger.info("hourly cross-repo sweep complete")
    return result


@app.on_event("startup")
def _startup():
    db.init_schema()
    scheduler.add_job(
        run_poll_cycle,
        trigger=IntervalTrigger(minutes=config.POLL_INTERVAL_MINUTES),
        id="pr_lifecycle_poll",
        max_instances=1,
        coalesce=True,
    )
    if config.GUARD_ENABLE_HOURLY_SWEEP:
        scheduler.add_job(
            run_hourly_sweep,
            trigger=CronTrigger(minute=config.GUARD_HOURLY_SWEEP_MINUTE),
            id="pr_lifecycle_hourly_sweep",
            max_instances=1,
            coalesce=True,
        )
    scheduler.start()
    logger.info(
        "caia-pr-lifecycle-guard started; polling every %smin across %s; hourly_sweep_enabled=%s",
        config.POLL_INTERVAL_MINUTES, config.GITHUB_REPOS, config.GUARD_ENABLE_HOURLY_SWEEP,
    )


@app.on_event("shutdown")
def _shutdown():
    scheduler.shutdown(wait=False)


@app.get("/healthz")
def healthz():
    return {"ok": True, "last_poll_epoch": _last_poll["epoch"]}


@app.post("/sweep")
def sweep(x_guard_token: str = Header(default="")):
    """Manual trigger -- run a poll cycle immediately (used for the
    post-deploy sweep phase and for on-demand re-checks). Gated by a
    shared-secret header since this endpoint can merge PRs and delete
    branches, and the service binds 0.0.0.0 (network_mode: host)."""
    if config.GUARD_INTERNAL_TOKEN and x_guard_token != config.GUARD_INTERNAL_TOKEN:
        raise HTTPException(status_code=403, detail="invalid or missing X-Guard-Token")
    return run_poll_cycle()


@app.post("/sweep/hourly")
def sweep_hourly(x_guard_token: str = Header(default="")):
    """Manual trigger for the CP-17 cross-repo hourly sweep job (same
    guard token as /sweep -- this can also merge/close/rebase)."""
    if config.GUARD_INTERNAL_TOKEN and x_guard_token != config.GUARD_INTERNAL_TOKEN:
        raise HTTPException(status_code=403, detail="invalid or missing X-Guard-Token")
    return run_hourly_sweep()


@app.get("/status")
def status():
    return JSONResponse(_last_poll["result"] or {"ok": False, "detail": "no poll run yet"})


@app.get("/metrics")
def metrics_endpoint():
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


@app.get("/report/hourly")
def report_hourly():
    """Consumed by caia-hourly-reporter to build the '🔀 PR lifecycle'
    section of the consolidated hourly Discord report."""
    summary = db.hourly_summary()
    result = _last_poll["result"] or {}
    oldest = result.get("oldest_open") or {}
    median_age_s = metrics.PR_MEDIAN_AGE_SECONDS._value.get() if hasattr(metrics.PR_MEDIAN_AGE_SECONDS, "_value") else None
    oldest_minutes = round((oldest.get("age_s") or 0) / 60.0, 1) if oldest.get("age_s", -1) >= 0 else None
    return {
        "median_age_minutes": round((median_age_s or 0) / 60.0, 1),
        "oldest_open": {
            "repo": oldest.get("repo"),
            "number": oldest.get("number"),
            "age_minutes": oldest_minutes,
        } if oldest.get("number") else None,
        "auto_merged": summary["merged"],
        "escalated": summary["escalated"],
        "branches_deleted": summary["branches_deleted"],
        "p1_alerts": summary["p1_alerts"],
    }
