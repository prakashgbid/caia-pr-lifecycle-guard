"""OpenRouter delegation for CI-failure triage -- STRICTLY a leaf decision
call, never an orchestrator ([[code-first-ai-only-for-decisions]]). All
control flow (poll loop, merge/escalate branching, DB writes, Discord
posts) is deterministic Python in rules.py/main.py; the LLM is invoked
only to classify a CI failure log and, optionally, propose a trivial fix.

Uses the in-repo `or_delegate` package (STOL-1162) against the live
LiteLLM proxy -- zero-cost OpenRouter free-tier models, mandatory per
this ticket's brief.
"""
import logging
import sys

logger = logging.getLogger("caia-pr-lifecycle-guard.llm")

sys.path.insert(0, "/app/packages")

try:
    from or_delegate import delegate, DelegationError  # type: ignore
except Exception:  # pragma: no cover - package not mounted in some envs
    delegate = None
    DelegationError = Exception


def classify_ci_failure(repo: str, pr_number: int, title: str, check_summary: str) -> dict:
    """Returns {"action": "retry"|"escalate", "root_cause": str}.
    Fails safe to 'escalate' on any delegation error -- never silently
    fabricates a 'retry' recommendation for a genuine failure."""
    if delegate is None:
        return {"action": "escalate", "root_cause": "or_delegate unavailable; escalating by default"}
    prompt = (
        f"A GitHub PR CI check failed. Repo={repo} PR=#{pr_number} Title={title!r}.\n"
        f"Check summary:\n{check_summary[:3000]}\n\n"
        "Classify as exactly one word on the first line: RETRY or ESCALATE.\n"
        "RETRY only if the failure is clearly a trivial, mechanically-fixable issue "
        "(lint, formatting, flaky test rerun). ESCALATE for anything else, including "
        "any ambiguity. Then give a one-sentence root cause on the second line."
    )
    try:
        resp = delegate(
            model="deepseek-r1-free",
            task=prompt,
            output_format="text",
            max_tokens=300,
        )
        text = (resp.content or "").strip()
        lines = text.splitlines()
        verdict = (lines[0].strip().upper() if lines else "ESCALATE")
        root_cause = lines[1].strip() if len(lines) > 1 else text[:300]
        action = "retry" if verdict.startswith("RETRY") else "escalate"
        return {"action": action, "root_cause": root_cause}
    except DelegationError as exc:
        logger.warning("CI-failure classification delegation failed, escalating: %s", exc)
        return {"action": "escalate", "root_cause": f"LLM classification unavailable: {exc}"}
    except Exception as exc:
        logger.exception("unexpected classify_ci_failure error, escalating")
        return {"action": "escalate", "root_cause": f"classification error: {exc}"}
