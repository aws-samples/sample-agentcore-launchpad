"""How many PDF attachments the backend parses at once.

Each message with a PDF holds one place while its files are checked, however many PDFs
it carries. There is a limit for the whole backend and one per caller (a signed-in
person, or an API key), so one caller cannot take every place.

When every place is taken a message waits its turn for a few seconds (``in_turn``), first
come, first served, so a class that sends its files at the same moment is served. What is
waiting is bounded too: only so many messages, only so long, and a caller's waiting
messages count towards that caller's own limit. It waits on the event loop, never on one
of the threads every other route runs on, and leaves when its client does. Anything over
a limit is refused with 429.

In-process, like the console's other limits: the backend is a single process.
"""

import asyncio
import os
import threading
from collections import Counter, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Request
from fastapi.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.core.errors import AppError
from app.schemas.attachments import AttachmentInput

# An ordinary PDF takes well under a second and the longest allowed parse is 8 s.
RETRY_AFTER_S = 5
# Messages that may wait for each place: an ordinary PDF takes a fraction of a second, so
# more than this would not be served within the wait anyway.
WAITING_PER_PLACE = 4


@dataclass(eq=False)
class Place:
    """One of the places; ``release`` gives it to the next in line. Releasing twice is
    the same as once. Also a context manager."""

    caller: str | None
    released: bool = False

    def release(self) -> None:
        with _lock:
            if self.released:
                return
            self.released = True
            _free(self.caller)

    def __enter__(self) -> "Place":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


@dataclass(eq=False)
class _Waiter:
    caller: str | None
    loop: asyncio.AbstractEventLoop = field(default_factory=asyncio.get_running_loop)
    called: asyncio.Event = field(default_factory=asyncio.Event)
    place: Place | None = None  # set, under the lock, by whoever gave up theirs


_lock = threading.Lock()
_held: Counter[str | None] = Counter()
_waiting: deque[_Waiter] = deque()


def _cores() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # macOS
        return os.cpu_count() or 1


def limits() -> tuple[int, int]:
    """(whole backend, one caller); a setting of 0 follows the machine's cores.

    Two per core: most of a message's time is not parsing. At most 16, for memory (a
    parser may use 512 MB) and because the backend answers ordinary routes from 40
    threads."""
    settings = get_settings()
    total = settings.attachment_pdf_max_concurrent or min(16, max(4, 2 * _cores()))
    return total, min(total, settings.attachment_pdf_max_per_caller or max(2, total // 2))


def person(username: str, user_id: str | None) -> str:
    """The caller of a console request, whichever route it came in on."""
    return f"user:{user_id or username}"


def api_key(key_id: str) -> str:
    return f"key:{key_id}"


def in_use() -> int:
    with _lock:
        return _held.total()


def waiting() -> int:
    with _lock:
        return len(_waiting)


def has_pdf(files: Iterable[AttachmentInput]) -> bool:
    return any(Path(item.name).suffix.lower() == ".pdf" for item in files)


def _refused(code: str, message: str) -> AppError:
    return AppError(
        code, message, {"retry_after_seconds": RETRY_AFTER_S}, status_code=429,
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )


def _busy() -> AppError:
    return _refused(
        "chat.attachment_pdf_busy",
        "Too many PDF attachments are being read right now. Try again in a few seconds.",
    )


# ── under the lock ───────────────────────────────────────────────────────────


def _free(caller: str | None) -> None:
    """A place is empty again. The first in line has it at once, in the same step, so
    there is never a free one for a newcomer to take while others wait."""
    _held[caller] -= 1
    if not _held[caller]:
        del _held[caller]
    while _waiting:
        waiter = _waiting.popleft()
        try:
            waiter.loop.call_soon_threadsafe(waiter.called.set)
        except RuntimeError:  # its event loop is gone, and the request with it
            continue
        _held[waiter.caller] += 1
        waiter.place = Place(waiter.caller)
        return


def _take(caller: str | None) -> Place | None:
    """A place, or None when all are taken. Refuses a caller who has their share,
    counting what they already have waiting."""
    total, per_caller = limits()
    own = _held[caller] + sum(waiter.caller == caller for waiter in _waiting)
    if caller is not None and own >= per_caller:
        raise _refused(
            "chat.attachment_pdf_caller_busy",
            "Your other PDF attachments are still being read. Try again in a few seconds.",
        )
    if _held.total() >= total:  # always so while anyone is waiting: see _free
        return None
    _held[caller] += 1
    return Place(caller)


# ── taking a place ───────────────────────────────────────────────────────────


def take(caller: str | None) -> Place:
    """A place now, or `AppError` 429."""
    with _lock:
        place = _take(caller)
    if place is None:
        raise _busy()
    return place


async def _wait_for_place(request: Request, caller: str | None) -> Place:
    wait_s = get_settings().attachment_pdf_wait_s
    with _lock:
        place = _take(caller)
        if place is not None:
            return place
        if wait_s <= 0 or len(_waiting) >= WAITING_PER_PLACE * limits()[0]:
            raise _busy()
        waiter = _Waiter(caller)
        _waiting.append(waiter)
    called = asyncio.ensure_future(waiter.called.wait())
    left = asyncio.ensure_future(_client_left(request))
    served = False
    try:
        await asyncio.wait({called, left}, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
        served = not left.done()
    finally:
        called.cancel()
        left.cancel()
        with _lock:
            place = waiter.place
            if place is None:
                _waiting.remove(waiter)
        # given a place just as the client left or the request was cancelled: pass it on
        if place is not None and not served:
            place.release()
    if place is None or not served:
        raise _busy()
    return place


async def _client_left(request: Request) -> None:
    """Returns when the client has closed the connection (the body is read by now)."""
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def in_turn[T](
    request: Request, caller: str, files: list[AttachmentInput],
    handler: Callable[[Place | None], T],
) -> T:
    """Run a route's blocking ``handler`` in a thread, as FastAPI runs a plain ``def``
    route; when ``files`` has a PDF, only once there is a place for it. The handler gets
    the place and gives it back as soon as the files are checked."""
    if not has_pdf(files):
        return await run_in_threadpool(handler, None)
    with await _wait_for_place(request, caller) as place:
        return await run_in_threadpool(handler, place)
