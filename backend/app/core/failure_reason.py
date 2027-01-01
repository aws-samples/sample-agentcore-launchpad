"""One sentence out of a stored failure, for a list that says what broke and where.

The ledger keeps a failure as it was raised: the exception class, AWS's "An error occurred
(…) when calling …", lists, paths, ARNs. :func:`short_reason` keeps the sentence a person
acts on and hides what a landing page must not repeat: credentials, and the addresses of
machines, accounts and files. The page that owns the resource still shows the whole error.
"""

import re
from collections.abc import Iterable

from app.core.url_credentials import mask_text

MAX_CHARS = 140
HIDDEN = "…"
# a stored error is one exception; anything longer is a dump whose end nobody reads here
_SCAN_CHARS = 20_000

_CLASS = re.compile(r"^(?:[A-Za-z_][\w.]*\s*:\s+)(?=\S)")
_CLASS_ONLY = re.compile(r"^([A-Za-z_][\w.]*)\s*:?\s*$")
_BOTO = re.compile(
    r"An error occurred \([^)]{0,80}\) when calling the \w+ operation(?: \([^)]{0,80}\))?:\s*")
_LIST = re.compile(r"\['.*?'\]", re.DOTALL)

# Hidden in this order: the wider shapes first, so a part of one is never left standing.
_PRIVATE: tuple[re.Pattern[str], ...] = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"-----BEGIN [^-]*-----.*?(?:-----END [^-]*-----|\Z)",
    r"\b(?:bearer|basic)\s+[\w.~+/=-]+",
    # `api_key=…`, `"client_secret": "…"`, `password: '…'`
    r"""[\w-]{0,40}(?:secret|token|passw(?:or)?d|pwd|api[_-]?key|access[_-]?key|credential|authorization)"""
    r"""[\w-]{0,40}["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;)}\]]+)""",
    r"[a-z][a-z0-9+.-]*://[^\s\"'`<>)\]}]+",  # an address, whatever its scheme
    r"\barn:[\w-]+:[^\s\"'`,;)\]}]+",
    r"[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+",  # an e-mail address
    r"@?sha256:[0-9a-f]+",
    r"\beyJ[\w-]+\.[\w-]+(?:\.[\w-]*)?",  # a JWT
    r"\b(?:AKIA|ASIA)[0-9A-Z]{12,}",
    r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?::\d+|/\d+)?(?![\d.])",
    r"(?<![\w:])(?:[0-9a-f]{1,4}:+){2,}[0-9a-f:]*[0-9a-f](?![\w:])",
    r"\blocalhost(?::\d+)?",
    r"\b(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:internal|local|localdomain|corp|lan|intra|aws|com|net|org|io|dev|cn|cloud)\b(?::\d+)?",
    r"(?<![\w.~])~?/(?:[\w.@+-]+/)+[\w.@+-]*",  # a file
    r"(?<!\d)\d{12}(?!\d)",  # an AWS account
    # an opaque value: long, no separators a word would have, letters and digits mixed
    r"(?<![\w+/=])(?=[a-z+/=_]*\d)(?=[\d+/=_]*[a-z])[a-z0-9+/=_]{32,}",
))


def short_reason(error: str | None, known: Iterable[str] = ()) -> str | None:
    """``error`` as one short sentence without anything private; None without one.
    ``known``: addresses it may quote (``url_credentials.spec_addresses``), so that a
    password which ends a URL in a text is found too."""
    # hidden before anything is cut: half a URL has no "@" to find a password by
    text = " ".join(mask_text(error or "", known)[:_SCAN_CHARS].split())
    if not text:
        return None
    if only := _CLASS_ONLY.match(text):
        return only[1][:MAX_CHARS]
    text = _BOTO.sub("", _CLASS.sub("", text, count=1))
    text = _LIST.sub(f"[{HIDDEN}]", text)
    for pattern in _PRIVATE:
        text = pattern.sub(HIDDEN, text)
    text = re.sub(rf"{HIDDEN}(?:[\s:/@]*{HIDDEN})+", HIDDEN, text)
    sentence = re.split(r"(?<=[^\s.])\.\s|。", text, maxsplit=1)[0].strip().rstrip(".")
    if len(sentence) > MAX_CHARS:
        sentence = sentence[: MAX_CHARS - 1].rstrip(" ,;:") + HIDDEN
    return sentence or None
