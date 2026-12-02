# A2A Routing Demo · A2A 路由演示

A five-minute walkthrough showing the Registry's A2A layer end to end:
discovery, card-driven routing, standard A2A invocation, and governance.
五分钟演示 Registry A2A 层的完整闭环：发现、名片驱动路由、标准 A2A 调用、治理开关。

**Cast · 角色**

| Agent | Role | Transport on card |
|---|---|---|
| `front-desk` | Routing agent: no domain knowledge; its Delegation tools (`discover_agents` / `call_agent`) find Specialists via Registry hybrid (keyword + semantic) search | (HTTP runtime agent) |
| `aurora-faq-a2a` | Product FAQ Specialist, a REAL A2A-protocol server (serverProtocol=A2A) | `a2a-jsonrpc` |
| `hr-assistant` | HR policy Specialist (managed harness) | `agentcore-http` |
| `aurora-support` | Product support Specialist with a knowledge base (managed harness) | `agentcore-http` |

`front-desk` is an ordinary agent created from the `routing-agent` scenario
template: in the console (V2 or V3 create → **Routing agent**), or with
`scripts/deploy_frontdesk_agent.py` (below). Any agent with Delegation switched
on can play the router.
`front-desk` 是由 `routing-agent` 场景模板创建的普通 Agent：在控制台（V2 或 V3
新建 → **路由 Agent**）创建，或用下文的 `scripts/deploy_frontdesk_agent.py`
部署。任何开启了委派的 Agent 都可以担任路由。

All four must be **APPROVED** in the Registry, because discovery only sees
APPROVED records. The three Specialists' cards must also carry
`launchpad.agent_id` (cards written before Delegation lack it and are never
offered): redeploy them, or run the card backfill below. Specialists must accept
IAM inbound auth (not JWT only).
四者的注册记录都需处于 APPROVED（发现只看已发布记录）。三个专家 Agent 的名片还必须带
`launchpad.agent_id`（委派上线前写入的名片没有它，不会被提供给模型）：重新部署它们，
或运行下文的名片回填。专家 Agent 须接受 IAM 入站认证（不能只接受 JWT）。

## 1. The business-card wall · 名片墙 (1 min)

Registry → AGENTS · A2A tab. Open `aurora-faq-a2a`: the drawer's AGENT CARD
panel shows transport `a2a-jsonrpc`, a **resolvable endpoint** (copy button;
`/.well-known/agent-card.json` under it really answers), and the skills
configured at create time. Compare with `aurora-support`: transport
`agentcore-http`, skills **derived from its knowledge base** description.

注册中心 → AGENTS · A2A。打开 `aurora-faq-a2a`：AGENT CARD 面板显示
`a2a-jsonrpc` 传输、可解析端点（复制按钮）和创建时配置的技能；对比
`aurora-support`：`agentcore-http` 传输、技能派生自其知识库描述。

## 2. Routing · 智能路由 (2 min)

Registry header → **⇄ A2A DEMO**. Pick `front-desk` as the agent (the picker
lists only agents with Delegation; with none, it links to creating a Routing
agent).

- Ask **"What is Aurora Deck's refund policy?"**. DISCOVER shows the
  semantic-search hits (aurora cards rank top) with each card's transport,
  SELECT shows the chosen Specialist and the model's routing reason, INVOKE
  shows the message sent to `aurora-faq-a2a` over `a2a-jsonrpc` (a standard
  JSON-RPC `message/send` call) and its reply, and RESPOND shows the answer.
- Ask **"How many paid vacation days do employees get?"**. Routing flips to
  `hr-assistant` over the harness transport (`agentcore-http`). Same router,
  different wire protocol, decided entirely by the card.

The trace is the router's own `delegation_trace`: the demo invokes it through
the platform's ordinary invoke chain, so its `live` endpoint and budgets apply.
先问产品问题（退款政策），观察四个阶段卡片：发现命中及各名片的传输、选中的专家与路由
理由、经 `a2a-jsonrpc`（标准 JSON-RPC `message/send`）发往 `aurora-faq-a2a` 的消息
及其回复、最终回答。再问 HR 问题（年假），路由自动切到 `hr-assistant`，传输协议由名片
决定。阶段卡片展示的是路由 Agent 自己的 `delegation_trace`。

## 3. Governance · 治理开关 (2 min)

1. Registry → `aurora-faq-a2a` record → **REJECT** (never DISABLE:
   DEPRECATED is terminal).
2. Re-ask the refund question: DISCOVER no longer lists it; front-desk
   degrades honestly (routes to another aurora card or says no specialist).
3. **APPROVE** the record again → next question routes back.

在注册中心 REJECT `aurora-faq-a2a`（勿用 DISABLE，它是终态），重问退款问题：
发现阶段不再出现它，前台诚实降级；重新 APPROVE 后恢复路由。Registry 由
“目录”变成实时的上下架控制面。

## Redeploying the cast · 重建演员

```bash
cd backend
# the front-desk Routing agent, from the routing-agent template (creates it, or
# redeploys it in place); the platform derives its IAM and injects the registry id
uv run python scripts/deploy_frontdesk_agent.py --api http://localhost:8000
# backfill Agent cards (launchpad.agent_id, inbound mode, skills) in every
# workspace with a registry; preview first, then for real. Approval is kept:
# a record APPROVED before is published again, REJECTED / DEPRECATED are skipped
uv run python scripts/refresh_a2a_cards.py --dry-run
uv run python scripts/refresh_a2a_cards.py
```

The backfill is admin-run by hand (never on startup); `--workspace <id>`
limits it to one workspace.
名片回填由管理员手动运行（从不在启动时运行）；`--workspace <id>` 只回填一个工作空间。

`aurora-faq-a2a` was created through Agent Management (Strands zip →
SERVICE PROTOCOL = A2A). See
[architecture.md](architecture.md#creation-entrances) for that entrance, the
Registry / Runtime rows of its service-mapping table for how an A2A agent is
catalogued, discovered and invoked, and its
[Delegation](architecture.md#delegation-agentspecdelegation) section for how
the router discovers and calls Specialists.
