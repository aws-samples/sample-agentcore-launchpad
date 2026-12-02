"""Studio agents import the strands_tools catalog their canvas generator writes.

The Studio extra used to be an open ``strands-agents-tools``. Since 0.9.0
(2026-11-04) removed ``calculator``, ``current_time`` and others, that open
requirement locked 0.9.0 and every fresh Studio build failed at import."""

import importlib
import re
from pathlib import Path

from app.deployer.zip_runtime import platform_requirements
from app.schemas.strands_builder import STRANDS_TOOLS_REQUIREMENT

GENERATOR = (
    Path(__file__).resolve().parents[2] / "frontend" / "src" / "studio" / "lib"
    / "code-generator.ts"
)


def test_studio_pins_the_verified_strands_tools():
    tools = [r for r in platform_requirements("studio", "bedrock")
             if r.startswith("strands-agents-tools")]
    assert tools == [STRANDS_TOOLS_REQUIREMENT]


def test_every_tool_the_studio_generator_imports_exists_in_the_pinned_release():
    # the backend installs the pinned release (test_strands_builder checks the pair)
    imported = re.search(r"from strands_tools import ([a-z_, ]+)", GENERATOR.read_text())
    assert imported, "the studio generator no longer imports a strands_tools catalog"
    for name in (n.strip() for n in imported.group(1).split(",")):
        module = importlib.import_module(f"strands_tools.{name}")
        assert hasattr(module, name), name
