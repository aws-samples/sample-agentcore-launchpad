"""The code existing Strands Studio agents carry still packages, takes attachments and
imports only tools the pinned release has."""

import ast
import asyncio
import builtins
import importlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.templates.attachment_support import has_attachment_contract
from app.templates.studio_agent import adapt_studio_code

from .test_runtime_attachments import FILES, assert_binary_content, stock_responses_formatter

# What the canvas generated for its eight sample flows, on Bedrock and on Mantle, frozen
# when the canvas was retired. Agents built with it keep exactly this code in the ledger
# and are re-packaged from it by every redeploy, canary and rollback.
STORED_DIR = Path(__file__).parent / "fixtures" / "studio_generated"
STORED = {path.name.removesuffix(".py.txt"): path.read_text(encoding="utf-8")
          for path in sorted(STORED_DIR.glob("*.py.txt"))}


def test_every_stored_shape_is_covered():
    flows = {name.removesuffix(".mantle") for name in STORED}
    assert len(flows) == 8 and len(STORED) == 16


@pytest.mark.parametrize("name", sorted(STORED))
def test_stored_code_adapts_to_a_compilable_native_contract(name):
    source = STORED[name]
    assert has_attachment_contract(source)
    compile(source, name + ".py", "exec")
    adapted = adapt_studio_code(source)
    compile(adapted, name + "_runtime.py", "exec")
    assert "@app.entrypoint" in adapted


def test_every_tool_the_stored_code_imports_exists_in_the_pinned_release():
    # the backend installs the pinned release (test_strands_builder checks the pair)
    imported = {
        name.strip()
        for source in STORED.values()
        for line in re.findall(r"^from strands_tools import ([a-z_, ]+)$", source, re.M)
        for name in line.split(",")
    }
    assert {"calculator", "current_time"} <= imported
    for name in imported:
        module = importlib.import_module(f"strands_tools.{name}")
        assert hasattr(module, name), name


@pytest.mark.parametrize(
    "flow_id",
    [
        "single-agent",
        "agent-swarm",
        "graph-dag",
        "orchestrator-sub-agents",
    ],
)
def test_stored_main_passes_native_content_and_keeps_text(flow_id):
    tree = ast.parse(STORED[flow_id])
    main = next(
        node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "main"
    )
    seen = []
    result = SimpleNamespace(
        status="completed",
        execution_order=[],
        node_history=[],
        total_nodes=1,
        completed_nodes=1,
        failed_nodes=0,
        execution_time=0,
        results={},
    )

    class Executor:
        def __call__(self, content):
            seen.append(content)
            return result

        async def invoke_async(self, content):
            return self(content)

        async def stream_async(self, content):
            self(content)
            yield {"data": "answer"}
            yield {"result": result}

    namespace = {"asyncio": asyncio, "json": json}
    for node in ast.walk(main):
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and not hasattr(builtins, node.id)
            and node.id not in namespace
        ):
            namespace[node.id] = Executor()
    main_source = "LAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'\n" + ast.unparse(main)
    exec(compile(adapt_studio_code(main_source), flow_id + ".py", "exec"), namespace)
    native_result = asyncio.run(namespace["invoke"]({"prompt": "read", "attachments": FILES}))
    assert native_result["attachment_contract"] == "v1"
    assert len(seen) == 1
    assert_binary_content(seen[0])
    assert "attachment_contract" not in asyncio.run(namespace["invoke"]({"prompt": "text"}))
    assert seen[-1] == "text"
    asyncio.run(namespace["invoke"]({"prompt": "", "attachments": FILES}))
    assert_binary_content(seen[-1])


@pytest.mark.parametrize("flow_id", ["single-agent", "graph-dag"])
def test_stored_mantle_formatter_uses_file_data(flow_id):
    tree = ast.parse(STORED[flow_id + ".mantle"])
    adapter = next(node for node in tree.body if isinstance(node, ast.ClassDef))
    namespace = {"OpenAIResponsesModel": stock_responses_formatter()}
    exec(compile(ast.Module(body=[adapter], type_ignores=[]), "mantle.py", "exec"), namespace)
    model = namespace["LaunchpadOpenAIResponsesModel"]
    block = {
        "document": {
            "name": "attachment-2",
            "format": "pdf",
            "source": {"bytes": b"%PDF\xff\x00"},
        }
    }
    assert model._format_request_message_content(block) == {
        "type": "input_file",
        "filename": "attachment-2.pdf",
        "file_data": "data:application/pdf;base64,JVBERv8A",
    }
    constructors = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id.endswith("ResponsesModel")
    ]
    assert constructors
    assert all(node.func.id == "LaunchpadOpenAIResponsesModel" for node in constructors)
