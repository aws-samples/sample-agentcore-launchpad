"""Where the steward may act: the refund lab binding plus the operator's plugin install.

Pure apart from reading settings and the plugin folder's presence. ``resolve`` returns
``None`` whenever anything is missing, so a console without the lab, or with the lab
but without the plugin, behaves exactly as before.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import DATA_DIR, get_settings
from app.core.errors import AppError
from app.services import refund_workshop
from app.services.refund_workshop import Lab

# GPT-6.2 Sol's global cross-Region inference profile (Bedrock model card
# model-card-openai-gpt-6-2-sol, read 2026-12-18): Converse on bedrock-runtime in
# us-east-1 and us-west-2; the bare id is inference-profile-only on bedrock-runtime.
DEFAULT_MODEL_ID = "global.openai.gpt-6.2-sol"
# The one AWS profile the plugin signs with (it signs only with a named profile). It
# exists only in the config file ``runner`` writes for its own subprocesses.
PROFILE = "launchpad-greenlight"
STATE_ROOT = DATA_DIR / "greenlight-steward"


class StewardConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    plugin_dir: str = Field(min_length=1, max_length=1024)
    dogwood: str = Field(default="", max_length=1024)
    uv: str = Field(default="", max_length=1024)
    model_id: str = Field(default=DEFAULT_MODEL_ID, pattern=r"^[a-z0-9.:-]{3,128}$")


@dataclass(frozen=True)
class Steward:
    lab: Lab
    config: StewardConfig
    results_bucket: str

    @property
    def plugin_dir(self) -> Path:
        return Path(self.config.plugin_dir)

    @property
    def model_id(self) -> str:
        return self.config.model_id

    @property
    def region(self) -> str:
        return self.lab.region

    @property
    def results_prefix(self) -> str:
        """Greenlight writes ``<prefix>simulations/*`` here, through FAS, as the caller."""
        return f"greenlight/{self.lab.prefix}/"

    @property
    def project_dir(self) -> Path:
        """The plugin's project folder (it keeps its state under ``.greenlight``)."""
        return STATE_ROOT / f"{self.lab.account_id}-{self.lab.region}-{self.lab.prefix}"

    @property
    def gateway_arn(self) -> str:
        return f"{self.lab.base}:gateway/{self.lab.gateway_id}"

    @property
    def engine_arn(self) -> str:
        return f"{self.lab.base}:policy-engine/{self.lab.engine_id}"

    @property
    def dashboard(self) -> str:
        """The dashboard the plugin's Enforce writes (``PolicyBuilder-<gateway id>``)."""
        return f"PolicyBuilder-{self.lab.gateway_id}"

    @property
    def runtime_prefix(self) -> str:
        """The lab agent's AgentCore Runtime name prefix (runtime names take no hyphen)."""
        return self.lab.prefix.replace("-", "_") + "_"

    def facts(self) -> dict[str, str]:
        """The fixed values the model is told and the command checks hold it to."""
        return {
            "profile": PROFILE,
            "region": self.region,
            "account": self.lab.account_id,
            "gateway_id": self.lab.gateway_id,
            "gateway_arn": self.gateway_arn,
            "policy_engine_arn": self.engine_arn,
            "dashboard": self.dashboard,
            "results_bucket": self.results_bucket,
            "results_key_prefix": self.results_prefix,
            "project_dir": "<project>",
        }


def config() -> StewardConfig | None:
    raw = get_settings().greenlight_steward
    if not raw:
        return None
    try:
        return StewardConfig.model_validate(raw)
    except ValidationError:
        return None


def plugin_ready(cfg: StewardConfig) -> bool:
    root = Path(cfg.plugin_dir)
    return (
        root.is_absolute()
        and (root / "SKILL.md").is_file()
        and (root / "scripts" / "run").is_file()
    )


def uv_path(cfg: StewardConfig) -> str | None:
    if cfg.uv:
        return cfg.uv if Path(cfg.uv).is_absolute() and Path(cfg.uv).is_file() else None
    return shutil.which("uv")


def enabled() -> bool:
    """Whether this console offers the steward at all (lab binding aside)."""
    cfg = config()
    return bool(cfg and get_settings().refund_workshop and plugin_ready(cfg))


def resolve(ws, project: str | None) -> Steward | None:
    cfg = config()
    if cfg is None or not plugin_ready(cfg) or ws.id != "default":
        return None
    lab = refund_workshop.configured(ws.account_id, ws.region, project)
    if lab is None:
        return None
    bucket = (ws.resources or {}).get("artifacts_bucket")
    if not isinstance(bucket, str) or not refund_workshop.artifacts_ok(lab, bucket):
        return None
    return Steward(lab=lab, config=cfg, results_bucket=bucket)


def require(ws, project: str | None) -> Steward:
    steward = resolve(ws, project)
    if steward is None:
        raise AppError(
            "greenlight_steward.unavailable",
            "The Greenlight steward is available only in the refund lab project, once the "
            "operator has installed the AWS Greenlight for Agents plugin.",
            status_code=404,
        )
    return steward
