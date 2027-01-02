"""What a PDF page without extractable text shows: nothing, an image, or something else.

Runs in the PDF worker (`attachment_pdf`), inside its CPU and memory limits. It follows
what the page paints, not how it looks: white paint counts as nothing, and a page is an
image when images cover at least half of it. Whatever it cannot follow is ``NO_TEXT``,
never blank, so a page with content is not passed over in silence.
"""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any

IMAGE = "image"
NO_TEXT = "no_text"

_IMAGE_SHARE = 0.5  # of the page's area
_MAX_OPERATORS = 200_000
_MAX_FORM_DEPTH = 8

_FILLS = {b"f", b"F", b"f*"}
_STROKES = {b"S", b"s"}
_FILL_COLOR = {b"g", b"rg", b"k", b"sc", b"scn"}
_STROKE_COLOR = {b"G", b"RG", b"K", b"SC", b"SCN"}
_OTHER_PAINT = {b"B", b"B*", b"b", b"b*", b"sh"}
_SHOW_TEXT = {b"Tj", b"TJ", b"'", b'"'}

Matrix = tuple[float, float, float, float, float, float]


@dataclass(frozen=True)
class _State:
    matrix: Matrix = (1, 0, 0, 1, 0, 0)
    white_fill: bool = False
    white_stroke: bool = False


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


def _shows_glyphs(operands: list[Any]) -> bool:
    strings: list[Any] = []
    for operand in operands:
        strings.extend(operand if isinstance(operand, list) else [operand])
    return any(isinstance(s, str | bytes) and len(s) > 0 for s in strings)


class _Page:
    def __init__(self, reader: Any, spaces_only: bool) -> None:
        self.reader = reader
        self.spaces_only = spaces_only  # the page's text was read, and is only spaces
        self.image_area = 0.0
        self.painted = False
        self.operators = 0

    def follow(self, content: Any, resources: Any, state: _State, depth: int) -> None:
        stack: list[_State] = []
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
            elif operator in _SHOW_TEXT:
                self.painted |= not self.spaces_only and _shows_glyphs(operands)
            elif operator == b"INLINE IMAGE":
                self._image(state)
            elif operator == b"Do":
                self._draw(operands[0], resources, state, depth)

    def _image(self, state: _State) -> None:
        a, b, c, d, *_ = state.matrix  # an image fills the unit square
        self.image_area += abs(a * d - b * c)
        self.painted = True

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
    look = _Page(page.pdf, bool(text))
    try:
        if content is not None:
            look.follow(content, page.get("/Resources", {}), _State(), 0)
        box = page.cropbox
        if look.image_area >= _IMAGE_SHARE * abs(float(box.width) * float(box.height)) > 0:
            return IMAGE
        return NO_TEXT if look.painted or any(_visible_annotations(page)) else None
    except MemoryError:
        raise  # the worker is out of room: the file is unreadable, not this page
    except Exception:
        return NO_TEXT
