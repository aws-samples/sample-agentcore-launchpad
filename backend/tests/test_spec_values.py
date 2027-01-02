"""What is hidden in an agent spec for who may not deploy it, and what is never stored
(``core/spec_values``)."""

import copy
import json
import typing

import pytest
from pydantic import BaseModel

from app.core import spec_values
from app.core.spec_values import HIDDEN, HiddenValuesError
from app.schemas.agent import AgentSpec, McpStdioWrapper
from app.services import runtime_discovery

SPEC = {
    "name": "a", "system_prompt": "hi", "code": "print(1)",
    "env": {"TOKEN": "fake-1", "EMPTY": "", "A.B": "fake-dotted-2"},
    "tools": [
        {"type": "mcp", "name": "docs", "config": {
            "url": "https://h.example.test/mcp?key=fake-3&x=1", "headers": {"X-Any": "fake-4"}}},
        {"type": "rest", "name": "r", "config": {
            "url": "https://h.example.test/v1", "api_key": "fake-5", "method": "GET",
            "body": '{"password": "fake-6", "q": "{query}"}', "description": "finds an order"}},
        {"type": "gateway", "name": "g", "config": {"gateway_id": "gw-1", "tools": ["a___b"]}},
        {"type": "builtin", "name": "browser"}],
    "mcp": {"target_name": "t", "stdio_wrapper": {
        "command": "npx", "args": ["-y", "srv", "--token", "fake-7", "--key=x", "--verbose",
                                   "--api-key=fake-8", "--password"]}},
}


def test_the_names_stay_and_the_values_go():
    before = copy.deepcopy(SPEC)
    shown = spec_values.hide_values(SPEC)
    assert SPEC == before  # a copy
    assert "fake-" not in json.dumps(shown)
    assert shown["env"] == {"TOKEN": HIDDEN, "EMPTY": "", "A.B": HIDDEN}
    docs, rest, gateway, builtin = shown["tools"]
    assert docs["config"] == {
        "url": f"https://h.example.test/mcp?{HIDDEN}", "headers": {"X-Any": HIDDEN}}
    assert rest["config"] == {
        "url": "https://h.example.test/v1", "api_key": HIDDEN, "method": "GET",
        "body": HIDDEN, "description": "finds an order"}
    assert (gateway, builtin) == (SPEC["tools"][2], SPEC["tools"][3])
    assert shown["mcp"]["stdio_wrapper"]["args"] == [
        "-y", HIDDEN, "--token", HIDDEN, f"--key={HIDDEN}", "--verbose", f"--api-key={HIDDEN}",
        "--password"]
    for same in ("name", "system_prompt", "code"):
        assert shown[same] == SPEC[same]


@pytest.mark.parametrize("spec", [
    None, {}, {"env": None, "tools": None, "mcp": None}, {"env": "odd", "tools": "odd"},
    {"tools": ["odd", {"name": "x"}, {"config": None}], "mcp": {"stdio_wrapper": None}},
    {"mcp": {"stdio_wrapper": {"command": "x"}}},
])
def test_a_stored_spec_of_any_shape_is_read(spec):
    spec_values.hide_values(spec)
    spec_values.texts_of(spec, every=True)
    spec_values.refuse_hidden(spec or {}, spec)


@pytest.mark.parametrize(("field", "value", "shown"), [
    ("env", {"A": "fake-1"}, {"A": HIDDEN}), ("env.A", "fake-1", HIDDEN), ("env.A", "", ""),
    ("env.A.B", "fake-1", HIDDEN), ("env.A", None, None), ("model_id", "m", "m"),
    ("tools", [SPEC["tools"][0]], [spec_values.hide_values(SPEC)["tools"][0]]),
    ("mcp.stdio_wrapper.args", ["--token", "fake-7"], ["--token", HIDDEN]),
    ("mcp.stdio_wrapper", {"command": "x", "args": ["--token=fake-7"]},
     {"command": "x", "args": [f"--token={HIDDEN}"]}),
    ("mcp.target_name", "t", "t"),
])
def test_one_side_of_a_difference(field, value, shown):
    assert spec_values.hide_change(field, value) == shown


def test_what_a_text_may_repeat():
    """All of them for who reads none; only the named secrets for who reads the rest."""
    every = spec_values.texts_of({**SPEC, "env": {
        "API_TOKEN": "tok1", "STAGE": "prod", "BUCKET": "fake-bucket-name"}}, every=True)
    assert {"tok1", "fake-bucket-name", "fake-4", "key=fake-3&x=1", "fake-5"} <= set(every)
    assert "prod" not in every  # a word an unrelated sentence has too
    named = spec_values.texts_of({"env": {
        "API_TOKEN": "tok1", "BUCKET": "fake-bucket-name"}}, every=False)
    assert named == ["tok1"]
    servers = json.dumps({"s": {"command": "x", "env": {"K": "fake-9"}, "args": ["fake-long-arg"]}})
    assert {"fake-9", "fake-long-arg"} <= set(
        spec_values.texts_of({"env": {"LAUNCHPAD_MCP_SERVERS": servers}}, every=True))


def test_a_placeholder_is_never_saved():
    shown = spec_values.hide_values(SPEC)
    with pytest.raises(HiddenValuesError) as refused:
        spec_values.refuse_hidden(shown, SPEC)
    assert set(refused.value.detail["fields"]) == {
        "env.TOKEN", "env.A.B", "tools.docs.config.url", "tools.docs.config.headers.X-Any",
        "tools.r.config.api_key", "tools.r.config.body", "mcp.stdio_wrapper.args"}
    # one new value among untouched ones, and one of a variable that is not stored
    with pytest.raises(HiddenValuesError):
        spec_values.refuse_hidden({"env": {**SPEC["env"], "NEW": HIDDEN}}, SPEC)
    with pytest.raises(HiddenValuesError):
        spec_values.refuse_hidden({"env": {"TOKEN": HIDDEN}})
    spec_values.refuse_hidden(SPEC, SPEC)
    spec_values.refuse_hidden({"env": {"TOKEN": "new"}}, SPEC)
    # somebody's own value that looks like it stays theirs
    spec_values.refuse_hidden({"env": {"X": HIDDEN, "Y": "1"}}, {"env": {"X": HIDDEN}})


# ── both ways, field by field ────────────────────────────────────────────────

# all that a rule could take for a credential or for a placeholder
TRICKY = ('password: "hunter2", token=abc123 [redacted] ****** *** … Bearer abcdef '
          "https://u.example.test/A1b2/x?key=value&b=1#part a@b.example.test\nAPI_KEY=abc")


def _leaves(rules, path=()):
    for name, rule in rules.items():
        if isinstance(rule, dict):
            yield from _leaves(rule, (*path, name))
        elif (*path, name) == ("tools", "config"):
            yield from _leaves(spec_values._CONFIG_FIELDS, (*path, name))
        else:
            yield (*path, name), rule


LEAVES = dict(_leaves(spec_values.SPEC_FIELDS))
IN_LISTS = {"tools", "custom_tools", "few_shot_examples", "knowledge_bases", "a2a_skills"}


def _one(path, value):
    """A spec with ``value`` at ``path`` and nothing else."""
    for name in reversed(path):
        value = {name: [value] if name in IN_LISTS and isinstance(value, dict) else value}
    return value


@pytest.mark.parametrize("path", LEAVES, ids=".".join)
def test_each_field_is_hidden_or_shown_to_the_letter(path):
    rule = LEAVES[path]
    if rule is spec_values.SHOWN:
        for value in (TRICKY, [TRICKY, "x"], {"get_password": TRICKY, "url": TRICKY},
                      7, True, None):
            spec = _one(path, value)
            assert spec_values.hide_values(spec) == spec
            assert spec_values.hide_change(path[0], spec[path[0]]) == spec[path[0]]
        return
    secret = "fakeSecret77"
    for value in (f"https://h.example.test/a?k={secret}#{secret}", f"https://h/{secret}/mcp",
                  secret, {"X": secret}, [secret, {"y": [f"--a={secret}"]}]):
        if rule in (spec_values._address, spec_values._query, spec_values._code) and not (
                isinstance(value, str) and "://" in value):
            continue  # an address, or code: what it says beside that is shown
        if rule is spec_values._query and "?" not in value:
            continue
        # code repeats a setting, which is what hides it there
        spec = {**_one(path, value), "env": {"K": secret}}
        texts = spec_values.texts_of(spec, every=True)
        shown = spec_values.hide_values(spec, texts)
        assert secret not in json.dumps(shown), (path, value, shown)
        assert HIDDEN in json.dumps(shown, ensure_ascii=False)
        assert spec_values.texts_of({"env": {"K": secret}}, every=True) == [secret]
        with pytest.raises(HiddenValuesError):
            spec_values.refuse_hidden(shown, spec)
        spec_values.refuse_hidden(spec, spec)


@pytest.mark.parametrize(
    "path", [p for p, r in LEAVES.items() if r is spec_values._code], ids=".".join)
def test_code_that_repeats_no_setting_is_shown_to_the_letter(path):
    spec = {**_one(path, TRICKY), "env": {"K": "fakeSecret77"}}
    texts = spec_values.texts_of(spec, every=True)
    assert spec_values.hide_values(spec, texts) == {**spec, "env": {"K": HIDDEN}}


def test_a_value_of_a_few_characters_is_hidden_where_it_was_set_in_an_address():
    spec = {"tools": [{"type": "mcp", "name": "t", "config": {"url": "https://h/a?k=abc123&n=1"}}]}
    assert set(spec_values.texts_of(spec, every=True)) == {"k=abc123&n=1", "abc123"}


def test_a_plain_word_in_an_address_is_no_value_to_look_for():
    spec = {"tools": [{"type": "mcp", "name": "t", "config": {"url": "https://h/a?env=prod"}}],
            "code": "STAGE = 'prod'  # env=prod is the query"}
    shown = spec_values.hide_values(spec, spec_values.texts_of(spec, every=True))
    assert shown["code"] == f"STAGE = 'prod'  # {HIDDEN} is the query"
    assert shown["tools"][0]["config"]["url"] == f"https://h/a?{HIDDEN}"


# ── a field nobody has decided about ─────────────────────────────────────────


def _models(annotation):
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        yield annotation
    for part in typing.get_args(annotation):
        yield from _models(part)


def _undecided(model, rules, path=""):
    """Every field of ``model``, down to the last one, that :data:`SPEC_FIELDS` leaves out."""
    for name, field in model.model_fields.items():
        here = f"{path}{name}"
        if not isinstance(rules, dict) or name not in rules:
            yield here
        elif isinstance(rules[name], dict):
            for inner in dict.fromkeys(_models(field.annotation)):
                yield from _undecided(inner, rules[name], f"{here}.")
        elif rules[name] is spec_values.SHOWN and [*_models(field.annotation)]:
            yield f"{here} (a model: say what of it is shown)"


def test_every_field_of_a_spec_is_decided():
    """A new field is hidden from who may not deploy the agent until it is named in
    ``SPEC_FIELDS``. Can it hold a credential, or repeat a value that is hidden elsewhere? Then
    give it a rule; else list it as shown."""
    assert [*_undecided(AgentSpec, spec_values.SPEC_FIELDS)] == []


def test_no_rule_outlives_its_field():
    fields = {*AgentSpec.model_fields, "discovery"}  # an import's, in place of a spec
    assert set(spec_values.SPEC_FIELDS) == fields


def test_the_check_finds_a_new_field():
    class Inner(BaseModel):
        known: str
        secret_new: str

    class Spec(BaseModel):
        env: dict[str, str]
        memory: Inner
        later: str

    assert [*_undecided(Spec, {"env": spec_values.SHOWN, "memory": {"known": spec_values.SHOWN}})
            ] == ["memory.secret_new", "later"]
    assert [*_undecided(Spec, {"env": 1, "memory": spec_values.SHOWN, "later": 1})] == [
        "memory (a model: say what of it is shown)"]


def test_a_field_that_is_not_decided_is_hidden():
    shown = spec_values.hide_values({
        "name": "a", "later": "fake-1", "memory": {"short_term": True, "later": {"x": "fake-2"}},
        "tools": [{"type": "mcp", "name": "t", "config": {
            "url": "https://h/", "later": ["fake-3"]}}],
        "counts": {"n": 12345678, "on": True, "none": None}})
    assert shown == {
        "name": "a", "later": HIDDEN, "memory": {"short_term": True, "later": {"x": HIDDEN}},
        "tools": [{"type": "mcp", "name": "t", "config": {"url": "https://h/", "later": [HIDDEN]}}],
        "counts": {"n": HIDDEN, "on": True, "none": None}}
    assert spec_values.hide_change("later.x", "fake-1") == HIDDEN
    assert spec_values.hide_change("memory.later", "fake-1") == HIDDEN


def test_what_an_import_stores_is_shown():
    candidate = dict.fromkeys(("protocol", "name", "description", "artifact_type",
                               "authorizer_type", "aws_status", "last_updated_at"), "x")
    for spec in (runtime_discovery._discovery_spec(candidate),
                 runtime_discovery._harness_discovery_spec(candidate, "none")):
        assert spec_values.hide_values(spec) == spec


# ── start arguments and code ─────────────────────────────────────────────────


@pytest.mark.parametrize("args", [
    ["-y", "@modelcontextprotocol/server-postgres", "postgresql://u:fake-1@db.example.test/x"],
    ["-y", "mcp-remote", "https://h/mcp", "--header", "X-Key: fake-1", "--key", "fake-2"],
    ["GH_PAT=fake-1", "-k", "fake-2", "--pat", "fake-3", "-pfake-4", "--dsn",
     "Server=db;Password=fake-5;", "--header=Authorization:fake-6", "fake-7"],
])
def test_no_start_argument_is_shown(args):
    McpStdioWrapper(command="npx", args=args, base="node")  # all of them may be saved
    spec = {"mcp": {"stdio_wrapper": {"command": "npx", "args": args}}}
    shown = spec_values.hide_values(spec)["mcp"]["stdio_wrapper"]["args"]
    assert "fake" not in json.dumps(shown) and len(shown) == len(args)
    assert set(shown) - {HIDDEN} <= {
        "-y", "-k", "--header", "--key", "--pat", "--dsn", f"--header={HIDDEN}"}


@pytest.mark.parametrize(("url", "shown"), [
    ("https://h.example.test/mcp", None), ("https://h.example.test", None),
    ("https://h.example.test/v1/orders/", None), ("http://h:8080/v2.1/a_b.json", None),
    ("https://h/mcp/sk-fake-1/sse", f"https://h/mcp/{HIDDEN}/sse"),
    ("https://h/s/fakeToken/mcp?a=fake-2#fake-3", f"https://h/s/{HIDDEN}/mcp?{HIDDEN}#{HIDDEN}"),
    ("https://u:fake-4@h/mcp", "https://***@h/mcp"),
    ("remote MCP server · https://h/s/fake5x/mcp", f"remote MCP server · https://h/s/{HIDDEN}/mcp"),
])
def test_an_address_keeps_its_server_and_the_names_in_its_path(url, shown):
    tool = {"type": "mcp", "name": "t", "config": {"url": url, "description": url}}
    config = spec_values.hide_values({"tools": [tool]})["tools"][0]["config"]
    assert config == {"url": shown or url, "description": shown or url}
    if shown and HIDDEN in shown:
        with pytest.raises(HiddenValuesError):
            spec_values.refuse_hidden({"tools": [{**tool, "config": config}]}, {"tools": [tool]})


def test_a_key_in_a_path_is_known_in_a_text():
    spec = {"tools": [{"type": "mcp", "name": "t", "config": {"url": "https://h/mcp/fk-1/sse"}}]}
    assert spec_values.texts_of(spec, every=True) == ["fk-1"]


def test_a_start_argument_is_known_in_a_text():
    spec = {"mcp": {"stdio_wrapper": {"command": "npx", "args": [
        "-y", "mcp-remote", "--header", "X-Key: fake-hdr-1", "--api-key", "fkv4", "--port", "80",
        "DB_TOKEN=fake-pair-2"]}}}
    every = spec_values.texts_of(spec, every=True)
    assert {"mcp-remote", "X-Key: fake-hdr-1", "fake-hdr-1", "fkv4", "fake-pair-2"} <= set(every)
    assert "80" not in every
    assert set(spec_values.texts_of(spec, every=False)) == {
        "fkv4", "fake-pair-2"}


@pytest.mark.parametrize("method", ["studio", "zip_runtime"])
def test_code_loses_the_settings_it_repeats(method):
    """The canvas wrote an address into a Studio agent's code from a node's settings; anybody
    else's address in their own code is theirs."""
    spec = {"method": method, "env": {"TOKEN": "fake-token-1"}, "code": (
        "T = 'fake-token-1'\nU = 'https://h.example.test/a?key=fake-2'\nprint(1)"),
        "code_bundle": {"main.py": "U = 'x'", "empty.py": ""}}
    shown = spec_values.hide_values(spec, spec_values.texts_of(spec, every=True))
    query = HIDDEN if method == "studio" else "key=fake-2"
    assert shown["code"] == (
        f"T = '{HIDDEN}'\nU = 'https://h.example.test/a?{query}'\nprint(1)")
    assert shown["code_bundle"] == {"main.py": HIDDEN, "empty.py": ""}


def test_exported_code_loses_what_was_set_on_the_harness_itself():
    code = ('headers = {"X-Any": "fake-1"}\n'
            'headers = {"Authorization": f"Bearer {token}"} if token else {}\n'
            'API_KEY = "fake-2"\ntoken = get_token()\n')
    assert spec_values.hide_code(code, [], exported=True) == (
        f'headers = {{{HIDDEN}}}\n'
        'headers = {"Authorization": f"Bearer {token}"} if token else {}\n'
        f'API_KEY = "{HIDDEN}"\n'
        'token = get_token()\n')
    assert spec_values.hide_code(code, []) == code


# ── an error somebody has to understand ──────────────────────────────────────


@pytest.mark.parametrize(("name", "value"), [
    ("AUTH_MODE", "role"), ("AUTH_ENABLED", "true"), ("TOKEN_TTL", "3600"), ("SIG_ALG", "version"),
    ("DB_SECRET_ARN", "arn:aws:secretsmanager:us-west-2:111122223333:secret:db-AbC"),
])
def test_a_plain_word_is_no_secret_because_of_its_variable(name, value):
    """…for who reads the values. Anybody else gets one sentence, where it costs less."""
    assert spec_values.texts_of({"env": {name: value}}, every=False) == []


# ── a placeholder that somebody means ────────────────────────────────────────


def _tool(name, **headers):
    return {"type": "rest", "name": name, "config": {"url": "https://h/", "headers": headers}}


def test_a_real_value_that_looks_hidden_does_not_stop_another_edit():
    stored = {"env": {"MASK": HIDDEN, "A": "1"}, "tools": [_tool("one"), _tool("two", X=HIDDEN)]}
    for spec in (
        {**stored, "tools": [_tool("one", Y="new"), _tool("two", X=HIDDEN)]},
        {**stored, "tools": [_tool("zero"), _tool("two", X=HIDDEN), _tool("one")]},
        {**stored, "env": {**stored["env"], "A": "2"}},
        {**stored, "env": {**stored["env"], "BANNER": "****** welcome [redacted]"}},
        {**stored, "system_prompt": "say [redacted] for a name, ******"},
        {**stored, "code": "x = '[redacted]'"},
    ):
        spec_values.refuse_hidden(spec, stored)
    for spec, field in (
        ({**stored, "tools": [_tool("one", Y=HIDDEN)]}, "tools.one.config.headers.Y"),
        ({**stored, "tools": [_tool("new", X=HIDDEN)]}, "tools.new.config.headers.X"),
        ({"mcp": {"stdio_wrapper": {"args": ["--key", HIDDEN]}}}, "mcp.stdio_wrapper.args"),
        ({"mcp": {"stdio_wrapper": {"args": [f"--key={HIDDEN}"]}}}, "mcp.stdio_wrapper.args"),
        ({"code_bundle": {"main.py": HIDDEN}}, "code_bundle.main.py"),
        ({"code": f"x = '{HIDDEN}'"}, "code"),
        ({**stored, "env": {**stored["env"], "B": f"a {HIDDEN}"}}, "env.B"),
        ({**stored, "system_prompt": f"say {HIDDEN}"}, "system_prompt"),
        ({"env": {HIDDEN: "1"}}, f"env.{HIDDEN}"),
    ):
        with pytest.raises(HiddenValuesError) as refused:
            spec_values.refuse_hidden(spec, stored)
        assert refused.value.detail["fields"] == [field]
