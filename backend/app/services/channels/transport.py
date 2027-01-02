"""Outbound HTTPS for channel replies - the one place adapters reach the network.

Hosts are fixed per adapter (never taken from a request or a stored value), so a
channel link cannot be turned into an SSRF primitive. Tests replace `post_json` and
`get_json`.
"""

import logging
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

ALLOWED_HOSTS = frozenset(
    {"slack.com", "open.feishu.cn", "open.larksuite.com"}
)


def _check_host(url: str) -> None:
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme != "https" or host not in ALLOWED_HOSTS:
        raise ValueError(f"channel replies may not go to {host!r}")


def _body(url: str, response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        logger.warning(
            "channel reply to %s returned non-JSON (HTTP %s)",
            urlparse(url).hostname, response.status_code,
        )
        return {}
    return body if isinstance(body, dict) else {}


def post_json(
    url: str, payload: dict[str, Any], headers: dict[str, str] | None = None
) -> dict[str, Any]:
    """POST JSON, return the decoded JSON body ({} when it is not JSON)."""
    _check_host(url)
    return _body(url, httpx.post(url, json=payload, headers=headers or {}, timeout=10.0))


def get_json(url: str, headers: dict[str, str] | None = None) -> dict[str, Any]:
    """GET, with the same hosts and the same answer as `post_json`."""
    _check_host(url)
    return _body(url, httpx.get(url, headers=headers or {}, timeout=10.0))
