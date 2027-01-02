"""Feishu / Lark event-subscription adapter.

Verification: the event payload carries the app's *Verification Token*
(`header.token`, or top-level `token` on the handshake); it is compared, in constant
time, against the value given when the link was created. Feishu's request signature
(`X-Lark-Signature`) exists only alongside payload encryption (an Encrypt Key + AES),
so it is not an independent option: this adapter supports the plain-payload mode with
the token and rejects encrypted payloads with an actionable error rather than
guessing. Two things offset the token's weakness (it is a static bearer in the body):
the webhook URL itself embeds the 256-bit link token, and only the token's SHA-256 is
stored, so the value cannot be read back from the ledger or the API.

Groups: an app that may read every group message gets all of them, also those that mention
another bot, and an event does not say which bot is the app's own. `identify` asks Feishu
once and keeps the answer in `channel_config`; until it is known, no group is answered.
"""

import hashlib
import hmac
import json
import logging
from collections.abc import Mapping
from typing import Any

from app.core.errors import AppError
from app.models.ledger import ShareLink
from app.services.channels import transport
from app.services.channels.base import Inbound, Parsed

logger = logging.getLogger(__name__)

platform = "feishu"
DOMAINS = {
    "feishu": "https://open.feishu.cn",
    "lark": "https://open.larksuite.com",
}


def _invalid(message: str) -> AppError:
    return AppError("channel.invalid_setup", message, status_code=422)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def setup(credentials: Mapping[str, str]) -> tuple[dict[str, Any], dict[str, Any]]:
    token = (credentials.get("verification_token") or "").strip()
    app_id = (credentials.get("app_id") or "").strip()
    app_secret = (credentials.get("app_secret") or "").strip()
    domain = (credentials.get("domain") or "feishu").strip().lower()
    if len(token) < 8:
        raise _invalid("Feishu needs the app's Verification Token")
    if not app_id or not app_secret:
        raise _invalid("Feishu needs the app's App ID and App Secret to reply")
    if domain not in DOMAINS:
        raise _invalid("domain must be 'feishu' or 'lark'")
    return (
        {"domain": domain, "app_id": app_id},
        {"verification_token_sha256": _digest(token), "app_secret": app_secret},
    )


def _token_of(payload: dict[str, Any]) -> str:
    header = payload.get("header")
    if isinstance(header, dict) and header.get("token"):
        return str(header["token"])
    return str(payload.get("token") or "")


def verify(link: ShareLink, headers: Mapping[str, str], body: bytes) -> None:
    forged = AppError("channel.signature_invalid", "verification token invalid", status_code=401)
    try:
        payload = json.loads(body)
    except ValueError:
        raise forged from None
    if not isinstance(payload, dict):
        raise forged
    if "encrypt" in payload:
        raise AppError(
            "channel.encrypted_unsupported",
            "this link verifies with the Verification Token; turn off Encrypt Key in the "
            "Feishu app's event settings",
            status_code=400,
        )
    expected = (link.channel_secrets or {}).get("verification_token_sha256") or ""
    received = _token_of(payload)
    if not expected or not received or not hmac.compare_digest(_digest(received), expected):
        raise forged


# What a person did not send as something to read: notices of the chat and the calendar, and
# a sticker, which mostly means "got it".
_NO_ANSWER = frozenset({"system", "calendar", "general_calendar", "sticker"})
# parts of a rich text message that are neither text nor a file
_DECORATION = frozenset({"at", "emotion", "hr"})


def _base(link: ShareLink) -> str:
    return DOMAINS.get(str((link.channel_config or {}).get("domain")), DOMAINS["feishu"])


def _sign_in(link: ShareLink) -> dict[str, Any]:
    return transport.post_json(
        f"{_base(link)}/open-apis/auth/v3/tenant_access_token/internal",
        {"app_id": (link.channel_config or {}).get("app_id"),
         "app_secret": (link.channel_secrets or {}).get("app_secret")},
    )


def _problem(reason: str, answer: dict[str, Any]) -> dict[str, Any]:
    """Feishu's number for it goes along; its message does not, it may quote what was sent."""
    code = answer.get("code")
    return {"reason": reason, **({"code": code} if isinstance(code, int) and code else {})}


def identify(link: ShareLink) -> dict[str, Any]:
    config = {k: v for k, v in (link.channel_config or {}).items()
              if k not in ("bot_open_id", "problem")}
    unreachable = {"reason": "unreachable"}
    try:
        auth = _sign_in(link)
        access = auth.get("tenant_access_token")
        if not access:
            return {**config, "problem": _problem("credentials", auth) if auth else unreachable}
        answer = transport.get_json(f"{_base(link)}/open-apis/bot/v3/info",
                                    {"Authorization": f"Bearer {access}"})
    except Exception as exc:
        logger.warning("feishu bot of link %s not found out: %s", link.id, type(exc).__name__)
        return {**config, "problem": unreachable}
    open_id = (answer.get("bot") or {}).get("open_id")
    if not open_id:
        return {**config, "problem": _problem("no_bot", answer) if answer else unreachable}
    return {**config, "bot_open_id": str(open_id)}


def _is_bot(mention: dict[str, Any]) -> bool:
    return mention.get("mentioned_type", "bot") == "bot"


def _is_self(mention: dict[str, Any], bot: str | None) -> bool:
    """A mention of this channel's bot. In a direct message its id need not be known: then
    any bot is taken for it."""
    if not bot:
        return _is_bot(mention)
    who = mention.get("id")
    return isinstance(who, dict) and who.get("open_id") == bot


def _link(part: dict[str, Any]) -> str:
    """A link as Feishu writes it in a text message: [words](address)."""
    words, address = str(part.get("text") or ""), str(part.get("href") or "")
    return f"[{words}]({address})" if words and address and words != address else words or address


def _rich_text(
    content: Any, mentions: list[dict[str, Any]], bot: str | None
) -> tuple[str, bool]:
    """(the words of a `post`, whether it also carries an image, a video or the like).

    The words are its title, text, code and links, and "@Name" for others; the mention
    of this bot is the address, not part of the question."""
    others = {str(m.get("key")): str(m.get("name") or "") for m in mentions
              if not _is_self(m, bot)}
    lines, unread = [str(content.get("title") or "")], False
    for paragraph in content.get("content") or []:
        words = ""
        for part in paragraph:
            tag = part.get("tag")
            if tag == "at":
                name = others.get(str(part.get("user_id")))
                words += f"@{name}" if name else ""
            elif tag == "a":
                words += _link(part)
            elif isinstance(part.get("text"), str):
                words += part["text"]
            elif tag not in _DECORATION:
                unread = True
        lines.append(words)
    return "\n".join(line for line in lines if line.strip()).strip(), unread


def _read(message: dict[str, Any], bot: str | None) -> tuple[str, bool]:
    """(the text to answer, whether there is something that is not read); ("", False) when
    the message wants no answer."""
    kind = message.get("message_type")
    mentions = message.get("mentions") or []
    if kind not in ("text", "post"):
        return "", bool(kind) and kind not in _NO_ANSWER
    try:
        content = json.loads(message.get("content") or "{}")
        if kind == "post":
            return _rich_text(content, mentions, bot)
        text = str(content.get("text") or "")
    except (ValueError, TypeError, AttributeError):
        return "", False
    for mention in mentions:
        key = mention.get("key")
        if key:
            text = text.replace(str(key), "")
    return text.strip(), False


def parse(link: ShareLink, payload: dict[str, Any]) -> Parsed:
    if payload.get("type") == "url_verification":
        return Parsed("handshake", response={"challenge": str(payload.get("challenge", ""))})
    header = payload.get("header") or {}
    if header.get("event_type") != "im.message.receive_v1":
        return Parsed("ignore")
    event = payload.get("event") or {}
    sender = event.get("sender") or {}
    if sender.get("sender_type") != "user":
        return Parsed("ignore")
    message = event.get("message") or {}
    message_id = str(message.get("message_id") or "")
    chat_id = str(message.get("chat_id") or "")
    bot = (link.channel_config or {}).get("bot_open_id")
    if message.get("chat_type") != "p2p":
        # In a group, and in its topics, only a mention of this bot is for it: @everyone and
        # a mention of another bot are not. A file cannot mention anyone.
        mentions = message.get("mentions") or []
        if bot is None and message_id and any(map(_is_bot, mentions)):
            return Parsed("message", message=Inbound(
                event_id=message_id, text="", conversation_key="", pending=payload))
        if bot is None or not any(_is_self(m, bot) for m in mentions):
            return Parsed("ignore")
    text, unread = _read(message, bot)
    if not (text or unread) or not message_id or not chat_id:
        return Parsed("ignore")
    if message.get("chat_type") == "p2p":
        key = chat_id
    else:
        key = f"{chat_id}:{message.get('root_id') or message_id}"
    return Parsed(
        "message",
        message=Inbound(
            # not the header's event_id, which a repeated push does not have to keep
            event_id=message_id,
            text=text,
            conversation_key=key,
            reply={"message_id": message_id},
            unread=unread,
            sender_key=f"{chat_id}|{(sender.get('sender_id') or {}).get('open_id') or ''}",
        ),
    )


def reply(link: ShareLink, message: Inbound, text: str) -> None:
    auth = _sign_in(link)
    access = auth.get("tenant_access_token")
    if not access:
        raise RuntimeError(f"feishu token exchange refused (code {auth.get('code')})")
    body = transport.post_json(
        f"{_base(link)}/open-apis/im/v1/messages/{message.reply['message_id']}/reply",
        {"msg_type": "text", "content": json.dumps({"text": text}, ensure_ascii=False)},
        {"Authorization": f"Bearer {access}"},
    )
    if body.get("code") not in (0, None):
        raise RuntimeError(f"feishu reply refused (code {body.get('code')})")
