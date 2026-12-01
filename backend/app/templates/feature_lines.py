"""Feature lines, shared by the template renderers.

A *feature line* is a template line that exists only for specs with the feature:
without it the whole line is dropped, so every other spec renders byte-identically to
the template before the line was added.
"""

import re


def _feature_line(source: str, marker: str, value: str) -> str:
    """The template line carrying ``marker``: the marker becomes ``value``, or, when
    ``value`` is empty (the spec lacks the feature), the whole line is removed."""
    if value:
        return source.replace(marker, value)
    return re.sub(rf"^[^\n]*{re.escape(marker)}[^\n]*\n", "", source, flags=re.M)
