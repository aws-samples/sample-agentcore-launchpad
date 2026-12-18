"""Where the steward may act: an active scope plus the operator's plugin install.

``resolve_*`` return ``None`` (or raise for a gateway that does not qualify) whenever
anything is missing, so a console without the plugin behaves exactly as before.
``availability`` says, without an AWS call, whether this account and Region can use the
Greenlight preview at all.
"""

from __future__ import annotations

import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import DATA_DIR, get_settings
from app.core.errors import AppError
from app.system_agents.presets import GREENLIGHT_STEWARD_MODEL_ID

from . import scopes
from .scopes import GreenlightScope

# The preset's catalogue default (GPT-6.1 Sol); ``StewardConfig.model_id`` overrides it.
DEFAULT_MODEL_ID = GREENLIGHT_STEWARD_MODEL_ID
# The one AWS profile the plugin signs with (it signs only with a named profile). It
# exists only in the config file ``runner`` writes for its own subprocesses.
PROFILE = "launchpad-greenlight"
STATE_ROOT = DATA_DIR / "greenlight-steward"
# AWS Greenlight for Agents is a preview: the Regions an operator may use it in unless
# ``regions`` says otherwise (the plugin itself knows more launch Regions; the service
# answers only where the preview is open).
PREVIEW_REGIONS: tuple[str, ...] = ("us-east-1",)


class StewardConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    plugin_dir: str = Field(min_length=1, max_length=1024)
    dogwood: str = Field(default="", max_length=1024)
    uv: str = Field(default="", max_length=1024)
    model_id: str = Field(default=DEFAULT_MODEL_ID, pattern=r"^[a-z0-9.:-]{3,128}$")
    # results location (else the workspace artifacts bucket under greenlight/<scope>/)
    results_bucket: str = Field(default="", pattern=r"^$|^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    results_prefix: str = Field(
        default="", max_length=200, pattern=r"^$|^[A-Za-z0-9!_.*'(){}/-]+$"
    )
    # the preview's Regions, and (optional) the accounts known to be allowlisted
    regions: list[str] = Field(default_factory=lambda: list(PREVIEW_REGIONS), max_length=40)
    accounts: list[str] | None = Field(default=None, max_length=1000)


@dataclass(frozen=True)
class Steward:
    scope: GreenlightScope
    config: StewardConfig
    workspace_id: str = "default"

    @property
    def plugin_dir(self) -> Path:
        return Path(self.config.plugin_dir)

    @property
    def model_id(self) -> str:
        return self.config.model_id

    @property
    def region(self) -> str:
        return self.scope.region

    @property
    def account(self) -> str:
        return self.scope.account

    @property
    def results_bucket(self) -> str:
        return self.scope.results_bucket

    @property
    def results_prefix(self) -> str:
        """Greenlight writes ``<prefix>simulations/*`` here, through FAS, as the caller."""
        return self.scope.results_prefix

    @property
    def project_dir(self) -> Path:
        """The plugin's project folder (it keeps its state under ``.greenlight``)."""
        return STATE_ROOT / f"{self.account}-{self.region}-{self.scope.key}"

    @property
    def gateway_arn(self) -> str:
        return self.scope.gateway_arn

    @property
    def engine_arn(self) -> str:
        return self.scope.engine_arn

    @property
    def dashboard(self) -> str:
        return self.scope.dashboard

    def facts(self) -> dict[str, str]:
        return self.scope.facts(PROFILE)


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
    """Whether this console offers Greenlight at all: the operator named a plugin."""
    cfg = config()
    return bool(cfg and plugin_ready(cfg))


# Greenlight answers only allowlisted accounts, and there is no API that says whether an
# account is one. The first Greenlight call the plugin makes for an account that is not
# is refused; ``record_access`` keeps that verdict (per process) so every later request
# says so before it starts, instead of failing again.
_ACCESS: dict[tuple[str, str], str] = {}
_ACCESS_LOCK = threading.Lock()


def record_access(account: str, region: str, verdict: str) -> None:
    with _ACCESS_LOCK:
        _ACCESS[(account, region)] = verdict


def reset_access_for_tests() -> None:
    with _ACCESS_LOCK:
        _ACCESS.clear()


def availability(
    account: str, region: str, cfg: StewardConfig | None = None
) -> dict[str, Any]:
    """Whether this account and Region can use the Greenlight preview — no AWS call.

    ``region_supported`` from ``regions``; ``account_allowlisted`` from the operator's
    ``accounts`` list (``None`` = not stated); ``access`` from the last Greenlight call
    (``unknown`` until one ran, ``denied`` once one was refused as not allowlisted)."""
    cfg = cfg or config()
    regions = tuple(cfg.regions) if cfg else PREVIEW_REGIONS
    listed = None if not cfg or cfg.accounts is None else account in cfg.accounts
    with _ACCESS_LOCK:
        access = _ACCESS.get((account, region), "unknown")
    usable = region in regions and listed is not False and access != "denied"
    return {
        "region": region,
        "regions": list(regions),
        "region_supported": region in regions,
        "account": account,
        "account_allowlisted": listed,
        "access": access,
        "usable": usable,
    }


def require_usable(account: str, region: str, cfg: StewardConfig) -> None:
    info = availability(account, region, cfg)
    if info["usable"]:
        return
    if not info["region_supported"]:
        message = (f"AWS Greenlight for Agents (preview) is not available in {region}; "
                   f"it runs in {', '.join(info['regions'])}.")
    elif info["account_allowlisted"] is False:
        message = f"Account {account} is not on this console's Greenlight preview allowlist."
    else:
        message = (f"Greenlight refused account {account} (only allowlisted accounts may "
                   "call the preview).")
    raise AppError("greenlight_steward.preview_unavailable", message,
                   {"availability": info}, status_code=409)


def _steward(scope: GreenlightScope | None, cfg: StewardConfig, ws: Any) -> Steward | None:
    return Steward(scope=scope, config=cfg, workspace_id=ws.id) if scope else None


def resolve(ws, project: str | None) -> Steward | None:
    """The refund lab's steward for this project (``None`` outside the lab)."""
    cfg = config()
    if cfg is None or not plugin_ready(cfg):
        return None
    return _steward(scopes.refund_lab_scope(ws, project, cfg), cfg, ws)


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


def require_enabled() -> StewardConfig:
    cfg = config()
    if cfg is None or not plugin_ready(cfg):
        raise AppError(
            "greenlight_steward.unavailable",
            "Greenlight is off on this console: the operator has not installed the AWS "
            "Greenlight for Agents plugin.",
            status_code=404,
        )
    return cfg


def resolve_gateway(ws, gateway_id: str, control: Any) -> Steward:
    """A managed gateway with a policy engine, in this workspace (live AgentCore read)."""
    cfg = require_enabled()
    return Steward(scope=scopes.gateway_scope(ws, gateway_id, cfg, control), config=cfg,
                   workspace_id=ws.id)


def resolve_scope(
    ws, project: str | None, kind: str, ref: str, control: Any = None
) -> Steward:
    """The steward for a stored conversation scope, re-read now."""
    if kind == "refund_lab":
        return require(ws, project)
    if kind == "gateway":
        if control is None:
            from app.services.agentcore.client import control_client

            control = control_client(ws)
        return resolve_gateway(ws, ref, control)
    raise AppError("greenlight_steward.unavailable", f"unknown scope {kind}", status_code=404)
