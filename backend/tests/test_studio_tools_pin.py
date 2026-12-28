"""Studio agents import the strands_tools catalog the retired canvas wrote into their code.

The Studio extra used to be an open ``strands-agents-tools``. Since 0.9.0
(2026-11-04) removed ``calculator``, ``current_time`` and others, that open
requirement locked 0.9.0 and every Studio rebuild failed at import.
(The tool names themselves: test_studio_stored_code.py.)"""

from app.deployer.zip_runtime import platform_requirements
from app.schemas.strands_builder import STRANDS_TOOLS_REQUIREMENT


def test_studio_pins_the_verified_strands_tools():
    tools = [r for r in platform_requirements("studio", "bedrock")
             if r.startswith("strands-agents-tools")]
    assert tools == [STRANDS_TOOLS_REQUIREMENT]
