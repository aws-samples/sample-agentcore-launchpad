"""The values in an agent spec that only somebody who may deploy the agent reads.

A value a member typed into ``env``, a request header, an address's query string or a server's
start arguments is where credentials end up. Everybody who sees the agent still sees that it
is there and what it is called; an empty value stays empty, so "not set" and "not shown" are
told apart. ``services/spec_view`` decides who reads them.

The placeholder is never stored: :func:`refuse_hidden` refuses a spec that carries one. It is
not replaced by the stored value, because whoever may save a spec reads the values (a page
opened before the permission was granted is simply loaded again), and because a spec read from
an older snapshot would silently get today's values.
"""

import json
import re
from collections.abc import Iterator
from typing import Any

from app.core.errors import AppError
from app.core.failure_reason import is_secret_name, mask_secrets

HIDDEN = "******"

_MAPPINGS = ("headers", "env")  # {name: value}, in a tool's config or an MCP server's entry
_QUERY = re.compile(r"(://[^\s?#\"'`<>]*\?)([^\s#\"'`<>]+)")
_FLAG = re.compile(r"-{1,2}[\w-]+")
# Shorter ones are words ("true", "prod") that an unrelated text holds too.
_MIN_CHARS, _MIN_SECRET_CHARS = 8, 4


class HiddenValuesError(AppError):
    def __init__(self, fields: list[str]):
        super().__init__(
            "agent.hidden_values",
            f"{', '.join(fields)} holds the placeholder ({HIDDEN}) that is shown instead of a "
            "value you could not read — load the agent again, or enter the value",
            {"fields": fields},
            status_code=422,
        )


# ── hiding ───────────────────────────────────────────────────────────────────


def _hidden_mapping(values: Any) -> Any:
    if not isinstance(values, dict):
        return HIDDEN if values else values
    return {name: HIDDEN if value not in (None, "") else value for name, value in values.items()}


def _hidden_args(args: Any) -> Any:
    """Start arguments: a flag's name stays, the value of one that names a secret does not."""
    if not isinstance(args, list):
        return args
    out: list[Any] = []
    for n, arg in enumerate(args):
        before = args[n - 1] if n else None
        if (isinstance(before, str) and _FLAG.fullmatch(before) and is_secret_name(before)
                and not (isinstance(arg, str) and _FLAG.fullmatch(arg))):
            out.append(HIDDEN)
        else:
            out.append(_hidden_text(arg))
    return out


def _hidden_text(value: Any) -> Any:
    return mask_secrets(_QUERY.sub(rf"\1{HIDDEN}", value), HIDDEN) if isinstance(
        value, str) else value


def _hidden_config(config: Any) -> Any:
    """A tool's config, or one server of it, however deep."""
    if isinstance(config, dict):
        return {
            key: _hidden_mapping(item) if key in _MAPPINGS
            else _hidden_args(item) if key == "args"
            else HIDDEN if isinstance(item, str) and item and is_secret_name(key)
            else _hidden_config(item)
            for key, item in config.items()
        }
    if isinstance(config, list):
        return [_hidden_config(item) for item in config]
    return _hidden_text(config)


def _hidden_tools(tools: Any) -> Any:
    if not isinstance(tools, list):
        return tools
    return [{**tool, "config": _hidden_config(tool["config"])}
            if isinstance(tool, dict) and "config" in tool else tool for tool in tools]


def _hidden_mcp(mcp: Any) -> Any:
    wrapper = mcp.get("stdio_wrapper") if isinstance(mcp, dict) else None
    if not isinstance(wrapper, dict) or "args" not in wrapper:
        return mcp
    return {**mcp, "stdio_wrapper": {**wrapper, "args": _hidden_args(wrapper["args"])}}


_FIELDS = {"env": _hidden_mapping, "tools": _hidden_tools, "mcp": _hidden_mcp}


def hide_values(spec: Any) -> Any:
    """A spec without those values: a copy, every other field as it is."""
    if not isinstance(spec, dict):
        return spec
    return {key: _FIELDS[key](value) if key in _FIELDS else value for key, value in spec.items()}


def hide_values_deep(value: Any) -> Any:
    """:func:`hide_values` on every spec in a document, however deep."""
    if isinstance(value, dict):
        return {key: hide_values_deep(item) for key, item in hide_values(value).items()}
    if isinstance(value, list):
        return [hide_values_deep(item) for item in value]
    return value


def hide_change(field: str, value: Any) -> Any:
    """One side of a spec difference: the value at a dotted path such as ``env.NAME``."""
    top, _, rest = field.partition(".")
    if top not in _FIELDS or value is None:
        return value
    # a variable's name may have a dot in it
    path = [rest] if top == "env" and rest else rest.split(".") if rest else []
    for key in reversed(path):
        value = {key: value}
    value = hide_values({top: value})[top]
    for key in path:
        value = value[key]
    return value


# ── the same values in other text ────────────────────────────────────────────


def _strings(value: Any, secret: bool = False) -> Iterator[tuple[str, bool]]:
    """(text, whether its name says it is a secret) for every string in ``value``."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, secret or key in _MAPPINGS or is_secret_name(str(key)))
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, secret)
    elif isinstance(value, str):
        yield value, secret


def _parsed(text: Any) -> Any:
    if not isinstance(text, str) or text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def texts_of(spec: Any, *, every: bool) -> list[str]:
    """What to look for in an error, a log or generated code. ``every``: all values of this
    module; else only those whose name says they are secret, for somebody who reads the rest."""
    if not isinstance(spec, dict):
        return []
    env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
    found: list[tuple[str, bool]] = []
    for name, value in env.items():
        found += _strings(value, is_secret_name(str(name)))
        found += _strings(_parsed(value))  # LAUNCHPAD_MCP_SERVERS: written into code in parts
    tools = spec.get("tools") if isinstance(spec.get("tools"), list) else []
    for tool in tools:
        config = tool.get("config") if isinstance(tool, dict) else None
        found += [(text, True) for text, secret in _strings(config) if secret]
        found += [(query[2], True) for text, _ in _strings(config)
                  for query in _QUERY.finditer(text)]
    texts = {text for text, secret in found if (every or secret)
             and len(text) >= (_MIN_SECRET_CHARS if secret else _MIN_CHARS)}
    return sorted(texts, key=lambda text: (-len(text), text))


# ── saving ───────────────────────────────────────────────────────────────────


def _placeholders(value: Any, path: str) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _placeholders(item, f"{path}.{key}")
    elif isinstance(value, list):
        for item in value:
            yield from _placeholders(item, path)
    elif isinstance(value, str) and HIDDEN in value:
        yield path


def refuse_hidden(spec: dict[str, Any], stored: dict[str, Any] | None = None) -> None:
    """Refuse a spec to be saved that carries the placeholder, except where the stored one
    has the very same text."""
    fields: dict[str, None] = {}
    for top in _FIELDS:
        value, before = spec.get(top), (stored or {}).get(top)
        if value == before:
            continue
        if top == "env" and isinstance(before, dict) and isinstance(value, dict):
            value = {k: v for k, v in value.items() if v != before.get(k)}
        fields.update(dict.fromkeys(_placeholders(value, top)))
    if fields:
        raise HiddenValuesError(list(fields))
