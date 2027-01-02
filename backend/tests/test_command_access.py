"""`services/command_access.py`: what a conversation can make a deployed version run."""

import json

import pytest

from app.harness_tool_access import harness_reach
from app.services import command_access as ca
from app.services.runtime_discovery import DISCOVERED_METHOD
from app.templates.claude_sdk_agent import TOOL_CONTRACT

MCP_URL = {"docs": {"type": "http", "url": "https://example.com/mcp"}}
MCP_LOCAL = {"docs": {"command": "uvx", "args": ["docs-server"]}}


def _env(servers) -> dict:
    return {"env": {"LAUNCHPAD_MCP_SERVERS": json.dumps(servers)}}


@pytest.mark.parametrize(("method", "spec", "codes"), [
    ("harness", {"native_tools": []}, set()),
    ("harness", {"native_tools": ["shell"]}, {ca.SHELL}),
    ("harness", {"native_tools": ["file_operations"]}, {ca.FILES}),
    ("harness", {"native_tools": [], "allowed_tools": ["*"]}, {ca.SHELL, ca.FILES}),
    ("harness", {"native_tools": ["shell"], "allowed_tools": []}, set()),
    ("harness", {"allowed_tools": ["@builtin"]}, {ca.SHELL, ca.FILES}),
    ("harness", {"allowed_tools": ["@builtin/read"]}, {ca.FILES}),
    ("harness", {"allowed_tools": ["sh*"]}, {ca.SHELL}),
    ("harness", {"allowed_tools": ["write"]}, {ca.FILES}),
    ("harness", {"allowed_tools": ["@docs", "@code-interpreter", "skills"]}, set()),
    # deployed before the native tools were chosen one by one
    ("harness", {"system_prompt": "x"}, {ca.HARNESS_TOOLS_UNKNOWN}),
    ("byoc", {"byoc": {"artifact_kind": "code_zip", "upload_id": "u1"}}, {ca.OWN_CODE}),
    ("studio", {"code": "x"}, {ca.CANVAS_CODE}),
    (DISCOVERED_METHOD, {}, {ca.IMPORTED}),
    ("zip_runtime", {"strands_tools": ["http_request"], "sandbox_tools": ["shell"]}, set()),
    ("zip_runtime", {"custom_tools": [{"name": "a", "code": "1", "execution": "runtime"}]},
     {ca.CUSTOM_TOOL}),
    ("zip_runtime", {"custom_tools": [{"name": "a", "code": "1"}]}, {ca.CUSTOM_TOOL}),
    ("zip_runtime",
     {"custom_tools": [{"name": "a", "code": "1", "execution": "code_interpreter"}]}, set()),
    ("zip_runtime", {"code_bundle": {"main.py": "x"}}, {ca.OWN_CODE}),
    ("something-new", {}, {ca.OWN_CODE}),
])
def test_reach(method, spec, codes):
    assert set(ca.reach(method, spec, version="1")) == codes


@pytest.mark.parametrize(("spec", "contract", "codes"), [
    ({}, None, {ca.OLD_TEMPLATE}),
    ({}, TOOL_CONTRACT, set()),
    (_env(MCP_URL), TOOL_CONTRACT, set()),
    (_env(MCP_LOCAL), TOOL_CONTRACT, {ca.LOCAL_PROGRAM}),
    (_env(MCP_LOCAL), None, {ca.OLD_TEMPLATE, ca.LOCAL_PROGRAM}),
    ({"env": {"LAUNCHPAD_MCP_SERVERS": "{broken"}}, TOOL_CONTRACT, set()),
    # a server picked from the registry replaces the local one of the same name
    ({**_env(MCP_LOCAL), "tools": [
        {"type": "mcp", "name": "docs", "config": {"url": "https://example.com"}}]},
     TOOL_CONTRACT, set()),
])
def test_a_claude_agent_sdk_agent_is_judged_by_what_was_packaged(spec, contract, codes):
    assert set(ca.reach("container", spec, tool_contract=contract)) == codes


@pytest.mark.parametrize(("name", "counts"), [
    ("CLAUDE_CODE_PLUGIN_DIRS", True), ("CLAUDE_CONFIG_DIR", True), ("CLAUDE_CODE_NEWER_ONE", True),
    ("BUN_OPTIONS", True), ("NODE_OPTIONS", True), ("LD_PRELOAD", True), ("PYTHONPATH", True),
    ("PYTHONWARNINGS", True), ("PATH", True), ("HOME", True), ("AWS_CONFIG_FILE", True),
    ("OPENSSL_CONF", True),
    ("CLAUDE_CODE_MAX_OUTPUT_TOKENS", False), ("CLAUDE_CODE_DISABLE_CRON", False),
    ("PYTHONUNBUFFERED", False), ("NODE_ENV", False), ("LD_SDK_KEY", False), ("ENV", False),
    ("AWS_REGION", False), ("CRM_PATH", False), ("LOG_LEVEL", False),
])
@pytest.mark.parametrize(("method", "spec"), [
    ("container", {}), ("zip_runtime", {}), ("harness", {"native_tools": []})])
def test_a_variable_that_decides_which_programs_are_loaded_counts(method, spec, name, counts):
    def of(value):
        return ca.reach(method, {**spec, "env": {name: value}}, tool_contract=TOOL_CONTRACT)

    assert set(of("x")) == ({ca.ENVIRONMENT} if counts else set())
    if counts:
        assert of("x") != of("y") and of("") == {}


def test_a_fingerprint_follows_the_code_and_not_the_settings():
    def of(**byoc):
        return ca.reach("byoc", {"byoc": {"artifact_kind": "container_image", **byoc}},
                        artifact=byoc.pop("digest", None))[ca.OWN_CODE]

    first = ca.reach("byoc", {"byoc": {"image_uri": "r:1"}, "system_prompt": "a"}, artifact="d1")
    assert first == ca.reach("byoc", {"byoc": {"image_uri": "r:1"}, "system_prompt": "b"},
                             artifact="d1")
    # the same tag, another image
    assert first != ca.reach("byoc", {"byoc": {"image_uri": "r:1"}}, artifact="d2")
    assert of(image_uri="r:1") != of(image_uri="r:2")
    tool = {"name": "a", "code": "return 1", "description": "x"}
    one = ca.reach("zip_runtime", {"custom_tools": [tool]})
    assert one == ca.reach("zip_runtime", {"custom_tools": [{**tool, "description": "y"}]})
    assert one != ca.reach("zip_runtime", {"custom_tools": [{**tool, "code": "return 2"}]})


def test_a_harness_without_a_choice_is_not_read_as_an_empty_choice():
    assert harness_reach({}) is None
    assert harness_reach({"native_tools": []}) == set()


@pytest.mark.parametrize(("spec", "names"), [
    ({}, []),
    ({"env": {"CRM_API_KEY": "abc", "LOG_LEVEL": "debug", "PLAIN": "value"}}, ["CRM_API_KEY"]),
    ({"env": {"DATABASE": "postgres://user:pw@host/db"}}, ["DATABASE"]),
    ({"env": {"SETTING": "Bearer abcdefgh"}}, ["SETTING"]),
    ({"env": {"SECRET_ARN": "arn:aws:x", "LAUNCHPAD_MEMORY_ID": "m", "API_KEY": ""}}, []),
    (_env({"crm": {"url": "https://x", "headers": {"Authorization": "abc", "Accept": "json"}}}),
     ["crm: Authorization"]),
    (_env({"crm": {"command": "uvx", "env": {"CRM_TOKEN": "abc"}}}), ["crm: CRM_TOKEN"]),
    (_env({"crm": {"url": "https://user:pw@host/mcp"}}), ["crm: url"]),
])
def test_what_looks_like_a_secret_is_named_and_never_quoted(spec, names):
    assert ca.secret_names(spec) == names
