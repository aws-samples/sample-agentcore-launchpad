"""Harness → runtime conversion: graft anchors, env discovery, requirements
flattening, bundle packaging, and the /convert endpoint contract."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import app.routers.agents as agents_router
import app.services.harness_convert as hc
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.deployer.zip_runtime import (
    _method_requirements,
    platform_requirements,
    write_bundle_files,
)
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec

from .conftest import ws_ctx

FIXTURES = Path(__file__).parent / "fixtures"
MAIN_PY = (FIXTURES / "harness_export_main.py").read_text()
SKILLS_NOMEMORY_MAIN_PY = (FIXTURES / "harness_export_skills_nomemory_main.py").read_text()
PYPROJECT = (FIXTURES / "harness_export_pyproject.toml").read_text()
MCP_CLIENT_PY = (FIXTURES / "harness_export_mcp_client.py").read_text()


@pytest.fixture(autouse=True)
def stub_pin_resolution(monkeypatch):
    """Conversion resolves the source Harness's dependency ranges to pins, which
    shells out to `uv pip compile` and therefore needs the network (or a warm uv
    cache). Stub it so this suite stays hermetic — `resolve_pins` itself is
    covered against a stub runner in test_requirements_pinning.py.

    Records the `platform` argument in `RESOLVED_AGAINST`: the pins are only
    lockable if the conversion hands over the deploy's full platform contribution,
    so that argument is part of the contract and needs asserting.
    """
    RESOLVED_AGAINST.clear()

    def fake_resolve(entries, platform):
        RESOLVED_AGAINST.append(list(platform))
        out = []
        for entry in entries:
            if "==" in entry and "*" not in entry:
                out.append(entry)
                continue
            name, _, _ = entry.partition(" ")
            name = name.split(">")[0].split("<")[0].split("~")[0].split("=")[0].strip()
            out.append(f"{name}==9.9.9")
        return out

    monkeypatch.setattr(hc, "resolve_pins", fake_resolve)


RESOLVED_AGAINST: list[list[str]] = []


# ─── graft ───────────────────────────────────────────────────────────────────
def test_graft_inserts_bundle_contract_on_real_export():
    grafted = hc.graft_config_bundle(MAIN_PY)
    assert hc.GRAFT_START in grafted and hc.GRAFT_END in grafted
    assert "def resolve_system_prompt()" in grafted
    assert "def _launchpad_apply_tool_descriptions(agent)" in grafted
    assert "_launchpad_apply_tool_descriptions(agent)" in grafted
    assert "system_prompt=resolve_system_prompt()" in grafted
    assert "system_prompt=DEFAULT_SYSTEM_PROMPT" not in grafted
    # the baked default remains the fallback
    assert "DEFAULT_SYSTEM_PROMPT = " in grafted
    # helpers land AFTER the constant, BEFORE its first use
    assert grafted.index("def resolve_system_prompt") < grafted.index(
        "system_prompt=resolve_system_prompt()"
    )
    assert grafted.count("def resolve_system_prompt") == 1


@pytest.mark.parametrize(
    ("skill_export", "arguments"),
    [
        pytest.param(
            MAIN_PY.replace(
                "agent = get_or_create_agent(session_id, user_id)",
                "agent = get_or_create_agent(session_id, user_id, _skill_plugins)",
            ),
            "session_id, user_id, _skill_plugins",
            id="skills-with-memory",
        ),
        pytest.param(SKILLS_NOMEMORY_MAIN_PY, "_skill_plugins", id="skills-without-memory"),
    ],
)
def test_graft_supports_skill_plugin_agent_factory_call(skill_export, arguments):
    grafted = hc.graft_config_bundle(skill_export)

    compile(grafted, "main.py", "exec")
    assignment = f"agent = get_or_create_agent({arguments})"
    assert f"{assignment}\n    _launchpad_apply_tool_descriptions(agent)" in grafted
    assert "system_prompt=resolve_system_prompt()" in grafted
    assert "system_prompt=DEFAULT_SYSTEM_PROMPT" not in grafted
    assert hc.graft_config_bundle(grafted) == grafted


def test_graft_supports_real_export_without_memory_or_skills():
    source = (FIXTURES / "harness_export_nomemory_main.py").read_text()

    grafted = hc.graft_config_bundle(source)

    compile(grafted, "main.py", "exec")
    assert "agent = get_or_create_agent()\n    _launchpad_apply_tool_descriptions(agent)" in grafted
    assert "system_prompt=resolve_system_prompt()" in grafted
    assert "system_prompt=DEFAULT_SYSTEM_PROMPT" not in grafted
    assert hc.graft_config_bundle(grafted) == grafted


@pytest.mark.parametrize("gateway_attached", [False, True])
def test_build_tool_free_export_with_unused_gateway_scaffold(gateway_attached):
    source = _source_agent()
    source.spec = {
        **source.spec,
        "memory": {"short_term": False, "long_term": False},
        "tools": [{"type": "gateway", "name": "hr-database"}] if gateway_attached else [],
    }
    files = {
        "main.py": (FIXTURES / "harness_export_nomemory_main.py").read_text(),
        "mcp_client/client.py": "def get_all_gateway_mcp_clients():\n    return []\n",
        "pyproject.toml": PYPROJECT,
    }
    if gateway_attached:
        with pytest.raises(hc.ConversionError, match="live Harness was not read"):
            hc.build_conversion_spec(
                source, files, ["bedrock-agentcore==1.17.*"], "no-tools-rt", ws_ctx({}),
            )
        return
    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "no-tools-rt", ws_ctx({}),
    )
    assert not spec.memory.short_term and not spec.memory.long_term
    assert spec.tools == []
    assert hc.GRAFT_START in spec.code_bundle["main.py"]
    assert hc.GW_SOFTFAIL_START not in spec.code_bundle["main.py"]
    assert spec.code_bundle["mcp_client/client.py"] == files["mcp_client/client.py"]


def test_graft_is_idempotent_and_upgrades_promoted_defaults():
    first = hc.graft_config_bundle(MAIN_PY)
    upgraded = hc.graft_config_bundle(
        first,
        default_system_prompt="promoted prompt",
        tool_description_overrides={"shell": "promoted shell description"},
    )
    assert upgraded.count(hc.GRAFT_START) == 1
    assert upgraded.count("def resolve_system_prompt") == 1
    assert upgraded.count("_launchpad_apply_tool_descriptions(agent)") == 2
    assert "_LAUNCHPAD_DEFAULT_SYSTEM_PROMPT = 'promoted prompt'" in upgraded
    assert "'shell': 'promoted shell description'" in upgraded


def test_graft_upgrades_legacy_prompt_only_block():
    legacy = MAIN_PY.replace(
        'system_prompt=DEFAULT_SYSTEM_PROMPT',
        'system_prompt=resolve_system_prompt()',
    )
    match = hc._PROMPT_CONST_RE.search(legacy)
    quote = legacy[match.end() - 3:match.end()]
    const_end = legacy.index(quote, match.end()) + 3
    legacy = legacy[:const_end] + """

# ─── Launchpad platform contract: config bundles (A/B experiments) ───────────
def resolve_system_prompt():
    return DEFAULT_SYSTEM_PROMPT
# ──────────────────────────────────────────────────────────────────────────────
""" + legacy[const_end:]
    upgraded = hc.graft_config_bundle(legacy)
    assert hc.GRAFT_START in upgraded
    assert "Launchpad platform contract: config bundles" not in upgraded
    assert "_launchpad_apply_tool_descriptions(agent)" in upgraded


def test_graft_fails_without_anchors():
    with pytest.raises(hc.ConversionError, match="DEFAULT_SYSTEM_PROMPT constant"):
        hc.graft_config_bundle("print('no anchors here')")
    # constant present but construction site missing
    partial = 'DEFAULT_SYSTEM_PROMPT = """x"""\nagent = Agent()'
    with pytest.raises(hc.ConversionError, match="construction site"):
        hc.graft_config_bundle(partial)


@pytest.mark.parametrize(
    "replacement",
    [
        "other = get_or_create_agent(session_id, user_id)",
        "agent = get_or_create_agent(other_session, user_id)",
        "agent = make_agent(session_id, user_id)",
        "agent = get_or_create_agent(session_id)",
        "agent = get_or_create_agent(user_id)",
        "agent = get_or_create_agent(skill_plugins)",
        "agent = get_or_create_agent(other_plugins)",
        "agent = get_or_create_agent(skill_plugins=_skill_plugins)",
        "agent = get_or_create_agent(_skill_plugins=_skill_plugins)",
        "agent = get_or_create_agent(_skill_plugins, user_id=user_id)",
        "agent = get_or_create_agent(*_skill_plugins)",
        "agent = get_or_create_agent(session_id, user_id, other_plugins)",
        "agent = get_or_create_agent(session_id, user_id, _skill_plugins, extra)",
        "agent = get_or_create_agent(session_id=session_id, user_id=user_id)",
    ],
)
def test_graft_rejects_unrelated_agent_assignments(replacement):
    source = MAIN_PY.replace(
        "agent = get_or_create_agent(session_id, user_id)", replacement
    )

    with pytest.raises(hc.ConversionError, match="expected exactly one"):
        hc.graft_config_bundle(source)


def test_graft_rejects_malformed_generated_python():
    with pytest.raises(hc.ConversionError, match="invalid Python"):
        hc.graft_config_bundle(MAIN_PY + "\ndef broken(:\n")


def test_graft_rejects_ambiguous_agent_assignments():
    source = MAIN_PY + "\nagent = get_or_create_agent(session_id, user_id)\n"

    with pytest.raises(hc.ConversionError, match="expected exactly one"):
        hc.graft_config_bundle(source)


def test_graft_rejects_misplaced_or_duplicate_apply_calls():
    misplaced = MAIN_PY.replace(
        "    prompt = _extract_prompt(payload)",
        "    prompt = _extract_prompt(payload)\n"
        "    _launchpad_apply_tool_descriptions(agent)",
    )
    with pytest.raises(hc.ConversionError, match="immediately after"):
        hc.graft_config_bundle(misplaced)

    grafted = hc.graft_config_bundle(MAIN_PY)
    duplicate = grafted.replace(
        "    prompt = _extract_prompt(payload)",
        "    prompt = _extract_prompt(payload)\n"
        "    _launchpad_apply_tool_descriptions(agent)",
    )
    with pytest.raises(hc.ConversionError, match="exactly once"):
        hc.graft_config_bundle(duplicate)


@pytest.mark.parametrize(
    "replacement",
    [
        "if True: agent = get_or_create_agent(session_id, user_id)",
        "agent = get_or_create_agent(session_id, user_id); agent.cancel()",
    ],
)
def test_graft_rejects_agent_assignment_with_other_statements_on_line(replacement):
    source = MAIN_PY.replace(
        "agent = get_or_create_agent(session_id, user_id)", replacement
    )

    with pytest.raises(hc.ConversionError, match="own statement line"):
        hc.graft_config_bundle(source)


def test_direct_kb_graft_registers_both_tools_idempotently():
    grafted = hc.graft_direct_kb_tools(MAIN_PY)
    assert "from launchpad_kb_tools import kb_deep_search, kb_search" in grafted
    assert "tools.extend([kb_search, kb_deep_search])" in grafted
    assert grafted.index("tools = []") < grafted.index(
        "tools.extend([kb_search, kb_deep_search])"
    )
    assert hc.graft_direct_kb_tools(grafted) == grafted


def test_direct_kb_graft_fails_without_tools_collection_anchor():
    with pytest.raises(hc.ConversionError, match=r"tools = \[\] collection"):
        hc.graft_direct_kb_tools(MAIN_PY.replace("tools = []", "tools = [shell]"))


# ─── env discovery ───────────────────────────────────────────────────────────
def test_discover_env_leaves_an_unresolvable_gateway_key_unset(monkeypatch):
    """No shared Gateway in the bootstrap config ⇒ the key stays unset and the
    exported client skips the gateway with a warning."""
    workspace = ws_ctx({"memory_id": "launchpad_memory-XYZ"})
    files = {
        "memory/session.py":
            'MEMORY_ID = os.getenv("MEMORY_MEMORY_LAUNCHPAD_MEMORY_HURAGN3ENF_ID")\n'
            'REGION = os.getenv("AWS_REGION")',
        "mcp_client/client.py":
            'url = os.environ.get("GATEWAY_GATEWAY_LAUNCHPAD_KB_GW_F6G7H8J9K0_URL")',
    }
    env = hc.discover_env(files, workspace)
    assert env["MEMORY_MEMORY_LAUNCHPAD_MEMORY_HURAGN3ENF_ID"] == "launchpad_memory-XYZ"
    assert env["GATEWAY_GATEWAY_LAUNCHPAD_KB_GW_F6G7H8J9K0_URL"] is None
    assert "AWS_REGION" not in env  # runtime-provided


def test_discover_env_wires_the_shared_gateway_but_not_the_kb_gateway(monkeypatch):
    """The v1 caveat is removed, not reworded: the shared Gateway URL is wired.

    The KB gateway's own key stays unset on purpose — conversion replaces it with
    grafted direct-retrieval tools, so wiring it too would give the runtime two
    duplicate retrieval surfaces.
    """
    workspace = ws_ctx({
            "gateway_id": "launchpad-gw-a1b2c3d4e5",
            "gateway_url": "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp",
            "kb_gateway_id": "launchpad-kb-gw-f6g7h8j9k0",
            "kb_gateway_url": "https://launchpad-kb-gw-f6g7h8j9k0.gateway.example/mcp",
        })
    files = {
        "mcp_client/client.py":
            'a = os.environ.get("GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL")\n'
            'b = os.environ.get("GATEWAY_GATEWAY_LAUNCHPAD_KB_GW_F6G7H8J9K0_URL")',
    }
    env = hc.discover_env(files, workspace)
    assert env["GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL"] == (
        "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp"
    )
    assert env["GATEWAY_GATEWAY_LAUNCHPAD_KB_GW_F6G7H8J9K0_URL"] is None


# ─── gateway soft-fail graft ─────────────────────────────────────────────────
def test_gateway_softfail_graft_wraps_the_module_scope_call():
    """The documented v1 blocker: the export builds its gateway clients at import,
    and requires_access_token raises in-container when no workload token exists. A
    crash there is worse than missing tools — the runtime never starts while the
    deploy pipeline still reports the agent active."""
    grafted = hc.graft_gateway_softfail(MAIN_PY)
    compile(grafted, "main.py", "exec")
    assert hc.GW_SOFTFAIL_START in grafted and hc.GW_SOFTFAIL_END in grafted
    assert "except Exception as _launchpad_gw_exc:" in grafted
    # the call itself survives, indented into the try
    assert "    mcp_clients += get_all_gateway_mcp_clients()" in grafted
    # and no bare module-scope call remains
    assert "\nmcp_clients += get_all_gateway_mcp_clients()" not in grafted


def test_gateway_softfail_graft_is_idempotent_and_preserves_layout():
    once = hc.graft_gateway_softfail(MAIN_PY)
    assert hc.graft_gateway_softfail(once) == once
    # the blank line after the call must survive (a greedy \s* tail would eat it)
    end = once.splitlines().index(hc.GW_SOFTFAIL_END)
    assert once.splitlines()[end + 1] == ""


def test_gateway_softfail_graft_fails_on_a_missing_anchor():
    """Same posture as the config-bundle graft: codegen drift FAILS the conversion
    rather than shipping a runtime that can crash at import."""
    with pytest.raises(hc.ConversionError, match="get_all_remote_mcp_clients"):
        hc.graft_gateway_softfail(
            MAIN_PY.replace("mcp_clients += get_all_gateway_mcp_clients()", "pass")
        )


# ─── requirements flattening ────────────────────────────────────────────────
def test_flatten_requirements_dedupes_against_base_pins():
    files = {"pyproject.toml": PYPROJECT}
    base = ["bedrock-agentcore==1.17.*", "strands-agents==1.15.*", "boto3"]
    extras = hc.flatten_requirements(files, base)
    names = {e.split(">=")[0].split("[")[0].strip().lower() for e in extras}
    # base-pinned packages are excluded; export-only ones remain
    assert "bedrock-agentcore" not in names
    assert "strands-agents" not in names
    assert "mcp" in names
    assert "aws-opentelemetry-distro" in names


def test_flatten_requirements_dedupes_against_extras_lists_too():
    """The platform names `openai` only in MANTLE_EXTRA_REQUIREMENTS, never in the
    template base list. Handing over only the base list left the Harness's own
    `openai` in the spec, so the package stage received the project twice —
    the tell that the conversion was working from a partial platform view."""
    files = {"pyproject.toml": PYPROJECT.replace(
        '    "mcp >= 1.19.0",', '    "mcp >= 1.19.0",\n    "openai >= 1.0",'
    )}
    platform = platform_requirements("zip_runtime", "mantle")
    assert any(p.startswith("openai") for p in platform)  # guards the premise

    extras = hc.flatten_requirements(files, platform)
    names = {e.split(">=")[0].split("[")[0].strip().lower() for e in extras}
    assert "openai" not in names
    # the base list caps mcp (<2: mcp 2.x removed streamablehttp_client), so the
    # Harness's own `mcp >= 1.19.0` is deduped against it too
    assert "mcp" not in names
    assert "botocore" in names  # not named by any platform list — must survive


# ─── spec + packaging ────────────────────────────────────────────────────────
def _source_agent():
    return SimpleNamespace(
        id="src1", name="aurora-support",
        arn="arn:aws:bedrock-agentcore:us-west-2:1:harness/aurora_support-X",
        spec={"system_prompt": "You are the Aurora Deck support assistant.",
              "memory": {"short_term": True, "long_term": False}},
    )


def test_build_conversion_spec_shape(monkeypatch):
    workspace = ws_ctx({"memory_id": "mem-1"})
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT,
             "mcp_client/client.py":
                 'url = os.environ.get("GATEWAY_GATEWAY_X_URL")'}
    spec = hc.build_conversion_spec(
        _source_agent(), files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", workspace,
    )
    assert spec.method == "zip_runtime"
    assert spec.code_bundle and "main.py" in spec.code_bundle
    assert "pyproject.toml" not in spec.code_bundle  # not runtime source
    assert "resolve_system_prompt()" in spec.code_bundle["main.py"]
    assert spec.source_harness["agent_name"] == "aurora-support"
    assert spec.conversion_notes["system_prompt"].startswith("wired")
    assert spec.conversion_notes["kb_gateway"].startswith("not wired")
    # unresolvable against this stubbed config, so still absent from env
    assert "GATEWAY_GATEWAY_X_URL" not in spec.env


def test_build_conversion_spec_materializes_direct_kb_support(monkeypatch):
    workspace = ws_ctx({"memory_id": "mem-1"})
    source = _source_agent()
    source.spec = {
        **source.spec,
        "knowledge_bases": [
            {
                "kb_id": "KB111",
                "name": "fund-docs",
                "description": "fund product PDFs",
            },
            {"kb_id": "KB222", "name": "faq", "description": ""},
        ],
        "tool_description_overrides": {"kb_search": "promoted fast search"},
    }
    files = {
        "main.py": MAIN_PY,
        "pyproject.toml": PYPROJECT,
        "mcp_client/client.py": 'url = os.environ.get("GATEWAY_GATEWAY_X_URL")',
    }

    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", workspace
    )

    assert [kb.kb_id for kb in spec.knowledge_bases] == ["KB111", "KB222"]
    assert spec.code_bundle and "launchpad_kb_tools.py" in spec.code_bundle
    kb_source = spec.code_bundle["launchpad_kb_tools.py"]
    assert "def kb_search(" in kb_source and "def kb_deep_search(" in kb_source
    assert "MOUNTED_KBS" in kb_source and "KB111" in kb_source
    main_py = spec.code_bundle["main.py"]
    assert "from launchpad_kb_tools import kb_deep_search, kb_search" in main_py
    assert "tools.extend([kb_search, kb_deep_search])" in main_py
    assert "`kb_search`" in spec.system_prompt
    assert "`kb_deep_search`" in spec.system_prompt
    assert "___Retrieve" not in spec.system_prompt
    assert spec.tool_description_overrides["kb_search"] == "promoted fast search"
    assert spec.tool_description_overrides["kb_deep_search"].startswith("Deep-search")
    assert "_LAUNCHPAD_DEFAULT_SYSTEM_PROMPT" in main_py
    assert "promoted fast search" in main_py
    assert "GATEWAY_GATEWAY_X_URL" not in spec.env
    assert spec.conversion_notes["knowledge_bases"].startswith("wired (direct")


def test_build_conversion_spec_without_kbs_keeps_existing_bundle_shape(monkeypatch):
    workspace = ws_ctx({"memory_id": "mem-1"})
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT}
    spec = hc.build_conversion_spec(
        _source_agent(), files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt",
        workspace,
    )
    expected = hc.graft_config_bundle(
        MAIN_PY,
        default_system_prompt=_source_agent().spec["system_prompt"],
        tool_description_overrides=None,
    )
    assert spec.code_bundle == {"main.py": hc.graft_runtime_attachments(expected)}
    assert spec.knowledge_bases == []
    assert hc.KB_GRAFT_START not in spec.code_bundle["main.py"]


def test_build_conversion_spec_carries_model_source(monkeypatch):
    """model_source rides along with model_id. A source harness stored before the
    field existed converts to "bedrock" (Converse), never Mantle."""
    workspace = ws_ctx({"memory_id": "mem-1"})
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT}
    base = ["bedrock-agentcore==1.17.*"]

    legacy = hc.build_conversion_spec(
        _source_agent(), files, base, "aurora-support-rt", workspace
    )
    assert legacy.model_source == "bedrock"

    mantle_source = _source_agent()
    mantle_source.spec = {**mantle_source.spec,
                          "model_id": "openai.gpt-5.6-sol", "model_source": "mantle"}
    converted = hc.build_conversion_spec(
        mantle_source, files, base, "aurora-support-rt", workspace
    )
    assert converted.model_id == "openai.gpt-5.6-sol"
    assert converted.model_source == "mantle"
    # The CLI export builds its own model (model/load.py), not the strands
    # template's build_model(), so what the conversion owes a Mantle harness is
    # the openai extra — flatten_requirements drops it as a base-pin name.
    from app.deployer.zip_runtime import _method_requirements

    assert any("[openai]" in r for r in _method_requirements(converted))
    assert not any("[openai]" in r for r in _method_requirements(legacy))


SKILL_URI = "s3://launchpad-artifacts-1-us-west-2/skills/lab-quota-answering/"


@pytest.mark.parametrize("with_kb", [False, True], ids=["skills", "skills-and-kb"])
def test_build_skills_without_memory_preserves_resources_and_bundle(with_kb):
    source = _source_agent()
    source.spec = {
        **source.spec,
        "memory": {"short_term": False, "long_term": False},
        "skills": [SKILL_URI],
        "knowledge_bases": [
            {"kb_id": "KB111", "name": "product-docs", "description": "Product manuals"},
        ] if with_kb else [],
        "tool_description_overrides": {"kb_search": "Reviewed product search"} if with_kb else {},
    }
    original_spec = json.loads(json.dumps(source.spec))
    files = {"main.py": SKILLS_NOMEMORY_MAIN_PY, "pyproject.toml": PYPROJECT}
    # Even when the workspace has Memory, this export must remain Memory-free.
    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "product-support-rt",
        ws_ctx({"memory_id": "mem-1"}),
    )

    assert spec.method == "zip_runtime"
    assert not spec.memory.short_term and not spec.memory.long_term
    assert not any(key.startswith("MEMORY_") for key in spec.env)
    assert "memory" not in spec.conversion_notes
    assert spec.skills == sorted([SKILL_URI, "s3://example-artifacts/skills/product-support/"])
    assert spec.conversion_notes["skills"].startswith("wired (2 bundle(s)")
    assert spec.source_harness["agent_id"] == source.id
    assert [kb.model_dump() for kb in spec.knowledge_bases] == source.spec["knowledge_bases"]
    assert source.spec == original_spec
    assert files["main.py"] == SKILLS_NOMEMORY_MAIN_PY

    assert spec.code_bundle and "pyproject.toml" not in spec.code_bundle
    for path, content in spec.code_bundle.items():
        compile(content, path, "exec")
    main_py = spec.code_bundle["main.py"]
    assert (
        "agent = get_or_create_agent(_skill_plugins)\n"
        "    _launchpad_apply_tool_descriptions(agent)"
    ) in main_py
    assert "plugins=skill_plugins or None" in main_py
    assert "asyncio.to_thread(resolve_s3_skills, s3_skill_sources, None)" in main_py
    assert "system_prompt=resolve_system_prompt()" in main_py
    assert hc.graft_config_bundle(
        main_py,
        default_system_prompt=spec.system_prompt,
        tool_description_overrides=spec.tool_description_overrides,
    ) == main_py

    if with_kb:
        assert set(spec.code_bundle) == {"main.py", "launchpad_kb_tools.py"}
        assert "KB111" in spec.code_bundle["launchpad_kb_tools.py"]
        assert "tools.extend([kb_search, kb_deep_search])" in main_py
        assert spec.system_prompt.startswith(source.spec["system_prompt"])
        assert "`kb_search`" in spec.system_prompt and "`kb_deep_search`" in spec.system_prompt
        assert spec.tool_description_overrides["kb_search"] == "Reviewed product search"
        assert spec.tool_description_overrides["kb_deep_search"].startswith("Deep-search")
        assert spec.conversion_notes["knowledge_bases"].startswith("wired (direct")
        assert hc.graft_direct_kb_tools(main_py) == main_py
    else:
        assert set(spec.code_bundle) == {"main.py"}
        assert spec.system_prompt == source.spec["system_prompt"]
        assert hc.KB_GRAFT_START not in main_py
        assert "knowledge_bases" not in spec.conversion_notes


def test_discover_skills_reads_the_exported_source_lists():
    files = {
        "main.py": (
            "skill_paths = []\n"
            f's3_skill_sources = ["{SKILL_URI}"]\n'
            'git_skill_sources = ["https://example.invalid/repo.git"]\n'
        ),
        "notes.md": f's3_skill_sources = ["{SKILL_URI}"]',  # not python — ignored
    }
    s3_uris, other = hc.discover_skills(files)
    assert s3_uris == [SKILL_URI]
    assert other == ["https://example.invalid/repo.git"]


def test_conversion_carries_skills_so_the_exec_role_grants_s3_read(monkeypatch):
    """`agent_iam` gates the skill S3 statement on `spec.skills`. Dropping the
    field made the deploy report success and the runtime fail at INVOKE with
    `Failed to resolve S3 skill … AccessDenied`, because the exported code fetches
    the prefixes it baked in."""
    workspace = ws_ctx({"memory_id": "mem-1"})
    source = _source_agent()
    source.spec = {**source.spec, "skills": [SKILL_URI]}
    files = {
        "main.py": MAIN_PY + f'\ns3_skill_sources = ["{SKILL_URI}"]\n',
        "pyproject.toml": PYPROJECT,
    }

    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", workspace
    )

    assert spec.skills == [SKILL_URI]
    assert spec.conversion_notes["skills"].startswith("wired")


def test_skills_only_the_exported_code_names_are_still_granted(monkeypatch):
    """The grant must cover what the CODE fetches. A source row that never
    recorded the bundle (or recorded it before the export changed) would
    otherwise authorize the role for the wrong thing."""
    workspace = ws_ctx({"memory_id": "mem-1"})
    source = _source_agent()  # ledger row has NO skills
    files = {
        "main.py": MAIN_PY + f'\ns3_skill_sources = ["{SKILL_URI}"]\n',
        "pyproject.toml": PYPROJECT,
    }

    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", workspace
    )

    assert spec.skills == [SKILL_URI]


def test_non_s3_skill_sources_are_flagged_not_silently_claimed(monkeypatch):
    workspace = ws_ctx({"memory_id": "mem-1"})
    files = {
        "main.py": MAIN_PY
        + '\ngit_skill_sources = ["https://example.invalid/repo.git"]\n',
        "pyproject.toml": PYPROJECT,
    }

    spec = hc.build_conversion_spec(
        _source_agent(), files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt",
        workspace,
    )

    assert spec.skills == []  # no S3 prefix to grant
    assert spec.conversion_notes["skills_non_s3"].startswith("not verified")


def test_a_skill_free_harness_claims_nothing_about_skills(monkeypatch):
    workspace = ws_ctx({"memory_id": "mem-1"})
    spec = hc.build_conversion_spec(
        _source_agent(),
        {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT},
        ["bedrock-agentcore==1.17.*"],
        "aurora-support-rt",
        workspace,
    )
    assert spec.skills == []
    assert "skills" not in spec.conversion_notes
    assert "skills_non_s3" not in spec.conversion_notes


def test_pins_are_resolved_against_the_specs_own_platform_list(monkeypatch):
    """A Mantle harness (the lab-quota-advisor shape) must resolve its pins against
    the Mantle extras too. Resolving against the base list alone is what produced
    `mcp==2.0.0` — un-lockable, because strands-agents caps `mcp<2.0.0`."""
    workspace = ws_ctx({"memory_id": "mem-1"})
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT}
    mantle_source = _source_agent()
    mantle_source.spec = {**mantle_source.spec, "model_source": "mantle"}

    platform = platform_requirements(*hc.conversion_platform_inputs(mantle_source))
    hc.build_conversion_spec(
        mantle_source, files, platform, "aurora-support-rt", workspace
    )

    assert RESOLVED_AGAINST, "resolve_pins was never called"
    resolved_against = RESOLVED_AGAINST[-1]
    assert "strands-agents[openai]>=1.47,<2" in resolved_against
    assert "openai>=2,<3" in resolved_against
    assert any(r.startswith("strands-agents[otel]") for r in resolved_against)


def test_the_pin_platform_matches_what_the_package_stage_will_prepend(monkeypatch):
    """Drift guard. The router derives the platform list *before* the spec exists;
    if that derivation disagrees with the spec actually built, pins are resolved
    against a graph the deploy never uses — silently reintroducing this whole bug.
    """
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT}
    for model_source in ("bedrock", "mantle"):
        source = _source_agent()
        source.spec = {**source.spec, "model_source": model_source}

        # what the router computes up front …
        platform = platform_requirements(*hc.conversion_platform_inputs(source))
        spec = hc.build_conversion_spec(
            source, files, platform, "aurora-support-rt", ws_ctx()
        )

        # … must equal what the package stage prepends to the resulting spec
        assert platform == platform_requirements(
            spec.method, spec.model_source, spec.protocol
        )
        assert _method_requirements(spec) == platform + spec.requirements


def test_the_source_ranges_are_recorded_beside_the_pins(monkeypatch):
    """#300 AC6: pyproject.toml is dropped from the bundle, so the conversion keeps
    the Harness's flattened ranges on `requirement_ranges` — what a later rebuild
    re-resolves from once the platform's lists move past the stored pins."""
    source = _source_agent()
    platform = platform_requirements(*hc.conversion_platform_inputs(source))
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT}
    spec = hc.build_conversion_spec(source, files, platform, "aurora-support-rt", ws_ctx())

    assert spec.requirement_ranges == hc.flatten_requirements(files, platform)
    # mcp is named by the platform's base list (capped <2), so the Harness's own
    # `mcp >= 1.19.0` is deduped against it
    assert spec.requirement_ranges == ["botocore[crt] >= 1.35.0"]
    # the pins are still what the (stubbed) resolver made of those same ranges
    assert spec.requirements == ["botocore[crt]==9.9.9"]
    # and the field round-trips through the ledger shape a redeploy validates
    assert AgentSpec(**spec.model_dump()).requirement_ranges == spec.requirement_ranges


def test_a_harness_with_no_extra_dependencies_records_no_ranges(monkeypatch):
    source = _source_agent()
    platform = platform_requirements(*hc.conversion_platform_inputs(source))
    no_extras = "\n".join(
        line for line in PYPROJECT.splitlines() if "botocore" not in line and "mcp" not in line
    )
    spec = hc.build_conversion_spec(
        source, {"main.py": MAIN_PY, "pyproject.toml": no_extras}, platform,
        "aurora-support-rt", ws_ctx(),
    )
    assert spec.requirements == []
    assert spec.requirement_ranges is None


def test_ranges_that_do_not_fit_the_field_are_left_out_not_fatal(monkeypatch):
    """The field refuses non-plain lines and more than 100 entries; the conversion
    records what fits instead of failing — an unrecorded pin re-resolves from its
    bare name, like a pre-#300 twin."""
    source = _source_agent()
    platform = platform_requirements(*hc.conversion_platform_inputs(source))
    many = [f"pkg{i} >= 1.0" for i in range(105)]
    pyproject = PYPROJECT.replace(
        '"mcp >= 1.19.0",',
        '"mcp >= 1.19.0",\n    "legacy-paren (>=1.0)",\n'
        + "\n".join(f'    "{entry}",' for entry in many),
    )
    spec = hc.build_conversion_spec(
        source, {"main.py": MAIN_PY, "pyproject.toml": pyproject}, platform,
        "aurora-support-rt", ws_ctx(),
    )
    # botocore + legacy-paren + 105 (mcp is the platform's: deduped)
    assert len(spec.requirements) == 1 + 1 + 105
    assert len(spec.requirement_ranges) == 100
    assert "legacy-paren (>=1.0)" not in spec.requirement_ranges
    assert spec.requirement_ranges[:3] == [
        "botocore[crt] >= 1.35.0", "pkg0 >= 1.0", "pkg1 >= 1.0",
    ]


def test_code_bundle_validation():
    base = {"name": "x-agent", "method": "zip_runtime", "system_prompt": "p"}
    with pytest.raises(ValueError, match="main.py"):
        AgentSpec(**base, code_bundle={"other.py": "x"})
    with pytest.raises(ValueError, match="safe relative"):
        AgentSpec(**base, code_bundle={"main.py": "x", "../evil.py": "x"})
    with pytest.raises(ValueError, match="mutually exclusive"):
        AgentSpec(**base, code="single", code_bundle={"main.py": "x"})
    ok = AgentSpec(**base, code_bundle={"main.py": "x", "pkg/mod.py": "y"})
    assert ok.code_bundle["pkg/mod.py"] == "y"


def test_write_bundle_files_stages_subpackages(tmp_path):
    spec = AgentSpec(
        name="x-agent", method="zip_runtime", system_prompt="p",
        code_bundle={"main.py": "entry", "mcp_client/client.py": "mcp",
                     "memory/session.py": "mem"},
    )
    count = write_bundle_files(spec, tmp_path)
    assert count == 2  # main.py is the deployer's job
    assert (tmp_path / "mcp_client" / "client.py").read_text() == "mcp"
    assert (tmp_path / "memory" / "session.py").read_text() == "mem"
    assert not (tmp_path / "main.py").exists()


# ─── endpoint contract ──────────────────────────────────────────────────────
def _mk_agent(**kw):
    db = SessionLocal()
    agent = Agent(**{"workspace_id": DEFAULT_WORKSPACE_ID, "name": "h-src",
                     "method": "harness", "status": "active",
                     "arn": "arn:h", "spec": {"system_prompt": "sp"}, **kw})
    db.add(agent)
    db.commit()
    db.refresh(agent)
    db.close()
    return agent


def test_convert_rejects_non_harness_and_inactive(client):
    runtime_agent = _mk_agent(name="rt-src", method="zip_runtime")
    res = client.post(f"/api/agents/{runtime_agent.id}/convert")
    assert res.status_code == 400
    assert res.json()["code"] == "agent.convert_unsupported"

    inactive = _mk_agent(name="h-off", status="stopped")
    res = client.post(f"/api/agents/{inactive.id}/convert")
    assert res.status_code == 400


def test_convert_happy_path_and_in_flight_guard(client, monkeypatch):
    source = _mk_agent(name="aurora-support")
    monkeypatch.setattr(
        hc, "export_harness",
        lambda arn: {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT},
    )
    started: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async",
                        lambda job_id: started.append(job_id))

    res = client.post(f"/api/agents/{source.id}/convert")
    assert res.status_code == 202
    body = res.json()["agent"]
    assert body["name"] == "aurora-support-rt"
    assert body["method"] == "zip_runtime"
    assert body["status"] == "deploying"
    assert body["spec"]["source_harness"]["agent_id"] == source.id
    assert body["spec"]["runtime_config"] == {
        "platform_version": "V2", "billing_model": "consumption", "minimum_memory_mib": None,
    }
    assert "resolve_system_prompt()" in body["spec"]["code_bundle"]["main.py"]
    assert started, "deploy job must be kicked"

    # same source, conversion still deploying → 409
    res = client.post(f"/api/agents/{source.id}/convert")
    assert res.status_code == 409
    assert res.json()["code"] == "agent.convert_in_flight"


def test_conversions_lists_runtime_twins_of_the_source(client, monkeypatch):
    """GET …/conversions projects the ledger relation the convert stamped
    (spec.source_harness.agent_id), newest first, with each twin's latest
    deployment — and only for THIS source."""
    source = _mk_agent(name="twin-src")
    other = _mk_agent(name="twin-other")
    monkeypatch.setattr(
        hc, "export_harness",
        lambda arn: {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT},
    )
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)

    # nothing converted yet → empty, but the source is named
    res = client.get(f"/api/agents/{source.id}/conversions")
    assert res.status_code == 200
    assert res.json() == {
        "source": {"id": source.id, "name": "twin-src", "method": "harness", "status": "active"},
        "conversions": [],
    }

    twin = client.post(f"/api/agents/{source.id}/convert").json()["agent"]
    client.post(f"/api/agents/{other.id}/convert")

    res = client.get(f"/api/agents/{source.id}/conversions")
    body = res.json()
    assert [c["id"] for c in body["conversions"]] == [twin["id"]]
    row = body["conversions"][0]
    assert row["name"] == "twin-src-rt"
    assert row["status"] == "deploying"
    assert row["deployment"]["status"] == "running"
    # the capability the NEXT STEPS ladder gates the experiment link on
    assert "experiment_capability" in row

    # a deleted twin drops out; an unknown source is a 404
    db = SessionLocal()
    db.get(Agent, twin["id"]).status = "deleted"
    db.commit()
    db.close()
    assert client.get(f"/api/agents/{source.id}/conversions").json()["conversions"] == []
    assert client.get("/api/agents/nope/conversions").status_code == 404


def test_convert_happy_path_persists_direct_kb_bundle(client, monkeypatch):
    source = _mk_agent(
        name="kb-support",
        spec={
            "system_prompt": "Use the product corpus.",
            "knowledge_bases": [
                {"kb_id": "KB111", "name": "Product Docs", "description": "features"}
            ],
        },
    )
    monkeypatch.setattr(
        hc,
        "export_harness",
        lambda arn: {
            "main.py": MAIN_PY,
            "mcp_client/client.py": 'url = os.environ.get("GATEWAY_GATEWAY_X_URL")',
        },
    )
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)

    res = client.post(f"/api/agents/{source.id}/convert")

    assert res.status_code == 202
    spec = res.json()["agent"]["spec"]
    assert spec["knowledge_bases"][0]["kb_id"] == "KB111"
    assert "launchpad_kb_tools.py" in spec["code_bundle"]
    assert "kb_search" in spec["code_bundle"]["main.py"]
    assert "`kb_deep_search`" in spec["system_prompt"]
    assert "GATEWAY_GATEWAY_X_URL" not in spec["env"]


def test_convert_name_dedupe(client, monkeypatch):
    source = _mk_agent(name="hr-assistant")
    _mk_agent(name="hr-assistant-rt", method="zip_runtime")  # name taken (active)
    monkeypatch.setattr(hc, "export_harness",
                        lambda arn: {"main.py": MAIN_PY})
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    res = client.post(f"/api/agents/{source.id}/convert")
    assert res.status_code == 202
    assert res.json()["agent"]["name"] == "hr-assistant-rt-2"


def test_convert_graft_failure_is_clean(client, monkeypatch):
    source = _mk_agent(name="h-graftless")
    monkeypatch.setattr(hc, "export_harness",
                        lambda arn: {"main.py": "print('no anchors')"})
    res = client.post(f"/api/agents/{source.id}/convert")
    assert res.status_code == 502
    assert res.json()["code"] == "agent.convert_failed"
    db = SessionLocal()
    leftovers = db.query(Agent).filter(Agent.name.like("h-graftless-rt%")).all()
    db.close()
    assert leftovers == []  # no half-registered row (A2)


def test_convert_missing_managed_cli_uses_app_error_without_row(
    client, tmp_path, monkeypatch
):
    source = _mk_agent(name="h-cli-missing")
    monkeypatch.setattr(hc, "MANAGED_AGENTCORE_CLI", tmp_path / "missing")
    monkeypatch.setattr(hc, "_SCRATCH_DIR", tmp_path / "harness-export")

    res = client.post(f"/api/agents/{source.id}/convert")

    assert res.status_code == 502
    assert res.json()["code"] == "agent.convert_cli_missing"
    assert "make bootstrap" in res.json()["message"]
    db = SessionLocal()
    leftovers = db.query(Agent).filter(Agent.name.like("h-cli-missing-rt%")).all()
    db.close()
    assert leftovers == []


def test_convert_direct_kb_anchor_failure_is_clean(client, monkeypatch):
    source = _mk_agent(
        name="h-kb-graftless",
        spec={
            "system_prompt": "Use the corpus.",
            "knowledge_bases": [{"kb_id": "KB111", "name": "Docs"}],
        },
    )
    monkeypatch.setattr(
        hc,
        "export_harness",
        lambda arn: {"main.py": MAIN_PY.replace("tools = []", "tools = [shell]")},
    )
    res = client.post(f"/api/agents/{source.id}/convert")
    assert res.status_code == 502
    assert "direct KB graft anchor missing" in res.json()["message"]
    db = SessionLocal()
    leftovers = db.query(Agent).filter(Agent.name.like("h-kb-graftless-rt%")).all()
    db.close()
    assert leftovers == []


def test_flatten_sse_text_joins_deltas_and_raises_on_error():
    from app.services.agentcore.runtime import flatten_sse_text

    sse = (
        'data: {"event": {"messageStart": {"role": "assistant"}}}\n\n'
        'data: {"event": {"contentBlockDelta": {"delta": {"text": "Aurora "}}}}\n\n'
        'data: {"event": {"contentBlockDelta": {"delta": {"text": "Deck"}}}}\n\n'
    )
    assert flatten_sse_text(sse) == "Aurora Deck"
    assert flatten_sse_text('{"result": "plain json"}') is None
    assert flatten_sse_text("") is None
    with pytest.raises(RuntimeError, match="boom"):
        flatten_sse_text('data: {"event": {"runtimeClientError": "boom"}}\n')


def test_last_json_skips_update_notice():
    out = json.dumps({"success": True, "agentPath": "/x"}) + \
        "\n\nUpdate available: 0.21.1 → 0.24.0\n"
    # update notice AFTER the json — reversed scan still finds the object
    assert hc._last_json(out)["success"] is True


def test_last_json_rejects_non_object_json():
    with pytest.raises(hc.ConversionError, match="returned no JSON"):
        hc._last_json('["not", "a", "result"]\n')


# ─── managed CLI ────────────────────────────────────────────────────────────
def _managed_cli(tmp_path: Path) -> Path:
    cli = tmp_path / "agentcore-cli" / "node_modules" / ".bin" / "agentcore"
    cli.parent.mkdir(parents=True)
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    return cli


def test_managed_cli_missing_uses_existing_error_boundary(tmp_path, monkeypatch):
    monkeypatch.setattr(hc, "MANAGED_AGENTCORE_CLI", tmp_path / "missing")

    with pytest.raises(AppError) as exc_info:
        hc.resolve_agentcore_cli()

    assert exc_info.value.code == "agent.convert_cli_missing"
    assert exc_info.value.status_code == 502
    assert "make bootstrap" in exc_info.value.message


def test_managed_cli_timeout_uses_conversion_error(tmp_path, monkeypatch):
    cli = _managed_cli(tmp_path)
    monkeypatch.setattr(hc, "MANAGED_AGENTCORE_CLI", cli)

    def timed_out(cmd, cwd):
        raise hc.subprocess.TimeoutExpired(cmd=cmd, timeout=hc.EXPORT_TIMEOUT_S)

    monkeypatch.setattr(hc, "_run", timed_out)

    with pytest.raises(hc.ConversionError, match="timed out after 120 seconds"):
        hc._run_agentcore(["export"], cwd=tmp_path)


def test_scratch_create_uses_managed_cli_path(tmp_path, monkeypatch):
    cli = _managed_cli(tmp_path)
    scratch = tmp_path / "harness-export"
    project = scratch / hc.SCRATCH_PROJECT
    calls = []
    monkeypatch.setattr(hc, "MANAGED_AGENTCORE_CLI", cli)
    monkeypatch.setattr(hc, "_SCRATCH_DIR", scratch)

    def fake_run(cmd, cwd):
        calls.append((cmd, cwd))
        return SimpleNamespace(
            stdout=json.dumps({"success": True, "projectPath": str(project)})
        )

    monkeypatch.setattr(hc, "_run", fake_run)

    assert hc.ensure_scratch_project() == project
    assert calls == [
        (
            [
                str(cli),
                "create",
                "--project-name",
                hc.SCRATCH_PROJECT,
                "--no-agent",
                "--json",
            ],
            scratch,
        )
    ]


def test_harness_export_uses_managed_cli_path(tmp_path, monkeypatch):
    cli = _managed_cli(tmp_path)
    scratch = tmp_path / "harness-export"
    project = scratch / hc.SCRATCH_PROJECT
    project.mkdir(parents=True)
    exported = tmp_path / "exported"
    exported.mkdir()
    (exported / "main.py").write_text("print('exported')\n")
    calls = []
    monkeypatch.setattr(hc, "MANAGED_AGENTCORE_CLI", cli)
    monkeypatch.setattr(hc, "_SCRATCH_DIR", scratch)

    def fake_run(cmd, cwd):
        calls.append((cmd, cwd))
        return SimpleNamespace(
            stdout=json.dumps({"success": True, "agentPath": str(exported)})
        )

    monkeypatch.setattr(hc, "_run", fake_run)

    assert hc.export_harness("arn:harness") == {"main.py": "print('exported')\n"}
    assert len(calls) == 1
    cmd, cwd = calls[0]
    assert cwd == project
    target = cmd[cmd.index("--target-agent-name") + 1]
    assert cmd == [
        str(cli),
        "export",
        "harness",
        "--arn",
        "arn:harness",
        "--target-agent-name",
        target,
        "--build",
        "CodeZip",
        "--json",
    ]


def test_harness_export_never_reuses_a_target_agent_name(tmp_path, monkeypatch):
    """The CLI derives `<harnessName>Agent` and REFUSES to overwrite it, so a
    default-named export makes every second conversion of the same harness fail
    with `A runtime agent named "…" already exists`. A per-call name also stops two
    concurrent conversions from sharing an export directory.
    """
    cli = _managed_cli(tmp_path)
    scratch = tmp_path / "harness-export"
    (scratch / hc.SCRATCH_PROJECT).mkdir(parents=True)
    monkeypatch.setattr(hc, "MANAGED_AGENTCORE_CLI", cli)
    monkeypatch.setattr(hc, "_SCRATCH_DIR", scratch)
    targets = []

    def fake_run(cmd, cwd):
        target = cmd[cmd.index("--target-agent-name") + 1]
        targets.append(target)
        exported = tmp_path / "exports" / target
        exported.mkdir(parents=True)
        (exported / "main.py").write_text("print('exported')\n")
        return SimpleNamespace(
            stdout=json.dumps({"success": True, "agentPath": str(exported)})
        )

    monkeypatch.setattr(hc, "_run", fake_run)

    for _ in range(2):
        assert hc.export_harness("arn:harness") == {"main.py": "print('exported')\n"}

    assert len(set(targets)) == 2, "the same target name was reused"
    # read into memory, then gone: the scratch tree is not an artifact of record
    assert not [p for p in (tmp_path / "exports").iterdir()]


def test_build_conversion_spec_carries_gateway_attachments(monkeypatch):
    """Requirement B / R5. Dropping the gateway ToolRef is the same failure shape
    as the dropped spec.skills once was: the deploy reports READY and the runtime
    reaches no tools, because agent_iam gates the AgentCore Identity statements —
    and the invoke chain gates runtimeUserId — on that field being present."""
    workspace = ws_ctx({
            "memory_id": "mem-1",
            "gateway_id": "launchpad-gw-a1b2c3d4e5",
            "gateway_url": "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp",
        })
    source = _source_agent()
    source.spec = {
        **source.spec,
        "tools": [
            {"type": "gateway", "name": "hr-database",
             "config": {"gateway_id": "launchpad-gw-a1b2c3d4e5"}},
            {"type": "mcp", "name": "deepwiki", "config": {"url": "https://x/mcp"}},
            {"type": "builtin", "name": "code-interpreter"},
        ],
    }
    files = {
        "main.py": MAIN_PY, "pyproject.toml": PYPROJECT,
        "mcp_client/client.py":
            'url = os.environ.get("GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL")',
    }
    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", workspace,
    )
    # gateway + mcp carried (both drive _uses_gateway); builtin is a Harness-only
    # tool type the exported code does not reproduce
    assert [(t.type, t.name) for t in spec.tools] == [
        ("gateway", "hr-database"), ("mcp", "deepwiki"),
    ]
    assert spec.tools[0].config["gateway_id"] == "launchpad-gw-a1b2c3d4e5"
    from app.services.agent_iam import _uses_gateway
    assert _uses_gateway(spec) is True
    from app.templates.gateway_support import runtime_user_id
    assert runtime_user_id(spec.model_dump(), "river") == "river"
    # env wired, soft-fail graft applied, and the note says so truthfully
    assert spec.env["GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL"] == (
        "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp"
    )
    assert hc.GW_SOFTFAIL_START in spec.code_bundle["main.py"]
    assert spec.conversion_notes["gateway"].startswith("wired")
    assert spec.conversion_notes["gateway_tools"].startswith("wired (2 attachment")
    assert "kb_gateway" not in spec.conversion_notes


def test_build_conversion_spec_skips_the_softfail_graft_without_a_gateway_client(
    monkeypatch,
):
    """An export carrying no mcp_client/client.py has no gateway to soft-fail. That
    is benign — it must not fail the conversion and must not graft anything."""
    workspace = ws_ctx({"memory_id": "mem-1"})
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT}
    spec = hc.build_conversion_spec(
        _source_agent(), files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", workspace,
    )
    assert spec.tools == []
    assert hc.GW_SOFTFAIL_START not in spec.code_bundle["main.py"]
    assert "gateway_tools" not in spec.conversion_notes


# ─── lazy gateway token graft ────────────────────────────────────────────────
def test_lazy_gateway_token_graft_moves_the_fetch_into_the_transport():
    """The measured root cause of a tool-less converted runtime: the export bakes
    the Authorization header at MODULE scope, but the workload access token the M2M
    exchange needs is a per-request context value. MCPClient's transport callable is
    lazy (ToolProvider.load_tools), so moving just the fetch there is enough."""
    grafted = hc.graft_lazy_gateway_token(MCP_CLIENT_PY)
    compile(grafted, "client.py", "exec")
    assert hc.GW_LAZY_TOKEN_MARK in grafted
    # the fetch now lives inside the callable, not at return-statement level
    fetch_at = grafted.index("_token = _get_bearer_token_launchpad_gw()")
    def_at = grafted.index(f"def {hc.GW_LAZY_TOKEN_MARK}()")
    return_at = grafted.index(f"return {hc.GW_NO_BUNDLE_CLIENT}({hc.GW_LAZY_TOKEN_MARK}")
    assert def_at < fetch_at < return_at
    # no eager fetch survives
    assert "\n    token = _get_bearer_token_launchpad_gw()" not in grafted
    assert "lambda: streamablehttp_client(url, headers=headers)" not in grafted
    # the constructor keyword the CLI emitted is preserved
    assert 'prefix="launchpad_gw"' in grafted


def test_lazy_gateway_token_graft_is_idempotent():
    once = hc.graft_lazy_gateway_token(MCP_CLIENT_PY)
    assert hc.graft_lazy_gateway_token(once) == once


def test_lazy_gateway_token_graft_fails_on_a_missing_anchor():
    with pytest.raises(hc.ConversionError, match="_get_bearer_token"):
        hc.graft_lazy_gateway_token(
            MCP_CLIENT_PY.replace("token = _get_bearer_token_launchpad_gw()", "token = None")
        )


def test_conversion_applies_both_gateway_grafts(monkeypatch):
    workspace = ws_ctx({
            "memory_id": "mem-1",
            "gateway_id": "launchpad-gw-a1b2c3d4e5",
            "gateway_url": "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp",
        })
    source = _source_agent()
    source.spec = {**source.spec,
                   "tools": [{"type": "gateway", "name": "hr-database"}]}
    files = {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT,
             "mcp_client/client.py": MCP_CLIENT_PY}
    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", workspace,
    )
    # main.py: the import-time crash is contained
    assert hc.GW_SOFTFAIL_START in spec.code_bundle["main.py"]
    # client.py: the token fetch is deferred into the request
    assert hc.GW_LAZY_TOKEN_MARK in spec.code_bundle["mcp_client/client.py"]
    compile(spec.code_bundle["mcp_client/client.py"], "client.py", "exec")
    compile(spec.code_bundle["main.py"], "main.py", "exec")


# ─── native Harness tools the export drops ──────────────────────────────────
# Live 2026-09-27: a Harness with allowedTools ['@launchpad_kb_gw', 'skills',
# 'file_operations'] exported without file_operations — the CLI only enables a
# builtin whose allowedTools entry matches `builtin/<name>` — so the Runtime twin
# could not read its Skill's references/output-template.md.
CLI_TEMPLATE = (FIXTURES / "agentcore_cli_strands_main_template.py").read_text()
# the real export of that Harness (account id redacted): no shell, no file_operations
DROPPED_MAIN_PY = (FIXTURES / "harness_export_kb_skills_fileops_dropped_main.py").read_text()


def test_native_graft_adds_the_cli_file_operations_tool_idempotently():
    assert "def file_operations(" not in DROPPED_MAIN_PY
    grafted = hc.graft_native_tools(DROPPED_MAIN_PY, ["file_operations"], CLI_TEMPLATE)

    compile(grafted, "main.py", "exec")
    assert grafted.count("def file_operations(") == 1
    assert grafted.count("tools.append(file_operations)") == 1
    assert "\nimport os\n" in grafted and "def shell(" not in grafted
    assert grafted.index("tools = []") < grafted.index(hc.NATIVE_GRAFT_START)
    assert grafted.index(hc.NATIVE_GRAFT_END) < grafted.index("Agent(")
    assert hc.graft_native_tools(grafted, ["file_operations"], CLI_TEMPLATE) == grafted


def test_native_graft_is_a_noop_when_the_export_kept_the_tool():
    exported = hc.graft_native_tools(DROPPED_MAIN_PY, ["shell"], CLI_TEMPLATE)
    marked = exported.replace(hc.NATIVE_GRAFT_START, "").replace(hc.NATIVE_GRAFT_END, "")
    assert hc.graft_native_tools(marked, ["shell"], CLI_TEMPLATE) == marked


def test_native_graft_fails_loudly_on_codegen_drift():
    with pytest.raises(hc.ConversionError, match="tools = \\[\\] collection"):
        drifted = DROPPED_MAIN_PY.replace("tools = []", "tools = [x]")
        hc.graft_native_tools(drifted, ["shell"], CLI_TEMPLATE)
    with pytest.raises(hc.ConversionError, match="no self-contained file_operations"):
        hc.graft_native_tools(DROPPED_MAIN_PY, ["file_operations"], "{{#if hasShell}}\n{{/if}}")


def test_grafted_file_operations_reads_a_skill_reference(tmp_path):
    block = hc.native_tool_block(CLI_TEMPLATE, "file_operations")
    scope: dict = {"tool": lambda fn: fn, "tools": []}
    exec("import os\n" + block, scope)  # noqa: S102 — the CLI's own template code
    ref = tmp_path / "references" / "output-template.md"
    ref.parent.mkdir()
    ref.write_text("| 项目 | 上限 |\n")

    assert "项目" in scope["file_operations"]("view", str(ref))
    assert scope["tools"] == [scope["file_operations"]]


def test_build_conversion_spec_restores_selected_native_tools(monkeypatch):
    template = FIXTURES / "agentcore_cli_strands_main_template.py"
    monkeypatch.setattr(hc, "NATIVE_TOOL_TEMPLATE", template)
    source = _source_agent()
    source.spec = {**source.spec, "native_tools": ["file_operations"]}
    files = {"main.py": DROPPED_MAIN_PY, "pyproject.toml": PYPROJECT}

    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", ws_ctx({})
    )

    assert "def file_operations(" in spec.code_bundle["main.py"]
    assert "def shell(" not in spec.code_bundle["main.py"]
    assert spec.conversion_notes["native_tools"].startswith("wired (file_operations")


def test_build_conversion_spec_needs_no_template_without_native_tools(monkeypatch):
    monkeypatch.setattr(hc, "NATIVE_TOOL_TEMPLATE", Path("/nonexistent/main.py"))
    files = {"main.py": DROPPED_MAIN_PY, "pyproject.toml": PYPROJECT}

    spec = hc.build_conversion_spec(
        _source_agent(), files, ["bedrock-agentcore==1.17.*"], "aurora-support-rt", ws_ctx({})
    )

    assert "def file_operations(" not in spec.code_bundle["main.py"]
    assert "native_tools" not in spec.conversion_notes


# ─── Gateway clients the CLI export drops for a narrowed Harness ─────────────
NARROWED_MAIN = (FIXTURES / "harness_export_narrowed_gateway_dropped_main.py").read_text()
NARROWED_CLIENT = (FIXTURES / "harness_export_narrowed_gateway_dropped_client.py").read_text()
GW_ARN = "arn:aws:bedrock-agentcore:us-east-1:1:gateway/launchpad-gw-a1b2c3d4e5"
KB_GW_ARN = "arn:aws:bedrock-agentcore:us-east-1:1:gateway/launchpad-kb-gw-f6g7h8i9j0"


def _gw_tool(name, arn):
    return {"type": "agentcore_gateway", "name": name, "config": {"agentCoreGateway": {
        "gatewayArn": arn,
        "outboundAuth": {"oauth": {
            "providerArn": "arn:aws:bedrock-agentcore:us-east-1:1:token-vault/default/"
                           "oauth2credentialprovider/launchpad-gw-m2m",
            "scopes": ["launchpad-gw/invoke"], "grantType": "CLIENT_CREDENTIALS"}},
    }}}


NARROWED_HARNESS = {
    "tools": [_gw_tool("launchpad_gw", GW_ARN), _gw_tool("launchpad_kb_gw", KB_GW_ARN)],
    "allowedTools": ["@launchpad_gw/anyhr-leave___get_leave_balance",
                     "@launchpad_gw/anyhr-leave___list_leave_requests", "@launchpad_kb_gw"],
}


def _narrowed_files():
    return {"main.py": NARROWED_MAIN, "mcp_client/client.py": NARROWED_CLIENT,
            "pyproject.toml": PYPROJECT}


def test_real_narrowed_export_carries_no_gateway_client():
    """The recorded CLI 0.21.1 export of a Harness whose allowedTools are target-scoped
    selectors: the client module is an empty scaffold and main never calls it."""
    assert "MCPClient(" not in NARROWED_CLIENT
    assert "get_all_gateway_mcp_clients" not in NARROWED_MAIN
    assert "mcp_clients = []" in NARROWED_MAIN


def test_missing_gateway_clients_are_rebuilt_with_the_harness_narrowing():
    grafted = hc.graft_missing_gateway_clients(
        _narrowed_files(), NARROWED_HARNESS["tools"], NARROWED_HARNESS["allowedTools"],
        skip_gateway_arns=frozenset([KB_GW_ARN]),
    )
    client = grafted["mcp_client/client.py"]
    compile(client, "client.py", "exec")
    compile(grafted["main.py"], "main.py", "exec")
    assert hc.GW_CLIENTS_MARK in client
    assert 'os.environ.get("GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL")' in client
    assert "provider_name='launchpad-gw-m2m'" in client
    assert ("tool_filters={'allowed': ['anyhr-leave___get_leave_balance', "
            "'anyhr-leave___list_leave_requests']}") in client
    assert "launchpad_kb_gw" not in client  # replaced by direct KB retrieval
    assert "from bedrock_agentcore.identity import requires_access_token" in client
    assert client.count("from strands.tools.mcp.mcp_client import MCPClient") == 1
    assert grafted["main.py"].count("mcp_clients += get_all_gateway_mcp_clients()") == 1
    # idempotent
    assert hc.graft_missing_gateway_clients(
        grafted, NARROWED_HARNESS["tools"], NARROWED_HARNESS["allowedTools"],
    ) == grafted


@pytest.mark.parametrize("allowed, expect_filter", [
    (["*"], False), (["@launchpad_gw"], False), (None, False),
    (["@launchpad_gw/anyhr-leave___*"], True),
])
def test_rebuilt_gateway_client_filter_follows_allowed_tools(allowed, expect_filter):
    grafted = hc.graft_missing_gateway_clients(
        _narrowed_files(), [_gw_tool("launchpad_gw", GW_ARN)], allowed,
    )
    client = grafted["mcp_client/client.py"]
    compile(client, "client.py", "exec")
    assert ("tool_filters" in client) is expect_filter
    if allowed == ["@launchpad_gw/anyhr-leave___*"]:
        assert "import re" in client and "re.compile(" in client


def test_unselected_or_already_exported_gateways_are_left_alone():
    files = _narrowed_files()
    assert hc.graft_missing_gateway_clients(
        files, [_gw_tool("launchpad_gw", GW_ARN)], ["@other_gw"],
    ) == files
    exported = {**files, "mcp_client/client.py": (FIXTURES / "harness_export_mcp_client.py")
                .read_text()}
    assert hc.graft_missing_gateway_clients(
        exported, [_gw_tool("launchpad_gw", GW_ARN)], None,
    ) == exported


def test_conversion_of_a_narrowed_harness_restores_its_gateway_tools():
    """End to end through build_conversion_spec: without the live Harness the export
    fails the soft-fail anchor (the prod regression); with it the clients are rebuilt
    and both the lazy-token and soft-fail grafts apply."""
    workspace = ws_ctx({
        "gateway_id": "launchpad-gw-a1b2c3d4e5",
        "gateway_url": "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp",
        "kb_gateway_arn": KB_GW_ARN,
    })
    source = _source_agent()
    source.spec = {**source.spec, "memory": {"short_term": False, "long_term": False},
                   "tools": [{"type": "gateway", "name": "anyhr-leave",
                              "config": {"gateway_id": "launchpad-gw-a1b2c3d4e5"}}]}
    with pytest.raises(hc.ConversionError, match="live Harness was not read"):
        hc.build_conversion_spec(
            source, _narrowed_files(), ["bedrock-agentcore==1.17.*"], "hr-rt", workspace,
        )
    spec = hc.build_conversion_spec(
        source, _narrowed_files(), ["bedrock-agentcore==1.17.*"], "hr-rt", workspace,
        harness=NARROWED_HARNESS,
    )
    main, client = spec.code_bundle["main.py"], spec.code_bundle["mcp_client/client.py"]
    assert hc.GW_SOFTFAIL_START in main
    assert hc.GW_LAZY_TOKEN_MARK in client
    assert "tool_filters={'allowed': [" in client
    assert spec.env["GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL"].startswith("https://")


REMOTE_MCP_URL = "https://mcp.example.com/mcp"


def _remote_mcp_source(allowed_tools=None, extra_tools=()):
    source = _source_agent()
    source.spec = {**source.spec, "memory": {"short_term": False, "long_term": False},
                   "tools": [{"type": "mcp", "name": "order-db",
                              "config": {"url": REMOTE_MCP_URL}}, *extra_tools]}
    if allowed_tools is not None:
        source.spec["allowed_tools"] = allowed_tools
    return source


def test_conversion_of_a_remote_mcp_only_harness_rebuilds_its_client():
    """Customer regression 2026-10-14: a Harness whose only MCP tool is a remote
    (registry) server failed conversion with "graft anchor missing: module-scope
    'mcp_clients += get_all_gateway_mcp_clients()' not found" — the narrowed export
    carries an empty client scaffold, and the soft-fail graft demanded a Gateway call
    whenever any gateway/mcp ToolRef was configured."""
    workspace = ws_ctx({})
    spec = hc.build_conversion_spec(
        _remote_mcp_source(), _narrowed_files(), ["bedrock-agentcore==1.17.*"],
        "order-rt", workspace,
    )
    main, client = spec.code_bundle["main.py"], spec.code_bundle["mcp_client/client.py"]
    compile(main, "main.py", "exec")
    compile(client, "client.py", "exec")
    assert "def get_all_remote_mcp_clients()" in client
    assert f"url = {REMOTE_MCP_URL!r}" in client
    # the call is contained, and no Gateway graft was forced onto a remote server
    assert hc.GW_SOFTFAIL_START in main
    assert "    mcp_clients += get_all_remote_mcp_clients()" in main
    assert "get_all_gateway_mcp_clients" not in main
    assert hc.GW_LAZY_TOKEN_MARK not in client
    assert [t.type for t in spec.tools] == ["mcp"]
    assert spec.conversion_notes["gateway_tools"].startswith("wired")


def test_remote_mcp_rebuild_follows_allowed_tools():
    narrowed = hc.graft_missing_remote_mcp_clients(
        _narrowed_files(), [hc.ToolRef(type="mcp", name="order-db",
                                       config={"url": REMOTE_MCP_URL})],
        ["@order-db/get_order", "shell"],
    )
    assert "tool_filters={'allowed': ['get_order']}" in narrowed["mcp_client/client.py"]
    unselected = hc.graft_missing_remote_mcp_clients(
        _narrowed_files(), [hc.ToolRef(type="mcp", name="order-db",
                                       config={"url": REMOTE_MCP_URL})],
        ["shell"],
    )
    assert unselected == _narrowed_files()


def test_remote_mcp_rebuild_is_idempotent_and_keeps_an_exported_client():
    tools = [hc.ToolRef(type="mcp", name="order-db", config={"url": REMOTE_MCP_URL})]
    once = hc.graft_missing_remote_mcp_clients(_narrowed_files(), tools, None)
    assert hc.graft_missing_remote_mcp_clients(once, tools, None) == once
    exported = {**_narrowed_files(), "main.py": NARROWED_MAIN.replace(
        "mcp_clients = []",
        "mcp_clients = []\nmcp_clients += get_all_remote_mcp_clients()",
    )}
    assert hc.graft_missing_remote_mcp_clients(exported, tools, None) == exported


def test_conversion_with_gateway_and_remote_mcp_rebuilds_both():
    """Remote clients construct MCPClient(...) too; they must not hide the Gateway
    clients the export dropped (the Gateway rebuild used to return early on any
    MCPClient in client.py)."""
    workspace = ws_ctx({
        "gateway_id": "launchpad-gw-a1b2c3d4e5",
        "gateway_url": "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp",
        "kb_gateway_arn": KB_GW_ARN,
    })
    source = _remote_mcp_source(extra_tools=[
        {"type": "gateway", "name": "anyhr-leave",
         "config": {"gateway_id": "launchpad-gw-a1b2c3d4e5"}}])
    spec = hc.build_conversion_spec(
        source, _narrowed_files(), ["bedrock-agentcore==1.17.*"], "hr-rt", workspace,
        harness=NARROWED_HARNESS,
    )
    main, client = spec.code_bundle["main.py"], spec.code_bundle["mcp_client/client.py"]
    compile(main, "main.py", "exec")
    compile(client, "client.py", "exec")
    assert "def get_all_gateway_mcp_clients()" in client
    assert "def get_all_remote_mcp_clients()" in client
    assert hc.GW_LAZY_TOKEN_MARK in client
    # one soft-fail block per call: a failing remote server keeps the Gateway tools
    assert main.count(hc.GW_SOFTFAIL_START) == 2
    assert "'[launchpad] remote MCP clients unavailable: '" in main
    assert "'[launchpad] gateway MCP clients unavailable: '" in main


def test_an_export_that_keeps_its_remote_client_is_not_lazy_token_grafted():
    remote_client = (
        "from mcp.client.streamable_http import streamablehttp_client\n"
        "from strands.tools.mcp.mcp_client import MCPClient\n\n"
        "def get_order_db_mcp_client() -> MCPClient | None:\n"
        f"    url = {REMOTE_MCP_URL!r}\n"
        "    return MCPClient(lambda: streamablehttp_client(url))\n\n"
        "def get_all_remote_mcp_clients() -> list[MCPClient]:\n"
        "    clients = [get_order_db_mcp_client()]\n"
        "    return [c for c in clients if c is not None]\n"
    )
    assert hc.graft_lazy_gateway_token(remote_client) == remote_client


def test_convert_route_reads_the_live_harness_only_for_gateway_sources(client, monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(agents_router.harness_api, "get_harness",
                        lambda control, harness_id: seen.append(harness_id) or {})
    monkeypatch.setattr(
        hc, "export_harness", lambda arn: {"main.py": MAIN_PY, "pyproject.toml": PYPROJECT},
    )
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    plain = _mk_agent(name="plain-src")
    assert client.post(f"/api/agents/{plain.id}/convert").status_code == 202
    assert seen == []
    gw = _mk_agent(name="gw-src", resource_id="gw_src-H1", spec={
        "system_prompt": "sp", "tools": [{"type": "gateway", "name": "hr-database"}]})
    client.post(f"/api/agents/{gw.id}/convert")
    assert seen == ["gw_src-H1"]


def test_twin_gateway_client_drops_config_bundle_baggage():
    """Behind the experiment Gateway the twin receives the routed bundle as OTel
    baggage; launchpad-gw 400s tools/list when that baggage reaches it (live,
    2026-09-30). Every session start and background call must run without it."""
    from opentelemetry import baggage, context

    grafted = hc.graft_lazy_gateway_token(MCP_CLIENT_PY)
    start = grafted.index("_LAUNCHPAD_BUNDLE_BAGGAGE = ")
    end = grafted.rindex("context.detach(token)\n") + len("context.detach(token)\n")
    seen: list[dict] = []
    forwarded: list[tuple] = []

    class FakeMCPClient:
        # Strands >= 1.68 signatures (the contract test below pins them to the real class)
        def start(self):
            seen.append(dict(baggage.get_all()))

        def _invoke_on_background_thread(self, coro, cancel_signal=None, cancellation_state=None):
            seen.append(dict(baggage.get_all()))
            forwarded.append((cancel_signal, cancellation_state))
            return coro

    namespace = {"MCPClient": FakeMCPClient}
    exec(compile(grafted[start:end], "client.py", "exec"), namespace)  # noqa: S102
    client = namespace[hc.GW_NO_BUNDLE_CLIENT]()
    ctx = context.get_current()
    for key, value in (("aws.agentcore.configbundle_arn", "arn:bundle"),
                       ("aws.agentcore.configbundle_version", "v1"), ("keep", "me")):
        ctx = baggage.set_baggage(key, value, context=ctx)
    token = context.attach(ctx)
    try:
        client.start()
        assert client._invoke_on_background_thread("coro") == "coro"
        assert client._invoke_on_background_thread(
            "coro", cancel_signal="sig", cancellation_state="state"
        ) == "coro"
        after = dict(baggage.get_all())
    finally:
        context.detach(token)
    assert seen == [{"keep": "me"}] * 3
    assert forwarded == [(None, None), ("sig", "state")]
    assert after["aws.agentcore.configbundle_arn"] == "arn:bundle"  # caller untouched


# The override block a twin converted before the Strands 1.68 pin (#408) carries in its
# stored mcp_client/client.py: `_invoke_on_background_thread(self, coro)` only.
PRE_1_68_NO_BUNDLE_BLOCK = '''

_LAUNCHPAD_BUNDLE_BAGGAGE = ("aws.agentcore.configbundle_arn", "aws.agentcore.configbundle_version")


def _launchpad_attach_without_bundle_baggage():
    from opentelemetry import baggage, context

    current = context.get_current()
    for key in _LAUNCHPAD_BUNDLE_BAGGAGE:
        current = baggage.remove_baggage(key, context=current)
    return context.attach(current)


class _LaunchpadMCPClient(MCPClient):
    """Gateway MCP client whose calls never carry the caller's config-bundle baggage.

    ``start()`` spawns the session thread and every call is handed to it with the
    caller's OTel context, so both run with those baggage keys removed.
    """

    def start(self):
        from opentelemetry import context

        token = _launchpad_attach_without_bundle_baggage()
        try:
            return super().start()
        finally:
            context.detach(token)

    def _invoke_on_background_thread(self, coro):
        from opentelemetry import context

        token = _launchpad_attach_without_bundle_baggage()
        try:
            return super()._invoke_on_background_thread(coro)
        finally:
            context.detach(token)
'''


def _exec_no_bundle_client(client_py: str):
    """The grafted override class, executed over the real installed ``MCPClient``."""
    from strands.tools.mcp.mcp_client import MCPClient

    assert hc._NO_BUNDLE_CLIENT_SOURCE in client_py  # the exact source twins carry
    namespace: dict = {"MCPClient": MCPClient}
    exec(compile(hc._NO_BUNDLE_CLIENT_SOURCE, "client.py", "exec"), namespace)  # noqa: S102
    return namespace[hc.GW_NO_BUNDLE_CLIENT]


def test_twin_gateway_client_signature_tracks_installed_strands():
    """The override is grafted into every twin with a Gateway and wraps a *private*
    Strands method. #408 moved the pin to 1.68, whose call_tool_* pass
    cancel_signal/cancellation_state; the one-argument override turned every Gateway
    tool call into a TypeError while the hand-written fake in the baggage test
    (same old signature) kept CI green. Bind the real parameters here."""
    import inspect

    from strands.tools.mcp.mcp_client import MCPClient

    cls = _exec_no_bundle_client(hc.graft_lazy_gateway_token(MCP_CLIENT_PY))
    for name in ("start", "_invoke_on_background_thread"):
        base = inspect.signature(getattr(MCPClient, name))
        override = inspect.signature(getattr(cls, name))
        # Everything a caller can pass to the base must bind on the override.
        args = [object()] * sum(
            1 for n, p in base.parameters.items()
            if n != "self" and p.default is p.empty and p.kind is p.POSITIONAL_OR_KEYWORD
        )
        kwargs = {
            n: object() for n, p in base.parameters.items()
            if n != "self" and p.default is not p.empty and p.kind is not p.VAR_KEYWORD
        }
        override.bind(object(), *args, **kwargs)


def test_twin_gateway_client_calls_a_real_mcp_tool_through_installed_strands(tmp_path):
    """Contract test against the real installed Strands ``MCPClient``: list the tools of
    a FastMCP stdio server and call one through ``MCPAgentTool.stream`` — the path that
    failed live with ``unexpected keyword argument 'cancel_signal'``."""
    import asyncio
    import sys

    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    server = tmp_path / "server.py"
    server.write_text(
        "from mcp.server.fastmcp import FastMCP\n"
        "m = FastMCP('hr')\n"
        "@m.tool()\n"
        "def get_leave_balance(employee_id: str) -> str:\n"
        "    return f'{employee_id}: 12 days'\n"
        "m.run()\n"
    )
    params = StdioServerParameters(command=sys.executable, args=[str(server)])
    cls = _exec_no_bundle_client(hc.graft_lazy_gateway_token(MCP_CLIENT_PY))
    client = cls(lambda: stdio_client(params))
    client.start()
    try:
        tool = client.list_tools_sync()[0]

        async def call():
            events = []
            async for event in tool.stream(
                {"toolUseId": "t1", "name": tool.tool_name, "input": {"employee_id": "E1"}}, {}
            ):
                events.append(event)
            return events[-1]

        result = asyncio.run(call())
    finally:
        client.stop(None, None, None)
    outcome = result.tool_result  # the final ToolResultEvent
    assert outcome["status"] == "success", outcome
    assert "E1: 12 days" in outcome["content"][0]["text"]


def test_refresh_replaces_a_pre_1_68_override_and_leaves_the_rest_of_the_file():
    """A twin's stored client.py still holds the one-argument override. The package
    stage refreshes it (graft_lazy_gateway_token is a no-op once the class exists)."""
    current = hc.graft_lazy_gateway_token(MCP_CLIENT_PY)
    stale = current.replace(hc._NO_BUNDLE_CLIENT_SOURCE, PRE_1_68_NO_BUNDLE_BLOCK)
    assert stale != current
    assert "def _invoke_on_background_thread(self, coro):" in stale
    assert hc.graft_lazy_gateway_token(stale) == stale  # the graft alone never heals it

    refreshed = hc.refresh_no_bundle_client(stale)
    assert refreshed == current
    compile(refreshed, "client.py", "exec")
    assert hc.refresh_no_bundle_client(refreshed) == refreshed  # idempotent


def test_refresh_ignores_a_client_without_the_override():
    assert hc.refresh_no_bundle_client(MCP_CLIENT_PY) == MCP_CLIENT_PY


def test_package_stage_refreshes_a_stored_twin_client(tmp_path):
    """Every rebuild (redeploy, resumed job, canary mint) writes the bundle through
    write_bundle_files, so a stale twin heals without re-converting."""
    from app.deployer.zip_runtime import write_bundle_files
    from app.schemas.agent import AgentSpec

    current = hc.graft_lazy_gateway_token(MCP_CLIENT_PY)
    stale = current.replace(hc._NO_BUNDLE_CLIENT_SOURCE, PRE_1_68_NO_BUNDLE_BLOCK)
    spec = AgentSpec(
        name="twin-rt", method="zip_runtime", system_prompt="x",
        code_bundle={"main.py": "print(1)\n", "mcp_client/client.py": stale},
    )
    assert write_bundle_files(spec, tmp_path) == 1
    assert (tmp_path / "mcp_client" / "client.py").read_text() == current
    assert spec.code_bundle["mcp_client/client.py"] == stale  # stored spec untouched


# ─── AWS_IAM Gateways (e.g. a Registry-attached remote MCP behind its own Gateway) ─
IAM_GW_ARN = "arn:aws:bedrock-agentcore:us-east-1:1:gateway/web-search-gw-k1l2m3n4o5"


def _iam_gw_tool(name, arn=IAM_GW_ARN):
    return {"type": "agentcore_gateway", "name": name, "config": {"agentCoreGateway": {
        "gatewayArn": arn, "outboundAuth": {"awsIam": {}}}}}


IAM_ALLOWED = ["@web_search/web-search-tool___WebSearch"]


def test_iam_gateway_client_is_rebuilt_with_a_sigv4_transport():
    """Live 2026-09-30: converting a Harness whose only Gateway is AWS_IAM failed with
    'has no OAuth outbound auth'. The rebuilt client signs instead of minting a token."""
    grafted = hc.graft_missing_gateway_clients(
        _narrowed_files(), [_iam_gw_tool("web_search")], IAM_ALLOWED,
    )
    client = grafted["mcp_client/client.py"]
    compile(client, "client.py", "exec")
    assert ("url = 'https://web-search-gw-k1l2m3n4o5.gateway.bedrock-agentcore."
            "us-east-1.amazonaws.com/mcp'") in client
    assert f"{hc.GW_SIGV4_TRANSPORT}(url, 'us-east-1'), prefix='web_search'" in client
    assert "tool_filters={'allowed': ['web-search-tool___WebSearch']}" in client
    assert "requires_access_token" not in client
    assert "GATEWAY_GATEWAY_" not in client  # no env contract for a non-shared Gateway
    assert grafted["main.py"].count("mcp_clients += get_all_gateway_mcp_clients()") == 1

    lazy = hc.graft_lazy_gateway_token(client)
    compile(lazy, "client.py", "exec")
    assert f"return {hc.GW_NO_BUNDLE_CLIENT}(lambda: {hc.GW_SIGV4_TRANSPORT}(" in lazy
    assert f"class {hc.GW_NO_BUNDLE_CLIENT}(MCPClient)" in lazy
    assert hc.graft_lazy_gateway_token(lazy) == lazy  # idempotent


def test_sigv4_transport_signs_each_request_for_the_gateway_region():
    import httpx

    grafted = hc.graft_missing_gateway_clients(
        _narrowed_files(), [_iam_gw_tool("web_search")], IAM_ALLOWED,
    )
    source = hc._SIGV4_TRANSPORT_SOURCE
    assert source in grafted["mcp_client/client.py"]

    class Frozen:
        access_key, secret_key, token = "AKIDEXAMPLE", "secret", "session-token"

    class Session:
        def get_credentials(self):
            return type("C", (), {"get_frozen_credentials": lambda self: Frozen()})()

    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest

    seen = {}
    scope = {"httpx": httpx, "boto3": type("B", (), {"Session": Session}),
             "SigV4Auth": SigV4Auth, "AWSRequest": AWSRequest,
             "streamablehttp_client": lambda url, auth: seen.update(url=url, auth=auth)}
    exec(source, scope)
    scope[hc.GW_SIGV4_TRANSPORT]("https://gw.example/mcp", "us-east-1")
    request = httpx.Request("POST", "https://gw.example/mcp",
                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                            headers={"Connection": "keep-alive"})
    flow = seen["auth"].auth_flow(request)
    signed = next(flow)
    auth = signed.headers["authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/us-east-1/bedrock-agentcore/aws4_request" in auth
    assert "connection" not in auth.split("SignedHeaders=")[1].split(",")[0]
    assert signed.headers["x-amz-security-token"] == "session-token"
    assert "x-amz-date" in signed.headers


def test_mixed_oauth_and_iam_gateways_are_both_rebuilt():
    grafted = hc.graft_missing_gateway_clients(
        _narrowed_files(), [_gw_tool("launchpad_gw", GW_ARN), _iam_gw_tool("web_search")],
        ["@launchpad_gw/anyhr-leave___get_leave_balance", *IAM_ALLOWED],
    )
    client = grafted["mcp_client/client.py"]
    assert "from bedrock_agentcore.identity import requires_access_token" in client
    assert hc.GW_SIGV4_TRANSPORT + "(url, 'us-east-1')" in client
    lazy = hc.graft_lazy_gateway_token(client)
    compile(lazy, "client.py", "exec")
    assert hc.GW_LAZY_TOKEN_MARK in lazy
    assert lazy.count(f"return {hc.GW_NO_BUNDLE_CLIENT}(") == 2


def test_gateway_without_any_outbound_auth_still_fails_the_conversion():
    tool = {"type": "agentcore_gateway", "name": "bare", "config": {"agentCoreGateway": {
        "gatewayArn": IAM_GW_ARN, "outboundAuth": {}}}}
    with pytest.raises(hc.ConversionError, match="neither OAuth nor AWS_IAM"):
        hc.graft_missing_gateway_clients(_narrowed_files(), [tool], None)


def test_conversion_of_a_harness_with_an_iam_gateway_restores_its_tools():
    source = _source_agent()
    source.spec = {**source.spec, "memory": {"short_term": False, "long_term": False},
                   "tools": [{"type": "gateway", "name": "web-search",
                              "config": {"gateway_id": "web-search-gw-k1l2m3n4o5"}}]}
    spec = hc.build_conversion_spec(
        source, _narrowed_files(), ["bedrock-agentcore==1.17.*"], "research-rt", ws_ctx({}),
        harness={"tools": [_iam_gw_tool("web_search")], "allowedTools": IAM_ALLOWED},
    )
    main, client = spec.code_bundle["main.py"], spec.code_bundle["mcp_client/client.py"]
    compile(client, "client.py", "exec")
    assert hc.GW_SOFTFAIL_START in main
    assert f"{hc.GW_NO_BUNDLE_CLIENT}(lambda: {hc.GW_SIGV4_TRANSPORT}(" in client
    assert [t.config["gateway_id"] for t in spec.tools if t.type == "gateway"] == [
        "web-search-gw-k1l2m3n4o5"]


# ─── glob allowlists: the lazy-token anchor must survive nested calls ────────
GLOB_ALLOWED = ["@launchpad_gw/servicenow___*", "@launchpad_kb_gw", "skills"]


from strands.tools.mcp.mcp_client import MCPClient  # noqa: E402


def _gateway_filter_client(client_py: str, monkeypatch, alias_getter: str):
    """Exec the grafted client module and return the MCPClient its getter builds."""
    monkeypatch.setenv("GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL", "https://gw.example/mcp")
    namespace: dict = {"__name__": "client_under_test"}
    exec(compile(client_py, "client.py", "exec"), namespace)  # noqa: S102
    return namespace[alias_getter]()


def _passes(client, tool_name: str) -> bool:
    mcp_tool = type("T", (), {"name": tool_name})()
    return client._should_include_tool_with_filters(
        type("A", (), {"mcp_tool": mcp_tool})(), client._tool_filters,
    )


def test_glob_allowlist_gateway_client_takes_the_lazy_token_graft(monkeypatch):
    """Live 2026-12-20: a Harness whose allowedTools hold a glob could not be converted
    (502 'graft anchor missing'). The rebuilt client carries
    ``tool_filters={'allowed': [re.compile(...)]}`` inside ``MCPClient(...)``, and the
    anchor used to stop at the first ``)`` of ``re.compile(``."""
    rebuilt = hc.graft_missing_gateway_clients(
        _narrowed_files(), [_gw_tool("launchpad_gw", GW_ARN)], GLOB_ALLOWED,
    )["mcp_client/client.py"]
    assert "re.compile(" in rebuilt

    lazy = hc.graft_lazy_gateway_token(rebuilt)
    compile(lazy, "client.py", "exec")
    assert hc.GW_LAZY_TOKEN_MARK in lazy and f"class {hc.GW_NO_BUNDLE_CLIENT}(" in lazy
    assert "lambda: streamablehttp_client(url, headers=headers)" not in lazy
    assert "_token = _get_bearer_token_launchpad_gw()" in lazy
    assert hc.graft_lazy_gateway_token(lazy) == lazy  # idempotent

    client = _gateway_filter_client(lazy, monkeypatch, "get_launchpad_gw_mcp_client")
    assert isinstance(client, MCPClient)
    assert client._prefix == "launchpad_gw"
    # the filter still selects exactly what the allowlist named
    assert _passes(client, "servicenow___get_incident")
    assert _passes(client, "servicenow___create_incident")
    assert not _passes(client, "anyhr-leave___get_leave_balance")
    assert not _passes(client, "xservicenow___get_incident")


def test_mixed_exact_and_glob_allowlist_keeps_both_selectors(monkeypatch):
    allowed = ["@launchpad_gw/servicenow___*", "@launchpad_gw/anyhr-leave___get_leave_balance"]
    lazy = hc.graft_lazy_gateway_token(hc.graft_missing_gateway_clients(
        _narrowed_files(), [_gw_tool("launchpad_gw", GW_ARN)], allowed,
    )["mcp_client/client.py"])
    client = _gateway_filter_client(lazy, monkeypatch, "get_launchpad_gw_mcp_client")
    assert _passes(client, "servicenow___get_incident")
    assert _passes(client, "anyhr-leave___get_leave_balance")
    assert not _passes(client, "anyhr-leave___list_leave_requests")


@pytest.mark.parametrize("tail", [
    ', prefix="gw", tool_filters={"allowed": [re.compile("a(b)c")]}',
    ', prefix="gw", tool_filters={"allowed": [re.compile(r")(")]}',  # parens inside a string
    ', prefix="gw",  # note: ) in a comment\n        tool_filters={"allowed": ["x"]}',
    ', prefix="gw", tool_filters={"allowed": [str(("a", "b")[0])]}',
])
def test_lazy_token_anchor_handles_nested_parentheses(tail):
    """The tail of the exported call may hold any nested call, string or comment."""
    marker = ', prefix="launchpad_gw")'
    assert marker in MCP_CLIENT_PY
    grafted = hc.graft_lazy_gateway_token(MCP_CLIENT_PY.replace(marker, tail + ")"))
    compile(grafted, "client.py", "exec")
    assert hc.GW_LAZY_TOKEN_MARK in grafted
    assert f"{hc.GW_LAZY_TOKEN_MARK}{tail})" in grafted


def test_lazy_token_graft_refuses_a_partial_rewrite():
    """One client rewritten and another left eager must not ship silently: before the
    guard, a recognised client made the whole graft look successful."""
    odd = (
        "def get_odd_mcp_client(url):\n"
        "    token = _get_bearer_token_launchpad_gw()\n"
        '    headers = {"Authorization": f"Bearer {token}"} if token else {}\n'
        "    return MCPClient(lambda: streamablehttp_client(url, headers=headers)) or None\n\n"
    )
    source = MCP_CLIENT_PY.replace("def get_all_gateway_mcp_clients", odd
                                   + "def get_all_gateway_mcp_clients")
    with pytest.raises(hc.ConversionError, match="partial"):
        hc.graft_lazy_gateway_token(source)


def test_lazy_token_anchor_still_fails_on_an_unclosed_call():
    broken = MCP_CLIENT_PY.replace('prefix="launchpad_gw")', 'prefix="launchpad_gw"')
    with pytest.raises(hc.ConversionError, match="graft anchor missing"):
        hc.graft_lazy_gateway_token(broken)


def test_conversion_of_a_glob_allowlist_harness_restores_its_gateway_tools():
    """End to end through build_conversion_spec with the lab's allowlist shape: the
    twin deploys with its Gateway client rebuilt, filtered, and lazily tokened."""
    workspace = ws_ctx({
        "gateway_id": "launchpad-gw-a1b2c3d4e5",
        "gateway_url": "https://launchpad-gw-a1b2c3d4e5.gateway.example/mcp",
        "kb_gateway_arn": KB_GW_ARN,
    })
    source = _source_agent()
    source.spec = {**source.spec, "memory": {"short_term": False, "long_term": False},
                   "tools": [{"type": "gateway", "name": "servicenow",
                              "config": {"gateway_id": "launchpad-gw-a1b2c3d4e5"}}]}
    spec = hc.build_conversion_spec(
        source, _narrowed_files(), ["bedrock-agentcore==1.17.*"], "itdesk-rt", workspace,
        harness={"tools": [_gw_tool("launchpad_gw", GW_ARN),
                           _gw_tool("launchpad_kb_gw", KB_GW_ARN)],
                 "allowedTools": GLOB_ALLOWED},
    )
    main, client = spec.code_bundle["main.py"], spec.code_bundle["mcp_client/client.py"]
    compile(client, "client.py", "exec")
    assert hc.GW_SOFTFAIL_START in main
    assert hc.GW_LAZY_TOKEN_MARK in client
    assert "re.compile(" in client
    # every Gateway client is lazy, including the one carrying the glob filter
    assert "lambda: streamablehttp_client(url, headers=headers)" not in client
    assert client.count(f"return {hc.GW_NO_BUNDLE_CLIENT}({hc.GW_LAZY_TOKEN_MARK}") == 2
    assert spec.env["GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL"].startswith("https://")
