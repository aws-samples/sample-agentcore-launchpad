"""Where the steward may act: an active scope plus the operator's plugin install.

``resolve_*`` return ``None`` (or raise for a gateway that does not qualify) whenever
anything is missing, so a console without the plugin behaves exactly as before.
``availability`` says, without an AWS call, whether this account and Region can use the
Greenlight preview at all.
"""

from __future__ import annotations

import hashlib
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.config import DATA_DIR, get_settings
from app.core.errors import AppError
from app.system_agents.presets import GREENLIGHT_STEWARD_MODEL_ID

from . import scopes
from .scopes import GreenlightScope

# The preset's catalogue default (GPT-6.1 Sol). ``StewardConfig.model_id`` wins, then the
# ``greenlight_steward_model_id`` role (``model_id()``).
DEFAULT_MODEL_ID = GREENLIGHT_STEWARD_MODEL_ID
# The one AWS profile the plugin signs with (it signs only with a named profile). It
# exists only in the config file ``runner`` writes for its own subprocesses.
PROFILE = "launchpad-greenlight"
STATE_ROOT = DATA_DIR / "greenlight-steward"
# AWS Greenlight for Agents is a preview: the Regions an operator may use it in unless
# ``regions`` says otherwise (the plugin itself knows more launch Regions; the service
# answers only where the preview is open).
PREVIEW_REGIONS: tuple[str, ...] = ("us-east-1",)
# The plugin release the command gate (``commands.ACTIONS``) was written and reviewed
# for: its ``VERSION`` and the sha256 of its ``scripts/`` tree (``scripts_digest``).
# Another release is refused unless the operator sets ``allow_unverified_plugin``.
PLUGIN_VERSION = "0.2.2"
PLUGIN_SCRIPTS_SHA256 = "46e0753f0d0a2aac6b1df9f12a527c0f912fac3a17431bafd0310d9b2d707644"


class IsolationConfig(BaseModel):
    """Run the plugin isolated (``isolation``); its presence turns isolation on."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    # the dedicated plugin role, assumed with a per-conversation session policy
    role_arn: str = Field(pattern=r"^arn:aws[a-z-]*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$")
    # the root-owned copy of host/launcher.py (scripts/greenlight_isolation.py install)
    launcher: str = Field(default="/usr/local/libexec/launchpad-greenlight/launcher",
                          min_length=1, max_length=1024)
    # the socket its service listens on (launchpad-greenlight.socket)
    socket: str = Field(default="/run/launchpad-greenlight/launcher.sock",
                        min_length=1, max_length=100)


class StewardConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    plugin_dir: str = Field(min_length=1, max_length=1024)
    dogwood: str = Field(default="", max_length=1024)
    uv: str = Field(default="", max_length=1024)
    # "" = the greenlight_steward_model_id role (``model_id()``)
    model_id: str = Field(default="", pattern=r"^$|^[a-z0-9.:-]{3,128}$")
    # results location (else the workspace artifacts bucket under greenlight/<scope>/)
    results_bucket: str = Field(default="", pattern=r"^$|^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    results_prefix: str = Field(
        default="", max_length=200, pattern=r"^$|^[A-Za-z0-9!_.*'(){}/-]+$"
    )
    # the preview's Regions, and (optional) the accounts known to be allowlisted
    regions: list[str] = Field(default_factory=lambda: list(PREVIEW_REGIONS), max_length=40)
    accounts: list[str] | None = Field(default=None, max_length=1000)
    # run a plugin release other than PLUGIN_VERSION (the page warns while it is set)
    allow_unverified_plugin: bool = False
    # opt-in: the plugin in an OS sandbox with narrowed credentials (``isolation``).
    # Absent: the plugin runs as the backend's user with the console's identity
    isolation: IsolationConfig | None = None
    # opt-in: only administrators use the steward (open, turns, history, confirm)
    admin_only: bool = False
    # opt-in, with ``admin_only`` only: members read the steward's page (history,
    # transcripts, changes) and operate nothing; everywhere else stays hidden
    members_read: bool = False

    @model_validator(mode="before")
    @classmethod
    def _no_null_isolation(cls, data: Any) -> Any:
        # an emptied block (``isolation:`` in YAML) must not silently run unisolated
        if isinstance(data, dict) and "isolation" in data and data["isolation"] is None:
            raise ValueError("isolation is set but empty; give role_arn or remove the key")
        return data

    @model_validator(mode="after")
    def _members_read_needs_admin_only(self) -> StewardConfig:
        if self.members_read and not self.admin_only:
            raise ValueError("members_read: true needs admin_only: true")
        return self


@dataclass(frozen=True)
class Steward:
    scope: GreenlightScope
    config: StewardConfig
    workspace_id: str = "default"
    # the conversation owner's principal: each owner has their own project folder per
    # scope, so one member's actions never change another's pending change
    owner: str = ""

    @property
    def plugin_dir(self) -> Path:
        return Path(self.config.plugin_dir)

    @property
    def model_id(self) -> str:
        return self.config.model_id or model_id()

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
    def _folder(self) -> str:
        owner = hashlib.sha256(self.owner.encode()).hexdigest()[:16] if self.owner else "any"
        return f"{self.account}-{self.region}-{self.scope.key}-{owner}"

    @property
    def project_dir(self) -> Path:
        """The plugin's project folder (it keeps its state under ``.greenlight``): one
        per scope and conversation owner."""
        return STATE_ROOT / "projects" / self._folder

    @property
    def private_dir(self) -> Path:
        """The private AWS config and the credential helper's settings: outside the
        project folder, so no plugin action that reads project files reaches them."""
        return STATE_ROOT / "private" / self._folder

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


def model_id(cfg: StewardConfig | None = None) -> str:
    """The steward's model: the plugin setting's ``model_id``, else the
    ``greenlight_steward_model_id`` role, else the preset's catalogue default."""
    cfg = cfg if cfg is not None else config()
    return ((cfg.model_id if cfg else "")
            or get_settings().greenlight_steward_model_id.strip() or DEFAULT_MODEL_ID)


def config() -> StewardConfig | None:
    raw = get_settings().greenlight_steward
    if not raw:
        return None
    try:
        return StewardConfig.model_validate(raw)
    except ValidationError:
        return None


def scripts_digest(root: Path) -> str:
    """sha256 over the plugin's ``scripts/`` tree: each file's path (relative, POSIX)
    and the sha256 of its bytes, in path order; byte-code caches are skipped."""
    base = root / "scripts"
    h = hashlib.sha256()
    for path in sorted(base.rglob("*"), key=lambda p: p.relative_to(base).as_posix()):
        rel = path.relative_to(base)
        if "__pycache__" in rel.parts or path.suffix == ".pyc" or not path.is_file():
            continue
        h.update(rel.as_posix().encode() + b"\0" + hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


_PLUGIN_CHECKS: dict[tuple[str, float], dict[str, Any]] = {}


def plugin_check(cfg: StewardConfig) -> dict[str, Any]:
    """Whether the operator's plugin folder is the reviewed release: ``{installed,
    version, verified, usable, reason}``. ``usable`` is False for a missing folder, and
    for an unreviewed release unless ``allow_unverified_plugin`` is set."""
    root = Path(cfg.plugin_dir)
    installed = (
        root.is_absolute()
        and (root / "SKILL.md").is_file()
        and (root / "scripts" / "run").is_file()
    )
    if not installed:
        return {"installed": False, "version": None, "verified": False, "usable": False,
                "reason": "missing"}
    try:
        version = (root / "VERSION").read_text(encoding="utf-8").strip()[:40]
        stamp = (root / "VERSION").stat().st_mtime + (root / "scripts").stat().st_mtime
    except OSError:
        version, stamp = "", 0.0
    key = (str(root), stamp)
    if key not in _PLUGIN_CHECKS:
        try:
            digest = scripts_digest(root)
        except OSError:
            digest = ""
        verified = version == PLUGIN_VERSION and digest == PLUGIN_SCRIPTS_SHA256
        reason = None if verified else (
            "version" if version != PLUGIN_VERSION else "scripts_changed")
        _PLUGIN_CHECKS[key] = {"version": version or None, "verified": verified,
                               "reason": reason}
    out = dict(_PLUGIN_CHECKS[key])
    out["installed"] = True
    out["usable"] = out["verified"] or cfg.allow_unverified_plugin
    return out


def plugin_ready(cfg: StewardConfig) -> bool:
    return plugin_check(cfg)["usable"]


def uv_path(cfg: StewardConfig) -> str | None:
    if cfg.uv:
        return cfg.uv if Path(cfg.uv).is_absolute() and Path(cfg.uv).is_file() else None
    return shutil.which("uv")


def enabled() -> bool:
    """Whether this console offers Greenlight at all: the operator named a plugin
    folder (whether its release is the reviewed one is ``plugin_check``'s answer)."""
    cfg = config()
    return bool(cfg and plugin_check(cfg)["installed"])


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
    if cfg is None or not plugin_check(cfg)["installed"]:
        raise AppError(
            "greenlight_steward.unavailable",
            "Greenlight is off on this console: the operator has not installed the AWS "
            "Greenlight for Agents plugin.",
            status_code=404,
        )
    check = plugin_check(cfg)
    if not check["usable"]:
        raise AppError(
            "greenlight_steward.plugin_unverified",
            f"The installed AWS Greenlight for Agents plugin ({check['version'] or 'no '
            'VERSION'}) is not the release this console was reviewed for "
            f"({PLUGIN_VERSION}); the operator installs {PLUGIN_VERSION}, or sets "
            "allow_unverified_plugin.",
            {"plugin": check},
            status_code=409,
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
