"""Session/client factory — the only place boto3 clients are constructed.

Every AWS call in the app resolves its credentials and region here, keyed by the
workspace it runs in, so that targeting a second account/region is a matter of
handing down a different context rather than editing call sites. Sessions are
cached per key because a session carries the credential resolver — for a
cross-account workspace, the refreshable assume-role credentials — that must be
shared across threads.
"""

import threading
import time
from typing import TYPE_CHECKING, Any

import boto3
import botocore.session
from botocore.credentials import (
    AssumeRoleCredentialFetcher,
    DeferredRefreshableCredentials,
    _get_client_creator,
)
from botocore.exceptions import ClientError

if TYPE_CHECKING:  # importing it at runtime would be a cycle: workspace imports this
    from app.services.workspace import WorkspaceContext

SessionKey = tuple[str, str, str | None, str | None]

_SESSIONS: dict[SessionKey, boto3.Session] = {}
_CLIENTS: dict[tuple[SessionKey, str, str | None], Any] = {}
_LAST_USED: dict[tuple[SessionKey, str, str | None], float] = {}
_LOCK = threading.Lock()

# A NAT gateway forgets an idle TCP flow after 350 s without resetting it, so the
# next request on a pooled connection hangs for botocore's full read timeout (60 s)
# before the retry opens a new one. A cached client left unused for longer than this
# is rebuilt instead: a new client starts with an empty connection pool.
IDLE_RECYCLE_S = 300.0

# The hub's own credentials are themselves an assumed role, and role chaining caps
# a chained session at one hour regardless of the spoke role's MaxSessionDuration
# — asking for more is rejected. Long jobs survive on refresh, not on duration.
ASSUME_ROLE_DURATION_S = 3600

ASSUME_ROLE_OPERATION = "AssumeRole"
# `AccessDenied` is not a modelled STS exception, so it can only be matched on the
# error code. A wrong ExternalId and a missing trust statement both return it.
_ASSUME_ROLE_DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException"})

# Passing any of these to botocore would silently override the workspace the
# client claims to target — and the cache key would not reflect it either.
FORBIDDEN_CFG = (
    "region_name",
    "aws_access_key_id",
    "aws_secret_access_key",
    "aws_session_token",
)


def get_session(
    account_id: str,
    region: str,
    role_arn: str | None = None,
    external_id: str | None = None,
) -> boto3.Session:
    """Cached session for one (account, region, role) target.

    ``role_arn=None`` means the hub's own ambient credentials; a ``role_arn``
    means the hub assumes that role in the spoke account (``external_id`` is the
    workspace's shared secret with the spoke's trust policy).

    The cache is what makes assumed credentials correct, not just cheap: one
    session per key owns exactly one credentials object, and the refresh lock
    lives on that object. Two sessions for one target would refresh independently
    and neither would serialise the other, so ``reset_cache()`` must not run
    while a job is in flight.
    """
    key: SessionKey = (account_id, region, role_arn, external_id)
    with _LOCK:
        session = _SESSIONS.get(key)
        if session is None:
            session = (
                _assumed_role_session(account_id, region, role_arn, external_id)
                if role_arn
                else boto3.Session(region_name=region)
            )
            _SESSIONS[key] = session
        return session


def _role_session_name(account_id: str, region: str) -> str:
    """What the spoke account's CloudTrail records this hub as.

    The workspace id would read better, but a session is cached per
    (account, region, role) and does not know which workspace asked for it — and
    the UNIQUE(account_id, region) constraint makes this pair name the workspace
    just as precisely. Always within the 64-char / ``[\\w+=,.@-]*`` STS limits.
    """
    return f"launchpad-{account_id}-{region}"


def _assumed_role_session(
    account_id: str, region: str, role_arn: str, external_id: str | None
) -> boto3.Session:
    """A session whose credentials come from ``sts:AssumeRole``, auto-refreshing.

    Refresh matters operationally, so the semantics botocore gives us:

    * no AssumeRole call happens here — the first request that *signs* triggers it;
    * with more than 900 s left, a failed refresh is swallowed and the still-valid
      credentials are served (a transient STS error cannot kill a long job);
    * with less than 600 s left, a failed refresh propagates verbatim, at whatever
      call site happened to be signing — which is why `AssumeRole` failures are
      mapped centrally (`app/core/errors.py`) rather than at one route.

    Two private botocore APIs are used deliberately. ``inner._credentials``: the
    public ``set_credentials`` only takes static keys and cannot install a
    refreshable object; every cross-account recipe assigns this attribute and it
    has been stable across botocore 1.x. ``_get_client_creator``: the fetcher
    builds its STS client with no region of its own, so a plain
    ``session.create_client`` would sign against the *hub's* region — this is the
    helper botocore passes to its own AssumeRoleProvider, and it pins STS to the
    spoke's region (required for opt-in regions).
    """
    hub = botocore.session.get_session()
    source = hub.get_credentials()
    if source is None:
        # The fetcher would keep the None and fail at the first signed request with
        # an AttributeError from inside botocore, naming neither the hub nor the role.
        raise RuntimeError(
            "this backend has no AWS credentials of its own, so it cannot assume "
            f"{role_arn} — a cross-account workspace needs the hub's own role first"
        )
    extra_args: dict[str, Any] = {
        "RoleSessionName": _role_session_name(account_id, region),
        "DurationSeconds": ASSUME_ROLE_DURATION_S,
    }
    if external_id:
        extra_args["ExternalId"] = external_id
    fetcher = AssumeRoleCredentialFetcher(
        client_creator=_get_client_creator(hub, region),
        source_credentials=source,
        role_arn=role_arn,
        extra_args=extra_args,
    )
    inner = botocore.session.Session()
    inner._credentials = DeferredRefreshableCredentials(
        refresh_using=fetcher.fetch_credentials, method="assume-role"
    )
    inner.set_config_variable("region", region)
    return boto3.Session(botocore_session=inner)


def probe_caller_identity(
    account_id: str, region: str, role_arn: str, external_id: str | None
) -> str:
    """The account reached by assuming ``role_arn`` — a one-shot access probe.

    Deliberately **not** `get_session`: the arguments are unverified operator
    input from the registration form, and the cache key includes the ExternalId,
    so probing a mistyped one would park a session in the module cache under a key
    nothing will ever ask for again. A probe's credentials also have no business
    becoming the object that later in-flight work shares a refresh lock with.

    Reuse would nonetheless be *correct*, which is worth recording so nobody
    re-derives it from botocore: a `DeferredRefreshableCredentials` whose first
    fetch raises leaves `_frozen_credentials` None, so `refresh_needed()` stays
    True and the next access re-attempts the AssumeRole for real (the fetcher
    caches successes only). A failed probe cannot poison a key the operator then
    fixes and retries.

    Raises the STS `ClientError` verbatim — `is_assume_role_failure` +
    `assume_role_diagnostic` are what turn it into operator-facing text.
    """
    session = _assumed_role_session(account_id, region, role_arn, external_id)
    with _LOCK:
        # This session is private to the probe, but client construction in this
        # module always happens under the lock; a probe is not the place to make
        # that rule conditional.
        sts = session.client("sts")
    return str(sts.get_caller_identity().get("Account") or "")


def is_assume_role_failure(exc: BaseException) -> bool:
    """True for the ClientError STS raises when the hub cannot assume a spoke role.

    It surfaces wherever a request was being signed — a router, a bootstrap stage,
    a background deploy — not at session construction.
    """
    return isinstance(exc, ClientError) and exc.operation_name == ASSUME_ROLE_OPERATION


def assume_role_diagnostic(exc: ClientError) -> str:
    """Operator-actionable text for a failed AssumeRole.

    AccessDenied has three causes worth naming, because STS reports all three
    identically: the trust policy does not name this hub's role, the ExternalId
    does not match the one the spoke's stack was deployed with, or the hub role
    was recreated (AWS pins a role-ARN principal to the role's unique id, so a
    same-named replacement is a different principal).
    """
    error = exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
    code = str(error.get("Code") or "Unknown")
    message = str(error.get("Message") or "")
    if code in _ASSUME_ROLE_DENIED_CODES:
        cause = (
            "check the spoke role's trust policy (it must name this hub's role), "
            "the workspace's ExternalId (it must match the stack parameter), and "
            "whether either role was recreated"
        )
    else:
        cause = "STS refused the role assumption"
    return f"cannot assume this workspace's role ({code}) — {cause}. {message}".strip()


def client(
    service: str, ctx: "WorkspaceContext", cache_token: str | None = None, **cfg: Any
) -> Any:
    """boto3 client for ``service`` in ``ctx``'s account/region.

    Call sites go through ``WorkspaceContext.client`` rather than here, so that a
    client can never be built without naming the environment it targets.

    ``cfg`` is forwarded to botocore verbatim (e.g. ``config=Config(...)``) and
    normally opts the client out of the cache, since botocore ``Config`` objects
    compare by identity and would grow the cache without ever hitting it. A hot
    call site that passes cfg can supply ``cache_token`` — a string standing in
    for its cfg in the cache key — to get the cached client back.

    Construction always happens under the lock: building clients off a shared
    session is not thread-safe in boto3.
    """
    overrides = [name for name in FORBIDDEN_CFG if name in cfg]
    if overrides:
        raise ValueError(
            f"{', '.join(overrides)} defeat workspace targeting — set the region and "
            "credentials on the WorkspaceContext instead of on the client"
        )
    key: SessionKey = (ctx.account_id, ctx.region, ctx.role_arn, ctx.external_id)
    session = get_session(*key)
    with _LOCK:
        if cfg and cache_token is None:
            return session.client(service, **cfg)
        slot = (key, service, cache_token)
        now = time.monotonic()
        cached = _CLIENTS.get(slot)
        if cached is None or now - _LAST_USED.get(slot, now) > IDLE_RECYCLE_S:
            cached = session.client(service, **cfg)
            _CLIENTS[slot] = cached
        _LAST_USED[slot] = now
        return cached


class FunnelSession:
    """A stand-in for ``boto3.Session`` for SDK classes that build their own clients.

    The `bedrock_agentcore` tool clients (``CodeInterpreter``) take an optional
    session and construct their control/data-plane clients off it. A real session
    would let them build clients outside this module's lock and cache, which is
    the reason `WorkspaceContext` hands out credentials rather than sessions — so
    they get this instead: a duck-typed session whose ``client()`` is the funnel.

    The SDK passes ``region_name`` explicitly, which `client()` rejects on
    purpose; it is accepted here only when it already agrees with the context,
    and dropped. It also passes a per-instance ``config``, so these clients are
    built fresh (under the lock) rather than served from the cache — right for a
    demo route, and not somewhere to add a `cache_token`. Anything else the SDK
    might reach for (``resource``, ``region_name`` as an attribute) is
    deliberately absent: an AttributeError from a future SDK version is a loud
    failure, whereas silently falling back to ambient credentials in a spoke
    account would not be.
    """

    __slots__ = ("_ctx",)

    def __init__(self, ctx: "WorkspaceContext") -> None:
        self._ctx = ctx

    def client(self, service_name: str, **kwargs: Any) -> Any:
        region = kwargs.pop("region_name", None)
        if region is not None and region != self._ctx.region:
            raise ValueError(
                f"{service_name} was asked for in {region} but this workspace is "
                f"{self._ctx.region}"
            )
        return client(service_name, self._ctx, **kwargs)


def sdk_session(ctx: "WorkspaceContext") -> FunnelSession:
    """Session-shaped funnel handle for an AWS SDK class (see `FunnelSession`)."""
    return FunnelSession(ctx)


def credential_process_output(ctx: "WorkspaceContext") -> dict[str, Any]:
    """One workspace's credentials in the AWS CLI ``credential_process`` shape.

    Only for a subprocess that signs with a named profile and cannot be handed a
    client (the Greenlight steward's plugin runner, ``greenlight_steward.runner``):
    the same cached session the console uses for this workspace, so the same identity
    — the hub's ambient credentials, or the spoke role it assumes.
    """
    session = get_session(ctx.account_id, ctx.region, ctx.role_arn, ctx.external_id)
    creds = session.get_credentials()
    if creds is None:
        raise RuntimeError("no AWS credentials are available to the console")
    frozen = creds.get_frozen_credentials()
    out: dict[str, Any] = {
        "Version": 1,
        "AccessKeyId": frozen.access_key,
        "SecretAccessKey": frozen.secret_key,
    }
    if frozen.token:
        out["SessionToken"] = frozen.token
    expiry = getattr(creds, "_expiry_time", None)
    if expiry is not None:
        out["Expiration"] = expiry.isoformat()
    return out


def scoped_role_credentials(
    ctx: "WorkspaceContext",
    *,
    role_arn: str,
    session_policy: str,
    session_name: str,
    duration_s: int,
) -> dict[str, Any]:
    """Short-lived credentials of ``role_arn`` narrowed by ``session_policy``, assumed
    with this workspace's session. For a subprocess that may hold less than the console
    does (the isolated Greenlight plugin, ``greenlight_steward.isolation``).

    The console's own credentials are themselves a role session, so this is role
    chaining: STS caps ``duration_s`` at one hour. A ``ClientError`` (a role that does
    not trust the console, a policy too large) is raised verbatim.
    """
    response = client("sts", ctx).assume_role(
        RoleArn=role_arn,
        RoleSessionName=session_name,
        Policy=session_policy,
        DurationSeconds=duration_s,
    )
    creds = response["Credentials"]
    return {
        "access_key_id": creds["AccessKeyId"],
        "secret_access_key": creds["SecretAccessKey"],
        "session_token": creds["SessionToken"],
        "expiration": creds["Expiration"],
        "packed_policy_percent": response.get("PackedPolicySize"),
    }


def reset_cache() -> None:
    """Drop cached sessions/clients (config reload, tests).

    Not safe to call while work is in flight against a cross-account workspace: a
    dropped session takes its credentials object — and the refresh lock on it —
    with it, so threads still holding the old session and threads getting a new
    one would refresh the same role in parallel.
    """
    with _LOCK:
        _SESSIONS.clear()
        _CLIENTS.clear()
        _LAST_USED.clear()
