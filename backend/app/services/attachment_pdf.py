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

from app.core.attachment_limits import MAX_FILE_BYTES, MAX_PDF_PAGES, MAX_TEXT_CHARS
from app.services.attachment_pdf_page import (
    NO_TEXT,
    has_letters,
    is_damaged,
    kind_with_text,
    kind_without_text,
)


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
    pages: list[tuple[str, str | None]] = []  # its text, and why it is not all there is
    size = 0
    for page in reader.pages:
        extracted = page.extract_text() or ""
        text = extracted.strip()
        contents = page.get_contents()
        if not text:
            # pypdf 7 answers "no text" for page content it cannot read, where 6 raised.
            # Such a page must fail the file, not go missing from it.
            if contents is not None:
                _ = contents.operations  # parses the content; raises on a damaged one
                if not contents.get_data().strip() and is_damaged(page["/Contents"]):
                    return {"error": "pdf_unreadable"}
            elif "/Contents" in page and not isinstance(page["/Contents"], NullObject | None):
                return {"error": "pdf_unreadable"}
            unread = kind_without_text(page, contents, extracted)
        elif not has_letters(text):
            text, unread = "", NO_TEXT
        else:
            unread = kind_with_text(page, contents, text)
        size += len(text)
        if size > MAX_TEXT_CHARS:
            return {"error": "text_too_large"}
        pages.append((text, unread))
    if not size:
        return {"error": "pdf_text_unavailable"}
    return {"pages": len(pages), "read": pages}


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
