import json

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Match, Template

from stacks.base_stack import LaunchpadBaseStack


@pytest.fixture(scope="module")
def template() -> Template:
    app = cdk.App()
    stack = LaunchpadBaseStack(
        app, "launchpad-base", env=cdk.Environment(account="111111111111", region="us-west-2")
    )
    return Template.from_stack(stack)


@pytest.fixture(scope="module")
def east_template() -> Template:
    app = cdk.App()
    stack = LaunchpadBaseStack(
        app, "launchpad-base", env=cdk.Environment(account="111111111111", region="us-east-1")
    )
    return Template.from_stack(stack)


def test_core_resources_present(template: Template):
    # the artifacts bucket and the agent-files bucket
    template.resource_count_is("AWS::S3::Bucket", 2)
    template.resource_count_is("AWS::ECR::Repository", 1)
    template.resource_count_is("AWS::CodeBuild::Project", 1)
    template.resource_count_is("AWS::Cognito::UserPool", 1)


def test_office_facts_api_leaves_no_retained_cloudwatch_role(template: Template):
    """teardown.py destroys launchpad-base; nothing it creates may outlive it.
    The REST API's default CloudWatch role is RETAINed and sets the account-wide
    API Gateway logging role, so it must not be created at all."""
    template.resource_count_is("AWS::ApiGateway::Account", 0)
    for res in template.find_resources("AWS::IAM::Role").values():
        assert res.get("DeletionPolicy") != "Retain"


def test_cognito_groups_and_users(template: Template):
    template.resource_count_is("AWS::Cognito::UserPoolGroup", 2)
    template.resource_count_is("AWS::Cognito::UserPoolUser", 2)
    template.has_resource_properties(
        "AWS::Cognito::UserPoolGroup", {"GroupName": "platform-admin"}
    )
    template.has_resource_properties("AWS::Cognito::UserPoolGroup", {"GroupName": "hr-analyst"})
    # Demo identity rename (issue #17): the platform-admin demo user is `admin`.
    template.has_resource_properties("AWS::Cognito::UserPoolUser", {"Username": "admin"})
    template.has_resource_properties("AWS::Cognito::UserPoolUser", {"Username": "demo"})


def test_codebuild_is_arm64(template: Template):
    template.has_resource_properties(
        "AWS::CodeBuild::Project",
        {"Environment": Match.object_like({"Type": "ARM_CONTAINER"})},
    )


def test_ecr_scans_images_on_push(template: Template):
    """A deploy can only be blocked on findings if the push produced them (T10)."""
    template.has_resource_properties(
        "AWS::ECR::Repository",
        {
            "RepositoryName": "launchpad-agents",
            "ImageScanningConfiguration": Match.object_like({"ScanOnPush": True}),
        },
    )


def test_ecr_tags_stay_mutable(template: Template):
    """IMMUTABLE would break re-publish: the container path pushes the same
    `{agent}-v{version}` tag twice because packaging runs before the version is
    bumped. Deployment pins the image by digest instead, so the tag is cosmetic."""
    repos = template.find_resources("AWS::ECR::Repository")
    for repo in repos.values():
        assert repo["Properties"].get("ImageTagMutability") in (None, "MUTABLE")


def test_execution_role_trusts_agentcore(template: Template):
    template.has_resource_properties(
        "AWS::IAM::Role",
        Match.object_like(
            {
                "RoleName": "launchpad-agent-execution-role",
                "AssumeRolePolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Principal": {
                                            "Service": "bedrock-agentcore.amazonaws.com"
                                        }
                                    }
                                )
                            ]
                        )
                    }
                ),
            }
        ),
    )


def test_non_legacy_region_uses_isolated_role_names(east_template: Template):
    for role_name in (
        "launchpad-agent-execution-role-us-east-1",
        "launchpad-gateway-role-us-east-1",
        "launchpad-kb-role-us-east-1",
    ):
        east_template.has_resource_properties("AWS::IAM::Role", {"RoleName": role_name})


MANAGED_TAG = {"Key": "launchpad:managed", "Value": "true"}


@pytest.mark.parametrize(
    ("fixture_name", "role_name"),
    [
        ("template", "launchpad-agent-execution-role"),
        ("east_template", "launchpad-agent-execution-role-us-east-1"),
    ],
)
def test_execution_role_carries_managed_marker(request, fixture_name: str, role_name: str):
    """The backend trusts an execution role for additive grants only by its
    `launchpad:managed` tag (never by name); workspace roles created by the backend
    already carry it, so the stack-created default role must too — in both the legacy
    us-west-2 name and the regional-suffix name."""
    tpl: Template = request.getfixturevalue(fixture_name)
    tpl.has_resource_properties(
        "AWS::IAM::Role",
        {"RoleName": role_name, "Tags": Match.array_with([MANAGED_TAG])},
    )


def test_managed_marker_is_scoped_to_the_execution_role(template: Template):
    """No stack-wide tag: the gateway/KB/build roles must not read as managed."""
    roles = template.find_resources("AWS::IAM::Role")
    tagged = [
        props["Properties"]["RoleName"]
        for props in roles.values()
        if MANAGED_TAG in props["Properties"].get("Tags", [])
    ]
    assert tagged == ["launchpad-agent-execution-role"]
    assert len(roles) > 1


def test_execution_role_can_read_custom_evaluators_for_ab_tests(template: Template):
    """AgentCore assumes this role to resolve customer-owned evaluators."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Sid": "ABTestOrchestration",
                                        "Action": Match.array_with(
                                            [
                                                "bedrock-agentcore:ListConfigurationBundleVersions",
                                                "bedrock-agentcore:GetEvaluator",
                                            ]
                                        ),
                                    }
                                )
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_execution_role_reads_skill_bundles(template: Template):
    """Harness runtimes fetch attached S3 skill bundles with the exec role —
    without skills/-scoped GetObject + ListBucket, invoke dies on AccessDenied."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {"Sid": "SkillBundleObjects", "Action": "s3:GetObject"}
                                ),
                                Match.object_like(
                                    {
                                        "Sid": "SkillBundleList",
                                        "Action": "s3:ListBucket",
                                        "Condition": {
                                            "StringLike": {"s3:prefix": "skills/*"}
                                        },
                                    }
                                ),
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_execution_role_can_retrieve_managed_kbs(template: Template):
    """zip_runtime/container agents mount KBs by calling the Bedrock data plane
    with the exec role — without these the generated kb_search / kb_deep_search
    tools only ever return AccessDeniedException. AgenticRetrieveStream is not
    resource-scopable, hence the deliberate '*'."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Sid": "ManagedKbRetrieval",
                                        "Action": [
                                            "bedrock:Retrieve",
                                            "bedrock:GetKnowledgeBase",
                                        ],
                                    }
                                ),
                                Match.object_like(
                                    {
                                        "Sid": "ManagedKbAgenticRetrieval",
                                        "Action": "bedrock:AgenticRetrieveStream",
                                        "Resource": "*",
                                    }
                                ),
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_execution_role_can_run_bedrock_mantle_inference(template: Template):
    """Bedrock Mantle is a separate IAM service from bedrock — bedrock:InvokeModel
    does not cover it, so a model_source="mantle" agent reaches ACTIVE and then
    fails its first invoke with `401 access_denied … bedrock-mantle:CreateInference`.
    CallWithBearerToken is equally required: auth is a short-lived bearer token
    minted from this role, not SigV4 on the request itself."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Sid": "BedrockMantleInference",
                                        "Action": [
                                            "bedrock-mantle:Get*",
                                            "bedrock-mantle:List*",
                                            "bedrock-mantle:CreateInference",
                                        ],
                                    }
                                ),
                                Match.object_like(
                                    {
                                        "Sid": "BedrockMantleCallWithBearerToken",
                                        "Action": "bedrock-mantle:CallWithBearerToken",
                                        "Resource": "*",
                                    }
                                ),
                                Match.object_like(
                                    {
                                        "Sid": (
                                            "MarketplaceOperationsFromBedrockMantleFor3pModels"
                                        ),
                                        "Condition": {
                                            "StringEquals": {
                                                "aws:CalledViaLast": (
                                                    "bedrock-mantle.amazonaws.com"
                                                )
                                            }
                                        },
                                    }
                                ),
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_outputs_exported(template: Template):
    outputs = template.to_json()["Outputs"]
    for key in (
        "ArtifactsBucketName",
        "EcrRepoName",
        "EcrRepoUri",
        "CodeBuildProjectName",
        "UserPoolId",
        "UserPoolClientId",
        "AgentExecutionRoleArn",
    ):
        assert key in outputs, f"missing output {key}"


def test_gateway_role_can_invoke_harness_canary_targets(template: Template):
    """A Harness canary's passthrough targets call InvokeHarness with the gateway
    role, and AWS authorises that call as InvokeAgentRuntime on the harness ARN
    (measured live: HTTP 403 without it)."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Sid": "InvokeHarnessTargets",
                                        "Action": [
                                            "bedrock-agentcore:InvokeHarness",
                                            "bedrock-agentcore:InvokeAgentRuntime",
                                        ],
                                    }
                                )
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_gateway_role_can_exchange_an_inbound_jwt_for_its_workload_token(template: Template):
    """A 3LO (AUTHORIZATION_CODE) target behind a CUSTOM_JWT gateway — the managed
    COA gateway, as_user Gateway targets — makes the gateway call
    GetWorkloadAccessTokenForJWT with its own role. Measured live 2026-10-20: the
    tool call fails 403 without it."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Sid": "IdentityVault",
                                        "Action": [
                                            "bedrock-agentcore:GetResourceApiKey",
                                            "bedrock-agentcore:GetResourceOauth2Token",
                                            "bedrock-agentcore:GetWorkloadAccessToken",
                                            "bedrock-agentcore:GetWorkloadAccessTokenForJWT",
                                        ],
                                        "Resource": "*",
                                    }
                                )
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_gateway_role_can_resolve_a_routed_config_bundle(template: Template):
    """A request carrying config-bundle baggage makes the GATEWAY fetch the bundle
    with its own role, not just the agent. Measured live: without this grant the
    Gateway answers the MCP call with HTTP 400 'Config bundle fetch failed: … not
    authorized to perform: bedrock-agentcore:GetConfigurationBundleVersion', so an
    agent under a config-bundle A/B silently loses every Gateway tool."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Sid": "ConfigurationBundleRead",
                                        "Action": [
                                            "bedrock-agentcore:GetConfigurationBundle",
                                            "bedrock-agentcore:GetConfigurationBundleVersion",
                                        ],
                                    }
                                )
                            ]
                        )
                    }
                )
            }
        ),
    )


def test_group_attachments_wait_for_their_group_and_user(template: Template):
    """An attachment that runs before its group fails with "Group not found"."""
    groups = template.find_resources("AWS::Cognito::UserPoolGroup")
    users = template.find_resources("AWS::Cognito::UserPoolUser")
    attachments = template.find_resources("AWS::Cognito::UserPoolUserToGroupAttachment")
    assert attachments
    for res in attachments.values():
        props = res["Properties"]
        deps = set(res.get("DependsOn", []))
        [group_id] = [
            k for k, g in groups.items() if g["Properties"]["GroupName"] == props["GroupName"]
        ]
        [user_id] = [
            k for k, u in users.items() if u["Properties"]["Username"] == props["Username"]
        ]
        assert group_id in deps and user_id in deps


def _agent_files_bucket(template: Template) -> dict:
    (bucket,) = [
        res
        for res in template.find_resources("AWS::S3::Bucket").values()
        if res["Properties"]["BucketName"].startswith("launchpad-agent-files-")
    ]
    return bucket


def test_agent_files_bucket_is_unversioned_expiring_and_retained(template: Template):
    """The session output folders (`filesystem.outputs`): objects expire 30 days after
    creation, so versioning must stay off (it would only add delete markers); customer
    files outlive a stack teardown, unlike the artifacts bucket."""
    bucket = _agent_files_bucket(template)
    props = bucket["Properties"]
    assert bucket["DeletionPolicy"] == "Retain"
    assert "VersioningConfiguration" not in props
    assert props["PublicAccessBlockConfiguration"]["BlockPublicAcls"] is True
    assert props["BucketEncryption"]["ServerSideEncryptionConfiguration"][0][
        "ServerSideEncryptionByDefault"
    ] == {"SSEAlgorithm": "AES256"}
    (rule,) = props["LifecycleConfiguration"]["Rules"]
    assert rule["Status"] == "Enabled"
    assert rule["ExpirationInDays"] == 30
    assert rule["AbortIncompleteMultipartUpload"] == {"DaysAfterInitiation": 1}
    # auto_delete_objects is the artifacts bucket's: nothing here may empty the bucket
    assert not any(
        "AgentFiles" in key
        for key, res in template.find_resources("Custom::S3AutoDeleteObjects").items()
    )


def test_agent_files_bucket_policy_confines_a_runtime_session_to_its_own_folder(
    template: Template,
):
    """The probe-verified shape (probe P4b), the same one `services/agent_files.bucket_policy`
    applies to a spoke's bucket: a request carrying aws:AgentCoreRuntimeSourceSid is denied
    everything outside `.../sessions/<its sid>/`; the backend's requests carry no key."""
    policies = [
        res
        for key, res in template.find_resources("AWS::S3::BucketPolicy").items()
        if "AgentFiles" in key
    ]
    assert len(policies) == 1
    statements = {s.get("Sid"): s for s in policies[0]["Properties"]["PolicyDocument"]["Statement"]}
    in_session = {"Null": {"aws:AgentCoreRuntimeSourceSid": "false"}}
    sessions = "projects/*/agents/*/sessions/${aws:AgentCoreRuntimeSourceSid}"

    objects = statements["DenyOtherSessionsObjects"]
    assert objects["Effect"] == "Deny" and objects["Principal"] == {"AWS": "*"}
    assert sorted(objects["Action"]) == [
        "s3:AbortMultipartUpload",
        "s3:DeleteObject",
        "s3:GetObject",
        "s3:PutObject",
    ]
    assert objects["Condition"] == in_session
    (not_resource,) = objects["NotResource"] if isinstance(objects["NotResource"], list) else [
        objects["NotResource"]
    ]
    assert f"/{sessions}/*" in json.dumps(not_resource)

    listing = statements["DenyListOutsideOwnSession"]
    assert listing["Effect"] == "Deny" and listing["Action"] == "s3:ListBucket"
    assert listing["Condition"] == {
        **in_session,
        "StringNotLike": {"s3:prefix": [f"{sessions}/*", sessions]},
    }
    # enforce_ssl: TLS-only, like the artifacts bucket
    assert any(
        s.get("Condition", {}).get("Bool") == {"aws:SecureTransport": "false"}
        for s in statements.values()
    )


def test_agent_files_bucket_name_is_an_output(template: Template):
    outputs = template.to_json()["Outputs"]
    assert "AgentFilesBucketName" in outputs


def test_gateway_role_can_run_policy_guardrail_checks(template: Template):
    """Guardrail policies (`when guardrails {...}`, suppress/interrupt/redact
    effects) run Bedrock Guardrails checks with the gateway role's credentials;
    without the grant every request that reaches a check is denied (fail closed).
    The action is not resource-scopable."""
    template.has_resource_properties(
        "AWS::IAM::Policy",
        Match.object_like(
            {
                "PolicyDocument": Match.object_like(
                    {
                        "Statement": Match.array_with(
                            [
                                Match.object_like(
                                    {
                                        "Sid": "PolicyGuardrailChecks",
                                        "Action": "bedrock:InvokeGuardrailChecks",
                                        "Resource": "*",
                                    }
                                ),
                            ]
                        )
                    }
                )
            }
        ),
    )
