"""Discord webhook POST -- reuses the existing webhook (STOL-1080 pattern).
Plain HTTP POST of a pre-formatted string; no AI in the loop.
"""
import logging
from typing import Optional

import httpx

from app import config

logger = logging.getLogger("caia-pr-lifecycle-guard.discord")


def _post(url: str, content: str, client: Optional[httpx.Client] = None) -> bool:
    if not url:
        logger.warning("discord webhook not configured; skipping post. content=%r", content[:200])
        return False
    owns_client = client is None
    c = client or httpx.Client(timeout=config.HTTP_TIMEOUT_SECONDS)
    try:
        resp = c.post(url, json={"content": content[:1900]})
        resp.raise_for_status()
        return True
    except Exception as exc:
        logger.error("discord webhook post failed: %s", exc)
        return False
    finally:
        if owns_client:
            c.close()


def post_info(content: str, client: Optional[httpx.Client] = None) -> bool:
    return _post(config.DISCORD_WEBHOOK_URL, content, client)


def post_p1(content: str, client: Optional[httpx.Client] = None) -> bool:
    return _post(config.DISCORD_WEBHOOK_P1, f"🚨 **P1** {content}", client)
