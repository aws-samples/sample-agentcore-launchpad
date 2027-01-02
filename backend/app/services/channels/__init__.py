"""IM channel publishing (T30): Slack and Feishu on top of the share-link primitive.

A channel is a `ShareLink` whose `kind` is the platform. The platform calls one public
webhook (`POST /share/channels/{platform}/{token}`); the link row names the workspace
and the agent, the adapter authenticates the request and extracts a message, and the
turn goes through `invoke_agent_text` - the one invoke chain - before the adapter posts
the answer back. Microsoft Teams is deliberately not an adapter: see
docs/architecture.md (its inbound path is the Bot Framework, which needs an Azure bot
registration, JWT validation against Microsoft's rotating JWKS and a proactive-reply
flow, none of which fits a stateless, secret-per-link webhook).
"""

import hashlib
import logging
import threading
import time
from collections import OrderedDict
from types import ModuleType

from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import NotFoundError
from app.core.project_scope import project_context
from app.models.ledger import ShareLink
from app.services import external_entry, share_links
from app.services import memory as memory_service
from app.services.channels.base import Inbound
from app.services.chat_ledger import save_message, track_session
from app.services.invoke import invoke_agent_text
from app.services.workspace import get_workspace_row, workspace_context

logger = logging.getLogger(__name__)

GENERIC_ERROR = "The assistant could not answer right now. Please try again."
# The answer while the agent does not take outside callers (services/external_entry). Like
# the one above it says nothing about the agent.
PAUSED_TEXT = (
    "This assistant is not available here right now. Please contact the administrator.\n"
    "这个助手暂时不能在这里使用，请联系管理员。"
)
# one such answer per conversation in this time, however much is written meanwhile
PAUSED_REPLY_EVERY_S = 3600
# The answer to something that is not text: it is never downloaded, and no model is asked.
UNREAD_TEXT = (
    "Only text works here. The files, images or other content you sent were not read; "
    "please send the content as text.\n"
    "目前只支持文字，没有读到你发的文件、图片等内容，请把内容用文字发过来。"
)
# one such answer per person and chat in this time, however many files are sent meanwhile
UNREAD_REPLY_EVERY_S = 300
# What the agent is told when text came with such content. It goes with the question, so a
# runtime that has memory keeps it there as part of what was said: what it stores is the
# prompt it got, and the versions already deployed know no other field for it.
UNREAD_NOTE = (
    "[Note from the chat platform, not written by the user: the message also carried a file, "
    "an image or other content that you cannot see, and the user has been told so. Answer the "
    "text. Do not guess or describe what that content says; where the answer depends on it, "
    "say that you could not read it.]"
)
# IM messages are read in a chat pane, not a document; cap what one reply carries.
MAX_REPLY_CHARS = 8000


def adapters() -> dict[str, ModuleType]:
    # Imported here: the adapters import `transport` from this package.
    from app.services.channels import feishu, slack

    return {slack.platform: slack, feishu.platform: feishu}


def adapter_for(platform: str) -> ModuleType:
    found = adapters().get(platform)
    if found is None:
        raise NotFoundError("share.not_found", "share link not found")
    return found


def describe(link: ShareLink) -> dict | None:
    """What the console may know about a channel link: never a secret value."""
    if link.kind not in share_links.CHANNEL_KINDS:
        return None
    config = dict(link.channel_config or {})
    config.pop("bot_open_id", None)  # found out by the adapter, not a setting
    # why the channel cannot answer groups (`identify`): {reason, code?}
    problem = config.pop("problem", None)
    return {
        "platform": link.kind,
        "config": config,
        **({"problem": problem} if problem else {}),
        "secrets_set": sorted(
            key.removesuffix("_sha256") for key, value in (link.channel_secrets or {}).items()
            if value
        ),
    }


def identify(db: Session, link: ShareLink) -> None:
    """Have the channel find out who its own bot is, and keep the answer on the link. Asked
    when a channel is connected and, where that is not known, when a group mentions a bot."""
    config = adapter_for(link.kind).identify(link)
    if config != (link.channel_config or {}):
        link.channel_config = config
        db.commit()


# ── de-duplication ──────────────────────────────────────────────────────────────
# Platforms redeliver an event they think was not acknowledged in time (Slack after
# 3 s, Feishu likewise); a redelivery must not become a second agent turn.

_SEEN_MAX = 2048
_seen: OrderedDict[tuple[str, str], None] = OrderedDict()
_seen_lock = threading.Lock()


def already_seen(link_id: str, event_id: str) -> bool:
    with _seen_lock:
        return (link_id, event_id) in _seen


def claim(link_id: str, event_id: str) -> None:
    with _seen_lock:
        _seen[(link_id, event_id)] = None
        while len(_seen) > _SEEN_MAX:
            _seen.popitem(last=False)


def reset_seen() -> None:
    with _seen_lock:
        _seen.clear()
        _told.clear()


# when a fixed answer was last given: (link, which answer, to whom) -> time
_told: OrderedDict[tuple[str, str, str], float] = OrderedDict()


def _owed(link_id: str, answer: str, key_: str, every: float) -> bool:
    """Whether this fixed answer is to be given now; if so, it counts as given."""
    key, now = (link_id, answer, key_), time.monotonic()
    with _seen_lock:
        last = _told.get(key)
        if last is not None and now - last < every:
            return False
        _told[key] = now
        _told.move_to_end(key)
        while len(_told) > _SEEN_MAX:
            _told.popitem(last=False)
        return True


def _say(link: ShareLink, adapter: ModuleType, message: Inbound, text: str,
         answer: str, key_: str, every: float) -> None:
    """Give a fixed answer if it is owed. One that could not be sent does not count."""
    if not _owed(link.id, answer, key_, every):
        return
    try:
        adapter.reply(link, message, text)
    except Exception:
        with _seen_lock:
            _told.pop((link.id, answer, key_), None)
        raise


def already_told(link_id: str, message: Inbound) -> bool:
    """A file of a batch whose sender has the answer. The webhook drops it before it takes
    from the link's rate limit, so that the question after ten photos still gets through."""
    if message.text or not message.unread:
        return False
    with _seen_lock:
        last = _told.get((link_id, "unread", message.sender_key))
    return last is not None and time.monotonic() - last < UNREAD_REPLY_EVERY_S


# ── the turn ────────────────────────────────────────────────────────────────────


def session_id_for(link_id: str, conversation_key: str) -> str:
    """Deterministic runtime session id: the same platform conversation always
    continues the same agent session. 3 + 64 chars satisfies the 33-char floor."""
    digest = hashlib.sha256(f"{link_id}|{conversation_key}".encode()).hexdigest()
    return f"ch-{digest}"


def handle_message(link_id: str, message: Inbound) -> None:
    """Run one inbound message through the agent and post the answer. Never raises:
    it runs after the webhook has been acknowledged, so there is nobody to tell."""
    db = SessionLocal()
    try:
        with project_context(None):  # a background job: the id alone names the link
            link = db.get(ShareLink, link_id)
        if link is None:
            return
        # the turn runs as the link's project: the chain's reads and the ledger rows
        # it writes (session, messages, any OAuth pending row) are that project's
        with project_context(link.project_id):
            _run_turn(db, link, message)
    except Exception as exc:
        logger.warning("channel message dropped for link %s: %s", link_id, exc)
    finally:
        db.close()


def _run_turn(db: Session, link: ShareLink, message: Inbound) -> None:
    link_id = link.id
    adapter = adapter_for(link.kind)
    agent = share_links.live_agent(db, link)
    workspace_row = get_workspace_row(db, link.workspace_id or "")
    if workspace_row is None:
        return
    if message.pending is not None:
        identify(db, link)
        parsed = adapter.parse(link, message.pending).message
        if parsed is None or parsed.pending is not None:
            return  # for another bot, or still not known: the channel's settings say why
        message = parsed
    if external_entry.paused(db, agent):
        _say(link, adapter, message, PAUSED_TEXT,
             "paused", message.conversation_key, PAUSED_REPLY_EVERY_S)
        return
    if not message.text:  # only content that is not read: no turn, no session, no model call
        _say(link, adapter, message, UNREAD_TEXT,
             "unread", message.sender_key, UNREAD_REPLY_EVERY_S)
        return
    workspace = workspace_context(workspace_row)
    workspace_id, agent_id = link.workspace_id or "", agent.id
    session_id = session_id_for(link.id, message.conversation_key)
    actor_id = share_links.share_actor(link.id, session_id)
    track_session(workspace_id, agent_id, session_id, actor_id,
                  runtime_version=agent.version)
    save_message(workspace_id, agent_id, session_id, "user", message.text)
    try:
        result = invoke_agent_text(
            agent, message.text, session_id=session_id,
            actor_id=memory_service.scoped_actor(agent.id, actor_id),
            workspace=workspace,
            prompt_note=UNREAD_NOTE if message.unread else None,
        )
        answer = str(result.get("text") or "").strip()
        unread = message.unread and bool(answer)
        answer = answer or GENERIC_ERROR
        save_message(workspace_id, agent_id, session_id, "agent", answer)
    except Exception as exc:  # the platform user only ever sees the generic text
        logger.warning("channel turn failed for link %s: %s", link_id, exc)
        answer, unread = GENERIC_ERROR, False
        save_message(workspace_id, agent_id, session_id, "error", f"{type(exc).__name__}")
    if len(answer) > MAX_REPLY_CHARS:
        answer = answer[: MAX_REPLY_CHARS - 1] + "…"
    if unread:
        answer = f"{UNREAD_TEXT}\n\n{answer}"
    try:
        adapter.reply(link, message, answer)
    except Exception as exc:
        logger.warning("channel reply failed for link %s: %s", link_id, exc)
