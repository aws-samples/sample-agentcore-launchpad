"""How much of a PDF page its extracted text stands for.

A page whose text was read is fine. One without text is blank, an image, or something
nobody can read; one with a little text may still be a scan that carries a header, a page
number or a watermark. Runs in the PDF worker (``attachment_pdf``), inside its CPU and
memory limits.

It follows what the page paints, not how it looks: white paint counts as nothing, and a
page is an image when images cover at least half of it. On a page without text, whatever
it cannot follow is ``NO_TEXT``, never blank, so content is not passed over in silence.
"""

import re
import unicodedata
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any

IMAGE = "image"  # a scan or an image, and no text
MOSTLY_IMAGE = "mostly_image"  # the same with a little text on it, which was read
NO_TEXT = "no_text"  # something is drawn there, without text that can be read

_IMAGE_SHARE = 0.5  # of the page's area
_MAX_OPERATORS = 200_000
_MAX_FORM_DEPTH = 8

# A page that is mostly image counts as read when its text is the page's content and not
# only a stamp on it. Two kinds of text say so; a wide character counts as two.
# Among sample pages the longest one-line watermark between the margins came to 48, and the
# shortest cover or caption that says more than a title to 54. Less than that cannot be told
# from a watermark, and such a page is named as mostly image.
_BODY_TEXT = 54  # level text between the margins
_OCR_TEXT = 10  # invisible or under the image, as OCR leaves it: a short title is enough
_MARGIN = 0.12  # of the page's height, at the top and the bottom
# More different words than any stamp has, and more content than a scanned page needs.
_MUCH_TEXT = 1000
_MUCH_CONTENT = 256 * 1024

_FILLS = {b"f", b"F", b"f*"}
_STROKES = {b"S", b"s"}
_FILL_COLOR = {b"g", b"rg", b"k", b"sc", b"scn"}
_STROKE_COLOR = {b"G", b"RG", b"K", b"SC", b"SCN"}
_OTHER_PAINT = {b"B", b"B*", b"b", b"b*", b"sh"}
_SHOW_TEXT = {b"Tj", b"TJ", b"'", b'"'}
_INVISIBLE = {3, 7}  # text rendering modes

Matrix = tuple[float, float, float, float, float, float]
_IDENTITY: Matrix = (1, 0, 0, 1, 0, 0)


@dataclass(frozen=True)
class _State:
    matrix: Matrix
    white_fill: bool = False
    white_stroke: bool = False
    leading: float = 0
    invisible: bool = False
    wide_codes: bool = False  # a font with two bytes to a character


@dataclass
class _Shown:
    """One run of text: where it starts on the upright page, and how long it is."""

    x: float
    y: float
    level: bool
    codes: bytes
    length: float
    hidden: bool


class _TooMuch(Exception):
    """More content than it is worth following to name a page."""


def _times(m: Matrix, n: Matrix) -> Matrix:
    return (
        m[0] * n[0] + m[1] * n[2], m[0] * n[1] + m[1] * n[3],
        m[2] * n[0] + m[3] * n[2], m[2] * n[1] + m[3] * n[3],
        m[4] * n[0] + m[5] * n[2] + n[4], m[4] * n[1] + m[5] * n[3] + n[5],
    )


def _matrix(operands: Any) -> Matrix:
    a, b, c, d, e, f = (float(n) for n in operands)
    return a, b, c, d, e, f


def _is_white(operator: bytes, operands: list[Any]) -> bool:
    try:
        values = [float(n) for n in operands]
    except (TypeError, ValueError):  # a pattern name
        return False
    if len(values) == 1:  # one component is gray only when the operator says so
        return operator in {b"g", b"G"} and values[0] >= 1
    if len(values) == 3:
        return all(n >= 1 for n in values)
    return len(values) == 4 and not any(values)


def _codes(operands: list[Any]) -> bytes:
    strings: list[Any] = []
    for operand in operands:
        strings.extend(operand if isinstance(operand, list) else [operand])
    return b"".join(
        getattr(s, "original_bytes", None) or (s if isinstance(s, bytes) else s.encode())
        for s in strings if isinstance(s, str | bytes)
    )


class _Page:
    """What a page paints, in the coordinates of the page as people see it."""

    def __init__(self, page: Any) -> None:
        self.reader = page.pdf
        box = page.cropbox
        left, bottom = float(box.left), float(box.bottom)
        width, height = abs(float(box.width)), abs(float(box.height))
        turned: dict[int, Matrix] = {
            0: (1, 0, 0, 1, -left, -bottom),
            90: (0, -1, 1, 0, -bottom, left + width),
            180: (-1, 0, 0, -1, left + width, bottom + height),
            270: (0, 1, -1, 0, bottom + height, -left),
        }
        rotation = int(page.rotation) % 360
        self.upright = turned.get(rotation, turned[0])
        self.width, self.height = (height, width) if rotation in (90, 270) else (width, height)
        self.image_area = 0.0
        self.painted = False  # something other than text
        self.shown: list[_Shown] = []
        self.operators = 0

    def is_image(self) -> bool:
        return self.image_area >= _IMAGE_SHARE * self.width * self.height > 0

    def follow(self, content: Any, resources: Any, state: _State, depth: int = 0) -> None:
        stack: list[_State] = []
        text = line = _IDENTITY
        for operands, operator in content.operations:
            self.operators += 1
            if self.operators > _MAX_OPERATORS:
                raise _TooMuch
            if operator == b"q":
                stack.append(state)
            elif operator == b"Q":
                state = stack.pop() if stack else state
            elif operator == b"cm":
                state = replace(state, matrix=_times(_matrix(operands), state.matrix))
            elif operator in _FILL_COLOR:
                state = replace(state, white_fill=_is_white(operator, operands))
            elif operator in _STROKE_COLOR:
                state = replace(state, white_stroke=_is_white(operator, operands))
            elif operator == b"cs":
                state = replace(state, white_fill=False)
            elif operator == b"CS":
                state = replace(state, white_stroke=False)
            elif operator in _FILLS:
                self.painted |= not state.white_fill
            elif operator in _STROKES:
                self.painted |= not state.white_stroke
            elif operator in _OTHER_PAINT:
                self.painted |= (
                    operator == b"sh" or not (state.white_fill and state.white_stroke)
                )
            elif operator == b"INLINE IMAGE":
                self._image(state)
            elif operator == b"Do":
                self._draw(operands[0], resources, state, depth)
            elif operator == b"BT":
                text = line = _IDENTITY
            elif operator == b"Tm":
                text = line = _matrix(operands)
            elif operator in {b"Td", b"TD"}:
                if operator == b"TD":
                    state = replace(state, leading=-float(operands[1]))
                text = line = _times((1, 0, 0, 1, float(operands[0]), float(operands[1])), line)
            elif operator == b"TL":
                state = replace(state, leading=float(operands[0]))
            elif operator == b"Tr":
                state = replace(state, invisible=int(operands[0]) in _INVISIBLE)
            elif operator == b"Tf":
                state = replace(state, wide_codes=self._has_wide_codes(operands[0], resources))
            elif operator == b"T*" or operator in _SHOW_TEXT:
                if operator in {b"T*", b"'", b'"'}:
                    text = line = _times((1, 0, 0, 1, 0, -state.leading), line)
                if operator != b"T*":
                    self._show(_codes(operands), _times(text, state.matrix), state)

    def _has_wide_codes(self, name: Any, resources: Any) -> bool:
        try:
            return resources["/Font"][name]["/Subtype"] == "/Type0"
        except (KeyError, TypeError):
            return False

    def _show(self, codes: bytes, at: Matrix, state: _State) -> None:
        if codes:
            self.shown.append(_Shown(
                at[4], at[5], at[0] > 0 and abs(at[1]) < 0.1 * at[0], codes,
                len(codes) / (2 if state.wide_codes else 1), state.invisible,
            ))

    def _image(self, state: _State) -> None:
        self.painted = True
        a, b, c, d, e, f = state.matrix  # an image fills the unit square
        xs, ys = (e, e + a, e + c, e + a + c), (f, f + b, f + d, f + b + d)
        left, right = max(0, min(xs)), min(self.width, max(xs))
        bottom, top = max(0, min(ys)), min(self.height, max(ys))
        if left >= right or bottom >= top:
            return
        area = min(abs(a * d - b * c), (right - left) * (top - bottom))
        self.image_area += area
        for shown in self.shown:  # what it is painted over cannot be seen
            shown.hidden |= left <= shown.x <= right and bottom <= shown.y <= top

    def _draw(self, name: Any, resources: Any, state: _State, depth: int) -> None:
        from pypdf.generic import ContentStream

        drawn = resources["/XObject"][name].get_object()
        if drawn.get("/Subtype") == "/Image":
            self._image(state)
            return
        if depth >= _MAX_FORM_DEPTH:
            raise _TooMuch
        if "/Matrix" in drawn:
            state = replace(state, matrix=_times(_matrix(drawn["/Matrix"]), state.matrix))
        self.follow(
            ContentStream(drawn, self.reader), drawn.get("/Resources", resources), state,
            depth + 1,
        )

    def text_is_content(self, text: str) -> bool:
        """Whether this mostly-image page's ``text`` is what the page says, rather than a
        header, a page number or a watermark on it."""
        total = sum(run.length for run in self.shown)
        if not total:
            return True  # text from somewhere this did not follow: leave it at that
        size = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1
                   for c in text if not c.isspace()) / total
        if size * sum(run.length for run in self.shown if run.hidden) >= _OCR_TEXT:
            return True
        lines: dict[int, tuple[bytes, float]] = {}
        for run in self.shown:
            if (
                not run.hidden and run.level
                and _MARGIN * self.height < run.y < (1 - _MARGIN) * self.height
            ):
                codes, length = lines.get(round(run.y), (b"", 0))
                lines[round(run.y)] = codes + run.codes, length + run.length
        # a watermark repeated along a line, or line after line, counts once
        once: dict[bytes, float] = {}
        for codes, length in lines.values():
            unit = codes[:(codes + codes).find(codes, 1)]
            once[unit] = length * len(unit) / len(codes)
        return round(size * sum(once.values())) >= _BODY_TEXT


def _visible_annotations(page: Any) -> Iterator[Any]:
    """Filled-in form fields, stamps, notes: drawn over the page, not part of its text."""
    for entry in page.get("/Annots") or []:
        annotation = entry.get_object()
        hidden = int(annotation.get("/F", 0)) & (1 << 1 | 1 << 5)  # Hidden, NoView
        if (
            not hidden and annotation.get("/Subtype") not in {"/Link", "/Popup"}
            and "/AP" in annotation
        ):
            yield annotation


def kind_without_text(page: Any, content: Any, text: str) -> str | None:
    """``IMAGE``, ``NO_TEXT``, or None for a blank page. ``text`` is what extraction
    gave (spaces at most), ``content`` the page's parsed content, if it has any."""
    try:
        look = _Page(page)
        if content is not None:
            look.follow(content, page.get("/Resources", {}), _State(look.upright))
        if look.is_image():
            return IMAGE
        # spaces are one or two characters of a font; more that came out as spaces is text
        # whose font does not say which letters it has
        letters = {code for run in look.shown for code in run.codes}
        unread = len(letters) > 4 if text else bool(letters)
        return NO_TEXT if look.painted or unread or any(_visible_annotations(page)) else None
    except MemoryError:
        raise  # the worker is out of room: the file is unreadable, not this page
    except Exception:
        return NO_TEXT


def kind_with_text(page: Any, content: Any, text: str) -> str | None:
    """``MOSTLY_IMAGE`` for a scan or an image with no more than a header, a page number
    or a watermark in ``text``; None when ``text`` is what the page says."""
    try:
        data = content.get_data()
        words = sum(map(len, set(text.split())))  # a watermark all over the page is few
        if words > _MUCH_TEXT or len(data) > _MUCH_CONTENT or not (
            page.get("/Resources", {}).get("/XObject") or b"BI" in data
        ):
            return None
        look = _Page(page)
        look.follow(content, page.get("/Resources", {}), _State(look.upright))
        return MOSTLY_IMAGE if look.is_image() and not look.text_is_content(text) else None
    except MemoryError:
        raise
    except Exception:
        return None  # there is text, and nothing known against it


def has_letters(text: str) -> bool:
    """False for what extraction gives when a font does not say which letters it has:
    control characters, private ones, or the names of glyphs (``/g12/g7``). A font that
    gives wrong letters instead cannot be told from a language."""
    shown = "".join(text.split())
    named = sum(map(len, re.findall(r"/[A-Za-z]{1,5}\d{1,5}(?=/|$)", shown)))
    odd = sum(unicodedata.category(c) in {"Cc", "Co", "Cn"} or c == "\ufffd" for c in shown)
    return 2 * max(named, odd) < len(shown)


def is_damaged(contents: Any) -> bool:
    """Whether page content that came out empty is data that could not be unpacked, which
    pypdf reports as no data."""
    from pypdf.generic import ArrayObject, StreamObject

    contents = contents.get_object()
    for part in contents if isinstance(contents, ArrayObject) else [contents]:
        stream = part.get_object()
        if not isinstance(stream, StreamObject) or stream.get("/Filter") not in (
            "/FlateDecode", "/Fl", ["/FlateDecode"], ["/Fl"],
        ):
            continue
        try:
            zlib.decompressobj().decompress(stream._data, 1)
        except zlib.error:
            return True
    return False
