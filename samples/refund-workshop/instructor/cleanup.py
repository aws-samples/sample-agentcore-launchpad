"""Refuse ambiguous or shared resources before deleting any lab infrastructure."""

from lab import Lab, missing, need, pages, until
from stacks import base, dependencies


class Cleanup(Lab):
    def active(self, name):
        return name in self.state and name not in self.retired

    def detached(self):
        # Never detach a connection, delete a student's Context, change a policy
        # or infer ownership from a matching name alone.
        for item in pages(self.kb.list_knowledge_bases, "knowledgeBaseSummaries"):
            key = item["knowledgeBaseId"]
            if key != self.state.get("kb"):
                other = self.kb.get_knowledge_base(knowledgeBaseId=key)["knowledgeBase"]
                need(other["roleArn"] != self.iam + "reader", "Shared knowledge base role")
        # GetAgentContext reads a mapping back as the connection ARN, whatever form
        # created it; match both forms of this lab's connection exactly.
        ours = set()
        if self.state.get("connection"):
            cid = self.state["connection"]
            ours = {cid, f"arn:aws:context:{self.region}:{self.account}:connection/{cid}"}
        for item in pages(self.ct.list_agent_contexts, "items"):
            context = self.ct.get_agent_context(agentContextId=item["id"])
            refs = {m["connectionId"] for m in context["connectionMappings"]}
            need(not ours & refs, "Student Context still attached")
        for item in pages(self.ct.list_connections, "items"):
            if self.active("connection") and item["id"] == self.state["connection"]:
                continue  # verified separately by check_connection
            other = self.ct.get_connection(connectionId=item["id"])
            role = (other.get("ingestionConfig") or {}).get("roleArn")
            need(role and role != self.iam + "ingest", "Shared or unknown ingestion role")
            arn = other["dataSource"]["location"]["arn"]
            need(
                arn != self.bedrock + ":knowledge-base/" + self.state.get("kb", ""),
                "KB has another connection",
            )
        for runtime in pages(self.ctl.list_agent_runtimes, "agentRuntimes"):
            need(
                not runtime["agentRuntimeName"].startswith(self.prefix.replace("-", "_")),
                "Retire the lab Runtime first",
            )
        if self.active("engine"):
            policies = list(
                pages(self.ctl.list_policies, "policies", policyEngineId=self.state["engine"])
            )
            need(not policies, "Owner must separately retire all policies")
        if self.active("deps"):
            self.check_lambda_roles()
        if self.active("deps") or self.active("engine"):
            self.check_gateway_references()

    def check_lambda_roles(self):
        client = self.ws.client("lambda")
        params = {"FunctionVersion": "ALL"}
        seen = set()
        while True:
            result = client.list_functions(**params)
            for fn in result["Functions"]:
                role = fn.get("Role")
                need(
                    role
                    and (
                        role != self.iam + "tool"
                        or fn["FunctionArn"] in {self.fn, self.fn + ":$LATEST"}
                    ),
                    "Shared or unknown Lambda execution role",
                )
            marker = result.get("NextMarker")
            if not marker:
                return
            need(marker not in seen, "Repeated Lambda marker")
            seen.add(marker)
            params["Marker"] = marker

    def check_gateway_references(self):
        """Gateways can outlive the lab engine. Inspect every page and target."""

        def check_lambda(arn):
            need(
                isinstance(arn, str)
                and arn
                and arn != self.fn
                and not arn.startswith(self.fn + ":"),
                "Shared or unknown Gateway Lambda",
            )

        for item in pages(self.ctl.list_gateways, "items"):
            gid = item["gatewayId"]
            if self.active("gateway") and gid == self.state["gateway"]:
                continue  # guard verified its ownership, role and complete target list
            other = self.ctl.get_gateway(gatewayIdentifier=gid)
            role = other.get("roleArn")
            protected = {self.iam + suffix for suffix in ("reader", "gateway", "tool", "ingest")}
            need(
                isinstance(role, str) and role and role not in protected,
                "Shared or unknown Gateway role",
            )
            if self.active("engine"):
                engine = (other.get("policyEngineConfiguration") or {}).get("arn")
                need(
                    engine != self.core + ":policy-engine/" + self.state["engine"],
                    "Another Gateway uses this engine",
                )
            for config in other.get("interceptorConfigurations", []):
                check_lambda(config["interceptor"]["lambda"]["arn"])
            for target in pages(self.ctl.list_gateway_targets, "items", gatewayIdentifier=gid):
                detail = self.ctl.get_gateway_target(
                    gatewayIdentifier=gid, targetId=target["targetId"]
                )
                config = detail.get("targetConfiguration") or {}
                need(
                    len(config) == 1 and set(config) <= {"mcp", "http", "inference"},
                    "Unknown Gateway target",
                )
                if "mcp" in config:
                    mcp = config["mcp"]
                    need(
                        len(mcp) == 1
                        and set(mcp)
                        <= {
                            "lambda",
                            "openApiSchema",
                            "smithyModel",
                            "mcpServer",
                            "apiGateway",
                            "connector",
                        },
                        "Unknown MCP target",
                    )
                    if "lambda" in mcp:
                        check_lambda(mcp["lambda"].get("lambdaArn"))

    def check_roles(self, name):
        iam = self.ws.client("iam")
        source = base(self) if name == "base" else dependencies(self)
        roles = {
            item["Properties"]["RoleName"]: item["Properties"]
            for item in source["Resources"].values()
            if item["Type"] == "AWS::IAM::Role"
        }
        for suffix in ["reader"] if name == "base" else ["tool", "gateway", "ingest"]:
            args = {"RoleName": self.prefix + "-" + suffix}
            role = iam.get_role(**args)["Role"]
            need(
                self.taglist[0] in role.get("Tags", []) and role["Arn"] == self.iam + suffix,
                "Role ownership mismatch",
            )
            expected = roles[args["RoleName"]]
            trust = expected["AssumeRolePolicyDocument"]
            for statement in trust["Statement"]:
                if "Condition" in statement:
                    statement["Condition"]["StringEquals"]["aws:SourceAccount"] = self.account
            inline = iam.get_role_policy(**args, PolicyName="lab-only")["PolicyDocument"]
            need(
                role["AssumeRolePolicyDocument"] == trust
                and inline == expected["Policies"][0]["PolicyDocument"],
                "Role permission or trust drift",
            )
            for op, key, expected in [
                (iam.list_role_policies, "PolicyNames", ["lab-only"]),
                (iam.list_attached_role_policies, "AttachedPolicies", []),
                (iam.list_instance_profiles_for_role, "InstanceProfiles", []),
            ]:
                response = op(**args)
                need(
                    response.get("IsTruncated") is False
                    and not response.get("Marker")
                    and response[key] == expected,
                    "Role drift",
                )

    def check_function(self):
        client = self.ws.client("lambda")
        params = {"FunctionName": self.fn}
        fn = client.get_function_configuration(**params)
        tags = client.list_tags(Resource=self.fn)["Tags"]
        need(
            fn["FunctionArn"] == self.fn
            and fn["Role"] == self.iam + "tool"
            and tags.get("RefundLab") == self.owner
            and fn["Environment"]["Variables"] == {"SANDBOX_BUCKET": self.prefix + "-evidence"},
            "Function ownership or configuration drift",
        )
        need(missing(client.get_policy, **params) is None, "Function has a resource policy")
        for op, key in [
            (client.list_aliases, "Aliases"),
            (client.list_event_source_mappings, "EventSourceMappings"),
        ]:
            result = op(**params)
            need(not result[key] and not result.get("NextMarker"), "Shared Lambda")

    def guard(self):
        """Read-only preflight uses the same view of a lost delete response as apply."""
        pending, retired = self.pending, self.retired.copy()
        try:
            if pending:
                self.reconcile(self.actions(), persist=False)
            self.check_inventory()
        finally:
            self.pending, self.retired = pending, retired

    def check_inventory(self):
        need(self.owner and self.state, "No authorized resource inventory")
        for key in ("base", "deps"):
            if self.active(key):
                stack = self.stack(key)
                need(stack and stack["StackStatus"] == "CREATE_COMPLETE", "Unsettled stack")
                self.check_stack(key, stack)
                self.check_roles(key)
        if self.active("base"):
            self.own_bucket()
        if self.active("deps"):
            self.check_function()
        if self.active("kb"):
            self.check_kb()
            ids = [
                x["dataSourceId"]
                for x in pages(
                    self.kb.list_data_sources,
                    "dataSourceSummaries",
                    knowledgeBaseId=self.state["kb"],
                )
            ]
            need(
                ids == ([self.state["source"]] if self.active("source") else []),
                "Unexpected data source",
            )
        if self.active("source"):
            self.check_source()
            jobs = pages(
                self.kb.list_ingestion_jobs,
                "ingestionJobSummaries",
                knowledgeBaseId=self.state["kb"],
                dataSourceId=self.state["source"],
            )
            need(
                all(x["status"] in ("COMPLETE", "STOPPED", "FAILED") for x in jobs),
                "An ingestion job is active",
            )
        if self.active("connection"):
            self.check_connection()
        if self.active("engine"):
            self.check_engine()
        if self.active("gateway"):
            gw = self.check_gateway()
            need(
                gw["policyEngineConfiguration"]["mode"] == "LOG_ONLY"
                and not gw.get("interceptorConfigurations")
                and not gw.get("customTransformConfiguration"),
                "Owner must retire enforcement separately",
            )
            targets = [
                x["targetId"]
                for x in pages(
                    self.ctl.list_gateway_targets, "items", gatewayIdentifier=self.state["gateway"]
                )
            ]
            need(
                targets == ([self.state["target"]] if self.active("target") else []),
                "Refusing a shared or drifted Gateway",
            )
        if self.active("target"):
            self.check_target()
        if self.active("log_source") or self.active("destination"):
            links = list(self.deliveries())
            need(
                [link["id"] for link in links]
                == ([self.state["delivery"]] if self.active("delivery") else []),
                "Shared or unknown log delivery",
            )
            for link in links:
                need(
                    link["deliverySourceName"] == self.prefix + "-source"
                    and link["deliveryDestinationArn"] == self.state["destination"],
                    "Foreign delivery",
                )
                self.log_owned("delivery", link["id"], link, "Foreign delivery")
        for key, kind, get, field in [
            ("log_source", "delivery-source", self.logs.get_delivery_source, "deliverySource"),
            (
                "destination",
                "delivery-destination",
                self.logs.get_delivery_destination,
                "deliveryDestination",
            ),
        ]:
            if self.active(key):
                name = self.prefix + "-" + kind.removeprefix("delivery-")
                item = get(name=name)[field]
                need(item["arn"] == self.state[key], "Unowned log delivery resource")
                self.log_owned(kind, name, item, "Unowned log delivery resource")
        self.detached()

    def actions(self):
        ids = self.state
        target = {"gatewayIdentifier": ids.get("gateway"), "targetId": ids.get("target")}
        return [
            (
                "delivery",
                self.logs.delete_delivery,
                self.logs.get_delivery,
                {"id": ids.get("delivery")},
            ),
            (
                "log_source",
                self.logs.delete_delivery_source,
                self.logs.get_delivery_source,
                {"name": self.prefix + "-source"},
            ),
            (
                "destination",
                self.logs.delete_delivery_destination,
                self.logs.get_delivery_destination,
                {"name": self.prefix + "-destination"},
            ),
            ("target", self.ctl.delete_gateway_target, self.ctl.get_gateway_target, target),
            (
                "gateway",
                self.ctl.delete_gateway,
                self.ctl.get_gateway,
                {"gatewayIdentifier": ids.get("gateway")},
            ),
            (
                "engine",
                self.ctl.delete_policy_engine,
                self.ctl.get_policy_engine,
                {"policyEngineId": ids.get("engine")},
            ),
            (
                "connection",
                self.ct.delete_connection,
                self.ct.get_connection,
                {"connectionId": ids.get("connection")},
            ),
            (
                "source",
                self.kb.delete_data_source,
                self.kb.get_data_source,
                {"knowledgeBaseId": ids.get("kb"), "dataSourceId": ids.get("source")},
            ),
            (
                "kb",
                self.kb.delete_knowledge_base,
                self.kb.get_knowledge_base,
                {"knowledgeBaseId": ids.get("kb")},
            ),
        ]

    def cleanup(self):
        ids = self.state
        if ids and set(ids) == self.retired:
            print("Removal previously recorded. Retained buckets, logs and local evidence remain.")
            return
        actions = self.actions()
        if self.pending:
            self.reconcile(actions, persist=True)
        self.check_inventory()
        self.cleaning = True
        self.save()
        for key, delete, get, args in actions:
            if self.active(key):
                self.pending = key
                self.save()
                if key == "connection":
                    delete(**args, deletionMode="RETAIN")
                else:
                    delete(**args)
                until(
                    lambda get=get, args=args: "gone" if missing(get, **args) is None else "wait",
                    {"gone"},
                )
                self.retired.add(key)
                self.pending = ""
                if key == "source" and "job" in ids:
                    self.retired.add("job")
                self.save()
                print(key, "removed")
        for name in ("deps", "base"):
            if self.active(name):
                self.check_stack(name, self.stack(name))
                self.check_roles(name)
                self.pending = name
                self.save()
                # Other operators can attach dependencies during the preceding waits.
                # Repeat ownership and reference checks with the current inventory.
                if name == "deps":
                    self.check_function()
                self.detached()
                self.cf.delete_stack(
                    StackName=ids[name], ClientRequestToken=self.token("drop-" + name)
                )
                until(lambda name=name: "gone" if not self.stack(name) else "wait", {"gone"})
                self.retired.add(name)
                self.pending = ""
                self.save()
                print(name, "stack removed")
        print("Retained private buckets, log groups, receipts and audit evidence. Review costs.")

    def reconcile(self, actions, *, persist):
        """A timed-out delete can complete before the next invocation."""
        key = self.pending
        if key in ("base", "deps"):
            stack = self.stack(key)
            gone = stack is None
        else:
            _, _, get, args = next(action for action in actions if action[0] == key)
            gone = missing(get, **args) is None
        if gone:
            self.retired.add(key)
            if key == "source" and "job" in self.state:
                self.retired.add("job")
            self.pending = ""
            if persist:
                self.save()
