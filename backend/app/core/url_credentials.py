"""User names and passwords inside URLs (``https://user:password@host/``).

They are hidden wherever a stored URL is shown or logged, never where it is used. An agent
spec that was read with hidden ones and is saved again gets the stored ones back
(:func:`restore_spec`), so the mask itself is never stored.

Putting one back is the dangerous half: whoever saves chooses the URL, and must not get to
choose where a password they cannot see is sent or shown. So nothing is ever filled into a
text. A value is replaced as a whole, and only when it is exactly what was shown, or when it
is a plain URL of the same server with another path or query. Anything else is refused.
"""

import json
import re
from collections.abc import Callable, Iterable, Iterator
from typing import Any
from urllib.parse import SplitResult, urlsplit

import httpx

from app.core.errors import AppError

MASK = "***"
_MARK = f"{MASK}@"  # what a hidden user name and password looks like

# URLs inside other text: a quote, a backslash or a space ends one.
_IN_TEXT = re.compile(r"""://([^/?#\s"'`<>\\]+)@""")
# The same when the password has one of those in it: from "user:" to the last "@" of the line
# before a path. This may take in text after a URL that has none; that only hides more.
_IN_LINE = re.compile(
    r"""://[^/?#\s"'`<>\\@:]{0,200}:(?![0-9]*(?:[/?#\s"'`<>\\),;]|$))[^/?#\n]{0,300}@""")
# A field that holds an address by its name, whatever is written in it.
_ADDRESS_KEY = re.compile(r"(?:url|uri|endpoint)s?$", re.IGNORECASE)
_ABSOLUTE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")

# The only URL whose path or query may change while something hidden is put back. Every
# parser must read the same server out of it: ASCII, no fragment, and no character that one
# of them drops, ends a host at, or turns into another.
_PLAIN = re.compile(
    r"(?P<scheme>https?)://(?:(?P<userinfo>[A-Za-z0-9._~!$&()*+,;=:%-]+)@)?"
    r"(?P<host>[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?)(?P<port>:[0-9]{1,5})?"
    r"(?P<rest>(?:/[A-Za-z0-9._~!$&()*+,;=:@%/-]*)?(?:\?[A-Za-z0-9._~!$&()*+,;=:@%/?-]*)?)"
)

# The ``env`` key that holds the MCP servers of a container agent: {name: {url, …}} as JSON.
_MCP_ENV = "LAUNCHPAD_MCP_SERVERS"


class HiddenCredentialsError(AppError):
    """Something was saved with a hidden user name and password that is not put back."""

    def __init__(self, where: str, code: str = "agent.hidden_credentials"):
        super().__init__(
            code,
            f"the user name and password in {where} are hidden ({MASK}). They are kept only "
            "while the URL stays as it is or its path or query changes — enter the complete URL",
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


# ── hiding ───────────────────────────────────────────────────────────────────


def _split(url: str) -> tuple[str, str, str] | None:
    """``url`` as (what is before, the user name and password with their "@", the rest), or
    None without any. Also when they were typed so that no parser finds them, e.g. with a "/"
    in the password or without a scheme: then it is everything before the last "@"."""
    if ("@" not in url and "%40" not in url) or url[:7].lower() == "mailto:":
        return None
    scheme = _ABSOLUTE.match(url)
    if not scheme:  # `//u:p@h`, `u:p@h`, `https:/u:p@h`, `https:\\u:p@h`
        start = re.match(r"(?:[A-Za-z][A-Za-z0-9+.-]*:(?=[/\\]))?[/\\]*", url).end()
        end = url.rfind("@") + 1
        if re.match(r"sha[0-9]+:[0-9a-f]", url[end:]):  # an image digest: `repo@sha256:…`
            return None
        return (url[:start], url[start:end], url[end:]) if end > start + 1 else None
    start = scheme.end()
    authority = re.match(r"[^/?#]*", url[start:])[0]
    # an encoded "@" that is not inside the credentials takes the place of the real one
    ends = [m.end() for m in re.finditer(r"@|%40", authority)]
    port = authority.rpartition(":")[2] if ":" in authority and "]" not in authority else ""
    if ends:
        end = start + ends[-1]
    elif port and not port.isdigit() and "@" in url[start:]:  # `u:pa/ss@h`: not a port
        end = url.rfind("@") + 1
    else:
        return None
    return url[:start], url[start:end], url[end:]


def mask_url(url: Any) -> Any:
    """The value of an address field with its user name and password hidden, and those of any
    other address in it; a value of another type as it is."""
    if not isinstance(url, str):
        return url
    found = _split(url)
    return f"{found[0]}{_MARK}{mask_text(found[2])}" if found else mask_text(url)


def _forms(text: str) -> set[str]:
    """``text`` as it is, and as Python and JSON write it into code or a log."""
    return {text, repr(text)[1:-1], json.dumps(text)[1:-1],
            json.dumps(text, ensure_ascii=False)[1:-1]}


def mask_text(text: str, known: Iterable[str] = ()) -> str:
    """``text`` with them hidden in every URL in it. ``known``: addresses that may be in it
    and whose password may contain what would otherwise end a URL in a text."""
    for url in known:
        if found := _split(url):
            for whole in _forms(url):
                text = text.replace(whole, mask_url(url))
            for part in _forms(found[1]):  # with another path, or none
                text = text.replace(f"/{part}", f"/{_MARK}")
    return _IN_LINE.sub(f"://{_MARK}", _IN_TEXT.sub(f"://{_MARK}", text))


def mask_value(value: Any, known: Iterable[str] = (), *, address: bool = False) -> Any:
    """``value`` with them hidden in every string in it, however deep."""
    if isinstance(value, dict):
        return {
            key: mask_value(item, known, address=bool(_ADDRESS_KEY.search(str(key))))
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [mask_value(item, known, address=address) for item in value]
    if isinstance(value, str):
        return mask_url(value) if address else mask_text(value, known)
    return value


def _addresses(value: Any, address: bool = False) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _addresses(item, bool(_ADDRESS_KEY.search(str(key))))
    elif isinstance(value, list):
        for item in value:
            yield from _addresses(item, address)
    elif isinstance(value, str) and (address or _ABSOLUTE.match(value)):
        yield value


# The parts of an agent spec that hold addresses or repeat them. The system prompt is not
# one: it is a text the member writes, and edits as a whole.
_SPEC_FIELDS = ("tools", "env", "code_bundle", "code", "studio_flow")


def _json(text: Any) -> Any:
    try:
        return json.loads(text) if isinstance(text, str) else None
    except ValueError:
        return None


def spec_addresses(spec: dict[str, Any] | None) -> list[str]:
    """The addresses in a stored spec that have a user name and password."""
    spec = spec if isinstance(spec, dict) else {}
    env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
    parts = [spec.get("tools"), env, _json(env.get(_MCP_ENV)), spec.get("studio_flow")]
    found = {url for part in parts for url in _addresses(part) if mask_url(url) != url}
    return sorted(found, key=lambda url: (-len(url), url))


def mask_spec(spec: dict[str, Any] | None, known: Iterable[str] = ()) -> dict[str, Any] | None:
    """A stored agent spec as it may be shown: a copy with them hidden in its tools, its
    environment, its code and its canvas."""
    if not isinstance(spec, dict):
        return spec
    known = [*known, *spec_addresses(spec)]
    return {
        key: mask_value(value, known) if key in _SPEC_FIELDS else value
        for key, value in spec.items()
    }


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
    if key and top in _SPEC_FIELDS:
        return mask_spec({top: {key: value}}, known)[top][key]
    return mask_spec({top: value}, known)[top]


# ── putting them back ────────────────────────────────────────────────────────


def _server(url: str) -> tuple[Any, ...] | None:
    """(scheme, host, port, user, password) as both ``urllib`` and httpx read them, or None
    when they differ or one refuses."""
    parts = split_url(url)
    try:
        sent = httpx.URL(url)
        if parts is None or (parts.scheme, parts.hostname, parts.port) != (
                sent.scheme, sent.host, sent.port):
            return None
    except (httpx.InvalidURL, ValueError):
        return None
    return sent.scheme, sent.host, sent.port, sent.username, sent.password


def _same_server(url: Any, stored: Any) -> bool:
    """Whether both are the same address, or plain ones of one scheme, host and port."""
    if not isinstance(url, str) or not isinstance(stored, str):
        return False
    if url == stored:
        return True
    new, old = _PLAIN.fullmatch(url), _PLAIN.fullmatch(stored)
    if not new or not old or (new["scheme"], new["host"].lower(), new["port"]) != (
            old["scheme"], old["host"].lower(), old["port"]):
        return False
    read, before = _server(url), _server(stored)
    return read is not None and before is not None and read[:3] == before[:3]


def restore_url(url: str, stored: str | None, others: Iterable[str] = ()) -> str | None:
    """The complete URL for one that was sent with a hidden user name and password, or None.

    Either ``url`` is exactly what is shown for ``stored`` (or for one of ``others``, when
    only one fits). Or both are plain URLs of one server and differ in the path or query."""
    if stored is not None and url in (stored, mask_url(stored)):
        return stored
    same = {other for other in others if url == mask_url(other)}
    if len(same) == 1:
        return same.pop()
    new, old = _PLAIN.fullmatch(url), _PLAIN.fullmatch(stored or "")
    if (
        not new or not old or new["userinfo"] != MASK or not old["userinfo"]
        or MASK in new["rest"] or "//" in new["rest"]  # no address inside the address
        or not _same_server(url, stored)
    ):
        return None
    restored = f"{old['scheme']}://{old['userinfo']}@{old['host']}{old['port'] or ''}{new['rest']}"
    server = _server(stored or "")
    return restored if server is not None and _server(restored) == server else None


def is_hidden(url: Any) -> bool:
    """Whether an address was sent as it is shown, without its user name and password."""
    return isinstance(url, str) and _MARK in url


def _hidden(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_hidden(item) for item in value.values())
    if isinstance(value, list):
        return any(_hidden(item) for item in value)
    return is_hidden(value)


def _same(value: Any, stored: Any, known: list[str], where: str) -> Any:
    """``value``, or ``stored`` when ``value`` is exactly what is shown for it."""
    if not _hidden(value) or value == stored:
        return value
    if stored is not None and value == mask_value(stored, known):
        return stored
    raise HiddenCredentialsError(where)


def _restore_fields(
    new: dict[str, Any], old: dict[str, Any], others: list[str], known: list[str], where: str
) -> dict[str, Any]:
    """The fields of one tool or MCP server: ``url`` by :func:`restore_url`, the rest only
    when they are unchanged and still go to the same server. An entry without a ``url`` (a
    local command) gets them only when nothing in it changed."""
    out = dict(new)
    url, before = new.get("url"), old.get("url")
    if isinstance(url, str) and MASK in url and url != before:
        out["url"] = restore_url(url, before if isinstance(before, str) else None, others)
        if out["url"] is None:
            raise HiddenCredentialsError(f"the URL of {where}")
    for key, value in new.items():
        if (key == "url" and isinstance(value, str)) or not _hidden(value) or (
                value == old.get(key)):
            continue
        if not (_same_server(out["url"], before) if isinstance(out.get("url"), str)
                else new == mask_value(old, known)):
            raise HiddenCredentialsError(f"{where} ({key})")
        out[key] = _same(value, old.get(key), known, f"{where} ({key})")
    return out


def _restore_servers(text: str, stored: str | None, known: list[str]) -> str:
    """``LAUNCHPAD_MCP_SERVERS``, server by server."""
    new, old = _json(text), _json(stored)
    if not isinstance(new, dict) or not all(isinstance(entry, dict) for entry in new.values()):
        raise HiddenCredentialsError(f"env {_MCP_ENV}")
    old = {name: entry for name, entry in (old if isinstance(old, dict) else {}).items()
           if isinstance(entry, dict)}
    urls = [entry["url"] for entry in old.values() if isinstance(entry.get("url"), str)]
    return json.dumps({
        name: _restore_fields(entry, old.get(name, {}), urls, known, f"MCP server '{name}'")
        for name, entry in new.items()
    }, ensure_ascii=False, indent=2 if "\n" in text else None)


def restore_code(code: str, stored: dict[str, Any]) -> str:
    """The code sent for a canary candidate, or the ``stored`` spec's own when it is exactly
    what is shown for it. Edited code has to hold the complete URL: put back into code that
    may do something else with it, the password could be read out."""
    return _same(code, stored.get("code"), spec_addresses(stored), "code")


def restore_spec(
    spec: Any,
    stored: dict[str, Any] | None,
    registered: Callable[[Any], str | None] = lambda tool: None,
) -> Any:
    """The ``AgentSpec`` a client sends, with what :func:`mask_spec` hid put back from the
    ``stored`` one, or :class:`HiddenCredentialsError`.

    ``registered``: the complete address of an MCP tool that was picked from the registry,
    where it is shown hidden too. A tool that names its record gets the record's, since that
    is what was picked; one that does not is looked up only when nothing stored fits."""
    stored = stored or {}
    known = spec_addresses(stored)
    update: dict[str, Any] = {}

    old_tools = [tool for tool in stored.get("tools") or [] if isinstance(tool, dict)]
    urls = [config["url"] for tool in old_tools
            if isinstance(config := tool.get("config"), dict)
            and isinstance(config.get("url"), str)]
    tools = []
    for tool in spec.tools:
        own = next((old.get("config") for old in old_tools
                    if (old.get("type"), old.get("name")) == (tool.type, tool.name)), None)
        own = own if isinstance(own, dict) else {}
        config = tool.config
        if tool.type == "mcp" and is_hidden(url := config.get("url")):
            picked = "record_id" in config
            config = {key: value for key, value in config.items() if key != "record_id"}
            if picked or restore_url(url, own.get("url"), urls) is None:
                config["url"] = registered(tool) or url
        config = _restore_fields(config, own, urls, known, f"tool '{tool.name}'")
        tools.append(tool if config == tool.config
                     else tool.model_copy(update={"config": config}))
    if tools != spec.tools:
        update["tools"] = tools

    for field in ("env", "code_bundle"):
        values = getattr(spec, field) or {}
        before = stored.get(field) if isinstance(stored.get(field), dict) else {}
        restored = {}
        for key, value in values.items():
            if field == "env" and key == _MCP_ENV and _hidden(value) and value not in (
                    before.get(key), mask_value(before.get(key), known)):
                restored[key] = _restore_servers(value, before.get(key), known)
            else:
                restored[key] = _same(value, before.get(key), known, f"{field} {key}")
        if restored != values:
            update[field] = restored

    # A whole spec of a canvas agent has to be sent with the complete URL; its settings page
    # sends only what changes (`studio-redeploy`).
    canvas = spec.method == "studio"
    for field in ("code", "studio_flow"):
        value = getattr(spec, field)
        kept = value if value == stored.get(field) else _same(
            value, None if canvas else stored.get(field), known, field)
        if kept != value:
            update[field] = kept
    return spec.model_copy(update=update) if update else spec
