"""Renders the shared call core (ADR-0001) for the Strands and Claude SDK templates.

One agent calling another — Agent tools (SB-2) today, Delegation next — goes through
``launchpad_invoke_agent`` in ``agent_call_support.py.tmpl``: it probes the ``live``
endpoint before DEFAULT, scopes the Specialist's memory actor as
``<specialist agent_id>__<human>``, and calls a Harness Specialist through
``InvokeHarness``. A host template drops the rendered source where it has
``CALL_CORE_MARKER``; the host must already import ``os``, ``json`` and ``Any``.
"""

from pathlib import Path

CALL_CORE_TEMPLATE = Path(__file__).with_name("agent_call_support.py.tmpl")
CALL_CORE_MARKER = "__LAUNCHPAD_AGENT_CALL_CORE__"
# a turn waits at most this long for another agent
AGENT_CALL_TIMEOUT_CEILING_S = 900


def render_call_core(timeout_seconds: int) -> str:
    return CALL_CORE_TEMPLATE.read_text(encoding="utf-8").replace(
        "__LAUNCHPAD_AGENT_CALL_TIMEOUT__",
        repr(min(timeout_seconds, AGENT_CALL_TIMEOUT_CEILING_S)),
    )
