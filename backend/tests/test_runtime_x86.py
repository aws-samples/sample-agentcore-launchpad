"""Runtime V2 X86_64 CPU architecture for BYOC agents — hermetic.

Live facts these pin (probe `scripts/probe_runtime_x86.py`, dev us-west-2, 2026-12-01):
an UpdateAgentRuntime that omits ``cpuConfigurations`` requests ARM64 and is refused on
an x86 runtime, so X86_64 is echoed on every update; X86_64 needs V2; AWS itself
refuses a container image built for another architecture at create.
"""

import json
import re
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core import runtime_target
from app.core.errors import AppError
from app.deployer import byoc
from app.deployer.runtime_config import (
    captured_runtime_config,
    cpu_architecture_gate,
    live_cpu_architecture,
    runtime_config_kwargs,
)
from app.schemas.agent import AgentSpec
from app.schemas.runtime_config import RuntimeConfig, cpu_architecture_of
from app.services import ecr
from app.services.agentcore import codebuild as cb
from app.services.agentcore import runtime as rt
from tests.conftest import client_error, resolved_image, ws_ctx
from tests.test_runtime_config import spec_input
from tests.test_runtime_config_deployers import stage_fixture

X86 = {"platform_version": "V2", "billing_model": "consumption", "cpu_architecture": "X86_64"}
ARM = {"platform_version": "V2", "billing_model": "consumption"}
IMAGE = "111122223333.dkr.ecr.us-west-2.amazonaws.com/agents:latest"
ROOT = Path(__file__).resolve().parents[2]


# ── the spec ─────────────────────────────────────────────────────────────────


def test_arm64_is_the_default_and_is_never_dumped():
    config = RuntimeConfig.model_validate(ARM)
    assert config.cpu_architecture == "ARM64"
    assert "cpu_architecture" not in config.model_dump()
    explicit = RuntimeConfig.model_validate({**ARM, "cpu_architecture": "ARM64"})
    assert explicit.model_dump() == config.model_dump()
    assert RuntimeConfig.model_validate(X86).model_dump()["cpu_architecture"] == "X86_64"


def test_x86_requires_platform_v2():
    with pytest.raises(ValidationError, match="requires platform version V2"):
        RuntimeConfig.model_validate({**X86, "platform_version": "V1"})


@pytest.mark.parametrize("method", ["zip_runtime", "studio", "container"])
def test_x86_is_byoc_only(method):
    with pytest.raises(ValidationError, match="only by the byoc method"):
        AgentSpec(**spec_input(method, runtime_config=X86))


def test_byoc_accepts_x86_and_cpu_architecture_of_reads_every_shape():
    spec = AgentSpec(**spec_input("byoc", runtime_config=X86))
    assert cpu_architecture_of(spec.runtime_config) == "X86_64"
    assert cpu_architecture_of(spec.model_dump()["runtime_config"]) == "X86_64"
    assert cpu_architecture_of(None) == "ARM64"
    assert cpu_architecture_of({"platform_version": "V2"}) == "ARM64"


# ── wheels ───────────────────────────────────────────────────────────────────


def test_wheel_platforms_follow_the_cpu_architecture():
    assert runtime_target.uv_platform() == "aarch64-manylinux_2_28"
    assert runtime_target.uv_platform("X86_64") == "x86_64-manylinux_2_28"
    ladder = runtime_target.pip_platforms("X86_64")
    assert ladder[0] == "manylinux_2_28_x86_64" and ladder[-1] == "manylinux2014_x86_64"
    assert all("aarch64" not in p for p in ladder)
    with pytest.raises(ValueError):
        runtime_target.machine("RISCV")


def test_code_zip_resolve_and_install_use_the_x86_platform(tmp_path):
    src, build = tmp_path / "src", tmp_path / "build"
    src.mkdir()
    build.mkdir()
    (src / "requirements.txt").write_text("six==1.16.0\n")
    calls = []

    def runner(argv, **_kw):
        calls.append(argv)
        if "compile" in argv:
            Path(argv[argv.index("-o") + 1]).write_text("six==1.16.0 --hash=sha256:abc\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    n = byoc.resolve_requirements_into(src, build, "PYTHON_3_13", lambda _m: None,
                                       pip_runner=runner, cpu_architecture="X86_64")
    assert n == 1
    compile_argv, install_argv = calls
    assert compile_argv[compile_argv.index("--python-platform") + 1] == "x86_64-manylinux_2_28"
    platforms = [install_argv[i + 1] for i, a in enumerate(install_argv) if a == "--platform"]
    assert platforms and all(p.endswith("x86_64") for p in platforms)


# ── the Runtime requests ─────────────────────────────────────────────────────


def test_create_sends_x86_and_arm64_stays_omitted():
    spec = AgentSpec(**spec_input("byoc", runtime_config=X86))
    assert runtime_config_kwargs(spec)["cpu_configurations"] == [{"architecture": "X86_64"}]
    arm = AgentSpec(**spec_input("byoc", runtime_config=ARM))
    assert runtime_config_kwargs(arm)["cpu_configurations"] is None


def test_update_echoes_x86_and_refuses_a_change():
    spec = AgentSpec(**spec_input("byoc", runtime_config=X86))
    live = {"platformVersion": "V2", "cpuConfigurations": [{"architecture": "X86_64"}]}
    kwargs = runtime_config_kwargs(spec, updating=True, live=live)
    assert kwargs["cpu_configurations"] == [{"architecture": "X86_64"}]
    with pytest.raises(AppError) as exc:
        runtime_config_kwargs(spec, updating=True,
                              live={"cpuConfigurations": [{"architecture": "ARM64"}]})
    assert exc.value.code == "agent.cpu_architecture_immutable"
    assert exc.value.status_code == 409


def test_legacy_update_echoes_a_live_x86_runtime():
    spec = AgentSpec(**spec_input("byoc"))
    live = {"platformVersion": "V2", "cpuConfigurations": [{"architecture": "X86_64"}]}
    assert runtime_config_kwargs(spec, updating=True, live=live) == {
        "cpu_configurations": [{"architecture": "X86_64"}]}
    # an ARM64 (or pre-x86, field-less) runtime gets nothing new on its update
    assert runtime_config_kwargs(spec, updating=True, live={}) == {}
    assert runtime_config_kwargs(
        spec, updating=True, live={"cpuConfigurations": [{"architecture": "ARM64"}]}) == {}


def test_live_cpu_architecture_and_capture():
    assert live_cpu_architecture({}) == "ARM64"
    assert live_cpu_architecture({"cpuConfigurations": []}) == "ARM64"
    with pytest.raises(RuntimeError, match="unsupported"):
        live_cpu_architecture({"cpuConfigurations": [{"architecture": "RISCV"}]})
    captured = captured_runtime_config(
        {"platformVersion": "V2", "cpuConfigurations": [{"architecture": "X86_64"}]})
    assert captured.cpu_architecture == "X86_64"
    assert captured_runtime_config({}).platform_version == "V1"


@pytest.mark.parametrize("case", ["code_zip", "container_source", "container_image"])
@pytest.mark.parametrize("mode", ["create", "update"])
def test_byoc_deployer_sends_cpu_configurations_on_create_and_every_update(
    monkeypatch, case, mode
):
    module, ctx, agent, stub = stage_fixture(monkeypatch, case, X86, mode=mode,
                                             resource=mode == "update")
    stub.live["cpuConfigurations"] = [{"architecture": "X86_64"}]
    module._stage_deploy(ctx, agent)
    params = stub.created if mode == "create" else stub.updated  # model-validated shapes
    assert params["cpuConfigurations"] == [{"architecture": "X86_64"}]
    assert params["platformVersion"] == "V2"


@pytest.mark.parametrize("case", ["code_zip", "container_image"])
def test_byoc_deployer_arm64_requests_are_unchanged(monkeypatch, case):
    module, ctx, agent, stub = stage_fixture(monkeypatch, case, ARM, mode="update")
    module._stage_deploy(ctx, agent)
    assert "cpuConfigurations" not in stub.updated


def test_runtime_wrappers_pass_cpu_configurations_through():
    sent = {}

    class Control:
        def create_agent_runtime(self, **params):
            sent.update(params)
            return {}

    rt.create_container_runtime(Control(), runtime_name="n", container_uri=IMAGE,
                                role_arn="arn:aws:iam::1:role/r", platform_version="V2",
                                cpu_configurations=[{"architecture": "X86_64"}])
    assert sent["cpuConfigurations"] == [{"architecture": "X86_64"}]
    sent.clear()
    rt.create_container_runtime(Control(), runtime_name="n", container_uri=IMAGE,
                                role_arn="arn:aws:iam::1:role/r")
    assert "cpuConfigurations" not in sent


# ── request gates ────────────────────────────────────────────────────────────


def test_gate_refuses_x86_outside_the_offered_regions():
    spec = AgentSpec(**spec_input("byoc", runtime_config=X86))
    cpu_architecture_gate(SimpleNamespace(region="us-west-2"), spec)
    with pytest.raises(AppError) as exc:
        cpu_architecture_gate(SimpleNamespace(region="me-central-1"), spec)
    assert exc.value.code == "agent.cpu_architecture_unavailable"
    assert exc.value.status_code == 422


def test_gate_refuses_a_cpu_architecture_change_on_redeploy():
    x86 = AgentSpec(**spec_input("byoc", runtime_config=X86))
    arm_stored = AgentSpec(**spec_input("byoc", runtime_config=ARM)).model_dump()
    where = SimpleNamespace(region="us-west-2")
    with pytest.raises(AppError) as exc:
        cpu_architecture_gate(where, x86, previous_spec=arm_stored)
    assert exc.value.code == "agent.cpu_architecture_immutable"
    # a legacy stored spec (no runtime_config) is ARM64
    with pytest.raises(AppError):
        cpu_architecture_gate(where, x86, previous_spec={"method": "byoc"})
    cpu_architecture_gate(where, x86, previous_spec=x86.model_dump())


def test_create_route_refuses_x86_in_an_unoffered_region(client, monkeypatch):
    monkeypatch.setattr(rt, "X86_REGIONS", frozenset())
    res = client.post("/api/agents", json=spec_input("byoc", runtime_config=X86))
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "agent.cpu_architecture_unavailable"


def test_frontend_region_list_mirrors_the_backend():
    src = (ROOT / "frontend/src/lib/runtime-config.ts").read_text(encoding="utf-8")
    block = src[src.index("export const X86_REGIONS"):]
    block = block[:block.index("];")]
    assert set(re.findall(r'"([a-z0-9-]+)"', block)) == set(rt.X86_REGIONS)


# ── the build ────────────────────────────────────────────────────────────────


class Builds:
    def __init__(self):
        self.params = None

    def start_build(self, **params):
        self.params = params
        return {"build": {"id": "b:1"}}


def _start(cpu):
    builds = Builds()
    cb.start_image_build(builds, project="p", s3_bucket="b", s3_key="k", region="us-west-2",
                         ecr_registry="r", ecr_repo="repo", image_tag="t",
                         cpu_architecture=cpu)
    env = {e["name"]: e["value"] for e in builds.params["environmentVariablesOverride"]}
    return builds.params, env


def test_x86_builds_override_the_build_environment():
    params, env = _start("X86_64")
    assert params["environmentTypeOverride"] == "LINUX_CONTAINER"
    assert "x86_64" in params["imageOverride"]
    assert env["DOCKER_PLATFORM"] == "linux/amd64"


def test_arm64_builds_keep_the_project_environment():
    params, env = _start("ARM64")
    assert "environmentTypeOverride" not in params and "imageOverride" not in params
    assert env["DOCKER_PLATFORM"] == "linux/arm64"


def test_buildspec_and_bridge_dockerfiles_follow_docker_platform():
    buildspec = (ROOT / "backend/app/templates/claude_sdk_agent/buildspec.yml").read_text()
    assert "--platform ${DOCKER_PLATFORM:-linux/arm64}" in buildspec
    for base in ("node", "python"):
        dockerfile = (ROOT / f"samples/mcp_stdio_bridge/Dockerfile.{base}").read_text()
        assert "FROM --platform=linux/arm64" not in dockerfile


# ── a brought image ──────────────────────────────────────────────────────────


class Ecr:
    def __init__(self, manifest, media, *, deny=False):
        self.manifest, self.media, self.deny = manifest, media, deny

    def batch_get_image(self, **params):
        assert params["acceptedMediaTypes"] == ecr.MANIFEST_MEDIA_TYPES
        if self.deny:
            raise client_error("AccessDeniedException", "no", "BatchGetImage")
        return {"images": [{"imageManifest": json.dumps(self.manifest),
                            "imageManifestMediaType": self.media}]}

    def get_download_url_for_layer(self, **params):
        assert params["layerDigest"] == "sha256:cfg"
        return {"downloadUrl": "https://example.invalid/cfg"}


SINGLE = {"schemaVersion": 2, "config": {"digest": "sha256:cfg"}}
INDEX = {"schemaVersion": 2, "manifests": [
    {"platform": {"os": "linux", "architecture": "amd64"}},
    {"platform": {"os": "linux", "architecture": "arm64"}},
    {"platform": {"os": "unknown", "architecture": "unknown"}},  # an attestation
]}
DOCKER_V2 = "application/vnd.docker.distribution.manifest.v2+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"


def test_image_platforms_reads_an_index_and_a_single_image_config():
    assert ecr.image_platforms(Ecr(INDEX, OCI_INDEX), "repo", {"imageTag": "t"}) == {
        "linux/amd64", "linux/arm64"}
    single = ecr.image_platforms(Ecr(SINGLE, DOCKER_V2), "repo", {"imageTag": "t"},
                                 fetch=lambda url: {"os": "linux", "architecture": "amd64"})
    assert single == {"linux/amd64"}
    assert ecr.cpu_architectures(single) == ["X86_64"]


def test_image_platforms_unreadable_on_any_read_failure():
    with pytest.raises(ecr.ImagePlatformUnreadable, match="AccessDenied"):
        ecr.image_platforms(Ecr(SINGLE, DOCKER_V2, deny=True), "repo", {"imageTag": "t"})
    with pytest.raises(ecr.ImagePlatformUnreadable):
        ecr.image_platforms(Ecr(SINGLE, DOCKER_V2), "repo", {"imageTag": "t"},
                            fetch=lambda url: {})


def test_check_image_architecture_blocks_a_mismatch_and_warns_when_unreadable(monkeypatch):
    ws, image = ws_ctx({}), resolved_image(IMAGE)
    monkeypatch.setattr(ecr, "_fetch_config", lambda url: {"os": "linux", "architecture": "arm64"})
    arm_only = Ecr(SINGLE, DOCKER_V2)
    report = byoc.image_architecture_report(ws, image, ecr_client=arm_only)
    assert report["cpu_architectures"] == ["ARM64"]
    assert byoc.check_image_architecture(ws, image, "ARM64", ecr_client=arm_only)["readable"]
    with pytest.raises(AppError) as exc:
        byoc.check_image_architecture(ws, image, "X86_64", ecr_client=arm_only)
    assert exc.value.code == "byoc.image_architecture_mismatch"
    assert exc.value.status_code == 409
    logs = []
    report = byoc.check_image_architecture(ws, image, "X86_64", logs.append,
                                           ecr_client=Ecr(SINGLE, DOCKER_V2, deny=True))
    assert report["readable"] is False
    assert "linux/amd64" in logs[0]


def test_image_platforms_route(client, monkeypatch):
    from app.services import agent_images

    monkeypatch.setattr(agent_images, "check", lambda db, ws, uri: resolved_image(uri))
    monkeypatch.setattr(byoc, "image_architecture_report", lambda ws, image: {
        "readable": True, "platforms": ["linux/amd64"], "cpu_architectures": ["X86_64"],
        "error": None})
    res = client.get("/api/agents/byoc/image-platforms", params={"image_uri": IMAGE})
    assert res.status_code == 200, res.text
    assert res.json()["cpu_architectures"] == ["X86_64"]

    monkeypatch.undo()
    res = client.get("/api/agents/byoc/image-platforms", params={"image_uri": "nginx"})
    assert res.status_code == 200
    body = res.json()
    assert (body["readable"], body["platforms"], body["cpu_architectures"]) == (False, [], [])
    assert "'nginx' is not a private ECR image" in body["error"]


# ── promotion ────────────────────────────────────────────────────────────────


def test_promotion_refuses_an_unoffered_region_and_a_different_target(monkeypatch):
    from app.services import promotion

    bundle = SimpleNamespace(method="byoc", agent_name="a1",
                             spec=AgentSpec(**spec_input("byoc", runtime_config=X86)).model_dump())
    target = SimpleNamespace(id="ws2", region="me-central-1")
    with pytest.raises(AppError) as exc:
        promotion.assert_cpu_architecture_fits(None, bundle, target)
    assert exc.value.code == "promotion.cpu_architecture_unavailable"

    target = SimpleNamespace(id="ws2", region="us-west-2")
    holder = SimpleNamespace(resource_id="rt-1", spec={"method": "byoc"})
    monkeypatch.setattr(promotion, "target_holder", lambda *a: (holder, False))
    with pytest.raises(AppError) as exc:
        promotion.assert_cpu_architecture_fits(None, bundle, target)
    assert exc.value.code == "promotion.cpu_architecture_immutable"
    holder.spec = deepcopy(bundle.spec)
    promotion.assert_cpu_architecture_fits(None, bundle, target)
    monkeypatch.setattr(promotion, "target_holder", lambda *a: (None, False))
    promotion.assert_cpu_architecture_fits(None, bundle, target)
