"""What is hidden in an agent spec for who may not deploy it, and what is never stored
(``core/spec_values``)."""

import copy
import json

import pytest

from app.core import spec_values
from app.core.spec_values import HIDDEN, HiddenValuesError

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
        "body": f'{{"password": "{HIDDEN}", "q": "{{query}}"}}', "description": "finds an order"}
    assert (gateway, builtin) == (SPEC["tools"][2], SPEC["tools"][3])
    assert shown["mcp"]["stdio_wrapper"]["args"] == [
        "-y", "srv", "--token", HIDDEN, "--key=x", "--verbose", f"--api-key={HIDDEN}",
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
    spec_values.hide_values_deep([spec])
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
        "env.TOKEN", "env.A.B", "tools.config.url", "tools.config.headers.X-Any",
        "tools.config.api_key", "tools.config.body", "mcp.stdio_wrapper.args"}
    # one new value among untouched ones, and one of a variable that is not stored
    with pytest.raises(HiddenValuesError):
        spec_values.refuse_hidden({"env": {**SPEC["env"], "NEW": HIDDEN}}, SPEC)
    with pytest.raises(HiddenValuesError):
        spec_values.refuse_hidden({"env": {"TOKEN": HIDDEN}})
    spec_values.refuse_hidden(SPEC, SPEC)
    spec_values.refuse_hidden({"env": {"TOKEN": "new"}}, SPEC)
    # somebody's own value that looks like it stays theirs
    spec_values.refuse_hidden({"env": {"X": HIDDEN, "Y": "1"}}, {"env": {"X": HIDDEN}})
