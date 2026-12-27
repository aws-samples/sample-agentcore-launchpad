"""studio_ai_fix_enabled: Studio AI Fix is off unless the operator turns it on.

Off, the stream route refuses with 403 studio.ai_fix.disabled before anything is
written, read or spawned, and the status route answers without probing the backend.
"""

import subprocess

import pytest

from app.codegen import service
from app.core.config import Settings, get_settings

PAYLOAD = {"code": "print(1)", "error": "boom", "flow_data": {"nodes": [], "edges": []}}


@pytest.fixture
def touched(monkeypatch):
    """What a request reached: the coding backend, the fix workspace, a child process.

    asyncio starts its children through ``subprocess.Popen`` too, so one stand-in sees
    every spawn; it refuses, so nothing runs even when the feature is on."""
    seen: list[str] = []

    def spy(name, real):
        def call(*args, **kwargs):
            seen.append(name)
            return real(*args, **kwargs)
        return call

    def refuse_spawn(self, *args, **kwargs):
        seen.append("process")
        raise OSError("no child process in this test")

    # present, so the backend's availability probe passes without AWS
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test")
    monkeypatch.setattr("app.codegen.backends.claude_sdk.shutil.which", lambda name: name)
    monkeypatch.setattr(service.registry, "get_backend",
                        spy("backend", service.registry.get_backend))
    monkeypatch.setattr(service, "build_fix_workspace",
                        spy("workspace", service.build_fix_workspace))
    monkeypatch.setattr(subprocess.Popen, "__init__", refuse_spawn)
    return seen


def test_off_by_default():
    assert Settings.model_fields["studio_ai_fix_enabled"].default is False


def test_the_stream_is_refused_and_starts_nothing(client, touched):
    res = client.post("/api/fix-code/stream", json=PAYLOAD)
    assert res.status_code == 403, res.text
    assert res.json()["code"] == "studio.ai_fix.disabled"
    assert touched == []


def test_the_status_says_disabled_without_probing(client, touched):
    res = client.get("/api/generate-code/status")
    assert res.status_code == 200
    status = res.json()
    assert status["available"] is False and status["disabled"] is True
    assert "studio_ai_fix_enabled" in status["reason"]
    assert touched == []


def test_turned_on_the_same_requests_reach_the_backend(client, touched, monkeypatch):
    """The control: the stand-ins above do see a request that is let through."""
    monkeypatch.setattr(get_settings(), "studio_ai_fix_enabled", True)
    status = client.get("/api/generate-code/status").json()
    assert status["available"] is True and not status.get("disabled")
    res = client.post("/api/fix-code/stream", json=PAYLOAD)
    assert res.status_code == 200, res.text
    assert "event: end" in res.text
    assert touched[:3] == ["backend", "backend", "workspace"] and "process" in touched
