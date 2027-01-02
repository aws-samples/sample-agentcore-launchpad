"""How many PDF attachments the backend parses at once.

Each message with a PDF holds one place while its files are checked, however many PDFs
it carries. There is a limit for the whole backend and one per caller (a signed-in
person, or an API key), so one caller cannot take every place. A message over a limit
is refused at once with 429 and never waits: requests that wait for a parser would use
up the threads every other route runs on.

In-process, like the console's other limits: the backend is a single process.
"""

import os
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager

from app.core.config import get_settings
from app.core.errors import AppError

# An ordinary PDF takes well under a second and the longest allowed parse is 8 s.
RETRY_AFTER_S = 5

_lock = threading.Lock()
_held: Counter[str | None] = Counter()


def _cores() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # macOS
        return os.cpu_count() or 1


def limits() -> tuple[int, int]:
    """(whole backend, one caller); a setting of 0 follows the machine's cores.

    Two per core: most of a message's time is not parsing, and people who send at the
    same moment should not be refused. At most 16, for memory (a parser may use 512 MB)
    and because the backend answers ordinary routes from 40 threads."""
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


def _refused(code: str, message: str) -> AppError:
    return AppError(
        code, message, {"retry_after_seconds": RETRY_AFTER_S}, status_code=429,
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )


@contextmanager
def hold(caller: str | None) -> Iterator[None]:
    """One place for the block, or `AppError` 429 when there is none."""
    total, per_caller = limits()
    with _lock:
        if caller is not None and _held[caller] >= per_caller:
            raise _refused(
                "chat.attachment_pdf_caller_busy",
                "Your other PDF attachments are still being read. Try again in a few seconds.",
            )
        if _held.total() >= total:
            raise _refused(
                "chat.attachment_pdf_busy",
                "Too many PDF attachments are being read right now. Try again in a few seconds.",
            )
        _held[caller] += 1
    try:
        yield
    finally:
        with _lock:
            _held[caller] -= 1
            if not _held[caller]:
                del _held[caller]
