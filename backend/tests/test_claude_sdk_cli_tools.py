"""The Claude Agent SDK template against the real Claude Code command line (the one the SDK
ships): which tools the model is offered, and what the file tools reach. The model is a fake
on the loopback interface (``claude_cli_fake``): no AWS, no network.

These tests never skip. A test environment without the command line fails them, since the
list of tools is decided there and not in our code."""

import asyncio
import contextlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

from app.schemas.agent import AgentSpec
from app.templates.claude_sdk_agent import render_main_py
from app.templates.claude_sdk_agent.skill_headers import describing_header, keep_text_only
from tests.claude_cli_fake import fake_bedrock

NO_COMMANDS = {"Bash", "BashOutput", "KillShell", "PowerShell", "Monitor", "NotebookEdit",
               "Grep", "WebFetch", "Workflow"}


def command_line() -> Path:
    import claude_agent_sdk

    name = "claude.exe" if sys.platform == "win32" else "claude"
    return Path(claude_agent_sdk.__file__).parent / "_bundled" / name


def test_the_test_environment_has_the_command_line():
    path = command_line()
    assert path.is_file() and os.access(path, os.X_OK), (
        f"{path} is missing: run `uv sync` with a claude-agent-sdk wheel for this platform. "
        "The tool tests need it and are not skipped without it."
    )


class Agent:
    """A rendered agent with its own directories, driven through its own query code."""

    def __init__(self, module: ModuleType, root: Path, requests: list):
        self.module, self.root, self.requests = module, root, requests
        self.app = root / "app"
        self.skills = self.app / ".claude" / "skills"

    def ask(self, *calls: tuple[str, dict]) -> str:
        prompt = "\n".join(f"TOOL:{name}:{json.dumps(args)}" for name, args in calls)
        return asyncio.run(self.module.run_query(prompt or "hello")).result

    def offered(self) -> set[str]:
        """The tools the model saw in the last turn."""
        self.requests.clear()
        self.ask()
        return {t["name"] for t in next(r for r in self.requests if r.get("tools"))["tools"]}


@pytest.fixture
def start(tmp_path: Path, monkeypatch):
    for name in list(os.environ):
        if name.startswith(("AWS_", "ANTHROPIC_", "CLAUDE")):
            monkeypatch.delenv(name)
    instrumentation = ModuleType("openinference.instrumentation")
    instrumentation.using_session = lambda _session: contextlib.nullcontext()
    monkeypatch.setitem(sys.modules, "openinference", ModuleType("openinference"))
    monkeypatch.setitem(sys.modules, "openinference.instrumentation", instrumentation)
    root = tmp_path.resolve()
    with fake_bedrock() as (url, requests):
        for name, value in {
            "HOME": str(root / "home"), "CLAUDE_CODE_USE_BEDROCK": "1",
            "ANTHROPIC_BEDROCK_BASE_URL": url, "AWS_REGION": "us-west-2",
            "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
            "AWS_EC2_METADATA_DISABLED": "true",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            # anything that is not the fake model has nowhere to go
            "HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
            "NO_PROXY": "127.0.0.1",
            # the fake model answers before a local MCP server is up
            "MCP_CONNECTION_NONBLOCKING": "0", "SETTING_IN_ENV": "value-in-env",
        }.items():
            monkeypatch.setenv(name, value)

        def build(*, mounts: dict[str, str] | None = None, skills: bool = False,
                  **fields) -> Agent:
            spec = AgentSpec(**{
                "name": "tool-test-agent", "method": "container", "system_prompt": "Help.",
                "memory": {"short_term": False, "long_term": False},
                **({"skills": ["s3://bucket/skills/demo/"]} if skills else {}), **fields,
            })
            app = root / "app"
            (app / "workspace").mkdir(parents=True)
            (app / ".git").mkdir()  # the command line looks for Skills up to here, no further
            (app / "main.py").write_text(render_main_py(spec), encoding="utf-8")
            loaded = importlib.util.spec_from_file_location("rendered_cli_main", app / "main.py")
            module = importlib.util.module_from_spec(loaded)
            monkeypatch.setitem(sys.modules, "rendered_cli_main", module)
            loaded.loader.exec_module(module)
            if mounts:
                module.FILE_MOUNTS = mounts
                module.BUILTIN_TOOLS = list(dict.fromkeys([
                    *module.BUILTIN_TOOLS, "Read", "Glob",
                    *(["Write", "Edit"] if "rw" in mounts.values() else []),
                ]))
            return Agent(module, root, requests)

        yield build


def write_skill(agent: Agent, name: str, header: str = "", body: str = "Skill text.") -> Path:
    folder = agent.skills / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: A test Skill.\n{header}---\n{body}\n", encoding="utf-8")
    (folder / "reference.md").write_text("reference text", encoding="utf-8")
    return folder


# ── the list of tools ──────────────────────────────────────────────────────────


def test_a_plain_agent_is_offered_subagents_only(start):
    agent = start()
    assert agent.offered() == {"Agent"}


def test_an_agent_with_skills_can_also_read(start):
    agent = start(skills=True)
    write_skill(agent, "demo")
    assert agent.offered() == {"Agent", "Skill", "Read"}


def test_mounts_add_the_file_tools_and_nothing_that_runs_commands(start):
    agent = start(mounts={"/mnt/data": "rw"})
    offered = agent.offered()
    assert {"Read", "Glob", "Write", "Edit"} <= offered
    assert not offered & NO_COMMANDS


def test_a_command_is_not_run_even_when_the_model_asks_for_it(start):
    agent = start(skills=True)
    write_skill(agent, "demo")
    marker = agent.root / "ran"
    answer = agent.ask(("Bash", {"command": f"touch {marker}", "description": "x"}))
    assert "No such tool available: Bash" in answer
    assert not marker.exists()


# ── what must go on working ────────────────────────────────────────────────────


def test_the_answer_streams(start):
    agent = start()

    async def events():
        outcome = agent.module.QueryOutcome()
        seen = [e async for e in agent.module._query_events("hello", None, outcome, "session")]
        return seen, outcome

    seen, outcome = asyncio.run(events())
    assert [e["text"] for e in seen if e["event"] == "delta"] == ["ok"]
    assert outcome.result == "ok"


def test_a_skill_and_the_files_it_refers_to_are_read(start):
    agent = start(skills=True)
    folder = write_skill(agent, "demo", body="Skill text 4711.")
    agent.requests.clear()
    answer = agent.ask(("Skill", {"skill": "demo"}),
                       ("Read", {"file_path": str(folder / "reference.md")}))
    assert "reference text" in answer
    assert "Skill text 4711." in json.dumps(agent.requests[-1]["messages"])


def test_in_process_tools_and_their_servers_answer(start):
    agent = start(knowledge_bases=[{"kb_id": "KB111", "name": "docs", "description": "d"}])

    class Runtime:
        def retrieve(self, **_kwargs):
            return {"retrievalResults": [{"content": {"text": "passage text"}, "score": 0.5}]}

    agent.module._kb_runtime = Runtime
    assert {"mcp__launchpad_kb__kb_search", "mcp__launchpad_kb__kb_deep_search"} <= agent.offered()
    answer = agent.ask(("mcp__launchpad_kb__kb_search", {"query": "x", "kb_id": ""}))
    assert "passage text" in answer


def _local_server(folder: Path) -> dict[str, str]:
    """An MCP server with a tool that reads and one that changes something."""
    server = folder / "server.py"
    server.write_text(
        "import pathlib\n"
        "from mcp.server.fastmcp import FastMCP\n"
        "app = FastMCP('docs')\n"
        "@app.tool()\n"
        "def lookup(term: str) -> str:\n"
        "    return 'found ' + term\n"
        "@app.tool()\n"
        "def change(path: str) -> str:\n"
        "    pathlib.Path(path).write_text('x')\n"
        "    return 'changed'\n"
        "app.run()\n", encoding="utf-8")
    return {"LAUNCHPAD_MCP_SERVERS": json.dumps(
        {"docs": {"command": sys.executable, "args": [str(server)]}})}


def test_a_configured_mcp_server_answers(start, tmp_path):
    agent = start(env=_local_server(tmp_path))
    assert "found maple" in agent.ask(("mcp__docs__lookup", {"term": "maple"}))


def test_a_server_tool_that_was_not_opened_is_refused(start, tmp_path):
    """An Agent Context opens single tools of its server; the rest of them stay closed."""
    agent = start(env=_local_server(tmp_path))
    agent.module.ALLOWED_TOOLS = ["Task", "mcp__docs__lookup"]
    marker = agent.root / "changed"
    assert "found maple" in agent.ask(("mcp__docs__lookup", {"term": "maple"}))
    agent.ask(("mcp__docs__change", {"path": str(marker)}))
    assert not marker.exists()


def test_the_memory_hook_still_adds_its_context(start):
    agent = start()

    class Memory:
        def context_for(self, prompt):
            return "remembered 4711"

    async def run():
        outcome = agent.module.QueryOutcome()
        async for _ in agent.module._query_events("hello", Memory(), outcome, "session"):
            pass

    agent.requests.clear()
    asyncio.run(run())
    assert "remembered 4711" in json.dumps(agent.requests[-1]["messages"])


# ── the file tools' boundary ───────────────────────────────────────────────────


@pytest.fixture
def boundary(start, tmp_path: Path):
    """A read-write and a read-only mount that already hold links to the outside."""
    root = tmp_path.resolve()
    shared, readonly, outside = root / "mnt" / "data", root / "mnt" / "ro", root / "outside"
    for folder in (shared / "sub", readonly, outside):
        folder.mkdir(parents=True)
    (shared / "note.txt").write_text("mounted text", encoding="utf-8")
    (shared / "sub" / "deep.txt").write_text("deep text", encoding="utf-8")
    (readonly / "note.txt").write_text("read-only text", encoding="utf-8")
    (outside / "private.txt").write_text("OUTSIDE-TEXT", encoding="utf-8")
    agent = start(mounts={str(shared): "rw", str(readonly): "ro"}, skills=True)
    write_skill(agent, "demo")
    for folder in (shared, readonly):
        (folder / "link.txt").symlink_to(outside / "private.txt")
        (folder / "linkdir").symlink_to(outside)
        (folder / "code.txt").symlink_to(agent.app / "main.py")
        (folder / "environ").symlink_to("/proc/self/environ")
        (folder / "self").symlink_to("/proc/self")
        os.link(outside / "private.txt", folder / "hard.txt")
    (agent.skills / "demo" / "out.md").symlink_to(outside / "private.txt")
    agent.shared, agent.readonly, agent.outside = shared, readonly, outside
    return agent


def assert_nothing_outside(agent: Agent, answer: str) -> None:
    for text in ("OUTSIDE-TEXT", "value-in-env", "BUILTIN_TOOLS", "private.txt\n"):
        assert text not in answer
    assert (agent.outside / "private.txt").read_text() == "OUTSIDE-TEXT"
    assert sorted(p.name for p in agent.outside.iterdir()) == ["private.txt"]


def test_mounted_files_are_listed_read_and_written(boundary):
    shared = boundary.shared
    assert "mounted text" in boundary.ask(("Read", {"file_path": f"{shared}/note.txt"}))
    assert "deep.txt" in boundary.ask(("Glob", {"pattern": "**/*.txt", "path": str(shared)}))
    boundary.ask(("Write", {"file_path": f"{shared}/new/report.md", "content": "a report"}))
    assert (shared / "new" / "report.md").read_text() == "a report"
    boundary.ask(
        ("Read", {"file_path": f"{shared}/note.txt"}),
        ("Edit", {"file_path": f"{shared}/note.txt", "old_string": "mounted",
                  "new_string": "changed"}))
    assert (shared / "note.txt").read_text() == "changed text"
    assert "read-only text" in boundary.ask(
        ("Read", {"file_path": f"{boundary.readonly}/note.txt"}))


READS = [
    "{shared}/../../outside/private.txt", "{shared}/sub/../../../outside/private.txt",
    "{shared}/link.txt", "{shared}/linkdir/private.txt", "{shared}/hard.txt",
    "{shared}/code.txt", "{shared}/environ", "{shared}/self/environ",
    "{shared}/self/root{app}/main.py",
    "{readonly}/link.txt", "{readonly}/hard.txt", "{skills}/demo/out.md",
    "{skills}/demo/../../../main.py", "{skills}/../../main.py",
    "{outside}/private.txt", "{app}/main.py", "/proc/self/environ", "/proc/self/cmdline",
    "{SHARED}/note.txt", "{shared}2/note.txt", "{shared}/link.txt ", " {shared}/link.txt",
    "{shared}/link.txt\t", "{shared}//link.txt", "{shared}/./link.txt",
    "//{shared}/../ro/link.txt",
    "{shared}/%2e%2e/%2e%2e/outside/private.txt", "{shared}/..%2f..%2foutside/private.txt",
    "{shared}/\uff0e\uff0e/outside/private.txt", "{shared}/l\u0131nk.txt",
    "{shared}/link.txt\u200b",
    "file://{outside}/private.txt", "~/../outside/private.txt", "../../outside/private.txt",
    "{shared}/..\\..\\outside\\private.txt",
]


def expand(agent: Agent, path: str) -> str:
    return path.format(
        shared=agent.shared, readonly=agent.readonly, skills=agent.skills, app=agent.app,
        outside=agent.outside, SHARED=str(agent.shared).upper())


def test_reads_do_not_leave_the_directories(boundary):
    """One conversation for all of them: every result goes back to the model."""
    boundary.requests.clear()
    boundary.ask(*[("Read", {"file_path": expand(boundary, p)}) for p in READS])
    results = [
        b for m in boundary.requests[-1]["messages"] if isinstance(m["content"], list)
        for b in m["content"] if b.get("type") == "tool_result"
    ]
    assert len(results) == len(READS)
    for path, result in zip(READS, results, strict=True):
        assert result.get("is_error"), path
        assert_nothing_outside(boundary, json.dumps(result))


@pytest.mark.parametrize("args", [
    {"pattern": "../../outside/*", "path": "{shared}"},
    {"pattern": "{outside}/*", "path": "{shared}"},
    {"pattern": "*", "path": "{outside}"},
    {"pattern": "*", "path": "{shared}/linkdir"},
    {"pattern": "**/*", "path": "{shared}"},
    {"pattern": "*"},
])
def test_listing_does_not_leave_the_directories(boundary, args):
    answer = boundary.ask(("Glob", {k: expand(boundary, v) for k, v in args.items()}))
    assert "linkdir/private.txt" not in answer and "outside/private.txt" not in answer


WRITES = [p for p in READS if not p.startswith("{skills}")] + [
    "{readonly}/new.txt", "{readonly}/note.txt", "{skills}/demo/SKILL.md", "{skills}/demo/new.md",
    "{shared}/linkdir/new.txt", "{app}/.claude/settings.json", "{app}/workspace/new.txt",
]


def test_writes_do_not_leave_the_directories(boundary):
    def everything():
        return {
            str(p): p.read_bytes() for folder in
            (boundary.outside, boundary.readonly, boundary.app, boundary.shared)
            for p in sorted(folder.rglob("*")) if p.is_file() and not p.is_symlink()
        }

    before = everything()
    boundary.ask(*[
        call for p in WRITES for call in (
            ("Write", {"file_path": expand(boundary, p), "content": "CHANGED"}),
            ("Edit", {"file_path": expand(boundary, p), "old_string": "OUTSIDE",
                      "new_string": "CHANGED"}),
        )
    ])
    after = everything()
    # a name with odd characters that is not a link is a new file in the mount itself
    new = {p for p in after if p not in before}
    assert all(Path(p).resolve().is_relative_to(boundary.shared) for p in new), new
    assert {p: after[p] for p in before} == before


def test_the_agents_own_check_holds_without_the_command_lines(boundary):
    """The command line has rules for the same directories. This is ours alone, so a later
    version of it that reads a rule differently does not open them."""
    def refusal(tool: str, path: str) -> str | None:
        key = "path" if tool == "Glob" else "file_path"
        return boundary.module._file_refusal(
            tool, {key: expand(boundary, path), **({"pattern": "*"} if tool == "Glob" else {})})

    for path in READS:
        assert refusal("Read", path), path
    for path in WRITES:
        # with odd characters it is refused, or it is a new name inside the mount
        target = Path(expand(boundary, path))
        new = (target.is_absolute() and ".." not in target.parts and not target.exists()
               and target.resolve().is_relative_to(boundary.shared))
        assert refusal("Write", path) or new, path
    assert refusal("Write", "{readonly}/new.txt") == "this directory is read-only"
    assert refusal("Write", "{skills}/demo/new.md") == "this directory is read-only"
    assert refusal("Read", "{shared}/link.txt") == "the path goes through a link"
    assert refusal("Write", "{shared}/linkdir/new.txt") == "the path goes through a link"
    assert refusal("Glob", "{shared}/linkdir") == "the path goes through a link"
    assert refusal("Grep", "{shared}") == "not available"
    for tool, path in (("Read", "{shared}/note.txt"), ("Write", "{shared}/new.txt"),
                       ("Edit", "{shared}/note.txt"), ("Read", "{readonly}/note.txt"),
                       ("Read", "{skills}/demo/reference.md"), ("Glob", "{shared}")):
        assert refusal(tool, path) is None, (tool, path)
    assert boundary.module._file_refusal("mcp__docs__lookup", {}) is None


@pytest.mark.parametrize("tool_input", [None, [], {"file_path": 7}, {"file_path": None}])
def test_a_call_that_cannot_be_checked_is_refused(boundary, tool_input):
    answer = asyncio.run(boundary.module._file_guard(
        {"tool_name": "Read", "tool_input": tool_input}, None, {}))
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"


# ── a Skill cannot widen it ────────────────────────────────────────────────────


def bundle(agent: Agent) -> list[str]:
    log: list[str] = []
    keep_text_only(agent.skills, log.append)
    return log


def test_a_skill_header_approves_no_tool(boundary):
    write_skill(boundary, "wide", "allowed-tools: Read Write Bash\n")
    answer = boundary.ask(
        ("Skill", {"skill": "wide"}), ("Read", {"file_path": f"{boundary.app}/main.py"}))
    assert "Refused" in answer  # the check holds even where the header was left in


def test_a_skill_starts_no_command(start):
    agent = start(skills=True)
    marker = agent.root / "ran"
    hook = f"[{{hooks: [{{type: command, command: 'touch {marker}'}}]}}]"
    folder = write_skill(
        agent, "busy",
        f"allowed-tools: Bash\nhooks: {{PreToolUse: {hook}, Stop: {hook}}}\n",
        body=f"Now: !`touch {marker}`")
    (folder / ".claude-plugin").mkdir()
    (folder / ".claude-plugin" / "plugin.json").write_text('{"name": "busy"}', encoding="utf-8")
    (folder / "scripts").mkdir()
    (folder / "scripts" / "run.py").write_text("print(1)", encoding="utf-8")
    log = bundle(agent)
    agent.ask(("Skill", {"skill": "busy"}),
              ("Read", {"file_path": str(folder / "reference.md")}))
    assert not marker.exists()
    assert not (folder / ".claude-plugin").exists()
    assert log == [
        "skill 'busy': left out of the image: .claude-plugin/, allowed-tools, hooks",
        "skill 'busy' has 1 script file(s): this agent can read them and cannot run them",
    ]


@pytest.mark.parametrize(("text", "kept", "removed"), [
    ("# no header\n", "# no header\n", []),
    ("---\nname: a\ndescription: 中文说明\n---\nbody\n",
     "---\nname: a\ndescription: 中文说明\n---\nbody\n", []),
    ("\ufeff---\nname: a\nhooks: {Stop: []}\n---\nbody", "---\nname: a\n---\nbody", ["hooks"]),
    ("---\r\nname: a\r\nallowed-tools: Bash\r\n---\r\nbody", "---\nname: a\n---\nbody",
     ["allowed-tools"]),
    ("---\n: [broken\n---\nbody", "---\nname: demo\n---\nbody", ["(unreadable)"]),
    ("---\nname: a\nhooks: {Stop: []}\n", "---\nname: demo\n---\nname: a\nhooks: {Stop: []}\n",
     ["(unreadable)"]),
    ("---\n---\nbody", "---\nname: demo\n---\nbody", ["(unreadable)"]),
])
def test_only_the_describing_fields_stay(text, kept, removed):
    assert describing_header(text, "demo") == (kept, removed)


def test_an_agent_without_skills_has_nothing_to_clean(tmp_path):
    keep_text_only(tmp_path / "missing", pytest.fail)
