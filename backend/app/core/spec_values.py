"""What of an agent spec is shown to somebody who may not deploy the agent.

A value a member typed into ``env``, a request header, an address's query string or a server's
start arguments is where credentials end up. Everybody who sees the agent still sees that it
is there and what it is called; an empty value stays empty, so "not set" and "not shown" are
told apart. ``services/spec_view`` decides who reads them.

**Only what is listed here is shown.** :data:`SPEC_FIELDS` names every field of ``AgentSpec``,
down to the last one, as shown or with the rule that hides it. A field that is not in it is
hidden whole, and ``tests/test_spec_values.py`` fails until somebody has decided: that the
field also holds a value is what gets forgotten.

The placeholder is never stored: :func:`refuse_hidden` refuses a spec that carries one. It is
not replaced by the stored value, because whoever may save a spec reads the values (a page
opened before the permission was granted is simply loaded again), and because a spec read from
an older snapshot would silently get today's values.
"""

import json
import re
from collections.abc import Iterable, Iterator
from typing import Any

from app.core.errors import AppError
from app.core.failure_reason import is_secret_name, without_values
from app.core.redaction import MASK
from app.core.url_credentials import mask_url

HIDDEN = "******"

# An address in a text, by its parts: server, path, query. Some services take the key as a part
# of the path, so only what is plainly a name stays of that.
_URL = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://[^/?#\s\"'`<>]*)([^?#\s\"'`<>]*)(\?[^#\s\"'`<>]*)?"
                  r"(#[^\s\"'`<>]*)?")
_PATH_NAME = re.compile(r"[a-z][a-z_.-]{0,23}|v\d{1,2}(?:\.\d{1,2})?")
_QUERY = re.compile(r"(://[^\s?#\"'`<>]*\?)([^\s#\"'`<>]+)")
# `--api-key` and `-k`. Not `-pVALUE`: some programs take a value right behind the letter.
_FLAG = re.compile(r"--[A-Za-z][A-Za-z_-]*|-[A-Za-z]")
# Shorter ones are words ("prod") that an unrelated text holds too.
_MIN_CHARS, _MIN_SECRET_CHARS = 8, 4
# Says nothing by itself, whatever the variable is called: `TOKEN_TTL=3600`, `AUTH=true`
_NO_SECRET = re.compile(r"\d{1,5}|true|false|yes|no|on|off|none|null", re.IGNORECASE)
# …and for somebody who reads the values anyway and has to understand the error:
# `AUTH_MODE=role`, `DB_SECRET_ARN=arn:…` (it names a secret, it is not one)
_READABLE = re.compile(r"[A-Za-z]{1,10}|\d+|arn:\S+")


class HiddenValuesError(AppError):
    def __init__(self, fields: list[str]):
        super().__init__(
            "agent.hidden_values",
            f"{', '.join(fields)} holds the placeholder ({HIDDEN}) that is shown instead of a "
            "value you could not read — load the agent again, or enter the value",
            {"fields": fields},
            status_code=422,
        )


# ── the rules ────────────────────────────────────────────────────────────────
# Each takes the value and the texts that code may repeat, and returns what is shown.


def _all(value: Any, texts: Iterable[str] = ()) -> Any:
    """Every value, however deep; the names stay."""
    if isinstance(value, dict):
        return {key: _all(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_all(item) for item in value]
    return value if value in (None, "") or isinstance(value, bool) else HIDDEN


def _args(args: Any, texts: Iterable[str] = ()) -> Any:
    """Start arguments: the names of the flags stay and nothing else. Any program has its own
    way to take a password, so there is no telling which argument is one."""
    if not isinstance(args, list):
        return _all(args)
    return [arg if arg == "" or (isinstance(arg, str) and _FLAG.fullmatch(arg))
            else f"{name}={HIDDEN}" if (name := _named(arg)) else HIDDEN for arg in args]


def _named(arg: Any) -> str | None:
    name, given, _ = arg.partition("=") if isinstance(arg, str) else ("", "", "")
    return name if given and _FLAG.fullmatch(name) else None


def _address(url: Any, texts: Iterable[str] = ()) -> Any:
    """Every address in a text: the server and the names in its path."""
    def shown(match: re.Match[str]) -> str:
        server, path, query, fragment = match.groups()
        path = "/".join(part if not part or _PATH_NAME.fullmatch(part) else HIDDEN
                        for part in path.split("/"))
        return (f"{server}{path}{f'?{HIDDEN}' if query and query != '?' else query or ''}"
                f"{f'#{HIDDEN}' if fragment else ''}")

    return _URL.sub(shown, mask_url(url)) if isinstance(url, str) else _all(url)


def _query(url: Any, texts: Iterable[str] = ()) -> Any:
    """An address that is public but for what follows its "?"."""
    return _QUERY.sub(rf"\1{HIDDEN}", mask_url(url)) if isinstance(url, str) else _all(url)


def _code(code: Any, texts: Iterable[str] = ()) -> Any:
    """Source code, which every member may read: without what it repeats of the settings. The
    query string of any address goes, since code outlives the setting it was written from."""
    if not isinstance(code, str):
        return _all(code)
    return _QUERY.sub(rf"\1{MASK}", without_values(code, texts))


# ── every field ──────────────────────────────────────────────────────────────

SHOWN = object()  # as it is stored


def _shown(*names: str) -> dict[str, Any]:
    return dict.fromkeys(names, SHOWN)


_MOUNT = _shown("access_point_arn", "mount_path")
SPEC_FIELDS: dict[str, Any] = {
    # what the agent is: every member reads its prompt, its models and what it may call
    **_shown(
        "name", "display_name", "project_id", "method", "model_id", "model_source", "max_tokens",
        "reasoning_effort", "agent_sdk", "protocol", "system_prompt", "tool_description_overrides",
        "prompt_variables", "output_schema", "toolkits", "strands_harness",
        "refund_workshop", "skills", "native_tools", "allowed_tools", "allowed_models",
        "max_iterations", "timeout_seconds", "strands_tools", "sandbox_tools",
        "code_interpreter_id", "source_harness", "conversion_notes",
        # `name==version` and version ranges only (schemas/requirements)
        "requirements", "requirement_ranges"),
    "few_shot_examples": _shown("question", "answer"),
    "env": _all,
    "code": _code,
    # written by the Harness export, from settings nobody here can list; the Code page shows it
    "code_bundle": _all,
    "studio_flow": _all,  # a retired canvas: each node has settings of its own
    "custom_tools": {
        **_shown("name", "description", "requirements", "execution"), "code": _code},
    "tools": {
        **_shown("type", "name"),
        "config": {**_shown("gateway_id", "record_id", "tools", "method"),
                   "url": _address, "description": _address, "headers": _all, "body": _all},
        # names a Connection; the credential is in the vault
        "auth": {**_shown("connection", "kind", "mode", "scopes", "audience"),
                 "api_key": _shown("in", "in_", "name")},
    },
    "mcp": {
        **_shown("target_name", "client_id", "provider_arn", "target_id"),
        "stdio_wrapper": {**_shown("command", "base"), "args": _args},
    },
    "runtime_config": _shown(
        "platform_version", "billing_model", "minimum_memory_mib", "cpu_architecture"),
    "memory": _shown("short_term", "long_term", "memory_id"),
    "guardrail": _shown("enabled", "mode"),
    "filesystem": {
        "session_storage": _shown("mount_path"), "s3_files": _MOUNT, "efs": _MOUNT,
        "mounts": {**_MOUNT, **_shown(
            "storage_id", "mode", "kind", "bucket", "prefix", "scope", "bucket_owner",
            "bucket_region", "kms_key_arn")},
        "outputs": _shown("mount_path", "bucket", "project_key"),
    },
    "network": _shown("profile_id", "subnets", "security_groups"),
    "knowledge_bases": _shown("kb_id", "name", "description"),
    "a2a_skills": _shown("id", "name", "description", "tags"),
    "context_layer": _shown("namespace_id", "namespace_name", "via"),
    "agent_context": {
        **_shown("agent_context_id", "via", "gateway_id", "name", "tools", "skipped"),
        "sources": _shown("kind", "arn", "s3_locations")},
    "byoc": {
        **_shown("artifact_kind", "upload_id", "image_uri", "entrypoint", "python_version",
                 "install_requirements", "invoke_contract", "allowed_models"),
        "provenance": _shown("sha256", "size_bytes", "original_filename", "uploaded_by",
                             "uploaded_at", "adot_launcher")},
    "inbound_auth": {**_shown("mode"), "jwt": {
        **_shown("allowed_clients", "allowed_audience", "allowed_scopes", "source_connection"),
        "discovery_url": _query,
        "custom_claims": _shown("name", "value_type", "match_operator", "match_values")}},
    "strands_tool_config": {"http_request": _shown("allowed_hosts")},
    "model_params": _shown("temperature", "top_p", "max_tokens", "stop_sequences",
                           "thinking_budget_tokens", "prompt_caching"),
    "conversation": _shown("strategy", "window_size", "summary_model"),
    "agent_tools": _shown("agent_id", "tool_name", "description", "runtime_arn", "protocol",
                          "qualifier", "runtime_user", "shared_from"),
    "delegation": {"allow": _shown("agent_id", "kind", "arn")},
    "model_provider": {**_shown("kind", "connection"), "base_url": _address},
    "tool_hooks": _shown("approval_tools", "max_tool_calls_per_turn", "log_tool_calls",
                         "mask_args"),
    "retry": _shown("max_attempts", "initial_delay_s", "max_delay_s"),
    # an imported Runtime or Harness has this in place of a spec (services/runtime_discovery)
    "discovery": _shown("resource_type", "runtime_name", "harness_name", "description",
                        "artifact_type", "authorizer_type", "aws_status", "last_updated_at"),
}
# The same settings in a document made of specs (a canary's artifacts), by the name they have
# in every one. `edited_spec` and `spec` are specs, so nothing in them is shown by default.
_DOCUMENT_FIELDS: dict[str, Any] = {
    "edited_spec": SPEC_FIELDS, "spec": SPEC_FIELDS, "env": _all, "headers": _all, "args": _args,
    "code": _code, "code_bundle": _all, "studio_flow": _all, "url": _address, "body": _all,
}


# ── hiding ───────────────────────────────────────────────────────────────────


def _apply(rule: Any, value: Any, texts: Iterable[str]) -> Any:
    if rule is SHOWN or value is None:
        return value
    if not isinstance(rule, dict):
        return rule(value, texts)
    if isinstance(value, list):
        return [_apply(rule, item, texts) for item in value]
    if isinstance(value, dict):
        return {key: _apply(rule.get(key, _all), item, texts) for key, item in value.items()}
    return _all(value)


def hide_values(spec: Any, texts: Iterable[str] = ()) -> Any:
    """A copy of ``spec`` with nothing in it but what :data:`SPEC_FIELDS` shows. ``texts``:
    what its code may repeat (:func:`texts_of`)."""
    return _apply(SPEC_FIELDS, spec, [*texts]) if isinstance(spec, dict) else spec


def hide_values_deep(value: Any, texts: Iterable[str] = ()) -> Any:
    """The same settings hidden in a document that holds specs, however deep."""
    if isinstance(value, dict):
        return {
            key: _apply(_DOCUMENT_FIELDS[key], item, texts) if key in _DOCUMENT_FIELDS
            else HIDDEN if isinstance(item, str) and item and is_secret_name(str(key))
            else hide_values_deep(item, texts)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [hide_values_deep(item, texts) for item in value]
    return value


# not one with a name in it: `{"Authorization": f"Bearer {token}"}`
_HEADERS_WRITTEN_OUT = re.compile(r"(\bheaders\s*[=:]\s*)\{[^{}]*:[^{}]*\}")
_WRITTEN_OUT = re.compile(r"""(?<![\w-])([\w-]{1,80})(["']?\s*[:=]\s*)(["'])[^"'\n{}]+\3""")


def hide_code(code: str, texts: Iterable[str], *, exported: bool = False) -> str:
    """Code the platform wrote from a spec, without what it repeats of it. ``exported``: from a
    live Harness, whose headers and keys may have been set in the AWS console and are in no spec."""
    code = _code(code, texts)
    if exported:
        code = _WRITTEN_OUT.sub(
            lambda m: f"{m[1]}{m[2]}{m[3]}{MASK}{m[3]}" if is_secret_name(m[1]) else m[0], code)
        code = _HEADERS_WRITTEN_OUT.sub(rf"\1{{{MASK}}}", code)
    return code


def hide_change(field: str, value: Any, texts: Iterable[str] = ()) -> Any:
    """One side of a spec difference: the value at a dotted path such as ``env.NAME``."""
    rule: Any = SPEC_FIELDS
    rest = field
    while rest and isinstance(rule, dict):
        name, _, rest = rest.partition(".")
        rule = rule.get(name, _all)
    if rest:  # the name of a variable, which may have a dot in it
        return _apply(rule, {rest: value}, texts)[rest]
    return _apply(rule, value, texts)


# ── the same values in other text ────────────────────────────────────────────


def _strings(value: Any, secret: bool = False) -> Iterator[tuple[str, bool]]:
    """(text, whether it is a secret by its name) for every string in ``value``."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "args" and isinstance(item, list):
                yield from _arguments(item)
            else:
                yield from _strings(
                    item, secret or key in ("headers", "env") or is_secret_name(str(key)))
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item, secret)
    elif isinstance(value, str):
        yield value, secret
        for query in _QUERY.finditer(value):
            yield query[2], True
            for part in query[2].split("&"):
                name, _, given = part.partition("=")
                yield given, is_secret_name(name)
        for url in _URL.finditer(value):
            yield from ((part, True) for part in (url[2] or "").split("/")
                        if part and not _PATH_NAME.fullmatch(part))
    elif isinstance(value, int | float) and not isinstance(value, bool):
        yield str(value), secret


def _arguments(args: list[Any]) -> Iterator[tuple[str, bool]]:
    flag = ""
    for arg in args:
        if not isinstance(arg, str):
            continue
        if _FLAG.fullmatch(arg):
            flag = arg
            continue
        name = _named(arg)
        secret = is_secret_name(name or flag)
        # "--header", "X-Key: value" and "TOKEN=value": the value alone is quoted as often
        for text in dict.fromkeys((arg, arg.partition("=")[2], arg.partition(": ")[2])):
            yield from _strings(text, secret or (text != arg and is_secret_name(
                arg[: len(arg) - len(text)])))
        flag = ""


def _parsed(text: Any) -> Any:
    if not isinstance(text, str) or text.lstrip()[:1] not in ("{", "["):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def texts_of(*specs: Any, every: bool) -> list[str]:
    """What to look for in an error, a log or generated code. ``every``: all that is hidden;
    else only what its name says is a secret, for somebody who reads the values."""
    found: list[tuple[str, bool]] = []
    for spec in specs:
        if not isinstance(spec, dict):
            continue
        env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
        for name, value in env.items():
            found += _strings(value, is_secret_name(str(name)))
            found += _strings(_parsed(value))  # LAUNCHPAD_MCP_SERVERS: code has it in parts
        for tool in spec.get("tools") if isinstance(spec.get("tools"), list) else []:
            config = tool.get("config") if isinstance(tool, dict) else None
            if isinstance(config, dict):
                shown = SPEC_FIELDS["tools"]["config"]
                found += _strings({k: v for k, v in config.items() if shown.get(k) is not SHOWN
                                   and k not in ("url", "description")})
                found += [(text, secret) for key in ("url", "description")
                          for text, secret in _strings(config.get(key)) if text != config.get(key)]
        wrapper = spec["mcp"].get("stdio_wrapper") if isinstance(spec.get("mcp"), dict) else None
        if isinstance(wrapper, dict):
            found += _strings({"args": wrapper.get("args")})
    texts = {
        text for text, secret in found if (every or secret)
        and len(text) >= (_MIN_SECRET_CHARS if secret else _MIN_CHARS)
        and not _NO_SECRET.fullmatch(text) and (every or not _READABLE.fullmatch(text))
    }
    return sorted(texts, key=lambda text: (-len(text), text))


# ── saving ───────────────────────────────────────────────────────────────────

# the placeholder where one is shown: a whole value, a part of an address, a flag's value
_PLACEHOLDER = re.compile(
    rf"\A{re.escape(HIDDEN)}\Z|://\S*{re.escape(HIDDEN)}|\A--?[\w-]+={re.escape(HIDDEN)}\Z")


def _matching(item: Any, n: int, before: Any) -> Any:
    """The stored entry a list entry stands for: a tool by its name, anything else an equal
    one, wherever it is now, or the one in its place."""
    if not isinstance(before, list):
        return None
    if isinstance(item, dict) and "name" in item:
        return next((old for old in before if isinstance(old, dict)
                     and (old.get("type"), old.get("name")) == (item.get("type"), item["name"])),
                    None)
    return item if item in before else before[n] if n < len(before) else None


def _placeholders(rule: Any, value: Any, before: Any, path: str) -> Iterator[str]:
    """Where ``value`` has one that ``before`` has not. What is shown to everybody holds none:
    a prompt may say "[redacted]"."""
    if rule is SHOWN or value == before:
        return
    if isinstance(value, dict):
        old = before if isinstance(before, dict) else {}
        for key, item in value.items():
            yield from _placeholders(rule.get(key, _all) if isinstance(rule, dict) else rule,
                                     item, old.get(key), f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        for n, item in enumerate(value):
            yield from _placeholders(rule, item, _matching(item, n, before), path)
    elif isinstance(value, str) and (
        _PLACEHOLDER.search(value) or (rule is _code and _redacted(value, before))
    ):
        yield path


def _redacted(code: str, before: Any) -> bool:
    return code.count(MASK) > (before.count(MASK) if isinstance(before, str) else 0)


def refuse_hidden(spec: dict[str, Any], stored: dict[str, Any] | None = None) -> None:
    """Refuse a spec to be saved that carries a placeholder, except where the stored one has
    the very same text."""
    if fields := list(dict.fromkeys(_placeholders(SPEC_FIELDS, spec, stored or {}, ""))):
        raise HiddenValuesError(fields)
