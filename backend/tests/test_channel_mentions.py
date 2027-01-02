"""Who a message in a group is for: a channel answers there only when its own bot is mentioned.

Event and API shapes: Feishu `im.message.receive_v1` and `GET /open-apis/bot/v3/info`, Slack
`app_mention` and `message.channels`.
"""

import json

import pytest

from app.core.db import SessionLocal
from app.models.ledger import ShareLink
from app.services import channels, external_entry
from app.services.channels import transport
from tests.test_channel_files import (
    AT,
    IMG,
    TEXT,
    feishu_event,
    feishu_send,
    feishu_texts,
    mention,
    post,
    slack_event,
)
from tests.test_channels import (  # noqa: F401
    BOT_ID,
    client,
    feishu_link,
    fresh_state,
    make_agent,
    slack_link,
    slack_post,
    turns,
)

OTHER_BOT = mention(key="@_user_1", name="Other Bot", open_id="ou_another_bot")
TOM = mention("user", "@_user_2", "Tom", "ou_tom")


def group(text="@_user_1 hello", n=1, *, mentions=(), **message) -> dict:
    return feishu_event("text", {"text": text}, n, chat_type="group",
                        mentions=list(mentions), **message)


def stored(link_id: str, **change) -> dict:
    """The channel's settings at rest, after an optional change of them."""
    db = SessionLocal()
    try:
        link = db.get(ShareLink, link_id)
        if change:
            link.channel_config = {k: v for k, v in {**link.channel_config, **change}.items()
                                   if v is not None}
            db.commit()
        return dict(link.channel_config)
    finally:
        db.close()


def shown(client, made) -> dict:  # noqa: F811
    links = client.get(f"/api/agents/{made['agent_id']}/share-links").json()["links"]
    return next(link for link in links if link["id"] == made["id"])["channel"]


# ── Feishu groups ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("payload", [
    pytest.param(group("hello"), id="no-mention"),
    pytest.param(group("@_all hello"), id="everyone"),
    pytest.param(group("@_all hello", mentions=[mention("user", "@_all", "所有人", "all")]),
                 id="everyone-listed"),
    pytest.param(group("@_user_2 hello", mentions=[TOM]), id="a-person"),
    pytest.param(group(mentions=[OTHER_BOT]), id="another-bot"),
    pytest.param(group(mentions=[OTHER_BOT, TOM]), id="another-bot-and-a-person"),
    pytest.param(group(mentions=[{"key": "@_user_1", "name": "Front Desk"}]), id="no-id"),
    pytest.param(group("hello", root_id="om_answer", parent_id="om_answer",
                       thread_id="omt_d4be107c616"), id="a-reply-in-the-bots-thread"),
    pytest.param(feishu_event("post", post([TEXT, AT, IMG]), chat_type="group",
                              mentions=[OTHER_BOT]), id="rich-text-to-another-bot"),
])
def test_a_group_message_for_somebody_else_is_left_alone(client, turns, payload):  # noqa: F811
    made = feishu_link(client, make_agent())
    assert feishu_send(client, made, payload) == {"ok": True}
    assert turns.invoked == [] and feishu_texts(turns) == []


@pytest.mark.parametrize("payload,asked", [
    (group(mentions=[mention()]), "hello"),
    (group("@_user_3 @_user_1 hello", mentions=[{**OTHER_BOT, "key": "@_user_3"}, mention()]),
     "hello"),
    (group(mentions=[mention()], root_id="om_answer", thread_id="omt_d4be107c616"), "hello"),
    (feishu_event("post", post([AT, TEXT, {**AT, "user_id": "@_user_3"}]), chat_type="group",
                  mentions=[mention(), {**OTHER_BOT, "key": "@_user_3"}]), "第一行:@Other Bot"),
])
def test_a_group_message_for_this_bot_is_answered(client, turns, payload, asked):  # noqa: F811
    made = feishu_link(client, make_agent())
    feishu_send(client, made, payload)
    assert [t["prompt"] for t in turns.invoked] == [asked]
    assert feishu_texts(turns) == [f"echo: {asked}"]


def test_a_direct_message_needs_no_mention_and_no_identity(client, turns):  # noqa: F811
    turns.bot = {"code": 11205, "msg": "app do not have bot"}
    made = feishu_link(client, make_agent())
    turns.asked.clear()
    feishu_send(client, made, feishu_event("text", {"text": "hello"}))
    assert feishu_texts(turns) == ["echo: hello"] and turns.asked == []


def test_group_chatter_does_not_use_up_the_link(client, turns):  # noqa: F811
    made = feishu_link(client, make_agent())
    for n in range(10, 40):
        feishu_send(client, made, group("chatter", n))
    feishu_send(client, made, group(n=50, mentions=[mention()]))
    assert feishu_texts(turns) == ["echo: hello"]
    db = SessionLocal()
    try:
        assert db.get(ShareLink, made["id"]).use_count == 1
    finally:
        db.close()


# ── who the bot is ────────────────────────────────────────────────────────


def test_a_new_connection_asks_once_and_keeps_the_answer(client, turns):  # noqa: F811
    made = feishu_link(client, make_agent())
    assert turns.asked == [{"url": "https://open.feishu.cn/open-apis/bot/v3/info",
                            "headers": {"Authorization": "Bearer t-abc"}}]
    for n in range(3):
        feishu_send(client, made, group(n=n, mentions=[mention()]))
    assert len(turns.asked) == 1 and stored(made["id"])["bot_open_id"] == BOT_ID
    assert made["channel"] == {"platform": "feishu", "config": {"domain": "feishu",
                               "app_id": "cli_a1"},
                               "secrets_set": ["app_secret", "verification_token"]}


@pytest.mark.parametrize("bot,answered", [(mention(), 1), (OTHER_BOT, 0)])
def test_a_connection_from_before_finds_out_by_itself(client, turns, bot, answered):  # noqa: F811
    made = feishu_link(client, make_agent())
    stored(made["id"], bot_open_id=None)  # as it was saved before the upgrade
    turns.asked.clear()
    feishu_send(client, made, group("chatter", 1))
    assert turns.asked == []  # nothing to find out for a message that mentions no bot
    feishu_send(client, made, group(n=2, mentions=[bot]))
    assert len(feishu_texts(turns)) == len(turns.invoked) == answered
    assert len(turns.asked) == 1 and stored(made["id"])["bot_open_id"] == BOT_ID
    assert "problem" not in shown(client, made)


def _refuse_the_secret(monkeypatch):
    monkeypatch.setattr(transport, "post_json", lambda *a, **k: {
        "code": 10014, "msg": "app secret invalid app-secret-xyz"})


def _break(name, error):
    def apply(monkeypatch):
        def fail(*args, **kwargs):
            raise error
        monkeypatch.setattr(transport, name, fail)
    return apply


def _answer(name, body):
    return lambda monkeypatch: monkeypatch.setattr(transport, name, lambda *a, **k: body)


@pytest.mark.parametrize("fault,problem", [
    (_refuse_the_secret, {"reason": "credentials", "code": 10014}),
    (_answer("get_json", {"code": 11205, "msg": "app do not have bot"}),
     {"reason": "no_bot", "code": 11205}),
    (_answer("get_json", {"code": 0, "bot": {"app_name": "name"}}), {"reason": "no_bot"}),
    (_answer("get_json", {}), {"reason": "unreachable"}),
    (_answer("post_json", {}), {"reason": "unreachable"}),
    (_break("post_json", OSError("proxy http://user:pw@10.0.0.1")), {"reason": "unreachable"}),
    (_break("get_json", OSError("x")), {"reason": "unreachable"}),
])
def test_when_it_cannot_be_known_groups_wait_and_the_settings_say_why(  # noqa: F811
    client, turns, monkeypatch, fault, problem  # noqa: F811
):
    with monkeypatch.context() as broken:
        fault(broken)
        made = feishu_link(client, make_agent())  # the connection is made all the same
        assert made["channel"]["problem"] == problem
        feishu_send(client, made, group(mentions=[mention()]))
        assert turns.invoked == [] and feishu_texts(turns) == []
        channel = shown(client, made)
        assert channel["problem"] == problem and "problem" not in channel["config"]
        assert "pw@" not in json.dumps(channel) and "app-secret-xyz" not in json.dumps(channel)
    # once it is put right, the next mention is answered and the remark is gone
    feishu_send(client, made, group(n=2, mentions=[mention()]))
    assert feishu_texts(turns) == ["echo: hello"] and "problem" not in shown(client, made)


def test_a_paused_agent_answers_a_group_only_when_mentioned(client, turns, monkeypatch):  # noqa: F811
    made = feishu_link(client, make_agent())
    monkeypatch.setattr(external_entry, "paused", lambda db, agent: True)
    feishu_send(client, made, group("chatter", 1))
    assert feishu_texts(turns) == []
    stored(made["id"], bot_open_id=None)
    feishu_send(client, made, group(n=2, mentions=[mention()]))
    assert feishu_texts(turns) == [channels.PAUSED_TEXT]


# ── Slack: as before ──────────────────────────────────────────────────────


def test_slack_channels_answer_only_a_mention(client, turns):  # noqa: F811
    made = slack_link(client, make_agent())
    for n, kind in enumerate(("channel", "group", "mpim")):
        for m, text in enumerate(("hello", "<!channel> hello", "<@U0OTHER> hello",
                                  "<@U0LAN0Z89> hello")):  # the last comes as app_mention too
            slack_post(client, made, slack_event(f"{n}{m}", text=text, channel="C1",
                                                 channel_type=kind, thread_ts="1.2"))
    assert turns.invoked == [] and turns.posted == []
    slack_post(client, made, slack_event("m", type="app_mention", text="<@U0LAN0Z89> hello",
                                         channel="C1", channel_type=None))
    assert [t["prompt"] for t in turns.invoked] == ["hello"]
