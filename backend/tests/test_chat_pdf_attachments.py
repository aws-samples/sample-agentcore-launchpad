"""PDF attachments: the pages an agent did not get, and how many are parsed at once."""

import asyncio
import io
import json
import subprocess
import sys
import threading
import time

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
)

from app.core.config import Settings, get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.main import create_app
from app.models.ledger import ApiKey
from app.routers.apikeys import hash_key
from app.services import attachments, pdf_slots
from app.services import chat as chat_service
from app.services.attachments import prepare_attachments

from .test_chat_attachments import READABLE, agent_row, attachment, content, pages_pdf, pdf

WHITE_PAGE = b"1 1 1 rg 0 0 600 240 re f"
LINES = b"40 40 m 400 200 l S"


def _stream(data: bytes, **keys) -> DecodedStreamObject:
    stream = content(data)
    for key, value in keys.items():
        stream[NameObject(f"/{key}")] = value
    return stream


def _image() -> DecodedStreamObject:
    return _stream(
        b"\x40", Type=NameObject("/XObject"), Subtype=NameObject("/Image"),
        Width=NumberObject(1), Height=NumberObject(1), BitsPerComponent=NumberObject(8),
        ColorSpace=NameObject("/DeviceGray"),
    )


def xobject_pdf(pages: list[bytes | None], *, form: bytes | None = None) -> bytes:
    """Pages whose content may draw `/Im` (an image) or `/Fm` (a form that may draw it)."""
    writer = PdfWriter(clone_from=io.BytesIO(
        pages_pdf(*[None if page is None else content(page) for page in pages])))
    image = writer._add_object(_image())
    objects = DictionaryObject({NameObject("/Im"): image})
    if form is not None:
        box = ArrayObject([NumberObject(n) for n in (0, 0, 600, 240)])
        objects[NameObject("/Fm")] = writer._add_object(_stream(
            form, Type=NameObject("/XObject"), Subtype=NameObject("/Form"), BBox=box,
            Matrix=ArrayObject([FloatObject(n) for n in (2, 0, 0, 2, 0, 0)]),
            Resources=DictionaryObject({
                NameObject("/XObject"): DictionaryObject({NameObject("/Im"): image}),
            }),
        ))
    for page in writer.pages:
        page["/Resources"][NameObject("/XObject")] = objects
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


SCAN = b"q 600 0 0 240 0 0 cm /Im Do Q"


def prepared_pdf(data: bytes, name="report.pdf"):
    return prepare_attachments(agent_row("harness"), [attachment(name, data)])


# ── pages that were not read ─────────────────────────────────────────────────


def test_text_and_scanned_pages_are_accepted_and_the_scanned_ones_are_named():
    result = prepared_pdf(xobject_pdf([READABLE, READABLE, SCAN, SCAN, SCAN, READABLE, LINES]))
    assert result.metadata == [{
        "name": "report.pdf", "media_type": "application/pdf",
        "size": result.metadata[0]["size"], "delivery": "pdf_text",
        "pages": 7, "unread_pages": {"image": [3, 4, 5], "no_text": [7]},
    }]
    prompt = result.prompt("What does page 4 say?")
    assert prompt.count("file-code-732") == 3
    # said once for the whole file, and again where the pages would have been
    assert "pages 3-5 (scans or images)" in prompt and "page 7 (no readable text)" in prompt
    assert "do not guess" in prompt
    second, third = prompt.index("file-code-732", prompt.index("file-code-732") + 1), \
        prompt.rindex("file-code-732")
    assert second < prompt.index("[Pages 3-5 were not read: scans or images]") < third
    assert third < prompt.index("[Page 7 was not read: no readable text]")


def test_a_pdf_read_in_full_says_nothing_about_unread_pages():
    result = prepared_pdf(pages_pdf(content(READABLE), None, content(b"")))
    assert "unread_pages" not in result.metadata[0] and "pages" not in result.metadata[0]
    assert "not read" not in result.prompt("")


@pytest.mark.parametrize("blank", [
    b"", b"q Q", WHITE_PAGE, b"1 g 0 0 600 240 re f", b"0 0 0 0 k 0 0 600 240 re f",
    b"q 0 0 600 240 re W n Q", b"BT /F1 9 Tf 9 9 Td ( ) Tj ET",
    b"/Cs cs 1 1 1 sc 0 0 600 240 re f",
], ids=["empty", "state only", "white", "white gray", "white cmyk", "clip", "space", "white icc"])
def test_a_blank_page_is_not_an_unread_page(blank):
    assert "unread_pages" not in prepared_pdf(
        pages_pdf(content(READABLE), content(blank))).metadata[0]


@pytest.mark.parametrize(("page", "form", "kind"), [
    (SCAN, None, "image"),
    (b"q 600 0 0 240 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \xff EI Q", None, "image"),
    # a scanner that stores the page in strips
    (b"q 600 0 0 80 0 0 cm /Im Do Q q 600 0 0 80 0 80 cm /Im Do Q", None, "image"),
    (b"/Fm Do", b"q 300 0 0 120 0 0 cm /Im Do Q", "image"),
    # a logo alone, a drawing, a white stroke after a dark one: nobody can tell
    (b"q 60 0 0 24 0 0 cm /Im Do Q", None, "no_text"),
    (LINES, None, "no_text"),
    (b"1 1 1 rg 0 0 9 9 re f 0 g 9 9 9 9 re f", None, "no_text"),
    (b"q 1 g Q 0 0 600 240 re f", None, "no_text"),
    (b"/Fm Do", LINES, "no_text"),
    (b"/Missing Do", None, "no_text"),
])
def test_a_page_without_text_is_an_image_or_said_to_have_no_readable_text(page, form, kind):
    assert prepared_pdf(xobject_pdf([READABLE, page], form=form)).metadata[0]["unread_pages"] == {
        kind: [2],
    }


@pytest.mark.parametrize(("subtype", "flags", "unread"), [
    ("/Widget", 4, True), ("/Link", 4, False), ("/Widget", 2, False),
])
def test_a_page_with_only_a_filled_in_form_has_no_readable_text(subtype, flags, unread):
    writer = PdfWriter(clone_from=io.BytesIO(pages_pdf(content(READABLE), None)))
    look = writer._add_object(_stream(LINES, Subtype=NameObject("/Form")))
    writer.pages[1][NameObject("/Annots")] = ArrayObject([writer._add_object(DictionaryObject({
        NameObject("/Subtype"): NameObject(subtype), NameObject("/F"): NumberObject(flags),
        NameObject("/AP"): DictionaryObject({NameObject("/N"): look}),
    }))])
    buffer = io.BytesIO()
    writer.write(buffer)
    found = prepared_pdf(buffer.getvalue()).metadata[0].get("unread_pages")
    assert found == ({"no_text": [2]} if unread else None)


def test_forms_that_draw_each_other_end_as_no_readable_text():
    data = xobject_pdf([READABLE, b"/Fm Do"], form=b"/Fm Do /Fm Do")
    writer = PdfWriter(clone_from=io.BytesIO(data))
    form = writer.pages[1]["/Resources"]["/XObject"]["/Fm"]
    form[NameObject("/Resources")] = writer.pages[1]["/Resources"]
    buffer = io.BytesIO()
    writer.write(buffer)
    assert len(PdfReader(io.BytesIO(buffer.getvalue())).pages) == 2
    assert prepared_pdf(buffer.getvalue()).metadata[0]["unread_pages"] == {"no_text": [2]}


@pytest.mark.parametrize("pages", [[SCAN, SCAN], [SCAN, None], [LINES], [None]])
def test_a_pdf_without_any_text_is_still_refused(pages):
    with pytest.raises(AppError) as exc:
        prepared_pdf(xobject_pdf(pages))
    assert exc.value.code == "chat.attachment_pdf_text_unavailable"


def test_a_native_agent_gets_every_page_so_nothing_is_unread():
    result = prepare_attachments(
        agent_row(), [attachment("report.pdf", xobject_pdf([READABLE, SCAN]))])
    assert result.metadata[0]["delivery"] == "native"
    assert "unread_pages" not in result.metadata[0]


def test_a_real_scanned_page_between_text_pages():
    scan = io.BytesIO()
    Image.new("RGB", (30, 20), "navy").save(scan, format="PDF")
    writer = PdfWriter(clone_from=io.BytesIO(pdf()))
    writer.append(io.BytesIO(scan.getvalue()))
    buffer = io.BytesIO()
    writer.write(buffer)
    assert prepared_pdf(buffer.getvalue()).metadata[0]["unread_pages"] == {"image": [2]}


# ── what each entrance says ──────────────────────────────────────────────────


def _key(name: str) -> dict[str, str]:
    with SessionLocal() as db:
        db.add(ApiKey(workspace_id="default", name=name, prefix=name[:8], key_hash=hash_key(name)))
        db.commit()
    return {"X-Api-Key": name}


def _body(*files) -> dict:
    return {"prompt": "read", "attachments": [item.model_dump() for item in files]}


@pytest.fixture
def answering(monkeypatch):
    """Agents that answer without AWS."""
    from app.routers import agents, public_api

    def answer(*_args, **_kwargs):
        return {"text": "ok", "session_id": "s" * 36}

    def events(*_args, **_kwargs):
        yield {"event": "delta", "data": {"text": "ok"}}

    monkeypatch.setattr(public_api, "invoke_agent_text", answer)
    monkeypatch.setattr(agents, "invoke_agent_text", answer)
    monkeypatch.setattr(chat_service, "_harness_events", events)
    return TestClient(create_app())


def _sse(text: str, event: str) -> dict:
    block = next(b for b in text.split("\n\n") if b.startswith(f"event: {event}\n"))
    return json.loads(block.split("data: ", 1)[1].split("\n")[0])


def test_every_entrance_and_the_history_name_the_unread_pages(answering):
    row = agent_row("harness")
    body = _body(attachment("report.pdf", xobject_pdf([READABLE, SCAN])))
    headers = _key("unread-key")
    unread = {"image": [2]}
    for route in (f"/v1/agents/{row.id}/invoke", f"/api/agents/{row.id}/invoke"):
        answer = answering.post(route, json=body, headers=headers)
        assert answer.status_code == 200, answer.text
        assert answer.json()["attachments"][0]["unread_pages"] == unread
    for route in (f"/v1/agents/{row.id}/invoke-stream", f"/api/chat/{row.id}"):
        meta = _sse(answering.post(route, json=body, headers=headers).text, "meta")
        assert meta["attachments"][0]["unread_pages"] == unread
    history = answering.get(
        f"/api/chat/{row.id}/history", params={"session_id": meta["session_id"]}).json()
    assert history["messages"][0]["attachments"][0]["unread_pages"] == unread


def test_a_v1_answer_without_files_has_no_attachments_field(answering):
    row = agent_row("harness")
    answer = answering.post(
        f"/v1/agents/{row.id}/invoke", json={"prompt": "hi"}, headers=_key("plain-key"))
    assert "attachments" not in answer.json()


# ── how many are parsed at once ──────────────────────────────────────────────


def limits(monkeypatch, total: int, per_caller: int, wait_s: float = 0) -> None:
    monkeypatch.setattr(get_settings(), "attachment_pdf_max_concurrent", total)
    monkeypatch.setattr(get_settings(), "attachment_pdf_max_per_caller", per_caller)
    monkeypatch.setattr(get_settings(), "attachment_pdf_wait_s", wait_s)


@pytest.fixture
def parser_waits(monkeypatch):
    """A parser that answers only once the test lets it."""
    started, finish = threading.Semaphore(0), threading.Event()

    def inspect(_data, *, extract, name):
        started.release()
        assert finish.wait(20)
        return {"text": "ok", "pages": 1, "unread": {}}

    monkeypatch.setattr(attachments, "_inspect_pdf", inspect)
    yield started, finish
    finish.set()


def _in_thread(fn) -> tuple[threading.Thread, list]:
    out: list = []
    thread = threading.Thread(target=lambda: out.append(fn()))
    thread.start()
    return thread, out


def slow_pdf() -> bytes:
    """Small, and more work than the parser is given."""
    return pages_pdf(content(b"BT /F1 1 Tf 1 0 0 1 3 4 Tm (ab) Tj ET\n" * 600_000).flate_encode())


def test_slow_pdfs_beyond_the_limit_are_refused_at_once_and_their_places_come_back(monkeypatch):
    """The real parser, on files that keep it busy for seconds."""
    limits(monkeypatch, 2, 2)
    row, data = agent_row("harness"), slow_pdf()

    def send(caller: str) -> tuple[str, float]:
        started = time.monotonic()
        with pytest.raises(AppError) as exc:
            prepare_attachments(
                row, [attachment("x.pdf", data)], place=pdf_slots.take(caller))
        return exc.value.code, time.monotonic() - started

    threads = [_in_thread(lambda i=i: send(f"user:{i}")) for i in range(2)]
    deadline = time.monotonic() + 5
    while pdf_slots.in_use() < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    code, took = send("user:3")
    assert code == "chat.attachment_pdf_busy"
    assert took < 0.5
    for thread, out in threads:
        thread.join(30)
        assert out[0][0] == "chat.attachment_pdf_unreadable"
    assert pdf_slots.in_use() == 0
    assert prepare_attachments(row, [attachment("x.pdf", pdf())])


def test_one_caller_cannot_take_every_place(answering, monkeypatch, parser_waits):
    limits(monkeypatch, 3, 1)
    started, finish = parser_waits
    row = agent_row("harness")
    url, body = f"/v1/agents/{row.id}/invoke", _body(attachment("x.pdf", pdf()))
    first, second = _key("first-key"), _key("second-key")
    thread, out = _in_thread(lambda: answering.post(url, json=body, headers=first))
    assert started.acquire(timeout=10)
    refused = answering.post(url, json=body, headers=first)
    assert refused.status_code == 429
    assert refused.json() == {
        "code": "chat.attachment_pdf_caller_busy",
        "message": refused.json()["message"],
        "detail": {"retry_after_seconds": pdf_slots.RETRY_AFTER_S},
    }
    assert refused.headers["Retry-After"] == str(pdf_slots.RETRY_AFTER_S)
    # a file that is not a PDF is not held up
    assert answering.post(
        url, json=_body(attachment("x.txt", b"hi")), headers=first).status_code == 200
    # nor is another key, nor the person in the console (chat and invoke are one person)
    other, other_out = _in_thread(lambda: answering.post(url, json=body, headers=second))
    assert started.acquire(timeout=10)
    console, console_out = _in_thread(lambda: answering.post(f"/api/chat/{row.id}", json=body))
    assert started.acquire(timeout=10)
    for route in (f"/api/agents/{row.id}/invoke", f"/api/chat/{row.id}"):
        assert answering.post(route, json=body).json()["code"] == "chat.attachment_pdf_caller_busy"
    # now every place is taken: a third key meets the limit of the whole backend
    full = answering.post(url + "-stream", json=body, headers=_key("third-key"))
    assert (full.status_code, full.json()["code"]) == (429, "chat.attachment_pdf_busy")
    finish.set()
    for running, answers in ((thread, out), (other, other_out), (console, console_out)):
        running.join(20)
        assert answers[0].status_code == 200
    assert pdf_slots.in_use() == 0


def test_a_message_with_several_pdfs_takes_one_place(monkeypatch):
    limits(monkeypatch, 1, 1)
    files = [attachment(f"{i}.pdf", pdf(f"file-{i}")) for i in range(5)]
    prompt = prepare_attachments(agent_row("harness"), files).prompt("")
    assert all(f"file-{i}" in prompt for i in range(5))
    assert pdf_slots.in_use() == 0


@pytest.mark.parametrize("failure", [
    subprocess.TimeoutExpired("parser", 8), OSError("cannot fork"), RuntimeError("unexpected"),
    "crash",
])
def test_the_place_comes_back_however_the_parser_ends(monkeypatch, failure):
    limits(monkeypatch, 1, 1)
    run = subprocess.run

    def parser(*_args, **kwargs):
        if failure == "crash":  # killed by a signal, as the CPU limit does
            return run([sys.executable, "-c", "import os; os.kill(os.getpid(), 9)"], **kwargs)
        raise failure

    monkeypatch.setattr(attachments.subprocess, "run", parser)
    with pytest.raises((AppError, RuntimeError)):
        prepare_attachments(agent_row("harness"), [attachment("x.pdf", pdf())])
    assert pdf_slots.in_use() == 0


@pytest.mark.parametrize(("cores", "total", "per_caller"), [
    (1, 4, 2), (2, 4, 2), (4, 8, 4), (8, 16, 8), (64, 16, 8),
])
def test_the_default_limits_follow_the_cores(monkeypatch, cores, total, per_caller):
    limits(monkeypatch, 0, 0)
    monkeypatch.setattr(pdf_slots, "_cores", lambda: cores)
    assert pdf_slots.limits() == (total, per_caller)


def test_a_limit_an_operator_sets_wins(monkeypatch):
    monkeypatch.setattr(pdf_slots, "_cores", lambda: 64)
    limits(monkeypatch, 3, 0)
    assert pdf_slots.limits() == (3, 2)
    limits(monkeypatch, 1, 5)  # one caller never gets more than there is
    assert pdf_slots.limits() == (1, 1)
    monkeypatch.setenv("LAUNCHPAD_ATTACHMENT_PDF_MAX_CONCURRENT", "33")
    with pytest.raises(ValueError):  # the other routes need threads too
        Settings()


# ── waiting for a turn ───────────────────────────────────────────────────────


class Client:
    """The part of a request that waiting looks at: whether its client is still there."""

    def __init__(self) -> None:
        self.left = asyncio.Event()

    async def receive(self) -> dict:
        await self.left.wait()
        return {"type": "http.disconnect"}


PDF_FILE = [attachment("x.pdf", b"%PDF-")]


def turn(caller: str, work=lambda place: None, client: Client | None = None) -> asyncio.Task:
    return asyncio.create_task(
        pdf_slots.in_turn(client or Client(), caller, PDF_FILE, work))


async def until(condition) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


def code_of(task: asyncio.Task) -> str:
    return task.exception().code


@pytest.fixture(autouse=True)
def nothing_left_behind():
    yield
    assert (pdf_slots.in_use(), pdf_slots.waiting()) == (0, 0)


def test_a_freed_place_goes_to_the_first_in_line_and_not_to_a_newcomer(monkeypatch):
    limits(monkeypatch, 1, 1, wait_s=5)

    async def scene():
        order: list[str] = []

        def work(name):
            return lambda place: order.append(name)

        first = pdf_slots.take("user:0")
        waiting = []
        for i in range(1, 4):
            waiting.append(turn(f"user:{i}", work(i)))
            await until(lambda i=i: pdf_slots.waiting() == i)
        first.release()  # before the loop runs again, so a newcomer could slip in
        with pytest.raises(AppError) as exc:
            pdf_slots.take("user:new")
        assert exc.value.code == "chat.attachment_pdf_busy"
        await asyncio.wait_for(asyncio.gather(*waiting), 5)
        assert order == [1, 2, 3]

    asyncio.run(scene())


def test_a_message_that_waited_long_enough_is_refused_and_leaves_the_line(monkeypatch):
    limits(monkeypatch, 1, 1, wait_s=0.2)

    async def scene():
        with pdf_slots.take("user:0"):
            started = time.monotonic()
            task = turn("user:1")
            await asyncio.wait({task})
            assert 0.15 < time.monotonic() - started < 2
            assert code_of(task) == "chat.attachment_pdf_busy"
            assert pdf_slots.waiting() == 0

    asyncio.run(scene())


def test_the_line_is_bounded_and_the_next_one_is_refused_at_once(monkeypatch):
    limits(monkeypatch, 1, 1, wait_s=5)

    async def scene():
        place = pdf_slots.take("user:0")
        full = pdf_slots.WAITING_PER_PLACE
        waiting = [turn(f"user:{i}") for i in range(1, full + 1)]
        await until(lambda: pdf_slots.waiting() == full)
        late = turn("user:late")
        await asyncio.wait({late}, timeout=1)
        assert code_of(late) == "chat.attachment_pdf_busy"
        place.release()
        await asyncio.wait_for(asyncio.gather(*waiting), 5)

    asyncio.run(scene())


def test_what_a_caller_has_waiting_counts_towards_their_own_limit(monkeypatch):
    limits(monkeypatch, 2, 2, wait_s=5)

    async def scene():
        places = [pdf_slots.take("user:a"), pdf_slots.take("user:b")]
        waiting = turn("user:a")
        await until(lambda: pdf_slots.waiting() == 1)
        more = turn("user:a")  # one being read and one in line: that is their share
        await asyncio.wait({more}, timeout=1)
        assert code_of(more) == "chat.attachment_pdf_caller_busy"
        for place in places:
            place.release()
        await asyncio.wait_for(waiting, 5)

    asyncio.run(scene())


def test_a_client_that_leaves_gives_up_its_turn_at_once(monkeypatch):
    limits(monkeypatch, 1, 1, wait_s=5)

    async def scene():
        place = pdf_slots.take("user:0")
        client, ran = Client(), []
        gone = turn("user:1", ran.append, client)
        still = turn("user:2", ran.append)
        await until(lambda: pdf_slots.waiting() == 2)
        client.left.set()
        await asyncio.wait({gone}, timeout=1)
        assert gone.done() and pdf_slots.waiting() == 1
        place.release()
        await asyncio.wait_for(still, 5)
        assert len(ran) == 1

    asyncio.run(scene())


@pytest.mark.parametrize("how", ["left", "cancelled"])
def test_a_place_given_to_someone_who_just_went_is_passed_on(monkeypatch, how):
    limits(monkeypatch, 1, 1, wait_s=5)

    async def scene():
        place, client, ran = pdf_slots.take("user:0"), Client(), []
        gone = turn("user:1", ran.append, client)
        still = turn("user:2", ran.append)
        await until(lambda: pdf_slots.waiting() == 2)
        place.release()  # user:1 has the place now, and has not noticed
        if how == "left":
            client.left.set()
        else:
            gone.cancel()
        await asyncio.wait({gone}, timeout=1)
        await asyncio.wait_for(still, 5)
        assert len(ran) == 1  # only the one who is still there

    asyncio.run(scene())


def test_the_place_comes_back_when_the_route_fails_before_the_files(monkeypatch):
    limits(monkeypatch, 1, 1)
    client = TestClient(create_app())
    body, headers = _body(attachment("x.pdf", pdf())), _key("missing-agent")
    for route in ("/v1/agents/none/invoke", "/v1/agents/none/invoke-stream",
                  "/api/agents/none/invoke", "/api/chat/none"):
        assert client.post(route, json=body, headers=headers).status_code == 404
        assert pdf_slots.in_use() == 0


def test_the_place_is_free_while_the_agent_answers(monkeypatch):
    from app.routers import public_api

    limits(monkeypatch, 1, 1)
    held = []
    monkeypatch.setattr(public_api, "invoke_agent_text", lambda *_a, **_k: (
        held.append(pdf_slots.in_use()), {"text": "ok", "session_id": "s" * 36})[1])
    url = f"/v1/agents/{agent_row('harness').id}/invoke"
    TestClient(create_app()).post(
        url, json=_body(attachment("x.pdf", pdf())), headers=_key("answering"))
    assert held == [0]


def test_a_class_that_sends_at_the_same_moment_is_served_and_waiting_takes_no_thread(
    answering, monkeypatch,
):
    """30 people on a 4-core machine's limits; other routes answer meanwhile, with fewer
    threads than there are messages waiting."""
    limits(monkeypatch, 8, 4, wait_s=3)
    row = agent_row("harness")
    keys = [_key(f"class-{i:02}") for i in range(30)]
    body = _body(attachment("x.pdf", pdf()))
    parsing = [0, 0]
    guard = threading.Lock()

    def inspect(_data, *, extract, name):
        with guard:
            parsing[0] += 1
            parsing[1] = max(parsing)
        time.sleep(0.2)
        with guard:
            parsing[0] -= 1
        return {"text": "ok", "pages": 1}

    monkeypatch.setattr(attachments, "_inspect_pdf", inspect)

    async def scene():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 12
        transport = httpx.ASGITransport(app=answering.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            sent = [asyncio.create_task(client.post(
                f"/v1/agents/{row.id}/invoke", json=body, headers=key)) for key in keys]
            await until(lambda: pdf_slots.waiting() >= 15)
            started = time.monotonic()
            listed = await client.get("/v1/agents", headers=keys[0])
            took = time.monotonic() - started
            still_waiting = pdf_slots.waiting()
            return listed.status_code, took, still_waiting, await asyncio.gather(*sent)

    status, _took, still_waiting, answers = asyncio.run(scene())
    assert status == 200 and still_waiting > 0  # answered before the line was served
    assert [a.status_code for a in answers] == [200] * 30
    assert parsing[1] <= 8


def test_the_parser_starts_without_the_backend():
    """A place is held while the parser starts, so it must not import the web app."""
    code = (
        "import sys, app.services.attachment_pdf\n"
        "print(sorted({'fastapi', 'botocore', 'sqlalchemy', 'pydantic'} & set(sys.modules)))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"
