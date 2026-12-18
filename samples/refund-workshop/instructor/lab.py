"""Private instructor resources. Local planning never constructs a client."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

from botocore.exceptions import ClientError
from stacks import ROOT, base, dependencies

# The supported lab Regions. The instructor names one with --region; there is no default.
REGIONS = ("us-east-1", "us-west-2")
IDS = {
    "base",
    "deps",
    "kb",
    "source",
    "job",
    "connection",
    "engine",
    "gateway",
    "target",
    "delivery",
    "destination",
    "log_source",
}
OBJECTS = ("policy.md", "orders.md")
# Settings GetDataSource reports for a managed S3 source although none was sent.
SOURCE_MEDIA = {"imageExtractionConfiguration": {"imageExtractionStatus": "ENABLED"}}
SOURCE_MAX_MB = 500
TOOL = {
    "name": "refund",
    "description": "Simulate one store refund, in integer fen. No payment service.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "order_id": {"type": "string", "description": "Synthetic order identifier"},
            "amount_fen": {"type": "integer", "description": "Whole fen, 100 per yuan"},
        },
        "required": ["order_id", "amount_fen"],
    },
}


def need(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def unique(pairs):
    need(len(pairs) == len(dict(pairs)), "Duplicate source parameter")
    return dict(pairs)


def source_scope(config):
    """Reduce a data source configuration to the form this lab submits.

    GetDataSource returns ``connectorParameters`` as a JSON string and adds
    settings that were never sent. Only those settings, at the service's default
    values, are dropped. The connector type, bucket, bucket owner account and
    prefixes are kept as read, for an exact comparison with the request.
    """
    key = "managedKnowledgeBaseConnectorConfiguration"
    need(isinstance(config, dict) and set(config) == {"type", key}, "Unexpected source shape")
    managed = config[key]
    need(
        isinstance(managed, dict)
        and "connectorParameters" in managed
        and set(managed) <= {"connectorParameters", "mediaExtractionConfiguration"}
        and managed.get("mediaExtractionConfiguration", SOURCE_MEDIA) == SOURCE_MEDIA,
        "Unexpected source settings",
    )
    params = managed["connectorParameters"]
    if isinstance(params, str):
        try:
            params = json.loads(params, object_pairs_hook=unique)
        except ValueError:
            raise ValueError("Unreadable source parameters") from None
    need(isinstance(params, dict), "Unreadable source parameters")
    params = dict(params)
    need(params.pop("aclEnabled", False) is False, "Unexpected source access setting")
    filters = params.get("filterConfiguration")
    if isinstance(filters, dict):
        filters = dict(filters)
        size = filters.pop("maxFileSizeInMegaBytes", SOURCE_MAX_MB)
        need(
            type(size) in (int, str) and str(size) == str(SOURCE_MAX_MB),
            "Unexpected source size limit",
        )
        params["filterConfiguration"] = filters
    return {"type": config["type"], key: {"connectorParameters": params}}


def pages(fn, key, **params):
    tokens = set()
    while True:
        result = fn(**params)
        need(isinstance(result.get(key), list), "Incomplete inventory")
        yield from result[key]
        token = result.get("nextToken")
        if not token:
            break
        need(token not in tokens, "Repeated continuation token")
        tokens.add(token)
        params["nextToken"] = token


def missing(fn, **params):
    try:
        return fn(**params)
    except ClientError as exc:
        error = exc.response["Error"]
        if error["Code"] in ("ResourceNotFoundException", "NoSuchKey", "NotFound", "404"):
            return None
        if (
            error["Code"] == "ValidationError"
            and exc.operation_name == "DescribeStacks"
            and "does not exist" in error.get("Message", "")
        ):
            return None
        raise


def until(get, ready, timeout=900):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = get()
        if status in ready:
            return
        need(
            status and "FAIL" not in status and "ROLLBACK" not in status,
            "Resource failed or rolled back. Review it privately, then resume.",
        )
        time.sleep(8)
    raise TimeoutError("Timed out. Re-run the same command to reconcile.")


class Lab:
    def __init__(self, account, region, project, slot, directory: Path):
        need(re.fullmatch(r"[0-9]{12}", account), "Missing expected 12-digit account")
        need(region in REGIONS, "Use a supported lab region: us-east-1 or us-west-2")
        need(
            re.fullmatch(r"[a-z][a-z0-9-]{1,31}", project) and project != "default",
            "Use a dedicated business project",
        )
        need(re.fullmatch(r"[a-f0-9]{12}", slot), "Use 12 lowercase hex characters")
        self.account, self.region, self.project = account, region, project
        self.prefix = "rw90-" + slot
        self.directory = directory
        self.path = directory / (self.prefix + ".json")
        self.scope = {"account": account, "region": region, "project": project, "lab": slot}
        self.core = f"arn:aws:bedrock-agentcore:{region}:{account}"
        self.bedrock = f"arn:aws:bedrock:{region}:{account}"
        self.iam = f"arn:aws:iam::{account}:role/{self.prefix}-"
        self.log_group = "/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/" + self.prefix
        self.state = {}
        self.owner = ""
        self.retired = set()
        self.cleaning = False
        self.pending = ""
        self.bucket = self.prefix + "-data"
        self.engine_name = self.prefix.replace("-", "_") + "_engine"
        self.destination = f"arn:aws:logs:{region}:{account}:log-group:{self.log_group}:*"
        self.fn = f"arn:aws:lambda:{region}:{account}:function:{self.prefix}-tool"

    @property
    def tags(self):
        return {"RefundLab": self.owner}

    @property
    def taglist(self):
        return [{"Key": "RefundLab", "Value": self.owner}]

    def token(self, step):
        return sha(encode([self.owner, self.scope, step]))

    def open(self, create=False):
        need(
            self.directory.is_absolute()
            and not self.directory.is_symlink()
            and self.directory.resolve() == self.directory.absolute(),
            "Use an absolute local directory without links or parent traversal",
        )
        need(not self.path.is_symlink(), "Refusing a linked manifest")
        if create:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        need(
            self.directory.is_dir()
            and not self.directory.stat().st_mode & 0o077
            and self.directory.stat().st_uid == os.getuid(),
            "Use a private directory (0700)",
        )
        if not self.path.exists():
            need(create, "A verified existing manifest is required")
            self.owner = secrets.token_hex(16)
            self.save()
            return
        need(
            self.path.is_file()
            and not self.path.stat().st_mode & 0o077
            and self.path.stat().st_uid == os.getuid()
            and self.path.stat().st_nlink == 1,
            "Use a private regular manifest",
        )
        data = json.loads(self.path.read_bytes())
        digest = data.pop("sha256")
        need(sha(encode(data)) == digest and data["scope"] == self.scope, "Manifest mismatch")
        need(
            set(data) == {"scope", "owner", "ids", "retired", "cleaning", "pending"}
            and re.fullmatch("[a-f0-9]{32}", data["owner"]),
            "Invalid manifest",
        )
        self.owner = data["owner"]
        self.state = data["ids"]
        self.retired = set(data["retired"])
        self.cleaning = data["cleaning"]
        self.pending = data["pending"]
        need(
            set(self.state) <= IDS
            and type(self.cleaning) is bool
            and (self.cleaning or not self.retired)
            and (not self.pending or (self.cleaning and self.pending in self.state))
            and self.retired <= set(self.state)
            and all(
                isinstance(v, str) and re.fullmatch("[a-zA-Z0-9_:/.-]{1,300}", v)
                for v in self.state.values()
            ),
            "Unexpected resource reference",
        )
        need(not create or not self.cleaning, "Cleanup started. Do not recreate this lab.")

    def save(self, key=None, value=None):
        if key:
            need(key in IDS and value and self.state.get(key, value) == value, "Resource changed")
            self.state[key] = value
        data = {
            "scope": self.scope,
            "owner": self.owner,
            "ids": self.state,
            "retired": sorted(self.retired),
            "cleaning": self.cleaning,
            "pending": self.pending,
        }
        data["sha256"] = sha(encode(data))
        self.private_write(self.path, encode(data))
        if key:
            print(key, "verified")

    @staticmethod
    def private_write(path, payload):
        tmp = path.with_name(path.name + "." + secrets.token_hex(6))
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)

    def connect(self):
        from app.services import aws_context
        from app.services.agentcore.client import agent_client, control_client
        from app.services.workspace import WorkspaceContext

        need(os.environ.get("AWS_PROFILE"), "Choose an authorized non-instance profile")
        need(
            not any(key.startswith("AWS_ENDPOINT_URL") for key in os.environ),
            "Remove AWS endpoint overrides",
        )
        os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
        os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
        self.ws = WorkspaceContext(account_id=self.account, region=self.region)
        identity = self.ws.client("sts").get_caller_identity()
        need(
            identity["Account"] == self.account
            and not re.search(r"/i-[0-9a-f]+$", identity["Arn"]),
            "Use the assigned non-instance lab identity",
        )
        self.cf = self.ws.client("cloudformation")
        self.s3 = self.ws.client("s3")
        self.kb = agent_client(self.ws)
        self.ct = self.ws.client(aws_context.SERVICE)
        self.ctl = control_client(self.ws)
        self.logs = self.ws.client("logs")

    def preflight(self):
        for fn, key in [
            (self.kb.list_knowledge_bases, "knowledgeBaseSummaries"),
            (self.ct.list_connections, "items"),
            (self.ct.list_agent_contexts, "items"),
            (self.ctl.list_policy_engines, "policyEngines"),
            (self.ctl.list_gateways, "items"),
        ]:
            print(fn.__name__, "regional count", sum(1 for _ in pages(fn, key)))
        for name in ("base", "deps"):
            stack = self.stack(name)
            if stack:
                need(self.owner, "Existing stack without a local manifest")
                self.check_stack(name, stack)
        print("Read access and account verified. Review quotas and write permissions separately.")

    def stack(self, name):
        out = missing(self.cf.describe_stacks, StackName=self.prefix + "-" + name)
        return out["Stacks"][0] if out else None

    def check_stack(self, name, stack):
        arn = stack["StackId"]
        need(
            arn.startswith(
                f"arn:aws:cloudformation:{self.region}:{self.account}:stack/"
                + self.prefix
                + "-"
                + name
                + "/"
            )
            and self.state.get(name, arn) == arn
            and self.taglist[0] in stack["Tags"],
            "Stack identity or ownership mismatch",
        )
        expected = base(self) if name == "base" else dependencies(self)
        actual = self.cf.get_template(StackName=arn, TemplateStage="Original")["TemplateBody"]
        if isinstance(actual, str):
            actual = json.loads(actual)
        need(actual == expected, "Stack template drift. Retain and inspect the stack.")

    def stack_ready(self, name):
        stack = self.stack(name)
        if not stack:
            need(name not in self.state, "Missing previously recorded stack")
            body = base(self) if name == "base" else dependencies(self)
            result = self.cf.create_stack(
                StackName=self.prefix + "-" + name,
                TemplateBody=encode(body).decode(),
                Capabilities=["CAPABILITY_NAMED_IAM"],
                Tags=self.taglist,
                ClientRequestToken=self.token(name),
            )
            self.save(name, result["StackId"])
        else:
            self.check_stack(name, stack)
            self.save(name, stack["StackId"])
        until(lambda: self.stack(name)["StackStatus"], {"CREATE_COMPLETE"})
        self.check_stack(name, self.stack(name))

    def tracked(self, key, fn, field, **kwargs):
        if key not in self.state:
            obj = fn(clientToken=self.token(key), **kwargs)
            for part in field.split("."):
                obj = obj[part]
            self.save(key, obj)
        return self.state[key]

    def tagged(self, client, arn, message="Resource ownership mismatch"):
        tags = client.list_tags_for_resource(resourceArn=arn).get("tags")
        need(isinstance(tags, dict) and tags.get("RefundLab") == self.owner, message)

    def log_owned(self, kind, name, item, message):
        """Check who owns a delivery source, delivery destination or delivery.

        CloudWatch Logs returns these resources without their tags, so the tags are
        read by ARN. The ARN read back must first be the one this account, region
        and name imply, so the tags describe the resource that was read.
        """
        arn = f"arn:aws:logs:{self.region}:{self.account}:{kind}:{name}"
        need(item.get("arn") == arn, message)
        self.tagged(self.logs, arn, message)

    def own_bucket(self):
        checked = self.s3.get_bucket_tagging(Bucket=self.bucket, ExpectedBucketOwner=self.account)
        need(self.taglist[0] in checked["TagSet"], "Storage ownership mismatch")
        block = self.s3.get_public_access_block(
            Bucket=self.bucket, ExpectedBucketOwner=self.account
        )
        need(
            sum(bool(v) for v in block["PublicAccessBlockConfiguration"].values()) == 4,
            "Public access block is incomplete",
        )

    def put(self, key, body):
        args = {"Bucket": self.bucket, "Key": key, "ExpectedBucketOwner": self.account}
        old = missing(self.s3.head_object, **args)
        if old:
            need(
                old["Metadata"].get("refundlab") == self.owner
                and old["Metadata"].get("digest") == sha(body),
                "Unexpected existing object",
            )
            return
        self.s3.put_object(
            **args,
            Body=body,
            IfNoneMatch="*",
            Metadata={"refundlab": self.owner, "digest": sha(body)},
        )

    def source_params(self):
        from app.services.knowledge import _data_source_configuration

        return _data_source_configuration(self.bucket, "kb/" + self.state["kb"] + "/", self.account)

    def prepare(self):
        self.stack_ready("base")
        self.own_bucket()
        self.put("control/marker.txt", b"SYNTHETIC ONLY")
        k = self.tracked(
            "kb",
            self.kb.create_knowledge_base,
            "knowledgeBase.knowledgeBaseId",
            name=self.prefix + "-source",
            roleArn=self.iam + "reader",
            knowledgeBaseConfiguration={
                "type": "MANAGED",
                "managedKnowledgeBaseConfiguration": {"embeddingModelType": "MANAGED"},
            },
            tags=self.tags,
        )
        until(
            lambda: self.kb.get_knowledge_base(knowledgeBaseId=k)["knowledgeBase"]["status"],
            {"ACTIVE"},
        )
        self.check_kb()
        for name in OBJECTS:
            body = (ROOT / "data" / "initial" / name).read_bytes()
            self.put(f"kb/{k}/{name}", body)
        ds = self.tracked(
            "source",
            self.kb.create_data_source,
            "dataSource.dataSourceId",
            name=self.prefix + "-docs",
            knowledgeBaseId=k,
            dataSourceConfiguration=self.source_params(),
            vectorIngestionConfiguration={
                "parsingConfiguration": {"parsingStrategy": "SMART_PARSING"}
            },
        )
        args = {"knowledgeBaseId": k, "dataSourceId": ds}
        until(lambda: self.kb.get_data_source(**args)["dataSource"]["status"], {"AVAILABLE"})
        self.check_source()
        job = self.tracked(
            "job", self.kb.start_ingestion_job, "ingestionJob.ingestionJobId", **args
        )

        def sync():
            return self.kb.get_ingestion_job(**args, ingestionJobId=job)["ingestionJob"]

        until(lambda: sync()["status"], {"COMPLETE"})
        stats = sync()["statistics"]
        need(
            stats.get("numberOfDocumentsFailed") == 0
            and stats.get("numberOfDocumentsScanned") == 2,
            "Check initial document indexing",
        )

        engine = self.tracked(
            "engine",
            self.ctl.create_policy_engine,
            "policyEngineId",
            name=self.engine_name,
            tags=self.tags,
        )
        until(lambda: self.ctl.get_policy_engine(policyEngineId=engine)["status"], {"ACTIVE"})
        self.check_engine()
        self.stack_ready("deps")
        cid = self.tracked(
            "connection",
            self.ct.create_connection,
            "id",
            name=self.prefix + "-documents",
            tags=self.tags,
            dataSource={
                "type": "BEDROCK_KNOWLEDGE_BASE",
                "location": {"arn": self.bedrock + ":knowledge-base/" + k},
            },
            ingestionConfig={"roleArn": self.iam + "ingest"},
        )
        until(lambda: self.ct.get_connection(connectionId=cid)["status"], {"ACTIVE"})
        self.check_connection()
        self.prepare_gateway()
        self.write_bindings()

    def check_kb(self):
        k = self.state["kb"]
        result = self.kb.get_knowledge_base(knowledgeBaseId=k)["knowledgeBase"]
        arn = self.bedrock + ":knowledge-base/" + k
        need(
            result["knowledgeBaseArn"] == arn
            and result["name"] == self.prefix + "-source"
            and result["roleArn"] == self.iam + "reader",
            "KB identity mismatch",
        )
        self.tagged(self.kb, arn)

    def check_source(self):
        args = {"knowledgeBaseId": self.state["kb"], "dataSourceId": self.state["source"]}
        ds = self.kb.get_data_source(**args)["dataSource"]
        need(
            ds["name"] == self.prefix + "-docs" and all(ds.get(k) == v for k, v in args.items()),
            "Unexpected source identity",
        )
        need(
            source_scope(ds["dataSourceConfiguration"]) == self.source_params(),
            "Unexpected source location",
        )

    def check_connection(self):
        cn = self.ct.get_connection(connectionId=self.state["connection"])
        need(
            cn["name"] == self.prefix + "-documents"
            and cn["dataSource"]["location"]["arn"]
            == self.bedrock + ":knowledge-base/" + self.state["kb"]
            and cn["ingestionConfig"]["roleArn"] == self.iam + "ingest"
            and not cn.get("accessConfig"),
            "Unexpected connection",
        )
        self.tagged(self.ct, cn["arn"])

    def check_engine(self):
        item = self.ctl.get_policy_engine(policyEngineId=self.state["engine"])
        need(
            item["name"] == self.engine_name
            and item["policyEngineArn"] == self.core + ":policy-engine/" + self.state["engine"],
            "Engine mismatch",
        )
        self.tagged(self.ctl, item["policyEngineArn"])

    def check_gateway(self):
        gid = self.state["gateway"]
        gw = self.ctl.get_gateway(gatewayIdentifier=gid)
        need(
            gw["name"] == self.prefix + "-refund"
            and gw["gatewayArn"] == self.core + ":gateway/" + gid
            and gw["roleArn"] == self.iam + "gateway"
            and gw["authorizerType"] == "AWS_IAM"
            and gw["protocolType"] == "MCP"
            and gw["policyEngineConfiguration"]["arn"]
            == self.core + ":policy-engine/" + self.state["engine"],
            "Gateway drift",
        )
        self.tagged(self.ctl, gw["gatewayArn"])
        return gw

    def check_target(self):
        gid = self.state["gateway"]
        t = self.ctl.get_gateway_target(gatewayIdentifier=gid, targetId=self.state["target"])
        fn = t["targetConfiguration"]["mcp"]["lambda"]
        need(
            t["name"] == "shop"
            and fn["lambdaArn"] == self.fn
            and fn["toolSchema"]["inlinePayload"] == [TOOL],
            "Unexpected tool target",
        )

    def prepare_gateway(self):
        gid = self.tracked(
            "gateway",
            self.ctl.create_gateway,
            "gatewayId",
            name=self.prefix + "-refund",
            roleArn=self.iam + "gateway",
            protocolType="MCP",
            authorizerType="AWS_IAM",
            tags=self.tags,
            policyEngineConfiguration={
                "arn": self.core + ":policy-engine/" + self.state["engine"],
                "mode": "LOG_ONLY",
            },
        )
        until(lambda: self.ctl.get_gateway(gatewayIdentifier=gid)["status"], {"READY"})
        gw = self.check_gateway()
        need(
            gw["policyEngineConfiguration"]["mode"] == "LOG_ONLY",
            "Stop after approval. Preserve the current engine mode.",
        )
        target = self.tracked(
            "target",
            self.ctl.create_gateway_target,
            "targetId",
            gatewayIdentifier=gid,
            name="shop",
            targetConfiguration={
                "mcp": {
                    "lambda": {
                        "lambdaArn": self.fn,
                        "toolSchema": {"inlinePayload": [TOOL]},
                    }
                }
            },
            credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
        )
        until(
            lambda: self.ctl.get_gateway_target(gatewayIdentifier=gid, targetId=target)["status"],
            {"READY"},
        )
        self.check_target()
        self.prepare_delivery(gw)

    def prepare_delivery(self, gw):
        src, dst = self.prefix + "-source", self.prefix + "-destination"
        for key, kind, get, put, name, fields in (
            (
                "log_source",
                "delivery-source",
                self.logs.get_delivery_source,
                self.logs.put_delivery_source,
                src,
                {"logType": "APPLICATION_LOGS", "resourceArn": gw["gatewayArn"]},
            ),
            (
                "destination",
                "delivery-destination",
                self.logs.get_delivery_destination,
                self.logs.put_delivery_destination,
                dst,
                {
                    "deliveryDestinationType": "CWL",
                    "deliveryDestinationConfiguration": {
                        "destinationResourceArn": self.destination
                    },
                },
            ),
        ):
            response = missing(get, name=name)
            if not response:
                need(key not in self.state, "Missing previous log route")
                put(name=name, tags=self.tags, **fields)
                response = get(name=name)  # check what the service stored, not the echo
            item = response["deliverySource" if key == "log_source" else "deliveryDestination"]
            self.log_owned(kind, name, item, "Foreign log route")
            if key == "log_source":
                need(
                    item["resourceArns"] == [gw["gatewayArn"]]
                    and item["logType"] == "APPLICATION_LOGS",
                    "Source drift",
                )
            else:
                actual = item["deliveryDestinationConfiguration"]["destinationResourceArn"]
                need(
                    actual.removesuffix(":*") == self.destination.removesuffix(":*"),
                    "Destination drift",
                )
            self.save(key, item["arn"])
        routes = list(self.deliveries())
        if not routes:
            need("delivery" not in self.state, "Missing delivery")
            created = self.logs.create_delivery(
                deliverySourceName=src,
                deliveryDestinationArn=self.state["destination"],
                tags=self.tags,
            )["delivery"]
            entry = self.logs.get_delivery(id=created["id"])["delivery"]
        else:
            need(len(routes) == 1, "Shared delivery")
            entry = routes[0]
        need(
            entry["deliverySourceName"] == src
            and entry["deliveryDestinationArn"] == self.state["destination"],
            "Delivery drift",
        )
        self.log_owned("delivery", entry["id"], entry, "Delivery drift")
        self.save("delivery", entry["id"])

    def deliveries(self):
        for entry in pages(self.logs.describe_deliveries, "deliveries"):
            if entry["deliverySourceName"] == self.prefix + "-source" or entry[
                "deliveryDestinationArn"
            ] == self.state.get("destination"):
                yield entry

    def write_bindings(self):
        # Local settings contain identifiers only. No principals' credentials, session,
        # previously issued policy, Agent Context, or workload identity is portable.
        binding = {
            "account_id": self.account,
            "region": self.region,
            "project_id": self.project,
            "prefix": self.prefix,
            "knowledge_base_id": self.state["kb"],
            "connection_id": self.state["connection"],
            "gateway_id": self.state["gateway"],
            "engine_id": self.state["engine"],
        }
        config = {
            "run_mode": "dev",
            "agent_trace_delivery": False,
            "account_id": self.account,
            "region": self.region,
            "resources": {"artifacts_bucket": self.bucket, "kb_role_arn": self.iam + "reader"},
            "refund_workshop": binding,
        }
        self.private_write(self.directory / (self.prefix + ".bindings.json"), encode(config))
        print(
            "Prepared. Instructor assigns the KB to the project. Learner creates the Agent Context."
        )
