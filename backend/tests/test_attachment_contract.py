"""Deployed capability is bound to package-time evidence across job resumes."""

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer.input_contract import record_input_contract, source_contract, stamp_input_contract
from app.deployer.pipeline import StageContext, create_deployment
from app.models.ledger import Agent, Job
from app.schemas.agent import AgentSpec
from app.templates.claude_sdk_agent import TOOL_CONTRACT, render_main_py, tool_contract
from tests.conftest import ws_ctx


def test_only_top_level_explicit_contract_is_recognized():
    assert source_contract("LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'") == "v1"
    assert source_contract("# LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'") is None
    assert source_contract("def f():\n    LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'") is None
    assert source_contract("LAUNCHPAD_ATTACHMENT_CONTRACT = 'v2'") is None
    assert source_contract("broken (") is None


def test_package_marker_survives_resume_but_does_not_enable_before_deploy():
    with SessionLocal() as db:
        agent = Agent(
            workspace_id=DEFAULT_WORKSPACE_ID, name="contract", method="zip_runtime",
            version="1", status="active", spec={},
        )
        db.add(agent)
        db.commit()
        deployment, job = create_deployment(db, agent)
        ctx = StageContext(
            agent.id, deployment.id, job.id, workspace=ws_ctx(),
        )
        agent_id, job_id = agent.id, job.id
    record_input_contract(ctx, "LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'")
    with SessionLocal() as db:
        assert db.get(Agent, agent_id).attachment_version is None
        assert db.get(Job, job_id).payload["attachment_contract"] == "v1"
    resumed = StageContext(agent_id, deployment.id, job_id, workspace=ws_ctx())
    assert not resumed.scratch
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        agent.version = "2"
        stamp_input_contract(resumed, db, agent)
        db.commit()
        assert agent.attachment_version == "2"
    # A later package with a custom text-only entrypoint revokes native support.
    record_input_contract(ctx, "def invoke(payload): return payload['prompt']")
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        agent.version = "3"
        stamp_input_contract(resumed, db, agent)
        db.commit()
        assert agent.attachment_version is None


# ── the tool contract of a Claude Agent SDK agent ──────────────────────────────


def _container(version: str = "1") -> tuple[StageContext, str]:
    with SessionLocal() as db:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="sdk-contract", method="container",
                      version=version, status="active", spec={})
        db.add(agent)
        db.commit()
        deployment, job = create_deployment(db, agent)
        return (StageContext(agent.id, deployment.id, job.id, workspace=ws_ctx()), agent.id)


def _published(ctx: StageContext, agent_id: str, version: str) -> dict | None:
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        agent.version = version
        stamp_input_contract(ctx, db, agent)
        db.commit()
        return agent.tool_contracts


def test_the_tool_contract_is_read_from_the_packaged_entrypoint_and_kept_per_version():
    source = render_main_py(AgentSpec(name="sdk-contract", method="container", system_prompt="x"))
    assert tool_contract(source) == TOOL_CONTRACT
    ctx, agent_id = _container()
    with SessionLocal() as db:
        assert db.get(Agent, agent_id).tool_contracts is None  # an agent from before it
    record_input_contract(ctx, source)
    assert _published(ctx, agent_id, "2") == {"2": TOOL_CONTRACT}
    # an entrypoint without it says nothing about its tools, and leaves version 2 alone
    record_input_contract(ctx, source.replace("LAUNCHPAD_TOOL_CONTRACT", "OTHER_NAME"))
    assert _published(ctx, agent_id, "3") == {"2": TOOL_CONTRACT}
    record_input_contract(ctx, source)
    assert _published(ctx, agent_id, "3") == {"2": TOOL_CONTRACT, "3": TOOL_CONTRACT}


def test_text_that_only_mentions_the_contract_is_not_the_contract():
    line = f'LAUNCHPAD_TOOL_CONTRACT = "{TOOL_CONTRACT}"'
    for source in ("", f"# {line}", f"SYSTEM_PROMPT = '''{line}'''", line.replace("-v1", "-v2")):
        assert tool_contract(source) is None, source
    # the prompt is rendered as one literal, so it cannot carry the line
    spec = AgentSpec(name="sdk-contract", method="container", system_prompt=f"\n{line}\n")
    assert render_main_py(spec).splitlines().count(line) == 1
