"""or_delegate — STOL-1162 (parent STOL-1034).

Thin, dependency-light SDK for routing bulk/mechanical subagent work
through the LiteLLM proxy to OpenRouter FREE-TIER models, instead of
spending Anthropic subagent reasoning tokens on commodity generation.

This package wraps the same contract as the unmerged STOL-1094
`python/caia-llm-delegator` library (retry ladder, cost==0 verification,
DelegationError-on-failure — never a silently fabricated success) but:
  - points at the live in-cluster LiteLLM service
    (http://litellm.stolution-ai.svc.cluster.local:4000), verified live
    on s903 2026-08-20 (STOL-1094's doc claimed no proxy was deployed —
    that was stale; a k8s Deployment in namespace stolution-ai has been
    running for 200+ days).
  - uses the *live* OpenRouter free-tier catalog (fetched from
    https://openrouter.ai/api/v1/models, filtered to ":free" suffix) as
    of 2026-08-20, since several models named in earlier drafts
    (deepseek-r1-free, qwen-coder-free literal names, llama-3.3-free,
    mistral-nemo-free, gemini-2-flash-thinking-free as upstream IDs) have
    been rotated out of OpenRouter's free tier. The alias names below are
    kept stable; only the upstream model they map to changes over time —
    see the litellm-config ConfigMap in namespace stolution-ai for the
    current mapping (single source of truth, mirrored here for offline
    dev use).

Usage
-----
    from or_delegate import delegate

    response = delegate(
        model="qwen-coder-free",
        task="Write a Python function that reverses a string.",
        context={"existing.py": "..."},
        output_format="python",
        max_tokens=4000,
    )
    print(response.content)
    assert response.cost == 0.0
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger("or_delegate")

DEFAULT_BASE_URL = os.environ.get(
    "LITELLM_BASE_URL", "http://litellm.stolution-ai.svc.cluster.local:4000"
)

# Alias -> fallback ladder (aliases are the LiteLLM `model_name` entries in
# the litellm-config ConfigMap, namespace stolution-ai). Keep in sync with
# that ConfigMap; it is the runtime source of truth.
FALLBACK_LADDER: tuple[str, ...] = (
    "deepseek-r1-free",
    "qwen-coder-free",
    "llama-3.3-free",
    "mistral-nemo-free",
    "gemini-2-flash-thinking-free",
)

TASK_TYPE_MODEL_MAP: dict[str, str] = {
    "code_gen": "qwen-coder-free",
    "test_gen": "qwen-coder-free",
    "reasoning": "deepseek-r1-free",
    "doc_write": "gemini-2-flash-thinking-free",
    "ticket_draft": "gemini-2-flash-thinking-free",
    "summarize": "mistral-nemo-free",
    "long_context": "mistral-nemo-free",
}

RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class DelegationError(RuntimeError):
    """Raised when free-tier delegation fails across the whole fallback
    ladder, or when the proxy returns something that cannot be trusted
    (malformed JSON, or a non-zero cost claiming to be free-tier)."""


@dataclass(frozen=True)
class DelegationResult:
    content: str
    model: str
    cost: float
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    attempts: int
    raw: dict[str, Any] = field(repr=False)


def _resolve_api_key() -> str:
    """Never hardcode. Read LITELLM_API_KEY from env, or fall back to the
    live k8s secret (ESO-synced from Vault secret/stolution/prod/litellm).
    Matches [[all-credentials-in-vault]]."""
    env_key = os.environ.get("LITELLM_API_KEY")
    if env_key:
        return env_key
    try:
        out = subprocess.run(
            [
                "kubectl", "get", "secret", "litellm-provider-keys",
                "-n", "stolution-ai",
                "-o", "jsonpath={.data.master_key}",
            ],
            check=True, capture_output=True, text=True, timeout=10,
        ).stdout
        import base64
        return base64.b64decode(out).decode()
    except Exception as exc:  # pragma: no cover - environment dependent
        raise DelegationError(
            f"could not resolve LITELLM_API_KEY from env or kubectl secret lookup: {exc!r}"
        ) from exc


def _candidate_models(model: str) -> list[str]:
    ordered = [model] + [m for m in FALLBACK_LADDER if m != model]
    return ordered


def _parse_response(model: str, payload: dict[str, Any]) -> DelegationResult:
    try:
        choices = payload["choices"]
        content = choices[0]["message"]["content"]
        usage = payload.get("usage", {})
        cost = float(usage.get("cost", 0.0) or 0.0)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise DelegationError(
            f"malformed response from LiteLLM for model={model}: {exc!r} payload={payload!r}"
        ) from exc

    if cost != 0.0:
        raise DelegationError(
            f"free-tier delegation returned non-zero cost={cost} for model={model}; "
            "refusing to trust this as a free-tier route"
        )

    return DelegationResult(
        content=content,
        model=payload.get("model", model),
        cost=cost,
        prompt_tokens=usage.get("prompt_tokens", 0),
        completion_tokens=usage.get("completion_tokens", 0),
        total_tokens=usage.get("total_tokens", 0),
        attempts=1,
        raw=payload,
    )


def _validate_output_format(content: str, output_format: str | None) -> None:
    if output_format is None:
        return
    if output_format == "python":
        compile(content, "<or_delegate-output>", "exec")  # raises SyntaxError if invalid
    elif output_format == "json":
        json.loads(content)
    # other formats: no-op — caller-specific validation belongs in the caller.


def delegate(
    model: str,
    task: str,
    context: dict[str, str] | None = None,
    output_format: str | None = None,
    max_tokens: int = 4000,
    base_url: str | None = None,
    max_retries: int = 2,
    timeout: float = 90.0,
) -> DelegationResult:
    """Delegate a mechanical generation task to a free-tier OpenRouter model
    via the LiteLLM proxy. Raises DelegationError on any failure across the
    full fallback ladder — never returns a fabricated/guessed result."""
    base_url = base_url or DEFAULT_BASE_URL
    api_key = _resolve_api_key()

    prompt = task
    if context:
        parts = [prompt, ""]
        for name, body in context.items():
            parts.append(f"--- {name} ---\n{body}")
        prompt = "\n".join(parts)

    payload_template = {
        "messages": [
            {
                "role": "system",
                "content": "You are a mechanical code-gen/doc-gen assistant. "
                "Produce only the requested output, no commentary.",
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }

    attempts = 0
    last_error: Exception | None = None
    with httpx.Client(timeout=timeout) as client:
        for candidate in _candidate_models(model):
            for _ in range(max_retries + 1):
                attempts += 1
                try:
                    resp = client.post(
                        f"{base_url}/v1/chat/completions",
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {api_key}",
                        },
                        json={"model": candidate, **payload_template},
                    )
                except httpx.HTTPError as exc:
                    last_error = exc
                    logger.warning("or_delegate: network error model=%s: %r", candidate, exc)
                    time.sleep(1)
                    continue

                if resp.status_code == 200:
                    try:
                        result = _parse_response(candidate, resp.json())
                        _validate_output_format(result.content, output_format)
                    except (DelegationError, SyntaxError, json.JSONDecodeError) as exc:
                        last_error = exc
                        logger.warning(
                            "or_delegate: response validation failed model=%s: %r", candidate, exc
                        )
                        continue
                    return DelegationResult(**{**result.__dict__, "attempts": attempts})

                last_error = DelegationError(
                    f"HTTP {resp.status_code} from model={candidate}: {resp.text[:500]}"
                )
                if resp.status_code in RETRYABLE_STATUS_CODES:
                    time.sleep(1)
                    continue
                break  # non-retryable status -> move to next model in ladder

    raise DelegationError(
        f"delegation failed across full fallback ladder after {attempts} attempts; "
        f"last_error={last_error!r}"
    )


__all__ = [
    "delegate",
    "DelegationError",
    "DelegationResult",
    "FALLBACK_LADDER",
    "TASK_TYPE_MODEL_MAP",
]
