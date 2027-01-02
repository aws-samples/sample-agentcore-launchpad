"""What a channel says when somebody sends it something that is not text.

The events are the ones in the platforms' own references: Slack `message` / `file_share` /
`app_mention` (docs.slack.dev/reference/events), Feishu `im.message.receive_v1` and its
message contents (open.feishu.cn, im-v1/message/events). Nothing here reaches a network.
"""

import json

import pytest

from app.core.db import SessionLocal
from app.models.ledger import ChatMessage, ChatSession
from app.services import channels, external_entry
from app.services.channels import transport
from tests.test_channels import (  # noqa: F401
    BOT_ID,
    VERIFY,
    client,
    feishu_link,
    fresh_state,
    make_agent,
    slack_link,
    slack_post,
    turns,
)

NOTICE = channels.UNREAD_TEXT
SLACK_FILE = {
    "id": "F0RDC39U1", "created": 1529342081, "timestamp": 1529342081, "name": "ghostrap.png",
    "title": "ghostrap.png", "mimetype": "image/png", "filetype": "png", "pretty_type": "PNG",
    "user": "U061F7AUR", "editable": False, "size": 196920, "mode": "hosted",
    "is_external": False, "external_type": "", "is_public": False,
    "url_private": "https://files.slack.com/files-pri/T061EG9R6-F0RDC39U1/ghostrap.png",
    "url_private_download":
        "https://files.slack.com/files-pri/T061EG9R6-F0RDC39U1/download/ghostrap.png",
}
VOICE = {**SLACK_FILE, "id": "F2", "name": "audio_message.m4a", "subtype": "slack_audio",
         "mimetype": "audio/mp4", "filetype": "m4a"}
VIDEO = {**SLACK_FILE, "id": "F3", "name": "clip.mp4", "subtype": "slack_video",
         "mimetype": "video/mp4", "filetype": "mp4"}
SNIPPET = {**SLACK_FILE, "id": "F4", "name": "a.py", "mode": "snippet", "mimetype": "text/plain"}
# a file in a Slack Connect channel: only its id comes with the event
CONNECT = {"id": "F12345678", "mode": "file_access", "file_access": "check_file_info",
           "created": 0, "timestamp": 0, "user": ""}


def slack_event(n: int | str = 1, **event) -> dict:
    """A direct message to the app, unless the caller says otherwise."""
    return {
        "token": "XXYYZZ", "team_id": "T123ABC456", "api_app_id": "A123ABC456",
        "event": {
            "type": "message", "text": "", "user": "U123ABC456", "upload": True,
            "display_as_bot": False, "bot_id": None, "ts": f"1529342088.00{n}",
            "channel": "D0L4B9P0Q", "event_ts": f"1529342088.00{n}", "channel_type": "im",
            **event,
        },
        "type": "event_callback", "event_id": f"Ev{n}", "event_time": 123456789,
    }


def slack_dm(n=1, **event) -> dict:
    return slack_event(n, **{"subtype": "file_share", "files": [SLACK_FILE], **event})


def slack_mention(n=1, **event) -> dict:
    payload = slack_event(n, **{"type": "app_mention", "text": "<@U0LAN0Z89>",
                                "channel": "C123ABC456", "files": [SLACK_FILE], **event})
    del payload["event"]["channel_type"]  # an app_mention event has none
    return payload


def slack_texts(turns) -> list[str]:  # noqa: F811
    return [p["payload"]["text"] for p in turns.posted]


def feishu_event(kind: str, content: dict | str, n: int | str = 1, *, chat_type="p2p",
                 mentions=None, sender="ou_84aad35d084aa403a838cf73ee18467", **message) -> dict:
    return {
        "schema": "2.0",
        "header": {"event_id": f"5e3702a84e847582be8db7fb73283c{n}", "create_time":
                   "1608725989000", "event_type": "im.message.receive_v1", "token": VERIFY,
                   "app_id": "cli_9f5343c580712544", "tenant_key": "2ca1d211f64f6438"},
        "event": {
            "sender": {"sender_id": {"union_id": "on_8ed6", "open_id": sender},
                       "sender_type": "user", "tenant_key": "736588c9260f175e"},
            "message": {
                "message_id": f"om_5ce6d572455d361153b7cb51da1339{n}",
                "create_time": "1609073151345", "chat_id": "oc_5ce6d572455d361153b7xx51da133945",
                "chat_type": chat_type, "message_type": kind,
                "content": content if isinstance(content, str) else json.dumps(content),
                **({"mentions": mentions} if mentions else {}), **message,
            },
        },
    }


def mention(kind="bot", key="@_user_1", name="Front Desk", open_id=BOT_ID) -> dict:
    return {"key": key, "id": {"union_id": "on_8ed6", "open_id": open_id},
            "mentioned_type": kind, "name": name, "tenant_key": "736588c9260f175e"}


def post(*lines: list[dict], title="") -> dict:
    return {"title": title, "content": list(lines)}


def feishu_send(client, made, payload):  # noqa: F811
    res = client.post(made["path"], json=payload)
    assert res.status_code == 200, res.text
    return res.json()


def feishu_texts(turns) -> list[str]:  # noqa: F811
    return [json.loads(p["payload"]["content"])["text"] for p in turns.posted
            if p["url"].endswith("/reply")]


TEXT = {"tag": "text", "text": "第一行:", "style": ["bold"]}
IMG = {"tag": "img", "image_key": "img_47354fbc-a159-40ed-86ab-2ad0f1acb42g"}
AT = {"tag": "at", "user_id": "@_user_1", "user_name": "", "style": []}


# ── only a file ───────────────────────────────────────────────────────────


def test_the_sentence_is_in_both_languages_and_says_nothing_else():
    english, chinese = NOTICE.split("\n")
    assert "text" in english and "not read" in english
    assert chinese == "目前只支持文字，没有读到你发的文件、图片等内容，请把内容用文字发过来。"


@pytest.mark.parametrize("payload", [
    pytest.param(slack_dm(), id="dm-image"),
    pytest.param(slack_event(files=[SLACK_FILE]), id="dm-image-as-in-the-reference"),
    pytest.param(slack_dm(files=[VOICE]), id="dm-voice-clip"),
    pytest.param(slack_dm(files=[VIDEO]), id="dm-video-clip"),
    pytest.param(slack_dm(files=[SNIPPET]), id="dm-snippet"),
    pytest.param(slack_dm(files=[CONNECT]), id="dm-slack-connect"),
    pytest.param(slack_dm(files=[SLACK_FILE, VOICE, SNIPPET]), id="dm-three-at-once"),
    pytest.param(slack_event(attachments=[{"text": "quoted", "author_name": "Ann"}]),
                 id="dm-forwarded-message"),
    pytest.param(slack_mention(), id="channel-mention"),
    pytest.param(slack_mention(subtype="file_share"), id="channel-mention-with-subtype"),
])
def test_slack_a_file_alone_gets_one_sentence_and_no_turn(client, turns, payload):  # noqa: F811
    made = slack_link(client, make_agent())
    assert slack_post(client, made, payload).json() == {"ok": True}
    assert slack_texts(turns) == [NOTICE] and turns.invoked == []
    assert turns.posted[0]["payload"]["thread_ts"] == payload["event"]["ts"]
    db = SessionLocal()
    try:  # no conversation was started, so none is listed
        assert db.query(ChatSession).count() == 0
    finally:
        db.close()


@pytest.mark.parametrize("kind,content", [
    ("image", {"image_key": "img_4adb3cc3-902b-4187-b0f1-842f67fd017g"}),
    ("file", {"file_key": "75235e0c-4f92-430a-a99b-8446610223cg", "file_name": "test.txt"}),
    ("folder", {"file_key": "75235e0c-4f92-430a-a99b-8446610223cg", "file_name": "folder"}),
    ("audio", {"file_key": "75235e0c-4f92-430a-a99b-8446610223cg", "duration": 2000}),
    ("media", {"file_key": "75235e0c", "image_key": "img_x", "file_name": "a.mp4",
               "duration": 2000}),
    ("location", {"name": "xx省xx市", "longitude": "1.1", "latitude": "2.2"}),
    ("interactive", {"title": "卡片标题", "elements": [[{"tag": "text", "text": "x"}]]}),
    ("share_chat", {"chat_id": "oc_0dd200d32fda"}),
    ("share_user", {"user_id": "ou_0dd200d32"}),
    ("share_calendar_event", {"summary": "日程分享测试", "start_time": "1608265395000",
                              "end_time": "1608267015000"}),
    ("video_chat", {"topic": "视频通话消息", "start_time": "1623124523829"}),
    ("todo", {"task_id": "acd0", "summary": {"title": "", "content": [[TEXT]]},
              "due_time": "1623124318000"}),
    ("vote", {"topic": "投票测试", "options": ["选项1", "选项2"]}),
    ("hongbao", {"text": "[红包]"}),
    ("merge_forward", {"content": "Merged and Forwarded Message"}),
    ("merge_forward", "Merged and Forwarded Message"),  # not JSON: still not text
    ("a_type_of_next_year", {"key": "x"}),
    ("post", post([IMG])),
    ("post", post([{"tag": "media", "file_key": "file_v2_0", "image_key": "img_7"}])),
])
def test_feishu_what_is_not_text_gets_one_sentence(client, turns, kind, content):  # noqa: F811
    made = feishu_link(client, make_agent())
    payload = feishu_event(kind, content)
    assert feishu_send(client, made, payload) == {"ok": True}
    assert feishu_texts(turns) == [NOTICE] and turns.invoked == []
    assert payload["event"]["message"]["message_id"] in turns.posted[-1]["url"]


# ── nothing to answer ─────────────────────────────────────────────────────


@pytest.mark.parametrize("payload", [
    pytest.param(slack_dm(bot_id="B1"), id="a-bot"),
    pytest.param(slack_event(subtype="bot_message", bot_id="B1", files=[SLACK_FILE]),
                 id="an-integration"),
    pytest.param(slack_dm(channel="C1", channel_type="channel"), id="channel-chatter"),
    pytest.param(slack_dm(channel="G1", channel_type="group"), id="private-channel"),
    pytest.param(slack_dm(channel="G2", channel_type="mpim"), id="group-dm"),
    pytest.param(slack_event(subtype="message_changed", hidden=True, files=[SLACK_FILE],
                             message={"type": "message", "files": [SLACK_FILE]}), id="edit"),
    pytest.param(slack_event(subtype="message_deleted", hidden=True, deleted_ts="1.2"),
                 id="delete"),
    pytest.param(slack_event(subtype="channel_join", text="<@U1> has joined the channel"),
                 id="join"),
    pytest.param(slack_event(subtype="file_mention", files=[SLACK_FILE]), id="file-mention"),
    pytest.param(slack_event(), id="nothing-in-it"),
    pytest.param(slack_mention(files=[]), id="a-bare-mention"),
    pytest.param({"type": "event_callback", "event_id": "Ev1", "event": {
        "type": "reaction_added", "user": "U1", "reaction": "thumbsup", "item_user": "U2",
        "item": {"type": "message", "channel": "D1", "ts": "1360782400.498405"}}}, id="reaction"),
    pytest.param({"type": "event_callback", "event_id": "Ev1", "event": {
        "type": "file_shared", "channel_id": "D1", "file_id": "F2", "user_id": "U1",
        "file": {"id": "F2"}, "event_ts": "1361482916.000004"}}, id="file-shared"),
])
def test_slack_stays_quiet(client, turns, payload):  # noqa: F811
    made = slack_link(client, make_agent())
    assert slack_post(client, made, payload).json() == {"ok": True}
    assert turns.posted == [] and turns.invoked == []


def _sent_by(payload: dict, kind: str) -> dict:
    payload["event"]["sender"]["sender_type"] = kind
    return payload


SYSTEM = {"template": "{from_user} invited {to_chatters} to this chat.",
          "from_user": ["botName"], "to_chatters": ["小明"]}
CALENDAR = {"summary": "日程", "start_time": "1608265395000", "end_time": "1608267015000"}


@pytest.mark.parametrize("payload", [
    pytest.param(feishu_event("system", SYSTEM), id="system"),
    pytest.param(feishu_event("sticker", {"file_key": "75235e0c-4f92-430a"}), id="sticker"),
    pytest.param(feishu_event("calendar", CALENDAR), id="calendar-invitation"),
    pytest.param(feishu_event("general_calendar", CALENDAR), id="calendar-change"),
    pytest.param(_sent_by(feishu_event("image", {"image_key": "k"}), "bot"), id="a-bot"),
    pytest.param(_sent_by(feishu_event("image", {"image_key": "k"}), "app"), id="an-app"),
    pytest.param(feishu_event("image", {"image_key": "k"}, chat_type="group"), id="group-image"),
    pytest.param(feishu_event("file", {"file_key": "k"}, chat_type="group"), id="group-file"),
    pytest.param(feishu_event("post", post([TEXT, IMG]), chat_type="group"), id="group-post"),
    pytest.param(feishu_event("post", post([TEXT, AT, IMG]), chat_type="group",
                              mentions=[mention("user", name="Tom", open_id="ou_tom")]),
                 id="group-to-a-person"),
    pytest.param(feishu_event("post", post([{"tag": "emotion", "emoji_type": "SMILE"}])),
                 id="only-an-emoji"),
    pytest.param(feishu_event("post", "not json"), id="unreadable-post"),
    pytest.param(feishu_event("post", {"title": None, "content": "x"}), id="odd-post"),
    pytest.param({"schema": "2.0", "header": {"event_id": "r1", "token": VERIFY, "event_type":
        "im.message.reaction.created_v1"}, "event": {"message_id": "om_1", "operator_type":
        "user", "reaction_type": {"emoji_type": "SMILE"}}}, id="reaction"),
])
def test_feishu_stays_quiet(client, turns, payload):  # noqa: F811
    made = feishu_link(client, make_agent())
    turns.posted.clear()  # connecting asked who the bot is
    assert feishu_send(client, made, payload) == {"ok": True}
    assert turns.posted == [] and turns.invoked == []


# ── text and a file ───────────────────────────────────────────────────────


@pytest.fixture
def notes(monkeypatch, turns):  # noqa: F811
    """What the agent is told next to the text, one entry per turn."""
    seen: list[str | None] = []
    answer = channels.invoke_agent_text

    def record(agent, prompt, **kwargs):
        seen.append(kwargs.pop("prompt_note", None))
        return answer(agent, prompt, **kwargs)

    monkeypatch.setattr(channels, "invoke_agent_text", record)
    return seen


@pytest.mark.parametrize("payload", [
    slack_dm(text="what is this?"), slack_mention(text="<@U0LAN0Z89> what is this?"),
])
def test_slack_text_with_a_file_is_answered_and_says_so(client, turns, notes, payload):  # noqa: F811
    agent_id = make_agent()
    made = slack_link(client, agent_id)
    slack_post(client, made, payload)
    assert [t["prompt"] for t in turns.invoked] == ["what is this?"]
    assert notes == [channels.UNREAD_NOTE]
    assert slack_texts(turns) == [f"{NOTICE}\n\necho: what is this?"]
    db = SessionLocal()
    try:  # the transcript keeps what was written and what the agent answered
        rows = db.query(ChatMessage).filter_by(agent_id=agent_id).order_by(ChatMessage.id)
        assert [(m.role, m.text) for m in rows] == [
            ("user", "what is this?"), ("agent", "echo: what is this?")]
    finally:
        db.close()


def test_feishu_rich_text_with_an_image_is_answered_and_says_so(client, turns, notes):  # noqa: F811
    made = feishu_link(client, make_agent())
    link = {"tag": "a", "href": "http://www.feishu.cn", "text": "超链接", "style": []}
    tom = {**AT, "user_id": "@_user_2"}
    code = {"tag": "code_block", "language": "GO", "text": "return 0"}
    content = post([AT, TEXT, link], [tom], [IMG], [{"tag": "hr"}],
                   [{"tag": "emotion", "emoji_type": "SMILE"}], [code], title="我是一个标题")
    # the same text again, as markdown: read once
    content["content_v2"] = [[{"tag": "md", "text": "**第一行:**"}]]
    feishu_send(client, made, feishu_event("post", content, chat_type="group",
                                          mentions=[mention(), mention(
                                              "user", "@_user_2", "Tom", "ou_tom")]))
    # a link reads as it does in a Feishu text message
    asked = "我是一个标题\n第一行:[超链接](http://www.feishu.cn)\n@Tom\nreturn 0"
    assert [t["prompt"] for t in turns.invoked] == [asked]
    assert notes == [channels.UNREAD_NOTE]
    assert feishu_texts(turns) == [f"{NOTICE}\n\necho: {asked}"]


def test_feishu_rich_text_without_a_file_is_a_plain_question(client, turns, notes):  # noqa: F811
    made = feishu_link(client, make_agent())
    feishu_send(client, made, feishu_event("post", post([TEXT])))
    assert feishu_texts(turns) == ["echo: 第一行:"] and notes == [None]


@pytest.mark.parametrize("part,read", [
    ({"href": "https://a.example/r?x=1", "text": "这份报告"}, "[这份报告](https://a.example/r?x=1)"),
    ({"href": "https://a.example/r", "text": "https://a.example/r"}, "https://a.example/r"),
    ({"href": "https://a.example/r", "text": ""}, "https://a.example/r"),
    ({"text": "这份报告"}, "这份报告"),
])
def test_feishu_a_link_keeps_its_address(client, turns, part, read):  # noqa: F811
    made = feishu_link(client, make_agent())
    words = {"tag": "text", "text": "总结"}
    feishu_send(client, made, feishu_event("post", post([words, {"tag": "a", **part}])))
    assert [t["prompt"] for t in turns.invoked] == [f"总结{read}"]


def test_slack_a_text_with_a_link_preview_is_not_a_file(client, turns, notes):  # noqa: F811
    made = slack_link(client, make_agent())
    preview = [{"title": "Report", "title_link": "https://a.example/r", "text": "A preview"}]
    slack_post(client, made, slack_event(text="see https://a.example/r", attachments=preview))
    assert slack_texts(turns) == ["echo: see https://a.example/r"] and notes == [None]


def test_a_text_alone_is_not_told_about_files(client, turns, notes):  # noqa: F811
    made = slack_link(client, make_agent())
    slack_post(client, made, slack_event(text="hello"))
    assert slack_texts(turns) == ["echo: hello"] and notes == [None]


def test_the_sentence_survives_a_very_long_answer(client, turns, monkeypatch):  # noqa: F811
    made = slack_link(client, make_agent())
    monkeypatch.setattr(channels, "invoke_agent_text", lambda *a, **k: {"text": "x" * 20000})
    slack_post(client, made, slack_dm(text="hi"))
    (text,) = slack_texts(turns)
    assert text.startswith(f"{NOTICE}\n\nxxx") and text.endswith("…")


def test_the_agent_is_told_after_screening_and_curated_answers(monkeypatch):
    """The note reaches the agent only: a curated answer still matches the question as it
    was written, and its own words match none."""
    from types import SimpleNamespace

    from app.services import invoke

    sent, asked = [], []
    monkeypatch.setattr("app.services.project_quotas.assert_agent_budget", lambda agent: None)
    monkeypatch.setattr("app.services.context_gateway.check_invoke", lambda *a: None)
    monkeypatch.setattr(invoke.answer_rules, "match_for_agent",
                        lambda agent, text: asked.append(text))
    monkeypatch.setattr(invoke, "_dispatch_invoke",
                        lambda agent, prompt, **kwargs: sent.append(prompt) or {"text": "ok"})
    agent = SimpleNamespace(spec={})
    invoke.invoke_agent_text(agent, "what is this?", prompt_note=channels.UNREAD_NOTE)
    invoke.invoke_agent_text(agent, "hello")
    assert asked == ["what is this?", "hello"]
    assert sent == [f"what is this?\n\n{channels.UNREAD_NOTE}", "hello"]


# ── once is enough ────────────────────────────────────────────────────────


def test_slack_many_files_get_one_sentence_and_leave_room_for_the_question(client, turns):  # noqa: F811
    made = slack_link(client, make_agent())
    for n in range(30):
        assert slack_post(client, made, slack_dm(n)).status_code == 200
    assert slack_texts(turns) == [NOTICE]
    slack_post(client, made, slack_event("q", text="what did I send?"))
    assert slack_texts(turns) == [NOTICE, "echo: what did I send?"]


def test_slack_a_mention_per_file_is_one_batch_and_each_person_is_told(client, turns):  # noqa: F811
    made = slack_link(client, make_agent())
    for n in range(4):  # every mention starts a thread of its own
        slack_post(client, made, slack_mention(n))
    slack_post(client, made, slack_mention("b", user="U2"))
    slack_post(client, made, slack_mention("c", channel="C2"))
    assert slack_texts(turns) == [NOTICE] * 3


def test_a_batch_later_is_answered_again(client, turns, monkeypatch):  # noqa: F811
    made = feishu_link(client, make_agent())
    image = {"image_key": "k"}
    for n in range(10, 15):
        feishu_send(client, made, feishu_event("image", image, n))
    assert feishu_texts(turns) == [NOTICE]
    now = channels.time.monotonic()
    monkeypatch.setattr(channels.time, "monotonic",
                        lambda: now + channels.UNREAD_REPLY_EVERY_S + 1)
    feishu_send(client, made, feishu_event("image", image, 20))
    assert feishu_texts(turns) == [NOTICE] * 2


def test_a_redelivered_event_is_answered_once(client, turns, monkeypatch):  # noqa: F811
    monkeypatch.setattr(channels, "UNREAD_REPLY_EVERY_S", 0)  # not the batch: the same event
    slack_made, made = slack_link(client, make_agent()), feishu_link(client, make_agent("b"))
    turns.posted.clear()
    slack_post(client, slack_made, slack_dm())
    again = slack_post(client, slack_made, slack_dm(), headers={"x-slack-retry-num": "1"})
    assert again.json()["duplicate"] is True and slack_texts(turns) == [NOTICE]
    turns.posted.clear()
    first = feishu_event("image", {"image_key": "k"})
    feishu_send(client, made, first)
    # Feishu: "de-duplicate by message_id, do not rely on event_id"
    first["header"]["event_id"] = "another-event-id"
    assert feishu_send(client, made, first)["duplicate"] is True
    assert feishu_texts(turns) == [NOTICE]


@pytest.mark.parametrize("paused", [False, True])
def test_an_answer_that_could_not_be_sent_does_not_count(  # noqa: F811
    client, turns, monkeypatch, paused  # noqa: F811
):
    made = slack_link(client, make_agent())
    monkeypatch.setattr(external_entry, "paused", lambda db, agent: paused)
    with monkeypatch.context() as limited:
        limited.setattr(transport, "post_json", lambda *a, **k: {"ok": False,
                                                                 "error": "ratelimited"})
        assert slack_post(client, made, slack_dm(1)).status_code == 200
    assert turns.posted == []
    for n in (2, 3):
        slack_post(client, made, slack_dm(n))
    assert slack_texts(turns) == [channels.PAUSED_TEXT if paused else NOTICE]


def test_who_was_told_is_kept_for_a_limited_number():
    channels.reset_seen()
    for n in range(channels._SEEN_MAX + 50):
        assert channels._owed("link", "unread", f"C|U{n}", 300)
    assert len(channels._told) == channels._SEEN_MAX
    assert not channels._owed("link", "unread", f"C|U{n}", 300)  # the latest ones are kept


# ── one fixed answer, never two ───────────────────────────────────────────


def test_a_paused_agent_says_only_that(client, turns, monkeypatch):  # noqa: F811
    made = slack_link(client, make_agent())
    monkeypatch.setattr(external_entry, "paused", lambda db, agent: True)
    slack_post(client, made, slack_dm(1))
    slack_post(client, made, slack_dm(2, text="and this?"))
    assert slack_texts(turns) == [channels.PAUSED_TEXT] and turns.invoked == []


def test_a_failed_turn_says_only_that(client, turns, monkeypatch):  # noqa: F811
    made = slack_link(client, make_agent())

    def boom(*args, **kwargs):
        raise RuntimeError("internals")

    monkeypatch.setattr(channels, "invoke_agent_text", boom)
    slack_post(client, made, slack_dm(text="hi"))
    assert slack_texts(turns) == [channels.GENERIC_ERROR]


def test_an_empty_answer_says_only_that(client, turns, monkeypatch):  # noqa: F811
    made = slack_link(client, make_agent())
    monkeypatch.setattr(channels, "invoke_agent_text", lambda *a, **k: {"text": "  "})
    slack_post(client, made, slack_dm(text="hi"))
    assert slack_texts(turns) == [channels.GENERIC_ERROR]


def test_a_forged_or_revoked_request_gets_nothing(client, turns):  # noqa: F811
    made = slack_link(client, make_agent())
    assert slack_post(client, made, slack_dm(), secret="wrong").status_code == 401
    client.post(f"/api/share-links/{made['id']}/revoke")
    assert slack_post(client, made, slack_dm()).status_code == 404
    assert turns.posted == []


def test_a_refused_bot_token_is_not_an_error_for_the_platform(client, turns, monkeypatch):  # noqa: F811
    made = slack_link(client, make_agent())
    monkeypatch.setattr(transport, "post_json",
                        lambda *a, **k: {"ok": False, "error": "invalid_auth"})
    assert slack_post(client, made, slack_dm()).json() == {"ok": True}


def test_nothing_of_the_file_is_read_or_repeated(client, turns, caplog):  # noqa: F811
    """One call goes out, to the reply API; the name and the address are in none, nor in a
    log line of any level."""
    caplog.set_level("DEBUG")
    made = slack_link(client, make_agent())
    slack_post(client, made, slack_dm(text="look"))
    assert [p["url"] for p in turns.posted] == ["https://slack.com/api/chat.postMessage"]
    slack_post(client, made, slack_dm(2))
    assert "ghostrap" not in json.dumps([turns.posted, turns.invoked], default=str)
    feishu = feishu_link(client, make_agent("b"))
    feishu_send(client, feishu, feishu_event("file", {"file_key": "key-of-it",
                                                      "file_name": "ghostrap.pdf"}))
    assert len(feishu_texts(turns)) == 1
    for word in ("ghostrap", "key-of-it", "F0RDC39U1"):
        assert word not in caplog.text
