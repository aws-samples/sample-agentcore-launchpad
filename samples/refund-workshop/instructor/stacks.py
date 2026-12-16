"""Generate two small, immutable, tagged stacks. No cloud client is created here."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def allow(actions, resources, **extras):
    return {"Effect": "Allow", "Action": actions, "Resource": resources, **extras}


def role(name, service, statements, owner, source=None):
    trust = {
        "Effect": "Allow",
        "Action": "sts:AssumeRole",
        "Principal": {"Service": service},
    }
    if source:
        trust["Condition"] = {
            "StringEquals": {"aws:SourceAccount": {"Ref": "AWS::AccountId"}},
            "ArnLike": {"aws:SourceArn": source},
        }
    return {
        "Type": "AWS::IAM::Role",
        "Properties": {
            "RoleName": name,
            "Tags": [{"Key": "RefundLab", "Value": owner}],
            "AssumeRolePolicyDocument": {"Version": "2012-10-17", "Statement": [trust]},
            "Policies": [
                {
                    "PolicyName": "lab-only",
                    "PolicyDocument": {"Version": "2012-10-17", "Statement": statements},
                }
            ],
        },
    }


def keep(kind, properties):
    return {
        "Type": kind,
        "DeletionPolicy": "Retain",
        "UpdateReplacePolicy": "Retain",
        "Properties": properties,
    }


def bucket(name, owner):
    return keep(
        "AWS::S3::Bucket",
        {
            "BucketName": name,
            "Tags": [{"Key": "RefundLab", "Value": owner}],
            "OwnershipControls": {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]},
            "PublicAccessBlockConfiguration": {
                "BlockPublicAcls": True,
                "BlockPublicPolicy": True,
                "IgnorePublicAcls": True,
                "RestrictPublicBuckets": True,
            },
        },
    )


def base(lab):
    name = lab.prefix
    data = f"arn:aws:s3:::{name}-data"
    return {
        "Resources": {
            "Data": bucket(name + "-data", lab.owner),
            "Evidence": bucket(name + "-evidence", lab.owner),
            "Reader": role(
                name + "-reader",
                "bedrock.amazonaws.com",
                [
                    allow("s3:GetObject", data + "/kb/*"),
                    allow("s3:ListBucket", data, Condition={"StringLike": {"s3:prefix": "kb/*"}}),
                ],
                lab.owner,
                lab.bedrock + ":knowledge-base/*",
            ),
        }
    }


def dependencies(lab):
    name = lab.prefix
    evidence = f"arn:aws:s3:::{name}-evidence"
    kb = lab.bedrock + ":knowledge-base/" + lab.state["kb"]
    engine = lab.core + ":policy-engine/" + lab.state["engine"]
    gateway = lab.core + f":gateway/{name}-refund-??????????"
    directory = lab.core + ":workload-identity-directory/default"
    log = f"arn:aws:logs:{lab.region}:{lab.account}:log-group:/aws/lambda/{name}-tool:*"
    function = f"arn:aws:lambda:{lab.region}:{lab.account}:function:{name}-tool"
    return {
        "Resources": {
            "Ingestion": role(
                name + "-ingest",
                "bedrock.amazonaws.com",
                [
                    allow(
                        "context:IngestAgentContext",
                        "*",
                        Condition={"ArnEquals": {"context:SourceArn": kb}},
                    ),
                    allow("bedrock:SendKnowledgeBaseEntities", kb),
                ],
                lab.owner,
                kb,
            ),
            "ToolRole": role(
                name + "-tool",
                "lambda.amazonaws.com",
                [
                    allow(["logs:CreateLogStream", "logs:PutLogEvents"], log),
                    allow("s3:PutObject", [evidence + "/calls/*", evidence + "/ledger/*"]),
                    allow("s3:GetObject", evidence + "/ledger/*"),
                ],
                lab.owner,
            ),
            "GatewayRole": role(
                name + "-gateway",
                "bedrock-agentcore.amazonaws.com",
                [
                    allow("lambda:InvokeFunction", function),
                    allow("bedrock-agentcore:GetPolicyEngine", engine),
                    allow(
                        [
                            "bedrock-agentcore:AuthorizeAction",
                            "bedrock-agentcore:PartiallyAuthorizeActions",
                        ],
                        [engine, gateway],
                    ),
                    allow(
                        "bedrock-agentcore:GetWorkloadAccessToken",
                        [directory, directory + "/workload-identity/" + name + "-refund*"],
                    ),
                ],
                lab.owner,
                gateway,
            ),
            "FunctionLogs": keep(
                "AWS::Logs::LogGroup",
                {
                    "LogGroupName": "/aws/lambda/" + name + "-tool",
                },
            ),
            "GatewayLogs": keep("AWS::Logs::LogGroup", {"LogGroupName": lab.log_group}),
            "Tool": {
                "Type": "AWS::Lambda::Function",
                "DependsOn": "FunctionLogs",
                "Properties": {
                    "FunctionName": name + "-tool",
                    "Role": {"Fn::GetAtt": ["ToolRole", "Arn"]},
                    "Code": {"ZipFile": (ROOT / "refund.py").read_text(encoding="utf-8")},
                    "Handler": "index.handler",
                    "Tags": [{"Key": "RefundLab", "Value": lab.owner}],
                    "Runtime": "python3.13",
                    "MemorySize": 128,
                    "Timeout": 12,
                    "Environment": {"Variables": {"SANDBOX_BUCKET": name + "-evidence"}},
                },
            },
        }
    }
