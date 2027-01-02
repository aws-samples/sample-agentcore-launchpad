"""Resource-bounded PDF inspection worker; invoked in an isolated child process.

Only normalized text and small diagnostics leave the worker. No document bytes,
paths, tracebacks or parser internals become user-facing error messages.

It imports nothing of the web application: a place among the PDFs parsed at once
(`pdf_slots`) is held while it starts.
"""

import json
import resource
import sys
from io import BytesIO
from itertools import groupby

from app.core.attachment_limits import MAX_FILE_BYTES, MAX_PDF_PAGES, MAX_TEXT_CHARS
from app.services.attachment_pdf_page import IMAGE, NO_TEXT, kind_without_text

UNREAD_REASONS = {IMAGE: "scans or images", NO_TEXT: "no readable text"}


def page_ranges(pages: list[int]) -> str:
    """``[3, 4, 5, 9]`` → ``3-5, 9``."""
    runs = [
        [page for _, page in run]
        for _, run in groupby(enumerate(pages), key=lambda item: item[1] - item[0])
    ]
    return ", ".join(str(r[0]) if len(r) == 1 else f"{r[0]}-{r[-1]}" for r in runs)


def _joined(pages: list[tuple[str, str | None]]) -> str:
    """The text of every page, with a line where pages were not read."""
    parts: list[str] = []
    for kind, run in groupby(enumerate(pages, 1), key=lambda item: item[1][1]):
        found = list(run)
        if kind is None:
            parts.extend(text for _, (text, _) in found if text)
            continue
        numbers = [number for number, _ in found]
        subject = f"Page {numbers[0]} was" if len(numbers) == 1 else \
            f"Pages {page_ranges(numbers)} were"
        parts.append(f"[{subject} not read: {UNREAD_REASONS[kind]}]")
    return "\n\n".join(parts)


def inspect_pdf(data: bytes, *, extract: bool) -> dict:
    from pypdf import PdfReader
    from pypdf.generic import NullObject

    reader = PdfReader(BytesIO(data))
    if reader.is_encrypted:
        return {"error": "pdf_unreadable"}
    if not 0 < len(reader.pages) <= MAX_PDF_PAGES:
        return {"error": "pdf_too_long"}
    if not extract:
        return {"pages": len(reader.pages)}
    pages: list[tuple[str, str | None]] = []  # its text, or why there is none
    size = 0
    for page in reader.pages:
        extracted = page.extract_text() or ""
        text = extracted.strip()
        contents = page.get_contents()
        kind = None
        if not text:
            # pypdf 7 answers "no text" for page content it cannot read, where 6 raised.
            # Such a page must fail the file, not go missing from it.
            if contents is not None:
                _ = contents.operations  # parses the content; raises on a damaged one
            elif "/Contents" in page and not isinstance(page["/Contents"], NullObject | None):
                return {"error": "pdf_unreadable"}
            kind = kind_without_text(page, contents, extracted)
        size += len(text)
        if size > MAX_TEXT_CHARS:
            return {"error": "text_too_large"}
        pages.append((text, kind))
    if not size:
        return {"error": "pdf_text_unavailable"}
    unread = {
        reason: [number for number, (_, kind) in enumerate(pages, 1) if kind == reason]
        for reason in UNREAD_REASONS
    }
    return {
        "text": _joined(pages), "pages": len(pages),
        "unread": {reason: numbers for reason, numbers in unread.items() if numbers},
    }


def main() -> None:
    for which, value in ((resource.RLIMIT_AS, 512 * 1024 * 1024), (resource.RLIMIT_CPU, 5)):
        try:
            resource.setrlimit(which, (value, value))
        except (ValueError, OSError):
            # macOS rejects an RLIMIT_AS below its unlimited hard cap; the CPU
            # ceiling and the parent's 8 s timeout still bound the child
            pass
    try:
        data = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        output = (
            {"error": "too_large"}
            if len(data) > MAX_FILE_BYTES
            else inspect_pdf(data, extract="--extract" in sys.argv)
        )
    except Exception:
        output = {"error": "pdf_unreadable"}
    print(json.dumps(output))


if __name__ == "__main__":
    main()
