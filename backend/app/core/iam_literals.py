"""Values that go into an IAM policy as they are.

In a `Resource` ARN, `*` and `?` match anything and `${…}` is a variable. A value that
came with a request, or that a user can set somewhere else, must therefore carry none of
them: the wildcards of a policy are the platform's own, written next to the value.
"""

import re

from app.core.errors import AppError

_ACTIVE = re.compile(r"[*?\x00-\x1f\x7f]|\$\{")


def is_iam_literal(value: str) -> bool:
    return isinstance(value, str) and _ACTIVE.search(value) is None


def iam_literal(value: str, what: str) -> str:
    """``value``, or `422 agent.iam_value_invalid` when a policy would not take it
    literally. The deploy stops: a role is never written with part of a grant missing."""
    if not is_iam_literal(value):
        raise AppError(
            "agent.iam_value_invalid",
            f"{what} cannot be used in a role policy: it holds a wildcard, a variable or a "
            "control character",
            {"field": what}, status_code=422,
        )
    return value
