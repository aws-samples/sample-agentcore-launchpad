"""Offline contract checks. The fake services validate every SDK request locally."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore import xform_name
from botocore.exceptions import ClientError
from botocore.session import Session
from botocore.validate import validate_parameters
from cleanup import Cleanup
from course import run
from lab import OBJECTS, TOOL

MODELS = {}
ACCOUNT = "1" * 12
SLOT = "abcdef012345"
# The lab supports exactly these Regions; every test below runs once in each.
REGIONS = ("us-east-1", "us-west-2")
REGION = "us-west-2"
PROJECT = "shop-a"


@pytest.fixture(autouse=True, params=REGIONS)
def region(request, monkeypatch):
    monkeypatch.setitem(globals(), "REGION", request.param)
    return request.param


def make(root: Path):
    return Cleanup(ACCOUNT, REGION, PROJECT, SLOT, root)


def log_arn(kind, name):
    """The ARN forms CloudWatch Logs gives a delivery source, destination and delivery."""
    return f"arn:aws:logs:{REGION}:{ACCOUNT}:{kind}:{name}"


def read_back(config):
    """A data source configuration as GetDataSource returns it on a real account.

    The parameters come back as a JSON string, with settings that were never sent.
    """
    key = "managedKnowledgeBaseConnectorConfiguration"
    params = json.loads(json.dumps(config[key]["connectorParameters"]))
    params["aclEnabled"] = False
    params["filterConfiguration"]["maxFileSizeInMegaBytes"] = "500"
    return {
        "type": config["type"],
        key: {
            "mediaExtractionConfiguration": {
                "imageExtractionConfiguration": {"imageExtractionStatus": "ENABLED"}
            },
            "connectorParameters": json.dumps(params, separators=(",", ":")),
        },
    }


class Services:
    """Declarative resource inventory and narrow behavior for this one fixture."""

    def __init__(self, lab):
        self.lab = lab
        self.writes = []
        self.data = {}
        self.tags = {}
        self.stacks = {}
        self.objects = {}
        self.calls = []
        self.tag_reads = []
        self.denied = set()
        self.extra_target = False
        self.in_use = False
        # The form GetAgentContext reads a mapped connection back in: its full ARN.
        self.mapped = None
        self.shared_engine = False
        self.has_policy = False
        self.foreign_role = False
        self.role_drift = False
        self.shared_lambda = False
        self.extra_delivery = False
        self.models = Session()
        self.gid = lab.prefix + "-refund-abc1234567"
        self.eid = lab.engine_name + "-abcdefghij"
        self.fn = lab.fn
        self.arn = lab.core + ":gateway/" + self.gid
        self.workspace = SimpleNamespace(client=self.client)
        self.connect(lab)

    def connect(self, lab):
        lab.ws = self.workspace
        for name, service in dict(
            cf="cloudformation",
            s3="s3",
            kb="bedrock-agent",
            ct="context",
            ctl="bedrock-agentcore-control",
            logs="logs",
        ).items():
            setattr(lab, name, self.client(service))

    def client(self, name):
        if name not in MODELS:
            model = self.models.get_service_model(name)
            MODELS[name] = {
                xform_name(op): model.operation_model(op) for op in model.operation_names
            }
        return SimpleNamespace(**{method: self.operation(name, method) for method in MODELS[name]})

    def operation(self, name, method):
        def checked(**params):
            op = MODELS[name][method]
            validate_parameters(params, op.input_shape)
            self.calls.append(method)
            if method.startswith(("delete_", "put_", "start_", "create_")):
                self.writes.append(method)
            return self.act(method, params, op.name)

        checked.__name__ = method
        return checked

    def act(self, method, p, op):
        lab = self.lab

        def absent():
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "absent"}}, op
            )

        def one(key):
            if key not in self.data:
                absent()
            return self.data[key]

        if method == "describe_stacks":
            if p["StackName"] not in self.stacks:
                raise ClientError(
                    {"Error": {"Code": "ValidationError", "Message": "Stack does not exist"}}, op
                )
            return {"Stacks": [self.stacks[p["StackName"]]]}
        if method == "create_stack":
            name = p["StackName"]
            arn = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/{name}/abc"
            self.stacks[name] = dict(
                StackId=arn,
                Tags=p["Tags"],
                StackStatus="CREATE_COMPLETE",
                TemplateBody=p["TemplateBody"],
            )
            return self.stacks[name]
        if method == "get_template":
            return next(v for v in self.stacks.values() if v["StackId"] == p["StackName"])
        if method == "delete_stack":
            del self.stacks[p["StackName"].split("/")[1]]
            return {}
        if method == "get_bucket_tagging":
            return {"TagSet": lab.taglist}
        if method == "get_public_access_block":
            return {"PublicAccessBlockConfiguration": {s: True for s in "ABCD"}}
        if method == "head_object":
            if p["Key"] not in self.objects:
                absent()
            return self.objects[p["Key"]]
        if method == "put_object":
            assert p["IfNoneMatch"] == "*" and p["Key"] not in self.objects
            self.objects[p["Key"]] = p
            return {}
        if method == "list_tags_for_resource":
            arn = p["resourceArn"]
            self.tag_reads.append(arn)
            if arn in self.denied:
                raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, op)
            if arn not in self.tags:
                absent()
            # None stands for a response that carries no tags member at all.
            return {} if self.tags[arn] is None else {"tags": dict(self.tags[arn])}
        if method == "create_knowledge_base":
            arn = lab.bedrock + ":knowledge-base/ABC123DEF4"
            self.tags[arn] = p["tags"]
            self.data["knowledge_base"] = dict(
                p, knowledgeBaseArn=arn, knowledgeBaseId="ABC123DEF4", status="ACTIVE"
            )
            return {"knowledgeBase": self.data["knowledge_base"]}
        if method == "create_data_source":
            self.data["data_source"] = dict(
                p,
                dataSourceId="DS12345678",
                status="AVAILABLE",
                dataSourceConfiguration=read_back(p["dataSourceConfiguration"]),
            )
            return {"dataSource": self.data["data_source"]}
        if method == "start_ingestion_job":
            self.data["ingestion_job"] = dict(
                status="COMPLETE",
                ingestionJobId="JOB1234567",
                statistics={"numberOfDocumentsScanned": 2, "numberOfDocumentsFailed": 0},
            )
            return {"ingestionJob": one("ingestion_job")}
        if method == "create_connection":
            arn = f"arn:aws:context:{REGION}:{ACCOUNT}:connection/conn-" + "f" * 32
            self.tags[arn] = p["tags"]
            self.data["connection"] = dict(p, arn=arn, id="conn-" + "f" * 32, status="ACTIVE")
            return one("connection")
        if method == "create_policy_engine":
            arn = lab.core + ":policy-engine/" + self.eid
            self.tags[arn] = p["tags"]
            self.data["policy_engine"] = dict(
                p, policyEngineId=self.eid, policyEngineArn=arn, status="ACTIVE"
            )
            return one("policy_engine")
        if method == "create_gateway":
            self.tags[self.arn] = p["tags"]
            assert p["policyEngineConfiguration"]["mode"] == "LOG_ONLY"
            self.data["gateway"] = dict(p, gatewayId=self.gid, gatewayArn=self.arn, status="READY")
            return one("gateway")
        if method == "create_gateway_target":
            self.data["gateway_target"] = dict(p, targetId="ABC1234567", status="READY")
            return one("gateway_target")
        if method in ("put_delivery_source", "put_delivery_destination", "create_delivery"):
            # CloudWatch Logs returns these resources without their tags, although the
            # API model declares the member. Tags come from list_tags_for_resource only.
            key = method.split("_", 1)[1]
            if key == "delivery_source":
                item = {
                    "name": p["name"],
                    "resourceArns": [p["resourceArn"]],
                    "service": "bedrock-agentcore",
                    "logType": p["logType"],
                }
            elif key == "delivery_destination":
                item = {k: v for k, v in p.items() if k != "tags"}
            else:
                item = {
                    "id": "ABC1234567",
                    "deliverySourceName": p["deliverySourceName"],
                    "deliveryDestinationArn": p["deliveryDestinationArn"],
                    "deliveryDestinationType": "CWL",
                }
            item["arn"] = log_arn(key.replace("_", "-"), item.get("name") or item["id"])
            self.tags[item["arn"]] = p.get("tags", {})
            self.data[key] = item
            return {
                {
                    "delivery_source": "deliverySource",
                    "delivery_destination": "deliveryDestination",
                    "delivery": "delivery",
                }[key]: dict(item)
            }
        if method == "describe_deliveries":
            links = [self.data["delivery"]] if "delivery" in self.data else []
            return {"deliveries": links * 2 if self.extra_delivery else links}
        if method in ("get_role", "get_role_policy"):
            expected = next(
                obj["Properties"]
                for stack in self.stacks.values()
                for obj in json.loads(stack["TemplateBody"])["Resources"].values()
                if obj["Type"] == "AWS::IAM::Role"
                and obj["Properties"]["RoleName"] == p["RoleName"]
            )
            if method == "get_role_policy":
                policy = expected["Policies"][0]["PolicyDocument"]
                return {"PolicyDocument": {} if self.role_drift else policy}
            trust = expected["AssumeRolePolicyDocument"]
            for statement in trust["Statement"]:
                if "Condition" in statement:
                    statement["Condition"]["StringEquals"]["aws:SourceAccount"] = ACCOUNT
            return {
                "Role": {
                    "AssumeRolePolicyDocument": trust,
                    "Tags": ([] if self.foreign_role else lab.taglist),
                    "Arn": f"arn:aws:iam::{ACCOUNT}:role/" + p["RoleName"],
                }
            }
        if method == "list_functions":
            return {"Functions": [{"FunctionArn": lab.fn, "Role": lab.iam + "tool"}]}
        if method == "get_function_configuration":
            return {
                "FunctionArn": lab.fn,
                "Role": lab.iam + "tool",
                "Environment": {"Variables": {"SANDBOX_BUCKET": lab.prefix + "-evidence"}},
            }
        if method == "list_tags":
            return {"Tags": lab.tags}
        if method == "get_policy":
            if self.shared_lambda:
                return {"Policy": "foreign"}
            absent()
        if method == "list_aliases":
            return {"Aliases": []}
        if method == "list_event_source_mappings":
            return {"EventSourceMappings": []}
        if method == "list_role_policies":
            return {"PolicyNames": ["lab-only"], "IsTruncated": False}
        if method == "list_attached_role_policies":
            return {"AttachedPolicies": [], "IsTruncated": False}
        if method == "list_instance_profiles_for_role":
            return {"InstanceProfiles": [], "IsTruncated": False}
        if method == "list_agent_contexts":
            return {"items": [{"id": "ac-" + "c" * 32}] if self.in_use else []}
        if method == "get_agent_context":
            mapped = self.mapped or lab.state["connection"]
            return {"connectionMappings": [{"connectionId": mapped}]}
        if method == "list_agent_runtimes":
            return {"agentRuntimes": []}
        if method == "list_policies":
            return {"policies": [{}] if self.has_policy else []}
        if method == "list_gateway_targets":
            count = 2 if self.extra_target else 1
            return {
                "items": [one("gateway_target")] * count if "gateway_target" in self.data else []
            }
        if method == "list_ingestion_jobs":
            return {"ingestionJobSummaries": [one("ingestion_job")]}
        if method == "list_gateways" and self.shared_engine:
            return {"items": [{"gatewayId": "other-gateway-abc1234567"}]}
        if method.startswith("list_"):
            key, field = {
                "list_connections": ("connection", "items"),
                "list_gateways": ("gateway", "items"),
                "list_policy_engines": ("policy_engine", "policyEngines"),
                "list_knowledge_bases": ("knowledge_base", "knowledgeBaseSummaries"),
                "list_data_sources": ("data_source", "dataSourceSummaries"),
            }[method]
            return {field: [self.data[key]] if key in self.data else []}
        if method.startswith("get_"):
            key = method.removeprefix("get_")
            alias = {
                "knowledge_base": "knowledgeBase",
                "data_source": "dataSource",
                "ingestion_job": "ingestionJob",
                "delivery_source": "deliverySource",
                "delivery_destination": "deliveryDestination",
                "delivery": "delivery",
            }.get(key)
            return {alias: one(key)} if alias else one(key)
        if method.startswith("delete_"):
            gone = self.data.pop(method.removeprefix("delete_"))
            if method.startswith("delete_delivery"):
                del self.tags[gone["arn"]]
            return {}
        raise AssertionError(method)


@pytest.fixture
def prepared(tmp_path):
    lab = make(tmp_path)
    lab.open(create=True)
    services = Services(lab)
    lab.preflight()
    lab.prepare()
    return lab, services


@pytest.mark.parametrize("kind", ["prepare", "cleanup"])
def test_default_is_offline(kind, tmp_path, monkeypatch):
    monkeypatch.setattr(Cleanup, "connect", lambda self: pytest.fail("AWS requested"))
    args = [
        kind,
        "--account",
        ACCOUNT,
        "--region",
        REGION,
        "--project",
        PROJECT,
        "--lab",
        SLOT,
        "--private-dir",
        str(tmp_path),
    ]
    run(args)
    assert not list(tmp_path.iterdir())
    with pytest.raises(ValueError):
        run([*args, "--apply", "--confirm", "unexpected"])


def test_idempotent_and_no_context_or_policy_writes(prepared):
    lab, s = prepared
    first = s.writes[:]
    lab.prepare()
    assert first == s.writes
    assert not (
        {
            "create_agent_context",
            "delete_agent_context",
            "create_policy",
            "update_policy",
            "update_gateway",
            "delete_policy",
            "delete_log_group",
            "delete_object",
            "delete_bucket",
        }
        & set(s.writes)
    )
    assert set(x.split("/")[-1] for x in s.objects) == {*OBJECTS, "marker.txt"}
    assert TOOL["inputSchema"]["properties"]["amount_fen"]["type"] == "integer"
    for stack in s.stacks.values():
        for entry in json.loads(stack["TemplateBody"])["Resources"].values():
            if entry["Type"] in ("AWS::S3::Bucket", "AWS::Logs::LogGroup"):
                assert entry["DeletionPolicy"] == entry["UpdateReplacePolicy"] == "Retain"
    lab.cleanup()
    cleaned = s.writes[:]
    assert not s.stacks and len(s.objects) == 3
    lab.cleanup()
    assert cleaned == s.writes


@pytest.mark.parametrize(
    "mapped",
    [
        "arn:aws:context:{other}:{account}:connection/{id}",
        "arn:aws:context:{region}:" + "2" * 12 + ":connection/{id}",
        "arn:aws:context:{region}:{account}:connection/conn-other",
        "conn-other",
    ],
)
def test_cleanup_ignores_a_student_context_on_another_connection(prepared, mapped):
    lab, s = prepared
    s.in_use = True
    s.mapped = mapped.format(
        other=next(r for r in REGIONS if r != REGION),
        region=REGION,
        account=ACCOUNT,
        id=lab.state["connection"],
    )
    lab.cleanup()
    assert "connection" not in s.data


@pytest.mark.parametrize(
    "hazard",
    [
        "extra_target",
        "shared_engine",
        "in_use",
        "in_use_arn",
        "has_policy",
        "foreign_role",
        "role_drift",
        "shared_lambda",
        "extra_delivery",
        "tags",
        "template",
        "tool",
        "mode",
        "active",
    ],
)
def test_cleanup_refuses_before_deletion(prepared, hazard):
    lab, s = prepared
    count = len(s.writes)
    if hazard == "tags":
        s.tags[s.arn] = {"RefundLab": "other"}
    elif hazard == "template":
        s.stacks[lab.prefix + "-base"]["TemplateBody"] = "{}"
    elif hazard == "tool":
        s.data["gateway_target"]["targetConfiguration"]["mcp"]["lambda"]["lambdaArn"] = "other"
    elif hazard == "mode":
        s.data["gateway"]["policyEngineConfiguration"]["mode"] = "ENFORCE"
    elif hazard == "active":
        s.data["ingestion_job"]["status"] = "IN_PROGRESS"
    elif hazard == "in_use_arn":
        s.in_use = True
        s.mapped = s.data["connection"]["arn"]
    else:
        setattr(s, hazard, True)
    with pytest.raises(ValueError):
        lab.cleanup()
    assert len(s.writes) == count


def test_source_read_back_forms_accepted(prepared):
    lab, s = prepared
    source = s.data["data_source"]
    key = "managedKnowledgeBaseConnectorConfiguration"
    # prepare() already passed on the string form with the unsent settings.
    assert isinstance(source["dataSourceConfiguration"][key]["connectorParameters"], str)
    lab.check_source()
    params = json.loads(source["dataSourceConfiguration"][key]["connectorParameters"])
    params["filterConfiguration"]["maxFileSizeInMegaBytes"] = 500
    source["dataSourceConfiguration"][key]["connectorParameters"] = json.dumps(params)
    lab.check_source()
    source["dataSourceConfiguration"] = lab.source_params()
    lab.check_source()
    writes = s.writes[:]
    lab.prepare()
    assert writes == s.writes


def altered(path, value):
    def change(config):
        key = "managedKnowledgeBaseConnectorConfiguration"
        params = json.loads(config[key]["connectorParameters"])
        node = params
        for name in path[:-1]:
            node = node[name]
        node[path[-1]] = value
        config[key]["connectorParameters"] = json.dumps(params)

    return change


def managed(name, value):
    def change(config):
        config["managedKnowledgeBaseConnectorConfiguration"][name] = value

    return change


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(
            altered(["connectionConfiguration", "bucketOwnerAccountId"], "2" * 12),
            id="wrong-owner",
        ),
        pytest.param(
            altered(["connectionConfiguration", "bucketName"], "another-data"), id="wrong-bucket"
        ),
        pytest.param(
            altered(["filterConfiguration", "inclusionPrefixes"], ["kb/OTHER12345/"]),
            id="wrong-prefix",
        ),
        pytest.param(
            altered(["filterConfiguration", "inclusionPrefixes"], ["kb/"]), id="wider-prefix"
        ),
        pytest.param(
            altered(["filterConfiguration", "inclusionPrefixes"], ["kb/ABC123DEF4/", "control/"]),
            id="extra-prefix",
        ),
        pytest.param(altered(["filterConfiguration", "inclusionPrefixes"], []), id="no-prefix"),
        pytest.param(altered(["connectionConfiguration", "roleArn"], "foreign"), id="extra-field"),
        pytest.param(altered(["type"], "SHAREPOINT"), id="wrong-connector"),
        pytest.param(altered(["aclEnabled"], True), id="acl-enabled"),
        pytest.param(
            altered(["filterConfiguration", "maxFileSizeInMegaBytes"], "50"), id="other-size"
        ),
        pytest.param(altered(["exclusion"], "unknown"), id="unknown-parameter"),
        pytest.param(
            managed(
                "mediaExtractionConfiguration",
                {"imageExtractionConfiguration": {"imageExtractionStatus": "DISABLED"}},
            ),
            id="other-media",
        ),
        pytest.param(managed("unexpected", {}), id="unknown-setting"),
        pytest.param(managed("connectorParameters", "{not json"), id="unreadable"),
        pytest.param(
            managed(
                "connectorParameters",
                '{"type":"S3","type":"S3","version":"1","connectionConfiguration":{}}',
            ),
            id="duplicate-parameter",
        ),
        pytest.param(managed("connectorParameters", "[]"), id="not-an-object"),
    ],
)
def test_source_read_back_rejects_another_scope(prepared, change):
    lab, s = prepared
    change(s.data["data_source"]["dataSourceConfiguration"])
    writes = s.writes[:]
    with pytest.raises(ValueError):
        lab.check_source()
    with pytest.raises(ValueError):
        lab.prepare()
    with pytest.raises(ValueError):
        lab.cleanup()
    assert writes == s.writes


@pytest.mark.parametrize("field", ["name", "dataSourceId", "knowledgeBaseId"])
def test_source_read_back_rejects_another_identity(prepared, field):
    lab, s = prepared
    s.data["data_source"][field] = "OTHER12345"
    with pytest.raises(ValueError, match="identity"):
        lab.check_source()


LOG_KINDS = ("delivery-source", "delivery-destination", "delivery")


def log_arns(lab):
    return {
        "delivery-source": log_arn("delivery-source", lab.prefix + "-source"),
        "delivery-destination": log_arn("delivery-destination", lab.prefix + "-destination"),
        "delivery": log_arn("delivery", "ABC1234567"),
    }


def test_log_delivery_ownership_read_by_arn(prepared):
    lab, s = prepared
    arns = log_arns(lab)
    # As on a real account: no read-back carries tags. They exist per ARN only.
    for key in ("delivery_source", "delivery_destination", "delivery"):
        assert "tags" not in s.data[key]
    assert all(s.tags[arn] == lab.tags for arn in arns.values())
    assert [lab.state[key] for key in ("log_source", "destination", "delivery")] == [
        arns["delivery-source"],
        arns["delivery-destination"],
        "ABC1234567",
    ]
    assert set(arns.values()) <= set(s.tag_reads)
    # Each write is followed by a read of what the service stored.
    for write, read in [
        ("put_delivery_source", "get_delivery_source"),
        ("put_delivery_destination", "get_delivery_destination"),
        ("create_delivery", "get_delivery"),
    ]:
        assert s.calls[s.calls.index(write) + 1] == read
    writes = s.writes[:]
    for step in (lab.prepare, lab.guard):
        s.tag_reads.clear()
        step()
        assert writes == s.writes and set(arns.values()) <= set(s.tag_reads)
    lab.cleanup()
    assert not {"delivery_source", "delivery_destination", "delivery"} & set(s.data)


@pytest.mark.parametrize("kind", LOG_KINDS)
@pytest.mark.parametrize(
    "problem", ["other-lab", "other-key", "untagged", "no-tags-member", "not-found", "denied"]
)
def test_log_delivery_refuses_unproven_ownership(prepared, kind, problem):
    lab, s = prepared
    arn = log_arns(lab)[kind]
    if problem == "other-lab":
        s.tags[arn] = {"RefundLab": "f" * 32}
    elif problem == "other-key":
        s.tags[arn] = {"Owner": lab.owner}
    elif problem == "untagged":
        s.tags[arn] = {}
    elif problem == "no-tags-member":
        s.tags[arn] = None
    elif problem == "not-found":
        del s.tags[arn]
    else:
        s.denied.add(arn)
    error = ClientError if problem in ("not-found", "denied") else ValueError
    writes = s.writes[:]
    for step in (lab.prepare, lab.guard, lab.cleanup):
        s.tag_reads.clear()
        with pytest.raises(error):
            step()
        assert arn in s.tag_reads
    assert writes == s.writes


@pytest.mark.parametrize("kind", LOG_KINDS)
def test_log_delivery_tags_must_belong_to_the_resource_read(prepared, kind):
    lab, s = prepared
    # The owner tag on another ARN says nothing about the resource that was read.
    foreign = log_arn(kind, "another").replace(ACCOUNT, "2" * 12)
    s.data[kind.replace("-", "_")]["arn"] = foreign
    s.tags[foreign] = lab.tags
    writes = s.writes[:]
    for step in (lab.prepare, lab.guard, lab.cleanup):
        with pytest.raises(ValueError):
            step()
    assert foreign not in s.tag_reads and writes == s.writes


def seed_log_route(lab, s, kind, tags):
    """A log route that exists before this lab's first prepare."""
    logs, extra = s.client("logs"), {"tags": tags} if tags else {}
    src, dst = lab.prefix + "-source", lab.prefix + "-destination"
    if kind == "delivery-source":
        logs.put_delivery_source(name=src, logType="APPLICATION_LOGS", resourceArn=s.arn, **extra)
    elif kind == "delivery-destination":
        logs.put_delivery_destination(
            name=dst,
            deliveryDestinationType="CWL",
            deliveryDestinationConfiguration={"destinationResourceArn": lab.destination},
            **extra,
        )
    else:
        logs.create_delivery(
            deliverySourceName=src,
            deliveryDestinationArn=log_arn("delivery-destination", dst),
            **extra,
        )
    s.writes.clear()


@pytest.mark.parametrize("kind", LOG_KINDS)
@pytest.mark.parametrize("tags", [{"RefundLab": "f" * 32}, {}], ids=["other-lab", "untagged"])
def test_first_prepare_refuses_existing_foreign_log_route(tmp_path, kind, tags):
    lab = make(tmp_path)
    lab.open(create=True)
    s = Services(lab)
    seed_log_route(lab, s, kind, tags)
    with pytest.raises(ValueError):
        lab.prepare()
    write = {
        "delivery-source": "put_delivery_source",
        "delivery-destination": "put_delivery_destination",
        "delivery": "create_delivery",
    }[kind]
    assert write not in s.writes and "create_delivery" not in s.writes
    assert {"delivery-source": "log_source", "delivery-destination": "destination"}.get(
        kind, "delivery"
    ) not in lab.state


@pytest.mark.parametrize("kind", LOG_KINDS)
def test_first_prepare_refuses_log_route_under_another_arn(tmp_path, kind):
    lab = make(tmp_path)
    lab.open(create=True)
    s = Services(lab)
    seed_log_route(lab, s, kind, {})
    foreign = log_arn(kind, "another").replace(ACCOUNT, "2" * 12)
    s.data[kind.replace("-", "_")]["arn"] = foreign
    s.tags[foreign] = lab.tags
    with pytest.raises(ValueError):
        lab.prepare()
    assert foreign not in s.tag_reads and "create_delivery" not in s.writes


def test_manifest_and_scope_guard(prepared):
    lab, s = prepared
    for account, region, project in [
        ("2" * 12, REGION, PROJECT),
        (ACCOUNT, "invalid", PROJECT),
        (ACCOUNT, REGION, "other"),
    ]:
        with pytest.raises(ValueError):
            Cleanup(account, region, project, SLOT, lab.directory).open()
    original = lab.path.read_bytes()
    lab.path.write_bytes(original.replace(b"shop-a", b"shop-b"))
    with pytest.raises(ValueError):
        make(lab.directory).open()
    lab.path.unlink()
    lab.path.symlink_to(lab.directory / "absent")
    with pytest.raises(ValueError):
        make(lab.directory).open(create=True)


def test_resume_after_response_lost(prepared):
    lab, services = prepared
    lab.cleaning = True
    lab.pending = "delivery"
    lab.save()
    services.data.pop("delivery")
    resumed = make(lab.directory)
    resumed.open()
    services.connect(resumed)
    original = resumed.path.read_bytes()
    resumed.guard()
    assert resumed.path.read_bytes() == original and resumed.pending == "delivery"
    resumed.cleanup()
    assert "delete_delivery" not in services.writes
    assert resumed.retired == set(resumed.state)
    with pytest.raises(ValueError):
        make(lab.directory).open(create=True)


@pytest.mark.parametrize(
    "case",
    [
        "mode",
        "iam",
        "implicit",
        "tool_error",
        "duplicate",
        "ledger",
        "foreign",
        "version",
        "late",
        "ref",
        "session",
        "no_session",
        "float",
    ],
)
def test_evidence_rejects_false_positives(case):
    from check_evidence import verify

    doc = json.loads(Path(__file__).with_name("expected-evidence.json").read_bytes())
    verify(doc)
    a, b, c = doc["attempts"]
    if case == "mode":
        doc["mode"] = "LOG_ONLY"
    if case == "iam":
        c["outcome"] = "403"
    if case == "implicit":
        c["rule"] = "default"
    if case == "tool_error":
        a["tool_result"] = "error"
    if case == "duplicate":
        b["new_entries"] = 1
    if case == "ledger":
        doc["ledger"].append({"order_id": "QJ-82B4"})
    if case == "foreign":
        c["calls"].append("f" * 16)
    if case == "version":
        c["version"] = 2
    if case == "late":
        doc["log_window_closed"] = False
    if case == "session":
        b["session_ref"] = a["session_ref"]
    if case == "no_session":
        c.pop("session_ref")
    if case == "ref":
        c["trace_ref"] = a["trace_ref"]
    if case == "float":
        a["amount_fen"] = 50000.0
    with pytest.raises(ValueError):
        verify(doc)


@pytest.mark.parametrize("when", ["resumed", "concurrent"])
@pytest.mark.parametrize(
    "hazard",
    [
        "role",
        "function",
        "alias",
        "unknown",
        "incomplete",
        "tool_role",
        "ingest_role",
        "interceptor",
        "unreadable",
        "bad_page",
        "other_role",
    ],
)
def test_dependencies_rescanned_after_engine_removal(prepared, when, hazard, monkeypatch):
    lab, services = prepared
    original = services.act

    def inventory(method, p, op):
        if "policy_engine" not in services.data:
            if method == "list_gateways":
                if hazard == "unreadable":
                    raise ValueError("Inventory unavailable")
                if hazard == "bad_page":
                    return {"items": [], "nextToken": "more"}
                if not p.get("nextToken"):
                    return {"items": [], "nextToken": "more"}
                return {"items": [{"gatewayId": "other-abc1234567"}]}
            if method == "get_gateway":
                if hazard == "unknown":
                    return {}
                gateway = {"roleArn": lab.iam + "gateway" if hazard == "role" else "other"}
                if hazard == "other_role":
                    gateway["roleArn"] = lab.iam + "ingest"
                if hazard == "interceptor":
                    gateway["interceptorConfigurations"] = [
                        {"interceptor": {"lambda": {"arn": lab.fn}}}
                    ]
                return gateway
            if method == "list_gateway_targets":
                if not p.get("nextToken"):
                    return {"items": [], "nextToken": "targets"}
                return {"items": [{"targetId": "ABC1234567"}]}
            if method == "get_gateway_target":
                fn = {"function": lab.fn, "alias": lab.fn + ":blue"}.get(hazard, "other")
                config = {} if hazard == "incomplete" else {"mcp": {"lambda": {"lambdaArn": fn}}}
                return {"targetConfiguration": config}
            if method == "list_functions" and hazard == "tool_role":
                return {"Functions": [{"FunctionArn": "other", "Role": lab.iam + "tool"}]}
            if method == "list_connections" and hazard == "ingest_role":
                return {"items": [{"id": "conn-" + "a" * 32}]}
            if (
                method == "get_connection"
                and hazard == "ingest_role"
                and (p["connectionId"] != lab.state["connection"])
            ):
                return {"ingestionConfig": {"roleArn": lab.iam + "ingest"}}
        return original(method, p, op)

    if when == "resumed":

        def interrupt(**kw):
            raise TimeoutError

        monkeypatch.setattr(lab.ct, "delete_connection", interrupt)
        with pytest.raises(TimeoutError):
            lab.cleanup()
        assert "engine" in lab.retired and "deps" not in lab.retired
        lab = make(lab.directory)
        lab.open()
        services.connect(lab)
    monkeypatch.setattr(services, "act", inventory)
    if when == "resumed":
        before = services.writes[:]
        with pytest.raises(ValueError):
            lab.guard()
        assert services.writes == before
    with pytest.raises(ValueError):
        lab.cleanup()
    assert "delete_stack" not in services.writes
    monkeypatch.setattr(services, "act", original)
    lab.cleanup()
    lab.cleanup()
    assert services.writes.count("delete_stack") == 2


@pytest.mark.parametrize(
    "other", ["us-east-2", "us-west-1", "eu-west-1", "US-WEST-2", "us-east-1 ", "", None]
)
def test_lab_refuses_unsupported_regions(tmp_path, other):
    with pytest.raises(ValueError, match="us-east-1 or us-west-2"):
        Cleanup(ACCOUNT, other, PROJECT, SLOT, tmp_path)


REGION_NAMES = r"\b(?:us|eu|ap|ca|sa|me|af|il|mx)-[a-z]+-[0-9]\b"


def test_prepared_lab_names_only_its_region(prepared, region):
    import re

    lab, s = prepared
    other = next(r for r in REGIONS if r != region)
    assert lab.core == f"arn:aws:bedrock-agentcore:{region}:{ACCOUNT}"
    assert lab.bedrock == f"arn:aws:bedrock:{region}:{ACCOUNT}"
    assert lab.fn == f"arn:aws:lambda:{region}:{ACCOUNT}:function:{lab.prefix}-tool"
    bindings = json.loads((lab.directory / (lab.prefix + ".bindings.json")).read_bytes())
    assert bindings["region"] == bindings["refund_workshop"]["region"] == region
    templates = [stack["TemplateBody"] for stack in s.stacks.values()]
    written = "\n".join([*templates, json.dumps(bindings), lab.path.read_text()])
    assert set(re.findall(REGION_NAMES, written)) == {region}
    assert other not in written
    # Service principals carry no Region, so the same stacks work in both.
    principals = {
        p
        for body in templates
        for obj in json.loads(body)["Resources"].values()
        if obj["Type"] == "AWS::IAM::Role"
        for st in obj["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        for p in [st["Principal"]["Service"]]
    }
    assert principals == {
        "bedrock.amazonaws.com",
        "lambda.amazonaws.com",
        "bedrock-agentcore.amazonaws.com",
    }
    gateway = s.data["gateway"]
    assert gateway["policyEngineConfiguration"]["arn"].startswith(lab.core + ":policy-engine/")
    assert s.data["gateway_target"]["targetConfiguration"]["mcp"]["lambda"]["lambdaArn"] == lab.fn
    location = s.data["connection"]["dataSource"]["location"]["arn"]
    assert location == lab.bedrock + ":knowledge-base/" + lab.state["kb"]
    assert s.data["delivery_source"]["resourceArns"] == [s.arn]


@pytest.mark.parametrize("resource", ["kb", "connection", "gateway", "target", "engine"])
def test_read_back_from_the_other_region_is_refused(prepared, region, resource):
    lab, s = prepared
    other = next(r for r in REGIONS if r != region)

    def move(item, key):
        item[key] = item[key].replace(f":{region}:", f":{other}:")

    if resource == "kb":
        move(s.data["knowledge_base"], "knowledgeBaseArn")
        check = lab.check_kb
    elif resource == "connection":
        move(s.data["connection"]["dataSource"]["location"], "arn")
        check = lab.check_connection
    elif resource == "gateway":
        move(s.data["gateway"], "gatewayArn")
        check = lab.check_gateway
    elif resource == "target":
        move(s.data["gateway_target"]["targetConfiguration"]["mcp"]["lambda"], "lambdaArn")
        check = lab.check_target
    else:
        move(s.data["gateway"]["policyEngineConfiguration"], "arn")
        check = lab.check_gateway
    writes = s.writes[:]
    with pytest.raises(ValueError):
        check()
    with pytest.raises(ValueError):
        lab.prepare()
    assert writes == s.writes
