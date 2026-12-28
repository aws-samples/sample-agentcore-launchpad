# Strands Studio (retired) / Strands Studio（已下线）

Strands Studio was the platform's visual creation method (方式C, method `studio`): a
drag-and-drop canvas that generated Strands Agents SDK code. **It is retired.** The page,
the local execution and local chat of undeployed flows, and AI Fix are removed, and
`POST /api/agents` refuses the method (`422 agent.studio_retired`). Agents built with it
keep running from the code and flow stored in the ledger. This page is what the platform
still does for them; what changes for an operator is in
[upgrade.md](upgrade.md#the-strands-studio-canvas-is-retired).

Strands Studio 是平台过去的可视化创建方式（方式C，`studio`）：用拖拽式画布生成 Strands
Agents SDK 代码。**它已下线。** 画布页面、未部署流程的本地执行与本地对话、AI 修复都已移除，
`POST /api/agents` 会拒绝这个方式（`422 agent.studio_retired`）。用它创建的 Agent 仍按台账中保存的
代码与流程运行。本页只说明平台现在还为它们做什么；升级时要注意的事项见
[upgrade.zh-CN.md](upgrade.zh-CN.md#strands-studio-画布下线)。

## Going on in code / 改用代码方式

There is no in-place conversion: **Convert** exports a managed Harness, not a Studio agent.

1. Open the agent and select **Code**. It shows what the Runtime runs: `main.py` (your
   canvas code plus the platform's entrypoint) and `requirements.txt`. The canvas's own
   output, before the entrypoint was added, is under **Edit**.
2. Copy `main.py` and `requirements.txt` into a zip, together with the `skills/` directory if the
   agent has one, and create a new agent with **Bring your own code** (`byoc`). Set the
   same environment variables, such as `OPENAI_API_KEY`, and list the models it calls.
3. Test the new agent, move your callers to it, then delete the old one. It is a new
   agent: its ARN, id, memory and history are its own.

For a new multi-agent flow, use a generated **Strands** agent that calls deployed agents as
tools or finds them in the Registry (Delegation), or write a Strands `Graph` / `Swarm`
yourself and deploy it with `byoc`.

没有原地转换：「转换」导出的是托管 Harness，不是 Studio Agent。做法是在 Agent 详情的「代码」中取出
`main.py` 与 `requirements.txt`（有 `skills/` 目录时一并带上），打成 zip，用「自带代码」（`byoc`）新建
Agent，设置相同的环境变量并列出它调用的模型；验证后把调用方切过去，再删除旧 Agent。新 Agent 有自己的
ARN、id、记忆与历史。新的多智能体流程请用平台生成的 Strands Agent 调用其他 Agent（Agent 工具或委派），
或自己编写 Strands 的 `Graph` / `Swarm`，用 `byoc` 部署。

## What is stored / 保存的内容

Everything is in the `Agent.spec` JSON column, and no migration touches it:

| Field | Content |
| --- | --- |
| `method` | `"studio"`; still a value of every API that returns a method, `/v1/agents` included |
| `code` | the generated module (≤ 200,000 characters) |
| `studio_flow` | the graph `{nodes, edges, graphMode}`. The canvas no longer draws it; its nodes' models are read only when the code shows none |
| `requirements` | `strands-agents[openai]` when a node used the OpenAI or Mantle provider: without a version, or with the one an earlier re-publish or `migrate_pin_requirements.py` wrote down. Wherever the spec is read it takes the version of the platform's own `strands-agents` pin, the only one a build can install, so a platform upgrade needs nothing from the agent |
| `env` | `OPENAI_API_KEY` / `BEDROCK_API_KEY` when a node carried a key. The canvas stored the key on the node too; replacing it in `env` empties the node's copy |
| `allowed_models` | Bedrock ids the code calls but does not state, named by whoever re-published it; **Edit** offers them for correction. Absent on a spec the canvas wrote |

The console's **Edit** page sends only the changes to
`POST /api/agents/{id}/studio-redeploy`, and the backend applies them to the stored spec
([api.md](api.md#console-agents-api--creation-methods)). The models the execution role
grants are read from `code`
([architecture.md](architecture.md#strands-studio-agents-retired-canvas)).

## How the stored code is packaged / 已保存的代码如何打包

A redeploy, a canary and a rollback all rebuild the zip from `spec.code`.
`adapt_studio_code()` (`backend/app/templates/studio_agent/`) turns it into an AgentCore
module **without rewriting the code**:

1. Tools the platform no longer packages are dropped first. Canvas code generated before
   `0b380650` (2026-08-10) imports `strands_tools.mem0_memory`, whose `mem0` extra is not
   installed any more, so a rebuild would die at import. The name is removed from the
   generated `strands_tools` import line and from list literals (`tools=[…]`); string
   literals are never touched.
2. Code that already contains `@app.entrypoint` is used as it is.
3. Otherwise the module is kept verbatim, the trailing argparse `__main__` block is cut,
   and a `BedrockAgentCoreApp` entrypoint is appended that calls `main()` (with as many
   arguments as it takes) and returns its streamed stdout. Studio agents therefore answer
   in one piece (`"buffered"`), not token by token.
4. A helper, `launchpad_config_bundle()`, is added unless the code reads
   `get_config_bundle` itself. Nothing in the code is overridden, so Studio agents cannot
   take part in configuration A/B experiments.

The package stage adds the zip baseline and the pinned `strands-agents-tools` to
`spec.requirements`. It also bundles skills: every
`os.path.join(_skills_dir, "<name>")` in the code is resolved against the APPROVED
AGENT_SKILLS records and downloaded into `skills/<name>/` next to `main.py` (path-traversal
guarded, 50 MB per skill). A missing, oversized or failed skill is logged and skipped.

Tests: `test_studio_retired.py` (what is refused and what is kept), `test_studio_agents.py`
(re-publishing bodies the canvas posted at three dates, `tests/fixtures/studio_stored/`),
`test_studio_stored_code.py` (the output of the canvas's eight sample flows, frozen in
`tests/fixtures/studio_generated/`) and `test_studio_artifact.py`.

## Provenance / 来源

The canvas, its code generators and its local-debug services were ported from
[xiehust/strands_studio_ui](https://github.com/xiehust/strands_studio_ui) (last baseline:
PR #31, merge `69318ab`). All of that code is removed. What remains of it here is the
generators' output in the test fixtures above and in existing agents' specs. The last
version with the canvas is commit `6507e21c`; its copy of this page holds the porting
notes and the publish contract.
