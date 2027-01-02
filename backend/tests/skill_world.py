"""A workspace with two projects and stand-ins for S3, IAM and the Registry, reached
through the real routes and the real deploy job (`test_skill_path_guard.py`)."""

import copy
import io
import json
import os
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import Agent, ResourceCreator
from app.models.projects import Project, ProjectWorkspace
from app.services import access
from app.services.agentcore import registry as reg

from .conftest import TEST_PROJECT, client_error

BUCKET = "launchpad-artifacts-test"
MINE, OTHER = TEST_PROJECT, "alpha"


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.listed: list[str] = []
        self.downloaded: list[str] = []

    def put(self, key: str, body: bytes = b"x", bucket: str = BUCKET) -> None:
        self.objects[(bucket, key)] = body

    def skill(self, prefix: str, text: str = "") -> None:
        name = prefix.rstrip("/").rsplit("/", 1)[-1]
        self.put(f"{prefix}SKILL.md", f"---\nname: {name}\ndescription: d\n---\n{text}".encode())

    def keys(self, prefix: str = "") -> list[str]:
        return sorted(k for (_b, k) in self.objects if k.startswith(prefix))

    def _page(self, bucket: str, prefix: str) -> list[dict[str, Any]]:
        self.listed.append(prefix)
        return [{"Key": k, "Size": len(v)} for (b, k), v in sorted(self.objects.items())
                if b == bucket and k.startswith(prefix)]

    def get_paginator(self, name: str) -> Any:
        assert name == "list_objects_v2"
        outer = self

        class Pages:
            def paginate(self, Bucket: str, Prefix: str = "", **_: Any) -> Any:
                yield {"Contents": outer._page(Bucket, Prefix)}

        return Pages()

    def list_objects_v2(self, Bucket: str, Prefix: str = "", **_: Any) -> dict[str, Any]:
        return {"Contents": self._page(Bucket, Prefix)}

    def download_file(self, bucket: str, key: str, target: str) -> None:
        self.downloaded.append(key)
        Path(target).write_bytes(self.objects[(bucket, key)])

    def get_object(self, Bucket: str, Key: str, **_: Any) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise client_error("NoSuchKey", operation="GetObject")
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **_: Any) -> None:
        self.objects[(Bucket, Key)] = bytes(Body)

    def upload_fileobj(self, file: Any, bucket: str, key: str) -> None:
        self.objects[(bucket, key)] = file.read()

    def delete_object(self, Bucket: str, Key: str) -> None:
        self.objects.pop((Bucket, Key), None)

    def upload_file(self, path: str, bucket: str, key: str, **_: Any) -> None:
        self.objects[(bucket, key)] = Path(path).read_bytes()


class FakeIam:
    def __init__(self) -> None:
        self.policies: dict[str, dict[str, dict[str, Any]]] = {}

    def create_role(self, RoleName: str, **_: Any) -> dict[str, Any]:
        self.policies.setdefault(RoleName, {})
        return {"Role": {"RoleName": RoleName, "RoleId": "AROA",
                         "Arn": f"arn:aws:iam::111122223333:role/{RoleName}"}}

    def put_role_policy(self, RoleName: str, PolicyName: str, PolicyDocument: str) -> None:
        self.policies.setdefault(RoleName, {})[PolicyName] = json.loads(PolicyDocument)

    def delete_role_policy(self, **_: Any) -> None:
        raise client_error("NoSuchEntity")

    def list_role_policies(self, RoleName: str, **_: Any) -> dict[str, Any]:
        if RoleName not in self.policies:
            raise client_error("NoSuchEntity")
        return {"PolicyNames": sorted(self.policies[RoleName]), "IsTruncated": False}

    def get_role_policy(self, RoleName: str, PolicyName: str) -> dict[str, Any]:
        # a copy, as from AWS: changing the answer changes no role
        return {"PolicyDocument": copy.deepcopy(self.policies[RoleName][PolicyName])}

    def tag_role(self, **_: Any) -> None:
        return None

    def s3_resources(self) -> list[str]:
        """Every S3 resource any role was given."""
        out: list[str] = []
        for policies in self.policies.values():
            for document in policies.values():
                for statement in document["Statement"]:
                    found = statement["Resource"]
                    out += [r for r in ([found] if isinstance(found, str) else found)
                            if ":s3:::" in r]
        return sorted(set(out))


class FakeRegistry:
    """The control plane: summaries carry no descriptors, as on AWS."""

    def __init__(self) -> None:
        self.records: dict[str, dict[str, Any]] = {}

    def add(self, record_id: str, name: str, path: str, status: str = "APPROVED",
            created: datetime = datetime(2026, 1, 1, tzinfo=UTC)) -> None:
        self.records[record_id] = {
            "recordId": record_id, "name": name, "recordType": "SKILL", "status": status,
            "recordVersion": "1.0.0", "createdAt": created,
            "descriptors": reg.to_ga_descriptors("AGENT_SKILLS", reg.build_skills_descriptors(
                skill_md="x", definition={"name": name, "path": path, "description": "d"})),
        }

    def list_registry_records(self, filters: Any = None, **_: Any) -> dict[str, Any]:
        rows = list(self.records.values())
        for f in filters or []:
            field = {"name": "name", "recordType": "recordType", "status": "status"}[f["name"]]
            rows = [r for r in rows if r[field] in f["values"]]
        return {"registryRecords": [
            {k: v for k, v in r.items() if k != "descriptors"} for r in rows]}

    def create_registry_record(self, name: str, descriptors: Any, **_: Any) -> dict[str, Any]:
        record_id = f"rec-new-{len(self.records)}"
        self.add(record_id, name, "", "DRAFT", datetime.now(UTC))
        self.records[record_id]["descriptors"] = descriptors
        return {"recordArn": f"arn:aws:agent-registry:us-west-2:1:registry/r/record/{record_id}",
                "status": "CREATING"}

    def get_registry_record(self, recordId: str, **_: Any) -> dict[str, Any]:
        found = self.records.get(recordId.rsplit("/", 1)[-1])
        if found is None:
            raise client_error("ResourceNotFoundException")
        return dict(found)

    def update_registry_record(self, recordId: str, name: str, description: Any,
                               descriptors: Any, recordVersion: str | None = None,
                               **_: Any) -> dict[str, Any]:
        found = self.records[recordId]
        # the lifecycle: an edit sends the record back to DRAFT
        found.update(status="DRAFT", description=_unwrapped(description),
                     descriptors=_unwrapped(descriptors))
        if recordVersion:
            found["recordVersion"] = recordVersion
        return dict(found)

    def submit_registry_record_for_approval(self, recordId: str, **_: Any) -> dict[str, Any]:
        self.records[recordId]["status"] = "PENDING_APPROVAL"
        return dict(self.records[recordId])

    def update_registry_record_status(self, recordId: str, status: str,
                                      **_: Any) -> dict[str, Any]:
        self.records[recordId]["status"] = status
        return dict(self.records[recordId])

    def delete_registry_record(self, recordId: str, **_: Any) -> None:
        del self.records[recordId]


def _unwrapped(value: Any) -> Any:
    """An update's PATCH shape, `{"optionalValue": x}` at every level, as it is stored."""
    if isinstance(value, dict):
        if set(value) == {"optionalValue"}:
            return _unwrapped(value["optionalValue"])
        return {k: _unwrapped(v) for k, v in value.items()}
    return value


class NoRuntimes:
    """The control plane, for the one question a role asks: which versions serve."""

    def list_agent_runtime_endpoints(self, **_: Any) -> dict[str, Any]:
        return {"runtimeEndpoints": []}


class World:
    def __init__(self) -> None:
        self.s3, self.iam, self.registry = FakeS3(), FakeIam(), FakeRegistry()
        self.zips: list[bytes] = []
        self.unexpected: list[str] = []

    def client(self, service: str, **_: Any) -> Any:
        known = {"s3": self.s3, "iam": self.iam, "agent-registry-control": self.registry,
                 "bedrock-agentcore-control": NoRuntimes()}
        if service not in known:
            self.unexpected.append(service)
            raise AssertionError(f"unexpected AWS client: {service}")
        return known[service]

    # ── the ledger ──
    def skill_record(self, record_id: str, name: str, owner: str | None,
                     status: str = "APPROVED", path: str | None = None) -> str:
        """A Registry Skill, its files, and (with ``owner``) its ownership row."""
        prefix = path or f"skills/{name}/"
        self.s3.skill(prefix)
        self.registry.add(record_id, name, f"s3://{BUCKET}/{prefix}", status)
        if owner:
            db = SessionLocal()
            try:
                with project_context(owner):
                    db.add(ResourceCreator(workspace_id=DEFAULT_WORKSPACE_ID,
                                           kind="registry_skill", resource_id=record_id))
                    db.commit()
            finally:
                db.close()
        return f"s3://{BUCKET}/{prefix}"

    def packaged(self) -> list[str]:
        """The skill files of the last package built."""
        with zipfile.ZipFile(io.BytesIO(self.zips[-1])) as zf:
            return sorted(n for n in zf.namelist() if "skills/" in n)


def add_project(pid: str = OTHER) -> None:
    db = SessionLocal()
    try:
        with project_context(None):
            db.add(Project(id=pid, name=pid.upper(), status="active",
                           department_id="dept-test"))
            db.add(ProjectWorkspace(project_id=pid, workspace_id=DEFAULT_WORKSPACE_ID,
                                    is_workspace_default=False))
            access.bump_epoch(db)
            db.commit()
    finally:
        db.close()


def set_agent(agent_id: str, **fields: Any) -> None:
    db = SessionLocal()
    try:
        with project_context(None):
            row = db.get(Agent, agent_id)
            for key, value in fields.items():
                setattr(row, key, value)
            db.commit()
    finally:
        db.close()


def agent_row(agent_id: str) -> Agent:
    db = SessionLocal()
    try:
        with project_context(None):
            row = db.get(Agent, agent_id)
            db.expunge(row)
            return row
    finally:
        db.close()


def seed_agent(name: str, project: str | None, skills: list[str], *,
               method: str = "zip_runtime", status: str = "active", **fields: Any) -> str:
    """An agent as an earlier release stored it: no check has seen its skills."""
    db = SessionLocal()
    try:
        with project_context(project):
            row = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=unique(name), method=method,
                        status=status, project_id=project,
                        spec={**spec(name, skills, method), **fields.pop("spec", {})}, **fields)
            db.add(row)
            db.commit()
            return row.id
    finally:
        db.close()


def unique(name: str) -> str:
    """Builds use a directory named after the agent, which test processes would share."""
    return f"{name}-{os.getpid()}"


def spec(name: str, skills: list[str], method: str = "zip_runtime") -> dict[str, Any]:
    return {"name": unique(name), "method": method, "system_prompt": "hi", "skills": skills,
            "memory": {"short_term": False, "long_term": False}}
