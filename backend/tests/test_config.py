import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

import app.core.config as config_mod
from app.core.config import Settings, load_yaml_config


def test_defaults(tmp_path, monkeypatch):
    monkeypatch.setattr(config_mod, "CONFIG_FILE", tmp_path / "missing.yaml")
    for name in (
        "LAUNCHPAD_REGION",
        "LAUNCHPAD_AUTH_USERNAME",
        "LAUNCHPAD_AUTH_PASSWORD",
        "LAUNCHPAD_AUTH_COOKIE_SECURE",
        "LAUNCHPAD_AGENTCORE_READ_TIMEOUT_S",
        "LAUNCHPAD_EVAL_MAX_CONCURRENT_RUNS",
    ):
        monkeypatch.delenv(name, raising=False)
    s = Settings()
    assert s.region == "us-west-2"
    assert s.database_url.startswith("sqlite:///")
    assert s.app_name == "AgentCore Launchpad"
    assert s.auth_username == "admin"
    assert s.auth_password is None
    assert s.auth_cookie_secure is False
    assert s.agentcore_read_timeout_s == 1000
    assert s.eval_max_concurrent_runs == 5


@pytest.mark.parametrize("limit", [1, 3, 5])
def test_eval_concurrency_from_environment(monkeypatch, limit):
    monkeypatch.setenv("LAUNCHPAD_EVAL_MAX_CONCURRENT_RUNS", str(limit))
    assert Settings().eval_max_concurrent_runs == limit


@pytest.mark.parametrize("limit", [0, 6])
def test_eval_concurrency_rejects_out_of_range(monkeypatch, limit):
    monkeypatch.setenv("LAUNCHPAD_EVAL_MAX_CONCURRENT_RUNS", str(limit))
    with pytest.raises(ValidationError, match="eval_max_concurrent_runs"):
        Settings()


def test_yaml_source_feeds_settings(tmp_path, monkeypatch):
    cfg = tmp_path / "launchpad.yaml"
    cfg.write_text("region: eu-central-1\naccount_id: '123456789012'\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    s = Settings()
    assert s.region == "eu-central-1"
    assert s.account_id == "123456789012"


def test_missing_yaml_is_empty(tmp_path):
    assert load_yaml_config(tmp_path / "nope.yaml") == {}


def test_env_overrides_yaml(tmp_path, monkeypatch):
    cfg = tmp_path / "launchpad.yaml"
    cfg.write_text("region: eu-central-1\n", encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    monkeypatch.setenv("LAUNCHPAD_REGION", "ap-southeast-1")
    assert Settings().region == "ap-southeast-1"


def test_auth_settings_from_environment(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", "operator")
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", "s3cret-pass")
    monkeypatch.setenv("LAUNCHPAD_AUTH_COOKIE_SECURE", "true")
    settings = Settings()
    assert settings.auth_username == "operator"
    assert settings.auth_password is not None
    assert settings.auth_password.get_secret_value() == "s3cret-pass"
    assert settings.auth_cookie_secure is True


def test_agentcore_read_timeout_from_environment(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AGENTCORE_READ_TIMEOUT_S", "1200")
    assert Settings().agentcore_read_timeout_s == 1200


def test_test_bootstrap_does_not_inherit_host_yaml_or_cached_settings(tmp_path):
    host = tmp_path / "host-launchpad.yaml"
    content = ("region: us-east-1\nskill_lab_max_concurrent_jobs: 3\n"
               "model_prices_refresh_hours: 1\n"
               "resources:\n  artifacts_bucket: host-production-bucket\n")
    host.write_text(content)
    script = """
import sys
from pathlib import Path
from app.core import config

host = Path(sys.argv[1])
config.CONFIG_FILE = host
assert config.get_settings().region == "us-east-1"
assert config.get_settings().skill_lab_max_concurrent_jobs == 3

import tests.conftest
from app.core.db import engine

assert config.CONFIG_FILE != host
assert config.get_settings().region == "us-west-2"
assert config.get_settings().skill_lab_max_concurrent_jobs == 1
assert config.get_settings().resources["artifacts_bucket"] == "launchpad-artifacts-test"
from app.services.model_prices import start_auto_refresh
assert config.get_settings().model_prices_refresh_hours == 0
assert start_auto_refresh() is None
assert str(engine.url) == config.get_settings().database_url
assert "launchpad-test-" in str(engine.url)
"""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LAUNCHPAD_") and key not in ("AWS_REGION", "AWS_DEFAULT_REGION")}
    result = subprocess.run(
        [sys.executable, "-c", script, str(host)],
        cwd=Path(__file__).resolve().parents[1],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert host.read_text() == content


# ── settings of removed features (config.RETIRED_SETTINGS) ──────────────────

# What a host that ran the Studio sandbox may still carry — `studio_exec_backend: docker`
# is known to exist — plus values the removed fields would have refused.
RETIRED_YAML = """\
region: us-east-1
studio_exec_backend: docker
studio_exec_docker_image: secret-registry.example/exec:latest
studio_exec_docker_network: launchpad-exec
studio_exec_user: launchpad-exec
studio_exec_forward_aws_credentials: false
studio_exec_memory_mb: -1
studio_exec_max_processes: many
studio_local_exec_enabled: true
studio_ai_fix_enabled: true
codegen_model: global.anthropic.claude-secret
container_cli: finch
execute_timeout_s: 300
"""


def test_retired_settings_are_ignored_whatever_their_value(tmp_path, monkeypatch):
    cfg = tmp_path / "launchpad.yaml"
    cfg.write_text(RETIRED_YAML)
    monkeypatch.setattr(config_mod, "CONFIG_FILE", cfg)
    monkeypatch.setenv("LAUNCHPAD_STUDIO_EXEC_BACKEND", "podman")  # never was a valid value
    monkeypatch.setenv("LAUNCHPAD_CODEGEN_TIMEOUT_S", "not-a-number")
    settings = Settings()
    assert settings.region == "us-east-1"  # the rest of the file still applies
    assert not config_mod.RETIRED_SETTINGS & set(Settings.model_fields)
    for name in config_mod.RETIRED_SETTINGS:
        assert not hasattr(settings, name), name
    in_use = config_mod.retired_settings_in_use()
    assert "studio_exec_backend" in in_use and "container_cli" in in_use
    assert "LAUNCHPAD_STUDIO_EXEC_BACKEND" in in_use
    assert "LAUNCHPAD_CODEGEN_TIMEOUT_S" in in_use
    assert "region" not in in_use
    # the environment variable still serves scripts/local_container_smoke.sh
    monkeypatch.setenv("LAUNCHPAD_CONTAINER_CLI", "finch")
    assert "LAUNCHPAD_CONTAINER_CLI" not in config_mod.retired_settings_in_use()


def test_no_retired_setting_no_warning(caplog):
    from app.main import _warn_retired_settings

    assert config_mod.retired_settings_in_use() == []
    assert _warn_retired_settings() is False
    assert caplog.records == []


def test_a_host_with_retired_settings_boots_with_one_warning(tmp_path):
    """The real import path (`uvicorn app.main:app`) in a fresh process, with the old
    YAML file and an old environment: the app is built, serves, and warns once by name."""
    host = tmp_path / "launchpad.yaml"
    host.write_text(RETIRED_YAML)
    script = """
import logging, sys
from pathlib import Path
from app.core import config

config.CONFIG_FILE = Path(sys.argv[1])
logging.basicConfig(level=logging.WARNING, stream=sys.stdout, format="LOG %(message)s")
from fastapi.testclient import TestClient
from app.main import app  # the module-level app uvicorn serves: exactly one boot

with TestClient(app) as client:
    assert client.get("/api/health").json()["region"] == "us-east-1"
"""
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("LAUNCHPAD_", "AWS_"))}
    env |= {
        "LAUNCHPAD_DATABASE_URL": f"sqlite:///{tmp_path / 'boot.db'}",
        "LAUNCHPAD_MODEL_PRICES_REFRESH_HOURS": "0",
        "LAUNCHPAD_CODING_WATCHER_ENABLED": "false",
        "LAUNCHPAD_STUDIO_EXEC_BACKEND": "docker",
        "LAUNCHPAD_STUDIO_EXEC_CPU_SECONDS": "0",
        "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_EC2_METADATA_DISABLED": "true",
    }
    result = subprocess.run(
        [sys.executable, "-c", script, str(host)],
        cwd=Path(__file__).resolve().parents[1],
        env=env, capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    warnings = [line for line in result.stdout.splitlines() if "removed features" in line]
    assert len(warnings) == 1, result.stdout
    assert "studio_exec_backend" in warnings[0]
    assert "LAUNCHPAD_STUDIO_EXEC_CPU_SECONDS" in warnings[0]
    # names only: a value may be a private registry or a model id
    assert "secret" not in result.stdout + result.stderr
