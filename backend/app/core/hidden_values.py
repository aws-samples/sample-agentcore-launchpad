"""No route takes back what the platform put in place of a text it did not show.

An answer that was cut for its reader (``services/spec_view``) is where much of the console
begins an edit: an experiment's recommendation, a canary's candidate, a copy. Each of those
routes stores a text it was sent, and the next one will too. So it is checked once for all of
them, on the body, before the handler: :data:`~app.core.spec_values.HIDDEN` is a text nobody
types, and a body that has it is refused with where it is.

Two kinds of routes are left out, by name:

* a conversation (:data:`KEEPS_ITS_TEXT`): what somebody says stays what they said, and it is where
  they ask what the mark means;
* a redeploy and a canary (:data:`OWN_CHECK`), which compare with the stored spec: a member's own
  tool may have the mark in its code, and code that is sent as it was shown is the stored code.
"""

import json

from fastapi import Request

from app.core.spec_values import HIDDEN, refuse_hidden

KEEPS_ITS_TEXT = frozenset({
    ("POST", "/api/agents/{agent_id}/invoke"),
    ("POST", "/api/chat/{agent_id}"),
    ("POST", "/api/assistant/architect/conversations/{conversation_id}/turns"),
    ("POST", "/api/coding/repos/{repo_id}/turns"),
    ("POST", "/api/greenlight-steward/conversations/{conversation_id}/turns"),
})
OWN_CHECK = frozenset({
    ("POST", "/api/agents/{agent_id}/redeploy"), ("POST", "/api/runtime-canaries")})
# as JSON may write it: the quotes around it are escaped or not
_INNER = HIDDEN.strip("‹›").encode()


async def refuse_hidden_body(request: Request) -> None:
    """App-level dependency, after the route policy: who may not call the route learns that."""
    route = getattr(request.scope.get("route"), "path_format", "")
    if (request.method in ("GET", "HEAD", "OPTIONS") or not route.startswith("/api/")
            or (request.method, route) in KEEPS_ITS_TEXT | OWN_CHECK):
        return
    # an upload is read in pieces by its handler, and is a file of the member's
    if "json" not in request.headers.get("content-type", ""):
        return
    body = await request.body()  # read already for the route's own parameters, and kept
    if _INNER not in body:
        return
    try:
        sent = json.loads(body)
    except ValueError:
        return  # the route says what is wrong with it
    refuse_hidden(sent)
