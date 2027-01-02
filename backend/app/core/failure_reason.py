"""One sentence out of a stored failure, for a list that says what broke and where.

The ledger keeps a failure as it was raised: the exception class, AWS's "An error occurred
(…) when calling …", lists, paths, ARNs. :func:`short_reason` keeps the sentence a person
acts on and hides what a landing page must not repeat: credentials, and the addresses of
machines, accounts and files. The page that owns the resource still shows the whole error.

No pattern knows every way to write a secret, so what an error only *quotes* goes whole: the
value AWS echoes (``Value '…' at 'x'``), a JSON object, a list, and a quoted word that is not
plainly a name from code. Bare text is then searched for the known shapes, after
``url_credentials.mask_text`` and ``redaction.redact`` hid what they hide everywhere.
"""

import re
from collections.abc import Callable, Iterable

from app.core.redaction import redact
from app.core.url_credentials import mask_text

MAX_CHARS = 140
HIDDEN = "…"
# a stored error is one exception; anything longer is a dump whose end nobody reads here
_SCAN_CHARS = 4_000

_CLASS = re.compile(r"(?<![\w.])[\w.]{0,80}(?:Error|Exception|Failed|Failure|Timeout|Fault|Exit|"
                    r"Interrupt|Warning)\s*:\s+(?=\S)")
_CLASS_ONLY = re.compile(r"^([A-Za-z_][\w.]*)\s*:?\s*$")
_BOTO = re.compile(
    r"An error occurred \([^)]{0,80}\) when calling the \w+ operation(?: \([^)]{0,80}\))?:\s*")

# ── what an error quotes ─────────────────────────────────────────────────────

_ECHOED = re.compile(r"\b(Value) '.*?'(?=\s+at\s+')", re.IGNORECASE)
_ECHOED_CUT = re.compile(rf"\b(Value) '(?!{HIDDEN}').*", re.IGNORECASE)
_OBJECT = re.compile(r"""\{\s*\\*["'](?:.*\}|.*)""")
_LIST = re.compile(r"\['.*?'\]")
_QUOTED = re.compile(r"""(?<!\w)(["'`])((?:(?!\1).){1,400}?)\1(?!\w)""")
# a name from code: no digit, hyphen or slash, which a host or a secret nearly always has
_CODE_NAME = re.compile(r"[A-Za-z_]+(?:\.[A-Za-z_]+)*")
# what these words quote is never private
_NAMES_CODE = re.compile(r"(?:module named|package|requirement|argument|parameter|field|option|"
                         r"flag|tool|method|stage)\s*$", re.IGNORECASE)

# ── secrets ──────────────────────────────────────────────────────────────────

_SECRET_WORD = (r"(?:secret|token(?!s)|passw(?:or)?d|passphrase|pwd|api[ _-]?key|access[ _-]?key|"
                r"credential|authorization|cookie|signature|(?<![a-z])(?:auth|sig)(?![a-z]))")
# An ordinary word after "password", "token", …: a sentence goes on. Any other may be the value.
_ORDINARY = (
    r"(?:about|access|after|already|and|are|argument|arn|as|at|audience|authentication|"
    r"authorization|because|been|before|being|bucket|budget|but|by|can|cannot|client|configured|"
    r"corrupt|could|count|counts|denied|did|disabled|do|does|doesn|empty|endpoint|error|exceeded|"
    r"exchange|expired|expires|expiry|failed|failure|field|fields|for|format|found|from|given|had|"
    r"has|have|header|headers|id|ids|if|in|included|incorrect|invalid|is|isn|issuer|it|its|key|"
    r"keys|length|lifetime|limit|limits|malformed|manager|may|mismatch|missing|must|name|names|"
    r"needs|no|none|not|null|of|on|only|or|parameter|parameters|per|permission|permissions|policy|"
    r"provided|provider|quota|rate|refresh|refused|rejected|request|requests|required|response|"
    r"revoked|rotation|scope|scopes|server|service|session|set|should|signature|size|store|"
    r"supplied|than|that|the|this|to|too|type|types|unauthorized|unavailable|unknown|unsupported|"
    r"usage|used|user|using|valid|validation|value|values|vault|verification|was|were|when|which|"
    r"while|will|with|would|wrong)(?![\w-])")
_SECRETS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), shown) for pattern, shown in (
        (r"-----BEGIN [^-]*-----.*", HIDDEN),  # one cut before its end; a whole one is gone
        # `api_key=…`, `\"client_secret\": \"…\"`, `Cookie: a=…; b=…`, `Authorization: Basic …`
        (rf"""[\w-]{{0,40}}{_SECRET_WORD}[\w-]{{0,40}}(?:\\*["'])?\s*[:=]\s*(?:"""
         r"""\\*"[^"]*"|\\*'[^']*'|(?:(?:bearer|basic|digest|token|aws4-hmac-sha256)\s+)?"""
         r"""[^\s,;)}\]]+(?:;\s*[\w.-]+=[^\s;,]*)*)""", HIDDEN),
        # "password hunter2", "API key provided: …", "secret key is '…'"
        (rf"""(?<![\w-])({_SECRET_WORD}(?: key)?)\s+(?:(?:is|was|provided|supplied|given|value)"""
         rf"""\s*[:=]?\s*)?(?:\\*(["'])(?:(?!\2).)*\2|(?!{_ORDINARY}|{HIDDEN})"""
         r"""[\w.+/=~!@#$%^&*-]{3,})""", rf"\1 {HIDDEN}"),
        (rf"\b(?:bearer|basic)\s+(?!{_ORDINARY})[\w.~+/=-]+", HIDDEN),
        # issued with a prefix that says what they are
        (r"(?<![a-z0-9])(?:(?:sk|pk|rk)[-_][\w-]{8,}|xox[a-z]-[\w-]+|gh[a-z]_\w{8,}|"
         r"github_pat_\w+|glpat-[\w-]+|AIza[\w-]{10,}|hf_\w{8,}|npm_\w{10,}|pypi-[\w-]{10,}|"
         r"ya29\.[\w-]+|SG\.[\w-]{10,}|ABSK[\w+/=]{10,}|bedrock-api-key-[\w+/=-]+|"
         r"(?:AKIA|ASIA)[0-9A-Z]{12,}|eyJ[\w-]{10,}(?:\.[\w-]*){0,2})", HIDDEN),
    ))

# ── addresses ────────────────────────────────────────────────────────────────

_ADDRESSES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), shown) for pattern, shown in (
        (r"(?<![a-z0-9])[a-z][a-z0-9+.-]{0,30}://[^\s\"'`<>)\]}]+", HIDDEN),
        (r"\barn:[\w-]+:[^\s\"'`,;)\]}]+", HIDDEN),
        (r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]+(?:\.[\w-]+)+", HIDDEN),  # an e-mail address
        (r"@?sha256:[0-9a-f]+", HIDDEN),
        (r"(?<![\d.])\d{1,3}(?:\.\d{1,3}){3}(?::\d+|/\d+)?(?![\d.])", HIDDEN),
        (r"(?<![\w:])(?:[0-9a-f]{1,4}:+){2,}[0-9a-f:]*[0-9a-f](?![\w:])", HIDDEN),
        (r"\blocalhost(?::\d+)?", HIDDEN),
        # "connection to db-prod", "cannot reach db01": only the words say it is a machine
        (r"\b((?:host(?:name)?|server|endpoint|domain|not known|lookup|reach|"
         r"connect(?:ion|ed|ing)?(?: \w+)? (?:to|with|from))(?: (?:the|host|server|name|at))*:? )"
         r"(?=[\w.-]*[\d-])[a-z0-9][\w.-]*(?::\d+)?", rf"\1{HIDDEN}"),
        (r"(?<![\w.-])(?!(?:line|column|col|status|code|error|errno|exit|http|step)\b)"
         r"[a-z][\w-]*:\d{2,5}(?![\w.:-])", HIDDEN),
    ))
# A dotted name with what may follow it: a port, a path, a query. `_dotted` decides.
_DOTTED = re.compile(
    r"(?<![\w.-])([a-z0-9_-]+(?:\.[a-z0-9_-]+)+)(:\d{1,5}(?![\w.]))?([/?][^\s\"'`<>)\]},;]*)?",
    re.IGNORECASE)
_TLDS = frozenset(
    "internal local localdomain corp lan intra private test example aws com net org edu gov mil "
    "info biz dev app cloud tech xyz site online shop website agency systems solutions digital "
    "zone".split())
_FILES = frozenset("py js ts sh md rs so cc pl".split())  # also country codes

_OPAQUE: tuple[re.Pattern[str], ...] = tuple(re.compile(p, re.IGNORECASE) for p in (
    r"(?<![\w.~])~?/(?:[\w.@+-]+/)+[\w.@+-]*",  # a file
    r"(?<!\d)\d{12}(?!\d)",  # an AWS account
    r"(?<![\w-])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?![\w-])",
    r"(?<![\w+/=-])(?=[^\d\s]{0,80}\d)[\w+/=-]{32,}",  # long, letters and digits mixed
))


def _dotted(match: re.Match[str]) -> str:
    """Hidden when it is a host; a version, a file or a name from code stays."""
    name, port, tail = match[1], match[2], match[3]
    end = name.rpartition(".")[2].lower()
    if not end.isalpha() or (end in _FILES and not tail):
        return match[0]
    return HIDDEN if port or tail or end in _TLDS or len(end) == 2 else match[0]


def _quoted(match: re.Match[str]) -> str:
    inner = match[2]
    plain = (_CODE_NAME.fullmatch(inner) or " " in inner
             or _NAMES_CODE.search(match.string[max(0, match.start() - 24):match.start()]))
    return match[0] if plain else f"{match[1]}{HIDDEN}{match[1]}"


def _hide(text: str) -> str:
    text = _ECHOED.sub(rf"\1 '{HIDDEN}'", text)
    text = _ECHOED_CUT.sub(rf"\1 '{HIDDEN}'", text)
    text = _OBJECT.sub(f"{{{HIDDEN}}}", text)
    text = _LIST.sub(f"[{HIDDEN}]", text)
    for pattern, shown in _SECRETS + _ADDRESSES:
        text = pattern.sub(shown, text)
    steps: tuple[tuple[re.Pattern[str], str | Callable[[re.Match[str]], str]], ...] = (
        (_DOTTED, _dotted), *((pattern, HIDDEN) for pattern in _OPAQUE), (_QUOTED, _quoted))
    for pattern, replace in steps:
        text = pattern.sub(replace, text)
    return re.sub(rf"{HIDDEN}(?:[\s:/@]*{HIDDEN})+", HIDDEN, text)


def short_reason(error: str | None, known: Iterable[str] = ()) -> str | None:
    """``error`` as one short sentence without anything private; None without one.
    ``known``: addresses it may quote (``url_credentials.spec_addresses``), so that a
    password which ends a URL in a text is found too."""
    # hidden before anything is cut: half a URL has no "@" to find a password by
    text = " ".join(redact(mask_text(error or "", known), HIDDEN).split())
    if len(text) > _SCAN_CHARS:  # the cut may leave half a word, which no pattern knows
        text = text[:_SCAN_CHARS].rpartition(" ")[0] or HIDDEN
    if not text:
        return None
    if only := _CLASS_ONLY.match(text):
        return only[1][:MAX_CHARS]
    text = _hide(_BOTO.sub("", _CLASS.sub("", text)))
    sentence = re.split(r"(?<=[^\s.])\.\s|。", text, maxsplit=1)[0].strip().rstrip(".")
    if len(sentence) > MAX_CHARS:
        sentence = sentence[: MAX_CHARS - 1].rstrip(" ,;:") + HIDDEN
    return sentence or None
