"""User names and passwords inside URLs (``https://user:password@host/``).

They are hidden wherever a stored URL is shown or logged, never where it is used. An agent
spec that was read with hidden ones and is saved again gets the stored ones back
(:func:`restore_spec`), so the mask itself is never stored.
"""

import copy
import json
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import SplitResult, urlsplit

from app.core.errors import AppError

MASK = "***"

# A value that is one URL: everything up to the last "@" before the path.
_URL = re.compile(r"^([^:/?#]*)://([^/?#]*)@([^/?#]*)(.*)$", re.DOTALL)
# URLs inside other text: a quote, a backslash or a space ends one.
_IN_TEXT = re.compile(r"""://([^/?#\s"'`<>\\]+)@([^/?#\s"'`<>\\@]*)([^\s"'`<>\\]*)""")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*$")

# The one ``env`` key that holds MCP server addresses (container agents, a JSON text).
_MCP_ENV = "LAUNCHPAD_MCP_SERVERS"


class HiddenCredentialsError(AppError):
    """A spec was saved with a hidden user name and password that cannot be restored."""

    def __init__(self, where: str):
        super().__init__(
            "agent.hidden_credentials",
            f"the user name and password in the URL of {where} are hidden ({MASK}) and can only "
            "be kept for the same server — enter the complete URL",
            {"where": where},
            status_code=422,
        )


def split_url(url: str | None) -> SplitResult | None:
    """``urlsplit``, or None for a URL it refuses. Its error quotes the user name and
    password, so it must not be left unhandled."""
    try:
        return urlsplit(url or "")
    except ValueError:
        return None


def mask_url(url: Any) -> Any:
    """``url`` with its user name and password hidden; any other value as it is."""
    if not isinstance(url, str):
        return url
    return _URL.sub(lambda m: f"{m[1]}://{MASK}@{m[3]}{m[4]}", url)


def mask_text(text: str, known: Iterable[str] = ()) -> str:
    """``text`` with them hidden in every URL in it. ``known``: URLs that may be in it,
    whose password may contain what would otherwise end a URL in a text."""
    for url in known:
        if found := _URL.match(url):
            for form in {found[2], repr(found[2])[1:-1], json.dumps(found[2])[1:-1]}:
                text = text.replace(f"://{form}@", f"://{MASK}@")
    return _IN_TEXT.sub(lambda m: f"://{MASK}@{m[2]}{m[3]}", text)


# ── agent specs ──────────────────────────────────────────────────────────────


def tool_urls(spec: dict[str, Any] | None) -> list[str]:
    """The addresses of a stored spec's MCP and REST tools."""
    tools = (spec or {}).get("tools")
    urls = [
        (tool.get("config") or {}).get("url")
        for tool in (tools if isinstance(tools, list) else []) if isinstance(tool, dict)
    ]
    return [url for url in urls if isinstance(url, str)]


def _mask_tool(tool: Any) -> Any:
    config = tool.get("config") if isinstance(tool, dict) else None
    if not isinstance(config, dict) or "url" not in config:
        return tool
    return {**tool, "config": {**config, "url": mask_url(config["url"])}}


def mask_spec(spec: dict[str, Any] | None, known: Iterable[str] = ()) -> dict[str, Any] | None:
    """A stored agent spec as it may be shown: a copy with them hidden in its tools'
    addresses, and where those are repeated (a converted agent's code, the MCP servers of a
    container agent)."""
    if not isinstance(spec, dict):
        return spec
    urls = [*known, *tool_urls(spec)]
    shown = dict(spec)
    if isinstance(spec.get("tools"), list):
        shown["tools"] = [_mask_tool(tool) for tool in spec["tools"]]
    for field, keys in (("code_bundle", None), ("env", {_MCP_ENV})):
        if isinstance(spec.get(field), dict):
            shown[field] = {
                key: mask_text(value, urls)
                if isinstance(value, str) and (keys is None or key in keys) else value
                for key, value in spec[field].items()
            }
    return shown


def mask_specs(value: Any) -> Any:
    """``value`` with :func:`mask_spec` applied to every spec in it, however deep."""
    if isinstance(value, dict):
        return {key: mask_specs(item) for key, item in (mask_spec(value) or {}).items()}
    if isinstance(value, list):
        return [mask_specs(item) for item in value]
    return value


def mask_change(field: str, value: Any, known: Iterable[str] = ()) -> Any:
    """One side of a spec difference: the value at a dotted path such as ``env.NAME``."""
    top, _, key = field.partition(".")
    if key and top in ("code_bundle", "env"):
        return mask_spec({top: {key: value}}, known)[top][key]
    return mask_spec({top: value}, known)[top]


def _scheme(text: str, start: int) -> str:
    found = _SCHEME.search(text, max(0, start - 20), start)
    return found[0].lower() if found else ""


def _credentials(text: str) -> list[tuple[str, tuple[str, str], str]]:
    """(credentials, (scheme, host), rest) of every URL in ``text`` that has them."""
    if (whole := _URL.match(text)) and _SCHEME.fullmatch(whole[1].strip()):  # one URL
        return [(whole[2], (whole[1].strip().lower(), whole[3].lower()), whole[4])]
    return [
        (m[1], (_scheme(text, m.start()), m[2].lower()), m[3]) for m in _IN_TEXT.finditer(text)
    ]


def _restore(text: str, where: str, *sources: list[str]) -> str:
    """``text`` with every hidden user name and password replaced by the stored one of the
    same URL, or else of the same scheme, host and port. ``sources``: where to look, in
    order. Never another server's: it would get to see them."""
    stored = [[found for source in tier for found in _credentials(source)] for tier in sources]

    def fill(match: re.Match[str]) -> str:
        if match[1] != MASK:
            return match[0]
        server = (_scheme(text, match.start()), match[2].lower())
        for tier in stored:
            here = [entry for entry in tier if entry[1] == server]
            same = {entry[0] for entry in here if entry[2] == match[3]}
            for candidates in (same, {entry[0] for entry in here}):
                if len(candidates) == 1:
                    return f"://{candidates.pop()}@{match[2]}{match[3]}"
        raise HiddenCredentialsError(where)

    return _IN_TEXT.sub(fill, text)


def restore_spec(spec: Any, stored: dict[str, Any] | None) -> Any:
    """The ``AgentSpec`` a client sends, with what :func:`mask_spec` hid put back from the
    ``stored`` one. A hidden one that is not in it is refused, so none is ever saved."""
    stored = stored or {}
    urls = tool_urls(stored)
    update: dict[str, Any] = {}
    tools = []
    for tool in spec.tools:
        url = tool.config.get("url")
        if isinstance(url, str) and f"://{MASK}@" in url:
            own = tool_urls({"tools": [
                old for old in stored.get("tools") or []
                if isinstance(old, dict)
                and (old.get("type"), old.get("name")) == (tool.type, tool.name)
            ]})
            url = _restore(url, f"tool '{tool.name}'", own, urls)
            tool = tool.model_copy(update={"config": {**tool.config, "url": url}})
            update["tools"] = tools
        tools.append(tool)
    hidden = mask_spec(stored)
    for field in ("code_bundle", "env"):
        values = getattr(spec, field) or {}
        before, shown = stored.get(field) or {}, hidden.get(field) or {}
        restored = {}
        for key, value in values.items():
            if f"://{MASK}@" in value and (field != "env" or key == _MCP_ENV):
                value = (before[key] if value == shown.get(key)
                         else _restore(value, f"{field} {key}", [before.get(key) or ""], urls))
            restored[key] = value
        if restored != values:
            update[field] = restored
    return spec.model_copy(update=copy.deepcopy(update)) if update else spec
