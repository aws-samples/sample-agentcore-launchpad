"""ECR and the AgentCore control plane next to the stand-ins of `skill_world.py`, for tests
that take a brought image from the real route to the runtime (`test_image_guard.py`)."""

import hashlib
from datetime import UTC, datetime
from typing import Any

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import Agent, Deployment

from .conftest import client_error
from .skill_world import World, unique

ACCOUNT, REGION, SHARED = "111122223333", "us-west-2", "launchpad-agents"
REGISTRY = f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com"


def digest_of(content: str) -> str:
    return "sha256:" + hashlib.sha256(content.encode()).hexdigest()


class FakeEcr:
    def __init__(self) -> None:
        self.images: dict[tuple[str, str], dict[str, Any]] = {}  # (repository, digest)
        self.tags: dict[str, dict[str, str]] = {}  # repository → its resource tags
        self.deny: set[str] = set()  # operations
        self.asked: list[tuple[str, dict[str, str]]] = []
        self.copied: list[tuple[str, str, str]] = []  # (from, to, digest)
        self.created: list[str] = []

    def push(self, repository: str, tag: str | None, content: str = "",
             pushed: datetime | None = None) -> str:
        """As ECR does: a tag moves to what was pushed last."""
        digest = digest_of(content or f"{repository}:{tag}")
        self.tags.setdefault(repository, {})
        if tag:
            for image in self.of(repository):
                image["tags"].discard(tag)
        found = self.images.setdefault((repository, digest), {
            "digest": digest, "tags": set(), "pushed": pushed or datetime.now(UTC)})
        if tag:
            found["tags"].add(tag)
        return digest

    def of(self, repository: str) -> list[dict[str, Any]]:
        return [i for (r, _), i in self.images.items() if r == repository]

    def _allow(self, operation: str) -> None:
        if operation in self.deny:
            raise client_error("AccessDeniedException", operation=operation)

    def _find(self, repository: str, image_id: dict[str, str]) -> dict[str, Any] | None:
        for image in self.of(repository):
            if image["digest"] == image_id.get("imageDigest") or \
                    image_id.get("imageTag") in image["tags"]:
                return image
        return None

    def describe_images(self, repositoryName: str, imageIds: list[dict]) -> dict[str, Any]:
        self.asked.append((repositoryName, imageIds[0]))
        self._allow("DescribeImages")
        if repositoryName not in self.tags:
            raise client_error("RepositoryNotFoundException", operation="DescribeImages")
        image = self._find(repositoryName, imageIds[0])
        if image is None:
            raise client_error("ImageNotFoundException", operation="DescribeImages")
        return {"imageDetails": [{
            "repositoryName": repositoryName, "imageDigest": image["digest"],
            "imageTags": sorted(image["tags"]), "imagePushedAt": image["pushed"]}]}

    def list_tags_for_resource(self, resourceArn: str) -> dict[str, Any]:
        self._allow("ListTagsForResource")
        repository = resourceArn.partition(":repository/")[2]
        if repository not in self.tags:
            raise client_error("RepositoryNotFoundException", operation="ListTagsForResource")
        return {"tags": [{"Key": k, "Value": v} for k, v in self.tags[repository].items()]}

    def batch_get_image(self, repositoryName: str, imageIds: list[dict], **_: Any) -> dict:
        self.asked.append((repositoryName, imageIds[0]))
        if self._find(repositoryName, imageIds[0]) is None:
            return {"images": [], "failures": [{"failureCode": "ImageNotFound"}]}
        return {"images": [{
            "imageManifest": '{"manifests": [{"platform": '
                             '{"os": "linux", "architecture": "arm64"}}]}',
            "imageManifestMediaType": "application/vnd.oci.image.index.v1+json"}]}

    def describe_repositories(self, repositoryNames: list[str]) -> dict[str, Any]:
        (name,) = repositoryNames
        if name not in self.tags:
            raise client_error("RepositoryNotFoundException", operation="DescribeRepositories")
        return {"repositories": [self._repository(name)]}

    def create_repository(self, repositoryName: str, tags: list[dict[str, str]], **_: Any,
                          ) -> dict[str, Any]:
        self._allow("CreateRepository")
        assert repositoryName not in self.tags
        self.tags[repositoryName] = {t["Key"]: t["Value"] for t in tags}
        self.created.append(repositoryName)
        return {"repository": self._repository(repositoryName)}

    @staticmethod
    def _repository(name: str) -> dict[str, str]:
        return {"repositoryName": name, "repositoryUri": f"{REGISTRY}/{name}",
                "repositoryArn": f"arn:aws:ecr:{REGION}:{ACCOUNT}:repository/{name}"}

    def initiate_layer_upload(self, repositoryName: str) -> dict[str, Any]:
        self._allow("InitiateLayerUpload")
        assert repositoryName in self.tags
        return {"uploadId": "u"}

    def copy(self, src: Any, dst: Any, *, src_repo: str, dst_repo: str, digest: str,
             tag: str | None = None, **_: Any) -> str:
        """`artifact_copy.copy_image`, which `test_artifact_copy.py` tests layer by layer."""
        self._allow("BatchGetImage")
        self.copied.append((src_repo, dst_repo, digest))
        if (dst_repo, digest) in self.images:
            return "already_present"
        found = self.images[(src_repo, digest)]
        self.tags.setdefault(dst_repo, {})
        self.images[(dst_repo, digest)] = {**found, "tags": {tag} if tag else set()}
        return "copied"

    def delete(self, repository: str, digest: str) -> None:
        del self.images[(repository, digest)]

    def batch_delete_image(self, repositoryName: str, imageIds: list[dict]) -> dict:
        for image_id in imageIds:
            for image in self.of(repositoryName):
                image["tags"].discard(image_id.get("imageTag"))
        return {"failures": []}


class FakeControl:
    """Runtimes with immutable versions and endpoints that serve one of them."""

    def __init__(self) -> None:
        self.runtimes: dict[str, dict[str, Any]] = {}
        self.deployed: list[str] = []  # every containerUri AgentCore was given
        self.fail_reads = False
        self.moving: dict[str, str] = {}  # endpoint → the version it is moving to
        self.on_start: Any = None

    def add(self, runtime_id: str, uri: str, **endpoints: str) -> None:
        self.runtimes[runtime_id] = {
            "versions": {"1": self._version(uri)}, "endpoints": {"DEFAULT": "1", **endpoints}}

    @staticmethod
    def _version(uri: str) -> dict[str, Any]:
        return {"agentRuntimeArtifact": {"containerConfiguration": {"containerUri": uri}}}

    def create_agent_runtime(self, **kwargs: Any) -> dict[str, Any]:
        runtime_id = f"{kwargs['agentRuntimeName']}-abcdefghij"
        self.runtimes[runtime_id] = {"versions": {"1": kwargs}, "endpoints": {"DEFAULT": "1"}}
        self._note(kwargs)
        return self._answer(runtime_id, "1")

    def update_agent_runtime(self, agentRuntimeId: str, **kwargs: Any) -> dict[str, Any]:
        runtime = self.runtimes[agentRuntimeId]
        version = str(len(runtime["versions"]) + 1)
        before = runtime["versions"][str(len(runtime["versions"]))]
        # AgentCore keeps the platform version when an update leaves it out
        runtime["versions"][version] = {
            **{k: before[k] for k in ("platformVersion",) if k in before}, **kwargs}
        runtime["endpoints"]["DEFAULT"] = version
        self._note(kwargs)
        if self.on_start is not None:
            self.on_start(self._answer(agentRuntimeId, version))
        return self._answer(agentRuntimeId, version)

    def _note(self, kwargs: dict[str, Any]) -> None:
        self.deployed.append(
            kwargs["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"])

    def _answer(self, runtime_id: str, version: str) -> dict[str, Any]:
        return {"agentRuntimeId": runtime_id, "agentRuntimeVersion": version, "status": "READY",
                "agentRuntimeArn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/"
                                   f"{runtime_id}",
                **self.runtimes[runtime_id]["versions"][version]}

    def get_agent_runtime(self, agentRuntimeId: str, agentRuntimeVersion: str = "",
                          ) -> dict[str, Any]:
        if self.fail_reads:
            raise client_error("ThrottlingException", operation="GetAgentRuntime")
        latest = str(len(self.runtimes[agentRuntimeId]["versions"]))
        return self._answer(agentRuntimeId, agentRuntimeVersion or latest)

    def list_agent_runtimes(self, **_: Any) -> dict[str, Any]:
        return {"agentRuntimes": [
            {"agentRuntimeId": i, "agentRuntimeName": i.rpartition("-")[0]}
            for i in self.runtimes]}

    def list_agent_runtime_endpoints(self, agentRuntimeId: str, **_: Any) -> dict[str, Any]:
        if self.fail_reads:
            raise client_error("ThrottlingException", operation="ListAgentRuntimeEndpoints")
        return {"runtimeEndpoints": [
            {"name": name, "liveVersion": version, "status": "READY",
             **({"targetVersion": self.moving[name]} if name in self.moving else {})}
            for name, version in self.runtimes[agentRuntimeId]["endpoints"].items()]}

    def get_agent_runtime_endpoint(self, agentRuntimeId: str, endpointName: str,
                                   ) -> dict[str, Any]:
        endpoints = self.runtimes[agentRuntimeId]["endpoints"]
        if endpointName not in endpoints:
            raise client_error("ResourceNotFoundException")
        return {"name": endpointName, "status": "READY", "liveVersion": endpoints[endpointName],
                "targetVersion": endpoints[endpointName]}

    def create_agent_runtime_endpoint(self, agentRuntimeId: str, name: str,
                                      agentRuntimeVersion: str, **_: Any) -> dict[str, Any]:
        if name in self.runtimes[agentRuntimeId]["endpoints"]:
            raise type("ConflictException", (Exception,), {})
        return self.update_agent_runtime_endpoint(agentRuntimeId, name, agentRuntimeVersion)

    def update_agent_runtime_endpoint(self, agentRuntimeId: str, endpointName: str,
                                      agentRuntimeVersion: str, **_: Any) -> dict[str, Any]:
        """AgentCore starts the version now: it pulls its image with the role."""
        self.runtimes[agentRuntimeId]["endpoints"][endpointName] = agentRuntimeVersion
        if self.on_start is not None:
            self.on_start(self._answer(agentRuntimeId, agentRuntimeVersion))
        return {"status": "UPDATING"}


class ImageWorld(World):
    def __init__(self) -> None:
        super().__init__()
        self.ecr, self.control = FakeEcr(), FakeControl()

    def client(self, service: str, **kwargs: Any) -> Any:
        extra = {"ecr": self.ecr, "bedrock-agentcore-control": self.control}
        return extra[service] if service in extra else super().client(service, **kwargs)

    def built(self, name: str, project: str, *, version: int = 1, repository: str = SHARED,
              digest_recorded: bool = True, status: str = "active",
              created: datetime | None = None, pushed: datetime | None = None,
              content: str = "", **fields: Any) -> tuple[str, str]:
        """An agent whose image CodeBuild pushed as ``<name>-v<version>``: (agent id,
        digest). ``digest_recorded=False``: built before digests were kept."""
        name = unique(name)
        digest = self.ecr.push(repository, f"{name}-v{version}", content, pushed)
        db = SessionLocal()
        try:
            with project_context(project):
                agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=name, method="container",
                              status=status, project_id=project, version=str(version),
                              spec={"name": name, "method": "container", "system_prompt": "x"},
                              **fields)
                if created:
                    agent.created_at = created
                db.add(agent)
                db.flush()
                db.add(Deployment(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id,
                                  status="succeeded", stages=[],
                                  image_digest=digest if digest_recorded else None))
                db.commit()
                return agent.id, digest
        finally:
            db.close()

    def starts_only_what_the_role_pulls(self) -> list[str]:
        """From now on a version whose image its role may not pull does not start. The
        images that were started."""
        started: list[str] = []

        def start(detail: dict[str, Any]) -> None:
            image = detail["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"]
            repository = image.partition("/")[2].partition("@")[0].partition(":")[0]
            role = detail["roleArn"].rpartition("/")[2]
            assert repository in self.pull_statement(role), f"{role} may not pull {repository}"
            started.append(image)

        self.control.on_start = start
        return started

    def pull_statement(self, role: str) -> list[str]:
        """The repositories a role may pull from."""
        out: list[str] = []
        for document in self.iam.policies[role].values():
            for statement in document["Statement"]:
                if statement.get("Sid") == "EcrPull":
                    out += [r.partition(":repository/")[2] for r in statement["Resource"]]
        return out


def uri(repository: str, reference: str) -> str:
    """``reference``: a tag, or `sha256:…`."""
    return f"{REGISTRY}/{repository}{'@' if reference.startswith('sha256:') else ':'}{reference}"


def tag_of(name: str, version: int = 1) -> str:
    return f"{unique(name)}-v{version}"


def byoc(name: str, image: str, **fields: Any) -> dict[str, Any]:
    return {"name": unique(name), "method": "byoc", "system_prompt": "hi",
            "byoc": {"artifact_kind": "container_image", "image_uri": image},
            "memory": {"short_term": False, "long_term": False}, **fields}
