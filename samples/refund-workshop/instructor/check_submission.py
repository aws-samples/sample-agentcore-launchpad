"""Synthetic enrollment check against a fresh private SQLite ledger. No AWS dispatch."""

import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from fastapi.testclient import TestClient
from lab import TOOL, Lab
from serve import configure, seed

ROOT = Path(__file__).resolve().parents[3]
if (ROOT / "config" / "launchpad.yaml").exists() or Path.cwd() != ROOT / "backend":
    raise SystemExit("Use backend in a clean workshop checkout")
if not __debug__:
    raise SystemExit("Run without Python optimization")

os.environ.update(
    {
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    }
)
if "LAUNCHPAD_AUTH_PASSWORD" in os.environ:
    raise SystemExit("Use an isolated test shell without a local password")

suffix = "d"
# The synthetic lab Region. Pass us-east-1 to check that Region; us-west-2 is the default.
region = sys.argv[1] if len(sys.argv) > 1 else "us-west-2"
with TemporaryDirectory() as tmp:
    folder = Path(tmp)
    lab = Lab("4" * 12, region, "shop-d", suffix * 12, folder)
    lab.state = {
        "kb": "D" * 10,
        "connection": "conn-d",
        "gateway": lab.prefix + "-refund-ab123ab123",
        "engine": "engine_d",
    }
    lab.write_bindings()
    config = json.loads((folder / (lab.prefix + ".bindings.json")).read_bytes())
    configure(lab, config, folder / "post.db")
    from app.core.project_scope import project_context
    from app.services import agent_iam, aws_clients, aws_context
    from app.services.agentcore import client

    def offline(*args, **kwargs):
        raise AssertionError("unexpected SDK access")

    aws_clients.client = offline
    aws_clients.get_session = offline
    from app.deployer.environment import runtime_environment
    from app.main import create_app
    from app.routers import agents
    from app.schemas.agent import AgentSpec
    from app.services.refund_workshop import recipe_template
    from app.templates.strands_agent import render_main_py

    app = create_app(resume_jobs=False)
    seed(lab)
    work = []
    agents.start_deploy_async = lambda job_id: work.append(True)
    context = {
        "id": "ac-fresh",
        "name": "New student binding",
        "status": "ACTIVE",
        "connectionMappings": [{"connectionId": "conn-d"}],
    }
    c_client = SimpleNamespace(
        get_agent_context=lambda **kw: context,
        get_connection=lambda **kw: {
            "name": "instructor-source",
            "dataSource": {
                "type": "BEDROCK_KNOWLEDGE_BASE",
                "location": {"arn": lab.bedrock + ":knowledge-base/" + lab.state["kb"]},
            },
        },
    )
    aws_context._client = lambda *args, **kw: c_client
    client.control_client = lambda ws: SimpleNamespace(
        get_gateway=lambda **kw: dict(
            name=lab.prefix + "-refund",
            status="READY",
            authorizerType="AWS_IAM",
            protocolType="MCP",
            gatewayArn=lab.core + ":gateway/" + lab.state["gateway"],
            policyEngineConfiguration={"arn": lab.core + ":policy-engine/" + lab.state["engine"]},
        ),
        list_gateway_targets=lambda **kw: dict(items=[{"targetId": "our-shop"}]),
        get_gateway_target=lambda **kw: dict(
            name="shop",
            status="READY",
            targetConfiguration={
                "mcp": {"lambda": {"lambdaArn": lab.fn, "toolSchema": {"inlinePayload": [TOOL]}}}
            },
        ),
    )
    agent = recipe_template()["runtime"]
    payload = dict(
        method="zip_runtime",
        protocol="http",
        model_source="bedrock",
        model_id=agent["model_id"],
        system_prompt=agent["system_prompt"],
        tools=[],
        refund_workshop=True,
        strands_harness=True,
        agent_context={
            "agent_context_id": "ac-fresh",
            "name": "New student binding",
            "tools": ["AgenticRetrieveStream"],
        },
        name=lab.prefix + "-agent",
        project_id=lab.project,
        memory={"short_term": False, "long_term": False},
        filesystem={"session_storage": None, "efs": [], "s3_files": []},
        inbound_auth={"mode": "iam"},
        runtime_config={"platform_version": "V2", "billing_model": "consumption"},
    )
    with TestClient(app, base_url="http://127.0.0.1:8031", client=("127.0.0.1", 50000)) as portal:
        headers = {"X-Project": lab.project}
        response = portal.post(
            "/api/agents", headers=headers, json=payload | {"env": {"RW_REFUND_GATEWAY": "other"}}
        )
        assert response.status_code == 422 and not work
        print("Untrusted environment rejected (422).")
        response = portal.post("/api/agents", headers=headers, json=payload)
        assert response.status_code == 422 and response.json()["code"] == "agent.workshop_identity"
        assert not work
        payload["agent_context"]["via"] = "direct"
        response = portal.post("/api/agents", headers=headers, json=payload)
        assert response.status_code == 202 and len(work) == 1
        print("Fresh enrollment accepted (202).")
        spec = AgentSpec(**response.json()["agent"]["spec"])
        assert spec.agent_context.sources[0].arn == lab.bedrock + ":knowledge-base/" + "D" * 10
        with project_context(lab.project):
            env = runtime_environment(spec, config["resources"], workspace_id="default")
            assert env["RW_REFUND_GATEWAY"] == lab.state["gateway"]
            ctx = agent_iam.RoleContext(
                account_id=lab.account,
                region=lab.region,
                artifacts_bucket=lab.bucket,
                ecr_repo_arn="",
            )
            grants = agent_iam.policy_document(spec, ctx)["Statement"]
        assert len(grants) == 6
        assert {grant["Sid"] for grant in grants} == {
            "AgentContextKb",
            "AgentContextMcp",
            "AgentContextRead",
            "BedrockModels",
            "Telemetry",
            "WorkshopRefund",
        }
        other = {"us-east-1": "us-west-2", "us-west-2": "us-east-1"}[region]
        assert region in json.dumps(grants) and other not in json.dumps(grants)
        compile(render_main_py(spec), "main.py", "exec")
        print("Rendered Python ZIP entrypoint. Background dispatch replaced with a local recorder.")
