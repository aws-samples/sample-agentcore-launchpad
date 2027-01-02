# 架构 / Architecture

AgentCore Launchpad 是覆盖在 Amazon Bedrock AgentCore 之上的一层轻量、有明确取舍
的平台。控制台中的每项能力都映射到一个真实的 AgentCore 服务和你账号里的真实资源
——平台的职责是为这些服务提供统一的 create → deploy → invoke → observe 体验,而
不是重新实现它们。

English: [architecture.md](architecture.md)

## 系统图

```
 Browser
 ┌─────────────────────────────┐
 │ Platform console  :5173     │
 │  Overview · Create ·        │
 │  Agents · Chat ·            │
 │  Registry · Governance ·    │
 │  Evaluation                 │
 └──────────────┬──────────────┘
                │ /api  /v1
                ▼
 ┌─────────────────────────────┐
 │ Platform backend  :8000     │
 │  FastAPI                    │
 │  · deploy pipeline          │
 │  · invoke chain (/api,/v1)  │
 │  · SQLite ledger (data/)    │
 └──────────────┬──────────────┘
                │ boto3 (bedrock-agentcore control + data planes)
                ▼
 ┌───────────────────────────────────────────────────────────────┐
 │ AWS · us-west-2                                                 │
 │  AgentCore: Runtime · Harness · Memory · Gateway · Identity ·   │
 │             Registry · Policy(Cedar) · Evaluation/Optimization  │
 │  Shared infra (CDK launchpad-base): S3 · ECR · CodeBuild ·      │
 │             Cognito · IAM exec role · HR Lambda · Facts API     │
 │  Observability: CloudWatch Logs（旧版 + 按 Agent 统一）           │
 └───────────────────────────────────────────────────────────────┘
```

## 四层映射(来自 prompt.md)

项目简报把 AgentCore 能力组织为四层;每一层在本仓库中都有真实、可运行的代码支撑。

| 层 | 平台入口 | AgentCore 服务 |
|---|---|---|
| **1. 构建核心(Build Core)** | Create Agent(方式A/B/C)、统一管道、Chat 记忆 | Runtime、Harness、Memory |
| **2. 构建工具(Build Tools)** | 工具目录、内置工具演示 | Gateway(REST + Lambda → MCP)、内置工具(Code Interpreter、Browser) |
| **3. 治理(Governance)** | Governance 页面、Registry 控制台、trace 面板 | Observability(Transaction Search)、Registry、Policy(Cedar) |
| **4. 评估与优化(Evaluation & Optimization)** | Evaluation 页面、Experiments(`?view=experiment` 子页:阶段流水线 + 判定语义化) | Evaluation(batch + online、LLM-judge、insights)、Optimization(config bundles、A/B、canary) |

## 平台 ↔ AgentCore 服务映射

| AgentCore 服务 | 平台如何使用 |
|---|---|
| **Runtime** | 托管 zip 与 container Agent(`CreateAgentRuntime`);调用链访问 runtime 数据面。Agent 详情中的只读「版本与端点」面板通过 `GET /api/agents/{id}/versions` 读回 `ListAgentRuntimeVersions` + `ListAgentRuntimeEndpoints` 的全部分页,让操作者看到不可变版本列表、`DEFAULT` 端点以及任何固定在某版本上的命名端点。 |
| **Harness** | 托管方式B Agent(`CreateHarness`)——托管入口,无构建产物。同一「版本与端点」面板对 harness 类 Agent 读取 `ListHarnessVersions` + `ListHarnessEndpoints`。 |
| **Memory** | 一个共享的 `launchpad_memory` 单例:短期 session 事件 + 长期语义与用户偏好策略。命名空间只按 `{actorId}` 分区(没有 `{agentId}` 模板变量),因此平台把 Agent id 折进 actor——`scoped_actor(agent_id, human)` → `<agent>__<human>`——从而让**短期事件与长期记录**(`/facts/<agent>__<human>`)都按 Agent 分区。生成的 Strands Runtime 通过 `AgentCoreMemorySessionManager` 恢复短期对话。Claude Agent SDK 容器为每次调用创建独立的 `MemorySessionManager`,通过 `UserPromptSubmit` Hook 注入有界的短期对话及 `/facts/<actor>`、`/preferences/<actor>` 记录,并在调用成功后把 USER/ASSISTANT 对作为一个事件持久化。A2A Runtime 使用 `<agent>__a2a__<contextId>`,因为直接 A2A 调用目前没有经过身份认证的 human actor envelope。一个 Agent 学到的偏好不会串到同一个人的另一个 Agent 或 A2A context;台账仍存裸的 human actor 用于展示。 |
| **知识库（Knowledge Bases）** *（Bedrock，不属于 AgentCore）* | 托管 Bedrock 知识库（`type: MANAGED`——向量库、嵌入与重排都由服务负责）是接地层：`MANAGED_KNOWLEDGE_BASE_CONNECTOR` 类型的 S3 数据源、ingestion 作业，以及 `Retrieve` / `AgenticRetrieveStream` 检索。Agent 既可以经专用 MCP 网关 `launchpad-kb-gw` 挂载（托管 Harness），也可以通过烤进生成的 zip/container 代码里的 `kb_search` / `kb_deep_search` 工具挂载——详见「托管知识库」一节。 |
| **Gateway** | `launchpad-gw` 把一个 REST API(office-facts)和一个 Lambda(hr-database)转成带 Cognito-JWT 鉴权的 MCP 工具;Agent 的工具调用经由它流转。治理页为已纳管的 Gateway 管理 **Gateway 限流**（2026 年 8 月 GA）：`ListGatewayRateLimits` / `CreateGatewayRateLimit` / `UpdateGatewayRateLimit` / `DeleteGatewayRateLimit` 位于网关详情的「限流」面板之后，服务端校验并记入 `policy_changes`。 |
| **Identity** | 支撑网关的 token vault——一个 OAuth2 provider(Agent 出站鉴权)和一个 API-key provider。**入站认证**（P3）：一个 Runtime 同一时间只接受 IAM（SigV4）*或* `customJWTAuthorizer` 之一；解析顺序为 `spec.inbound_auth` > 工作区默认值（`Workspace.settings.inbound_auth_default`）> IAM，每次部署快照到智能体行，且每次 Create/UpdateAgentRuntime 都回显授权器（UpdateAgentRuntime 会重置省略的授权器）。`POST /api/agents/{id}/inbound-auth` 原地切换（同一 ARN，新版本）。所有 JWT 编辑处（向导、工作区默认值、智能体页面可编辑的切换对话框）都可以从 OAuth2 凭证取发现 URL（`GET /api/identity/connections/oidc-sources`，从不取其出站客户端 id），并在签发者不是工作区用户池时给出警告：平台调用都携带工作区 Cognito 令牌，因此调用链会提前以 `agent.inbound_issuer_mismatch` 拒绝这类智能体。JWT 智能体经数据面 HTTPS 端点以 Bearer 调用——Chat 的「以用户身份调用」发送登录用户的 Cognito JWT，否则使用工作区 M2M 令牌；两种情况下 Memory actor 都保持 `scoped_actor(agent, human)`。`obo` 网关目标以 `grantType: TOKEN_EXCHANGE` 绑定携带 `onBehalfOfTokenExchangeConfig` 的凭证（需要 CUSTOM_JWT 网关与支持 RFC 8693／RFC 7523 的 IdP；Cognito 返回 422；凭证的签发者与网关入站签发者不同时返回非阻断的 `warnings[]` 条目）。设计见 [identity.md](identity.md)。 |
| **Registry** | GA 的 `agent-registry` 服务托管 `launchpad-registry`，编目 A2A Agent、MCP 服务器与 AGENT_SKILLS。`services/agentcore/registry.py` 把 GA 的 `AGENT/MCP/SKILL` 与 `data/dataSchemaVersion` 模型翻译成稳定的 Launchpad descriptor 契约；其他 AgentCore 服务仍在 `bedrock-agentcore` 之下。GA 的唯一性约束是 `(name, recordVersion)`，因此新建记录使用带类型后缀的初始版本（`1.0.0-a2a`、`1.0.0-mcp`、`1.0.0-skill`），内容编辑会保留该后缀。Registry 可用时，每次部署都会自动创建并提交一条 A2A 记录。在 SCP/IAM 策略拒绝 Registry 初始化的账号中，bootstrap 会把该能力记为不可用，仅属于 Registry 的 API 返回 503，部署管道只跳过 register 阶段；Runtime/Harness 部署仍然可用。控制台也支持手动注册——外部远程 MCP 服务器(streamable-http URL)与技能(SKILL.md → 制品桶)——并驱动完整生命周期:提交 → 批准/驳回(REJECTED 仍可改判批准)、下架(终态——已实测,之后只能删除)、删除。注册中心同时是**挂载目录**:`GET /api/registry/attachables` 只向创建向导提供 APPROVED 的 MCP/技能记录,MCP 记录按 URL 分流——共享网关 URL 挂为 `agentcore_gateway`(OAuth),其他 URL 挂为 `remote_mcp`(暂不带鉴权)——技能按其 s3 路径经 `skills[{path}]` 挂载。治理页可以把一个既有的 AgentCore Gateway 导入为**一条** MCP 记录，其中包含 Gateway 端点与它完整的已发现工具目录；旧的按 target 逐条的记录会一直保留，直到该 Gateway 记录 APPROVED 之后被显式下架。Registry 的批准控制的是目录可见性，而不是 Gateway 授权。`GET /api/registry/attachables` 会把目录状态与 Harness 可挂载性分开报告，并在服务端解析 Gateway 鉴权方式。对于已部署 Launchpad A2A Agent 所拥有的 A2A 记录，Registry 抽屉的「实时名片」会读取运行时此刻实际提供的名片（`GET /api/registry/records/{id}/live-agent-card` → 以账本中的 `Agent.arn` 调用数据面 `GetAgentCard`，AWS 为此打开的会话随即结束），并与记录中存储的名片做对比；实时名片不落账本——AWS 始终是事实来源。两份名片的 `version` 都来自同一个平台常量——`services/agentcore/registry.py` 中的 `A2A_CARD_VERSION`：A2A 运行时模板在打包阶段把它传给 Strands `A2AServer(version=...)`，`build_a2a_card` 在注册阶段把它写进记录，因此两边从构造上就是一致的。它**不是** AgentCore 运行时版本（`Agent.version`，显示在「版本与端点」面板）——运行时版本由 Create/UpdateAgentRuntime 在模板渲染完成之后才分配，名片无法携带。在该常量出现之前发布的 A2A Agent 仍会提供 Strands 默认的 `0.0.1`，而记录里是 `1`；对比会持续标出差异，直到下一次重新发布（重新渲染 + 重新注册）让两边收敛。Registry 页面对同一个注册中心提供两种视图：**发布者列表**（`GET /api/registry/records` → 控制面 `ListRegistryRecords`，包含所有状态的全部记录）与**消费者视图**（`?view=discoverable`，`GET /api/registry/records/discoverable` → 数据面 `ListDiscoverableRegistryRecords`，按 `nextToken` 翻页到底）——即拥有数据面访问权限的消费者或 Agent 实际能发现的记录。发现摘要不含 `descriptors`，点开某一行才读取完整记录。在同一页面会话中拉取过消费者视图后，凡不在其中的控制面记录都会打上「不可发现」标签（DRAFT / PENDING_APPROVAL / REJECTED / DEPRECATED 是预期情形）——两份列表的差异才是这项功能的意义。发布者列表的搜索框调用 `GET /api/registry/records/search` → `SearchDiscoverableRegistryRecords`，可选 `searchType`（默认 HYBRID，另有 SEMANTIC、KEYWORD），类型筛选以 `filters` `{recordType: {$eq}}` 交给服务端；它按 `nextToken` 翻页，最多取 100 条（某一页可能不满甚至为空，却仍带 token），并在 `truncated` 中标明是否还有更多。HYBRID / SEMANTIC 每页最多 20 条、总计最多 20 条，KEYWORD 每页最多 50 条；不支持语义检索的区域会拒绝显式的 HYBRID / SEMANTIC（`ValidationException`，reason 为 `UnsupportedInRegion`），封装层随即改用 KEYWORD 重试，返回中的 `search_type` 标明实际使用的排序方式。委派方从自己的运行时内检索同一个注册中心（`SearchDiscoverableRegistryRecords`），只会拿到本项目范围内、带 `launchpad.agent_id` 的 APPROVED Agent 名片（见[委派](#委派agentspecdelegation)）。 |
| **Policy** | 挂接到网关的 Cedar 策略引擎,初始挂载模式由操作员选择(默认 `ENFORCE`,可选 `LOG_ONLY`);deny 决策会带上作出判定的 policy id。Harness 的一次调用在调用时被拒(带 `context.input` 条件的规则;不带条件的拒绝会直接把工具从 `tools/list` 中过滤掉)时,Chat 识别其返回的错误 `toolResult`(`services/policy_denials.py`,与 Policy Test 共用),推送 `policy_denied`,V2 Chat 在 as_user 授权卡片旁显示策略拦截卡片,并保存为 `policy` 历史行;ZIP Runtime 暂不转发工具结果。支持 NL → Cedar 策略生成。引用已被删除的引擎时,治理页面显式展示失效引用而不是报错,策略变更返回 409,创建并挂载会替换该引用。 |
| **Evaluation** | 基于 CloudWatch trace 的真实 `StartBatchEvaluation`。运行范围三选一:**数据集**(回放条目——多轮 scenario 在同一 session 内顺序回放)、显式 **session id 列表**、或**时间窗口**(`lookback_hours` 1–336——被动模式:不产生新调用,用 `filterConfig.timeRange` 圈定既有流量)。14 个通用提示词模板评估器(12 个 trace/session 级和 2 个普通工具调用级)、2 个技能 `TOOL_CALL` 提示词模板评估器,外加 3 个仅限真值的程序化 `Builtin.Trajectory*Match` session 级匹配器(仅当数据集 scenario 定义了 `expected_trajectory` 时可选),以及在 `?view=evaluators` 子页支持完整 CRUD 的**自定义评估器**，共三种定义——**LLM 评审**（`llmAsAJudge`：带占位符的指令、数值量表、Bedrock 评审模型）、**派生**（`derived`：在所选模型上运行某个 Builtin/ThirdParty 基础评估器的提示词）与**代码评估器**（`codeBased.lambdaConfig`：位于 workspace 同区域的 Lambda 函数 ARN 加 1–300 秒超时，默认 60；没有指令、量表与模型）。任何定义在 `CreateEvaluator` 上都必须带 `level`。评审模型默认 `global.openai.gpt-6-sol`（LLM 评审与派生评估器，控制台与助手评估资产均如此）；`CreateEvaluator`/`UpdateEvaluator` 会以固定的 `max_output_tokens=10` 试调模型，而 GPT-6 要求 ≥ 16（显式设置 `inferenceConfig.maxTokens` 也不改变该试调），因此仅对这一种 `ValidationException` 改用 `global.anthropic.claude-sonnet-5-5` 重试一次，并在返回的 `model_fallback`（`{requested, used, reason}`）中说明——助手的资产物化会在重试前把回退信息及其独立的 client token 记到资源上，恢复中断的操作时重建的请求与之完全一致。控制台详情投影带 `definition: judge|derived|code`；`UpdateEvaluator` 为全量配置替换，因此更新载荷必须与评估器自身的类型一致——用评审载荷更新代码评估器（或任何跨类型组合）会被 `evaluator.definition_mismatch` 拒绝，而不是被静默转换。代码评估器的 Lambda 接收 `{schemaVersion, evaluatorId, evaluatorName, evaluationLevel, evaluationInput.sessionSpans, evaluationReferenceInputs, evaluationTarget}`，返回 `{label, value?, explanation?}` 或 `{errorCode, errorMessage}`（限制 300 秒 / 6 MB）；控制台**不管理其 IAM**——批量/在线运行作为 `evaluationExecutionRoleArn` 传入的评估执行角色需要对该函数拥有 `lambda:InvokeFunction` + `lambda:GetFunction` 权限，且函数的资源策略须允许 `bedrock-agentcore.amazonaws.com`，两点都以提示形式写在 ARN 字段下方。代码评估器在所有可选自定义评估器的地方（批量运行、实验、在线配置）均可选用。账号列举失败时（spoke 角色上 `ListEvaluators` 被拒、限流或非 AWS 错误），`GET /api/eval/evaluators` 仍返回内置评估器，并附加 `custom_unavailable: {code, message}`（映射后的 `aws.*` / `workspace.assume_role_failed` 代码或 `evaluators.list_failed`，消息为通用文案——绝不回显原始 AWS 文本），并记录一次 warning 日志；评估器页面以横幅、V2 选择器以行内提示展示，列举失败绝不会被当成账号没有自定义评估器。普通评估可选 `Builtin.FailureAnalysis`，在保留逐会话评分的同时生成失败快照。旧版报告作为历史记录保留。数据集以 devguide scenario 形式存于 SQLite(`?view=datasets` 子页:scenario 编辑器、JSON/JSONL 导入),一键单向同步为 AWS Dataset 资源。AWS 数据集不再声明 schema type（2026-11 移除；`GetDataset`/`ListDatasets` 不再返回，`CreateDataset` 也不再传）：同一数据集可混合固定场景（`turns`）与动态场景（无 `turns`；有 `input` 和/或 `actor_profile`），每条样例按自身字段决定如何运行（`scenarios.scenario_kind`）——带 `turns` 的条目即使同时有 `actor_profile` 也按回放执行，只有 `input` 的动态条目按单轮回放，由 actor 驱动的条目走人设模拟（本平台要求它有开场 `input`）。云端数据集只要 `ACTIVE` 即可运行；其详情从草稿样例推导 `kind`（`predefined`/`simulated`/`mixed`/`empty`）与 `has_personas`:首次同步创建数据集(`CreateDataset`),之后每次同步都原地编辑该数据集的**草稿(DRAFT)**(按 `scenario_id` 把本地 scenario 与 `ListDatasetExamples` 做差:云端独有 → `DeleteDatasetExamples`,有变化 → `UpdateDatasetExamples`,本地独有 → `AddDatasetExamples`;每次调用都经 `UPDATING` 轮询到 `ACTIVE`,无差异时不发任何写调用,AgentCore 生成占用草稿时返回 409 `dataset.generation_running`),因此数据集 id、已发布版本与未改动的示例得以保留;**发布版本**(`CreateDatasetVersion`)把草稿快照为不可变的编号版本,并把 `draftStatus` 从 `MODIFIED` 翻为 `UNMODIFIED`。行上的 `cloud` blob 缓存 id/ARN/状态以及 `draft_status`、`example_count`、`last_sync`(最近一次同步的 `{added, updated, deleted, unchanged}`)与版本列表(`ListDatasetVersions`);仅云端的数据集以只读方式展示同样信息并同样可发布,单个已发布版本可删除(带 `datasetVersion` 的 `DeleteDataset`)。云端数据集运行可**固定到某个已发布版本**(`dataset_version`,在创建运行行之前先对照 `ListDatasetVersions` 校验;随后 `GetDataset` 与 `ListDatasetExamples` 读取该快照,回放的 scenario 与真值即该版本的内容);默认使用草稿,固定的版本记录在运行上并在运行列表显示为 `· v<N>`。已记录的副本若 AWS 已不认识(`ResourceNotFoundException`)或已经控制台删除,下次同步会重新创建;scenario 真值(断言/期望回复/期望轨迹)经 `evaluationMetadata.sessionMetadata` 注入批量评估。数据集场景调用遇到上游偶发错误(流中途的 `runtimeClientError` / `internalServerException`、限流、5xx,或 Harness 循环在工具步骤后中断、没有作答——stop reason 为 `tool_result` / `tool_use` 的 `harness.incomplete_response`)时,会在新会话中重放该场景,最多再试 `TRANSIENT_SCENARIO_RETRIES`(2)次,之后才让运行失败;Harness 的预算停止(超时、执行上限)不重试,失败的运行会注明场景。**模拟用户**场景例外：SDK 执行器会吞掉 Agent 调用的异常，因此 `simulation.run_simulated_scenario` 重新抛出原始异常（Harness 超时于是同样重放一次），重试后仍失败的人设场景会被**跳过**——记入 `scenario_failures`（`[{scenario_id, retries, code, error}]`，V2 任务详情显示提示），其余人设照常运行并计分；只有没有任何场景产出会话时运行才失败（2026-10-10 实测：一次 Harness GPT-6 调用 600 秒未输出任何 token，曾让一次运行的六个人设全部作废）。V2 任务向导可选择模拟用户数据集，选中后需指定扮演用户的模型（`actor_model_id`）。账户单批次锁与队列语义不变。操作员可在运行页**停止**任意活跃运行(`POST /api/eval/runs/{id}/stop`):批次已在 AWS 上存在的运行用 `StopBatchEvaluation` 停止(STOPPING → STOPPED——已评判的会话保留结果,轮询器记为部分分数),仍在排队的运行在到达 AWS 之前于本地取消,正在回放数据集的运行在提示词之间停止且不会调用 `StartBatchEvaluation`。三种情形都以终态 `stopped` 结束(绝不记为 `failed`),原因为「stopped by operator」;不暴露 `DeleteBatchEvaluation`。运行行只保存每个评估器的**平均分**(`evaluatorSummaries.statistics.averageScore`,并带上它覆盖的评分条数 `count` = `totalEvaluated`;AWS 对代码评估器不给 `statistics`,运行结束时改从批次结果日志流计算该评估器的均值);架构助手下一步卡片显示的是按极性归一化、按条数加权的均分(`runMeanScore`),与任务详情按全部结果计算的归一化均分一致;**每个分数背后评审模型给出的理由**只存在于批次自己的结果日志流中(`GetBatchEvaluation.outputConfig.cloudWatchConfig` → `/aws/bedrock-agentcore/evaluations/batch-evaluations/results/default` 下的 `run-<batchId>`,`gen_ai.evaluation.result` 记录),Runs 页面在选中终态运行时按需读取(`GET /api/eval/runs/{id}/results`,绝不持久化),渲染为「会话结果」面板 —— 按会话分组,每条评审一行(评估器、层级、得分、标签、可展开的理由;span 级评估器每次工具调用一行),并链接到可观测性的会话详情。 **在线评估**(`?view=online`):每个 agent + evaluator 集合对应一个 AgentCore `OnlineEvaluationConfig`,按采样比例(0.01–100 %)在会话空闲超时后对真实会话打分,不产生新的调用;结果写入 `/aws/bedrock-agentcore/evaluations/results/<configId>`(同时以 EMF 指标落到 `Bedrock-AgentCore/Evaluations`),控制台用 Logs Insights 聚合(每个 evaluator 的均值 / 标签分布 / 趋势 / 带 judge 解释的最近记录)。页面列出 workspace 账号内**全部**配置并按归属分类:`agent`(本控制台创建,可全操作)、`experiment`(`exp_*`/`can_*` 实验 arm,只读)、`external`(仅暂停/恢复/删除)。Update 始终发送完整 `rule`(AWS 整体替换),从未被调用过的 agent 创建时会被拒绝(AWS 校验日志组存在)。 在线配置可选择失败分析和其他评估器（仅限普通在线配置：实验和 canary 的评估器集合会以 `<prefix>.evaluator_unsupported` 拒绝它，因为它会写入端点级的失败模式并按会话计费）。运行失败分析的配置会在会话评分上方显示该 Agent 端点的持续失败模式（`GET /api/eval/agents/{id}/findings`）：二者是两次独立读取，因为 AgentCore 按 `service.name` 而不是按配置归并相关失败，失败模式可能晚于评分出现，也可能不出现。旧的定期或按需报告只读。 在线评分同时出现在查看会话的地方:可观测性的会话详情带一个「在线评估」区块(该会话在所有配置下的结果记录,按归属分类,失败降级——结果查询失败不会影响追踪),概览页新增 **在线质量 · 24h** tile(对 workspace 内 agent 持有配置做极性归一、按计数加权的均值,120 秒缓存,没有配置时不调用 AWS)。二者都通过 `SOURCE logGroups(namePrefix: ['/aws/bedrock-agentcore/evaluations/results/'])` 一次读取全部结果日志组。第三种**即时**模式从可观测会话详情同步调用数据面 `Evaluate` API 对单个会话打分(SCORE NOW:≤5 个 evaluator、每次调用 ≤10 条结果、不持久化)——用于试跑自定义 evaluator 或排查某个可疑会话;需要留档的分数仍由批量运行给出。 **基于运行的优化建议**（V2 任务详情）：已完成的运行以其会话为范围启动 `StartRecommendation`：系统提示词任务以其批次作为 `agentTraces.batchEvaluation`（若运行中有红线测试会话——架构助手标为 `adversarial` 的黄金测试，如注入、索取未公开信息、施压要求越界建议，其内容会让 AgentCore 拒绝整条推荐——则排除这些会话、内联传入其余会话的 span，并在行上记录 `result.excluded_sessions`；这些场景仍参与评估），工具描述任务（不接受批次来源）内联传入相同会话的 span；Managed Harness 的输入实时读取自 `GetHarness`（及其 Gateway target 工具 schema，按 `allowedTools` 过滤），其他 Agent 先回退到配置，再要求用户必填输入。`eval_recommendations` 行保存任务 id 与确认后的输入，读取时从 `GetRecommendation` 刷新。系统提示词也可以改由已注册的 `gepa_lite` 提供方生成（创建请求带 `provider` 与 `model_id`）：复用实验 RECOMMEND 阶段的反思流程，读取该运行自己的批次结果流与会话记录，在后台线程中执行，行上以 `provider-` 指针代替 AWS 推荐 id（重启后仍未结束的行会显示为已中断）——AgentCore 任务拒绝输入时可用它兜底（其提示词攻击防护会把部分正常的中文系统提示词直接拒掉）。Managed Harness 运行的已完成系统提示词建议，既可在架构助手第 3 步、也可在任务详情页**接受**：先在可编辑的对话框中审阅提示词，用审阅后的文本重新发布 Harness（`accept` 请求体 `system_prompt`；`accepted.edited` 记录是否经过修改）。 |
| **Optimization** | 推荐 → 配置捆绑(configuration bundles)→ 网关 A/B(config-bundle 50/50)→ target-based canary → verdict → promote → cleanup。系统提示词推荐**可插拔**:默认走 AgentCore 推荐任务,也可选第三方 provider(`gepa_lite`——对所固定评估运行的逐会话 judge 分数、解释与对话记录做一轮 GEPA 式反思,模型为操作员选择的 Bedrock Converse 模型;同一轮反思也可改写 Agent 自带工具的描述),绕开 `StartRecommendation` 及其内容过滤;产出的提示词与工具描述仍写入 treatment 配置捆绑,由后续 A/B 测试衡量。发送流量阶段的数据集回放为并发发送(在途请求上限 `TRAFFIC_MAX_CONCURRENCY` = 10,可用 `LAUNCHPAD_TRAFFIC_CONCURRENCY` 下调);一条 prompt 即一个 session 即一个分组,因此不影响分流。金丝雀的回放则改为成对进行：每条 prompt 同时发给两个版本。 |
| **Observability** | 通过 CloudWatch Logs Insights 同时读取两种遥测布局：旧版 trace 位于 `aws/spans`，统一后的 trace、日志和 prompt 位于 `/aws/bedrock-agentcore/runtimes/<agent_id>-<endpoint>`。Span 记录按 session 渲染为链路面板。Agent 详情的「运行日志」卡片通过 `FilterLogEvents`（`GET /api/agents/{id}/runtime-logs`）读取 Runtime 原始的 stdout/stderr：日志组由服务端根据 Agent 记录推导，指定会话时只读取以该会话命名的流，共享的 `otel-rt-logs` 流默认排除。在可能承载其他主体私有会话的 Agent（系统预置 Agent）上，不以会话命名的流（Harness 的流、`otel-rt-logs`）中的行，仅当其内容指明调用方可见的会话时才显示——代价是该 Agent 的 print 类 stdout 永不显示；卡片会提示隐藏了多少行（按关键词筛选时不提示行数，否则会暴露哪些被隐藏的行匹配该关键词）。其他 Agent 照常显示这些行。 |
| **内置工具(Builtin Tools)** | Code Interpreter(`aws.codeinterpreter.v1`)与 Browser(`aws.browser.v1`)各有一个可运行的演示端点。 |

## 统一的五阶段部署管道

所有创建方式统一收敛到同一组有序阶段,定义在 `backend/app/deployer/pipeline.py`:

```
generate → package → provision → deploy → register
```

每种方式为每个阶段贡献一个可调用函数(或省略以跳过)。阶段进度持久化在
`Deployment` 行上,并作为 JSONL 事件镜像进 `Job` 日志,因此重启后的后端会从第一个
未成功的阶段继续(启动时执行 `resume_pending_jobs()`)。

`resume_pending_jobs()` 只是 `create_app` 里九个启动钩子之一，它们对在途工作的处理各不相同：
部署 / 引导 / 卸载 / 清除类任务和评估资产操作会**恢复**；已启动批量评估的评估运行与 Policy
变更会从 AWS **对账**；尚未启动批量评估的评估运行、Skill Lab 任务和进行中的架构助手回合会被
**标记为中断失败**；实验 / 金丝雀的 `running_action` 标记会被**清除**，需用户重试；数据管道和
第三方 provider 的优化建议任务会在**下次读取时失败**，因此启动日志里不会出现它们；没有恢复
入口的 `Job.type` 则会**滞留**。`backend/scripts/inflight.py`（基于 `app/services/inflight.py`）
以只读方式读取台账——不构建应用、不调用 AWS——列出每一条在途记录及其 `restart_outcome`；
其退出码（`0` 无在途、`2` 仅恢复 / 对账、`3` 有记录会失败、被清除或滞留）就是生产环境更新
流程中重启前的检查步骤。一个防漂移测试会解析 `create_app` 与 `starters` 字典，新增启动钩子
或可恢复任务类型在清单完成分类之前都会让测试失败。

| 阶段 | 方式B — harness | 方式C — zip_runtime（以及已有的 studio Agent） | 方式A — container | byoc — 自带代码 |
|---|---|---|---|---|
| **generate** | 从 AgentSpec 构建 `CreateHarness` 请求 | 渲染 Strands 模板(studio:原样适配已保存的画布代码) | 组装 ARM64 构建上下文(Dockerfile + `main.py` + `.claude` 脚手架) | *不生成代码。* 校验已暂存的上传(或 ECR 镜像),并把服务端核验的溯源信息(sha256、上传者、时间)写入 spec |
| **package** | *跳过*(无产物) | 解析 → 带 hash 的 lock → `--require-hashes` 安装 ARM64 wheels → zip → S3 | zip 上下文 → S3 → CodeBuild(docker build+push)→ ECR → 解析 digest → 扫描闸门 | `code_zip`:下载 → 安全解压 → 校验入口文件 → 为 linux/aarch64 解析 zip 内的 `requirements.txt`(带 hash 锁定)→ zip → S3;`container_source`:校验 Dockerfile → 与方式A 相同的 CodeBuild → ECR → digest → 扫描闸门;`container_image`:*跳过* |
| **provision** | 复用共享执行角色 | 复用共享执行角色 | 复用共享执行角色 | 按 Agent 的最小权限角色(同一套机制) |
| **deploy** | `CreateHarness` + 轮询 READY | `CreateAgentRuntime` + 轮询 READY | `CreateAgentRuntime(containerConfiguration)` + 轮询 READY | `CreateAgentRuntime`——`codeConfiguration`(用户选择的 Python 版本与入口;仅当部署包内含 ADOT 启动器时才使用它)或 `containerConfiguration`——+ 轮询 READY |
| **register** | A2A 注册记录,自动提交 | A2A 注册记录,自动提交 | A2A 注册记录,自动提交 | 同一个共享 register 阶段——byoc Agent 是 Runtime 型,聊天/版本/可观测按 Runtime 处理 |

典型耗时:harness ≈ 30 秒,zip ≈ 1–3 分钟(含 pip),container ≈ 2–4 分钟(实测:CodeBuild 1.7 分钟 + 数秒即 READY)
(经 CodeBuild)。见 [troubleshooting.zh-CN.md](troubleshooting.zh-CN.md)。

### 按 Agent 的执行角色

过去所有 agent 共用一个 `launchpad-agent-execution-role`,其上有 14 条语句、多数是账号级
的。真正的暴露面不在于抽象意义上的通配符,而在于**任何一个 agent 都拥有其他所有 agent 的
触达范围**:挂载其他 agent 的文件系统、读取所有 agent 的 skill 包、检索账号内任意知识库、
改写 gateway 路由。

`app/services/agent_iam.py` 按 spec 为每个 agent 派生角色。Sid 与 CDK 角色保持一致,以便
逐条对比。

| 授权 | 何时产生 | 范围 |
|---|---|---|
| `BedrockModels` | 总是 | 配置的 `model_id` |
| `BedrockMantle*`、Marketplace | `model_source == "mantle"` | project/`*`;Marketplace 由 `CalledViaLast` 约束 |
| `AgentCoreMemory` | 启用记忆 | 记忆单例 |
| `AgentCoreWorkloadIdentity`、`IdentityVaultSecrets` | 有 gateway/MCP 工具或知识库 | — |
| `AgentCoreCodeInterpreter` / `AgentCoreBrowser` | 挂载了对应内置工具 | — |
| `EcrPull` / `EcrAuth` | `method == "container"` | 该仓库 |
| `SkillBundle*` | 挂载了 skill | **本 agent 的**前缀 |
| `ManagedKbRetrieval` | 挂载了知识库 | **已挂载的** KB ARN |
| `A2AInvokePeerRuntimes` | `protocol == "a2a"` | 账号内 runtime |
| `NoPlatformRuntimes`（拒绝） | 授权范围是账号内所有 runtime 时 | Skill Lab worker 和编码 runtime |
| `DelegationDiscover`、`DelegationInvoke*` | 设置了 `delegation` | 工作空间注册中心；白名单中的 ARN，白名单为空时为账号内的 runtime 与 harness（见[委派](#委派agentspecdelegation)） |
| `Telemetry` | 总是 | runtime 日志组 |
| BYO 挂载策略 | 配置了挂载 | **本 agent 的**接入点 |

**刻意保留 `*` 的部分及原因**:`bedrock:AgenticRetrieveStream`、
`bedrock-mantle:CallWithBearerToken`、`ecr:GetAuthorizationToken` 都不支持资源级收窄,
X-Ray 上报与 `cloudwatch:PutMetricData` 同理。这些在语句处就地注明,而不是悄悄收窄。

**移除了两项授权**——值得知道,因为"移除"才是会以运行时失败形式暴露出来的那一类:
`ABTestOrchestration`(19 个动作,含 `CreateGatewayRule`、`UpdateGateway`、
`InvokeAgentRuntime`)本是**平台**用自己凭证做的事;CloudWatch Logs 的**读**动作是控制台
路径,泄漏到了工作负载角色上。`InvokeAgentRuntime` 对 A2A agent 保留,它确实要调用同伴。

**按 agent 的角色并不带来按 agent 的记忆隔离。** 记忆只有一个共享实例,靠把 agent id 折进
actor id 来分区(`services/memory.py::scoped_actor`),不是靠 IAM。按 agent 建记忆是另一
件事。

生命周期:在 `provision` 创建,重新发布时对齐(被去掉的能力会让策略收缩),随 agent 删除
——且必须在 runtime **之后**,因为先删角色可能卡住 runtime 自身的删除。删除失败绝不阻塞
agent 的删除;角色带 `launchpad:agent-id` 标签,便于找到孤儿。`ensure_role` 会接管同名的
已有角色,因此一次半失败的删除不会卡住用同名重建 agent。

Canary 与 A/B 候选版本沿用**生产当前所在的角色**,取自 `GetAgentRuntime.roleArn`。候选版本
是替生产站位的,给它共享角色会让它以生产并不具备的权限被评测;而读取实时值(而非按名字
推导)也让早于本改动部署的 agent 继续可用。

共享角色仍然存在、也仍带宽泛授权:它支撑尚未重新发布的 agent。在所有 agent 迁移完成前
缩减它会抽掉仍在使用它的 agent 的授权,因此该缩减**尚未**执行。

### 构建的供应链

一个已部署产物必须能回答两个问题:里面装了什么,以及正在运行的是否仍是当初构建出来的。
两者都落在 `package` 阶段。

**依赖先解析、再锁定、再校验安装。** 过去这里只有一次针对声明列表的 `pip install`,它
装的是那一刻索引提供的任何版本(平台自带的范围写法也一样),而且不留任何记录。现在该
阶段先用 `uv pip compile --generate-hashes` 针对部署目标解析(aarch64、Python 3.13,在
`app/core/runtime_target.py` 里只写一次,以保证解析与安装不会各说各话),再用
`--require-hashes` 安装。被替换或重新上传过的发行包会让构建失败。lock 以
`requirements.lock` 随 zip 下发,产物自带物料清单。这里刻意没有回退路径:解析失败就是
阶段失败。

解析目标默认是 **`manylinux_2_28` / aarch64**。实测(2026-09-18,在一个已部署的
PYTHON_3_13 直连代码 Agent 内部)AgentCore Runtime 环境为 Amazon Linux 2023、
aarch64、glibc 2.34,因此最高可加载 `manylinux_2_34` 的 wheel;官方文档推荐的
`manylinux2014` 安全但更窄——只发布 `manylinux_2_26`/`2_28` aarch64 wheel 的包
(如 `chromadb` 依赖的 `google-re2`)在该目标下无解。级别可经
`runtime_python_platform`(`LAUNCHPAD_RUNTIME_PYTHON_PLATFORM`)配置;若未来某个
运行时镜像报告更旧的 glibc,`manylinux2014` 是文档化的回退值。由于 pip 把
`--platform` 标签当作精确字符串处理,安装时会传入从配置级别一路降到
`manylinux2014` 的完整标签阶梯。

调用方提供的 `spec.requirements` 还会在 **schema** 校验阶段被要求固定版本
（`app/schemas/requirements.py`），因此控制台会在构建启动前就拒掉范围写法。每项必须是单行 ASCII，
不含控制字符，也不能带以 `-` 开头的环境标记；检查发生在剥离标记之前，防止合法的固定版本后面藏有
`--index-url` 等第二行 requirements 文件内容。固定版本解析和 lock 编译在写入输入文件前也会重复
检查，覆盖旧版已存储的 spec。平台自带的
清单保留范围——`MANTLE_EXTRA_REQUIREMENTS` 的注释解释了 pip 本就应当对同一个项目的两条
规格求交集——可复现性由 lock 提供。Harness 转换是平台唯一一处从别处派生依赖的地方(源
Harness 的 `pyproject.toml`),所以它把那些范围解析成固定版本,而不是被豁免于该规则。它还会把这些
范围本身记录在 `spec.requirement_ranges` 上（只接受纯粹的 `name[extras] <specifiers> [; marker]`
行——URL、VCS 引用、选项与控制字符一律拒绝，因此该字段无法扩大构建的包索引边界），两个控制台的重新发布都会
带上该字段。

这些固定版本是针对*转换当时*的平台清单解析出来的，而平台自己的版本约束会变（`boto3>=1.43.66` 迫使
`botocore>=1.43.66`；`strands-agents==1.47.0` 把 `mcp` 限制在 `<2.0.0`）。Agent spec 的每一次 zip
构建——package 阶段，以及金丝雀的候选/恢复版本铸造——都经过 `zip_runtime.build_agent_zip`。当**转换副本**
（设置了 `spec.source_harness`）的锁定失败时，它会针对*当前*平台清单把副本的固定版本重新解析一次——每个项目
优先用记录下来的范围；对于记录范围之前转换的副本，则用裸的 `name[extras]`——然后重试锁定。仍能锁定的固定
版本绝不重新解析。任务日志会逐个列出改动的固定版本（`mcp==2.1.1 → mcp==1.30.0`）。修复后的固定版本按各调用方
的约定持久化：package 阶段写入 `agent.spec.requirements`（因此“部署时 spec”快照记录的就是它们）；金丝雀
setup 写入候选版本的 `artifacts.edited_spec`（铸造绝不写 Agent 行，晋升时会复制该 spec）；金丝雀回滚把它们
与恢复后的版本一起写入 Agent 行，并记录一条 `canary rolled back` 快照。非转换副本的 spec 绝不重新解析。若锁定
仍然失败，错误会指出 Agent 自身冲突的固定版本以及 uv 指出的与之冲突的平台依赖（非转换副本还会附上“更新或
移除”的修复建议）；对于源范围已不再适配的转换副本，错误会直接说明这一点。没有涉及 Agent 自身固定版本的失败
（没有可用的 wheel、包不存在）与之前的报错完全一致。

**容器镜像会被扫描,并按 digest 部署。** ECR 在推送时扫描。构建完成后
`_stage_package` 把推送出的标签解析为不可变 digest、记录到 `Deployment` 行上,并在镜像
能够支撑 runtime 之前运行闸门;`_stage_deploy` 以 `repo@sha256:…` 作为 `containerUri`
下发。若按 `{agent}-v{version}` 标签部署,runtime 执行的内容就可能在无任何记录的情况下
发生变化。

闸门的阈值和开关都可配置,因为一个无法绕过的闸门会在基础镜像第一次出现 CVE 时把所有
agent 全部卡死。而读不到的扫描——未启用扫描、API 报错、超时——会被如实记录并让部署以
"未扫描"状态继续;它绝不会被并入"干净",因为缺失的闸门不能被读成通过的闸门。

镜像标签保持**可变**:打包发生在 `_stage_deploy` 递增版本号之前,因此重新发布会把同一
标签推送两次,不可变标签策略会让第二次推送失败。digest 固定才是真正的控制点,并且有一
条 infra 测试断言该标签策略,以防它悄悄漂移成一个坏掉的重新发布。

未覆盖:SBOM 生成、provenance/attestation、签名、受信镜像源强制,以及 skill **内容**
审查。不可变不等于可信。

### Agent 管理路由

自 2026-09-18 起该模块以列表为首页(`/create` 与 `/create?view=discover` 重定向;
查询串保留,注册表的 `?gateway=` / `?skill=` 预填仍落到向导):

| 路由 | 视图 |
|---|---|
| `/agents` | 首页:「新建 Agent」/「导入现有 Runtime」按钮、统计条(总数 / 运行中 / 部署中 / 失败,由已加载列表推导)与 Agent 表格(名称链接到详情,CHAT + DETAILS 可见,编辑 / 转换 / 删除收进每行的「···」菜单,失败行以悬浮显示错误并提供「查看原因」) |
| `/agents/new` | 三步向导;第一步是下文四张方法卡、一个通往导入页的按钮,以及系统预设卡片(安装 / 配置方式不变,位于方法卡下方) |
| `/agents/import` | 发现现有 Runtime / Harness 资源 |
| `/agents/:id` | Agent 详情(向导第三步视图:启动序列、版本、BYOC 来源、转换说明;部署中实时轮询;打开对话 / 可观测性 / 编辑链接)。在 `/agents/new` 发起的部署转为 active 后自动跳到这里 |
| `/agents/:id/edit` | 预载该 Agent 的向导用于重新发布(系统预设打开共享编辑器,Studio Agent 打开设置页,见[下文](#strands-studio-agent画布已下线)) |

### 创建入口

`/agents/new` 的入口卡片共四张,顺序如下:

| # | 卡片 | `AgentSpec.method` | 说明 |
|---|---|---|---|
| 1 | **托管 Harness** | `harness` | 方式B —— 声明式,无构建产物 |
| 2 | **Strands** | `zip_runtime` | 方式C —— Strands 模板走 zip 快速通道 |
| 3 | **其他 Agent SDK** | `container` | 方式A —— 自带 Agent SDK,经 CodeBuild 打包为 ARM64 容器 |
| 4 | **自带代码** | `byoc` | 开发者自己编写的 Agent 代码——上传 zip(直连代码运行时或 Dockerfile → CodeBuild),或引用本账户私有 ECR 中的现有镜像——见下文 BYOC 小节 |

发现现有 Runtime 与 Harness 不是部署方式:它有独立页面 `/agents/import`(见下文),
可从列表页头部和第一步 NEXT 旁的按钮进入。

第三张卡片是一个**类别**,而不是某一个 SDK。`AgentSpec.agent_sdk` 记录容器
Agent 打包的是哪个 SDK,向导把它作为配置步骤上的二级选项。它是只有一个成员的
`Literal`(`claude_agent_sdk`)且默认取该成员,因此在该字段出现之前写入的容器
spec 也能被无歧义地读回,将来新增第二个 SDK 无需迁移已存 spec。目前**故意不对
该字段做分派**:在类别出现第二个成员之前,`app/deployer/container.py` 与
`app/templates/claude_sdk_agent/` 保持无条件实现。

### Strands Studio Agent（画布已下线）

Strands Studio 画布（`studio` 方式）已下线：`POST /api/agents` 会以 422 `agent.studio_retired`
拒绝这个方式，画布页面、本地执行、本地对话与 AI 修复都已移除。用它创建的 Agent 仍是普通的 Runtime
Agent：生成的代码（`spec.code`）与 Flow（`spec.studio_flow`）保留在台账中，列表、详情、对话、`/v1`、
评估、金丝雀、门控发布、晋级、版本、可观测、回滚与删除都和以前一样。

「编辑」打开 `?view=edit`（`v2/pages/agents/StudioAgentSettings.tsx`）：下线说明、已保存的代码（可复制、
下载），以及不改代码的重新部署。`POST /api/agents/{id}/studio-redeploy` 只接收要更改的内容（网络、模型服务
密钥、需要补充说明的模型），由后端应用到已保存的 spec 上，页面不会回传代码或 Flow。旧网址 `/create/studio`
打开创建页并显示说明，`/create/studio?agent=<id>` 打开该 Agent 的设置页。

每一种重新发布（这个接口、`redeploy`、入站认证、回滚、晋级）在保存任何内容之前都要通过
`services/studio_agents.require_publishable`：没有代码的 Agent 会被拒绝（`agent.studio_no_code`，否则 zip
流水线会改用自己的模板），无法读出所用模型的也会被拒绝（见下文）。已保存的代码如何打包、如何改用代码方式
继续开发，见 [studio-integration.md](studio-integration.md)。

### 文件系统（`AgentSpec.filesystem`）

`AgentSpec.filesystem` 通过同一个 helper（`app/deployer/filesystem.py`）映射为 AgentCore
`filesystemConfigurations`。默认值是**托管会话存储（Preview），挂载在 `/mnt/workspace`**。
它按会话隔离，使用同一 `runtimeSessionId` 停止并恢复后数据仍在，每个会话最多 1 GB，
闲置 14 天过期，每发布一个新版本都会重置。显式传 `session_storage: null` 即关闭。

**会话文件存储：托管和 / 或 S3 bucket。** Agent 可以在两处相互独立的位置保存会话文件，V2 向导的文件系统卡片为每一处提供一个开关：
**托管会话存储**（`filesystem.session_storage`，默认开启）和 **S3 bucket** 会话输出文件夹（`filesystem.outputs`，默认关闭，见下文「会话输出文件」）。
两者可以只开一个、都开或都不开——AgentCore 允许组合使用这些挂载类型
（[Combine file systems](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-filesystem-configurations.html)）。
托管 Harness 没有 S3 bucket 这一项（只有托管或都不用）。

| | 托管会话存储（默认） | S3 bucket（会话输出文件夹） |
|---|---|---|
| Spec | `session_storage: {mount_path}`（默认 `/mnt/workspace`）；`null` 即关闭 | `outputs: {mount_path}`（默认 `/mnt/outputs`）；缺省或 `null` 即关闭 |
| AWS 条目 | `sessionStorage` | 工作区 Agent 文件存储桶上的 `s3BucketMount` |
| 文件语义 | POSIX 文件系统 | **不是 POSIX**：只能整文件写入——追加 `EPERM`、原地修改 `EBADF`、重命名 `ENOSYS`；整文件覆盖可以 |
| 生命周期 | 按会话；停止 / 恢复后仍在，≤ 1 GB，闲置 14 天过期，每个新版本重置 | 按会话；每个对象写入 30 天后过期 |
| 用户能否下载 | 否 | 能，在对话的**文件**标签页下载，保留 30 天 |
| 支持的方式 | 全部，含 Harness | 平台版本 V2 的 Runtime 方式（不含 Harness） |
| 占用的 `filesystemConfigurations` 条目 | 5 个中占 1 个 | 5 个中占 1 个 |

两者相互独立（`schemas/agent.FilesystemConfig`）：设置 `outputs` 不会改动 `session_storage`，所以只加了 `outputs` 的请求仍保留默认的托管会话存储，
最终两者都开；要只用 S3 bucket，请同时发送 `session_storage: null`。两者各占 `filesystemConfigurations` 五个条目中的一个，因此两者都开时最多还能再挂三个其他挂载。
Strands Agent 的日志根目录（`templates/strands_agent/builder.py` 的 `journal_root`）在托管会话存储开启时是会话挂载，关闭时是 `/tmp`（`/tmp` 能否跨越停止 / 恢复没有保证）。
S3 bucket 的取舍就是上表的语义，并不是放弃托管会话存储的理由：需要 POSIX 临时空间就保持开启，把要交给用户下载的文件放进输出文件夹。
两个字段名及其默认值都已冻结——已存储的 spec、快照和 Strands 黄金夹具都按这个拼写，重命名 `session_storage` 会把每条已存储的
`session_storage: null`（关闭）读成默认的开启。

关闭其中一个就是一次普通的重新发布。关闭托管会话存储：spec 里没有会话存储，线上的 `sessionStorage` 条目被去掉。关闭输出文件夹：`/mnt/outputs`
是该 Agent 之前某次发布设置过的路径（`deployer/mounts.published_mount_paths`），因此算作平台的条目而被卸载，不会当作外部挂载保留；
canary 候选版本使用同样的已发布路径（`optimization/canary_infra._candidate_mounts`）。关闭一个不会影响另一个的条目。

| 方式 | 托管会话存储 | S3 bucket 会话输出文件夹 | 自带 S3 Files / EFS（VPC 挂载或端点挂载） | 发送位置 |
|---|---|---|---|---|
| `harness` | 支持 | 不支持（`BUCKET_MOUNT_UNSUPPORTED`） | 支持（端点挂载 2026-12-01 实测；VPC 的 P3 / P4 探测待做） | `environment.agentCoreRuntimeEnvironment.filesystemConfigurations` |
| `zip_runtime` / `studio` | 支持 | 支持，平台版本 V2 | 支持（P1 / P2 探测待做） | `CreateAgentRuntime` / `UpdateAgentRuntime` |
| `container` | 支持 | 支持，平台版本 V2 | 支持（2026-07-13 实测） | `CreateAgentRuntime` / `UpdateAgentRuntime` |
| `byoc`（代码 zip、镜像；Agent 与 MCP 服务器） | 支持 | 支持，平台版本 V2 | 支持（P5 探测待做） | `CreateAgentRuntime` / `UpdateAgentRuntime` |

`schemas/agent.BYO_MOUNT_METHODS` 列出接受自带挂载的方式（设计 storage-mounts §3）。
所有方式的请求形状都在 `bedrock-agentcore-control` service model 中；线上行为探测脚本是
`backend/scripts/probe_storage_mounts.py`（P1 zip 创建、P2 zip 换路径、P3 Harness 创建、
P4 Harness 由 PUBLIC 重新发布到 VPC、P5 BYOC 镜像、P8 只读）。探测否定的方式会移出该集合，
并以探测结论拒绝（`BYO_MOUNT_UNSUPPORTED`）。BYOC 过去完全不发 `filesystemConfigurations`；
现在创建与每次更新都发送 spec 的列表（含会话存储），所以现有 BYOC Agent 下次重新发布时会挂上
`/mnt/workspace`。

**VPC 挂载与端点挂载。** S3 Files / EFS 接入点有两种访问方式（见 GLOSSARY.md）：

- **VPC 挂载**：Agent 有网络（`spec.network`，即网络配置档，见下文「Agent 网络」），从运行时的 ENI 经
  TCP 2049 访问文件系统的挂载目标。挂载沿用各方式已有的 `spec_vpc` 网络放置，不再有只属于 container 的 VPC 路径。
- **端点挂载**：Agent 没有网络（PUBLIC）且运行在 Runtime **平台版本 V2** 上。AgentCore 用执行角色经服务的区域端点
  以 TLS 挂载接入点（AgentCore 预览功能，2026-11；devguide runtime-filesystem-configurations 的「PUBLIC mount flow」）。
  不涉及子网、安全组、挂载目标或可用区对齐；接入点必须与 Agent 在同一账号和 Region。`filesystemConfigurations` 条目不变。

`schemas/agent.endpoint_mount_refusal(method, platform)` 是唯一的判定：PUBLIC 且带 S3 Files / EFS 挂载的 spec，
如果 `runtime_config` 是 V1，或根本没有指定平台（旧 spec 沿用 AWS 当初给的平台，因此不做猜测），就会被拒绝
（“…are endpoint mounts, and they need Runtime platform version V2 … — switch the agent to Runtime platform V2, or choose a network profile”：内联挂载返回 422，目录挂载返回 409 `storage.preflight_failed`，都在任何作业开始之前）；Harness 没有平台设置，
可以使用；探测否定的方式会连同原因写入 `ENDPOINT_MOUNT_UNSUPPORTED`。`runtime.py`（`_check_mounts_network`）
除非调用发送 `platformVersion: V2`，否则再拒绝一次 PUBLIC + NFS；PUBLIC 重新发布（以及 canary 候选版本）只有在 spec
使用 V2 时才保留外部添加的 S3 Files / EFS 挂载（`deployer/filesystem.endpoint_capable`）。Agent 的存储卡片说明挂载走哪条路径
（`nfs_route: vpc | endpoint`），V2 向导以及 V2 / V3 的 Agent 详情为每个挂载标注「端点挂载」或「VPC 挂载」。

**IAM 按路径授予。** 两种路径都获得 VPC 挂载的语句。带端点挂载的 Agent（`AgentSpec.endpoint_mounts`）还会在同一条
`launchpad-fs-<agent>` 策略中获得：每个客户端操作在端点自身 IAM 名称下的同名操作（`s3files-endpoint:ClientMount` /
`elasticfilesystem-endpoint:ClientMount`，读写时另加 `…:ClientWrite`，与原操作放在同一语句、同一 `AccessPointArn` 条件下），
以及 `CreateMountSession`（S3 Files 作用于文件系统；EFS 用 `*`，因为 EFS 接入点 ARN 不含文件系统，这个操作只返回连接信息），
另加 EFS 的 `DescribeAccessPoints`。通配符 `s3files:Client*` / `elasticfilesystem:Client*` 既不匹配 `-endpoint` 名称，
也不匹配 `CreateMountSession`，所以隔离项目的权限边界（`project_iam`，`WorkspaceWide`）显式列出它们。VPC Agent 永远不会获得这些操作。
文件系统的**资源策略**必须允许执行角色经端点访问（EFS 的默认策略只允许挂载目标，同账号下由身份策略授予即可）；
平台读不到所有这类策略，所以预检以提示行说明（`storage.endpoint_policy`）。端点挂载失败的表现与 S3 桶挂载相同：`424`，
消息为 “EFS mount failed: …” / “S3 Files mount failed: …”，`services/mount_failure.py` 将其转为 `424 agent.mount_failed`。

线上实测（`backend/scripts/probe_endpoint_mounts.py`，2026-12-01，us-west-2，完整结果见 PR）：

- PUBLIC V2 的 zip 运行时能挂载文件系统**没有任何挂载目标**的 EFS 与 S3 Files 接入点并读写（zip 运行时以 uid 991
  `agentcore-runtime-user` 运行，以接入点的 POSIX 身份为准）。S3 Files 的写入约 90 秒内同步到存储桶。
- **Harness：支持。** 用 PUBLIC 环境加上两个条目调用 CreateHarness 能达到 READY；后台运行时是 V2 / PUBLIC 并带着两个条目，
  Harness 的 shell 能经两个挂载写入。
- **V1 或不指定 `platformVersion`**（AWS 默认是 V1）：CreateAgentRuntime 以 `ValidationException` 拒绝，消息为
  “Filesystem configurations with EFS or S3 Files access points in PUBLIC network mode require platformVersion V2. Use
  platformVersion V2 or VPC network mode.”
- **缺少端点操作**（只有 VPC 挂载的语句）时，运行时能创建并 READY，但第一次调用会卡住约 180 秒，然后返回
  `409 RetryableConflictException`（“Session operation in progress, please retry”）；`InvokeAgentRuntime` 与
  `InvokeAgentRuntimeCommand` 都是如此，而不是文档里的 `424 … mount failed`。因此缺少端点授权看起来像会话卡住。
- **只读**（有端点操作但没有任何 `ClientWrite`）：挂载成功，写入失败，所以 `ro` 目录挂载不需要写权限。

**S3 存储桶挂载（`s3BucketMount`）不是 NFS。** AgentCore Runtime V2 自己挂载 S3 桶前缀（Mountpoint
for S3；botocore ≥ 1.44.6），PUBLIC 和 VPC 网络都可用。所有挂载类型由同一个叶子模块分类
（`app/services/agentcore/filesystem_kinds.py`，由 `deployer/filesystem.py` 再导出）：只有
`s3FilesAccessPoint` / `efsAccessPoint` 需要 VPC。因此创建校验允许 PUBLIC 运行时带 S3 桶挂载；
PUBLIC 重新发布（以及 PUBLIC 的 canary 候选版本）保留在外部添加的 S3 桶挂载，同时仍卸掉外部的
S3 Files / EFS 挂载；Agent 的存储卡片把它显示为 `s3bucket` 类型（桶、前缀、归属账号、Region）。
在 AWS 控制台添加的 S3 桶挂载与其他外部挂载一样，重新发布后保留；控制台自己只通过存储目录（`s3bucket` 类型，见下文）添加。
线上实测（`backend/scripts/probe_s3_bucket_mount.py`，2026-11-23，us-west-2）：

- **只支持 V2**，V1 在创建时即被拒绝（`s3BucketMount can only be used when platformVersion is V2`）。
- **Harness 目前不支持。** CreateHarness 接受该条目，但后台运行时以 `CREATE_FAILED` 结束（“Each
  filesystemConfigurations entry must specify exactly one of …”）：Harness 服务转发列表时丢掉了该成员。
- **每会话前缀**（`sessions/{runtimeSessionId}/`）通过挂载隔离会话，IAM 也能强制隔离：角色策略的资源
  使用 `${aws:AgentCoreRuntimeSourceSid}`（ListBucket 的 `s3:prefix` 为 `sessions/${sid}/*` 与
  `sessions/${sid}`，对象为 `sessions/${sid}/*`）时，会话内直接调用 S3 访问其他会话的前缀会被拒绝。
  以 `Null aws:AgentCoreRuntimeSourceSid = false` 为条件的桶策略 Deny 甚至能限制拥有整桶权限的角色，
  而不带该键的请求（后端）不受影响。
- **会话 id：** 前缀含 `{runtimeSessionId}` 时，AWS 拒绝不符合 `[A-Za-z0-9][A-Za-z0-9_-]{32,255}` 的
  id（`ValidationException`）。当 Agent 的 spec 带有这种挂载时，调用链会先行拒绝这类 id
  （`400 invoke.session_id_incompatible`，`services/invoke_session.py`）；控制台的 id（64 位十六进制）
  总是符合。
- **挂载失败** 时 `InvokeAgentRuntime` 返回 `RuntimeClientError`（HTTP 424），消息以 `S3 mount failed:`
  开头（“access denied”“the S3 bucket was not found”“the mount configuration was rejected”）。
  `services/mount_failure.py` 只把这段文字映射为带 AWS 原因的 `424 agent.mount_failed`：单独的
  HTTP 424 是任何 Agent 容器出错时的通用错误，保持原有处理。
- **权限边界同样生效：** 挂载使用执行角色的会话，边界里没有 S3 操作时挂载失败
  （`S3 mount failed: access denied`）。
- **文件语义：** 整文件写入和覆盖可用；追加（`EPERM`）、原地修改（`EBADF`）和重命名（`ENOSYS`）失败。
- 不带 `filesystemConfigurations` 的 UpdateAgentRuntime 会清空该挂载，与其他类型一致。

**谁可以设置。** 内联挂载（早于下文存储目录的形式）是 Access Point ARN；与内联子网 /
安全组一样，只有管理员可以新增或修改（`services/mount_policy.py`，`storage.inline_not_allowed`，400）。
成员可以在管理员设置的挂载保持不变时重新发布，也可以删除挂载。每种方式的执行角色都会得到
`launchpad-fs-<agent>` 内联策略（总是包含 `ClientWrite`；只读模式随存储目录一起提供）。

**控制台代建 S3 Files 存储**（storage-mounts §7，`services/storage_provision.py`，
`POST /api/storage-mounts/provision`）。管理员填写 id、网络配置档（或下文的 `endpoint_only`），以及访问点的 POSIX 身份和根目录；作业
`storage_provision` 依次新建开启版本控制的存储桶（`launchpad-s3files-<账号>-<哈希>`）、在它上面建 S3 文件系统、
建只放行配置档安全组 TCP 2049 入站流量、没有出站规则的安全组 `launchpad-mt-<id>`（新安全组自带的全部放行出站规则会被删除：
安全组有状态，NFS 响应不需要出站规则）、在配置档子网的每个可用区建一个挂载目标、建访问点，
最后以 `origin: "platform"` 登记并运行检查。S3 Files 扮演每个工作区一个的共用**同步角色**
（`launchpad-s3files-sync[-<区域>]`，由 CDK 栈和工作区引导的 `iam` 阶段创建，`resources.s3files_sync_role_arn`），
它只能访问 `launchpad-s3files-*` 存储桶，所以后端只需要对这一个角色的 `iam:PassRole`，不需要 `iam:CreateRole`；
平台不会关联客户已有的存储桶。配置档自己的安全组不改动：如果它们不允许 2049 出站，检查会拦下并说明原因。
确认新建前，对话框会读取 `POST /api/storage-mounts/provision/plan`（只读，复用预检的 EC2 读取），列出新安全组及其
所在 VPC、入站和出站规则、挂载目标、每个 Agent 安全组需要的出站规则以及是否已经具备（缺少时由管理员在 AWS 控制台添加），
以及配置档的路由表是否关联了 S3 网关终端节点：S3 Files 会经这个终端节点把 1 MiB 及以上的读取直接从存储桶传给 Agent，
不产生费用；没有它时这部分读取改走文件系统，费用更高。管理员勾选确认后才能提交。每个阶段都先查后建，
重启后作业继续执行（`resume_pending_jobs`）。`POST /api/storage-mounts/{id}/teardown`（需再次输入 id）删除访问点、
挂载目标、文件系统和安全组，并归档条目；登记进来的存储和仍有 Agent 挂载的存储会被拒绝；**存储桶和其中的对象保留**。
V3 存储页（`/v3/storage`）提供「新建 S3 Files」对话框，逐阶段显示作业进度，失败的新建可以重试。spoke 角色模板（版本 2）
加入了相应权限：本账号内 S3 Files 的创建和删除、`launchpad-s3files-*` 存储桶（含桶的变更通知）、对同步角色的 PassRole、
`DO-NOT-DELETE-S3-Files*` EventBridge 规则、只能经由 S3 Files 创建和删除网卡（`aws:CalledVia`：S3 Files 以调用方的凭证
创建挂载目标的网卡），以及只对带 `launchpad:managed` 标签的安全组做修改。workshop 栈的实例角色通过单独的
`WorkshopInstanceStoragePolicy` 获得同一组权限。

**仅端点**的新建（`endpoint_only: true`，不带 `network_profile_id`；二者恰好给一个）跳过 security-group 与 mount-targets 阶段，
登记的条目不带网络配置档：它的文件系统只能经端点挂载访问（平台版本 V2 上的 PUBLIC Agent），探测已证实没有挂载目标也能挂载。
在有人添加挂载目标之前，VPC Agent 无法挂载它。检查不再因文件系统没有挂载目标而阻断（`mount_targets` 是提示结果，说明只有端点挂载能访问）；
VPC Agent 的预检仍会因此阻断。删除时也没有网络侧的资源需要删除。
V3 存储详情根据已检查条目的挂载目标推出它支持的挂载方式（没有挂载目标：「仅端点挂载」；有：「VPC 挂载或端点挂载」），条目本身不记录它是怎么创建的。

**存储目录**（storage-mounts §4、SM-2，`services/storage_mounts.py`，[api.zh-CN.md](api.zh-CN.md)
「控制台存储目录 API」）。管理员按工作区把 S3 Files 或 EFS 接入点、或 S3 桶前缀（见下文）登记为目录条目（`storage_mounts`：id、种类、
接入点、`max_mode` `ro` / `rw`、`data_class`、可选的默认网络配置档），并像网络配置档一样按项目放行
（`project_storage_mounts`）；不在项目允许集合中的条目视同不存在。spec 随后按 id 挂载：
`filesystem.mounts[{storage_id, mount_path, mode}]`（默认只读，最高为 `max_mode`），成员在向导中选择存储，
无需填写 ARN；服务端把条目的种类与接入点写入保存的 spec。**检查**通过工作区的只读 describe 调用读取接入点、
文件系统与挂载目标；**预检**（向导调用 `POST /api/storage-mounts/preflight`，部署时再跑一次，
`409 storage.preflight_failed`）把每个挂载与 spec 的网络配置档对照：同一 VPC、每个子网所在可用区都有挂载目标、
Agent 安全组出站与挂载目标安全组入站放行 NFS（TCP 2049）。没有配置档的 spec 改做端点挂载检查：不做上述网络检查，
接入点不在 Agent 的账号或 Region 时阻断（`storage.endpoint_scope`），并给出资源策略提示（`storage.endpoint_policy`）。**IAM 按模式授予**：`storage_iam_statements`
对每个挂载授予 `ClientMount`，只有 `rw` 挂载另加 `ClientWrite`（内联挂载仍为读写）。**晋级**时目录挂载是种类为
`storage` 的资源映射引用：目录 id 即逻辑名，目标工作区的同名条目（或映射行指定的条目）必须在用且允许该项目使用，
否则拒绝发布（`storage.unmapped`），解析后的 spec 以目标的接入点（或桶字段）重新盖章；目标条目与源条目种类不同时同样视为未映射。
内联接入点带有源账户，不能晋级（`storage.inline_not_promotable`）。

**S3 桶条目**（`s3bucket` 类型，AgentCore Runtime V2 的 `s3BucketMount`）。管理员登记一个**已有的**通用型桶前缀
（平台从不创建或修改桶），并选定 `scope`：

- `per_session`（默认）：平台挂载 `<条目前缀><agent_id>/{runtimeSessionId}/`，每个 Agent 的每次会话只看到自己的文件夹
  （私有的工作 / 产出文件）；
- `shared`：原样使用条目前缀，所有会话和 Agent 共用。

条目保存 `bucket`、`prefix`（`""` 或 `x/y/`，不能含通配符或占位符）、`scope`、可选的 `bucket_owner`（其他账户）与
`bucket_region`（桶不在工作区 Region 时必填，否则 AgentCore 拒绝挂载），这些字段与接入点一样不可修改；
`access_point_arn` 列保持 `""`，所有按接入点取值的路径都跳过该类型。服务端把桶字段（以及检查发现的 KMS 密钥）写入保存的
spec 的 `filesystem.mounts[]`；`filesystem_entries(spec, agent_id)` 把它们映射为 `s3BucketMount`——Agent id 是必需输入，
所有部署方式、重新发布合并、canary 候选版本和会话 ID 校验都会传入。

- **门槛。** 挂载它的 spec 必须使用 Runtime 方式且**平台版本为 V2**（`422 storage.requires_v2`；新 Agent 默认 V2，
  已有 Agent 必须明确选择 V2），托管 Harness 会被拒绝（`422 storage.method_unsupported`，数据来自
  `BUCKET_MOUNT_UNSUPPORTED`：探测 P3 显示后台运行时 `CREATE_FAILED`；复测通过后删除该行即可解除）。架构助手只提议
  Harness Agent，因此不会列出这些条目。S3 桶挂载不需要 VPC；S3 Files / EFS 需要 VPC，或 Runtime 平台版本 V2（即上文的端点挂载）。每个 `filesystemConfigurations`
  条目（含会话存储）都计入 AgentCore 的五个上限。
- **IAM**（`storage_iam_statements` → `launchpad-fs-<agent>`，形状来自探测 P4）：对桶授予 `s3:ListBucket`，
  `s3:prefix` ∈ [`<P>*`、去掉末尾斜杠的 `<P>`]，对象操作作用于 `<P>*`（`GetObject`；读写另加 `PutObject`、
  `AbortMultipartUpload`、`DeleteObject`），SSE-KMS 的桶再加该密钥的 `kms:Decrypt`（读写另加 `kms:GenerateDataKey`）。
  按会话挂载的 `P` 在会话 ID 的位置带 `${aws:AgentCoreRuntimeSourceSid}`，因此会话内部直接调用 S3 也只能到达自己的
  文件夹。隔离项目的**权限边界**对允许给该项目的条目授予同样的操作（`storage_mounts.boundary_statements`，登记在
  `project_iam.EXTRA_BOUNDARY_STATEMENT_BUILDERS`；按整个前缀授予，由角色策略再收窄），因为挂载是在边界之下进行的（探测 P9）。
- **检查与预检。** 检查用工作区凭证读取桶（带 `ExpectedBucketOwner` 的 `HeadBucket`、Region、默认加密、Block Public
  Access、版本控制；只读）：桶不存在 / 不可达 / Region 不符会阻断，Block Public Access 未开启给出警告，KMS 桶给出提示。
  预检不做 NFS 检查；在 VPC 网络中，若既没有 S3 网关端点也没有 NAT 网关覆盖这些子网，或桶在其他 Region，会给出警告。
  条目详情页以可复制的 JSON 展示 Agent 获得的角色语句，以及推荐的**桶策略**（跨账户桶所需的内容，外加探测 P4b 验证过的
  按会话限制）；是否应用由管理员决定。多账户工作区需要 spoke 角色模板 **v3**（`S3CatalogRead`）。
- **Agent 如何得知。** 清单条目带有 `scope`；提示词说明“只能整文件写入——不能追加、重命名或原地修改”（Mountpoint for S3：
  追加 `EPERM`、原地修改 `EBADF`、重命名 `ENOSYS`），按会话挂载的还会标注“仅限本次会话”。

**会话输出文件**（`filesystem.outputs`，`services/agent_files.py`）。成员可以为每个 Agent 开启一个按会话隔离的可读写
输出文件夹，可以单独使用，也可以与托管会话存储并用（默认关闭；即 V2 向导文件系统卡片里的 S3 bucket 开关，见上文「会话文件存储」）。它是挂在工作区自己的 **Agent 文件存储桶**
（`launchpad-agent-files-<account>-<region>`，`resources.agent_files_bucket`）上的 `s3BucketMount`，前缀为
`projects/<project|shared>/agents/<agent id>/sessions/{runtimeSessionId}/`，挂载到 `/mnt/outputs`。它不是目录条目，
因此不需要允许名单：spec 里是 `outputs: {mount_path, bucket, project_key}`，其中 `bucket` 和 `project_key` 由服务端写入
（`storage_mounts.normalize_outputs`，由创建和重新发布路由调用；晋级时按目标工作区重新写入，目标工作区没有该桶则报
`storage.agent_files_unavailable` 未映射）。同一个公式（`filesystem_kinds.outputs_prefix`）同时服务于挂载、角色策略
（与目录桶共用同一个构建器，对 Agent 自己的前缀读写）、文件 API 和删除钩子。

- **门槛。** 仅限平台版本 V2 的 Runtime 方式（`422 storage.requires_v2`；Harness 与目录桶一样由 `BUCKET_MOUNT_UNSUPPORTED`
  拒绝——`AgentSpec` 校验器直接拒绝）；工作区没有该桶时返回 `422 storage.agent_files_unavailable`，直到桶存在：hub——栈缺少 `AgentFilesBucketName`
  输出时 `make bootstrap` 会执行 `cdk deploy`（`REQUIRED_OUTPUTS`）；新的 spoke——其引导的 `storage` 阶段（spoke 模板 v3 提供
  `s3:PutLifecycleConfiguration`）；已经 `ready` 的 spoke（不允许重新引导）——`POST /api/workspaces/{id}/agent-files/repair`，只重跑这一步。
  该文件夹占 AgentCore 五个 `filesystemConfigurations` 中的一个，与开启时的托管会话存储各占一个。
- **存储桶。** 不开版本控制（过期必须真正删除）、SSE-S3、Block Public Access，对象创建 30 天后过期，未完成的分片上传一天后清理，
  CDK 中为 `RETAIN`（客户文件在栈拆除后仍保留；`teardown.py` 不会删它）。桶策略（`agent_files.bucket_policy`，由 spoke
  引导流程应用；CDK 栈带有相同的语句，两者均有测试固定）为仅限 TLS，加上经探测（P4b）验证的会话限制：带
  `aws:AgentCoreRuntimeSourceSid` 的请求在 `.../sessions/${sid}/*` 之外的对象操作和该前缀之外的 `ListBucket` 都会被拒绝；
  后端请求不带该键，不受影响。隔离项目的权限边界在其某个 Agent 开启文件夹时，获得该桶中本项目自己的 `projects/<pid>/*`。
- **文件 API。** `GET /api/chat/{agent_id}/sessions/{session_id}/files` 列出文件，`…/files/download?path=` 签发预签名
  URL（五分钟，附件）。前缀由 Agent 记录和会话台账计算；`path` 必须留在其中。只有该会话自己的用户（`ChatSession.actor_id`）
  或管理员可读，其他人得到“会话不存在”的 404——比对话记录列表更严格。V3 对话检查器的**文件**标签页（`?inspect=files`）
  列出文件，每轮结束后重新加载，并通过预签名 URL 下载。V2 对话右侧的检查器有同样的标签页（`?tab=files`，
  `v2/pages/chat/FilesPanel.tsx`，用 V2 组件重写）；在那里 404 `chat.session_not_found` 显示为“只有会话主人或管理员可以查看其文件”，而不是错误。
- **保留与删除。** 对象 30 天后过期。删除 Agent（删除路由、项目清除、会话清空、延迟拆除巡检）会尽力删除
  `projects/<project|shared>/agents/<agent id>/`（`agent_files.delete_agent_files`：分页列出并批量删除，绝不抛出；
  生命周期规则作为兜底）。工作区清除只删除台账行、不触碰 AWS，因此这里没有需要删除的内容。
- **Agent 如何得知。** 清单条目带 `purpose: "outputs"`；提示词说明把要交给用户的文件（只能整文件写入）保存到那里，
  用户可在对话中下载 30 天。

**会写入生产存储的运行**（storage-mounts §8.2）。在 `gated` 工作区中，若 Agent 以读写方式挂载了 `shared_state` 存储，
评估回放或金丝雀都会写入该存储，后端因此返回 `409 storage.write_confirm_required` 并附上这些挂载。控制台无法事先判断，
所以运行页与金丝雀页照常发送请求，收到该回复后询问一次，再带 `confirm_storage: true` 重发（`lib/storage-confirm.ts`）；
放行门展示挂载差异，其评估按钮需要同样的确认，签字通过读写变更时需要 `storage_ack`。

**Agent 如何得知挂载**（`app/deployer/mounts.py`）。代码运行时（zip、studio、container、BYOC）的环境变量
里有 `LAUNCHPAD_MOUNTS`（JSON：`[{name, path, kind, mode}]`）；Strands HTTP 模板、Claude SDK 容器模板与
Harness 还会在系统提示词末尾附一段「Shared directories」说明（模板渲染进代码；Harness 拼进 `systemPrompt`，
从线上 Harness 读回提示词时再去掉）。Studio 与转换后的代码、A2A Agent（其卡片描述截自提示词开头）只读取
环境变量。托管会话存储不在列表中。

两个更新 API 在重新发布时的语义不同（2026-10-04 实测）：

- **UpdateAgentRuntime 省略 `filesystemConfigurations` 会清空挂载**，和它重置
  `protocolConfiguration` 的方式一样。因此 zip、container、BYOC 和金丝雀候选版本每次更新都发送该列表；
  “关闭会话存储”正是靠省略它来卸载。更新前会先读 `GetAgentRuntime`，按和下面 Harness 相同的归属规则
  以 `mountPath` 合并（`filesystem.runtime_update_mounts` / `merge_live`），所以在 AWS 控制台添加的
  S3 Files 或 EFS 挂载在重新发布后仍然保留（部署日志记 “kept on this update”）。Runtime 改到 PUBLIC
  网络时无法保留这类挂载（AWS 不接受 VPC 之外的自带挂载），会被卸载并记入日志。金丝雀候选版本只把当前
  spec 的路径算作平台的。
- **UpdateHarness 省略 `environment` 则保留原配置**，发送时整体替换列表（`[]` 卸载全部）。
  Harness 重新发布前先读 `GetHarness`（`harness.environment_for_update`），按 `mountPath` 合并：
  spec 的条目（会话存储与自带挂载）归平台，原样发送；线上条目所在路径若曾由该 Agent 的某次发布设置
  （其 spec 快照），也归平台，因此从 spec 删除的挂载会被卸载；其余线上条目（平台之外配置的 EFS /
  S3 Files 挂载）与网络/生命周期设置一起保留。spec 现在使用的路径上若有平台从未设置的线上条目，
  以 spec 为准替换，并在部署日志记一行。金丝雀回滚不带 `environment`，因此保留当前挂载。

所有已存储的 spec 都是 `model_dump()` 写入的，本身就带着默认值。所以现有的 Harness 或 Strands
Agent 下次重新发布时会挂上 `/mnt/workspace`，除非用户将其关闭。会话存储不需要 IAM 授权。
在 VPC 网络配置档中（见下文「Agent 网络」），运行时经配置档的 S3 网关端点访问
`acr-storage-*` S3 桶，配置档预检对每个 Agent 都要求该端点。Harness 通过原生 `shell` /
`file_operations` 工具访问挂载。V2 向导（`FilesystemCard`）提供两个相互独立的开关（托管会话存储；S3 bucket 输出文件夹，Harness 没有），
其中自带挂载行只有管理员可以编辑。经典控制台只提供托管会话存储的开 / 关，其余已存储的值（包括 `outputs`）原样回传。

### Agent 网络（`AgentSpec.network`）

每种部署方式都部署到 `spec.network` 所引用的网络配置档中：Harness、`zip_runtime` / `studio`
（HTTP 与 A2A）、`container` 以及 BYOC（代码 zip 与镜像，Agent 与托管 MCP 服务器都一样）。
`deployer/network.spec_vpc` 是唯一的解析器：`{profile_id}`（或配置档出现之前的内联
`{subnets, security_groups}`，匹配到对应的 `legacy-<hash8>` 配置）被解析为各部署器以 VPC 模式交给
`networkConfiguration` 的 `{subnets, security_groups}`；省略网络即为 `PUBLIC`。Runtime 路径在创建与每次
更新时都发送它。`UpdateHarness` 在 spec 未引用配置档时保留实时网络；把 Harness 移出配置档的重新发布
会在任务载荷中带上旧网络（`network_from`），于是部署设为 `PUBLIC` 而不是保留原值。修改网络就是一次
普通的重新发布：同一资源上的新版本。

**部署时的网络闸门。** `pipeline.network_gate` 在 `POST /api/agents`、
`POST /api/agents/{id}/redeploy` 与 `POST /api/agents/{id}/convert` 中、任何任务创建之前运行：

- Workspace 禁止 PUBLIC（`network_public_allowed: false`）而没有网络 → `400 network.public_not_allowed`；
- 引用了配置档时，按**此** Agent 用到的功能（`network_preflight.features_of_spec`：容器镜像拉取、
  Bedrock 模型、记忆、网关工具、Identity、A2A、知识库）重新预检，因此检查的是这个 Agent 需要的端点，
  而不只是每个 Agent 都需要的端点。有任何阻断项 → `409 network.preflight_failed`，阻断项在
  `detail.results` 中。`legacy-<hash8>` 配置不做预检：其部署行为与配置档出现之前相同。

**Agent 运行在哪里。** `GET /api/agents/{agent_id}/network`（`services/agent_network.py`）返回
`mode`（`PUBLIC` / `VPC`）、解析后的配置档及其上次预检（状态、`checked_at`、阻断 / 警告数；Workspace
已没有该配置时为 `missing`）、放置位置（`vpc`），以及 AgentCore 在其中持有的 ENI（按配置档的子网与安全组
过滤 `ec2:DescribeNetworkInterfaces`）。ENI 按配置档列出，因为同一组子网与安全组中的所有 Agent 共享它们；
没有该读取权限的旧版 spoke 角色返回 `status: unavailable`，路由本身不失败。

**控制台。** V2 向导的网络步骤（`NetworkSection`）覆盖每种方式，包括 Harness 快速创建的高级选项。
`GET /api/network-profiles` 标记了可选的 `is_default` 配置时，新 Agent 默认使用项目的默认配置档；审阅步骤
对每种方式都显示网络（「公网」或配置档）。Studio Agent 的设置页在重新部署时提供同样的选择。

### BYOC —— 自带代码

第四张卡片部署成员开发者自己编写的代码——已用 AgentCore SDK
(`BedrockAgentCoreApp` + `@app.entrypoint`)包装,或任何满足运行时契约的 HTTP
服务(ARM64、8080 端口、`POST /invocations` + `GET /ping`、负载
`{"prompt", "actor_id"}`)。**响应**由代码自行决定——Runtime HTTP 契约只要求
JSON 或 SSE,并不规定键名。对话、公开 `/v1` API 与评估回放共用同一个解析器
(`services/agentcore/runtime.py::_runtime_payload_events`):`{"result": …}`
(BedrockAgentCoreApp 的约定,推荐)或 delta/tool/complete SSE 信封按真流式处理;
其他 JSON 体取第一个常见文本键(`response`、`answer`、`output`、`text`、
`message`、`content`、`completion`、`reply`,其下嵌套的 `{"text"}` 块同样算)
显示;一个都没有的则原样渲染为紧凑 JSON,而不是空白一轮(2026-09-18 实测:
CrewAI agent 返回 `{"answer", "session_id", "turns"}` 曾显示为空回复且无报错)。
`{"error": …}` 作为失败轮次呈现。

**CPU 架构**(`runtime_config.cpu_architecture`):BYOC agent 可以选 X86_64 代替默认的
ARM64,仅限平台版本 V2、仅限 AWS 列出的 14 个区域(`agentcore/runtime.X86_REGIONS`)。
CPU 架构在创建 runtime 时确定,之后不可更改:重新部署、回滚、canary 如果换了架构会被拒绝
(`409 agent.cpu_architecture_immutable`),平台不会删掉重建。V2 与 V3 的 Agent 详情都为
Runtime agent 显示 CPU 架构(V3 新建和编辑 BYOC agent 时进入 V2 向导)。实测(2026-12-01):
UpdateAgentRuntime 不传 `cpuConfigurations` 等于请求 ARM64,x86 runtime 会拒绝,
所以每次更新都要带上 X86_64;镜像架构不匹配时 AWS 在创建阶段直接拒绝。`code_zip` 按
`x86_64-manylinux_2_28` 解析依赖;`container_source` 复用同一个 CodeBuild 项目,
按次覆盖为 x86 构建环境;`container_image` 在 generate 阶段读镜像 manifest,
不匹配就拒绝(`409 byoc.image_architecture_mismatch`),读不到只记警告。详见英文版
"CPU architecture" 一节。

**平台 V1 正在下线**：新 Agent 不能再选 V1。创建时 spec 写了 V1，
`deployer/runtime_config.platform_version_gate` 返回 `422 runtime_config.v1_retired`；
V2 Agent 或没有设置平台的旧 Agent，重新发布时也不能改到 V1。只有存储的 spec 本来就是
V1 的 Agent 才能保留 V1，重新发布时不传平台也照样保留。平台不做原地迁移。V1 的发布包
可以更新目标工作区里已经在 V1 上的 Agent，但不能在那里新建 V1 Agent
（`422 promotion.v1_retired`）。向导里 V1 选项标注"即将下线"，只对已在 V1 上的 Agent 开放。
V2 和 V3 的 Agent 详情都会显示存储的平台版本，V1 会标注"即将下线"。

三种构件类型,同一个 `spec.byoc` 配置块
(`backend/app/schemas/agent.py::ByocConfig`):

| `artifact_kind` | 输入 | 到 Runtime 的路径 |
|---|---|---|
| `code_zip` | Python 源码 zip(经 `POST /api/agents/uploads` 暂存) | S3 → `CreateAgentRuntime(codeConfiguration)`,使用成员选择的 Python 版本与入口文件;平台把 zip 内的 `requirements.txt` 按 linux/aarch64 解析进包内(带 hash 锁定,只装 wheel——不执行任何用户代码) |
| `container_source` | 含 Dockerfile 的 zip | 共享的 `launchpad-agent-builder` CodeBuild 项目(ARM64)→ ECR `launchpad-agents:{name}-v{version}` → `containerConfiguration`,含与容器方式相同的 digest 固定与镜像扫描闸门。基础镜像必须是公共镜像(见下文) |
| `container_image` | 现有镜像 URI | 用 `ecr.describe_images` 解析为 digest 并检查(见下文)——必须位于本工作区的账户+区域;公共镜像仓库与其他账户会被拒绝——然后按该 digest 原样部署 |

**spec 里的镜像地址只是一个待查的名字。** 平台镜像库（`launchpad-agents` 及其下的所有镜像库）存放着所有项目以及平台自有 Runtime 的镜像，标签跟着 Agent 名走。项目能部署哪些镜像，由 `services/agent_images.py` 决定：

- *它是不是本工作区的一个镜像？* `core/ecr_images.parse` 只接受 ECR 自己给出的写法：本工作区的账号和区域、一个镜像库，以及标签**或** `sha256:` 摘要。没有标签、两者都有、带端口、大写、前后有空格或换行，都会被拒绝（`422 byoc.image_invalid`）。
- *在平台镜像库里，它是不是本项目的？* 先查出摘要和它的所有标签。本项目的 Agent 构建过它（`Deployment.image_digest`，只有构建会写入），就是本项目的；对于还没有记录摘要时的旧镜像，则要求它的标签全部以本项目 Agent 的名字命名。隔离项目的镜像库（`launchpad-agents/<project>`）属于该项目。`project_images` 表补充记录两类镜像：发布时复制到本工作区的，以及管理员移动 Agent 时随之带过来的。其余一律拒绝，查不到任何信息的也拒绝。以上证明的是**内容**属于谁。角色只能得到整个镜像库的权限，所以部署时只从共享镜像库或本项目自己的镜像库拉取（`pulled_from`）。属于本项目、但放在别处的镜像（例如 Agent 从某个隔离项目移出来，镜像还在那个项目的镜像库里），会先按摘要复制过来（`adopt`）。之后即使原来的镜像库不再有它，也能找到这份副本。
- *在其他镜像库里呢？* 那是账号所有者自己的，对所有项目开放；只有当镜像库的资源标签 `launchpad:project` 写明属于其他项目时才拒绝。想让某个镜像库只给一个项目用，就给它打上这个标签。只有在包含多个项目的工作区才会读取该标签；如果工作区角色没有读取权限（`ecr:ListTagsForResource`），部署日志会说明，镜像照常接受。

发布时，如果 BYOC Agent 的镜像是由上传包构建的（Dockerfile，或基于 Node 的 stdio MCP 服务器），目标工作区会以“现有镜像”方式（`artifact_kind: container_image`）运行它：部署的就是测试过的那个镜像，不会重新构建，上传包也不会复制过去。

拒绝时返回 `404 byoc.image_not_available`，无论镜像属于其他项目、查不到还是不存在，措辞都相同；读取失败返回 `502 byoc.image_unreadable`，不会当作通过。

每个部署作业只解析一次地址。归属检查、CPU 架构检查、角色和 AgentCore 拿到的是同一组“镜像库 + 摘要”，都不会再去读原来的地址，所以标签中途移动没有影响；中断后继续的作业沿用 generate 阶段写入的摘要。spec 里保留的仍是原来的标签，下一次部署会跟随它。`check_spec` 在创建、重新发布、回滚、切换入站认证、采纳推荐、隔离迁移以及发布复制镜像之前运行；部署作业会再查一次，与由谁启动无关。

升级时会填充一次该表，登记那些手工推送到平台镜像库、并且已有 Agent 在用的镜像。如果有证据表明镜像由其他项目构建，这种登记不起作用，所以升级前用过别人的镜像并不会让它变成自己的。`scripts/check_agent_images.py` 会列出需要查看的 Agent。

**用户自己写的 Dockerfile 先构建，后登录 ECR**（`deployer/byoc_buildspec.yml`）。Dockerfile 里提到的每个镜像（`FROM`、`COPY --from`、`RUN --mount=from=`、`# syntax=`）都由 Docker 用客户端当前的登录去拉取，而构建角色能读所有项目的镜像。因此使用私有基础镜像时，构建会以 `byoc.private_base_image` 结束。`RUN` 步骤拿不到构建角色的凭证：只有 buildspec 主动传入 `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI` 时，[CodeBuild](https://docs.aws.amazon.com/codebuild/latest/userguide/troubleshooting.html#troubleshooting-versions) 才会把凭证交给 Docker 构建；`RUN --network=host` 需要单独的[授权](https://docs.docker.com/reference/dockerfile/#run---network)，这里没有给。推送的标签由平台决定，各次构建之间不共享缓存。平台自己的 Dockerfile 沿用原来的构建配方。

**每个项目一个镜像库。** 以上管的是能部署什么。运行中的 Agent 能读到什么，取决于它的角色：AgentCore 用 Agent 自己的执行角色拉镜像，而 ECR 只能按镜像库授权，不能按标签。只要各项目共用 `launchpad-agents`，能拉其中一个镜像的角色就能拉全部。`services/image_repositories.py` 可以把一个工作区分步切换过去，由运维人员执行（`backend/scripts/scope_agent_images.py`；见 [upgrade.zh-CN.md](upgrade.zh-CN.md) 的“每个项目一个镜像库”和 [ADR-0007](adr/0007-one-image-repository-per-project.md)）：

- 资源表里写入 `image_repositories: per_project`。之后构建、发布和自带镜像都进入 `launchpad-agents/<project>`，该镜像库在项目第一次构建时创建。仍在共享镜像库里的自带镜像会按摘要复制一份，并从副本部署，所以填写这样的地址不会让角色得到共享镜像库。
- 角色得到的是正在部署的版本所用的镜像库，以及正在服务的版本和下一次回滚会回到的版本所用的镜像库（`agent_iam._with_image_repositories`）。因此共享镜像库迟早会自动去掉；一旦没有这样的版本，也可以用 `--narrow` 立即去掉。隔离项目的权限边界会在项目内没有 Agent 需要它之后跟着收窄。
- Skill Lab worker 和编码 Runtime 也在运行别人的代码，它们的角色同样能拉镜像。它们会移到 `launchpad-agents/platform/…`（`--platform`），角色里只改镜像库这一项。

**安全模型。** 开发者无需任何 IAM:他们把 zip 交给持有 `perm:agents.deploy`
控制台权限的人(上传接口使用同一权限)。每个 Agent 拥有独立的最小权限执行角色
(`services/agent_iam.py`);BYOC 容器类型额外获得按镜像仓库收敛的
`ecr:BatchGetImage`/`GetDownloadUrlForLayer`(所部署镜像的仓库、各端点正在服务的版本所用的仓库,以及下一次回滚会回到的版本所用的仓库;回滚包括发布闸门和 MCP 服务器的工具审核,见 `agent_images.rollback_versions`)。AgentCore 每次启动一个版本都会拉取镜像,所以只有当这些版本都不在某个仓库里时,才会去掉它;如果读不到这些版本,部署会停下,角色保持原样。回滚到更早的版本时,会先把该版本的仓库加回角色。其他项目的仓库从不加入。管理员移动 Agent 之后,正在服务的版本所用的镜像可能还在原项目的仓库里:该版本保留它发布时的角色,之后的版本使用另一个角色 `launchpad-agent-<name>-<id8>-2`(`agents.execution_roles`、`agent_iam.role_name_of`)。这样旧版本能继续启动,新代码也读不到原项目的镜像。两个角色都随 Agent 一起删除。角色的 `bedrock:InvokeModel`
语句精确覆盖 `spec.byoc.allowed_models`(1–20 个 ID;缺省 ⇒ `[spec.model_id]`)
——即每个条目的基础模型 + 推理配置文件 ARN 的并集,去重,绝不使用通配符。第
`[0]` 个条目是主模型(= `spec.model_id`);部署器把它以环境变量 `MODEL_ID`、完整
列表以 `ALLOWED_MODEL_IDS`(逗号分隔)注入运行时,让代码知道自己可以调用什么——
`spec.env` 中的用户值优先。重新发布会重写角色策略,编辑后的列表随部署生效。上传对象按工作区隔离,存放在制品桶的
`byoc/{workspace_id}/{upload_id}/` 前缀下;服务端把溯源信息(sha256、大小、文件名、
上传者、时间)写入 spec,控制台在 Agent 详情页展示。

**校验什么/不校验什么。** 上传闸门强制归档安全(zip-slip、绝对路径、符号链接、
zip ≤250 MiB/解压后 ≤750 MiB/条目 ≤2 万——即 AgentCore 直连代码上限),并*报告*
检测结果(候选入口、requirements.txt、Dockerfile、AgentCore SDK 标记)。当 zip 带有
`requirements.txt` 时,上传还会按所选 Python 版本(`?python_version=`)对部署目标做一次
干跑解析,并报告 `detected.requirements: {status: ok|failed|skipped, package_count,
error}`——向导因此能在部署前就标出无法解析的文件。`skipped`(解析超时、`uv` 不可用)
不代表任何结论;部署仍会执行权威解析。

**requirements.txt 规则(`code_zip`)。** 文件按 pip requirements 文件格式解析——
反斜杠续行、行内注释、空行与环境标记都被支持。`--hash=` 选项会被丢弃:平台针对自己的
部署目标重新锁定并生成新的 hash(产物内的 `requirements.lock`)。只列出来自软件包索引
的直接依赖;固定版本可选(可复现性由 hash 锁提供)。以下内容会被明确报错拒绝,因为
requirements 文件不能扩大"仅平台索引"这一供应链边界:`-r`/`-c` 引用、`-e`/可编辑安装、
本地路径、直接 URL 与 VCS 引用、`--index-url`/`--extra-index-url`/`--find-links`,以及
超过 500 条的清单。当某个依赖没有兼容的 aarch64 wheel 时,错误会点名该包并给出出路:
换一个发布了对应 wheel 的版本、改走 Dockerfile(`container_source`)路径,或把依赖直接
打进 zip 并设 `install_requirements=false`。平台
**不**审查、不扫描代码本身;`container_source` 的镜像仍会经过现有的 ECR 扫描闸门。
用户代码永远不会在 Launchpad 主机上执行——打包阶段只做解压和 wheel-only 的 pip
安装到包目录。对于 `container_source`,平台始终把自己的 `buildspec.yml` 注入
CodeBuild 源码包,**覆盖上传中自带的任何 buildspec**——成员只控制 Dockerfile,
永远不控制构建配方。

**v1 范围。** HTTP 或 MCP 协议(不支持 A2A);spec 上不支持
toolkits/skills/knowledge_bases(平台不生成这份代码,无法接线——请在你自己的
代码里配置能力);`system_prompt` 可选,作为描述使用。配置包实验与金丝雀候选按
`custom-source-unverified` 降级,与其他自带源码的运行时一致。示例见
[`samples/byoc/`](../samples/byoc/README.md);实验手册见
[docs/lab/13-byoc.md](lab/13-byoc.md)。

**工具声明。** byoc agent 的 `spec.tools` 只是*声明*:平台只给每 agent 角色授
IAM、注入 env,从不往制品里接代码——会话由你的代码自己打开。接受两种形状,其余
(如 gateway 工具、无 `auth` 的 MCP 工具)一律拒绝:

- `{type: "builtin", name: "browser" | "code-interpreter"}`(无 `config`、无
  `auth`)→ 授 `AgentCoreBrowser` / `AgentCoreCodeInterpreter` 会话动作(`agent_iam.py`,
  所有方式共用:会话的启动/停止/查询/列举、浏览器流更新与自动化/实时查看流、
  `InvokeCodeInterpreter`、工具本身的只读 `Get*`/`List*`;不含 `Create*`/`Delete*`),不注入 env。
- 带 `auth` 的 `rest` / `mcp` 工具 → 按 Connection 授权,注入 `LAUNCHPAD_OUTBOUND_AUTH`。

两个控制台的 byoc 向导都有「AgentCore 内置工具」卡片(Browser / Code Interpreter 复选框 →
不带 config/auth 的 `builtin` 引用)。编辑时按已存 spec 回填勾选;表单是唯一真相源,勾选后
重新发布即加上授权,取消勾选即移除(`/redeploy` 会重新下发角色策略)。

**原生附件(`code_zip`)。** `code_zip` 的入口文件可以和平台生成的代码一样声明附件约定:
在顶层写 `LAUNCHPAD_ATTACHMENT_CONTRACT = "v1"` 字面量。package 阶段从上传的入口文件
记录该约定,deploy 阶段仅在运行时 READY 后写入 `Agent.attachment_version`;此后
Chat 会把原始图片/PDF 以 `attachments: [{name, media_type, data}]`(base64)随 prompt
一起发送——前提是 `spec.model_id` 为多模态模型。代码必须在回答前确认收到附件(JSON
回复带 `"attachment_contract": "v1"`,或 SSE 首个事件 `{"event": "attachments", "contract": "v1"}`)。
容器类 artifact 和经 stdio 桥接的 MCP 服务器从不记录约定,仍只接受文本/文本 PDF 输入。

### 托管 MCP 服务器（`protocol: "mcp"`）

V3 的 **MCP 服务器** 入口（`/v2/agents?view=new&method=byoc&protocol=mcp`）部署一个 BYOC 制品（三种来源均可），它在 `0.0.0.0:8000/mcp` 以 streamable HTTP 提供 MCP；平台让工作区网关成为它唯一的调用方（`app/services/mcp_servers.py`；设计见 `docs/design` §15 的最小版）。spec 带 `mcp: {target_name}`；`client_id`、`provider_arn`、`target_id` 由服务端写入——创建与重新发布接口会覆盖请求里的这些值，任何调用方都无法让流水线指向别人的网关目标。MCP 服务器也可以像其他 Agent 一样指定 VPC 网络配置（§15.10）：该配置只改变运行时的出站路径，网关仍经 AgentCore 数据面调用它。

| 阶段 | MCP 服务器的工作 |
|---|---|
| generate | 在工作区 Cognito 池为它创建专属应用客户端（`lp-mcp-<agent id 前 12 位>`，client_credentials，scope `launchpad-gw/invoke`）；把 `inbound_auth` 写为该池的 JWT，只允许这个客户端 |
| provision | 每 Agent 执行角色，**不含** `BedrockModels` / Mantle 授权（工具不调用模型）；记忆强制关闭 |
| deploy | `CreateAgentRuntime` / `UpdateAgentRuntime` 带 `protocolConfiguration.serverProtocol = MCP`，每次更新都回传（省略会把 Runtime 重置为 HTTP）；不注入 `MODEL_ID` 环境变量 |
| register | 不建 A2A 记录，改为：同名 OAuth2 凭证提供方（持有该客户端），再建 MCP 服务器网关目标，端点为 Runtime 在 `DEFAULT` 上的数据面 URL；创建目标、或重新发布后执行 `SynchronizeGatewayTargets`，都会列出工具；同名但指向别处的目标被拒绝（`409 mcp.target_name_taken`），改名后旧目标会被删除 |

网关级注册中心记录**不会**被改写（更新会让已批准的记录回到 DRAFT，影响所有挂载它的 Agent）；register 阶段在日志里提示到「治理 → 注册中心导入」刷新。MCP 服务器不可调用（`invoke_capability.reason_code = not-agent-protocol`，对话、`/v1`、评估都会跳过它），不参与放行门，入站认证不能切换（`422 agent.inbound_auth_unsupported`），重新发布也不能在 `mcp` 与其他协议之间切换。`GET /api/agents/{id}/mcp` 实时读回目标状态，以及智能体经网关看到的工具（`<target>___<tool>`）——V3 智能体页用它替换生命周期、对话和试用面板。删除按反向顺序进行：网关目标 → Runtime → OAuth2 提供方 → Cognito 客户端，可重复执行。示例：[`samples/byoc/hello-mcp/`](../samples/byoc/hello-mcp/README.md)（`mcp>=1.10,<2`）。托管服务器与其他 BYOC Agent 一样部署到 `spec.network` 的配置档中（见「Agent 网络」）。

**工具审批闸门（§15.6）。** 托管服务器的工具在部署者以外的人批准其清单之前不会对外提供。创建目标、或重新发布后重新同步目标时，会经网关列出工具；`services/mcp_reviews.py` 把它们快照为 `[{name, description, input_schema}]`（去掉前缀并排序），并把快照的 SHA-256 与最近一次已批准的清单比较。一致则目标保持在线；否则在 `mcp_tool_reviews` 表中打开一条审批，带上相对已批准清单的差异与给审批人的提示（注入式措辞、URL、指向其他工具的指令、破坏性或写入类动词、缺失或过长的描述），并再次删除目标。register 阶段在日志中注明目标已被扣下，因此 Agent 既不能调用也看不到新工具。无法读取的清单同样被扣下（失败即关闭）。审批需要项目级权限键 `mcp.approve`，由 `release_ops` 与 `tool_steward` 模板持有（持有 `promotion.approve` 的 `inherit` 成员也持有）。部署者永远不能审批自己的审批单，管理员也不例外。批准后在后台重新创建目标（再次经过闸门），并在审批单上记录 `publish_status`。`POST /api/mcp-servers/{agent_id}/reviews/check` 会重新同步在线目标，以发现不经重新部署就改变了工具的服务器：一旦不同，就打开一条 `drift` 审批并扣下目标。目标早于闸门存在的服务器，会在下一次部署时把实时清单记为已批准的 `baseline`。批准或发布托管服务器的注册中心记录同样需要 `mcp.approve`，且工具审批须已通过（`409 mcp.review_pending`）。扣下整个目标仍然是闸门；下文的 Cedar 脚手架按需再加上按工具的策略。路由见 [api.zh-CN.md](api.zh-CN.md)「控制台 MCP 工具审批 API」。

**端点、健康检查与回滚（§15.8）。** `mcp_servers` 表（`models/lambda_tools.McpServerState`）为每个托管服务器保存一行：目标调用的端点（`qualifier`）、`live_version`、最近一次 `health` 以及最近一次后台 `operation`。目标调用运行时的 `DEFAULT` 端点，它跟随每个新版本。每小时的调度任务 `mcp.health`（`dlc/scheduler.py`，`mcp_servers.check_health`）检查每个处于活跃项目中的在线服务器：目标调用的端点不是服务器当前端点时改指过去，重新同步，并与已批准清单比较（`check_drift`：漂移会打开审批并扣下目标）。结果记为 `health {status: healthy | drift | failing | withheld, checked_at, tool_count, error, consecutive_failures, alert, review_id, repointed}`；连续三次失败置 `alert` 并记录警告日志。`POST /api/mcp-servers/{agent_id}/health` 立即执行一次检查。回滚（`POST …/rollback`）把命名端点 `live` 指向一个拥有已批准工具清单的更早版本，把该清单记为当前的已批准清单（一条 `rollback` 审批），并把目标改指过去，再次经过闸门。下一次部署解除固定，回到 `DEFAULT`。移动受放行门管控的 Agent 的 live 端点需要 `release.sign`，否则需要 `agents.deploy`。

**Cedar 脚手架（§15.7）。** `POST /api/mcp-servers/{agent_id}/policies/scaffold` 在挂接到 Workspace 网关的策略引擎上规划（`dry_run`）或应用两条 Cedar 策略（`governance.mcp_scaffold_plan`）：`lp_mcp_<target>_unreviewed` 禁止待审批单中的工具，`lp_mcp_<target>_project` 允许已批准的工具，Workspace 绑定多个项目时附带项目条件。每条策略是一个 `create`、`update`、`delete` 或 `keep` 步骤。应用在后台进行，同一时间只有一个治理操作，并记录在 `operation` 中。同一请求中可选的模式切换（`LOG_ONLY` / `ENFORCE`）改动共享基础设施，因此需要 `infra+perm:mcp.approve`，`ENFORCE` 还需要治理页同样要求的证据或覆盖理由。

**Lambda 工具目标（§15.12）。** `POST /api/gateway-tools/lambda` 把一个 Lambda 函数登记为网关工具目标（`lambda_tool_targets` 表）。函数必须位于本 Workspace 的账号和区域内；内联的工具 Schema 在网关上出现任何东西之前就被记为一条工具审批，创建者无法自行放行。由创建者以外、持有 `mcp.approve` 的成员批准后在后台发布：`workspace_iam.sync_lambda_tools_policy` 在网关角色上写入内联策略 `launchpad-lambda-tools`（只对本 Workspace 各 Lambda 目标的函数授予 `lambda:InvokeFunction`，即函数本身及其 `:*` 版本与别名；没有 Lambda 目标时删除该策略），再用已批准的 Schema 创建 `mcp.lambda` 目标。状态：`reviewing` → `publishing` → `live`（或 `failed`、`rejected`）。删除按反向顺序进行。Lambda 可以运行在 VPC 中，因此无需网关访问私有端点也能触达私有后端。

**外部托管目标（§15.15）。** 在 Workspace 网关上手动创建（经「连接」页）、且不属于任何托管服务器的 MCP 服务器目标，由 `GET /api/gateway-tools/external` 以 `hosting: external` 列出。纳管一个目标（`external_mcp_targets` 表）会把它当前列出的清单记为已批准基线，已在调用它的 Agent 不会被切断；之后每小时的 `mcp.health` 任务用它比较新的清单。漂移会打开审批，但目标属于客户，永远不会被扣下或改指。「网关治理」的「工具目标」tab——V3 为 `/v3/governance?tab=targets`（原 `/v3/tools/gateway` 页面会重定向到这里），V2 为原生的 `/v2/governance?tab=targets`（每个目标的审阅在抽屉中打开）——列出两类目标，可创建 Lambda 目标并纳管外部目标；Gateway tab 的「需要处理」会列出发布失败的 Lambda 目标和等待 schema 审阅的目标（两个控制台共用 `targetsNeedingAttention`）。路由见 [api.zh-CN.md](api.zh-CN.md)「控制台网关工具目标 API」。

**其他网关目标。** 工作区网关上的其余目标——在控制台之外手工创建的 Lambda 目标、平台引导创建的目标（`hr-database`、`office-facts`）、绑定了 Connection 的目标——由 `GET /api/gateway-tools/unmanaged` 列在该 tab 的「其他网关目标」中，并说明为什么不能纳管。本工作区账号与区域内、使用内联 schema 的手工 Lambda 目标可以纳管（`POST /api/gateway-tools/unmanaged/{target_id}/adopt`）：它成为一条 `live` 的 `lambda_tool_targets` 记录，schema 记为已批准基线，函数加入 `launchpad-lambda-tools`，此后像控制台创建的目标一样列出、审阅和删除。Lambda 表单中的 ARN 示例使用当前工作区的账号与区域（`lambdaArnPlaceholder`）。

**stdio 桥接（§15.5）。** 只支持 stdio 的服务器以代码 zip 发布，并带 `mcp.stdio_wrapper = {command, args, base}`（仅限 code_zip——Dockerfile 上下文或镜像需自行内置桥接）。部署器加入 [`samples/mcp_stdio_bridge/`](../samples/mcp_stdio_bridge/README.md)，由它在 `0.0.0.0:8000/mcp` 提供服务，并把命令作为子进程启动（不经 shell，从包根目录运行；argv 放在环境变量 `MCP_STDIO_COMMAND` 中）：`python` 底座留在托管 Python 运行时上，以桥接为入口；`node` 底座在桥接的 Node 基础镜像上构建镜像（CodeBuild，arm64），部署为容器运行时。每个容器只有一个子进程，因此保存会话状态的服务器会把所有调用方视为同一个会话；响应是普通 JSON（服务器的通知被丢弃，它反向发出的请求一律答复为不支持）。V2 向导的 MCP 服务器卡片提供该开关，开启时隐藏入口文件选择。

### 推荐的 trace 来源

`RECOMMEND` 读取两者之一:默认是滚动的 `RECOMMEND_LOOKBACK_DAYS`（7）天 CloudWatch 窗口，
或者由 `agentTraces.batchEvaluation` 固定的某一次已完成的批量评估。固定它有两重意义:

- **血缘。** 一个洞察任务与一次基于同一窗口的推荐只是彼此**重叠**;固定之后，推荐才是
  可证明地*从*那次分析生成出来的。
- **可复现。** 7 天窗口比任何单次分析都**更宽**，所以默认路径可能摄入没有人看过的流量
  ——包括上一次实验的 treatment 分支——而明天重跑同一个实验读到的又是另一批 trace。

控制台提供该实验 Agent 自己已完成的运行（`GET /api/eval/runs?agent_id=…`）;后端用
`GetBatchEvaluation` 解析所选运行，这同时也是校验手段（存在、已完成、属于同一个 Agent）。
同一次 RECOMMEND 中的两个生成器共享被固定的来源，而解析出的来源——ARN、run id、batch id、
模式——会为两条路径都记录在 `recommend` 产物上，因此一个已完成的实验始终可解释。

### 推荐 provider

RECOMMEND 背后的系统提示词生成器是一个 **provider**
（`backend/app/optimization/providers/`）;工具描述生成器则始终是 AgentCore 自己的。
`recommend_provider` 缺省意味着 `StartRecommendation` 任务与以前完全一样地运行。
`gepa_lite` 则改为读取被固定运行的批量评估结果流（逐会话的评估器分数、标签与解释——与在线
评估发出的 `gen_ai.evaluation.result` 记录同源），与每个会话的对话记录做联接，按最差优先
采样最多 30 个会话（做极性归一，并带一组得分最高的对照样本），然后请一个 Bedrock 模型
——默认 Claude Opus 5，可选 Sonnet 5 / GPT-5.6 Sol，也允许自定义 id——做一轮反思式重写:
诊断、具体改动、修订后的提示词;并在同一次调用中，依据每个会话的工具调用、结果与工具调用级
评审判定，为该 Agent **自带的**工具（treatment 捆绑可以覆盖的那一组已发现工具）给出修订后
的描述;gateway / MCP 工具只作为上下文展示、绝不被改写，而一次没有任何工具调用的运行会把
工具侧收口为 `no-tool-calls`，提示词侧照常进行。这是去掉了 GEPA 搜索循环、只留下其反思步骤
的做法:随后的配置 A/B 才是评估该候选者的环节。无法产出可用提示词的 provider（没有已打分
的会话、模型访问被拒、输出无法解析、经过一次压缩后仍超出 8 000 字符预算）会写入 `FAILED`
状态与原因并且**不写提示词**——与失败的 AWS 任务遵循同一条 ISSUE-007 规则——因此 `accept`
仍然被闸门挡住。产物记录 `provider`、`provider_model_id` 与证据数量，treatment 捆绑的提交
信息也会点出它们，因此一个已完成的实验始终可解释。Bedrock 调用走 workspace 客户端漏斗;
`gepa` 包（以及它构造的 litellm 客户端）刻意不作为依赖引入。provider 自身位于
`backend/app/optimization/providers/`:`base.py` 是每个 provider 都要实现的契约，
`registry.py` 是靠 import 副作用注册的注册表，`evidence.py` 负责已打分会话与对话内容
的关联，`bedrock_lm.py` 是 ConverseStream 文本调用体，`gepa_lite.py` 是上文那一轮反思，
`agentcore.py` 则是仅为被发现而列出的内置 AgentCore 任务。

### 平台工具包（`AgentSpec.toolkits`）

**工具包（toolkit）**是一组有名字、由平台自己拥有的本地 `@tool` 函数，覆盖在内嵌的种子
数据之上，由 Strands ZIP 模板内联进生成的 `main.py`。仅适用于 `zip_runtime` +
`protocol=http`;今天只有一个成员 `hr_assistant`（五个 HR 工具:PTO 余额/申请、政策查询、
福利摘要、工资单）。

它刻意**不是** `ToolRef.type` 的一个成员:现有每个成员都指向一个外部资源，会驱动 IAM 与
部署器行为，而工具包两者都不驱动——没有 ARN、没有授权、没有 gateway、没有网络调用、也没有
额外的 pip 依赖。

有两个性质让它值得拥有自己的字段:

- **它在 generate 阶段渲染，因此 `spec.code` / `spec.code_bundle` 保持 `None`**，Agent 也
  就保留了配置捆绑实验的资格。把生成的源码写进这两个字段中的任何一个，都会让
  `experiment_capability` 返回 `custom-source-unverified`——这正是它是一个 spec *选择项*
  而不是被物化的代码的原因。
- **工具包是把模板自带的 `calculator` / `current_utc_time` 替换掉，而不是在其之上追加**，
  因此部署出的工具面就恰好是工具包本身。这一点对 trace 就绪度很重要:`missing_tools` 非空
  会强制 `state="sparse"`，于是一个被期望却从未被调用过的工具会把 Agent 永久压在 `ready`
  之下。

工具名与描述用 `ast` 从工具包源码派生，遵循 Strands 自己的 docstring 规则（docstring 去掉
`Args:` 段），因此 `discover_agent_tools`——以及由它决定的 `expected_tools`、就绪度和推荐
界面里的「当前描述」——报告的正是模型看到的内容。目录本身是
`backend/app/templates/toolkits/__init__.py`（每个成员的工具源码是它旁边的
`*.py.tmpl` 模板）;spec 字段是 `backend/app/schemas/agent.py` 里的
`AgentSpec.toolkits`。

### Strands 方式——构建选项（SB-1、SB-2、SB-3）

Strands 方式（`zip_runtime`，平台生成的模板）在原有的模型、提示词、工具、知识库、技能、记忆、护栏、环境变量、限额、A2A、挂载与网络之外，开放了 Strands Agents SDK 的一部分精选能力。所有字段都是可选的，且只适用于 `zip_runtime`（不能与自带源码的 `code` / `code_bundle` 同用）；一个都没设置的 spec 生成的代码逐字节不变（快照测试）。字段定义与校验在 `backend/app/schemas/strands_builder.py`；生成的支持代码在 `backend/app/templates/strands_agent/builder_support.py.tmpl`。

| 能力 | spec 字段 | 生成的 Agent 做什么 | 限制 |
|---|---|---|---|
| 内置工具 | `strands_tools[]`、`strands_tool_config` | 导入所选的 `strands-agents-tools`（锁定 `0.8.3`，自动加入 `requirements.txt`）：`current_time`、`calculator`、`http_request`、`think`、`retrieve`、`image_reader`、`journal`。它们替换模板自带的 `calculator` / `current_utc_time` | `http_request` 需要 `strands_tool_config.http_request.allowed_hosts`（主机名或 `*.host`；为空则拒绝该工具）。`retrieve` 只检索 Agent 已挂载的知识库（必须先挂载）。`journal` 写在运行时的临时目录下。这里不提供 `shell`、`python_repl`、`file_write`、`use_aws`——它们是下面的沙箱工具 |
| 模型参数 | `model_params{temperature, top_p, max_tokens, stop_sequences[], thinking_budget_tokens, prompt_caching}` | 每次模型调用时传入；`thinking_budget_tokens` 开启 Claude extended thinking，`prompt_caching` 开启 SDK 的自动缓存点（系统提示词与工具定义） | 取值范围由 schema 校验；thinking 仅限 Claude 模型 |
| 对话管理 | `conversation{strategy: sliding_window\|summarizing, window_size, summary_model?}` | 滑动窗口（默认 40，与之前一致），或保留最近 `window_size` 条原文、摘要更早轮次的管理器 | `summary_model` 是 Bedrock 模型，仅用于 `summarizing`；Agent 的执行角色在自身模型之外也获得它的调用权限（`agent_iam.allowed_model_resources`） |
| 结构化输出 | `output_schema`（JSON Schema 对象） | 在文本之外返回解析后的对象：运行时的 `complete` 事件带 `structured`，控制台流与 `/v1` SSE 发送 `structured` 事件（`{value}`），`/v1` 同步调用返回 `structured` 字段 | 必须是 object schema，每个对象最多 5 层、50 个属性，不超过 20000 个字符。不能与 `protocol: a2a` 同用，也不能与 PII 护栏同用（护栏只筛查文本；调用层对启用护栏的 Agent 也会丢弃 `structured`） |
| 提示词模板 | `prompt_variables{name: 默认值}`、`few_shot_examples[{question, answer}]`（≤ 10） | 系统提示词中的 `{{name}}` 每次请求时依次取调用 payload 的 `context`（`/v1` 请求字段 `context`）、同名环境变量、默认值；未声明的名字保持原样。few-shot 问答对追加为示例段落 | ≤ 20 个变量，名称须匹配 `^[A-Za-z_][A-Za-z0-9_]{0,63}$`，默认值 ≤ 2000 个字符 |
| 把其他 Agent 当工具 | `agent_tools[{agent_id, tool_name, description}]`（≤ 10） | 每一项成为一个工具，经由与委派共用的调用核心（见下文），用 Agent 自己的角色调用 `InvokeAgentRuntime`：先 `live` 再 DEFAULT；`http` 目标走平台的 SSE 封装，`a2a` 目标走 JSON-RPC `message/send`；使用专家 Agent 自己的记忆 actor。子 Agent 的会话 id 按调用方会话保持不变；调用链最深 3 层 | 目标必须是同一工作空间内、本项目（或以 `use` 级别借给本项目）已部署的 Runtime，协议为 `http` 或 `a2a`，入站认证为 IAM（不是 JWT）；不属于本项目或不存在的 id 返回 404，不符合条件的 Agent 或 Agent 自身返回 422。`runtime_arn` / `protocol` 来自台账，部署时重新解析（`services/agent_tools.py`）；存储的 `qualifier` 不写进代码，因为调用核心会探测。执行角色只获得这些 ARN 及其 DEFAULT 与 `live` 端点上的 `InvokeAgentRuntime`（需要时加 `InvokeAgentRuntimeForUser`）。工具名不得重复，也不得遮盖其他工具。`protocol=a2a` 的 Agent 不能配置（A2A 不传跳数；[ADR-0001](adr/0001-delegation-and-agent-tools-share-one-call-core.md)） |
| 模型提供方 | `model_provider{kind: anthropic\|litellm, connection, base_url?}`（此时 `model_id` 是提供方的模型名） | `AnthropicModel`，或指向 LiteLLM 网关 `base_url` 的 `OpenAIModel`。API 密钥在运行时经令牌保管库从一个 `api_key` 类型的连接读取（缓存 5 分钟）；spec 里从不保存密钥。提供方的模型名写死在代码里，项目级 `LAUNCHPAD_MODEL_ID` 不会替换它 | `litellm` 必须填 `base_url`。仅限 Bedrock 模型来源的 HTTP Agent：`protocol: a2a`、Mantle、extended thinking 或提示词缓存时都会被拒绝 |
| 工具调用守卫 | `tool_hooks{approval_tools[], max_tool_calls_per_turn, log_tool_calls, mask_args[]}` | Strands hooks：审批列表里的工具（名称或 `*` 模式）在控制台对话中被暂停——流中出现 `approval_required`（`tool`、`tool_use_id`、已脱敏的 `input`），对话显示审批卡片；点“批准”会以 `tool_approvals.approved = [tool]` 发送下一轮，一个名字只放行一次调用。其他调用方（`/v1`、评估、A2A 对端、其他 Agent）一律被拒绝（`approval_refused`）。另有每轮工具调用上限（每轮重置），以及每次调用一行脱敏的 `[launchpad-tool]` 日志 | 审批列表 ≤ 50 项；上限 1–500。`mask_args` 中列出的参数（以及内置的 password / secret / token / api_key / authorization）在日志和审批卡片里显示为 `***` |
| 限流重试 | `retry{max_attempts, initial_delay_s, max_delay_s}` | Strands `ModelRetryStrategy`：被限流的模型调用按指数退避阶梯重试 | 1–10 次，初始等待 1–60 秒，最长等待 1–600 秒且不小于初始等待 |
| 自定义 Python 工具 | `custom_tools[{name, description, code, requirements[], execution: runtime\|code_interpreter}]` | 每一项是在向导里写的一个 `@tool` 函数。`runtime`：作为 `custom_tools/<name>.py` 打进 zip，启动时导入（锁定版本的 `name==version` 依赖加入 `requirements.txt`）；`code_interpreter`：把源码和本次调用的参数发给 AgentCore Code Interpreter 执行，每次调用一个全新的命名空间。加载失败的工具变成一个返回错误的占位工具 | 不运行代码的静态检查（`schemas/custom_tool_code.py`）：恰好一个与工具同名的顶层 `@tool` 函数、受支持的类型注解、字面量默认值。允许列表之外的 import、`os.system` 一类调用、`eval` / `exec`、计算出的 `getattr`、会话目录之外的 `open()`、dunder 逃逸、导入时执行的代码以及每个声明的依赖都会成为发现项：这样的版本需要管理员按代码哈希批准这一确切版本（`/api/custom-tools/approvals`，按项目），保存 Agent 时检查，部署的生成阶段再查一次。沙箱中运行的工具不能声明依赖 |
| 沙箱工具 | `sandbox_tools[]` ⊆ `python_repl`、`shell`、`file_write`、`use_aws` | 只在 AgentCore Code Interpreter 中运行（按需开会话，失败时换新会话重试一次），从不在运行时上执行；`use_aws` 校验服务名与操作名，用沙箱自己的角色在沙箱内运行 boto3。执行角色获得 Code Interpreter 的操作权限（与 `code-interpreter` 内置工具相同） | 由工作空间沙箱设置（`/api/custom-tools/sandbox`，管理员）逐个开放，并可指定工作空间自己的 Code Interpreter（`code_interpreter_id`，保存与部署时由服务端写入；客户端传来的 id 会被丢弃）。设置未开放的工具在保存时被拒绝（`422 custom_tool.sandbox_tool_not_allowed`） |

SB-2 字段只在至少设置了一个时才额外生成支持文件（`builder_sb2.py.tmpl`），因此 SB-1 的 spec 生成的代码仍逐字节不变；SB-3 字段同样只在设置时于其后生成 `builder_sb3.py.tmpl`，SB-2 的 spec 也逐字节不变。在控制台中，V2 与 V3 对话页把 `approval_required` 显示为审批卡片（工具名与脱敏后的输入，“批准”/“拒绝”）；“拒绝”不发送任何内容，该调用不会执行。新建 Agent 选择页的能力对比在“Strands 构建选项”下列出这些能力。

**实验。** 生成的代码每次请求都从配置包读取 `model_params`、`conversation`、`few_shot_examples` 与 `prompt_variables`（键名相同），因此可以在 A/B 实验中对比：实验的对照配置包带 Agent 已保存的值，实验组配置包带同样的值再叠加实验组的覆盖（`optimization/service.py` 的 `stage_bundles`、`BUNDLE_CONFIG_KEYS`）。一个都没设置的 Agent，配置包请求与之前相同。

### 委派（`AgentSpec.delegation`）

**委派**（Delegation，见 [GLOSSARY.md](../GLOSSARY.md)）让 Agent 在提问时到注册中心找其他 Agent，把问题交给其中一个。设置 `delegation: {allow: [...]}` 后，Agent 在自己的工具之外多出两个工具：`discover_agents`（检索注册中心）与 `call_agent`（把一条完整、自足的消息交给本轮检索返回的某张名片，按名称精确匹配）。**路由智能体**是只具备委派能力的普通 Agent（场景模板 `routing-agent`）。上表中的 Agent 工具是它的静态对应物；两者为何保持为两种能力、却共用一个调用核心，见 [ADR-0001](adr/0001-delegation-and-agent-tools-share-one-call-core.md)。

**适用范围。** `zip_runtime`（Strands）与 `container`（Claude Agent SDK），且 `protocol=http`，不能与 `code` / `code_bundle` 同用（`schemas/delegation.py`）。跳数计数只随平台自己的 payload 传递，因此 A2A、MCP Agent 与 Harness 只能做末端的专家 Agent。必须开启按 Agent 的执行角色（`422 delegation.shared_role`）。`discover_agents` / `call_agent` 是保留名，Agent 工具、自定义工具与 REST 工具都不能占用；container 的 MCP 服务器不能命名为 `launchpad_delegation`。远程 MCP 或 Gateway 工具若与保留名重名，运行时会丢弃它并记一行日志。

**委派白名单。** 可选，最多 20 个 Agent id。留空表示所有可发现的名片；非空列表只会收窄、不会放宽这一集合。成员只提交 id：`kind` / `arn` 归服务端所有，由 `services/delegation.resolve_allow` 填写。保存时对新加的 id 严格校验（成员看不到的 Agent 返回 `404 delegation.not_found`，不符合条件的返回 `422 delegation.<原因>`）；已存储的 id 在重新发布时宽松处理。部署的生成阶段同样宽松：不存在或不是 Agent 的 id 被丢弃并记一行日志，暂时不符合条件的保留其台账信息。若丢弃会把非空列表变空，则拒绝（`delegation.allow_emptied`），因为空列表表示“任意 Agent”。

**发现**（[ADR-0002](adr/0002-delegation-discovery-is-project-scoped-and-fails-closed.md)）。`templates/delegation_support.py.tmpl` 对工作空间的注册中心（`LAUNCHPAD_REGISTRY_ID`）调用 `SearchDiscoverableRegistryRecords`（查询 ≤ 256 个字符，`searchType` 为 HYBRID，`filters` 限定 `recordType = AGENT`，每页 20 条，按 `nextToken` 最多翻 4 页 / 40 条，最多提供 8 张）。HYBRID 只返回同时有字面匹配的记录（实测：用中文查询英文名片一张也找不到），因此它一张名片都没提供时，会用同一查询再做一轮 SEMANTIC 检索（返回最相近的名片）。不支持语义检索的区域改用 KEYWORD 重试，并跳过这一轮；若运行时的 botocore 早于 `searchType`（< 1.44.10，在 `boto3>=1.43.66` 下限内可能出现），会得到 `ParamValidationError`，此时不带该参数检索一次，按区域默认方式排序。一张名片只有同时满足以下条件才会提供给模型：是 APPROVED 的 AGENT 记录，带 `launchpad.agent_id`，不是本 Agent，处于本 Agent 的项目范围（`launchpad.project` 等于 `LAUNCHPAD_DELEGATION_PROJECT`，即隔离项目 id 或空），声明 IAM 入站（缺少该提示按 IAM 处理），并在白名单之内。缺少 `launchpad.agent_id` 的名片一律不提供（fail closed）。名片有大小上限、按防御方式解析，并按名称去重。成员级可见性在运行时内不起作用：不批准（或 REJECT）该记录才是控制手段；名片元数据只是提示，从不作为安全控制。

**共用的调用核心。** Agent 工具与委派在两种模板中都经由 `templates/agent_call_support.py.tmpl` 调用：

- **限定符探测。** 先调用 `live`，只在 `ResourceNotFoundException` 时回退到 DEFAULT。回退结果从不缓存，因此专家 Agent 一旦切到 `live` 端点，下一次调用起就受放行门约束。限定符不从名片读取。
- **actor 作用域。** 专家 Agent 的记忆 actor 为 `<specialist_agent_id>__<human>`，其中 `<human>` 是收到的 actor 去掉本 Agent 自己的 `<self>__` 前缀。
- **运行时用户。** actor 在 `POST /api/agents/{id}/invoke` 和 `/v1` 上由客户端指定，因此从不用来决定专家 Agent 的 `runtimeUserId`（其 Identity 凭证库槽位）。控制台入口（Chat、`/api/agents/{id}/invoke`、A2A 演示）只为带 Agent 工具或委派的 Agent 在 payload 中以 `launchpad_user` 发送已登录的用户名（`services/invoke.delegated_user_for`）。`runtimeUserId` 取该用户；没有时取收到的 actor 原样（`<self>__<human>`，不去前缀），它不会与控制台 Chat 的槽位重合。`http` 专家 Agent 也会收到 `launchpad_user`，因此调用链保留该用户。
- **传输。** Runtime 专家 Agent 走 `InvokeAgentRuntime`（`http` 目标用平台的 SSE 封装，`a2a` 目标用 JSON-RPC `message/send`）；Harness 专家 Agent 走 `InvokeHarness`。
- **跳数上限。** `AGENT_TOOL_MAX_DEPTH = 3` 以 `agent_tool_depth` 传递，两种能力共用，因此一条调用链最多两跳；超出的调用返回 `refused:`。
- **回复**上限 20 000 个字符，超出时附截断标记；调用失败时变成工具文本（`error: …`）。

**IAM**（`services/agent_iam._delegation_statements`）。

- `DelegationDiscover` 授予工作空间注册中心 ARN 上的 `agent-registry:SearchDiscoverableRegistryRecords`。
- 白名单为空时，`DelegationInvokeRuntimes` 授予 `runtime/*` 上的 `InvokeAgentRuntime(+ForUser)`，`DelegationInvokeHarnesses` 授予 `harness/*` 上的 `InvokeHarness` + `InvokeAgentRuntime(+ForUser)`，范围都是本账号与本区域。没有注册中心时不授予任何调用权限。
- 白名单非空时，只授予解析出的 ARN 加上 `/runtime-endpoint/*` 或 `/harness-endpoint/*`，每个 ARN 都做格式校验，从不使用通配。
- 隔离项目中，权限边界增加检索授权以及项目标签资源上的 `InvokeHarness`；runtime 已由 `ProjectTagged` 覆盖。
- Agent 工具现在同时授予 DEFAULT 与 `live` 端点，因为调用核心会探测。

运行时环境变量：带 Agent 工具或委派的 Agent 都有 `LAUNCHPAD_AGENT_ID`（金丝雀候选也有）；委派方另有 `LAUNCHPAD_REGISTRY_ID` 与 `LAUNCHPAD_DELEGATION_PROJECT`。

**trace 路径。** 每一轮记录 `discover` / `invoke` 条目（最多 20 条，之后一个 `truncated` 标记；失败的调用标 `error`），随 runtime 的 `complete` 事件以 `delegation_trace` 返回。`invoke_runtime_text`（及其 bearer 变体）把它放进 `result["delegation_trace"]`；经护栏筛查时丢弃，金丝雀分流的轮次不带它。对话流（控制台与 `/v1`）从不发送它，`/v1` 的 JSON 只挑选既有字段，因此两者都没有变化。

**A2A 演示。** 注册中心 → A2A DEMO（`POST /api/registry/a2a-demo`）只接受设置了 `delegation` 的 Agent，其他 Agent 返回 `400 registry.a2a_demo_unsupported`。它像 `POST /api/agents/{id}/invoke` 一样调用 `invoke_agent_text`（上游错误映射、`live` 放行门、预算），actor 为 `scoped_actor(agent, "a2a-demo")`，但返回 SSE 流而不是 JSON：一轮委派（模型、discover、模型、一个专家 Agent、模型）通常要 45–60 秒，超过 50 秒的同步时限。这一轮在独立线程上运行，期间流每隔 `KEEPALIVE_SECONDS`（15 秒）发送一个具名 `heartbeat`（`{elapsed_ms}`），最后恰好发送一个 `result`（`{answer, trace, session_id, latency_ms}`）或一个 `error`（错误信封）。600 秒上限到达时流以 `invoke.timeout` 结束；这一轮本身从不取消，客户端断开时也不取消。404 / 400 拒绝与预算用尽（409）仍是普通 JSON，在流打开之前抛出。`api.registryA2ADemo` 用对话客户端的 `sseEvents` 读取这个流。页面把 trace 展示为 DISCOVER / SELECT / INVOKE / RESPOND 四个阶段。演示步骤见 [a2a-demo.md](a2a-demo.md)；其中的 `front-desk` 是由 `backend/scripts/deploy_frontdesk_agent.py` 部署的路由智能体。

**名片与回填。** `register_agent_record` 在每张 Agent 名片上写入 `launchpad.agent_id`、`launchpad.inbound` 与 `launchpad.runtime_user`。委派方的名片宣告一个 “delegate” 路由技能，而不是 calculator / clock。此前写入的名片通过 `backend/scripts/refresh_a2a_cards.py` 补上这些元数据（管理员手动运行，覆盖所有带注册中心的工作空间，支持 `--workspace`、`--dry-run`）：它使用真实的台账行，跳过从未注册以及 REJECTED / DEPRECATED 的记录，只重新发布原本就是 APPROVED 的记录。它从不在启动时运行。在控制台对活跃 Agent 的记录执行提交 / 批准 / 发布 / 重新发布时，会先按台账重新生成过时的名片（`registry_console.console_action`），再提交，或提交后批准。

**发布晋级。** Runtime 金丝雀候选沿用生产的执行角色，而该角色恰好只授予当前的白名单与 Agent 工具。发布包若改动其中任何一项，就跳过金丝雀直接部署，并记录原因（`canary_reason`）；`mint_candidate_version` 作为兜底拒绝这样的候选。

**成本。** 对专家 Agent 的调用是 runtime 到 runtime，不经平台的调用入口：不计入任何人的月度预算，成本归到各专家 Agent 自己的成本标签，与 Agent 工具相同。

**控制台。** V2 向导（V3 也复用它）在 Strands 与 container 的工具卡片里提供“委派给其他智能体”开关和可选的白名单，并在确认页显示一行。详情页的工具卡片显示委派分组（V2 与 V3）。V3 新建页列出 routing-agent 场景，链接到 V2 向导。

### Registry 技能与部署快照

创建 Agent 向导只从 `GET /api/registry/attachables` 读取 APPROVED 的 `AGENT_SKILLS` 记录。
选中之后，`AgentSpec.skills` 中存的是该 bundle 的 S3 前缀;调用时绝不会去检索 Registry。
被选中的前缀同时驱动所属 Agent 的 `SkillBundle*` IAM 语句。

每种方式按自己的产物模型消费这同一个字段:

| Agent 形态 | 技能物化方式 | 运行时激活 |
|---|---|---|
| Harness | 原生 Harness S3 Skill 源 | Harness 渐进式披露 |
| 生成的 zip，HTTP 或 A2A | 打包时快照到 `skills/<name>/` | Strands `AgentSkills` 插件，仅当至少打进一个 `SKILL.md` 时启用 |
| Container | 镜像构建时快照到 `.claude/skills/<name>/` | Claude Agent SDK 项目的 `Skill` 工具 |
| Studio | 生成代码中的引用把 APPROVED 的 bundle 解析进 `skills/<name>/` | Studio 生成的 `AgentSkills` 插件 |
| 由 Harness 转换出的 `code_bundle` | 没有平台快照;导出的 fetcher 仍然是权威 | 导出的运行时 fetcher |

Registry 上的编辑与重新导入不会热更新 zip、container 或 Studio 产物——要重新发布 Agent 才会
抓取新的快照。A2A 有两个彼此独立的 Skill 概念:`AgentSpec.skills` 挂载指令/资源 bundle，而
`AgentSpec.a2a_skills` 发布 AgentCard 的路由元数据。

### 谁能修改技能的文件

注册技能的文件都在同一个目录 `skills/<name>/` 里。每次部署都打包当时目录里的内容，托管 Harness 在会话开始时读取它，
所以修改一个正在使用的技能，就是修改使用它的 Agent。因此要求与重新部署相同：对**每个**使用它的 Agent，都要通过
`POST /api/agents/{id}/redeploy` 的检查（在该 Agent 所在项目有 `agents.deploy`；`prod` 工作区和系统预置只有管理员）。其他人得到
`403 registry.skill_in_use`。没有 Agent 使用的技能不变，有 `project.write` 就能修改。

以下任何一处用到这个技能，都算正在使用（`services/skill_edits.py`）：

- Agent 的当前配置，不论状态，也不论在工作区的哪个项目（包括技能共享到的项目）；
- 还能回滚到的旧版本；
- 正在运行的金丝雀的候选版本；
- 已申请、已批准或正在执行的、晋升到本工作区的发布；
- Studio Agent 的代码，它按名称打开技能。

| 写入 `skills/<name>/` 的途径 | 是否检查 |
|---|---|
| 编辑 `SKILL.md`、替换整包（`PUT /api/registry/records/{id}`） | 是 |
| 从 URL 或 git 重新导入 | 是，下载之前查一次，写文件之前再查一次 |
| 删除记录 | 是 |
| 用旧名称重新注册或导入，而旧文件仍有 Agent 在用 | 是 |
| 发布 Skill Lab 的训练结果 | 是 |
| 同步默认记录 | 示例技能被调用者不能部署的 Agent 使用时，保持原样 |
| Skill Lab 初始化时的示例技能 | 只写没有 Agent 使用的名称 |

不受影响的：记录的描述和生命周期，Agent 拿不到它们；为单个 Agent 上传的技能（`agent-skills/`）、系统预置（`system-skills/`）和已批准方案的
副本（`assistant-skills/`），这些目录不会写第二次；晋升、迁移和移动项目，它们只用已有的技能部署 Agent。

`skill_edits.editing` 是写这个目录的唯一途径。它在一次事务里完成检查，并标记该技能正在修改（`skill_edits` 表）；所有 Agent
保存时都经过 `create_deployment`，文件写完之前它返回 `409 agent.skill_changing`。台账同一时间只有一个写入者，所以要么修改时已经看到
这个 Agent，要么 Agent 在修改之后才保存。重启会清除标记；重启会打断的修改，列在“进行中的工作”清单里。

能在项目里写入的人仍可以准备没有 Agent 使用的技能。只有能部署某个 Agent 的人选用并发布，它才会进入该 Agent，与其他配置一样。

拒绝时只列出调用者看得到的 Agent，其余只说明还有。记录带有 `content_lock`，页面据此把按钮变灰，并说明该找谁。同一 AWS 账号和区域里的
另一套控制台共用同一个桶，它的 Agent 不在本台账里，所以不计算在内。

### 技能下载可以连接到哪里

从 URL 或 git 仓库导入的技能，地址由控制台用户填写，重新导入时还会再取一次。因此
`services/skill_ingest.py` 只接受 `https`，先解析主机，只要有一个结果不是公网地址就拒绝
（检查逻辑在 `services/public_fetch.py`），然后只连接通过检查的地址，中途变化的 DNS 结果无法把连接
引向内网。每一跳重定向都做同样的检查，最多 10 跳；一旦离开原主机就不再携带凭证。上传 zip 和粘贴
`SKILL.md` 不发起下载。

| 路径 | 没有代理 | 有代理 |
|---|---|---|
| URL 导入；未安装 git 时的压缩包下载 | 固定到检查过的地址 | 不使用代理 |
| `git clone` | 固定（`http.curloptResolve`，需要 git 2.37 或更新版本，旧版会被拒绝） | 走代理，**不固定** |

有代理时，**域名由代理解析，连到哪里也由代理决定**，所以 DNS 重绑定要靠代理防范。后端仍会拒绝
非公网的 IP 字面量、自己能解析出非公网地址的域名，以及指向它们的重定向；只有代理才能解析的域名会放行。

是否有代理按 git 的规则判断：先看 `remote.origin.proxy`、`http.<url>.proxy` / `http.proxy`，再依次看
`https_proxy`、`HTTPS_PROXY`、`all_proxy`、`ALL_PROXY`；`NO_PROXY` 中的主机按直连处理，因此会固定。
clone 使用一份独立的配置，只保留服务器的 `http.*` 连接设置（代理、自定义 CA、客户端证书），不使用
`url.*.insteadOf`、凭证助手、额外请求头和过滤器。子模块和 Git LFS 文件不会下载，LFS 文件只保留指针。

**技能只能包含普通文件。** 技能目录里只要有符号链接、硬链接或特殊文件，该技能就无法导入，指向仓库内部的
链接也一样；后端不会跟随它，因此导入不会显示或保存服务器上的文件。同一仓库的其他技能不受影响，技能目录
之外的链接也没有关系。zip（上传或下载）里只要有符号链接，就整个拒绝。上传到 S3 和 Skill Lab 复制时会再次以
不跟随链接的方式打开文件，检查之后被替换的条目同样会被拒绝。“子目录”可以填写仍指向仓库内部的链接。

**URL 里的用户名和密码只用于当次导入。** 保存的来源、接口响应和日志里的 URL 都不含它们。git 来源只要不带凭证
就能读取，或能通过 `~/.netrc` 读取，仍可重新导入；带过凭证的 URL 来源会标记 `credentials_removed`，重新导入时
不发请求，直接返回 `422 registry.source_credentials_removed`，否则对方返回的登录页可能会覆盖技能文件。在此之前
保存的记录仍留有密码，直到下一次重新导入（那次仍会使用它）；接口把它显示为 `https://***@…`。查询字符串是地址的
一部分，会照原样保留，其中的签名也一样。

### 系统托管预置（`aws-agent-solution-architect`）

**系统托管预置**是身份与配置归平台、而非成员所有的 Agent。第一个预置是
`aws-agent-solution-architect`：一个托管 Harness（方式B），把 AI Agent 业务需求转化为
评估优先的 AWS 方案设计。它把一份外部方法论包（三轮需求采集、痛点 → 指标 → 黄金测试 →
evaluator 映射、AgentCore 优先的取舍、证据分级、不自主执行）改写为平台自有的**英文**资产：
`backend/app/system_agents/skills/aws-agent-solution-architect/` 下的 `SKILL.md` 与
`references/`，以及 `backend/app/system_agents/presets.py` 中的系统提示词。原始包不入库，
其 PDF、DOCX、安装器与桌面脚本一律不发布。Agent 用用户最新一条消息的语言回复，不写死语言。

**服务端持有身份。** 新增可空、带索引的 `Agent.system_key` 标记预置行。它从不从请求读取：
`AgentSpec` 没有该字段，客户端在 spec 中传 `system_key`/`system` 会被 Pydantic 丢弃，行仍是
普通 Agent。保留名称对普通 Agent 拒绝（`409 agent.name_reserved`），发现导入也会绕开它；
`(workspace_id, system_key) WHERE system_key IS NOT NULL AND status != 'deleted'` 上的部分
唯一索引保证每个 Workspace 只有一个在用的预置。API 投影新增 `system` 成员
（`{managed, key, label, skill_version, protected_actions}` 或 `null`），控制台据此渲染
“系统”标签。

**受保护的变更路径。** 对预置，`POST …/redeploy`、`DELETE /api/agents/{id}` 与
`POST …/convert` 在**构建任何 AWS 客户端之前**返回 `403 agent.system_managed`，无论调用者持有
哪些 `perm:agents.*`——管理员也一样，只能通过 `/api/system-agents` 维护。间接写入路径受同一拒绝
保护：`POST /api/experiments/{id}/action` 与 `POST /api/runtime-canaries/{id}/action` 在写入
`running_action` 之前就拒绝任何引用预置的（可能陈旧的）记录；后台线程会执行的服务入口
（`act_promote`、金丝雀 `act_setup`/`act_complete`/`act_rollback`、两个 `run_action`
调度器）在第一次 AWS 调用前拒绝；能力投影另外返回 `reason_code: system-managed`。
`DELETE /api/knowledge-bases/{kb_id}`（无论是否 `force`）在知识库挂载于预置时，以仅读台账的
预检返回 `409 kb.attached_to_system_agent`，成员永远无法强制解除预置的知识库或触碰其网关目标；
管理员先用省略该知识库的 `knowledge_bases` 请求体修复预置来解除挂载。普通 Agent 保持
2026-08-07 的成员生命周期权限与普通知识库强制删除语义不变（`tests/test_system_agents.py`
断言了这一对等性）。

**显式、幂等安装——绝不在启动或读取时发生。** `GET /api/system-agents`（成员）只读台账，
状态为 `configuration_required`（Workspace 未 `ready`、缺 `artifacts_bucket` /
`execution_role_arn`、或按 Agent 角色被禁用）、`not_installed`、`deploying`、`active`、
`uninstalling`（拆除任务持有该行；`operation` 携带其任务 ID、状态、尝试次数、错误与
`retryable`）、`failed` 之一，附带 `{code, message}` 形式的 `requirements`（已安装但 Workspace 后来失去前置
条件时同样给出），在已有普通 Agent 占用保留名称时给出 `name_collision`（预置**绝不接管**，安装
返回 `409 system_agent.name_collision`），以及按操作区分的裁决 `can_install` / `can_repair` /
`can_uninstall`（管理员 + 该操作的就绪条件）。控制台按 code 本地化描述与条件，显示加载、错误与
重试状态；直接消费安装/卸载响应，并在轮询到终态时刷新 Agent 列表。
`POST /api/system-agents/{key}/install`（管理员）是唯一触达 AWS 的路径：

| 预置状态 | 结果 |
|---|---|
| 未安装 | 新建行 + 创建任务（`202`，`created: true`） |
| 部署中 | 返回进行中的任务（`202`，`changed: false`）——重复点击不会堆叠任务 |
| 运行中，版本与选项相同 | 无操作（`200`，`job_id` = 产出当前运行中预置的那个任务） |
| 失败 / 选项变更 / 技能包更新 / `force: true` | 更新任务 = 就地重新发布（`202`） |

请求体是必需的 JSON 对象，且是一次**局部编辑**（SE-040）：`{}` 在首次安装时表示“预置默认值”，在修复时
表示“完全按已存选择”；给出的成员替换已存值，省略的成员保持不变；`reset: [...]` 把指定成员恢复为本构建的
默认值，`clear: ["max_tokens" | "reasoning_effort"]` 让这两个可选参数不再发送（JSON `null` 表示“不变”，
绝不表示“清除”）。未知成员——`name`、`allowed_tools`、`memory`、`skills`、`tools`、`system_key` 等——在
写入任何行、任务或调用 AWS 之前以 `422` 拒绝；越界取值与不支持的组合（例如给非 OpenAI 模型设置
`reasoning_effort`）返回 `422 system_agent.invalid_options`。局部编辑在**声明事务内部**针对已存 spec 解析，修复的条件更新同时以该行的状态*与*版本（解析时读到的
`updated_at`）为条件：期间发生变化的行（某个并发编辑已被接受并完成）会让声明失败，同一局部编辑在新状态上
重新解析（最多三次，随后返回 `409 system_agent.conflict`），因此编辑省略的成员绝不会被回退为陈旧值。部署
任务持有该行期间的显式编辑返回 `409 system_agent.deploy_in_progress` 并附带该任务 ID，而不是合并到该任务上
（无请求体的修复点击仍会合并）；两个并发的*首次*安装若请求了不同设置，唯一索引的落败方同样得到 `409`
（相同或无请求体的孪生请求仍合并到胜出方任务）——并发保存绝不会被悄悄丢弃或被虚假接受。维护
声明是持久且原子的：新安装在部分唯一索引上竞争，落败方重读胜出方**并返回其任务 ID**；修复在与
所建任务行相同的事务里执行一次条件更新 `UPDATE … WHERE status IN (active, failed)`，两个都
加载了运行中行的会话收敛到同一个任务。**管理员可编辑的设置与架构师预置的推理默认值（SE-040）。** 预置的*推理*与*循环*设置保存在其 spec 上，
`GET /api/system-agents` 以 `settings`（已存值；未安装时为 `{}`）、`defaults`（本构建的目录默认值）、
`editable_fields` 以及裁决 `can_configure`（管理员 + 已稳定 + 满足前置条件，与 `can_repair` 同一判定）
返回。可编辑成员为 `model_id` / `model_source`、`max_tokens`、`reasoning_effort`、`system_prompt`、
`max_iterations`、`timeout_seconds` 与 `knowledge_bases`；其余（名称、方法、工具、带版本技能、允许的工具、
关闭的记忆、专用角色）仍由目录持有，请求体无法触及。`AgentSpec` 新增两个仅 Harness 使用的参数：
`max_tokens` 是**单次模型调用**的输出上限——即 `CreateHarness`/`UpdateHarness` 的
`model.bedrockModelConfig.maxTokens`，*不是*聚合的 `InvokeHarness.maxTokens`，也不是花费上限；
`reasoning_effort`（`low | medium | high`）**只接受原生 Bedrock 上的 OpenAI GPT-5.x 模型**
（`model_source=bedrock`，Converse），通过 `bedrockModelConfig.additionalParams` 以
`{"additionalModelRequestFields": {"reasoning": {"effort": …}}}` 发送——托管 Harness 会把
`additionalParams` **原样合并进原始 Converse 请求参数**（它*不是* Strands `BedrockModel` 的配置块，
因此蛇形命名的 `additional_request_fields` 键在真实 InvokeHarness 上会被 botocore 参数校验拒绝），
Bedrock 在该线上键下对 GPT-5.6 接受 `reasoning.effort`（扁平的 `reasoning_effort` 同样会被当作未知参数拒绝）。
其他任何组合（Claude/Nova 模型、
Bedrock Mantle 的 Responses API、非 Harness 方法）由 schema 拒绝，而不是猜测或悄悄丢弃；不带这两个参数的
spec 发送与以往完全相同的请求。架构师预置的**新安装默认值**为 `global.openai.gpt-6-astra`（GPT-6 Astra
的全球跨区域推理配置，原生 Bedrock/Converse——按 Agent 的角色同时授权该配置与底层基础模型）、
`max_tokens: 65536`、`reasoning_effort: "high"` 与 `max_iterations: 100`；平台 `DEFAULT_MODEL_ID` 与普通向导默认值不变。已存行**不做迁移**：由早期构建
安装的预置在读取、修复与技能包更新中保留其模型、提示词与缺省的参数，直到管理员显式保存更改（或 `reset`）——
`options_from_spec` 原样恢复每个可编辑成员，包括与本构建常量不同的系统提示词，因此目录中的提示词变更只有通过
显式 `reset: ["system_prompt"]` 才会到达已安装预置（控制台提供“使用本构建的提示词”）。控制台的**“配置”**
（系统预置面板；管理员也可以在“既有 Agent”表格中对预置行点击“编辑”）打开的是**与既有 Agent 的“编辑”
相同的配置页**——没有预置专用的设置对话框，卡片上也没有独立的“修复/更新”按钮。该页面按预置的*已存*设置
预填（绝不是向导默认值）、标出与本构建默认值不同的成员、在客户端校验范围，并在“保存并重新发布”（显式确认）
时**只把改动的成员**提交到 `POST /api/system-agents/{key}/install`——绝不走对预置始终为 `403` 的
`POST …/redeploy`。清空输出上限或切换到不接受推理强度的模型会发送 `clear`；“使用预置默认值”与“使用本构建的
提示词”仍保留在页面上。没有任何改动时按钮显示“重新发布”并发送 `{force: true}`：管理员正是以此重试失败的
部署或修复带外变更，因此失败的预置与运行中的预置一样可以打开编辑器（`can_configure`）。受保护的成员——名称、
方法、工具、带版本的技能、允许的工具、关闭的记忆——只读呈现，不提供任何技能上传/导入或工具挂载；普通
`buildSpec` 会组装的 `memory`/`tools` 绝不会为预置发送。成员（以及预置处于部署中/卸载中或 Workspace 失去前置
条件时的管理员）看到“查看设置”：同一页面只读、显示原因、没有保存按钮；表格中的“编辑”对他们保持禁用，且无论持有
哪些 `perm:agents.*`，`POST …/install` 对成员仍为 `403`。“返回”不提交任何内容。该路径的每次读取与保存——面板
轮询、安装/卸载、编辑器的知识库目录、保存以及随后的部署轮询——都把读取该行时的 Workspace 作为显式
`X-Workspace` 头固定下来，因此另一个标签页切换共享选择绝不会把它们导向别处（同一标签页内切换会重新挂载页面并
丢弃草稿）。提交是单飞的（进行中时“返回”与按钮均锁定），其 `202` 落地为普通的启动视图（部署中 → 阶段 → 任务），
并在固定的 Workspace 中轮询；`409`/`422` 连同服务端明细行内显示并保留草稿。持久记忆保持关闭：这只关闭 AgentCore *记忆*——Launchpad 台账中的对话记录
与 CloudWatch 日志仍保留，系统提示词现已明确告知 Agent 这一点（绝不说“什么都不保留”）。

**卸载是持久、独占持有的任务，不是终态标记**：
`DELETE /api/system-agents/{key}` 把行置为非终态 `uninstalling`，并**同时**创建
`uninstall_system_agent` 任务（`202 {job_id, attempt, started, preset}`）。声明是对请求读到的行
`updated_at` 的乐观条件更新，因此两个同时到达的请求——首次的一对，或失败尝试的两次重试——只创建
一个任务，落败方接受它（`started: false`）。在 worker 的拆除被**核实**之前，该行保留系统身份——
部分唯一索引也持续占用该 key——因此 AWS 资源尚在删除时，任何安装或修复都无法夺取该 key（均返回
`409 system_agent.uninstalling`）；拆除失败时行仍为 `uninstalling`，原因与逐步进度记录在任务上
（`operation.retryable`），再次显式卸载启动第 N+1 次尝试。worker（`system_agents/uninstall.py`）**独占且带围栏**。独占是与本仓库拓扑
（单进程树、单 SQLite 台账）相匹配的单主机保证：worker 在整个运行期间持有
`data/locks/system-agents/uninstall-<agent id>.lock` 上的 `fcntl` 建议锁——持有者死亡时内核自动
释放，因此启动恢复可以接手崩溃进程留下的 `running` 任务，而仍存活的孪生 worker（本机线程或进程）
会被拒绝——同时还必须赢得任务的 `queued → running` 条件更新。这不是分布式租约。围栏在每个云端步骤
之前、每次进度写入之内与最终事务之内重读任务与行：任务类型与 Workspace 正确、仍为 `running`、行仍为
`uninstalling`、本任务仍是该行*最新*的尝试——重复、被取代或迟到的 worker 都是惰性的，无法完成或标失
另一次尝试。资源身份精确：Harness ID 来自行；agentic 知识库目标按保留名称**一次性**解析（此时行仍
独占该名称——不参考期望 spec，因为失败的解绑修复会在旧目标消失前改写它），其 ID 在删除前**钉在任务上**，
删除与回读只使用钉住的 ID；执行角色是确定性的按 Agent 角色，必须带本 Agent 的 `launchpad:agent-id`
标签且不得是共享 Workspace 角色。拆除是**严格**的，使用低层客户端而非尽力而为的 `kb_gateway` helper：
读取全部网关目标分页，发出 `DeleteGatewayTarget` 并轮询 `GetGatewayTarget` 直到
`ResourceNotFoundException`（`AccessDenied`、限流、`FAILED` 与 60 秒上限都是可重试失败）；发出
`DeleteHarness` 并轮询 `GetHarness` 直到 `ResourceNotFoundException`（`DELETE_FAILED` 或 90 秒上限都是
可重试失败）；然后才按安装时的归属删除角色，与当前 `per_agent_execution_roles` 开关无关（预置绝不在
共享角色上），报告失败的 IAM 删除是可重试失败，绝不是被忽略的 `False`。逐步进度（`kb_target`、
`harness`、`role`，含精确资源 ID）记录在任务上；新尝试把已核实完成的步骤作为可跳过项继承（仅在资源 ID
仍与行一致时信任），并把失败或未完成步骤的**身份**——钉住的目标 ID 与网关 ID——以 `pinned` 状态继承，
因此重试针对同一资源重跑该步骤，绝不按名称解析到替换资源。在失败的前任仍持有锁时请求的排队重试会
有界等待（30 秒）锁释放；对仍处于排队状态的任务重复 `DELETE` 会再次启动 worker
（`queued → running` 条件更新只放行一个），因此排队的尝试绝不依赖应用重启。等待中的 worker 会被
合并：启动器在本进程内每个任务最多保留一个存活的 worker 线程（同步的登记表，在 worker 自己的
`finally` 中以及启动失败时清除），因此十二次重复请求只停驻一个等待线程而非十二个；早先的等待者退出后，
后续请求会用新线程再次唤醒同一个排队任务。登记表只限制等待者数量；按 Agent 的内核锁与任务条件更新
仍是独占与归属机制。只有完全核实的拆除才把行标记为 `deleted`。普通 Agent 删除保持尽力而为语义；
预置不使用它。部署任务走
**标准** `generate → package → provision → deploy → register` 管道，并带三项预置专属加固，且在
**任务入口**设防：每个系统预置部署任务——无论新建还是恢复、无论哪些阶段已成功或已跳过——在任何
阶段运行之前都要证明其版本钉住（存在、格式正确、与已存 spec 和当前构建快照一致），**并且** spec 的
`skills` 恰好是该任务 Workspace 的唯一完整期望 URI
`s3://<Workspace 制品桶>/system-skills/<预置名>/<version>-<digest12>/`——旧的纯版本目录、其他桶、
其他预置路径、外来前缀或额外技能源都会连同修复指引一并被拒绝——否则在触碰 AWS 之前以失败任务落地。
读取仍可展示这样的 spec；执行绝不接受它：

- **原子版本钉住**——写入任何内容之前，安装把仓库技能包**一次性**读入不可变的内存快照，校验该
  快照（与成员技能相同的 `validate_bundle`，加版本/名称不变量）并计算哈希；随后
  `{version, digest, files{rel: sha256}}` 与 Agent、Deployment、Job 行**在同一次提交**中落到任务上
  （`create_deployment(payload_extra=…)`），崩溃永远不会留下没有钉住信息的可运行任务。普通 Harness
  跳过的 `package` 阶段在钉住信息缺失或格式错误时故障关闭——不接受任何“遗留”情况——并在已存
  spec、钉住信息与当前构建快照不一致时拒绝；
- **单一字节快照、内容寻址发布、冲突安全**——被校验和哈希的字节就是被上传并回读的字节。发布目录
  按内容寻址：`s3://<artifacts_bucket>/system-skills/<name>/<skill_version>-<digest12>/`
  （快照摘要前 12 位十六进制），已存 spec 的 `skills` URI 精确指向该目录，因此同一版本的两个有效
  快照（例如多一个参考文件）永远不会共享 Harness 加载的目录——落败的写入者无法向胜出者已部署的
  目录添加字节。每个对象都以
  `If-None-Match: *` 创建；412 表示另一写入者抢先，已有字节必须与我们的一致（部分上传后的重启，
  或相同内容的并发重试），否则阶段失败且不覆盖任何内容。清单（`.bundle-manifest.json`，含逐文件
  摘要）最后条件写入；竞争的清单只有完全一致时才被接受。已有清单只在与快照完全匹配时才被信任
  （格式错误或不同 → 失败：已发布版本不可变，同时提升 `skill_version` 与 SKILL.md 的
  `version`）。最后**回读并哈希每个对象**与快照比对：缺失对象以 `If-None-Match: *` 恢复，损坏
  对象只以读取时 `ETag` 的 `If-Match` 替换，仍不一致的前缀则失败。最终校验还会列出**整个**
  发布目录并要求其恰好等于快照文件加清单（外来对象使阶段失败且绝不被删除），重新读取并校验清单
  本身（版本、摘要与逐文件摘要），并把“合法 JSON 但类型错误”的清单当作故障关闭、零写入、带可操作
  指引的冲突——该阶段绝不会对缺失或被改动的 `SKILL.md` 报告“已核验”，也绝不写入发布前缀之外；
- **幂等 AWS 请求**——每次 Harness 创建/更新都发送 `clientToken = lp-<deployment id>`
  （持久化，而非 scratch 状态），在 AWS 调用与台账写入之间崩溃后恢复的任务重放同一请求，不会
  创建第二个 Harness。这适用于所有 Harness Agent，不限于预置；
- **AWS 收到的就是所供给的角色**——deploy 阶段对每个 Harness Agent 都用 provision 阶段的结果
  （或在丢失 scratch 的恢复中用确定性的 `launchpad-agent-<name>-<id8>` 角色名）设置
  `executionRoleArn`；generate 阶段的共享角色占位符不再到达 CreateHarness/UpdateHarness。
  预置另外**故障关闭**：`per_agent_execution_roles=false`，或解析出的角色是共享 Workspace 角色时，
  generate/deploy 在任何 AWS 调用前抛错，状态读取报告 `per_agent_roles_disabled` 条件。

该前缀族与成员可写的 `skills/`（Registry）和 `agent-skills/`（向导暂存）互不相交。

**预置的 Skill 作为独立的 Registry 记录（SE-043）。** 预置 Agent 的 A2A 记录
（`Agent.registry_record_id`）描述的是 *Agent*；它加载的带版本 Skill 另行注册为一条
`AGENT_SKILLS` 记录，使 Registry 列出它、APPROVED 目录的消费者（`GET /api/registry/attachables`、
向导、助手）可以挂载它。记录的 `skillDefinition` 指向**既有的不可变版本目录**——
`path = s3://<bucket>/system-skills/<name>/<version>-<digest12>/`、真实的 `SKILL.md`（`skillMd`）、
技能包的五个文件、`version`，以及 `source = {kind: "system", preset_key, release_version,
release_digest, manifest}`——不会复制到成员可写的 `skills/<name>/` 前缀，也不上传、不删除：
注册唯一的 S3 流量是一次回读，证明已发布目录与快照完全一致（manifest、列表、每个对象的字节——
即 package 阶段的最终核验，去掉修复分支）。版本从**已安装的 spec** 推导并与本构建的快照比对；
若检出是尚未发布的更新修订（或更旧的构建），则拒绝并给出修复/更新的指引
（`409 system_skill.release_mismatch`），而不是注册。归属由服务端自有的台账行——`SystemSkillRecord`
（`system_skill_records`：Workspace、预置 key、registry id、已核验的 record id、已接受但未核验的
`pending_record_id`、client token、持久化的完整 `create_request`、已核验版本与内容摘要，以及作为
高水位的意图版本），每个 Workspace 与预置一行——决定。描述符元数据（`source.kind=system`、预置 key、
S3 路径）可被复制，**绝不**作为归属依据；记录属于平台的唯一证明是我们自己的 `CreateRegistryRecord`
返回了它的 id。当且仅当调用方 Workspace **及其当前 Registry 身份**的映射指向某记录 id（已核验或待核验）
时，该记录受系统保护——另一 Workspace 中或 Workspace 切换后的替代 Registry 中的同 id 记录是普通记录，
无需重新注册。`POST /api/system-agents/{key}/skill-registration`
（管理员，无请求体，与其他预置写入一样固定 Workspace）为**运行中**的预置注册 Skill；部署管道的
`register` 阶段在每次全新安装或修复时于 A2A 记录之后做同样的事（失败会以确切原因使阶段失败——
任务绝不宣称一次 AWS 未确认的注册）。启动与读取都不会注册。写入是幂等且竞争安全的：全新意图下，任何同名 Skill 记录
按定义都是外来的（平台从未创建过）并在持久化任何内容之前被拒绝（`409 system_skill.foreign_record`）；
否则**完整**的创建请求（33–256 位 `[A-Za-z0-9-]` 的 token、名称、版本、含 `imported_at` 的描述符、标签）
在调用前提交到该行，因此 AWS 调用与台账提交之间崩溃后，以同一 token 逐字节重放同一请求、由服务返回同一
id 来恢复；服务不予兑现的重放（幂等窗口已关闭、外来记录）被拒绝，不绑定、不写入。AWS 已返回 id 但回读失败
（如 `GetRegistryRecord` 被拒）的行处于 `accepted` 并带 `pending_record_id`：作为平台所有受保护，
绝不投影为已注册，由下一次尝试核验而无需二次创建。并发注册在按（Workspace，预置）的 `fcntl` 建议锁上
串行化，唯一行在进程间仲裁，因此 N 个竞争调用收敛到一条记录。锁内会**重新读取当前已安装的预置行**，
调用方 Agent 对象固定的版本（版本号*与*摘要）必须与之完全一致，台账中已核验与*意图*版本都不得更新，
且更新前先读取远端记录自身的版本——因此响应丢失的已接受更新（意图已作为高水位提交）由下一次尝试作为
空操作对齐，而持有旧版本的过期 worker 永远不能将其降级（`409 system_skill.stale_release`）。首次注册**提交审核、绝不批准**——
批准是管理员在 Registry 中的显式操作。相同内容的重复注册是空操作，不发出 `UpdateRegistryRecord`，
所以 APPROVED 的记录保持 APPROVED（无请求体修复、重装、重复点击）；更新的版本会更新描述符
（递增 `recordVersion`，如 `1.0.0-skill → 1.1.0-skill`），服务会将其重置为 DRAFT——再次走常规审核；
DEPRECATED（终态）记录会
明确失败而不是被改写（`409 system_skill.record_deprecated`，消息中给出恢复方法）。卸载预置会保留记录、
映射与 S3 版本目录（其他消费者可能挂载它）；重装复用同一记录。**服务边界上的保护**在任何 AWS 客户端或
S3 对象之前生效：控制台 `PUT`（描述*与*内容，内联或暂存替换）、`reimport`、`DELETE` 以及 Skill Lab 的发布
（`update_record`）对所有人拒绝并给出维护提示（`403 registry.system_skill_protected`）；生命周期动作
（`submit`/`approve`/`reject`/`disable`）对成员拒绝、对管理员放行——路由显式传入调用方角色，服务默认
*非管理员*，因此内部调用者无法因遗漏而批准；Skill Lab 的 `publish_job` 先检查来源记录，再进行多文件拆分
（重建 `publish_skill/` 目录、启动拆分器）；保留的 Skill 名称在任何 S3 写入之前拒绝普通注册/导入/
改名导入（`409 registry.name_reserved`；MCP 记录仍可使用该名称）。普通记录的成员可操作生命周期与编辑
保持不变。记录 API 投影携带服务端推导的 `system` 成员（`{managed, preset_key, label, skill_version,
release_digest, path, protected_actions, admin_actions} | null`），控制台据此渲染“系统”标签、隐藏
编辑/重新导入/删除、只为管理员显示生命周期按钮；此类记录的 `?view=edit` 是只读摘要；“在新 Agent 中使用”
保持 APPROVED 门控；`GET /api/system-agents` 向 API 调用方报告 `skill_registration`（台账映射）与
`can_register_skill`。控制台**在 Registry 中**管理该记录：“系统预置”卡片不再有 Skill 记录行、Registry
链接或“注册/核验 SKILL”按钮；记录由每次安装或重新发布的部署 register 阶段创建/前滚，
`POST …/skill-registration` 仍可用于显式的 API 注册。

**受约束的工具面。** Harness 默认向每个会话暴露 `shell` 与 `file_operations`，除非
`allowedTools` 加以限制，因此新增 harness 专用的 `AgentSpec.allowed_tools`（`None` = 既有
Agent 保持 API 默认；每项 1–64 字符，匹配服务模型的 `*|@?name(/tool)?`），映射到请求的
`allowedTools`。新建的托管 Harness（创建向导和架构助手方案）默认不勾选这两个原生工具；勾选后，它在管理员放行之前
不回答控制台以外的人（见[控制台以外的人和能运行命令的智能体](upgrade.zh-CN.md#控制台以外的人和能运行命令的智能体)）。预置发送 `["shell", "file_*", "@aws_knowledge"]`：Harness 沙箱 shell、技能所需的文件工具、
公共 AWS Knowledge MCP 服务器（`https://knowledge-mcp.global.api.aws`，`remote_mcp` 工具，无凭证）。挂载知识库时，部署器追加 `@<知识库网关工具名>`（`@launchpad_kb_gw`）——仅在此时，
且绝不使用 `*`——使提示词点名的检索工具可被调用。`allowedTools` 只约束 LLM 的工具选择；真正的
边界是按 Agent 的执行角色：模型调用、仅限该版本技能前缀的 `s3:GetObject`、遥测——仅文档型预置
别无其他。MCP ToolRef 携带 `auth: "none"`，告知角色推导跳过带认证 MCP 引用才有的工作负载身份与
令牌库语句（普通 Agent 的 MCP 引用不变）。挂载知识库**恰好**增加 Harness 开发指南为 OAuth2 凭证
提供者列出的三条语句（“Execution role policy → OAuth2 credential provider”，2026-09-12 阅读），
以 Workspace 的 `oauth_provider_arn` 实例化到知识库网关的真实提供者：`GetResourceOauth2Token`
作用于 `token-vault/default`、`workload-identity-directory/default` 与
`…/workload-identity/harness_<name>-*`；`GetResourceOauth2Token` 作用于提供者 ARN 本身；
`secretsmanager:GetSecretValue` 作用于 `bedrock-agentcore-identity!default/oauth2/<provider>-*`
（提供者范围的密钥**确实**需要并予以保留）。没有 `GetResourceApiKey`、没有
`GetWorkloadAccessToken*`、没有家族级 `bedrock-agentcore-identity!*` 密钥，也没有直接的
`bedrock:Retrieve` / `AgenticRetrieveStream`——Harness 经网关访问知识库，检索由网关连接器角色执行。
Workspace 没有可限定的提供者时，带知识库的安装被拒绝（`409`，条件 `missing_oauth_provider`）。
普通 Agent 保持历史策略形状。向导在编辑/重新发布时原样回传已存的 `allowed_tools`（`AgentSpecInput`
已定型），控制台重新发布永远不会放宽工具面——注意按服务模型，UpdateHarness 省略 `allowedTools`
会保留线上限制，因此此前的风险是后续重建时丢失台账意图，而非立刻放宽。

**记忆。** `short_term`/`long_term` 标志无法对真实 API 表达“仅短期”：共享 Workspace 记忆带有
长期策略，而 CreateHarness *省略* `memory` 成员意味着 Harness 托管默认值，会创建带
SEMANTIC + SUMMARIZATION 策略的记忆（`HarnessManagedMemoryConfiguration`，其策略列表最少一项）。
因此预置发送 `memory: {"disabled": {}}`——完全没有持久记忆，角色上也没有记忆授权——新会话的需求
基线在结构上独立于此前所有会话。单个运行时会话内的对话保存在 Harness 会话中（服务模型把记忆
描述为*跨*会话持久化上下文）；确认会话内连续性属于待完成的实机冒烟。作为一致性修复，所有无标志
的 Harness spec 现在在创建时也发送显式 `disabled` 变体，与更新路径一致。

**可选知识库。** 安装请求体可以指定既有、已授权的知识库
（`knowledge_bases: [{kb_id, name, description}]`），通过普通 Harness 知识库网关路径挂载。
不会自动创建任何东西，技能也如实声明：没有检索工具时按方法论索引工作，并说明未查阅原文。

**管理员的选择**为模型（`model_id` + `model_source`，默认平台 `DEFAULT_MODEL_ID`）与可选
知识库（以及上文 SE-040 的推理/循环设置）。面板的“安装”发送 `{}`（预置默认值）；之后管理员在共享的
配置页（“配置”）或通过安装 API 请求体修改它们。知识库引用在请求时做形状校验，并在 **provision 阶段核验**（在目标 Workspace
中 `GetKnowledgeBase`：存在、MANAGED、ACTIVE），然后才创建网关目标，否则以可操作的原因使阶段失败。
普通使用绝不会覆盖版本或配置。

**待实机验证。** 以上全部有封闭测试（`tests/test_system_agents.py`）；实机冒烟——在获批的
Workspace 安装、确认 S3 技能在 `allowedTools` 限制下真正加载、AWS Knowledge 工具可用、成员
无法删除/重新发布、重复安装不产生重复——**尚未**执行，预置在此之前不算可运营。若 Harness 的
技能加载工具名不在 `file_*` 之内，请把它加进 `ARCHITECT.allowed_tools`，而不是放宽为 `*`。

### 架构助手（SE-039）——经审阅、幂等的 Harness 提案

**架构助手**（`/create/assistant`，可从“托管 Harness”入口卡片进入，预置运行中时也可从“系统预置”
面板进入）是成员与受保护预置 `aws-agent-solution-architect` 的一次对话，其终点是**一个惰性的、
可审阅的提案，对应一个新的托管 Harness 业务 Agent**。它是创建助手，不是管理机器人：从不编辑或
删除既有 Agent，从不创建知识库、Gateway 或评估器，也从不自行执行任何操作。

**此处支持的范围。** 提案可以命名 Agent、选择模型（`model_id` + `model_source`）、编写系统提示词、
设置记忆开关、迭代与超时控制，并按目录 key 引用 Workspace 中**既有**资源：APPROVED 的 Registry
MCP 记录（`gateway:<name>` / `mcp:<name>`）、APPROVED 的 Registry `AGENT_SKILLS` 记录（S3 技能路径）
与 ACTIVE 的托管知识库。痛点 → 指标 → 黄金测试表、评估器建议、假设与*需手动实现事项*作为**方案
内容**随修订保存并渲染供审阅；控制台标注“此处不会创建”，不会自动配置任何东西。不支持 DOCX/PDF
上传，不导出 Word/draw.io。

**会话模型。** `POST /api/assistant/architect/conversations` 打开一个绑定到 `(workspace, 所有者
principal)` 的会话，并快照 Workspace 目录：与创建向导相同的 Registry attachables + 知识库读取，
**加上**批准将要固定的部署身份——每条 Gateway 记录的实时 Gateway ARN 与出站认证身份（用部署
阶段自己的解析助手得到）、每个技能包的 S3 内容摘要（按 key/ETag/size 排序）、以及 Workspace
前置资源（`memory_arn`、`kb_gateway_id`/`kb_gateway_arn`/`oauth_provider_arn`、
`execution_role_arn`）。**principal** 不可变：注册账号为 `user:<users.id>`，无行的内置管理员为
`config-admin`，登录门关闭时为 `local-operator`。用户名仅用于显示——同名账号删除后重新注册是新的
principal，不会继承任何内容。会话 Cookie 补全了同一边界：自本次变更起为**版本 2**，记录注册账号
不可变的 `users.id`（内置管理员的 Cookie 不含 id——它是自己的 principal），因此已删除账号的 Cookie
不再对任何人生效，也永远不会解析到重新注册了该用户名的账号；版本 1 的 Cookie 被拒绝，即**升级后
所有已登录的成员与管理员都需要重新登录一次**。批准还要求发起请求的 principal、声明时重新解析的
principal 与会话所有者 principal 三者完全一致；principal 为 NULL 的行（principal 之前的台账）对任何人都不可见，绝不
按用户名匹配收养。所有读写在 Workspace 范围之上再按 principal 绑定——其他成员或管理员的请求返回
404——因为粘贴的 Workshop 材料是客户输入，不是共享的 Workspace 资源。预置**禁用**持久记忆，因此助手不依赖服务端
会话连续性：记录存于 `assistant_messages`，每轮铸造一个**新的 64 位十六进制 runtime session id**，
并通过 `InvokeHarness.messages`（`[{role: user|assistant, content: [{text}]}]`）重放有界的记录
窗口。轮次**按轮次号配对**（绝不按插入顺序）：每个重放轮次是成员文本加上有回复时的回复，失败/中断
的轮次以明确的“无回复”标记重放。成员可以**编辑后重试**最新一个失败的轮次（`retry_of_turn`，只接受最新且失败的轮次）：
这次交流仍保留在台账与对话中，并以一条 `turn_retried` 错误行标记，但不会再被重放——让模型无法作答（可能返回空的 `end_turn`）
的消息，不能拖累之后的每一轮。一个**最终**预算（`MAX_REPLAY_CHARS` = 160k 字符，≤ 12 轮）
覆盖前言 + 目录 + 重放轮次 + 当前消息：保留能放下的最新轮次，省略的更早轮次数在前言与 `meta`
事件中披露，当前消息绝不截断——放不下的（或超过 100k 字符 / 300k 字节的）在任何声明之前以
`413 assistant.prompt_too_large` 拒绝。服务端撰写的协议前言（规则 + 目录 key + 此处存在哪些记忆
模式）附在第一条用户消息上；Harness 请求不携带 `systemPrompt` 或 `model` 覆盖（`tools` /
`allowedTools` 覆盖见下文）。任何私有内容都不会写入共享的长期记忆。模型是否忠实遵循重放/协议属于
**待完成的实机冒烟**。

**提案的提交、校验与修订。** 提案在入库时就按成员之后会遇到的全部检查校验：形状、目录引用，以及
`evaluation_plan.draft_plan_errors`——`prepare_plan` 将据此起草的评估计划（对草稿运行 `validate_plan` +
`rule_catalog_errors`，包括平台在种子之外追加的评估器，以及为没有种子场景的黄金测试起草的单轮场景；只豁免成员
对草拟场景应做的审阅）。因此“提案有效、计划无效”不会再在批准之后才暴露。每轮前言都携带**当前存储的提案**——
最新一个带真实内容的修订的原样存储 JSON（`patch_base`；任何状态都可以，无效修订就地修正，已批准的修订在部署后
继续迭代），无效时附带其错误；重放的回复中的提案块替换为一个标记，所以请求里只有一份提案，而不是每条旧回复各一份。
后续修订是一次**修改**：`{base_revision, operations}`，使用 RFC 6902 的 `add` / `remove` / `replace` / `test`
操作（`proposal.apply_patch`，全部成功或全部不生效，`base_revision` 必须是平台给出的基准），应用后按完整提案校验。
提交方式：本轮读回预置已部署的工具（`GetHarness`；`InvokeHarness.tools` 会*替换*已配置的列表），连同
**`submit_proposal` 内联函数**（`app/assistant/submission.py`）一起提供，`allowedTools` 追加 `@submit_proposal`——
2026-09-29 实测：普通名称只匹配内置工具，`@inline_function/<name>` 什么也匹配不到。Harness 在调用处暂停
（`stopReason: tool_use`），`invoke_harness_events` 产出带完整输入的 `handoff`，生产者线程在**同一会话**上以
`toolResult` 回传 Launchpad 自己的结论（`accepted`，或 `rejected` + 错误 + 候选的临时修订号）；模型在回复结束前用
针对该候选的修改纠正被拒的提交（每条回复最多 8 次提交）。候选校验使用与 `record_proposal` 相同的准备资源合并
（`service.effective_raw`），回复进行中不写入任何内容：完整回复的最后一次提交成为本轮的修订（同一文本中的围栏块被
忽略），被中断的回复不存储任何内容。对话记录中的工具行只显示摘要（`proposal <name>` /
`proposal revision (N edits)`），从不显示 JSON。读回失败时本轮不提供该工具，围栏协议——`launchpad-proposal`，
修改则用 `launchpad-proposal-patch`——照常适用；无法应用的修改会成为一个无效的标记修订，原基准保持不变。模型被
要求不向成员提及该工具、补丁或操作；面向成员的文案（包括评估计划的“让助手修复”提示词）保持不变。实测（dev，
2026-09-29）：一次名称无效的提交被拒，经一处修改纠正后，在一条 19 秒的回复中存为有效草稿；随后的提示词修改以
一处修改的修订在 8 秒内完成。

**单轮在途、私有 runtime 会话。** 一轮对话是对会话行的原子条件声明（`active_turn` + 随机
`active_turn_token`，由一个短写事务的第一条语句取得）：并发的第二轮在打开流之前被拒绝为
`409 assistant.turn_in_progress`（在声明处输掉竞争则是流内的同一错误，绝不伪造第二轮）。超过
`TURN_CLAIM_TTL_S`（30 分钟）的声明会被下一次普通轮次请求接管；原持有者的每一次写入（部分回答、
最终回复、释放）都以其 token 为条件，因此声明被回收的 worker 什么也发布不了（其自身流中返回
`assistant.turn_superseded`）。启动时清空全部声明。清理由响应对象（`TurnResponse`）而非垃圾回收
负责：无论正常完成、ASGI 2.0 断连还是 ASGI 2.4 发送失败，都会关闭上游事件流（解除阻塞读取）、
关闭响应体与 `run_turn` 生成器、把部分回答保存为 `interrupted` 轮次并释放声明。每轮的 session id 在数据面
调用*之前*写入用户消息行，因此从 Harness 可能知道它的第一刻起就是私有的。通用入口——控制台
对话、`POST /api/agents/{id}/invoke`、`/v1` 同步与流式——都会调用
`app.assistant.sessions.refuse_assistant_session`，对系统托管 Agent 上的此类 id 返回 `404
chat.session_not_found`；普通 Agent 不产生台账读取。对话会话/历史从不列出助手轮次（不写入
`ChatSession` / `ChatMessage` 行）。**可观测**在其按 Workspace 的缓存之后应用同一 principal
边界：会话与 trace 列表丢弃其他 principal 的助手会话行，会话/trace 详情与按需评估在载荷任何位置
（span 属性、记录、消息事件）提及此类会话时返回 404，所有者仍能看到自己的轮次，普通 Agent 的会话
保持共享（`app.assistant.sessions.PrivateSessions`）。流在回复完成前出错或被客户端关闭时，保存
部分回答与一条 `error` 行（`interrupted …`），绝不从不完整输出派生提案，释放声明并关闭上游事件流
（关闭传输不代表服务端计算已停止）。

**惰性提案。** 普通模型轮次结束后，回复被扫描是否恰有一个标记为 `launchpad-proposal` 的围栏块
（`app/assistant/proposal.py`）。该块不受信任：所有助手写请求先在入口受限（`AssistantBodyCap`，纯 ASGI 中间件，无论 Content-Length
如何声明，实际接收超过 512 000 字节即返回 `413 assistant.request_too_large`；未知的外层请求成员
被拒绝而非忽略），然后一个序列化 UTF-8 **字节上限**（64 000 字节）在校验之前、存储之前同样适用于
模型块与成员编辑——并再次适用于实际存储与哈希的**规范化**内容（填入默认值后），因此绝不会保留
超限的数据块（超限的成员编辑为 `413 assistant.proposal_too_large`；
超限的模型块成为仅保留标记的 `invalid` 修订）；`ProposalContent` 是带 `extra="forbid"` 与逐字段/
逐项上限的 Pydantic 白名单——`env`、`code`、`requirements`、`allowed_tools`、`protocol`、
`filesystem`、`network`、URL、ARN、S3 前缀或角色都无法通过。未指定模型的提案使用
`PROPOSAL_DEFAULT_MODEL_ID`（`global.openai.gpt-6.1-sol`，与新建 Agent 向导的默认值一致；审批后
创建的总是托管 Harness，因此默认非 Claude 模型是安全的），而不是 `AgentSpec` 为存量 spec 提供的回退值。
`memory` 为 `"disabled"` 或
`"workspace"`——Harness API 唯一能强制执行的两种状态（`{"disabled": {}}`，或 Workspace 既有的共享
AgentCore Memory 及其全部策略）；“仅短期”的退出无法表达，也不提供。引用按会话的目录快照校验
**并包含前置条件**：Gateway 工具需要已解析的 Gateway ARN + 出站认证身份，技能需要可读的包内容，
挂载知识库需要 Workspace **既有**且就绪的知识库 Gateway + OAuth 提供方（在没有 Gateway 的地方挂载
知识库属于手动工作——本流程绝不创建 Gateway），`workspace` 记忆需要共享的 `memory_arn`；预置
保留名与 `launchpad-`/`harness-`/`system-` 前缀被拒绝。快照还列出种子可以按 `kind: existing` 采用的
**现成评估器**——AWS 内置（静态列表）加上账户中 ACTIVE 的 `ThirdParty.*` 评估器（一次只读
`ListEvaluators`；自定义评估器不在其列；列举失败时退化为仅内置并附警告）——不在列表中的 `existing`
id 是引用错误。协议把这份列表定为首选（内置 / 第三方 → 逐场景 `assertions` → 只有二者都无法打分时才
自定义 judge 或代码规则），并要求**极简的第一版 `system_prompt`**（不超过 50 个字，只写 Agent 是谁、做什么；红线、
升级触发、语气和工具用法放在黄金测试、评估器和 `requirements_baseline` 里）：提示词之后通过 Evaluation → Optimization 循环迭代，而不是一开始就写全。
`to_agent_spec` 是映射到 `AgentSpec` 的
唯一路径，`resource_bindings` 是映射到**已审阅部署身份**的唯一路径：spec 加上每个资源的 Gateway
ARN/名称/记录与出站认证身份（提供方 ARN、授权类型、scope——绝非凭据值）、技能记录 ID + S3 路径 +
内容摘要、知识库 Gateway 前置资源、记忆模式 + ARN。每次模型输出（以及成员通过 `PUT …/proposal`
的每次编辑）都成为一个新**修订**（`assistant_proposals`），其编号来自会话的 `revision_seq`，在
写入该行的同一个短写事务中递增（`(conversation_id, revision)` 唯一索引），因此并发写入者绝不
共享编号：有效为 `draft`（带绑定），否则为 `invalid`（原样保留并附错误，可见但永不可执行）；更早的
草稿变为 `superseded`。`content_hash` 同时覆盖内容**与**绑定，因此批准所指即所渲染的内容。提示词
或回复中的“approved”之类文字不改变任何事：一轮对话只在记录与提案表中创建行，别无其他。

**上线障碍鱼骨图（Agent-DLC DEFINE）。** 预置的技能包携带 Agent-DLC 五维鱼骨图方法论
（`references/fishbone-methodology.md`：认知 / 质量 / 责任 / 成本 / 性能 + 其他，一次一问、业务语言、
每条便签读回确认、每个维度都要问到——客户未提及时给出基于本场景的建议障碍供其确认、改写或删除、方案进 parking lot、
未经客户确认绝不记为已确认）。其产物是提案块中一个可选、有界的
`fishbone` 成员——元数据（客户、日期、场景、`internal|b2b|b2c`）、各维度覆盖状态
（`confirmed|explored_empty|unresolved`）、障碍（`sticky_text`、证据、脱敏原话、`confirmed`、`selected`）
与 parking lot——与契约其余部分一样做跨字段校验（恰好六个维度、每维度最多 3 条 selected、selected ⇒ confirmed、
覆盖状态与便签一致、`unresolved` 维度不得为空——须携带未确认的建议障碍，图上以虚线「待确认」便签呈现——且至少一条已确认障碍；
违反即为 *invalid* 修订），缺省时不写入存储内容，旧修订的哈希不变。它是惰性的：
控制台在「提案」面板中把它渲染为 SVG 鱼骨图（`FishboneDiagram`，自包含标记，提供下载 SVG / JSON；JSON 与该
skill 的 `fishbone-data.json` 同构），成员编辑原样携带它，AWS 侧不读取它。不依赖 draw.io 模板。

**清除会话即清除它创建的一切。** 历史会话面板的「清除」（`GET …/footprint` → 二次确认 →
`DELETE …/conversations/{id}`，`app/assistant/purge.py`）从不只删对话记录：footprint 列出每个由批准部署的
Agent、**在这些 Agent 上运行的金丝雀与实验**（含每个金丝雀拥有的 A/B 测试、在线评估、专属网关与命名端点）、
每次评估资产操作及其仍存活的云端资源、这些操作创建的本地 Dataset，以及阻塞项（正在流式的轮次或 Skill 导入、排队 /
运行 / 清理中的操作、进行中的部署任务、仍在执行动作的金丝雀或实验）和最近一次清除尝试（`purge`）。只有对话记录的
会话直接删除；其余情况成为**持久化清除任务**（`purge_assistant_conversation`，`202 {job_id}`，通过
`GET /api/jobs/{id}` 轮询，启动时由 `resume_pending_jobs` 恢复），由 `assistant_conversations.purge_job_id`
认领。任务钉住归属证据（Agent / 金丝雀 / 实验 / Dataset id），按依赖顺序复用已有的单资源路径，每步之前做围栏校验，
并以 **AWS 回读**而非删除响应确认完成：每个金丝雀在自身 `running_action` 认领下执行 `act_cleanup`，再有界等待
`remaining_resources` 回读确认 A/B 测试、在线评估配置、网关与两个命名端点均已不存在（命名端点存在时
`DeleteHarness` 返回 `ConflictException`——issue #246；状态已为 `cleaned` 的金丝雀同样回读）；每个实验执行
`act_cleanup`；对每次操作执行带围栏的 `cleanup_operation`；删除本地 Dataset 行（成员手动同步到 AWS 的副本保留）；
对每个 Agent 执行按方式的资源删除（若其 Harness 上存在不属于本会话金丝雀的命名端点，则事先拒绝），有界等待
`GetHarness` / `GetAgentRuntime` 返回不存在后再删除其专属执行角色、部署时登记的 A2A Registry 记录（删除并回读确认；若该记录 id
已指向其他记录则保留）与账本；删除金丝雀保留的候选包；最后才删账本行。
`skipped` 的清理结果、等待结束仍为 `DELETING` 的资源、`DELETE_FAILED`、冲突、不属于本会话的依赖或拒绝，都会使任务以
`failed` 结束并给出可操作的 `payload.blocker`——会话及其证据保留，再次「清除」会新建任务并继承清单、已确认的检查点与
已受理的删除请求。任务进行期间，会话的所有写入返回 `409 assistant.conversation_clearing`，其 Agent 拒绝金丝雀 /
实验 / 重新发布 / 转换 / 删除（`409 assistant.agent_clearing`）。按所有者绑定；成员可以清除只有对话记录的会话，
涉及云端资产时还需要 `perm:agents.deploy`，涉及 Agent 时还需要 `perm:agents.delete`
（`403 auth.permission_required`；footprint 返回 `required_permissions` 与调用者的 `can_clear`）——与单独的
清理 / 删除 Agent 路由同一门槛。已记录的评估运行与金丝雀 / 实验记录保留。

**批准——唯一的执行者。** `POST …/proposal/approve`（`perm:agents.deploy`，与 `POST /api/agents`
同一权限，处理器内再次断言）指定 `{revision, content_hash}`。首先解析**请求的确切修订**：已批准的
修订返回其已记录结果（`200 started:false`），即使已有更新的修订——这就是幂等重试；哈希不匹配或
修订不存在为 `409 assistant.proposal_stale`；`invalid`/`rejected`/`superseded` 为
`409 assistant.proposal_not_approvable`。快照预检（权限、就绪）之后是任何锁之外的**实时**读取：
重新拉取目录、重新校验内容（资源移除或前置条件丢失时 `409 assistant.proposal_invalid`）并重新
计算 `resource_bindings`——必须与已存绑定逐字节相等（`409 assistant.bindings_changed`，
`detail.changed[]` 列出漂移部分：key 解析到了另一个 URL、另一个 Gateway 认证身份、同一 S3 前缀下
被覆写的技能字节、另一个记忆或知识库 Gateway）。随后是**一个短写事务**，其第一条语句取得会话的
写锁：调用者的账号、部署权限与 Workspace 授权**从数据库重新解析**（`resolve_identity` +
`_authorize`），Workspace 就绪重新读取——目录读取期间发生的撤销会被遵守（`401/403`，不写入任何
内容）；重新读取修订（期间已批准 → 返回其结果；已变化 → stale）；Agent 名称通过 `agent_name_claims`
（唯一 `claim_key`）**原子声明**，与 `POST /api/agents` 及 `…/convert` 使用同一预留，因此助手批准
与普通创建或另一会话的批准竞争时恰好产生一个 Agent 与一个 `409 agent.name_exists`（早于该表的
既有 Agent 仍由持有者查询捕获，绝不重复或删除）；条件更新 `UPDATE … WHERE status='draft'` 写入
`approved`、批准人与时间；普通 `Agent` 行（`owner` = 批准人，无 `system_key`）以及——通过
`create_deployment(commit=False, payload_extra={"assistant": {conversation_id, proposal_id,
revision, approved_by, content, bindings}})`——`Deployment` 与 `deploy_agent` `Job` 被 flush，
其 ID **在同一次提交中写到提案上**（不存在可能失败的提交后记账）。事务内的拒绝或 `IntegrityError`
会整体回滚并重新读取修订：*同一*修订的竞争批准胜出 → 落败方返回胜出方的结果，绝不是名称冲突。
只有声明胜出方启动任务线程（`202 started:true`）；对仍为 `queued` 且无活跃 worker 的任务，重复
批准会**重新唤醒**它（`start_deploy_async` 在本进程内每个任务合并为一个活跃 worker，因此重试
绝不会把管道跑两次），`resume_pending_jobs` 在启动时接起排队任务。失败的部署保持在其原始任务上；
助手从不重启它，新提案必须使用仍然空闲的名称。会话有界（200 轮、50 个修订 →
`409 assistant.conversation_full`）。

**固定执行。** 部署任务运行常规管道，但助手任务把已审阅的 `{content, bindings}` 带入各阶段
（`scratch.assistant_pin`），Harness 请求**由固定绑定构建**而不再重新解析：Gateway ARN 与出站认证
身份、记忆 ARN（或显式的 `disabled` 退出）、知识库 Gateway 都按批准时的 `bindings.resources`
原样使用。三道失败关闭的检查守护写入：任务入口（`assert_job_bindings_pinned`：存储 spec = 固定
spec、内容仍有效、实时绑定 = 固定绑定、知识库 Gateway 未变）、`generate` 阶段、以及 `CreateHarness`
之前的最后一刻（`_verify_pinned_resources`：实时 Gateway 解析仍等于固定 ARN/认证，S3 技能包的内容
摘要仍等于审阅值——同一前缀下被改写的技能字节会被拒绝而非部署）。知识库挂载使用
`kb_gateway.lookup_existing_kb_gateway`——Workspace **既有**的 Gateway 必须 READY 且 ARN 与审阅
一致；缺失、未就绪或漂移都是可操作的失败。这条路径绝不调用“列出并创建”助手（在该既有 Gateway 上
配置按 Agent 的检索目标是允许的挂载操作）。任务资格是持久的：启动以一次条件更新把 `queued → running`，
只有启动恢复可接管死进程遗留的 `running` 任务，终态任务不可再运行——陈旧的批准重试重新唤醒它时
什么也不会发生。

**精确执行与收尾（第三轮评审）。** 各阶段**消费**固定值而不重新解析：Harness 请求携带已审阅的
Gateway ARN 与出站认证身份、已审阅的记忆 ARN（或显式 `disabled`）以及已审阅的知识库 Gateway。
**技能从不可变副本部署，绝不从可变源部署**：审阅时目录快照的是 *Harness 实际加载的目录*（旧式
`…/SKILL.md` 源规范化为其父目录，因此每个同级对象都计入）并对每个对象的真实字节做哈希
（`source_prefix`、`content_digest`、`object_count`、`total_bytes`）；获批的 `package` 阶段重新
读取这些字节，若已与审阅摘要不符则拒绝，否则将其作为内容寻址副本发布到 Workspace 自己的 artifacts
bucket（`assistant-skills/<digest16>/…`，条件写入 `If-None-Match: *`，已存在对象必须字节相同，
不删除任何内容），并把 Agent 的 spec、任务 pin（`skill_copies`）与请求切换到副本 URI，在
`CreateHarness` 之前再次对其哈希。知识库挂载在任何 IAM/目标写入之前核验 Workspace **既有**
（绝不列举后创建）的 Gateway 为 READY 且仍具有已审阅的 ID、ARN、URL、入站认证类型与配置
（`lookup_existing_kb_gateway`）。批准的每个“胜出方”响应——目录读取之前、之后（包括目录读取本身
因实时 Registry 错误失败时；无胜出方则 `502 assistant.catalog_unavailable`）以及事务内——都先重新
校验调用者（当前会话、权限、授权、就绪，以及与会话所有者的不可变 principal 相等）；授权与归属错误
绝不会被转换为成功。持有者仍是本进程活跃请求的轮次无论多旧都不会被接管（`_LIVE_TURNS`）；TTL
接管只针对死进程的孤儿，且一轮对话的每次写入（用户、工具、回复、提案）都以声明令牌围栏。持久声明与本地
活跃发布在注册表锁下作为一次获取完成（不存在可观察的“已声明但尚未活跃”窗口）；第一条用户行与数据面
调用同样以当前所有权围栏；一轮对话的每条退出路径——完成、早期错误、声明丢失——都会关闭上游流并
有界地等待生产者线程结束。知识库挂载对已审阅 Gateway 身份/就绪的完整检查在创建执行角色或任何目标
之前运行。上游事件流
由生产者线程消费，响应生成器最多等待一个心跳（SSE keep-alive），因此客户端断开（ASGI 2.0 或 ASGI
2.4 发送失败）在一秒内被观察到，立即关闭上游——解除阻塞中的读取——随后由响应对象收尾。可观测保留
**每条**内容事件的 `session.id`（记录属性或嵌套的 `resource.attributes`，按 span 合并为
`meta.session_ids`），因此仅由内容事件提及的私有会话在缓存前后都保持隐藏。

**控制台。** 页面（`pages/CreateAgentAssistant.tsx`）显示带流式输出的记录（原始提案块被替换为
指向面板的提示）、含 Workspace 记忆/知识库 Gateway 能力的目录摘要、提案（字段、**精确绑定**含
Gateway 认证身份与技能内容摘要、提示词、方案内容）、内嵌的类型化编辑器（工具/技能/知识库从目录中
选择，记忆仅 `disabled`/`workspace` 且后者仅在 Workspace 有共享记忆时可选）、“取消提案”、
“批准并部署”以及部署结果。陈旧性由**操作代数**处理：每次会话选择、Workspace 切换与卸载都会递增，
所有加载、流、重载与任务轮询在代数已前进时丢弃结果——会话 A 的慢加载绝不覆盖更新的选择 B，A 的
待完成轮次或批准重载绝不把 A 拉回来，清理后才返回的任务轮询既不写入也不重新调度。加载回调通过
ref 读取 `t`，因此切换语言只重新渲染而不重跑挂载效果（草稿、编辑与流式回复均得以保留）。批准
确认框**固定**在打开时的会话/修订/哈希/名称并提交恰好这些；最新修订或哈希一旦变化它就自行关闭
（后端的 stale 拒绝仍是边界）。显示的结果属于最新修订（若其已批准），否则属于最近一次批准的修订；
更早的批准带修订号、Agent 与任务状态单独列出。原始 SSE fetch 在 401 时与类型化客户端一样派发
控制台的未授权事件。它处理预置未运行状态（管理员 → 系统预置；成员 → 联系管理员）、缺少权限状态
（批准按钮禁用并说明原因）、对话中途的 401/403，并在切换 Workspace 时丢弃草稿（路由子树重挂载；
会话在服务端按 Workspace 隔离）。中英双语。

**仍需实机检查。** `tests/test_assistant.py` 为封闭测试。尚未执行：真实的预置对话与有依据的
AWS 回答、有效的模型生成提案、授权批准创建测试 Harness、回读并清理测试所属资源。仅凭
`make verify` 不能证明模型遵循协议。

### 评估资产计划（SE-047）——从黄金测试到经审阅的资产创建

提案中的 `golden_tests` / `evaluator_recommendations` 仍是惰性的方案内容。SE-047 在同一对话上增加一份
**独立、私有、带版本的类型化计划**，以及一次**受 `perm:agents.deploy` 控制、幂等的资产创建**。Agent 提案、它的批准和已部署的
Agent 从不被触碰；批准 Agent 不等于授权创建云端评估资源。

- **四件事刻意分开**：准备 / 编辑计划（成员，仅账本写入）；创建资产（`perm:agents.deploy` 且为对话所有者，精确计划版本 +
  哈希，需确认披露）→ 本地 Launchpad Dataset、AgentCore 评估器，以及代码规则对应的一个 Lambda（含独立角色 /
  日志组 / 资源策略 / 对执行角色的附加授权）；把 Dataset 同步到 AWS（既有的独立操作）；运行评估（既有的独立、
  计费操作）。创建过程绝不部署、不运行评估、不同步 Dataset、不启用在线评估、不调用模型。
- **类型化计划**（`backend/app/assistant/evaluation_plan.py`）绑定提案版本与内容哈希：`scenarios[]`（每个黄金
  测试一个标准 predefined 条目——**单个运行时 session**，轮次按顺序回放，带 `review_required` 标记）、
  `evaluators[]`（**只允许 AgentCore 评估器**：`existing` / `judge` / `derived` / `code`（仅声明式规则））、
  `recommendations[]`（每条建议恰好一次：已映射 / 未解决 / 已拒绝）与 `blocked_golden_tests[]`。AgentCore
  Evaluations 无法在单个 session 的 trace 上打分的黄金测试（跨用户的记忆隔离、跨 session 的新鲜度、专家签核、
  指标基线、外部控制）会**连同原因一起被阻止**（提案的 `evaluation_plan.blocked_golden_tests` 可以直接这样做），
  并保留为 `manual_tasks`——绝不会变成场景、评估器条目或本地计算的检查。早期的 `scenarios[].execution` 流程
  （早期本地 runner 的元数据）以及 `orchestration` / `manual_review` / `metric_baseline` /
  `external_control` 类型在计划版本与提案种子中都会被拒绝，并给出可操作的提示。校验还会拒绝：未成为场景也未阻止的
  黄金测试、仍需评审的场景、与级别不匹配的评审占位符、超过 10 个 AWS 评估器、TOOL_CALL 代码评估器、任何 ARN /
  Lambda 名称 / 代码 / 正则。
- **一个计划最多应用十个评估器**。`StartBatchEvaluation` 每批最多接受十个评估器（服务限制，`MAX_BATCH_EVALUATORS`），
  而数据集运行把计划的全部评估器——现成的与新建的——放进同一批，所以计划及其提案种子拒绝第十一个
  （`MAX_RUN_EVALUATORS`），运行路由在**任何重放之前**就以 `422 run.too_many_evaluators` 拒绝过长的选择，助手的
  NEXT STEPS 面板对超限的旧操作禁用一键启动并指向「新建运行」取消勾选。协议要求模型只挑对这个 Agent 有意义的内置
  评估器，而不是全部列上。
- **评估器选择只能是全局的；按黄金测试的子集映射会被拒绝而不是假装实现**。批量运行把同一评估器列表应用到每个
  session，参考输入也不会选择评估器，因此映射到黄金测试子集的云端 / 现有评估器在校验时被拒绝（可操作：`golden_test_ids: []`
  = 全部，或阻止它无法覆盖的黄金测试）。读取参考的全局评估器要求**每个**场景（TRACE 级别还要求每一轮）都携带该参考。
  Dataset 条目保留经审阅的黄金测试事实、计划键 → 类型 / 门禁 /
  **已解析的评估器 id** 映射与 `applies`，绝不包含对话记录。读取参考的托管代码评估器在缺少参考的批量范围
  （`run.judge_needs_ground_truth`）、可观测页面“立即评分”（`observability.evaluator_needs_ground_truth`，在任何 Evaluate
  调用之前）与在线评估中都被拒绝。运行前检查读不到所选自定义评估器时，其需求视为**未知**而非已验证：返回
  `422 run.evaluator_unverifiable`（不存在则 `run.evaluator_not_found`），不写运行行、不入队、不读遥测、不调用 agent；
  模拟人设条目（`actor_profile`）没有预定义轮次，产生一个显式的 `<scenario>/simulated turns` 目标，读取
  `{expected_response}` 的 TRACE 评估器被拒绝，而已知的 session 级 `assertions` 仍然有效。绑定*现有*评估器引用时，
  其配置按**已安装的**控制面模型逐成员校验（`RatingScale` / `EvaluatorModelConfig` / `CodeBasedEvaluatorConfig`
  联合体恰好一个非空分支、每个评分项的 `definition` / `value` / `label`、两个模型分支都必须有 `modelId`、Lambda ARN 模式与
  1–300 秒超时、任意层级的未知成员均拒绝）；本平台在**同一工作区**创建的代码评估器按其所属计划的规则解析需求
  （`source: managed`），而非标为“外部未知”。
- **草稿从不把散文变成模型没有明确写出的场景**。提案可携带可选的结构化 `evaluation_plan` 种子（类型化的单 session
  场景 / AgentCore 评估器 / `recommendation_keys` / `blocked_golden_tests`（模型自己声明 AgentCore 评估器无法打分
  的黄金测试及其原因），先校验形状，畸形种子成为*无效*修订而非 500；没有种子的修订序列化与以前完全一致）。种子里
  的场景与阻止项按原样采用；其他黄金测试草拟为单轮场景并标记 `review_required`，由成员确认、改写或阻止。面向模型的
  协议禁止把多 actor / 多 session 流程、runner 计算的检查、人工评审、指标基线或外部控制作为场景或评估器写入种子——
  它们进入 `blocked_golden_tests` 与 `manual_tasks`。种子与计划共用**同一套路由规则**（`_routing_errors`：
  `golden_test_ids` 必须全局、参考驱动的评估器要求每个场景都带参考），因此只针对部分黄金测试的评估器会在提案阶段
  就让修订*无效*，而不是等到批准、部署之后创建资产时才暴露。被拒的模型提案块还会在对话记录里留下一条
  `proposal_rejected` 的 `error` 行，`compose_messages` 在下一轮把它作为成员一侧的内容回放给模型——成员只需说
  “请修正”，无需转述错误；技能包同时携带 `references/proposal-self-check.md`，逐条镜像契约规则，模型在首次提交
  前逐项核对（回复内校验见“提案的提交、校验与修订”）。唯一草拟的评审器
  是 SESSION 级别，通过 `{assertions}` 参考对**各自场景**的断言评分，没有混合黄金测试的全局评分标准，并标记
  `draft: true`。
- **代码评估器 = 一个经审阅的静态 stdlib Lambda + 数据**（`app/assistant/lambda_runtime/handler.py`）。证据按
  已安装 SDK 的 ADOT / Strands 线上表示解析：`body.output` / `gen_ai.choice` 是当前轮输出，`body.input` /
  `gen_ai.assistant.message` 是历史，从不当作输出；取最终模型轮的全部文本片段拼接；`tool_use` 结束 = 不完整，
  长度 / 内容过滤结束 = 截断，无输出 = 无证据；工具调用按 span id 去重、无名即未知、顺序不明即报错；嵌套在工具 span 之下的 MCP 客户端 `tools/call` span（`mcp.method.name`）是该调用的传输记录而非第二次调用；登录态对话的 remote_mcp 前缀 `launchpad_gw_user_` 会被去除，使规则在两条调用路径上都匹配目录中的 Gateway 名称；参考输入
  必须属于本 session 且不冲突。任何违反都返回错误信封，绝不 PASS。
- **持久化、带围栏的创建**：批准是一次原子声明（计划行仍为 draft、同哈希、最新版本的条件更新，与插入操作及
  **钉住的 Workspace 身份**（账号、Region、AssumeRole、执行角色 ARN/RoleId——仅接受带 `launchpad:managed` 标签
  的角色）同一事务；调用者在事务内重新解析，必须仍持有 `agents.deploy` 且拥有该对话）。每个操作一把主机本地 `flock` +
  数据库租约令牌；每次云端写入之前重新读取令牌、重新检查批准者、比对 Workspace 身份，任何变化即停止。快速重启
  立即恢复，活跃 worker 绝不被抢占。`PublishVersion` 依据 `ListVersionsByFunction` 对账（恰好一个已发布版本
  携带摘要）；对执行角色的授权仅限**已发布版本 ARN**，绝不含 `$LATEST`；所有回读（评估器 id / 名称 / 级别 /
  配置、Lambda 角色 / 版本 / 摘要 / 运行时 / 处理器 / 超时 / 内存 / 预留并发）必须精确一致。
- **所有权只来自服务返回给本操作的身份，而非内容**：每次创建调用前都持久化派发记录（intent / request / 评估器的
  逐次 `create_history`），服务应答的身份在任何后续写入之前立即持久化：CreateRole 的 RoleId / ARN、CreateLogGroup 后
  立刻读取的 creationTime / ARN（该 API 不返回身份）、CreateFunction 返回的 FunctionArn / RevisionId（先逐字段校验
  应答）、CreateEvaluator 的 evaluatorId / ARN。随机来源 nonce（角色描述与标签、日志组标签、包内 `provenance.json`
  → 摘要）只是评审线索：它可被复制，因此响应丢失或在验收检查点之前崩溃后，同名资源记为 **`unknown`**——不接管、
  不写入、不删除、保留依赖；创建时即冲突的资源是**外部冲突**（`conflict`，不接管、不删除）。带有已派发创建的
  `pending` / `blocked` 显示状态是可能存在的效果，清理必须计入。发布前 worker 要求 `$LATEST` 仍等于 CreateFunction
  返回的身份（含 RevisionId），并把该 RevisionId 作为 PublishVersion 的前置条件；每次自身写入（发布、预留并发）之后
  在其余批准字段仍相等时刻意重新固定 RevisionId，替换品在任何发布 / 并发 / 权限写入之前被拒绝。评估器重放服务自身的
  `clientToken`。AgentCore 评估器名称在账号 + 区域内唯一，而同一会话的第二份计划会再次带上提案中的名称，因此**准备**平台草稿时，凡名称已被占用（workspace 内某次资产操作已创建或可能已创建，或出现在 `ListEvaluators` 中）的评审 / 派生 / 代码评估器都改名为 `<name>_r<提案修订号>`（再冲突则 `_2` 等，≤ 48 字符）并附说明；**批准**时计划若仍使用已占用的名称，则在任何写入之前以 `409 assistant.evaluation_plan_name_taken` 拒绝。回读漂移同样记为冲突，从不修复。
- **清理**在同一锁 / 租约 / 重新授权 / 身份检查下按依赖顺序进行，每次变更前重新围栏，每次生效后持久化检查点；响应
  丢失的创建**绝不事后认领或删除**：nonce 写在角色描述 / 标签、日志组标签或可下载的包摘要中，都是可复制的内容而非
  归属证明，只要同名资源存在就记为显式 `unknown`（worker 与清理一致；操作员评审后重试，重试只重新评估、不认领），
  其依赖保持 `blocked` / `retained`，操作永不 `cleaned`；创建时即冲突（无响应丢失）的外部资源仍为 `conflict`、不阻止
  `cleaned`。CreateEvaluator 响应丢失时，即便 ListEvaluators 未列出该名称也保持 `unknown`（可见性不能证明创建未发生；
  记录名称、clientToken 与候选 id），由 worker 重试回放幂等 token 恢复归属，清理绝不创建；明确的 4xx 拒绝记为未创建。
  DeleteEvaluator 只有在回读 NotFound 后才算完成（否则 `delete_pending`）：先删除 id / 名称 / 级别 / 配置 / ARN 仍
  一致的自有评估器（已改动的保留为可评审的冲突；被在线配置锁定的记为删除失败）；附加授权 / 函数 / 日志组 /
  角色**仅在没有任何自有评估器残留**且创建 / 回读成功时记录的身份快照完全一致时删除（角色的 RoleId / ARN /
  信任策略 / 内联策略；日志组的 creationTime / ARN / 保留期；函数的已发布版本**与**未限定的 `$LATEST`（含 RevisionId）、
  版本集合与别名集合——两份清单均按真实 `Marker` / `NextMarker` 分页读到结构有效的终止页且受页数预算约束，预算耗尽、
  重复 / 不可用的标记、缺少 `Versions` / `Aliases` 列表的页或畸形条目都是*不完整*清单（绝非空清单），使创建失败并拒绝
  清理；无 id 且无已记录拒绝的旧格式评估器请求会在下一次派发记录之前迁移为持久的 `legacy-uncertain` 条目，之后的拒绝
  无法抹去它）；缺少已发布版本不等于函数不存在；整函数删除须经有界的未限定 GetFunction NotFound 确认后才触碰
  日志组与角色（否则 `delete_pending` 并保留依赖，下次清理重新校验并重发删除）；快照不完整视为需评审的 `conflict`；
  否则标记 `retained` / `conflict`。删除 API 无前置条件 token，检查到删除之间存在一次调用宽度的窗口。本地 Dataset 保留，
  外部资源不触碰；只有当没有任何自有资源残留时才记录 `cleaned`。普通的 `DELETE /api/eval/evaluators/{id}` 拒绝
  由操作拥有的评估器（`409 evaluator.managed_by_operation`）。
- **隐私**：计划与操作仅对对话的不可变主体可见（其他主体 / Workspace → 404，管理员也一样）。创建前的披露说明：
  计划中**选定**的输入、预期回复、断言与评分标准会对 Workspace 全体成员在 评估 → Datasets / Evaluators 中可见，
  对话记录不会。"已创建"仅表示已注册——不代表通过、儿童安全或可用于生产。
- **首次初始化会改变 RevisionId：只审阅，不自动重钉（SE-049）**：`CreateFunction` 在函数仍在配置时即返回
  （`State = Pending` / `StateReasonCode = Creating`），Lambda 文档把 `RevisionId` 定义为最近一次*更新*的修订而非
  不变身份：函数变为 `Active` 后 `$LATEST` 可能带新的 RevisionId，其余字段（含 `LastModified`）不变。worker 因此在
  接受时把**允许列表内的原始 CreateFunction 响应不可变地**保存在意图上（`create_response`：初始 RevisionId、
  State / StateReasonCode、LastModified、已批准配置、请求 ID；旁边是 `initial_revision_id`），等待
  `State = Active` **且** `LastUpdateStatus = Successful`（有界；`InProgress` / `Failed` / 缺失状态不能发布，是普通的可
  重试失败），RevisionId 未变时记录 `settled_revision_id`；当自有、已接受、从未发布的创建**仅** RevisionId 变化时，
  证据齐全即**凭证据结算**（`initialization_transition_evidence`：接受的响应为 `Pending`、`$LATEST` 为 `Active` /
  `Successful`、`LastModified` 与响应逐字节相同、除 RevisionId 外的每个身份字段和每个可选配置成员均未变），在任何写入前
  追加一条 `revision_history` 记录（`initial_activation_settled`、from → to、证据）与 `lambda_function:settled` 事件；
  任何 `UpdateFunctionCode` / `UpdateFunctionConfiguration` 都会改变 `LastModified`，所以「LastModified 不变」正是区分
  服务自身状态转换与函数被替换的依据。Lambda 对**每个**新函数都会在这次转换上更换 RevisionId，没有这条规则每个代码
  评估器都要人工复核。证据不足时（SE-049 之前没有生命周期快照的旧记录、`LastModified` 变了、某成员变了）仍记为
  `conflict` 并标记 `review.kind = initial_revision_changed`（附观察到的 RevisionId / LastModified），不做任何自动重钉：
  相同摘要与角色只是可下载的内容。显式重试只重新尝试两类冲突——这种可结算的 Lambda 漂移和只读的 `existing` 绑定——
  其余冲突保持不变。**经审阅的恢复**
  （`POST …/operations/{id}/lambda-revision-review`，`perm:agents.deploy` **且**所有者，精确的计划哈希、期望的初始与当前 RevisionId、
  CloudTrail 事件 ID 与原因）通过 Workspace 客户端漏斗在服务端读取指定的 `CreateFunction20150331` 事件（按 `EventId`
  调用 `LookupEvents`；必须恰好一条格式正确的记录，最终一致的历史失败关闭），要求它就是本操作的成功创建（来源、账号、
  区域、请求字段、响应中的 FunctionArn / 初始 RevisionId / CodeSha256 / `Pending` / `Creating` / `lastModified`，SE-049
  之后接受的创建还须与持久化响应一致），再要求当前 `$LATEST` 等于该响应加上仅有的生命周期变化（Active / Successful、恰为
  期望的当前 RevisionId、同一 LastModified、所有已批准字段与全部可选安全相关成员在统一折叠 SDK 与 CloudTrail 大小写后
  一致），`$LATEST` 为唯一版本、无别名、无资源策略、无预留并发，且记录的角色 / 日志组身份未变。资格先在账本上判定：
  操作为 partial / failed、身份已钉住、Lambda 意图是**仅**因发布前 RevisionId 漂移而阻塞的自有已接受创建（丢失的创建是
  `unknown`，永不可审阅；已发布版本、发布意图或已重钉基线属于普通漂移），且无其他无关的未决结果。写入在主机锁下进行，
  调用者在锁内重新解析、审批人与钉住的 Workspace 重新校验，并以一次条件 UPDATE（仍为 partial / failed、未被认领、
  同一哈希）完成：向 `reviews[]` 追加**只增不改**的审阅条目（审阅人、原因、事件 ID / 时间 / 请求 ID、核验字段、新旧快照、
  计划绑定 —— 从不含 CloudTrail 主体或令牌），`revision_history[]` 记录移动，`revision_id` 与 `settled_revision_id`
  变为审阅值而 `initial_revision_id` / `created_identity` / `create_response` 保持原样，仅重新排队 Lambda 冲突及其被阻塞
  的依赖；普通 worker 在提交后才启动（此前崩溃会留下 `queued` 操作，由启动恢复或重试接管），其 `PublishVersion` 仍带两项
  前置条件，之后的任何变更在那里失败且不可再次审阅（第二次不同的审阅被拒绝；完全相同的请求幂等且不读取任何内容）。
  SE-049 之前接受的操作只存了身份：只能凭正向的 CloudTrail 事件审阅，绝不能仅凭当前 RevisionId。比较是**无损且由模型驱动**的：
  CloudTrail 的大小写沿已安装的 Lambda 服务模型重建（仅结构成员名 —— 环境变量、标签等数据映射的键 / 值与空字符串都是内容，
  唯一的"缺失即为空"等价仅限 `environment: {}` 这类文档记载的信封），记录的请求、不可变的接受响应、事件与当前 `$LATEST`
  必须逐成员一致（存在、缺失与相等一并比较，多出的 `DurableConfig` / `TenancyConfig` / `CapacityProviderConfig` /
  `MasterArn` 或平台未知的成员都是差异），响应的每个成员必须由请求固定或属于文档默认值；存在性以显式"缺失"哨兵比较（`null` 或错误类型即差异，绝非缺失），各方比较前按模型做
  类型校验，信封折叠仅限良构空形态，`CodeSize` 保留并比较。依赖与记录快照重新比对（信任策略、
  内联策略、标签、保留期 —— `ready` 账本状态不能背书，worker 会跳过 ready 依赖），资源策略只有 `NotFound` 才证明不存在。记录
  审阅的条件 UPDATE 把审阅依赖的每个值 —— 操作的状态 / 令牌 / 尝试次数 / 计划绑定 / 所有者 / 审批人 / 精确的 pinned 与意图 JSON、
  含经校验内容精确 JSON 的已批准计划行、对话所有者、含精确 `resources` JSON 的 Workspace 身份、审批人与审阅人仍持有 `agents.deploy` 的活跃账号行 ——
  都绑定为同一语句的谓词，并在主机锁内重新解析调用者。核验状态持久化为 `reviewed_baseline`，恢复的 worker 在首次变更前立即重新校验（配置 + 标签、依赖、清单、策略不存在、
  无预留并发）：外部发布的同代码版本、他人的别名 / 策略 / 并发或任何漂移都是 `conflict`，永不采纳或覆盖。无论是否经审阅，普通
  worker 在**首次** `PublishVersion` 派发被拒时都不会采纳同摘要版本（只有自身派发的丢失响应才对账到恰好一个版本），也永不覆盖
  不是自己设置的预留并发。CloudTrail 仍是供人
  审阅的证据而非"没有其他写入"的证明，外部管理员的检查→写入窗口保持不变。
- **仍需实机检查**：`bedrock-agentcore.amazonaws.com` 作为 Lambda 资源策略主体（开发指南只记载执行角色语句）、
  CreateEvaluator 接受带版本的 Lambda ARN、GetEvaluator 的状态字面值、服务传入 `sessionSpans` 的确切表示、
  `python3.12` 运行时可用性。排他为主机本地（`data/locks/eval-assets`），多主机共用账本不是本功能支持的部署。


### 模型来源(方式B + 方式C)

`AgentSpec.model_source` 决定模型的托管面:`mantle`(Bedrock Mantle)或
`bedrock`(原生 Bedrock)。**两种托管面都不涉及任何 API Key** —— 鉴权全部由
Agent 自身的执行角色完成。但 Mantle 需要自己的 IAM 授权:`bedrock-mantle` 是独立
的 IAM 服务,`bedrock:InvokeModel` **并不覆盖它**,因此
`infra/stacks/base_stack.py` 额外授予 `bedrock-mantle:Get*`/`List*`/
`CreateInference`、`bedrock-mantle:CallWithBearerToken`,以及以
`aws:CalledViaLast = bedrock-mantle.amazonaws.com` 限定的 Marketplace 订阅权限
(对齐 AWS 托管策略 `AmazonBedrockMantleInferenceAccess`)。缺了这些,Mantle
Agent 会部署成功并进入 ACTIVE,但首次调用报 `401 access_denied`;该授权由 harness
与 zip 共用,新增它需要执行一次 CDK 部署。该字段默认为 `bedrock`,以兼容
此字段出现之前写入的 spec。控制台表单的各方式同样默认 `bedrock`,默认模型为
Kimi K3（`global.moonshotai.kimi-k3`，全球推理配置文件；2026-11-04 之前是 GLM-5.3），`AgentSpec` 的默认值也是它；harness 与 zip 仍可切换到 Mantle
(`frontend/src/lib/agent-spec.ts` 中的 `MODEL_SOURCE_BY_METHOD`)。Claude Agent SDK
方式则默认取清单中第一个 Claude 模型，后端也会为未指定模型的 container spec 使用 `global.anthropic.claude-sonnet-5-5`（`CLAUDE_SDK_DEFAULT_MODEL_ID`）。意图归类与回答建议使用各自的平台模型。控制台提供的模型清单位于
`frontend/src/lib/models.ts`,清单第一项即默认模型。

**Harness(方式B)** —— 两种来源使用 `HarnessModelConfiguration` 联合类型中
**同一个** `bedrockModelConfig` 分支,只有 `apiFormat` 不同:Mantle 用
`responses`,Bedrock 用 `converse_stream`(`app/deployer/harness.py`)。harness 的
`responses` **和** `chat_completions` 都会解析到 Bedrock Mantle,而不是 bedrock-runtime
的 `/openai/v1` Responses API。2026-09-26 在 us-west-2 的实测表明:`global.openai.gpt-6-astra`
在这两种格式下都返回 Mantle 的 `404 The model … does not exist`,只有 `converse_stream`
能正常响应;不带前缀的 `openai.gpt-6-astra` 在 `responses` 下可以正常响应。因此在原生
Bedrock 上使用 GPT-6,要用 `global.`/`us.` 前缀的 profile id 配合 `converse_stream`。带 Key
的联合分支(`openAiModelConfig` / `geminiModelConfig` / `liteLlmModelConfig`)
有意不使用 —— 它们都需要一个 Launchpad 从未创建的 AgentCore Identity API Key
凭证提供方 ARN。

**Zip(方式C)** —— 模型是作为参数传给 `Agent(model=...)` 的,
因此来源会改变**生成的代码**。裸字符串 ID 会被解析为 Converse 调用,所以
`mantle` 会改为渲染一个显式的模型对象
(`app/templates/strands_agent/main.py.tmpl::build_model`):

```python
OpenAIResponsesModel(bedrock_mantle_config={"region": MANTLE_REGION}, model_id=MODEL_ID)
```

`bedrock_mantle_config` 让 Strands SDK 在**每次请求**时从环境中的 AWS 凭证链
(即持有上述 `bedrock-mantle` 授权的 Runtime 执行角色)签发一个短期 Bearer
令牌,并自行推导出 Endpoint。这条路径上**不存在 `BEDROCK_API_KEY`**。两个需要
留意的推论:

- Mantle spec 打包出的 `requirements.txt` 会增加 `strands-agents[openai]`
  (`app/deployer/zip_runtime.py` 中的 `_method_requirements`);正是这个 extra
  带来了 `openai` 与 `aws-bedrock-token-generator`。`OpenAIResponsesModel` 的
  import 写在函数内部,因此从不安装该 extra 的 Bedrock 来源 Agent 仍能正常导入。
- Mantle 模型托管在 **`us-east-1`**,而不是 Runtime 所在的 Region。可用
  `LAUNCHPAD_MANTLE_REGION` 覆盖;默认值是 `us-east-1`,绝不使用 `AWS_REGION`。

**Studio Agent 的执行角色按已保存的代码授权。** 它的 spec 不带模型（`spec.model_id` 始终是
`AgentSpec` 的默认值），Flow 节点也可能没有写模型：画布当时把自己的默认模型写进了代码，而这个默认值改过。
因此 `services/studio_agents.models` 直接读代码——每个 `BedrockModel`、每个 `Agent` 的模型、之后的
`update_config`、对 `bedrock-runtime` 的直接调用、其他 SDK 的 Bedrock 客户端——`allowed_model_resources`
只授权这些 ID。变量会追到它的赋值处，写在模块里的 `**params` 字典也会展开。OpenAI 上的模型不需要授权；Mantle
上的模型会加上 Mantle 相关语句。只有代码里看不出模型用法时才参考 Flow 节点。代码没有写明的模型（没有指定
模型的 `Agent`、计算得出的 ID、同时被循环、参数或 import 赋值的变量）会让重新发布返回 `422 agent.studio_models_unresolved`，直到调用方在
`allowed_models` 中写明：只接受准确的 ID，不接受通配。关闭按 Agent 的执行角色时没有可收窄的范围，因此不会
拒绝。金丝雀候选使用线上角色，代码新增了模型的候选会被拒绝（`canary.candidate_models`）。

A2A zip Agent 使用另一个没有 Mantle 分支的模板,因此向导会将其固定为
`bedrock` 并隐藏该选择器。其他 Agent SDK(container)入口同样固定为
`bedrock` 且只提供 Claude 模型 —— 该类别目前唯一的成员 Claude Agent SDK 只能
驱动 Claude;向导在此处用 SDK 选项替代模型来源控件。

### 发现既有 Runtime 与 Harness

`/agents/import` 是与三种创建方式并列的一条接入路径，而不是一种部署方式。
`GET /api/agents/discovery` 会跟完所配置 Region 中 Runtime 列表的每一页，并对每个资源做一次
详情读取。后端只返回白名单投影:Runtime 标识、名称、描述、协议、制品类型、authorizer 类型、
AWS 状态/版本以及最近更新时间。环境变量值、制品位置、执行角色与 authorizer 配置从不离开
后端。

一次显式的 `POST /api/agents/discovery/import` 会重新读取每个被选中的 Runtime，并创建或刷新
一条 `method=discovered_runtime`、`owner=aws-discovery` 的 `Agent` 行。它不创建 Deployment 或
Job，不运行任何管道阶段，也不做 Registry 注册。幂等标识先看 ARN、再看 Runtime ID;命中某条由
Launchpad 创建的行时会报告「已纳管」并且绝不改写它。移除一条导入行只是本地解除关联，绝不
调用任何 AgentCore 删除或更新操作。

HTTP 与 A2A 资源可以导入;MCP Runtime 资源在扫描中仍然可见，但它们不是 Agent，不能被导入。
导入能力与调用能力刻意分开:导入的 HTTP/A2A 资源只有在 AWS 报告 `READY` 且没有配置自定义
JWT authorizer 时才可调用。带自定义 JWT 的资源可以作为清单保留，但会被排除在 Chat 与 `/v1`
之外。

托管 Harness 服务会把每个 harness 物化为一个由它自己拥有的后端 Runtime（名为
`harness_<harnessName>`，跑该服务自己的 `public.ecr.aws/…/harness-<region>` 镜像），而该
Runtime 拒绝 `InvokeAgentRuntime`。扫描通过联接 `ListHarnesses` 把这些行标记为制品类型
`harness`:它们永不可导入（原因 `harness-managed`）、永不可调用，并且当拥有它的 harness 是
一个 Launchpad Agent 时，该行会链接到那个 Agent 并标为已纳管。若 `ListHarnesses` 失败，镜像
启发式仍会把它们标出来——只是丢掉归属链接。

操作者真正要导入的是**拥有它的那个 Harness**。同一个响应带一个 `harnesses` 数组（标识、
状态、版本、最近更新、归属链接）以及一个失败降级的 `harness_scan_error`——`ListHarnesses`
失败时 Runtime 那一半扫描仍然完好，而不是让整个请求失败。`POST
/api/agents/discovery/import` 在 `runtime_ids` 之外还接受 `harness_ids`，创建的是同一种外部
拥有的行形态，由 `spec.discovery.resource_type = "harness"` 区分（缺省 ⇒ `runtime`，所以在
此之前导入的行行为不变）。这条行存的是 **harness** 的 ARN 与 id，其余一切都由此自然推出:
Chat 与 `/v1` 完全像对待 Launchpad `method=harness` Agent 那样分派到 `InvokeHarness`，该
harness 的后端 runtime 通过既有的 ARN 联接解析出它的归属，重新发布被拒绝，而移除则是一次
绝不调用 `DeleteHarness`、也不触碰 IAM 的台账解除关联。已经由 Launchpad 部署过的 harness 会
被报告为已纳管，绝不重复创建。状态只对首次导入设门禁（`CREATE_FAILED`/`DELETING` 不能
导入）;对已存在的行重新导入总是刷新它，台账正是这样得知一个外部 harness 已经坏掉。导入会读
`GetHarness`，因此被自定义 JWT authorizer 挡在前面的 harness 会作为清单保留并被排除在 Chat
之外——与 Runtime 路径完全一样的切分。评估、实验以及 harness→zip 转换都仍然以
`method=harness` 为键，因此不会提供导入进来的 harness。

### 版本与端点(只读)

每次 `UpdateAgentRuntime` / `UpdateHarness` 都会发布一个不可变的新版本;`DEFAULT` 端点
自动跟随最新版本,而命名端点(目标金丝雀的 `stable`/`treatment`)固定在某一版本。台账只记得
Launchpad 部署时铸造的那个版本(`Agent.version`),所以 `/agents/:id` 的 Agent 详情
带有一个由 `GET /api/agents/{agent_id}/versions` 支撑的**版本与端点**面板。该路由把台账行解析到
唯一一个资源族——`zip_runtime`/`studio`/`container` 以及 `spec.discovery.resource_type` 缺省或为
`runtime` 的导入行 → `ListAgentRuntimeVersions` + `ListAgentRuntimeEndpoints`;`harness` 以及
`resource_type == "harness"` 的导入行 → `ListHarnessVersions` + `ListHarnessEndpoints`——跟随每一页
`nextToken`,并返回与发现功能相同风格的白名单投影(版本、状态、描述、时间戳、端点的生效/目标版本、
失败原因;绝不包含环境变量、制品位置、执行角色或鉴权配置)。没有 AWS 资源的行(部署仍在进行、
首次部署失败、已删除的 Agent,或解析不到任一资源族的形态)返回 409 `agent.no_resource`,并附带
面板会原样展示的人类可读原因。

面板标出 `DEFAULT`,把台账版本与 AWS 最新版本并列——带外更新或金丝雀候选版本铸造之后出现的不一致
会以警告呈现而不是当作错误——并标记 `stable`/`treatment` 端点名,让金丝雀残留一眼可见。它是严格只读的:
从不改指 `DEFAULT`,也从不创建、更新或删除端点;这些操作归金丝雀所有。

### 提示词漂移（在 AWS 控制台修改提示词）

控制台显示的提示词是台账里的 `Agent.spec.system_prompt`，也就是上一次 Launchpad 部署发布的提示词。在 AWS 控制台
修改 Harness（`UpdateHarness`）会发布一个台账不知道的新版本：Chat 已经按新提示词回答，页面上却还是旧的，而下一次
从 Launchpad 重新发布会悄悄改回旧提示词。「部署与版本」页的**AWS 上的提示词**卡片读取
`GET /api/agents/{agent_id}/prompt-drift`（`services/prompt_drift.py`）：它用 `GetHarness` 读最新版本，用
`strip_generated_prompt` 去掉部署器追加的知识库、挂载和 Context Layer 段落，再和台账的提示词比较，结果是
`in_sync` 或 `drifted`，后者还会列出控制台改过的模型、`maxTokens`、`maxIterations`、`timeoutSeconds`。门禁 Agent
的生产流量固定在 `live` 端点，卡片会说明控制台的修改只落在 `DEFAULT` 上。只有 Launchpad 建的 Harness 能比较：
Runtime 的提示词编译在生成的代码里，导入的 Harness 没有台账 spec，二者返回 `unsupported`。

**导回**（`POST …/prompt-drift/adopt`，`{aws_version}`）把去掉追加段落后的 AWS 提示词写进 spec，再走
`republish_agent`，与 redeploy 用同一套检查、权限（`perm:agents.deploy`，生产工作区受保护）和 Agent-DLC 门禁，
所以页面、快照（备注 `prompt adopted from AWS version N`）和之后的部署都带上它。审阅后 AWS 又发布了新版本时返回
`409 agent.prompt_drift_stale`。导回只带回提示词：其他被控制台修改的设置会在重新发布时恢复为台账的值，卡片在确认前就会列出。

### 代码视图（只读）

Agent 详情的「代码」按钮打开 `/v2/agents?view=source&id=`，背后是
`GET /api/agents/{agent_id}/source`（`services/agent_source.py`）。生成的代码从不存进台账，视图也从不重新
渲染，而是读回 AWS 上实际持有的内容：

- **`zip_runtime` / `studio`**——`GetAgentRuntime` 的 `codeConfiguration` 指向 Runtime 运行的 zip。
  代码包里大部分是 pip 安装的依赖，所以服务用 S3 范围请求读取（中央目录加上要显示的文件），只列出平台
  自己的文件：入口文件、`requirements.txt` / `requirements.lock`、转换导出的 `code_bundle` 文件，以及
  打包进去的 `skills/`。
- **`container`**（方式A）——CodeBuild 最近一次构建用的上下文 `builds/{name}/source.zip`。
- **`byoc`**——`code_zip` / `container_source` 显示成员上传的原始包
  （`byoc/{workspace}/{upload_id}/source.zip`），也就是成员自己的文件，不含打包阶段安装的依赖；
  `container_image` 没有源代码，页面显示镜像地址和 digest。
- **`harness`**——托管的 Agent 循环没有代码。页面显示 `GetHarness` 的白名单投影，规则与版本视图相同
  （不含执行角色、环境、制品位置和认证配置），工具请求头的值、OAuth `customParameters` 的值、URL 查询串，
  以及 URL 里的用户名和密码都会打码。

内容按文件和按响应都有上限，因预算省略的文件可以用 `?path=` 单独读取。最近一次部署没有成功时，页面会
提示运行中的版本可能还是之前的代码。导入的 Runtime 和没有 AWS 资源的行返回 409
`agent.source_unavailable`，页面按 `detail.reason` 显示对应说明。

### 工具地址里的用户名和密码

MCP 或 REST 工具的 URL 可以带用户名和密码（`https://user:password@…`）。台账和已部署的 Agent 保留它们；后端对外
一律显示为 `https://***@…`（`core/url_credentials.py`），包括：Agent、快照、版本对比、金丝雀和实验的响应，“代码”页里
平台生成的代码和 Harness 配置，发布包与项目导出，晋升对比，以及部署和晋升的日志与报错。在 spec 里涉及 `tools`、
`env`、`code`、`code_bundle` 和 `studio_flow`。成员自己上传的文件（`byoc`）照原样显示。

**重新部署时送回 `***`**，只会整个换回已保存的值，并且只用于它所属的服务器：

- 与显示内容完全一致的值，整个换回已保存的值。
- 工具的 `url`，以及 `LAUNCHPAD_MCP_SERVERS` 里每个服务器的 `url`，可以改路径和查询参数。前提是名称相同，两个 URL
  都是普通写法（只含 ASCII，没有片段、引号、空格和反斜杠，里面也没有第二个地址），并且 `urllib` 和 httpx 从结果里
  读出的协议、主机、端口、用户名和密码都与原来一致。
- 工具或服务器的其他字段（如请求头、请求体），只有 `url` 的协议、主机和端口都不变时才换回；没有 `url` 的条目（本地
  命令），只有整条都没改时才换回。
- 其余含 `***@` 的内容一律返回 `422 agent.hidden_credentials`，新建 Agent 时也一样。不会往任何文本里填入密码。
- 已下线画布的（`studio`）Agent：`studio-redeploy`、回滚和切换入站认证都用已保存的内容重新发布，URL 保持完整。
  提交整份 spec，或提交改过代码的金丝雀候选时，必须提供完整的 URL；候选代码与显示内容完全一致时，使用已保存的
  代码。它的模型服务密钥也会遮住（`******`），由 `services/studio_agents` 负责：凡是显示 spec 的地方，两种遮盖都会
  应用。

**注册中心的 MCP 记录**也这样显示，包括所有注册中心响应、创建页的可选列表（`/attachables`）和架构助手的目录。从列表里
选用的 MCP 工具，提交时带的是遮住的 URL 和记录的 `record_id`；记录处于 APPROVED、调用者可见，且显示的 URL 与提交的
完全一致时，后端才从记录里取完整的 URL（`registered_address`）。没有 `record_id` 时，使用与工具同名的已批准记录，
所以升级前打开的页面仍可使用。保存的 spec 与以前相同：完整的 URL，不含 `record_id`。直接提交完整 URL 的客户端不需要
记录。编辑记录时，规则与工具的 `url` 相同。

这样做是为了不在控制台里显示这些值，并不能防住决定 Agent 运行内容的人：能部署它的人，仍可以让它把用户名和密码发到
同一台服务器的其他路径，或者修改代码、命令，让它读出自己的配置。运行中 Agent 的 REST 工具，在日志、默认
描述和报错里只写主机。

### 谁能读到 spec 里的值和完整报错

能看到 Agent 的人都能看到它由什么组成。有两样只给能**部署**它的人看：配置里填写的值，以及部署失败的完整报错。

由 `services/spec_view.Reader` 在每个请求里判断一次，用的就是 `POST /api/agents/{id}/redeploy` 自己的检查
（`route_policy.may_call`）：在请求所属的项目里有 `agents.deploy`；`prod` 工作区里成员不能部署，所以只有管理员能看。
系统预置的只给管理员看。与创建人无关：能重新发布某个 Agent 的人，发布另一份代码就能读出它的值。没有启用登录时，所有人都是
管理员，行为不变。没有传入调用者信息的地方（`Reader.NOBODY`）按看不到处理。

| | 能部署这个 Agent | 其他能看到它的人 |
|---|---|---|
| `env` | 原样 | 只有变量名；有值显示 `‹launchpad:hidden›`，空值仍是 `""` |
| `tools[].config` | 原样 | `headers` 和 `body` 的值、URL 的查询串、URL 路径中不是普通名称的部分，以及不认识的字段显示 `‹launchpad:hidden›`；`description` 照常显示，只遮住其中重复的上述值 |
| `mcp.stdio_wrapper.args` | 原样 | 只有参数名，其余显示 `‹launchpad:hidden›` |
| `code_bundle`（转换来的 Agent）、`studio_flow` | 原样 | 只有名称，内容显示 `‹launchpad:hidden›` |
| `code`、`custom_tools[].code` | 原样 | 代码，只有重复出现上述值的地方显示 `‹launchpad:hidden›`，其余一字不变 |
| 没有列入 `SPEC_FIELDS` 的字段 | 原样 | `‹launchpad:hidden›` |
| `error`、`stages[].detail`、任务的 `error` 和 `events` | 完整，凭证显示为 `[redacted]` | 一句话原因（与 `error_summary` 同一规则），不含堆栈 |
| 任务的 `payload` | 完整，凭证显示为 `[redacted]` | 只有进度和 ID，失败只有一句话原因；不返回其他字段 |
| “代码”页、运行日志 | 与以前相同 | 平台生成的代码（`‹launchpad:hidden›`）或 Agent 的输出（`[redacted]`）里重复出现的上述值会遮住。从线上 Harness 转换来的代码，还会遮住 URL 的查询串、写死的请求头和名称像密钥的常量，因为它的设置可能不在任何 spec 里 |

- **只显示列出的字段**：`core/spec_values.SPEC_FIELDS` 列出 `AgentSpec` 的每一个字段，直到最里层，写明照常显示还是按哪条规则
  隐藏。没有列出的一律隐藏；新增字段没有归类时，`tests/test_spec_values.py` 会失败，响应里的字段由
  `test_spec_values_access.py` 同样检查。最容易被忘记的，就是某个字段里也有值。
- **遮盖**：spec 由 `core/spec_values.py` 负责，文本由 `core/failure_reason.py` 负责。`short_reason` 是一句话原因；
  `whole_reason` 保留所有句子、账号、ARN 和地址，只遮住从写法或前面的名称能看出是凭证的内容，以及这个 Agent 自己那些名称
  像密钥的变量、请求头和启动参数的值（ARN、数字和普通单词除外，看懂报错需要它们）。遮盖在读取时进行，所以以前保存的记录也适用，
  台账不变。报错会与它可能引用的每一份 spec 对照：包括 Agent 的历史快照；发布、迁移和清除任务的 payload 顶层没有 Agent，就用它
  涉及的每个 Agent（`spec_view.specs_of_job`）。
- **所有**显示 spec 或这类报错的地方都要先问它：Agent 列表和详情、转换、快照及其对比、任务、端点、MCP 服务器状态、发布包的导出
  和解析、晋升、金丝雀、实验、系统预置、架构助手的 `agent_error`、会话的清除任务，以及项目隔离。`tests/test_spec_values_access.py` 会用不同角色
  请求每一个 `GET` 接口。
- **晋升**：有 `promotion.approve` 的人负责执行发布，所以也能看到发布的完整报错，但看不到值。晋升对比里对谁都不显示值。同样，有
  `release.sign` 的人能看到 `live` 端点没有切换的完整原因，其他人只看到一句话。
- **对话**：对话、架构助手和 Agent IDE 的报错不是部署失败，能看到这次对话的人都能看到全文，但不含凭证，也不含自己看不到的值。
  流式输出、断线重连、保存的记录和同步调用都一样。
- **评估、A2A 演示和架构助手的资源目录**按上表处理：评估运行及其场景、会话失败的原因（`error`、`scenario_failures`、
  `session_failures`、评估器的 `error_message`，以及持续评估报告的 `error` 和 `error_details`；见 `evaluation/failures.py`）、
  演示对话失败的原因，以及工作区资源读取失败的原因（`catalog.warnings`），不能部署的人只看到一句话。
  评估运行的这句话会保留“N of M sessions failed”，页面要用它判断。架构助手的模型读到的也是这一句话，
  因为谁问它都会复述。
- **先遮盖，再截断**：密钥只剩一半就认不出来了，所以凡是要截短后保存或返回的报错，都经过 `failure_reason.kept_reason`：
  最多读取前 4,000 个字符，遮盖后在单词处截断。`tests/test_reason_cut_guard.py` 会检查源代码，出现其他截断方式就失败；
  其中的 `NOT_YET` 列出以前遗留的位置，只能减少。
- **标记不会被保存**：凡是可以编辑后发回的内容，被遮住的地方都显示 `‹launchpad:hidden›`。没有人会自己输入它，所以成员自己写的
  `******` 或 `[redacted]` 仍按原文保存。`core/hidden_values.refuse_hidden_body` 是应用级依赖：任何写入类 `/api` 接口（包括以后新增的）
  收到带有这个标记的 JSON 请求体，都返回 `422 agent.hidden_values`，并说明字段和行号。对话类接口按名称排除；重新部署和金丝雀要与已保存的
  spec 对照，所以自己检查；上传的文件不检查。不会自动换回已保存的值：能保存的人本来就能读到这些值，所以在获得权限之前打开的页面，重新打开即可。回滚、转换、切换入站认证、金丝雀和
  发布包都从服务器上已保存的 spec 开始，无论谁操作都不会丢值。金丝雀候选代码与显示内容完全一致时，使用已保存的代码，实验里接受的
  建议也一样；改过的文本里还有标记时会被拒绝。
- **改代码就是部署**：金丝雀的候选版本以 Agent 的角色和环境变量运行，所以不能部署该 Agent 的人，只能用自己看到的代码原样启动
  （`Shown.stored_code`，`403 canary.code_needs_deploy`；页面上代码为只读）。发送其他任何内容，包括已保存的原代码，返回都相同，
  所以无法借此试出被遮住的值。提示词和工具描述仍可以改。只有 Studio Agent 的候选版本接受代码。
- **文档按字段的含义遮盖**，不看内容像什么（`Shown.document`，用于实验、金丝雀和迁移）：其中的 spec 按 spec 处理，报错按报错处理，
  其余只遮住 URL 里的密码。名为 `reset_password` 的工具，描述照常显示。待审批的 MCP 服务器工具全文显示，不管内容像什么：否则藏在里面的
  指令，恰恰会对负责找出它的人隐藏。
- 响应里的 `details_hidden: true` 表示内容有省略，控制台会提示该找谁查看。

源代码、系统提示词和成员自己上传的文件，对所有能看到 Agent 的人显示。凭证不应写在那里，请放进凭证管理
（[identity.md](identity.md)）。

### 配置快照与回滚

`Agent.spec` 每次发布都会被覆盖，所以仅靠账本说不清一个 Agent 两次修改之前是什么样子。
`services/snapshots.py` 在 `spec_snapshots`（按 Workspace 隔离、每个 Agent 有自己的 `seq`）中为每次发布
保留一行：

- **只有一个写入点。** `deployer.pipeline.create_deployment` 在与 Deployment、Job 行相同的事务里记录快照
  （包括自行提交的调用方），因此没有哪条发布路径会漏掉它：创建、重新部署、采纳推荐、切换入站鉴权、转换、
  实验推广、架构助手批准与预置发布。恢复执行的任务不会再经过这里。两条不经部署就修改配置的金丝雀路径
  （Runtime 推广与 Harness 回滚）会各自记录一行，并写入它们上线的版本。
- **记录实际部署的配置。** 发布成功时，`_finish` 写入 AWS 版本，并把保存的配置替换为 Agent 此刻的配置。
  某个阶段可能在任务中途改写配置（架构助手的 harness 阶段会把 `spec.skills` 固定到不可变副本），回滚必须
  重新部署真正运行过的内容。发布失败的快照 `aws_version` 为空，不能作为回滚目标。
- **基线。** 启动时，每个有 AWS 资源、活跃、不是导入运行时、且没有快照的 Agent 会获得 #1（`note: "baseline"`），
  内容为它当前的配置。这样第一次修改之后，当前配置马上就能作为回滚目标。
- **差异**按点分路径比较嵌套字段，按成员比较列表，代码、代码包、Studio 流程与系统提示词整体比较；每处变化都
  归入一个分组（提示词、模型、工具、技能、知识库、Memory、护栏）。超过 2 KB 的内容只返回长度。
- **回滚通过普通的重新部署路径（`republish_agent`）重新发布保存的配置**，因此需要同样的 `agents.deploy`
  权限并经过同样的校验。它会生成一个**新的** AWS 版本和一份新快照；控制台从不原地回退 AWS 版本。在调用任何
  部署接口之前，它还会拒绝：从未部署成功的快照、已无法通过校验的配置，以及要重新挂载的已删除知识库（绑定
  检查对管理员和共享 Workspace 不生效，所以拦不住这一点）。在共用的 AWS 上（prod 与 prod2），一次回滚会
  改变所有控制台里的这个 Agent。
- **回滚按引用重新构建，而不是取回保存的产物。** 代码类方式按配置重新构建，BYOC 代码包从暂存的上传中重新
  读取。按**标签**引用的 BYOC `container_image` 会部署该标签此刻指向的镜像：快照里旧的 `byoc.provenance`
  摘要只是记录，generate 阶段会重新写入。上传或镜像已不存在时，任务会像重新部署一样在该阶段失败。

### 评估评分卡

评估视图可以读出一个 Agent 在多次运行中的得分：每次运行评估的是哪个版本、用什么基准衡量，以及两次运行
如何逐个用例对齐。规则集中在 `app/evaluation/scorecard.py`；路由为 `GET /api/eval/scorecard`、
`GET /api/eval/runs/compare-pair` 与 `POST /api/eval/runs/{id}/rerun`（见 API 参考）。

- **运行行上的记录。** `submit_run` 是创建运行行的唯一位置，它记录 `agent_snapshot_seq`（已部署到 AWS 的最新
  配置快照——仍在部署中的快照并不是运行实际调用的版本），回放运行还记录 `dataset_fingerprint`（对规范化后的
  场景做 sha256 取前 16 位十六进制，与键的顺序无关）和 `dataset_size`。回放循环在每个会话完成时写入
  `scenario_map`（`{session_id: {scenario_id, input, actor_id}}`）；被跳过的模拟用户场景没有条目。四列都可为空，
  旧行保持为空。
- **每个场景一个全新的记忆参与者。** 每个回放场景（以及每个模拟用户）都以自己的参与者调用，
  `memory.eval_actor` = `<agent>__eval-<run>-<序号>`，记在条目的 `actor_id` 上；读取会话记录时用它（没有该字段的
  旧条目回退到裸 `default` 参与者）。此前回放不传参与者，所有 Agent 的所有运行共用 `default`——在共享记忆上，
  一个场景可能被别的运行留下的长期记录"答对"（prod3 实测，2026-10-23：知识库答不了的用例被判为正确）。
  参与者带 Agent 前缀，工作区隔离会连同 Agent 一起过滤它们。
- **读取时的版本。** 每个运行载荷都带 `snapshot {seq, source}`：`stamped`；旧行按快照时间线 `inferred`
  （运行创建时已完成部署的最新快照，没有则取最早的快照）；被动范围为 `observed`，因为其会话早于运行本身。
  推断结果从不回写。
  - 早于所有快照的运行（启动时的基线快照是后来补的）：只有在该运行与最早快照之间 Agent 没有成功部署过，
    才取最早的快照。
  - 否则版本未知，`snapshot` 为 null。控制台标为“早于版本记录”，比较时视为比所有已编号版本都早；因此快照
    上线前采纳推荐带来的变化显示为版本变化，而不是同版本重跑。
- **基准。** 本地数据集（revision 为指纹）、云端数据集（revision 为固定的版本或草稿的指纹），或该 Agent 的
  历史会话（对已有会话的一次性评估，不是在线评估）——所有时间窗口、选定会话和日志流运行都归入这一项。趋势只连接同一基准的运行；综合分和退步判断
  留在控制台中计算，因为评估器的方向由控制台掌握。
- **对比。** 同一基准的两次回放按场景 id 配对会话。没有映射的旧运行，只有在没有跳过任何场景、且每个场景
  恰好一个会话时才按位置配对；其他情况只比较总体分数，不读取结果。两个版本之间的配置变化来自
  快照差异路由。逐会话的结果记录按评估器 id 归属——记录带评估器 ARN 时取 ARN 末尾的 id，否则取评估名称
  （`agentcore_eval.normalize_result_record` → `_record_evaluator_id`），与运行的 `scores` 使用同一个键，
  因此自定义评审（其评估名称不等于 id）的逐用例列能显示分数。
- **再评一次**根据源运行重建 `RunCreate`（相同的对象、评估器、数据集及固定版本，或时间窗口长度），并与
  `POST /api/eval/runs` 走同一个 `_start_run`，因此校验、可见性和预算检查不会出现分歧。选定会话和日志流
  运行会被拒绝：给同一批会话重新打分只会测出评审模型的随机性。
- **隔离。** 评分卡在 SQL 中按创建者过滤运行，并去掉被隐藏 Agent 的运行，然后才应用 1000 条的上限。对比不
  展示被隐藏 Agent 的发布历史，也从不读取被隐藏数据集的用例。被隐藏的数据集使用运行上存储的名称。
- **控制台。** V2 评估任务页以 `?view=compare&a=&b=` 展示对比（`v2/pages/tasks/RunCompare.tsx`，纯逻辑在
  `v2/compare.ts`）：每个共同评估器一张指标卡，外加按两次都打了分的评估器计算的综合分；可比性提示；配置
  变化（复用 Agent 页的 `DiffBody`，在两个快照之间比较）。两次运行对齐时还有逐用例表格，按所选依据的归一化
  分数变化分类（变化 ≥ 0.1 记为改进或退步）。已完成且有分数的运行详情页提供“与上一次对比”，目标是评分卡中
  同一 Agent、同一基准上更早的最近一次完成运行。
- **按 Agent 标签。** `/v2/eval/tasks` 现在默认打开“按 Agent”（`AgentScoreList`），运行列表移到 `?tab=runs`（一次性评估；旧的 `?tab=all` 仍打开它），旁边是在线评估配置的“持续评估”标签（见下）。
  每个 Agent 一行，显示主基准（完成运行最多的那个）、最新综合分，以及与该基准上**上一版本**最近一次运行相比的
  变化；没有可比的运行时说明原因。
  - 综合分只取该基准每次完成运行都用到的评估器。
  - “需要关注”列出退步（综合分降 0.05 及以上，或任一评估器降 0.1 及以上）；数据集有变化时显示为“待确认”，
    同时也列出失败的运行。
  - `?view=agent&key=`（`AgentScorecard`）按运行先后画出该基准的趋势，标出快照版本分段和数据集变化。页面另有
    版本 × 评估器表、可勾选 A/B 去对比的运行记录，以及通过 `POST /api/eval/runs/{id}/rerun` 发起的“再评一次”。
  - 规则在 `v2/scorecard.ts` 与 `pages/tasks/scorecardAttention.ts`。
- **架构助手第 2 步。** “下一步”第 2 步（`v2/pages/assistant/RunHistory.tsx`）读取该 Agent 的评分卡，把它在
  方案 Dataset 上的运行当作一个基准，规则与上面相同。先显示最新综合分与上一版本相比的变化和迷你趋势线，再列出最近
  5 次运行，每行带版本、综合分和变化。
  - 同版本重跑只与该版本的上一次运行比较，并标为噪声。
  - 按上面的规则退步的版本变化标为“退步”。
  - 默认收起的“评估器明细”按评估器 × 版本列出最近 4 个版本。
  - 指向评分卡、运行详情和对比页的链接，在这些页面点“返回”都会回到该对话（`pages/tasks/back.ts` 的 `returnState`）。

## 调用链

Chat 交互页面(`/api/chat/{id}`)与公开 API(`/v1/agents/{id}/invoke` +
`/invoke-stream`)共享**同一个**入口 `app.services.invoke.invoke_agent_text`
(SSE 走 `app.services.chat.chat_stream`),因此两个入口行为完全一致:

```
console /api  ─┐
               ├─▶ invoke_agent_text / chat_stream
public  /v1  ──┘        │
                        ├─ 方式分派:
                        │    harness            → harness data client
                        │    zip/studio/container → runtime data client
                        ▼
             AgentCore Runtime / Harness
                        │  (session 隔离、流式)
                        ├─ Memory        (session 上下文读写)
                        ├─ Gateway tools (基于 Cognito JWT 的 MCP)
                        ├─ Policy        (网关处的 Cedar ENFORCE)
                        └─ Observability (spans → CloudWatch Transaction Search)
```

### 断线不丢的控制台对话轮次

控制台的一轮对话（`POST /api/chat/{id}`）运行在后台工作线程上，而不在 HTTP 响应里（`app/services/chat_turns.py`，chat-streaming §5.2）。工作线程在该轮的项目上下文中运行上面的调用链，持久化对话条目，并把每个事件按 `seq` 编号发布到该轮的内存缓冲区；响应只是缓冲区的第一个订阅者。因此关闭标签页、刷新页面或代理断开连接都不再结束这一轮：它会继续运行并继续保存。

- `meta.turn_id` 标识该轮，每个非心跳帧都以 SSE `id` 携带其 `seq`。`GET /api/chat/{id}/turns/{turn_id}/events?after=<seq>` 重新订阅：先返回缓冲区中 `seq` 之后的事件（部分事件已离开缓冲区时先发 `gap`），再返回实时事件。控制台在断线后用它重连；`GET …/history` 返回 `running_turn`，使重新打开的会话能跟随仍在运行的轮次。
- 停止按钮关闭流并调用 `POST …/turns/{turn_id}/stop`：关闭上游，保存部分回答与一条 `interrupted` 行，并短暂等待工作线程，使下一轮能被立即接受。
- 每个会话同一时间只运行一轮（`409 chat.turn_in_progress`），因此恢复的页面不会交错两轮。一轮最多运行 Agent 的 `timeout_seconds` + 60 秒，之后以 `chat.turn_timeout` 结束。
- 缓冲区有上限（2000 个事件或 600 秒），已结束的轮次在 60 秒内仍可恢复；之后只剩台账。
- **单进程（v1）。** 轮次登记表就是服务进程的内存。多工作进程部署必须把恢复请求路由到运行该轮的进程；重启会丢失运行中的轮次，其部分回答在台账中保留到最后一次写入的条目。尚未实现从台账进行多进程恢复。

尚未实测验证：`InvokeHarness` / `InvokeAgentRuntime` 的流被关闭后 AgentCore 是否继续执行该轮（`interrupted` 行假设执行在此结束）。`/v1` 与分享页不使用工作线程：它们的流仍随连接结束。路由见 [api.zh-CN.md](api.zh-CN.md)「控制台 Chat API」。

### Gateway（MCP）工具同时可达 Harness 与 zip runtime

Gateway `ToolRef` 过去是 harness 独有的能力，这在实验课上划出了一条没有参与者会预期的分界
线:第 11 章治理的是只有 Harness 才做得出的工具调用，而第 09/10 章做实验的 runtime 一个工具
调用也做不出来。现在两种方式都能触达 `launchpad-gw`;差别只在*由谁完成令牌交换*。

| | 托管 Harness | 生成的 zip runtime |
|---|---|---|
| 工具接线 | 声明式的 `agentcore_gateway` 工具，带一个 `outboundAuth` OAuth 块 | 生成的 `main.py` 中内置的 MCP 客户端 |
| 令牌交换 | 由 Harness 服务完成 | 由 Agent 自己完成:workload identity token → `GetResourceOauth2Token(oauth2Flow="M2M")` |
| 执行角色 | `agent_iam._uses_gateway()` | **同一个**——它只看 `tool.type`，从不看 `spec.method` |
| Cedar | 在 Gateway 处 | 同样在 Gateway 处 |

runtime 这一侧能跑起来靠三件事，三件都是必需的:

1. **必须存在 workload identity 令牌。** 只有当调用方在 `InvokeAgentRuntime` 上带了
   `runtimeUserId` 时，Runtime 才会注入一个（`WorkloadAccessToken`）。调用链**只**为 spec
   中带 gateway ToolRef 的 Agent 发送它，因此其他所有 Agent 的调用毫无变化。已实测:不带它
   时客户端会打出 `NOT injected` 并以无工具状态运行。
2. **来自 `settings.resources` 的环境变量**——`LAUNCHPAD_GATEWAY_URL` / `_PROVIDER` /
   `_SCOPE`，由 `runtime_environment()` 仅为 gateway spec 注入，且仅在三者全部解析成功时
   注入（半套环境变量看上去像是配好了，却会以令人困惑的方式鉴权失败）。
3. **按构造失败降级。** 生成的客户端里每一处有风险的 import 都写在函数内部，每条失败路径
   都记录日志并返回中性值，因此没有任何模块级语句能抛异常。import 期崩溃比缺少工具更糟:
   部署管道的健康信号仍会把 Agent 报成 `active`，而之后每一次调用都会失败。

Harness→runtime 转换出于同样这三条理由保留它的 gateway 工具。
`POST /api/agents/{agent_id}/convert`（`routers/agents.py` 里的 `convert_agent`）只接受
处于 *active* 的 `harness` Agent，返回 `202` 与 `{agent, job_id, deployment_id}`:它绝不
修改源 harness，而是新建一个名为 `<source>-rt` 的 Agent。具体工作在
`services/harness_convert.py` 里完成。`resolve_agentcore_cli` 找到 bootstrap 安装在
`data/agentcore-cli/` 下、由本仓库托管的 `@aws/agentcore` CLI，`export_harness` 在一个
可复用的临时项目里、以一个唯一的目标 Agent 名执行它的
`export harness --build CodeZip`，随后把生成的目录树读进内存并删除——真正的存档产物是
spec 的 `code_bundle`。`build_conversion_spec` 把 Launchpad 的配置捆绑契约嫁接到导出的
`main.py` 上，这一步是必需的而不是修饰:导出代码把 `DEFAULT_SYSTEM_PROMPT` 写成常量，
因此未经嫁接的转换做 A/B 实验时会像 harness 一样空转，所以嫁接锚点缺失会让整次转换失败，
而不是发布一个静默无法 A/B 的 Agent。源 harness 选用的原生工具（`shell`、`file_operations`）若被导出丢掉，会从已安装 CLI 自带的模板重新嫁接回去——CLI 只在 `allowedTools` 条目匹配 `builtin/<name>` 时才启用内置工具，而 Launchpad 与 Harness 服务使用的是裸名称——这样孪生仍能读取技能的 `references/` 文件。产出的 `zip_runtime` spec 把源 harness 的 gateway
`ToolRef`、技能前缀、memory 与知识库配置一并带过来，在 `conversion_notes` 里记下哪些被
接通，并写上 `source_harness`，使 `experiment_capability` 判定新 Agent 具备实验资格。
v1 那条「gateway MCP 未接线」的说明是被删掉了，不是被改了措辞。

一个被路由的配置捆绑会让 runtime **和** Gateway 双方各以自己的角色去解析该捆绑，因此按
Agent 的执行角色*和* `launchpad-gateway-role` 上都需要 `GetConfigurationBundleVersion`。
runtime 侧缺它会让调用从内部 500;Gateway 侧缺它会让 MCP 调用返回
`HTTP 400 "Config bundle fetch failed"`，而 Agent 会静默地丢掉所有 Gateway 工具。两处授权
都已到位，这正是配置捆绑 A/B 能够改变一个 *Gateway* 工具描述的前提。

仍然是 harness 独有的部分:zip runtime 上的远端（`type: "mcp"`）服务器，以及 container 方式
上的 Gateway 工具。

公开 `/v1` 接口额外加了 `X-Api-Key` 鉴权(密钥以 sha256 哈希存储);分派之后的
一切与控制台路径完全相同。密钥记录创建者(`api_keys.created_by` = `users.id`)与
`last_used_at`(由 `require_api_key` 在成功时写入，每分钟最多一次),并且只在创建者仍有资格持有时有效。
同一个判定 `services.api_keys.creator_offboarded`(账号已删除 / 非 active / 已过期，或成员
没有密钥所属工作空间的授权——管理员一如既往绕过授权)用在三处:`require_api_key` 返回普通的
`401 auth.invalid_api_key` 并把密钥置为停用;`POST /api/apikeys/{id}/enable` 以
`409 apikey.creator_offboarded` 拒绝;`GET /api/apikeys` 标记该密钥。管理员停用 / 删除账号
(`users_service.apply_patch` / `delete_user`)以及移除授权(按用户的 `PATCH /api/users/{id}`
与批量的 `PUT /api/workspaces/{id}/grants`)在同一事务中立即停用创建者的密钥;账号过期没有写入
事件，由使用时的检查覆盖。密钥从不删除。创建者没有 `users` 行(配置内置管理员、未开启鉴权的本地
操作者)或旧密钥创建者为 NULL 时，永远不会被判定为失效。每个 Agent 的响应都带一份由后端拥有的 `invoke_capability`;
控制台调用、Chat 与 `/v1` 强制的是同一份投影。导入进来的 runtime 走带缓冲的兼容路径，
因为 Launchpad 无法假定一个任意的外部 runtime 会发出生成代码那套 Claude SDK 事件契约。

Harness、Claude Agent SDK container 以及生成的 Strands zip runtime Agent 都会流式输出
模型原生的增量。Claude container 启用 SDK 的 partial message，而 Strands zip 模板从一个
异步生成器入口驱动 `Agent.stream_async`;两者经 AgentCore Runtime 的 SSE 响应产出同一组
`delta`、`tool` 与 `complete` 事件（长时间工具调用期间还有 `heartbeat` 帧）。平台增量地
解析 Runtime 的 `StreamingBody` 并在不等 EOF 的情况下转发这些事件，因此一个 zip Agent 的
token 与工具调用在 Chat 里的呈现与托管 Harness Agent 完全一致。同步调用消费同一个事件
解析器并把增量拼接起来。Studio runtime、A2A runtime 以及处于活跃状态的金丝雀 Gateway
路由保留带缓冲的兼容路径;用旧模板部署出的 zip runtime 仍然只回一个 JSON 结果，同一个
解析器会把它渲染为单条增量。已存在的 runtime 必须重新发布才能采纳被改动过的生成模板。

AgentCore 会把已存在的 runtime session 固定在最初服务它的那个版本上,因此重新发布后的
验证必须开启新的 Chat 会话;旧会话继续跑在原来的镜像上。涉及的版本可以在 Agent 详情的
「版本与端点」面板中看到(`GET /api/agents/{id}/versions`)。

Chat 也可以**显式结束**存活的 runtime
会话：「结束会话」（位于「新会话」旁，历史栏每行也有）经
`POST /api/chat/{id}/sessions/{session_id}/stop` 调用数据面 `StopRuntimeSession`，
然后清掉当前 id，下一条提示词即从新会话开始。仅按「新会话」只在本地忘掉 id，留下的
runtime 会话会自行空闲过期。只有 runtime 支撑的 agent 才能结束；托管 Harness 没有结束
会话的操作（409 `chat.session_stop_unsupported`）。`ChatSession` 行保留并打上
`ended_at`，历史栏据此显示「已结束」，而对话记录仍可回放。

## 既有 Gateway 治理

`/governance` 直接从 AgentCore 读取 MCP Gateway、目标、Policy Engine、策略与 Registry 记录。
打开一个 Gateway 是只读的。选择**纳管**只会加上这两个持久标签:

```text
agentcore-launchpad:managed = true
agentcore-launchpad:managed-by = agentcore-launchpad
```

Registry 导入与 Policy 变更要求带有该标签并且 `updatedAt` 是新鲜的。取消纳管只移除这两个
标签，绝不解除或删除 Gateway、Engine、Policy 或 Registry 资源。

Registry 与 Harness 的边界刻意分开。一条 Gateway MCP 记录包含整个 Gateway 的工具目录。选中
该记录就是把整个 Gateway 挂到一个 Harness 上;具体动作由 Cedar 策略授权。AWS_IAM 与免鉴权的
Gateway 解析为 `awsIam` 与 `none`。Launchpad 自有的 CUSTOM_JWT Gateway 复用它配置好的 OAuth
provider。没有纳管 provider 映射的外部 CUSTOM_JWT Gateway 只能停留在目录层面。

策略决策证据来自 `AWS/Bedrock-AgentCore` 的 CloudWatch 指标（`AllowDecisions`、
`DenyDecisions` 以及 determining/mismatch 这一族），AgentCore 默认就会发布它们——不需要按
Gateway 逐个启用。`app/services/governance_evidence.py` 拥有这次读取，同时供给限定范围的
决策端点与切换闸门背后真实的 `evidence_count`;该闸门只统计 LOG_ONLY 模式下的决策，与文档化
的晋级规则一致。`available=false` 现在只保留给不可读的通道（并报告 AWS 错误码）;通道可读但
窗口内一片安静时是 `available=true` 加 `evidence_count=0`，而零证据晋级仍然要求输入 Gateway
名称并记录一条理由。

这个指标通道的两个性质塑造了整份契约:

- **只有聚合值。** 指标维度无法携带 principal、判定理由或 trace id，所以 `decisions[]` 保持
  为空，也绝不被合成出来。逐条决策行需要 Policy span，而它确实要求在挂接的 Gateway 上启用
  trace 投递。
- **计数基准按操作不同。** `AuthorizeAction` 发布的是 gateway 级别的数据流（每次调用一条
  决策）;`PartiallyAuthorizeActions` 实测只发布 `ToolName` 投影（每个调用/工具对一条决策）。
  因此每个操作各自解析自己的维度投影，并报告它所依据的 `basis`。AWS 会为同一个事件发布若干
  彼此重叠的投影，所以选择时匹配的是精确的维度名集合——跨投影求和会让计数翻上几倍。

逐条决策行来自那个 span 通道，由 `app/services/governance_spans.py` 解析。行的来源是
`AgentCore.Gateway.InvokeTool` 这个 SERVER span，它同时携带 `tool.name` **和**
`aws.agentcore.policy.authorization_decision`;子 span `AgentCore.Policy.*` 补上
determining/mismatched 策略 id 以及 `aws.agentcore.policy.log_only_matched_policies`——一个
未公开的属性，它能从 ENFORCE 模式的 span 里揭示一条 LOG_ONLY *候选*策略本会匹配到什么，而
这是指标通道无法表达的。`session.id` 需要按 `traceId` 联接的第二趟查询。有三个性质是承重的:

- **`principal` 在结构上就取不到。** trace 中没有任何 span 携带 principal，因为 Harness 是用
  OAuth M2M 客户端凭证向 Gateway 认证的——请求没有人类主体。该字段渲染为「已解释的缺失」，
  绝不推断。本地演示台账保留它自己的 principal，两者不会被混为一谈。
- **`PartiallyAuthorizeActions` 的拒绝是列举期的工具可见性判定**，不是被拦下的调用:在
  ENFORCE 下该工具会被从 `tools/list` 中过滤掉，模型根本看不到它。行上带一个 `evaluation`
  类别（`invocation` / `tool_listing`），因此两者不会被当成同一种事件呈现。在 ENFORCE 下，
  列举期拒绝是唯一可能出现的 DENY。
- **span 绝不重新定义 `evidence_count`。** span 是采样的，而指标是精确计数，所以闸门用的
  数字始终来自指标;span 通道故障时降级为仅用指标（`spans_unavailable_reason`），而不是让
  请求失败。

决策响应还会独立报告实时投递配置，即 `span_channel_status`（`ready`、`missing` 或
`unknown`）加 `span_channel_reason`。一次成功但零行的 Logs Insights 查询并不能证明 Gateway
tracing 已经配置好:`ready` 要求存在预期的 TRACES 源、XRAY 目的地以及把两者连起来的
delivery。这次探测是只读的;GET 路由绝不修复 AWS 资源。

**没有 trace 投递时，决策标签页读 Gateway 自己的应用日志。** 当 `span_channel_status` 为
`missing`（退款实验的 shop Gateway 就是这样）时，`_with_spans` 改由
`app/services/governance_applogs.py` 接手:只读的 `logs:FilterLogEvents`，读该 Gateway
的 APPLICATION_LOGS 日志组——先按它的投递解析（`DescribeDeliverySources` →
`DescribeDeliveries` → `GetDeliveryDestination`;实验的日志组以实验命名，不是 Gateway
id），否则取 `/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/<gateway id>`——
并列出每次 `tools/call` 的时间、工具、判定、命中的策略与原因。不创建任何资源，也不改动
Gateway。响应用 `decisions_source`（`traces` 或 `application_logs`，界面显示「来自网关应用
日志」）说明来源，`span_channel_status` 保持原值，所以「tracing 未配置」这一事实仍可见。每次
调用会记一条 `Started processing request`（工具名，取自 Java-map 形式的 `requestBody`;参数
绝不复制）和一条 `Policy evaluation completed` / `Policy evaluation denied request`
（`policy.decision`、`determiningPolicies`、DENY 才有的 `reason`、`principal`），以顶层
`request_id` 联接。没有策略引擎的 Gateway 不会记录决策（`app_logs_unavailable_reason:
no_policy_engine`）;日志组缺失或读取被拒同样只是响应上的一个原因而不是错误，指标计数不受
影响。行带 `trace_id` 但没有会话链接:没有 trace 投递，它指向的 span 并不存在。读取有上限
（12 页、3 个日志组、200 行），超出时 `truncated` 为真。spoke 角色模板已授予
`logs:FilterLogEvents` 和那三个投递读取权限（`Observability` 语句，`Resource: "*"`）;运行
Launchpad 的角色若有权限边界，也必须放行它们。

span 通道是需要主动开启的那一半，而且是**按 Gateway** 的:只有在挂接的 Gateway 上启用了
trace 投递之后，AgentCore 才会发出 Policy 决策 span。那是一条 CloudWatch vended-log
delivery（源 `logType=TRACES` → `XRAY` 目的地 → delivery），不是一个 Gateway 设置，所以启用
它从不调用 `UpdateGateway`。`make bootstrap` 会启用共享的 Transaction Search 前置条件，但
刻意不创建这条 Policy 专用的 delivery。`policy_bootstrap.ensure_gateway_traces()` 仍然是
供显式运维工具调用的幂等原语;正常 bootstrap 从不调用它。控制台的投递状态探测是只读的，在
操作者主动开启详细 Policy span 之前，通道缺失都是预期状态。

### Gateway 限流

网关详情的「限流」面板通过 `/api/governance/gateways/{id}/rate-limits` 下的四条同步路由
（`GET` 列表、`POST` 创建、`PUT /{rate_limit_id}` 更新、`DELETE /{rate_limit_id}` 删除）管理
AgentCore Gateway 限流（2026 年 8 月 GA）。封装函数（`list_gateway_rate_limits`、
`create_gateway_rate_limit`、`update_gateway_rate_limit`、`delete_gateway_rate_limit`）放在
`app/services/agentcore/policy.py`，与其他 Gateway 控制面调用并列，显式接收 control client；
列表会跟完所有 `nextToken` 分页。读取对任意 Gateway 可用；所有变更都要求 Launchpad 纳管标签
（`409 governance.gateway_not_managed`，与策略变更同一规则）。

一条限流规则 = 一组固定且有序的**维度键** + 最多 1000 个**条目**；每个条目为每个键给一个值
（`*` 表示任意）并为每个指标给一个速率。`validate_rate_limit_spec` 在任何 AWS 调用之前校验
文档规则，失败返回 `422 governance.rate_limit_invalid` 并带稳定的 `detail.reason`：

| 规则 | `detail.reason` |
|---|---|
| 1–10 个键，每个取自 `targetName`、`toolName`、`qualifiedModelId`、`$.context.jwt.<claim>`、`$.context.iam.principal`、`$.context.iam.sourceIdentity`，不得重复 | `dimension_keys_count`、`dimension_key_unknown`、`dimension_key_duplicate` |
| 1–1000 个条目；每个条目的 `dimensions` 必须恰好是父级键集合，值不能为空 | `entries_count`、`entry_dimensions_mismatch`、`entry_dimension_empty` |
| `*` 只能出现在尾部位置（某个值为 `*` 后，其后每个键都必须是 `*`） | `wildcard_not_trailing` |
| `requests` / `tokens` / `connections` 至少一个，每个指标恰好一个速率配置 | `entry_no_metric`、`rate_config_count` |
| `rate` 0–10 000 000；`requests` 按 `second`/`minute`，`tokens` 仅 `minute`，`connections` 仅 `second` | `rate_out_of_range`、`period_not_allowed` |
| 描述 ≤ 512 字符；更新时不得携带 `dimensionKeys` | `description_too_long`、`dimension_keys_immutable` |

AWS `ConflictException`（同一键集合已有限流规则，或 Gateway 正忙）经共享的 `ClientError`
信封映射为 `409 aws.conflict`。与策略变更不同，这里没有 202/operation 跳转：`PolicyChange`
行（`rate_limit.create` / `rate_limit.update` / `rate_limit.delete`；`before` = 变更前的限流规则
或 `{}`，`requested` = 校验后的载荷，`after` = AWS 响应）在调用前以 `running` 写入、调用后
内联收口为 `succeeded`/`failed`，因此审计视图能列出它，调用中途崩溃也会留下可见的行。面板
明示文档语义——生效速率 = min(服务托管上限，配置值)、约 30 秒内生效、故障放行（fail-open）、
速率 0 拦截全部匹配流量、在 Policy **之前**评估——在客户端镜像尾部 `*` 与周期矩阵规则，并通过
共享 `Btn` 的 `disabledReason` 解释被禁用的操作（未纳管 / Gateway 非 READY / 限流规则非 ACTIVE /
表单无效）。无需 IAM 变更：控制台角色已具备 `bedrock-agentcore:*`。

### 目标同步

网关详情「目标」表的每一行都显示 `lastSynchronizedAt`（AWS 从未同步过则显示 `-`）；对**已纳管**
Gateway 上的**动态 MCP 服务器目标**，还提供「同步」操作。`POST
/api/governance/gateways/{id}/targets/{target_id}/synchronize` 调用
`SynchronizeGatewayTargets(gatewayIdentifier, targetIdList=[target_id])`——服务端会对目标端点
重新执行 MCP `initialize` + 分页 `tools/list`（配置了 Identity 凭证时会带上），目标进入
`SYNCHRONIZING`，随后变为 `READY` 或 `SYNCHRONIZE_UNSUCCESSFUL`。封装函数
`synchronize_gateway_target` 位于 `app/services/agentcore/policy.py`；路由返回 `202` 与目标投影
`{id, name, status, status_reasons, description, listing_mode, last_synchronized_at,
synchronizable, not_synchronizable_reason}`——`gateway_detail` 现在对每个目标返回同一形状，
控制台从不自行推导 AWS 规则。

两道门禁在**任何 AWS 调用之前**执行：Gateway 必须带纳管标签（`409 governance.gateway_not_managed`），
且目标必须可同步，否则返回 `409 governance.target_not_synchronizable` 并带稳定的 `detail.reason`：

| 规则（来自 SynchronizeGatewayTargets 参考文档） | `detail.reason` |
|---|---|
| 必须存在 `targetConfiguration.mcp.mcpServer`——Lambda / OpenAPI / Smithy / connector 的 schema 天然是静态的 | `not_mcp_server` |
| 静态 `mcpServer.mcpToolSchema` 会禁用同步 | `static_tool_schema` |
| `CREATE_PENDING_AUTH` / `UPDATE_PENDING_AUTH` / `SYNCHRONIZE_PENDING_AUTH` 在操作者完成授权前会被拒绝 | `pending_auth` |
| 已处于 `SYNCHRONIZING` | `synchronizing` |
| 其他过渡状态（`CREATING`、`UPDATING`、`DELETING`）；同步要求 `READY`、`SYNCHRONIZE_UNSUCCESSFUL`、`UPDATE_UNSUCCESSFUL` 或 `FAILED` | `not_ready` |

该调用与限流变更完全一致地内联记入审计：一行 `PolicyChange`（`target.synchronize`；`before` =
调用前的目标投影，`requested` = `{target_id, target_name}`，`after` = AWS 返回的目标）以 `running`
写入，再收口为 `succeeded`/`failed`。AWS `ConflictException` 经共享 `ClientError` 信封映射为
`409 aws.conflict`，绝不会变成 500。这里没有 operation 行：同步受理后，只要仍有目标处于
`SYNCHRONIZING`，控制台就每隔数秒重新拉取详情（约 2 分钟后放弃），并在
`SYNCHRONIZE_UNSUCCESSFUL` / `FAILED` 徽标下方显示 `statusReasons`。被禁用的「同步」按钮通过共享
`Btn` 的 `disabledReason` 说明原因（未纳管 / 目标类型 / 待授权 / 已在同步 / 操作进行中）。
不在范围内：列举动态目标的工具（控制面不返回）、创建或更新目标、批量同步。无需 IAM 变更——
控制台角色已具备 `bedrock-agentcore:*`。

### 目标类型

Gateway 目标未必是 MCP 工具提供方：所锁定的 `bedrock-agentcore-control` 模型中，
`TargetConfiguration` 是三路联合——`mcp{openApiSchema, smithyModel, lambda, mcpServer,
apiGateway, connector}`、`http{agentcoreRuntime, passthrough, connector}`（HTTP 直通 /
AgentCore Runtime 目标）和 `inference{connector, provider}`（推理目标）。因此目标投影带有
`kind: {protocol, variant}`，由 `app/services/governance.py` 中的纯函数 `target_kind` 依据 AWS
实际设置的联合成员推导，例如 `{"protocol": "mcp", "variant": "lambda"}`、
`{"protocol": "http", "variant": "passthrough"}`、`{"protocol": "inference", "variant":
"provider"}`。投影刻意保持宽容：空的 `targetConfiguration` 为 `{"protocol": "unknown",
"variant": null}`，锁定模型尚不认识的联合成员映射为 `protocol: <key>` / `variant: null`，
绝不抛异常。详情页「目标」表在「类型」列显示该类型（按 `(protocol, variant)` 于
`governance.targetKind.*` 下本地化，未知组合回退为等宽的 `protocol/variant`）；非 `mcp`
目标的「同步」禁用原因会直接点出类型（「……该目标类型为 HTTP 直通」），而原因码仍为
`not_mcp_server`；`mcp` 下除 `mcpServer` 之外的变体保持原有文案。`discover_actions` 不变——
只有 MCP schema 携带工具——因此 `gateway_detail` 还会为每个 `http` / `inference` 目标返回
`actions_uncovered_targets: [names]`，面板以一行提示渲染（「N 个目标不提供工具 schema：……」），
避免把空的「动作」单元格误读为发现失败。

### 策略护栏

Launchpad 有两层内容防护，彼此互补。平台 PII 护栏（`app/services/guardrail.py`，每个工作区
一个 `launchpad-pii` Bedrock guardrail）在调用链中对提示词和最终回答执行 `ApplyGuardrail`
——Launchpad 的智能体直接调用模型，只有这一层能看到它们。**策略护栏**在 AgentCore Gateway
上执行，作用于经过网关的流量：MCP 工具调用与结果，以及推理目标。它们在网关详情的「护栏」
分区管理，由 `app/services/policy_guardrails.py` 负责；封装函数（`register_guardrail_provider`、
`remove_guardrail_provider`、`wait_policy_engine_settled`、API key 凭证提供方调用、
`policy_definition` / `validation_mode`）位于 `app/services/agentcore/policy.py`。

护栏策略在条件中调用护栏**检测**（例如
`BedrockGuardrails::SensitiveInformation(["EMAIL"], ["$.result.content[*].text"])`），并使用
四种效果之一：`suppressOutput`（缓存整个响应、检测一次，命中则返回错误，所有目标类型可用）、
`interruptOutput`（按 1,024 字符窗口检测流式响应，命中时以错误事件结束）、`redactOutput`
（将命中项替换为 `{EMAIL}` 后继续返回）、`redactInput`（目标收到请求前做掩码）。后三者只适用于
推理和 MCP 目标。

2026-12-02 在一个隔离网关（echo Lambda MCP 目标）上实测的事实：护栏语句属于 Dogwood，
`PolicyDefinition` 的 `cedar` 成员会拒绝（`unexpected token guardrails`），因此改用 `policy`
成员并以 `validationMode=IGNORE_ALL_FINDINGS` 提交；`redactOutput` / `redactInput` 返回带
`{EMAIL}` 的结果（HTTP 200），`interruptOutput` / `suppressOutput` 返回 **HTTP 403** 和
JSON-RPC `-32002` `Output blocked by policy: …`；`LOG_ONLY` 不改变响应。检测目录来自
`GetPolicyEngine` 的 `policyInformationProviderConfiguration.providerCapabilities`，不做硬编码。

第三方提供方（`CheckPoint`、`Netskope`、`PromptSecurity`、`Rubrik`、`Zscaler`；
`BedrockGuardrails` 为内置，不可配置）：厂商 API key 存入 Launchpad 自有的 AgentCore Identity
API key 凭证提供方（`lp-guardrail-<provider>-<engine>-<suffix>`），再用 `UpdatePolicyEngine`
注册。AWS 会向厂商发送测试请求校验 key；被拒绝时引擎变为 **`UPDATE_FAILED`**，该提供方仍留在
配置中，会阻塞网关上的所有策略变更——因此 `put_provider` 会回滚（移除新提供方，或恢复之前的
key 与地址），删除刚创建的 key 凭证提供方，并返回 `registered: false` 和厂商给出的原因。轮换 key
时创建新的凭证提供方，厂商接受后才删除旧的 Launchpad 自有凭证提供方。仍有策略调用其检测时
拒绝移除（`409 governance.guardrail_provider_in_use`）。key 只写不读，不会回显、记入审计或写入日志。

IAM：检测使用网关角色的凭证，失败即拒绝。`launchpad-gateway-role`（CDK）和分支工作区的网关
角色（`workspace_iam.gateway_role_policy`）新增 `PolicyGuardrailChecks`
（`bedrock:InvokeGuardrailChecks`，资源 `*`；此前缺失，任何检测都会被拒绝）。厂商 key 通过已有的
`IdentityVault` 与 `IdentitySecrets` 授权读取；`guardrail_iam_preflight` 在实际角色上模拟这些权限，
缺失时分区会给出修复策略。

编写：`GET …/guardrails` 返回提供方、检测目录、四种效果、可指定的动作（含支持的效果与推荐
数据路径）、护栏策略和 IAM 预检；`POST …/guardrails/draft` 按检测的结果类型渲染模板并校验；
`POST …/guardrails/validate` 校验任意语句——两者只读（`perm:project.use`）。提供方的
`PUT` / `DELETE …/guardrail-providers/{provider_id}` 仅限管理员。`validate_statement` 在
CreatePolicy 之前执行有文档或实测依据的拒绝规则，并对仍能创建但会改变行为的陷阱给出警告；
`queue_policy_create` / `queue_policy_update` 同步执行同样的检查，返回
`422 governance.guardrail_invalid` 及问题列表。AWS 仍拒绝时，操作记录在
`after.failure.status_reasons` 中保留服务端原文。

结果识别：spans 中 `aws.agentcore.policy.effects` 给出 `[policy id, effect]`，
`aws.agentcore.policy.guardrails.<category>.scores` 给出命中分数；中断/拦截时根 `InvokeTool`
span 仍为 `ALLOW`（请求已授权），子 Policy span 为 `DENY`，因此行以 `DENY` 计并带 `guardrail`。
指标中 `SuppressOutputs` / `InterruptOutputs` / `RedactOutputs` 以**策略引擎 id** 作为
`TargetResource` 发布，`RedactInputs` 以网关 id 发布，`guardrails.scope` 注明口径；它们不计入
`evidence_count`。Policy Test 与 Chat：`mcp_client` 将带 JSON-RPC 错误体的 403 保留为
`gateway.rpc_error`，`parse_tool_denial` 以 `stage: "output"` 识别 `Output blocked by policy`。

未实测：第三方检测（没有厂商许可——由真实采集的能力夹具和隔离测试覆盖；假 key 验证了
`UPDATE_FAILED` 及其恢复）、推理目标上的流式窗口，以及 `.level == …` /
`Custom(…).allowed()` 模板形式。

## 控制台路由

控制台只有一张 `react-router-dom` 路由表(`frontend/src/App.tsx`),全部嵌在同一个
`<Shell />` 元素之下,由它持有侧栏、顶栏(面包屑)和页脚。各模块是顶层路由,模块内
的子页面走 `?view=` 查询参数,不用嵌套路由。路由表末尾有一条位于 Shell 组**内部**的
`path="*"` 兜底路由:未匹配的 URL(拼写错误、指向已下线子路由的旧书签)会渲染
`pages/NotFound.tsx` — kicker、标题、等宽字体显示的请求路径,以及返回总览的主按钮 —
并保留整套外壳,而不是只剩背景网格。面包屑在 `layout/Shell.tsx` 中推导:路径若与
`ROUTE_PATHS`(`layout/nav.ts`,与路由表保持一致)中任何一项都不匹配,就使用
`nav.notFound`;否则取最长前缀匹配的导航项。新增路由时,`<Route>` 表和 `ROUTE_PATHS`
都要加。

**页面按需加载。** 除首页(index)路由之外，同一张表里的每个模块都是一个 `React.lazy`
边界:入口 chunk 只带外壳——React、路由、i18n、共享组件与 `lib/api` 层——某个路由的代码
只在真正导航到它时才下载。于是 Agent IDE 的 monaco loader、上下文关系图的 `@xyflow/react`、
markdown/highlight 栈以及另外十二个页面都不再出现在首次访问里:入口 chunk 从 1,936 kB
降到约 600 kB（压缩前的 minified 体积），旁边是每个页面各自的 chunk，以及供 Chat 与可观测
会话详情共用的一个 `Markdown` chunk。`Overview` 与 `NotFound` 仍然是静态导入:给首页路由
单独切一个 chunk 只会让第一次绘制多一个往返，而且没有别的页面会用它；兜底页只有几百字节，
却正是一个未匹配 URL 立刻就需要的东西。`layout/RouteChunk.tsx` 就是 Shell 包在 `<Outlet />`
外面的那个边界，位置在 `.view` **内部**，所以侧栏、顶栏与页脚不会发生位移:chunk 还在路上时
它渲染一行已翻译的等宽提示（`routeChunk.loading`），而不是一片空白。若这次 import 失败，
它渲染共享的 `LoadError` 区块，动作按钮为「重新加载」而非「重试」（`routeChunk.failed` /
`routeChunk.reload`，走 `LoadError` 的 `retryLabel` 属性）。这种失败是预期内的、并不罕见:
chunk 文件名带内容哈希，因此在标签页开着的时候重新构建那台机器（生产环境用 `vite preview`
提供已构建的 `dist/`，见 [agent-runbook-prod.md](agent-runbook-prod.md)）就会让已加载的外壳
所请求的那个哈希消失，而重新加载就是全部的修复动作——dev/preview 服务器消失时同理。这个边界
**只**对被拒绝的动态 import 给出该诊断（按各浏览器的措辞匹配错误信息）；页面抛出的其他错误
一律原样重新抛出，因此真正的渲染缺陷仍然像以前那样暴露出来。边界以 `location.pathname` 为
key，所以导航离开即清除上一个页面的失败态，而 `?view=` 的变化不会重新挂载页面。只有内置的
DCV live-view chunk（它本来就是懒加载的，见 `pages/governance/ToolsView.tsx`）超过 Vite 的
500 kB chunk 警告线，`vite.config.ts` 中的 `build.chunkSizeWarningLimit` 只被抬高到刚好覆盖
这一个 chunk（2900 kB），因此入口 chunk 或任何页面 chunk 一旦劣化，这条警告仍会触发。

## 控制台 V2

第二套控制台体验与经典版**并存**：浅色、企业级 SaaS 风格的界面，按客户熟悉的评估工作流设计（顶部产品栏、分组可折叠侧边栏、带「共 N 项」计数的筛选列表页、分步向导、`|` 标题的分区卡片、状态标签）。它位于 `frontend/src/App.tsx` 中独立的 `/v2/*` 路由组，处在经典 `<Shell />` **之外**，有自己的外壳（`v2/V2Shell.tsx`）；两者共享认证、工作区 Provider 与 `lib/api.ts`，因此 V2 的每次读写都走与经典页面相同的后端路由与权限检查。

- **切换。** 选择以浏览器本地偏好保存（`lib/ui-version.ts`，键 `launchpad_ui_version`，通过 `useUiVersion()` 响应式读取）。**V2 为默认界面**：只有存储值为 `v3`（明确点过「试用 V3」，或打开过任意 `/v3` 页面，见「控制台 V3」）时停留在 V3，否则首页 `/` 重定向到 `/v2`。存储不可用或为空时视为 V2（切换仍对当前标签页生效）。**经典版（v1）已隐藏**：V2 顶栏不再提供「返回经典版」，之前点过它而存下的 `v1` 也按 V2 处理，所以 classic 路由总是在 V2（或 V3）外壳内渲染。经典版代码保留，但界面上已无入口。
- **进入控制台前的页面。** 登录／注册（`auth/AuthGate.tsx`）、会话与 Workspace 加载动画以及「未分配 Workspace」提示页（`workspace/WorkspaceProvider.tsx`）使用所选控制台的外观：选择 V3 后使用 V3（`v3/AuthFrame.tsx` + `v3/auth.css`，深色「指挥中心」底色），默认以及选择经典版时使用 V2（`v2/AuthFrame.tsx` + `v2/auth.css`）。登录与注册表单共用一套，类名带上对应控制台的前缀。「未分配 Workspace」提示页在 V3 下有原生页面（`v3/NoWorkspace.tsx`：等待授权状态、退出登录和公开公告列表，均为 V3 面板）；V2 和经典版仍使用内嵌经典公告组件的 V2 页面。
- **V2 中的经典模块。** 经典路由组通过 `App.tsx` 中的 `ConsoleShell` 渲染：默认是经典 `<Shell />`，选择 V2 后改为 `<V2Shell classic />`。因此 `/chat`、`/agents/…`、`/registry` 在两套控制台中 URL 不变，模块间链接无需改动，切换时停留在当前页面（只有没有经典对应页的原生 `/v2` 页面会回到 `/`）。经典页面的样式完全基于 `theme/tokens.css` 中的变量（原先写死的底色与叠加色也改为变量：`--field`、`--code-bg`、`--on-amber`、`--amber-rgb`、`--tint-rgb`、`--bg-rgb` 等）；`v2/v2-classic.css` 在 `body.v2-body` 上把这些变量改指向 V2 配色（使挂载到 body 的提示与弹窗同样生效），并在经典页面的内容容器 `.v2-classic` 下做形状微调。
- **样式隔离。** `v2/v2.css` 的所有规则都限定在 `.v2`（外壳根节点）或 `body.v2-body` 下；后者仅在 V2 外壳挂载期间加到 `<body>` 上，用于屏蔽经典版的深色背景与噪点。经典主题不受影响；V2 使用自己的组件库（`v2/ui.tsx`：按钮、标签、筛选下拉、搜索、表格与分页、卡片、向导步骤、弹窗、抽屉、描述列表、KPI、提示），不复用经典组件。
- **Agent 管理（原生）。** `/v2/agents`（`v2/pages/Agents.tsx`）列出工作区内的 Agent。每行有“对话”和一个“⋯”菜单（`agents/RowMenu.tsx`：编辑、转换、删除或移除），菜单项直接用 V3 的 `rowEntries`，所以两个列表的权限、生产锁定和创建方式规则相同；当前不能用的菜单项会变灰，下面各自写明原因。有智能体在部署时列表会自动刷新，所以行的位置或菜单内容一变，打开的菜单就会关闭。列表默认按表中显示的更新时间从新到旧排列；名称和更新时间可以点表头排序，排序和筛选一样保存在 URL 里（`sort=name|-name|updated`）。部署失败时，状态下面显示 `error_summary`（一句话，不含凭证和地址），完整错误在详情页。`?view=detail&id=` 展示基本信息、五阶段部署流水线与任务日志（部署中自动轮询）、AWS 版本与端点、BYOC 制品、转换来源和知识库；`?view=new` 是创建向导（`v2/pages/agents/AgentWizard.tsx`）。向导完整配置**托管 Harness**，提交的 `AgentSpecInput` 与经典向导为该方式构建的完全一致（目录数据来自 `registryAttachables()`、托管知识库列表与记忆资源）；Strands、其他 Agent SDK 与自带代码转到经典向导 `/agents/new?method=…`，经典向导据此直接打开已预选该方式的配置步骤。编辑、导入与系统预置仍使用经典页面。选择 V2 后，经典的 `/agents` 与 `/agents/:id` 会重定向到原生页面（`App.tsx` 中的 `AgentsRoute`），因此其他模块的链接以及经典向导部署后的跳转都会落到原生页面。
- **在线评估与实验（原生）。** 在线评估配置是评估任务的“持续评估”标签（`/v2/eval/tasks?tab=online`，`v2/pages/online/`，共享规则在 `v2/online.ts`；不再有单独的“在线评估”菜单）。该标签管理全部在线评估配置，包括归属于 Agent、归属于实验（只读）与外部创建的配置，覆盖现有评估配置和历史报告配置。归属于实验的配置按 API 的 `parent` 说明归属：标签显示“A/B 实验”或“金丝雀”，Agent 列回退为该记录的 Agent；详情页写明是哪条记录、给哪部分流量打分（A/B 实验的两组，金丝雀的对照或候选版本），并直接链接到该记录（`parentLink`；记录已不存在时链接到其列表标签），记录已清理或已不存在时另有一行说明这是清理遗留的配置。该标签包括：列表支持按模式、归属、执行状态筛选，默认只显示归属于 Agent 的配置，配置处于 CREATING/UPDATING/DELETING 时自动轮询；详情页（`?view=detail&kind=online&id=`）在评分模式下展示服务端按评估器聚合的结果、趋势与评判记录，在洞察模式下展示定时与按需生成的洞察报告（抽屉查看详情）；新建与编辑表单（`?view=new&strategy=continuous`，复制用 `from=online:<id>`，编辑为 `?view=edit&kind=online&id=`）支持过滤条件，保存时只提交变更的字段（`api.v2UpdateOnlineConfig`，PATCH）。旧的 `/v2/eval/online` 链接会跳转到对应的标签或子页面（`v2/pages/tasks/urls.ts` 中的 `onlineToTasksUrl`），⌘K 面板仍能用“在线评估”搜到该标签。`/v2/eval/experiments`（`v2/pages/Experiments.tsx`）重做了配置实验：列表、`?view=new`（选择 Agent、轨迹就绪度、基线评估）以及 `?view=detail&id=`，每个步骤一张阶段卡片（推荐 → Bundle → 网关/A-B → 流量 → 判定/发布 → 清理），提交的操作与经典页面相同。已清理或失败的实验仍以只读方式展示每个阶段的结果（推荐对比、Bundle、网关/A-B、流量、判定指标、清理记录）：这些都是账本中的产物（`Experiment.artifacts`，按阶段合并写入，清理时不会删除），不依赖读取 AWS。每个实验的推荐选项状态放在 `lib/experiments.ts`，与经典页面共用。运行时金丝雀是第一个、也是默认的标签（`mode=canary`；配置实验标签为 `mode=configuration`，其 `?view=new|detail` 子页面无需 `mode` 即可打开；`v2/pages/canary/`）：包括列表、`canary=new`（选择当前版本 Agent，编辑候选版本提示词或 Studio 代码，并接收实验发布后传来的 `champion=` / `sourceExp=`），以及 `canary=<id>` 详情页：设置阶段加上每个放量档位一张卡片（90/10 → 50/50 → 1/99：发送流量、判定、放量或全量发布，未达显著时需二次确认），另有回滚与清理。**Harness 金丝雀**（`artifacts.kind = "harness"`，`optimization/canary_harness.py`）不铸造候选版本，而是对同一个托管 Harness 的两个已有版本作 A/B：`canary=new` 选择对照版本（默认第一个）与最新版本（`DEFAULT` 已在服务它）对比。Harness ARN 不能作为 `http.agentcoreRuntime` Gateway 目标（该字段校验 `runtime/` ARN），因此 Setup 固定两个 Harness 端点（`ctl<id6>` → 对照，`trt<id6>` → 实验），各用一个 HTTP **passthrough** 目标接入（`protocolType CUSTOM`，经网关角色以 SigV4 `bedrock-agentcore` 签名，端点为 `https://bedrock-agentcore.<region>.amazonaws.com/harnesses/invoke`，`harnessArn` 与 `qualifier` 作为静态查询参数），为专属网关开启追踪投递，并用该端点遥测上的在线评估为每个变体打分（`service.name = harness_<harnessName>.<endpoint>`，日志组 `/aws/bedrock-agentcore/runtimes/<backingRuntimeId>-<endpoint>`，会预先创建，因为 CreateOnlineEvaluationConfig 不接受不存在的日志组）。2026-09-30 实测：客户端把 InvokeHarness 的 JSON 请求体 POST 到 `<gatewayUrl>/<target>/`（加 `/invocations` 会 404；末尾的斜杠不可省略：裸的 `/<target>` 虽然也返回 200，但会绕过 A/B 测试的 `gatewayFilter` `/<target>/*`，所有会话都不会被归属和打分）；网关角色以 harness ARN 上的 `InvokeAgentRuntime` 鉴权（CDK 在 `harness/*` 上授予它和 `InvokeHarness`）；Harness 的 span 带有网关的 `routing_experiment_variant_name`，因此 `GetABTest` 能给出分变体结果。向**两类**金丝雀回放数据集时都改为**成对**进行（`canary_harness.PAIRED_MODE`，`canary_service._paired_traffic`）：每道题同时发给两个端点——Harness 用带 `qualifier` 的 InvokeHarness；Runtime 金丝雀用 InvokeAgentRuntime，`qualifier` 为其 stable（当前版本）或 treatment（候选版本）命名端点，调用因此落在该端点自己的日志组中，由按端点配置的在线评估打分。每侧一个新会话，带金丝雀流量的 runtime user id 和按 Agent 隔离的合成记忆 actor（`scoped_actor(agent, "canary-traffic")`）；同时在途的调用不超过 `TRAFFIC_MAX_CONCURRENCY`，偶发错误重试一次，预算终止时整对跳过，失败的一侧记在该题上。网关的随机分流因此不会再让两个版本拿到不同的题目组合（issue #298：在 90/10 下按权重回放 50 条 prompt，Runtime 候选版本只拿到 2 个会话），也不需要重复回放同一份数据集。只有真实平台流量仍经网关按当前档位的权重分流，因此放量仍能限制真实流量进入候选版本的比例。Runtime 一侧的调用逐次计费：运行时报告用量时按实际 token 计，否则按该 Agent 的单轮估算记一条 `job_estimate`。成对回放上线前记录的 Runtime 轮次（按权重发送、没有 `mode` 的流量记录）仍按 `GetABTest` 判定；在这样的轮次中追加流量会新增一条成对记录，此后判定只读取成对记录。判定按会话 id 从两个变体的在线评估结果中读取分数（每个端点 100% 采样、不按变体过滤），等到 90% 的题两侧都打完分（上限 30 分钟，评审延迟约 10 分钟），再按评估器比较：两侧均值、平均差、候选版本更好/更差/持平的题数（考虑评估器方向），以及双侧配对符号翻转检验的 p 值（非零差值不超过 16 个时精确枚举，更多时用固定种子的蒙特卡罗）；逐题明细随判定保存。两类金丝雀都在创建时选择评估器（`online_evaluators`，默认 GoalSuccessRate + Helpfulness；可选内置评估器和不依赖标准答案、使用数值评分的自定义评审，最多 10 个，不合规时在写入任何记录前返回 400），并可指定一个 `primary_evaluator`，由它单独决定判定的胜负、显著性和样本量——V2 的创建流程总会带上它（默认取第一个选中的自定义评审，否则取 GoalSuccessRate），其余评估器在页面上作为参考。成对分数按评估器 ARN 末尾的 id 归属（自定义评审的评估名称不等于其 id），90% 的等待覆盖所配置的全部评估器，到上限仍无分数的评估器会标为未评分（主判定评估器未评分时判定为 `insufficient-data`）。不指定主判定评估器时，由全部评估器的聚合结果判定（`compute_verdict`）。两种方式下，只有**每一侧**都至少有 `min_n`（3）个样本时才能判出胜负或平局——主判定评估器看它自己的样本数，聚合判定看各评估器中每一侧的最大样本数（它们评的是同一批会话，相加会把 2 个会话 × 2 个评估器算成 4 个）——判定在合计的 `n` 旁同时给出 `n_control` / `n_treatment`；否则为 `insufficient-n`。该门槛与配置捆绑实验共用；此前按合计 `2 × min_n` 判断，对照 47 个、实验 2 个会话也能通过，由 2 个会话的正负决定胜负。成对判定两侧样本数相同，因此需要 3 对。要更多证据，应增加数据集里的题目，而不是增加回放次数。全量发布只改台账（实验版本已是 `DEFAULT`），并且可以在 **50/50** 由成对回放得出 `treatment-wins` 或 `tie` 后直接执行——Harness 金丝雀不论判定来自哪种回放都可以，Runtime 金丝雀在 50/50 由旧的按权重路径得出的判定则不行（`canary_service.early_complete_allowed`，并作为 `early_complete_allowed` 出现在金丝雀 API 输出中，控制台直接读取该规则而不自行推导；平局或不显著的胜出仍需二次确认，对照胜出和证据不足仍被阻止）：成对回放已让两个版本回答了每一道题，1/99 只会把同一批题再回放给同样两个端点，并不增加对比证据。90/10 一档对两类金丝雀同样可选：创建请求带 `start_stage: 1`（`canary=new` 和架构助手第 4 步中的“放量计划”复选框；`canary=new` 默认勾选即先跑 90/10，架构助手第 4 步默认不勾选、直接从 50/50 开始）时，A/B 测试直接以 50/50 开启；`start_stage` 大于 1 返回 422。对 Harness，实验版本已是 `DEFAULT`，90/10 并不限制影响范围，只会让实验组样本很少。对 Runtime 金丝雀，这是有实际代价的可选项，取消勾选时页面会给出警告：A/B 测试一建立，网关路由就会把该 Agent 一半的平台调用送进从未服务过生产的候选版本；在成对回放下，先跑 90/10 只多一轮，不会减少样本。Runtime 金丝雀把该选择存为 `artifacts.start_stage`（仅在大于 0 时写入），Harness 存在 `artifacts.harness` 下。`setup.start_stage` 与 `complete.completed_at_stage` 记录从哪一档开始、从哪一档完成，详情页把范围之外的档位标为已跳过。Harness 金丝雀回滚会重新发布对照版本的行为（按该版本 GetHarness → UpdateHarness，生成新版本），清理还会删除两个 Harness 端点和追踪投递。Harness 金丝雀运行期间，平台对该 Agent 的非流式调用经由其网关（失败时回退到对照端点）。架构助手的“下一步”面板（`v2/pages/assistant/NextSteps.tsx`）把它作为第 3 步（基于该 Agent 在任意数据集上的一次无错误运行生成 AI 优化建议——AgentCore 或 `gepa_lite`，默认最新一次；其他运行生成的建议——包括已接受的——列在下方；接受时先在可编辑的对话框里审阅提示词，再用审阅后的文本以新版本重新发布 Harness）和第 4 步中的“金丝雀实验”（`HarnessCanary.tsx`）。选择 V2 后，经典的 `/evaluation?view=online|experiment` 会映射到这两个页面（`App.tsx` 中的 `EvaluationRoute`：`oe=<id>` 转为“持续评估”的 `view=detail&kind=online&id=`，`oe=new` 转为持续评估的新建表单，`exp=` 转为 `view=detail&id=`）；V2 侧边栏不再进入经典评估页及其分区导航。
- **原生 V2 页面。** 工作台（`/v2`）、Agent 管理（见上）与智能体评估模块：数据中心 `/v2/eval/data`（Agent 轨迹 = 可观测轨迹及轨迹 / 会话详情、数据集及记录编辑，以及“复制所选到新数据集”——按原样复制所选记录，含断言、每一轮与期望工具轨迹，并写入 `metadata.copied_from`——数据处理 Pipeline）、评估任务 `/v2/eval/tasks`（一次性运行，以及“持续评估”标签中的在线评估配置）、评估总览 `/v2/eval/insights`、评估器 `/v2/eval/evaluators`。子页面遵循控制台约定，用同一路由的 `?view=` 状态表示（`view=new|detail|edit|trace|dataset|pipeline…`）。侧边栏其余入口（智能体开发、运行、实验、系统管理）是在 V2 外壳中渲染的经典模块，直到完成原生重做。
- **评估任务按运行方式涵盖两类资源。** 批量评估运行是一次性任务（时间窗口、手选会话或数据集回放，一次性评估；`name` / `description` 存在运行行上），列在“一次性评估”标签（`TaskList`，只含运行；旧在线配置已生成的按需洞察报告也是一条运行，`dataset_name` 为 `online:<configId>`，它只出现在该配置的“报告”面板里）；在线评估配置是持续任务（采样比例、会话超时），列在“持续评估”标签（见上）。新建入口只有一个：顶部的策略切换（`pages/tasks/StrategySwitch.tsx`）在运行向导（`TaskWizard`）与在线评估配置表单（`OnlineEditor`）之间切换，并带上所选 Agent。首页（及其上手清单）与评估总览仍把两者读成同一个 `V2Task` 列表（`v2/tasks.ts`：运行加上 Agent 所属的配置——评估总览只取 scores 模式的配置——其 description 作为任务名），状态统一映射为排队中 / 运行中 / 已完成 / 失败 / 已停止 / 已暂停，并各自打开自己的详情页。一次性任务可选择失败分析和其他评估器；任务详情并列显示失败快照与评分。历史洞察任务仍可查看。运行列表把评估类型放在评估器下方（并提供筛选）；为保持在八列以内，更新时间放在创建时间下方，操作列固定在右侧。
- **数据处理 ·「运行日志」数据源**（`v2/pages/data/LogSource.tsx`，后端 `app/evaluation/pipeline_logs.py`）：Pipeline 可以读取 1–10 个 CloudWatch 日志组而非已观测的轨迹，从而纳入不产生 OTel span（或只写自有 JSON 日志）的 Agent。向导因此多出「格式转换」一步：内嵌在 Pipeline 中的格式转换规则——`genai`（OTel GenAI 内容记录，读取方式与会话对话相同）、`message`（会话 / 角色 / 文本字段）或 `exchange`（输入 / 输出字段），字段一律为 JSON 点路径，不支持用户正则——旁边是 `POST /api/eval/pipelines/preview-logs` 给出的实时预览（原始记录与转换后的会话并排展示、按原因统计的解析失败、字段路径提示），由运行时使用的同一转换器生成。转换后的轮次原样进入轨迹提取器（`log-<session>` 场景、`metadata.source = "logs"`，数据集列表中来源显示为「运行日志」）。日志只能用于构建数据集：AgentCore Evaluation 只读取 OTel span，自定义格式的日志永远不会被直接评估，而是成为在平台 Agent 上回放的问题与参考回答。两种数据源都可以只保存输入（`processing.keep_replies: false`）。
- **数据处理 ·「AgentCore 生成」数据源**（后端 `app/evaluation/generation.py` + `pipeline_routers._run_agentcore`）：`source.type = "agentcore"` 通过 AgentCore `StartDatasetGeneration` 把平台 Agent 的会话转换为场景——FIXED（会话中记录的用户轮次，参考答案从会话复制：开启 `keep_replies` 时每轮 `expected_response`，以及 `expected_trajectory`）或 DYNAMIC（由服务端写出人设 `actor_profile`；只发送多轮会话），可选服务端 PII 脱敏。会话在**本地**挑选（该 Agent 的服务、调用者可见且属于本项目的会话、状态、最新的 `max_sessions` ≤ 25 个，排除最近 10 分钟内仍活跃或已在数据集中的会话），且只以 `selection.identifiers.sessionIds` 发送：按过滤条件生成会把其他用户的私有会话写进共享的 AWS 草稿，而删除生成任务并不会删除它写入的样例。数据源是 Agent 的运行时日志组 + 服务名（`resolve_telemetry`）；只给 `aws/spans` 会报 `SPANS_INCOMPLETE`。目标数据集需要存活的 AWS 副本（已有行先同步；新名称会创建一个空 AWS 数据集，若最终没有保留任何样例则删除），FIXED 写入 `predefined` 数据集，DYNAMIC 写入 `simulated` 数据集。完成后，生成的样例（按 `generationIds` 过滤的 `ListDatasetExamples`）原样存入本地行——其他会话的样例、Harness 内联函数中断产生的无效对话和校验不通过的样例除外，这些也会从草稿中删除，使草稿与本地条目一致。轮询前先持久化生成任务 id；服务重启后仍为 `running` 的运行会在下次读取时继续。`last_run.generation` 记录 AWS 计数、按错误码汇总的错误详情与脱敏摘要。会话也可以来自同一 Agent 的某次已完成的评估运行（`batch_run_id`），并可只取其 **Bad Case**（`max_score`，默认 0.7：任一评判的归一化分数低于该值——即「评估总览」的定义，越低越好的评估器取反）；此时 AWS 通过 `batchEvaluation` 数据源读取这些会话（无需日志组与时间窗口），该运行中未评分或高于阈值的会话会按原因列出并跳过。
- **「日志」数据源**（`v2/pages/tasks/LogStreamPicker.tsx`）：向导通过 `GET /api/eval/agents/{id}/log-streams` 列出 Agent 运行日志组在时间窗口内（默认 7 天）的日志流，并按关键字过滤——匹配日志流名称或日志内容（见数据处理 API）。每一行对应一个会话：代码运行时的 `[runtime-logs-<sessionId>]` 日志流；Harness 运行时按 microVM 命名日志流，则为该会话在 `otel-rt-logs` 中的切片。不属于单个会话的日志流默认隐藏、可切换显示，且不可选择。选中的会话以普通 `session_ids` 运行发起（不调用 Agent），并带 `session_source: "logs"`，列表中数据来源显示为「日志」。
- **评估对象：平台 Agent 或 CloudWatch 遥测。** 任务可以直接基于 CloudWatch 遥测评估一个非平台 Agent（例如未托管在 AgentCore Runtime 上的 Agent，`v2/pages/tasks/LogSourceFields.tsx`）：操作员给出 span 的 `service.name` 与 1–10 个输入日志组——可从 `aws/spans` 中发现的服务里选择（`GET /api/eval/log-services`，同时预填 span 资源属性指向的内容日志组，并标出属于平台 Agent 的服务），也可搜索日志组（`GET /api/eval/log-groups`）。运行以 `log_source {service_name, log_group_names}` 代替 `agent_id`，与 `StartBatchEvaluation` 的 `cloudWatchLogs` 数据源一一对应。只支持被动范围：链路（时间窗口）或日志（这些日志组中该服务的会话，用 Logs Insights 从其 span 中发现——`GET /api/eval/log-sessions`——因为非 Runtime Agent 的内容日志不一定带 `session.id`）；Agent 轨迹、数据集回放与持续评估都需要平台 Agent。ledger 行的 `agent_id` 为 `""`，`agent_name` 为服务名称。
- **结果在界面中展示，而非导出。** 任务详情与评估总览把评估记录（`GET /api/eval/runs/{id}/results`、`GET /api/eval/online/{id}/results`）读成统一的行模型（`v2/results.ts`）：状态、原始分数与**归一化**分数（0–1，惩罚型评估器经 `evaluatorPolarity` 取反）、标签、说明。归一化分数低于 0.7 即为 Bad Case。评估总览汇总（洞察类运行没有分数，不参与汇总）时间窗口内最近 12 个已完成的运行与全部持续任务，提供 KPI、按评估器拆分、筛选、CSV 导出，以及「Bad Case 回流数据集」（调用 `POST /api/eval/datasets/from-sessions`，见数据处理 API）。V2 和 V3 的洞察浏览器分别展示批量评估快照、持续失败模式和历史报告。批量快照按可见运行读取 `GetBatchEvaluation.insightResults`，无需启用 Store。持续模式按授权生产端点的 OpenTelemetry 服务名与洞察 ID 查询。界面只显示区域 Store 的状态，不修改 Store 或加密密钥。失败分析的原始均分是失败会话比例，其失败模式的受影响会话可相互重叠。历史用户意图和执行摘要按原有数据展示，独立的 Intents 功能不受影响。

## 控制台 V3（预览）

深色「指挥中心」控制台，位于 `/v3/*`（`frontend/src/v3/`），与 V2 并存而非替换。它通过与 V2 相同的 `api` / `dlcApi` 客户端、后端路由和权限检查读写——没有 V3 专属的后端接口。

- **切换。** V2 顶栏有「试用 V3」（`data-testid="v2-switch-v3"`），V3 顶栏有「返回 V2」。未存储选择的浏览器访问 `/` 会进入 `/v2`；「返回 V2」会在 `launchpad_ui_version`（`lib/ui-version.ts`）中存入 `v2`，「试用 V3」存入 `v3`；打开任意 `/v3` 页面即视为选择 V3。
- **原生页面。** 指挥中心（`/v3`，见下面的「指挥中心」）、智能体（`/v3/agents`，`?id=` 为单个智能体：页头有「编辑 ▾」/「⋯ 更多」——转换、回滚、删除（需输入名称确认；导入的运行时改为从平台移除）——以及标签页「概览 / 部署与版本 / 访问与集成 / 放行」，保存在 `?tab=` 中）、对话（`/v3/chat`，同一条 `chat_stream` SSE 链路；右侧可收起的检视栏 `?inspect=trace|memory` 显示本会话的链路瀑布图（`GET /api/traces/{session}`）和会话记忆，每轮回答结束后刷新）、放行门（`/v3/gate`：四道门流水线、各判据的区间、签署 / 拦下 / 回滚 / 运行放行门）。
- **指挥中心（`v3/pages/Home.tsx`）。** `readHome()`（`pages/home/todo.ts`，有单元测试）一次读完所有来源，给出清单、件数、提示和没读到的来源；标题和清单都由它画出，所以不会互相矛盾。清单按紧急程度排列：24 小时错误率超过 5%、在线质量低于 50%（与卡片变红的条件相同）、现在仍部署失败的智能体、被拦下 / 无法判定 / 等待中的放行，以及仅管理员可见的收件箱 `action` 与 `warn` 条目。部署中和 `info` 条目放在清单下面的小条里，不计数。所有来源都答复了才会说“一切正常”：失败或只读到一部分的来源（包括超出 24 个智能体上限的放行状态）会被点名，件数改为“至少”。普通成员没有收件箱，只看到后端为其列出的智能体。公告只占一行，可就地展开；工作区没有智能体时才显示智能体生命周期和服务配置。
- **已重做的模块（第一批：智能体开发）。** `/v3/create` 是启动页：场景模板（`GET /api/agent-templates`）和空白开始填入一个托管 Harness 快速表单（名称、提示词、挂载的知识库），提交与 V2 向导相同的 `buildAgentSpec` 输出，然后进入该智能体页面，详情页在部署期间自动轮询；其他方式和非 Harness 场景交给完整的 V2 向导（`?method=` 或新增的 `?scenario=<key>` 预填）。`/v3/registry` 列出记录并置顶待审批队列（就地批准或驳回），每条记录有生命周期线以及 Agent 卡片、MCP 端点、技能来源；注册与编辑仍为承载页。`/v3/knowledge` 以卡片墙展示知识库，详情页有导入流程线、同步/移除/添加数据源、检索演练和文档列表——它承接了 V2 的创建后自动流程（自动首次同步、限时等待后台创建数据源、提供修复），因为在承载表单中创建的知识库会落到这里。`/v3/assistant` 按所处阶段（讨论中、待审阅方案、已批准）列出设计对话，支持共享和 CLEAR（先展示影响范围）；对话的工作视图仍为承载页。`v3TwinOf`（`v3/nav.ts`）把各模块 V2 的列表/详情 URL 映射到对应 V3 页面，侧栏和所有 V2 链接都会落到这里。
- **已重做的模块（第二批：智能体运行）。** `/v3/releases`（开发到运维的发布台：等待审阅的请求排在最前，其后是已批准未执行、进行中和历史；`?id=` 为单个发布的详情，审阅/执行/回滚都需先确认）、`/v3/environments`（智能体 × 环境矩阵，按需与 AWS 核对漂移）、`/v3/observability`（以需要关注的事项开头的仪表盘、会话与链路列表，以及原生的会话与链路视图——瀑布图加 Span 详情——沿用 V2 的 `?view=session|trace&id=`）、`/v3/memory`（概览、短期的参与者 → 会话 → 事件、长期记录与检索、资源；资源编辑器仍为承载页）、`/v3/governance`（「网关治理」：Gateway 及其目标、Policy Engine 模式与近期拒绝记录、工具目录，以及 `?tab=targets` 的工具目标；Cedar 与限流编辑器仍为承载页）、`/v3/connections`（成员自己的 as_user 授权与撤销）、`/v3/costs`（按智能体和按人统计的花费、本月累计，以及 `?view=alerts` 的告警规则）和 `/v3/issues`（问题箱、标准答案与评审人，沿用 V2 的 `?view=` 标签）。每个页面都与对应 V2 页面的调用和权限检查一致；`v3TwinOf` 会把 V2 链接（包括已重做的视图）路由到这些页面。
- **已重做的模块（第三、四批：评估、学习、管理）。** `/v3/insights`、`/v3/intents`、`/v3/data`（链路、数据集、流水线；链路与数据集视图）、`/v3/evaluators`（列表、详情与 LLM 评审/派生/代码评估器编辑器）、`/v3/tasks`（失败优先的运行列表、运行详情，以及与 V2 相同处理 pass^k 和 `confirm_cost` 的新建向导）、`/v3/online`（列表、详情、编辑器）、`/v3/experiments`（实验与灰度看板）、`/v3/standards`（Agent-DLC 全部九个视图；放行门本身链接到 `/v3/gate`）、`/v3/skill-lab`（首页与评估运行）、`/v3/users`、`/v3/workspaces`（列表，以及含初始化、级别、授权、清除的详情）、`/v3/identity`（管理员的连接页与 Gateway 目标）、`/v3/fleet`、`/v3/announcements`、`/v3/videos` 和 `/v3/video-management`。`v3TwinOf` 通过 `v3/nav.ts` 中的 `MODULES` 表映射这些页面，表中按 V2 路径列出 V3 页面已重做的 `view=`。对于状态机庞大、又没有数据可以验证重写的流程（实验/灰度的详情与启动、技能实验室的编辑器与向导、少数结果表与选择器），V3 页面把 V2 组件嵌入 `.v2.v3-host` 容器中使用，从而沿用 V2 自身的检查。仍完全承载的有：智能体向导及智能体详情/编辑/身份、注册中心的注册/编辑/消费者视图、新建知识库、架构助手的对话工作台、记忆资源与数据集/流水线编辑器、Cedar 策略与限流编辑器、Gateway 详情，以及注册工作区。
- **什么算一件要处理的事（`GET /api/inbox`）。** 要逐个处理的各算 1 件：注册申请、失败的部署和任务、待审批的发布。3 天内到期的账号合成一行、只算 1 件（`as_one`），写明数量和最早到期的五个；已经过期的账号只是清单下面的一条提示（`info`），不计数。两者都由 `users.expiry_attention()` 判定：“过期”与登录时拒绝的判断相同，“3 天内到期”与账号管理页的同名筛选和“即将到期”卡片相同，天数只在 `users.EXPIRY_NOTICE_DAYS` 定义（有测试保证页面文字一致）；不含已禁用、待审批的账号，也不含单点登录账号——它们下次登录时会自动续期（`sso_mapping._renew`），账号管理页在该行写明。已归档项目是只读的，管理员也处理不了，它自己失败的部署、任务、待审批的发布和触发中的告警不列出，取消归档后重新出现；它的清除失败仍列出。任务行上的项目往往只是发起时所在的项目：只有 `inbox_failures._PROJECT_JOBS` 里的类型算项目自己的，编码运行时、注册中心默认记录、存储等属于工作区，新增的类型默认也照常列出。
- **新手引导（`v3/onboarding/`）。** 指挥中心上的「启动序列」：工作区就绪 → 首个智能体上线 → 第一次对话 → 第一次评估 → 设置放行门，每一步都根据实际存在的数据判断是否完成（`launchSteps`，有单元测试），而不是靠点击打勾；关闭后按工作区隐藏，全部完成后折叠为一行。首次进入时的「导览」依次高亮一个区域（⌘K、启动序列、要处理的清单、信号颜色、功能模块侧栏、帮助），可用键盘操作、可跳过，只自动出现一次（`launchpad_v3_tour_done`）。「术语解释」复用 V2 的 `glossary.*` 文案：行内 `Term` 提示、术语表对话框，以及 ⌘K 中每个术语一条入口。侧栏沿用 V2 的业务 / 专家模式（`lib/nav-mode.ts`），只是显示筛选，⌘K 和 URL 仍可到达每个页面。顶栏的「?」菜单可重新打开导览、启动序列和术语表。
- **菜单设置（`/v3/menu-settings`，`services/nav_settings.py`）。** 管理员可以把菜单项从**所有人**（包括管理员）的侧栏和 ⌘K 里隐藏。列表存在一条工作区无关的 `platform_settings` 行（`nav_hidden_modules`）里，有三类键：模块菜单项映射到 V3 页面之前的路径（`/v2/skill-lab`、`/v3/costs?view=project`，即 `V3NavItem.railKey`）；固定入口指挥中心 `/v3` 和放行门 `/v3/gate`（`PINNED_HIDEABLE`；智能体和对话不能隐藏）；指挥中心区块启动序列 `/v3?section=launch` 和下一步建议 `/v3?section=turn`（`HOME_SECTIONS`）。`GET /api/nav/hidden-modules` 所有账号可读：除组织管理员外，外壳为每个账号读取它，先套 `withoutHidden()` / `withoutHiddenPinned()`，再做业务 / 专家筛选，并通过 `HiddenNavContext`（`v3/hiddenNav.ts`）把集合交给页面，`V3Home` 据此省略被隐藏的区块（导览会跳过它们的停靠点；启动序列被隐藏时，“?”菜单也不再显示它）。`PUT` 只有管理员可写（`ADMIN_DATA`，组织管理员不行），并记审计 `console.nav_hidden`。只给管理员的菜单项既不在可选范围内，也永远不会被过滤，所以管理员始终能通过菜单设置撤销选择。隐藏指挥中心只去掉它在侧栏和 ⌘K 里的入口，`/v3` 和品牌链接仍能打开它。页面的“快速设置”有两个精确预设，只填充草稿，保存后才生效：**Normal** = `NORMAL_HIDDEN`（`/v2/environments`、`/v2/issues`、`/v2/promotions`、`/v2/eval/standards`、`/v3/gate` 和两个区块），**Full** = 不隐藏任何项；`menuMode()` 只按页面提供的键判断，显示 Normal / Full / 自定义。**默认就是 Normal**：这一行从未保存过（`updated_at` 为空）时，控制台按 `NORMAL_HIDDEN` 显示（`effectiveHidden()`）；保存过之后严格按保存的列表（空列表即 Full）。放行门被隐藏时，指挥中心进入**无放行门模式**：不读取发布状态，去掉放行门相关的文案、发布状态覆盖提示、队列里的放行条目和“发布”列。它和业务 / 专家模式一样只是显示筛选，不是权限：不关闭任何路由，读取失败时什么都不隐藏。V2 外壳的侧栏和 ⌘K 套用同一份列表（以及同样的 Normal 默认值；`navGroupsFor` / `palettePages` 经 `isHiddenEntry` 按菜单项的 `/v2` 路径过滤），所以切回 V2 后被隐藏的菜单项不会再出现。
- **故事线（`v3/story/`，storyline-ux）。** 控制台按 workshop 的故事线组织（定义 → 构建 → 评估 → 发布 → 观测 → 反馈）。步骤是代码常量（`stories.ts` 中的 `AGENT_STORY`）；每一步从唯一的动作表 `NEXT_ACTIONS`（`actions.ts`）引用页面动作，注明由哪个角色完成，并用 `done` 谓词判断 `GET /api/agents/{id}/story` 返回的事实（缓存 30 秒）。当前步是第一个未完成且非可选的步骤；后面的步骤变淡但仍可进入。在此之上：关键操作（判据表发布 / 签署、封存黄金集、评估完成、部署出候选版本、放行报告、签署放行、关闭 Issue）成功后，用停留的**下一步提示卡**取代成功 toast，直到用户关闭；智能体详情页显示**旅程条**（每章一段，显示「继续」或「等待 {角色}」）；带 `?agent=` 进入故事线上的页面时，页头显示**位置提示**（`StoryHeader`）；首页按 `GET /api/me/next-steps` 列出**下一步建议 / 等待别人**（只是建议，不计数）；空状态列出缺少的步骤（`Prereqs`，由 `AGENT_STORY` 推出）；错误信封带 `next` / `needs`，由 `ErrorCallout` 显示为要去的那一步；Agent-DLC 术语卡片（`terms.ts`）链接到用到该术语的步骤。`/v3/create` 默认打开**选型助手**（三个问题 → 推荐的方式，附原因 / 代价 / 备选，表驱动，见 `pages/create/chooser.ts`）。MCP 服务器与系统预置不在故事线上。启动页的「其他构建方式」面板（`pages/create/OtherWays.tsx`）列出其余的 Strands / SDK / 自带代码 / MCP 路径、助手、Agent IDE 与导入。多智能体流程推荐用 Strands Agent 调用其他 Agent（Agent 工具或委派），备选是上传自己写的 Graph 或 Swarm 代码（BYOC）。面板不链接系统预置；选型助手的「从现成的开始」面板（`pages/create/NewAgentChooser.tsx`）只保留模板市场，系统预置仍可通过 `/agents/new` 访问。
- **在你的后端调用（调用接入）。** 智能体的「访问与集成」页签有一张卡片，给出后端直接在 AgentCore 上调用该智能体所需的一切（`GET /api/agents/{id}/invoke-access`）：每个端点（`DEFAULT`，门控智能体另有 `live` / `candidate`）的 Runtime 或 Harness ARN，最小权限 IAM 策略（对 runtime 与端点 ARN 的 `InvokeAgentRuntime`，或 `InvokeHarness`；可选会话停止与读取记忆），JWT 入站的智能体改为给出 JWT 授权器的要求，以及填好所有取值的 CLI / Python / TypeScript 示例。项目设置 → 集成列出项目的全部智能体，附一份合并策略，可导出 CSV / JSON（`GET /api/projects/{id}/invoke-access`）。策略由后端按账本生成，浏览器从不自行拼 ARN。
- **浮层。** `.v3-reveal` 子元素的动画使用 `fill-mode: backwards` 而非 `forwards`：填充状态的 transform 动画会让每个块成为 `position: fixed` 的包含块，把对话框困在面板里（填充的 opacity 也会覆盖浮层自身的淡入）。`Confirm` / `Dialog` 无论焦点在哪里都可按 Esc 关闭。
- **其余页面在 V3 中承载，而不是跳回 V2。** 选择 V3 后，`/v2/*` 路由经由 `V2Frame`（`App.tsx`）在 `<V3Shell hosted="v2" />` 内渲染，classic 路由在 `<V3Shell hosted="classic" />` 内渲染——URL 和页面模块不变，外壳换成 V3。因此 V2 页面发出的任何链接都留在 V3 内；在承载页上点「返回 V2」只是用 V2 外壳重新渲染同一 URL。V3 已重做的两个 V2 页面会交给对应的 V3 页面（`/v2` → `/v3`，`/v2/chat` → `/v3/chat`；`/v2/chat?full=1` 保留完整的 V2 对话，V3 对话页在需要授权卡片时链接到它）。侧栏在「功能模块」下按 V2 自己的分组（可折叠）列出这些承载页，列表由 `v2/nav.ts` 派生（`v3/nav.ts` 的 `hostedGroups`，由 `v3/nav.test.ts` 保证完整）；⌘K 命令面板（也可按 `/`）可到达所有页面以及每个智能体的对话与放行门，在 zh-CN 下也能匹配英文名称和路由。
- **承载主题。** V2 把用到的每个字面颜色都命名为 `--v2-*` token（见 `v2/v2.css` 中 `--v2-mono` 下方的一组；V2 显示完全不变），`v3/host.css` 在 `.v2.v3-host` 容器上把这些 token 重新指向 V3 调色板，并调整面板、标题和表格样式。classic 的 token（`theme/tokens.css`）在 `body.v3-body` 上重新指向，classic 的品牌琥珀色改为 V3 的薄荷绿，因为琥珀色在 V3 中表示「等待」。V2/classic 的弹窗是页面内的 `position: fixed`，所以承载时 `<main>` 不建立层叠上下文（`.v3-main.hosted`）。架构助手的鱼骨图 SVG 有意保留浅色字面调色板——它同时用作独立的 SVG 下载文件。
- **样式。** V3 的 CSS 全部限定在 `.v3` 之下，所有自定义属性都以 `--v3-*` 为前缀，因为经典版 `theme/` 的 token 和类名（`--ink-2`、`.split`、`.caret`）是全局的，否则会冲突。信号统一使用 `ok` / `wait` / `act` / `info` / `off`。
- **时间戳。** 账本时间戳是不带时区的 UTC；`lib/timestamps.ts` 的 `parseTimestamp` 按 UTC 解析（V2 的 `fmtTime` 也改用它），避免 `new Date()` 把它当作本地时间。
- **检查。** `backend/scripts/e2e_v3_console_browser.py`（无头浏览器、基本只读；`--chat` 会发送一条消息）覆盖切换、所有 V3 页面和 ⌘K。

## 控制台认证与账户

控制台有一个可选的本地账户网关,与 Gateway/Cedar 演示使用的 Cognito 用户以及
`/v1` 的 API-Key 面完全独立;设置 `LAUNCHPAD_AUTH_PASSWORD` 即启用,不涉及任何
AWS 调用。

一个会话 Cookie 背后有两类凭证来源:

- **内置 admin**:来自配置(`LAUNCHPAD_AUTH_USERNAME`,默认 `admin`),没有台账
  行,因此任何数据问题都无法把控制台锁死;该用户名对注册保留;
- **注册账户**:`users` 表中的行,由自助注册创建(`POST /api/auth/register`:
  用户名 + 公司邮箱 + 密码),`role=member`。默认落到 `status=pending`、没有有效期,
  也无法登录(`401 auth.account_pending`);管理员审批通过(`PATCH /api/users/{id}`
  带 `status=active`)后才开始计算 `LAUNCHPAD_AUTH_REGISTRATION_VALID_DAYS`
  (默认 7 天)的有效期。设 `LAUNCHPAD_AUTH_REGISTRATION_REQUIRE_APPROVAL=false`
  可恢复"注册即生效"。密码以 `pbkdf2_sha256`
  加每用户盐存储——仅用标准库,不引入 passlib/bcrypt。"公司邮箱"通过可配置的
  免费/临时邮箱黑名单强制执行,白名单非空时优先生效。

`POST /api/auth/login` 校验任一来源并签发 HMAC 签名的 HttpOnly Cookie,负载为
`version:subject:expiry`——12 小时,且不超过账户自身的 `expires_at`。**角色不放进
Cookie**:授权在每次请求时解析(配置的 admin → `admin`,其余以 `users` 行为准),
因此禁用、降权或到期在下一个请求即生效,无需等 Cookie 过期。Cookie 其余部分是无
状态的,可跨后端重启;修改内置 admin 凭证会使**所有**会话失效,因为签名密钥由其
派生。

**修改密码与新增管理员。** 任何已登录账号都可以用 `POST /api/auth/password`(当前密码 +
新密码)修改自己的密码;管理员可以重置他人的密码(`PATCH /api/users/{id}` 的 `password`),
也可以用 `POST /api/users` 直接创建账号(立即生效,任意角色,包括 `admin`;把已有账号设为
管理员是 `PATCH … role=admin`)。内置 admin 的密码同样可以修改:新密码以 pbkdf2 哈希保存在
`platform_settings` 表的 `auth.admin_password_hash` 行(`services/admin_credential.py`),
优先于配置的 `auth_password`,后者随即失效。格式不正确的行会被忽略;回到配置密码有两条
应急路径:`cd backend && uv run python scripts/reset_admin_password.py`(删除该行),或
`LAUNCHPAD_AUTH_ADMIN_PASSWORD_OVERRIDE_DISABLED=true`(忽略该行)。会话 Cookie 带有账号密码
哈希的指纹(内置 admin 用覆盖哈希,没有覆盖时为空),所以修改密码会结束该账号的其他所有会话。
内置 admin 在用户管理中显示为固定的 `builtin` 行:不能删除、禁用、降级或过期。账号写操作都会
记入 `audit_events`,不含密码。

有两道守卫按顺序执行,回答的是不同的问题。

**这个控制台是否允许处于开放状态?** 未认证的控制台只服务 loopback 调用方,其余一律
`403 auth.open_console_refused`。它按**每个请求**检查而不是在启动时检查,因为请求是
唯一能知道调用方地址的地方——`create_app()` 看不到 uvicorn 的 `--host`,所以仅靠启动
检查会被"直接跑 uvicorn"绕过,而 EC2 主机和容器恰恰就是这么启动的。该检查使用传输层
对端地址,绝不读 `X-Forwarded-For`(可伪造)。在真实 socket 上实测:来自非环回对端的
伪造 `X-Forwarded-For`、`X-Real-IP`、`Forwarded`、`Host` 头全部被拒。残留风险比"信任
localhost"更窄:uvicorn 的 proxy-header 中间件(默认 `forwarded_allow_ips=127.0.0.1`)
会在对端**确实是环回**时用 `X-Forwarded-For` 改写对端地址,因此同主机代理只要设置了该
头,被评估的就是真实客户端并会被拒;只有**不设置**转发头、却在转发远端流量的本机代理
才仍显得像本地。无论哪种情况,该分支在真实生产路径上都不会触发,因为那里认证是开启的。`LAUNCHPAD_ALLOW_OPEN_CONSOLE=true` 表示接受该风险;`create_app()` 与
`start.py` 另外会快速失败,让配置错误在启动时就暴露。

**这个调用方是否允许访问这个路由?** 网关启用后,中间件要求所有 `/api/*` 路由都有活跃
会话,仅放行 `/api/health`、`/api/auth/status`、`/api/auth/login`、
`/api/auth/register`;中间件不管 `/v1/*`,其 `X-Api-Key` 契约保持权威。角色授权则来自
**一张声明式表** `backend/app/core/route_policy.py`,由单个 app 级依赖强制执行:

- 用依赖而非中间件,因为 `scope["route"]` 只有在路由匹配后才写入——这样检查读到的是
  准确的 `path_format`,而不必重新实现路径匹配(在 FastAPI 0.139 的 `_IncludedRouter`
  包装下同样成立,这也意味着枚举路由时必须递归);
- **默认拒绝**:没有登记项的 `/api` 路由会抛 `auth.route_unclassified` 而不是放行,
  因此新端点不可能在未授权的状态下上线;
- `tests/test_route_policy.py` 枚举实际路由并在两个方向上检测漂移,这才是让这张表真正
  可信而非流于形式的原因。

分类原则:**admin** 用于会执行代码、改变已部署或云端状态、签发凭证、或改变治理策略的
路由;**member** 用于读取,以及成员与智能体自身的交互。调用智能体
(`/api/agents/{id}/invoke`、`/api/registry/a2a-demo`)刻意保持 member 可达——这与 Chat
已经给每个成员的能力完全相同,Chat 开着却锁 invoke 保护不了任何东西。

实际效果是 `member` 接近只读。在 `shared`（默认）workspace 中数据**不**按用户隔离，这是有意为之:
所有已登录账户看到同一批 agent、知识库与链路,因此一个能部署的成员同时也能修改其他人的资源。
管理员可以把 workspace 切换为 `isolated`，此后每个成员只能看到覆盖种类中自己的、创建者未知的
以及管理员创建的资源（见「Workspaces —— 成员资源可见性」），其中包括 Agent 及其 A2A 注册表记录
与 `/v1` API 密钥；MCP / 技能注册表记录与 Gateway 在两种模式下都保持共享。
仅管理员可用的模块(`/users`、`/agents`、注册表的注册/编辑)会渲染"需要
管理员权限"面板而不是发出请求;`auth.forbidden` 也映射进了 `apiErrors` i18n 块,因此
任何漏加门禁的界面仍会显示本地化的原因。

这里刻意没有提供关闭这张表的开关——能关掉授权的开关本身就是漏洞。

会话 Cookie 的 `Secure` 与 HSTS 响应头都跟随 `run_mode == "prod"`;
`LAUNCHPAD_AUTH_COOKIE_SECURE=true` 可在开发模式下强制开启 `Secure`。两者都没有硬编码
为开启,因为明文 HTTP 开发源上的 `Secure` Cookie 不会回传,而那里的 HSTS 头会把
`localhost` 粘死到 HTTPS。不设置密码则对 loopback 保持网关关闭(控制台开放、注册返回
`auth.registration_disabled`、`/api/users*` 以隐式本地 admin 身份可达),保持免引导的
本地开发与测试流程。

## 控制台单点登录（OIDC）

登录门开启后，管理员可以让用户通过 OpenID Connect 身份提供方登录（sso 设计 §2；SSO-1，`routers/sso.py`、`services/sso_oidc.py`、`services/sso_mapping.py`）。API 见 [api.zh-CN.md](api.zh-CN.md)「控制台单点登录 API（OIDC）」一节。

- **身份提供方**（`console_identity_providers`，平台级，仅管理员——组织管理员被拒绝，因为映射可以授予管理员角色）。预设模板为 Keycloak、Authentik、Okta、Entra ID、Google 与通用 OIDC 填好 scopes 与声明名。**测试**会重新读取 discovery 与 JWKS，并报告 IdP 是否声明支持 PKCE S256。客户端密钥只写不读：以 Fernet 加密保存，或保存为用 hub 凭证读取的 Secrets Manager ARN。
- **流程。** 授权码 + PKCE S256。`start` 把一次性的 `state`、`nonce` 与 code verifier 写入 `sso_login_states`（10 分钟，服务端），再重定向到 IdP。`callback` 先删除 state 行（重放的回调什么也找不到），用 verifier 换取 token，并用 `joserfc` 在内存中校验 `id_token`：JWKS 签名（仅非对称算法）、`iss`、`aud` / `azp`、`exp` / `iat`（允许 2 分钟偏差）与 nonce。token 从不入库。所有结果都以重定向结束：带会话 cookie 进入控制台，或带 `?sso_error=<code>` 回到登录页。审计：`auth.sso.login`（成功 / 拒绝 / 失败，原因写在 target 中）与 `auth.sso.config.*`。
- **账户。** 按 `(external_idp_id, external_subject)` 查找账户，从不按邮箱，因此在 IdP 侧换绑邮箱无法接管别人的账户；邮箱已被本地账户占用时拒绝（`auth.sso.email_taken`）。提供方的 `account_policy` 为 `jit`（首次登录时创建账户，立即生效，带默认工作区授权，有效期 `valid_days`，每次登录续期）或 `existing_only`（由管理员先创建账户）。邮箱须符合提供方的 `allowed_email_domains`，未设置时按控制台的注册规则。SSO 账户没有本地密码（不能重置、不能修改、不走注册审批）；它的会话戳为 `idp:<id>:<subject>` 加 `session_epoch`。若 IdP 提供 `end_session_url`，登出时一并返回（RP 发起的登出）。
- **映射。** 每次登录都按提供方的组映射设置全局角色、项目角色与项目组角色。只增删由映射产生的成员资格（`sso_memberships`）；管理员手工设置的成员资格或角色优先，用户页会标注差异（「与 SSO 映射不一致」）。访问纪元随之推进，变更在下一个请求生效。
- **不受影响。** 内置管理员始终用本地方式登录（应急入口），`/v1` API Key 与 `/share` 链接不变。
- **部署。** `public_base_url` 必须是浏览器访问控制台的地址：在 IdP 登记的回调地址为 `<public_base_url>/api/auth/oidc/<id>/callback`。生产环境请设置 `LAUNCHPAD_SSO_SECRET_KEY`（Fernet 密钥）；未设置时后端在 SQLite 账本旁创建 `data/sso-secret.key`（0600），须与账本一起备份。见 [setup.zh-CN.md](setup.zh-CN.md)「单点登录（OIDC）」一节。

## 托管知识库（控制台 04）

`/knowledge-bases` 是接地（grounding）层，也是唯一一个背靠 **Bedrock** 而非某个
AgentCore 服务的控制台模块：*托管* 的 Bedrock 知识库就是全托管 RAG——向量库、
嵌入与重排都归服务所有。它由 `backend/app/services/knowledge.py` 拥有（之下是
`bedrock-agent` 控制面与 `bedrock-agent-runtime` 数据面），对外暴露为
`/api/knowledge-bases/*`（`backend/app/routers/knowledge.py`，逐条列表见
[api.zh-CN.md](api.zh-CN.md)「控制台知识库 API」一节）。这里没有知识库台账表：
状态全在 AWS，平台本地只存每个 Agent 上的 `AgentSpec.knowledge_bases` 引用。

**资源模型。** `create_kb` 以
`knowledgeBaseConfiguration.type = "MANAGED"` 与
`managedKnowledgeBaseConfiguration.embeddingModelType = "MANAGED"` 调用
`CreateKnowledgeBase`——索引侧没有任何可配置项——`roleArn` 取工作区资源映射里的
共享引导角色 `kb_role_arn`（该键缺失时 `create_kb` 直接拒绝，提示「run its
bootstrap」）。文档经由 `MANAGED_KNOWLEDGE_BASE_CONNECTOR` 类型的 S3 数据源进入
（`_data_source_configuration`：桶名与 `bucketOwnerAccountId` 放在
`connectorParameters.connectionConfiguration` 下，可选前缀作为
`filterConfiguration.inclusionPrefixes`，解析策略为 `SMART_PARSING`），每个数据源
由 ingestion 作业建立索引（`StartIngestionJob` / `ListIngestionJobs`），检索则是带
`managedSearchConfiguration` 的 `bedrock-agent-runtime.retrieve`。只有
`type == "MANAGED"` 的知识库在范围内：列表摘要不带类型，因此 `list_kbs` 对每个 id
读一次 `GetKnowledgeBase` 并丢弃其余类型；所有按 id 的路径都会走
`_require_managed`，对账号内确实存在的 VECTOR 知识库返回 `kb.not_found`。

**创建返回 `202`，尾巴在请求之外收。** 知识库需要 1.5–3 分钟才离开 `CREATING`，
而它的数据源必须等到 `ACTIVE` 之后才能创建，所以 `POST /api/knowledge-bases` 直接
以 `202` 返回仍处于 `CREATING` 的详情，外加 `source_pending` 描述符；
`_start_source_completion` 在守护线程里轮询 `GetKnowledgeBase`（间隔 10 秒，
截止 15 分钟，自带 client——请求的 client 不能活得比请求更久），一旦知识库转为
`ACTIVE` 就创建数据源。此前的实现是在请求内轮询，被 ~60 秒的代理源超时从中间切断，
浏览器随后的文件上传就静默丢失了。也正因如此，数据源创建有三处可能相互竞争的入口
——创建路径、该后台线程、手动 `POST …/data-sources`——所以 `_create_data_source`
先调 `_find_data_source_at`：它比对每个既有连接器解析出的（桶，前缀），命中就直接
返回，因此同一个 S3 位置不可能产生第二个连接器。客户端轮询
`GET /api/knowledge-bases/{kb_id}`，并在数据源报告 `AVAILABLE` 后自行发起首次
ingestion。

`?view=` 之下挂着两个子页面（`frontend/src/pages/KnowledgeBases.tsx`）；列表是默认
视图，而 `?view=detail&kb=` 指向的 id 若已解析不到，会走共享的失效深链接提示，而不是
永远停在 LOADING。

| `?view=` | 展示内容 |
|---|---|
| `create` | 名称、描述，以及数据源选择器——待上传的文件，或一个既有的桶 + 前缀（`CreateView.tsx`、`SourcePicker.tsx`）。提交时：先创建，再（上传模式下）用 `POST …/files` 推送所选文件，然后直接跳到新知识库的详情页 |
| `detail&kb=<id>` | 概览（id、ARN、更新时间、描述就地编辑、删除）、已挂载的 Agent、数据源——桶/前缀、状态、最近的 ingestion 作业及其统计，以及可折叠的按数据源文档分页（`ListKnowledgeBaseDocuments`，按 token 分页，每行的索引状态还联结了 S3 侧的大小与上传时间）——以及检索 Playground（`POST …/query`，1–100 条结果，带分数与来源 URI）。只要还有动作在进行中，页面每 5 秒轮询一次；对已 `AVAILABLE` 但还没有作业的数据源自动触发首次同步；当一个 `ACTIVE` 知识库压根没有数据源时，给出告警并提供「补建数据源」按钮 |

**数据源。** `_resolve_source` 接受两种模式。`upload` 指向平台 artifacts 桶的
`kb/{kb_id}/` 前缀，也正是 `upload_files` 写入的位置——文件可以先于连接器落地；而
数据源全在别处的知识库会以 `kb.no_upload_target` 拒绝上传。`existing` 取调用方给的
桶与可选前缀，并对两者做校验（`_validate_external_source`）：桶名必须符合 S3 自身
的命名规则，前缀必须是字面路径——因为二者会被直接插进下面的授权 ARN，桶名里的 `*`
或 `/` 会把该授权从一个桶放大到整个账号。

**按知识库的 IAM。** 自带的桶还得让知识库角色读得到，所以 `_create_data_source` 会
调 `_sync_kb_policy`：在 `kb_role_arn` 指向的角色上放一条内联策略
`launchpad-kb-<kb_id>`——`<bucket>/<prefix>*` 上的 `s3:GetObject`，加上桶级的
`s3:ListBucket`，后者在设置了前缀时带 `s3:prefix` 条件（`_kb_policy_document`）。
artifacts 桶会被跳过——引导阶段已经授权过一次。删除时 `_delete_kb_policy` 再把这条
策略摘掉。`roleArn` 本身在创建时并不会被校验，因此错误的 `kb_role_arn` 只会在
ingestion 失败时才暴露。

**删除。** 只要还有 Agent 的 spec 挂载着这个知识库，`delete_kb` 就以
`409 kb.has_attached_agents` 拒绝（阻塞的 Agent 名在 `detail.agents` 里）。
`force=true` 会先跑 `_strip_kb_from_agents`：把该知识库从每个挂载它的 spec 里摘掉，
并且**只**为 harness 类 Agent 重新同步按 Agent 的网关目标——zip/container Agent 本
就没有这种目标，为它们动网关只会*创建*一个永远用不到的目标。随后尽力删除各数据源、
移除按知识库的 `Retrieve` 目标（仅在网关已存在时——删除流程绝不去预置它）、摘掉内联
策略，最后调 `DeleteKnowledgeBase`；仍在 `CREATING` 的知识库会返回
`409 kb.delete_conflict`。已部署的 harness 会保留其过时的提示词段落，直到下一次
重新发布——这无害，因为对应工具已经不再指向那个已死的知识库。

**两条挂载通道，按创建方式选择。** `AgentSpec.knowledge_bases` 最多容纳 10 个
`KnowledgeBaseRef`（`kb_id` 加上反规范化的名称/描述，这样提示词与详情视图都不必再
回访 Bedrock）；spec 校验器允许 `harness`、`zip_runtime` 与 `container`，拒绝 `studio`
与 `protocol="a2a"`。

- **网关通道——方式B（harness）。** `services/kb_gateway.py` 拥有一个共享的 MCP
  网关 `launchpad-kb-gw`（入站 Cognito-JWT 鉴权，出站 `GATEWAY_IAM_ROLE`，连接器为
  `bedrock-knowledge-bases`），上面挂两类目标：按知识库的 `Retrieve` 目标，命名为
  `<kb-slug>-<kb_id>`（每个知识库一个，全局可见）；以及按 Agent 的
  `AgenticRetrieveStream` 目标 `agentic-<agent>`，其 `retrievers` 恰好是该 Agent 的
  那几个知识库，基础模型与重排模型类型都是 `MANAGED`。每个 `ensure_*` 都是按名字
  「不存在才创建」，并且 retrieve 目标在遇到 `ConflictException` 时会接管并发发布者
  的胜者，而不是让本次发布失败。harness 部署器的 **provision** 阶段负责引导网关
  （`ensure_kb_gateway_persisted`，它把 `kb_gateway_{id,arn,url}` 持久化到工作区）、
  确保按知识库的目标、同步按 Agent 的目标，然后重新渲染 `CreateHarness` 请求——首次
  挂载时 `generate` 跑在网关存在之前——并以 `CLIENT_CREDENTIALS` 出站鉴权把它作为
  `agentcore_gateway` 工具挂上。`harness.py::_kb_prompt` 会追加一段
  `## Knowledge bases` 提示词，点名网关的 MCP 工具（`…___Retrieve`、
  `agentic-…___AgenticRetrieveStream`），并要求把每个引用的来源写成以文档标题为文字的
  Markdown 链接。检索结果引用的是 `location.s3Location.uri`——指向数据源私有桶的 https
  地址，控制台从不直接跳转：对话和 Playground 里指向 S3 对象的链接，经
  `GET /api/knowledge-bases/source` 打开；它只为位于可见托管知识库数据源内的对象签发
  5 分钟的 GET（`knowledge.source_link`）。网关是惰性创建的：在第一个挂载知识库的
  harness 部署（或显式的 `POST /api/knowledge-bases/ensure-gateway`）之前，没有任何
  东西会去预置它。
- **直连通道——方式A（container）与 `zip_runtime`。** 不经网关；生成的运行时自带两个
  工具，用 Agent 自己的执行角色直接调 Bedrock 数据面：`kb_search` → `Retrieve`
  （一次相似度检索，不调用基础模型），以及 `kb_deep_search` →
  `AgenticRetrieveStream`（一个规划循环：拆解问题、跨所有已挂载知识库检索——单个知识
  库最多 3 轮、多个最多 5 轮——并返回带引用的答案）。两种方式的一切都取自
  `templates/kb_support.py`，因此不会各自漂移：`mounted_kb_refs` 把知识库字面量烤进
  生成的源码，`kb_prompt_section` 追加在两个工具之间做取舍的提示词段落；容器把它们以
  `mcp__launchpad_kb__<tool>` 的命名空间形式暴露。授权是 `ManagedKbRetrieval`
  （`bedrock:Retrieve` + `GetKnowledgeBase`，由 `services/agent_iam.py` 的按 Agent
  角色收窄到已挂载的知识库 ARN）与 `ManagedKbAgenticRetrieval`
  （`bedrock:AgenticRetrieveStream`，刻意为 `*`——该动作无法按资源收窄），两者都定义在
  `infra/stacks/base_stack.py`；同一对语句也挂在 `launchpad-gateway-role` 上，供网关
  通道使用。

`launchpad-kb-gw` 属于「引导邻接」而非引导创建，因此拆除脚本按名字连同它的目标一起
清扫——见 [teardown.zh-CN.md](teardown.zh-CN.md)。

## AWS Context

`/v2/aws-context` 和 `/v3/aws-context`（`frontend/src/v2/pages/AwsContext.tsx`）展示工作区的
**Agent Context**（见 GLOSSARY.md）。Agent Context 是 AWS Context 的资源，由已连接的数据库
（AWS Glue 数据目录、Databricks、Snowflake）和文档（Bedrock 知识库）构建而成，是一张包含实体、
关系和本体映射的上下文图谱。事实来源是 AWS，台账不存任何数据。Agent Context 及其连接和策展都在
AWS 控制台中创建和维护，本页只做读取。

- **范围**：只列出工作区所在账号和区域的 Agent Context（`ListAgentContexts`），不支持通过资源策略
  跨账号访问，也不支持跨区域访问。所有调用都使用工作区自己的凭证
  （`WorkspaceContext.client("context")`），不涉及成员 token，所以工作区成员都能看到全部
  Agent Context，与知识库、网关的做法一致（ADR 0003）。
- **读取**（`services/aws_context.py`，所有预览版 API 的结构都只出现在这个模块里）：列表返回摘要。
  详情调用 `GetAgentContext`，并用 `GetConnection` 解析每个连接映射，得到名称、状态、数据源 ARN、
  路径段和本体 id；读不到的连接保留原映射，并给出 AWS 错误码。详情还会显示 `mcpServerUrl`
  （缺省时回退为 `https://context-mcp.<region>.api.aws/mcp`），这是 Agent 访问
  Agent Context 的端点。
- **演练场**（`POST /api/aws-context/{id}/playground`，SSE）：用工作区凭证发起一次
  `AgenticRetrieveStream`（读取超时 310 秒，不重试）。boto3 的事件流是阻塞的，由一个工作线程读入
  队列；AWS Context 没有输出时，每 15 秒发送一条 `: keep-alive` 注释。后端对事件流做如下归一化：
  - trace 事件 → `step`（`Planning` / `Retrieval`，包含事件标识、时间、计划查询和检索器标识）；
  - `responseEvent` 分片 → `token`；
  - 最终的 `result` → `done`（回答、引用，以及按类型和标识去重后最多 100 条检索来源，每条摘录不超过 400 字符）；
  - 模型定义的流内异常和其他失败 → `error`（`aws_context.*`）。

  回答有时只出现在 `result` 里，没有任何 `responseEvent` 分片（2026-12-05 实测）。控制台会把已回答的
  轮次作为 `messages` 历史一并发送（最多最近 10 轮），并为每段对话附带一个 `sessionId`。该路由
  计费（`SOURCE_AWS_CONTEXT`），计入调用者所在项目的预算。
- **连接下钻**（`POST /api/aws-context/{id}/schema`）按连接标识检索已索引的表或文档，再沿
  `HAS_COLUMN` 关系读取列。结果取决于 AWS Context 的索引和排序。该接口与演练场一样需要
  `project.use` 权限并受项目预算控制。全屏图谱使用本轮已有结果展示来源关系和引用路径。
- **权限**：hub 凭证是管理员级别（见 setup.md）。spoke 工作区角色的模板 v6 为本账号的 Agent
  Context 增加了 `SearchAgentContext` 和 `TraverseAgentContext` 权限，保留原有的
  `AwsContextRead`：`ListAgentContexts`、`GetAgentContext`、`GetConnection` 和
  `AgenticRetrieveStream`，资源为 `*`，因为列出操作是账号级的。Agent 不使用这个角色，而是用自己的
  执行角色读取所绑定的 Agent Context（ADR 0003）。
- **绑定 Agent**（`AgentSpec.agent_context = {agent_context_id, name, tools}`，
  `templates/agent_context_support.py`）：Harness、HTTP `zip_runtime` 和 Claude Agent SDK
  `container` 可以绑定一个 Agent Context。`studio`、`byoc`、A2A 运行时，以及带
  `code` / `code_bundle` 的 spec 都会被拒绝（`agent_context.unsupported`）。一个 Agent
  只从一个来源读取业务上下文，所以这个字段与旧版 `context_layer` 互斥。创建和重新发布时，
  保存路径（`aws_context.bind_agent_context`）在以下情况返回 422：
  - Agent Context 在工作区所在的账号和区域中不存在或不是 ACTIVE
    （`agent_context.not_found` / `.not_active`）；
  - 工作区让所有 Agent 共用一个执行角色（`agent_context.shared_role`）。

  检查通过时，保存会从 AWS 刷新 `name`。Agent 用自己的执行角色以 `context-mcp` 签名
  （ADR 0003），不需要成员授权，所以 `/v1`、评估回放、灰度和委派都和其他 Agent 一样能用。
  三种方式都按 AWS 的
  [SDK 与框架指南](https://docs.aws.amazon.com/context/latest/userguide/sdks-and-frameworks.html)
  接入：
  - **Harness**：挂载 `remote_mcp` 工具 `aws_context`，出站认证为
    `outboundAuth.awsIam {service: context-mcp, region}`，不需要代理。`allowedTools` 只列出
    已开放的工具（`@aws_context/aws_context_context___<Op>`），不会放开整个服务器，因为它
    也提供写类工具。登录用户那一轮的 tools override 会读回已部署的配置，所以不会丢掉这个工具。
  - **Strands**：`agent_context_tools.py.tmpl` 每一轮打开
    `strands.tools.mcp.MCPClient(aws_iam_streamablehttp_client(...))`，只保留已开放的工具，
    出错时不影响这一轮。依赖固定为 `mcp-proxy-for-aws>=1.8,<2`：2.x 需要 mcp 2，而 Strands
    镜像把 mcp 限制在 2 以下。
  - **Claude Agent SDK**：`mcp_servers.aws_context` 是 stdio 代理 `mcp-proxy-for-aws-cli`
    （`--service context-mcp --read-timeout 310 --tool-timeout 360`），`allowed_tools` 精确到
    工具。镜像把 `mcp-proxy-for-aws-cli==2.0.0` 装进独立的虚拟环境 `/opt/mcp-proxy`，而不是
    运行 AWS 示例里的 `uvx …@latest`，所以冷启动时不需要下载。这个 MCP 服务器配置在运行时
    生成，这样才能把运行时的 `AWS_*` 凭证变量放进 `env`。

  IAM：每个 Agent 的策略 `AgentContextRead` 授予
  `arn:aws:context:<region>:<account>:agent-context/<id>` 上全部四个 AWS Context 读取操作，
  外加 `context-mcp:InvokeMcp`。只授予 `AgenticRetrieveStream` 不够，因为智能检索会以调用方
  身份执行搜索、遍历和 SQL（2026-12-05 实测报错 "missing context:SearchAgentContext"）。已开放的
  工具只决定模型能调用哪些。

  另外，如果连接没有配置 data access role，AWS Context 会**以调用方身份**读取它的数据源。
  因此保存时，`aws_context.resolve_sources` 会写入由服务端维护的 `agent_context.sources`：
  - 知识库 → `AgentContextKb`（对该知识库的 `bedrock:Retrieve` 和 `GetDocumentContent`）；
  - 映射范围内的 Glue 数据库 → `AgentContextGlue`（对目录、数据库和 `table/<db>/*` 的
    `glue:Get*`），以及对其表所在 S3 前缀的 `AgentContextS3Read` / `S3List`。

  没有授权的连接会记在 `agent_context.skipped` 里，并说明原因：
  - 由自己的 data access role 读取；
  - 含 Lake Formation 表，需要单独的 Lake Formation 授权，平台不代为授予；
  - Snowflake 或 Databricks，按登录用户读取。

  客户端提交的 `sources` 会在保存时被覆盖；连接变更后需要重新发布。Agent Context 不按项目
  隔离，所以隔离项目的权限边界允许对 `agent-context/*` 执行读取操作，并且只放行该项目各 Agent
  已写入的那些数据源。三种方式都会追加同一段提示词
  `## Agent Context (AWS Context)`，按 AWS 指南的要求写明 `agentContextId`；从 Harness
  读回的提示词由 `strip_generated_prompt` 去掉这一段。绑定了 Agent Context 的 Harness 不能
  转换为运行时，因为导出的代码会丢失这个绑定。详情页列出已绑定的 Agent，并提供
  "用它创建 Agent"，会把向导的 `agent_context` / `agent_context_name` 预先填好。
- **旧版 COA 上下文层不再接受新绑定**：创建时带 `context_layer`，或者给原本没有绑定的
  Agent 重新发布时加上它，都会返回 `422 context_layer.legacy`。已经绑定的 Agent 可以照常
  重新发布。向导里的 COA 卡片只用来显示已有的绑定，AWS Context 卡片提供单向的
  "改用 AWS Context"。COA 命名空间页面不再提供"挂载到 Agent"。
- **导航**："AWS Context" 取代了构建分组中上下文层原来的位置，也出现在精简侧边栏中。下面的 COA
  上下文层改名为 **COA 上下文（旧版）**，路由不变，只在专家模式中显示。

## 上下文层（COA）

> **旧版**：控制台现在把这个页面标为"COA 上下文（旧版）"。已有 Agent 保留 COA 绑定，新功能请改用
> Agent Context（见上文 AWS Context）。

`/v2/context-layer` 把工作区连接到一个 **COA**（Context Ontology Accelerator）部署——一个
独立部署的产品，提供受治理的指标、归纳出的本体、文档知识图谱，以及对源数据受访问控制的
SQL。Launchpad 从不部署或销毁 COA，也从不创建 COA 用户、授权或命名空间：编写工作留在 COA
控制台（页面提供跳转链接；COA 禁止被内嵌）。所有读取都**以当前登录成员的身份**进行，因此
Agent 能看到什么由 COA 的逐用户授权决定。

- **连接**（`services/context_layer.py`，管理员）：在 COA 区域（`replace(workspace,
  region=…)`，可与工作区区域不同）读取 SSM `/<prefix>/*` 和 `<prefix>-<env>-{api,web,auth}`
  栈输出；拒绝跨账号部署、缺少 Agent OAuth 客户端或运行时未 READY 的情况；然后为 COA 的
  Agent 客户端创建或采用 OAuth2 Connection，并确保控制台工作负载身份
  `launchpad-console-<workspace>`。`context_layers` 行（每个工作区一行）只存标识。
- **令牌**（`services/context_layer_tokens.py`）：成员的 COA 令牌只来自令牌库，经由控制台
  工作负载身份获取，只存在于进程内存和发往 COA 的请求中——即
  [identity.md](identity.md) §7.7 记录的托管例外。
- **Agent**（`AgentSpec.context_layer = {namespace_id, namespace_name, via?}`；纯函数在
  `templates/context_layer_support.py`）。`via` 为直连（默认值，从不存储）或 `"gateway"`
  （见下文的托管 COA 网关）：
  - *Harness*：部署时只追加一段提示词（命名空间 id 与工具指引），不部署 COA 工具。每轮控制台
    对话（`services/invoke.harness_turn_overrides`）重新读取已部署的工具，追加一个指向 COA
    MCP 运行时、携带成员 bearer 的 `remote_mcp` 服务 `coa`，并在 `allowedTools` 中加入
    `@coa`。尚未授权时，该轮就是一个 `auth_required` 事件，InvokeHarness 不会执行。
  - *经 Gateway 的 Harness*：部署时把托管网关挂载为 `launchpad_coa_gw`（与其他信任工作区用户的
    网关一样使用 M2M 出站认证），选中 `@launchpad_coa_gw`，并在提示词中把工具称为
    `launchpad_coa_gw_coa___<tool>`。每轮控制台对话先过网关的授权关，再把该挂载替换为携带成员
    用户池 JWT 的 `remote_mcp` 服务。无法替换的一轮对话直接拒绝
    （`context_layer.gateway_unavailable`）。COA 工具出现在 `GetHarness` 中，代码视图也会列出。
  - *Strands*（HTTP `zip_runtime`）：每个部署阶段都基于 `context_layer.deploy_spec` 构建，它把
    引用展开为该层 Connection 上的一个 `as_user` MCP 工具并追加提示词——模板、执行角色、
    环境变量与返回 URL 白名单都读取这一次展开，存储的 spec 只保留引用。烘焙进代码的这个工具带
    `gates_turn` 标记：成员尚未授权时，生成的运行时只发出 `auth_required` 授权卡片并结束该轮，
    不调用模型——与 Harness 的结果一致。其他 `as_user` MCP 服务在授权前只是本轮不可用，模型照常
    作答。已部署的运行时在下次部署后生效。
  - *经 Gateway 的 Strands*：展开时不添加任何工具。托管网关的 URL（只来自账本）以
    `CONTEXT_GATEWAY = {"url": …, "tools": "coa___*"}` 的形式烘焙进 `main.py`，与 launchpad-gw
    客户端并存；提示词把工具称为 `coa___<tool>`。每轮控制台对话先在后端过网关的授权关
    （`invoke._runtime_gateway_gate`），再把成员的用户池 JWT 作为载荷的 `gateway_access_token`
    发送；运行时用它从网关加载 COA 工具，没有 M2M 兜底。代码视图会显示 `CONTEXT_GATEWAY`。
  - `/v1`、评估回放、金丝雀／A-B 实验与 Harness 转换都拒绝挂载 COA 的 Agent：它们都没有可代表
    的控制台用户。
- **模块**（`routers/context_layer.py`，页面 `frontend/src/v2/pages/ContextLayer.tsx` 与
  `contextLayer/`，仅在专家模式导航中出现）。状态只读取一次，由三个 `?view=` 子页面共用：
  - *概览*：部署卡片（实时运行时／回调／Agent OAuth 探测）、成员本人的授权（授权／撤销）、
    COA 允许其查看的命名空间，以及 COA 自身的 `/system-health`
    （`GET /api/context-layer/health`）。管理员在此连接、重新连接或断开。未连接时，成员会被
    提示联系管理员；未授权时，显示授权入口且**不调用 COA**；没有命名空间时，说明授权由 COA
    管理员授予，并附 COA 控制台链接。
  - `namespace&id=<uuid>[&tab=sources|metrics|ontology]`：COA 所呈现的命名空间，分为数据源
    （类型、状态、表数）、受治理指标（单位、同义词、各方言表达式）和本体类（每个本体一次
    `graph/ontology-overview`，最多并发读取 8 个本体，每个 200 个类）三个标签页。每个标签页
    都深链到对应的 COA 控制台路由（`/namespaces/{id}/sources|metrics|ontology/graph`）：编写
    工作留在 COA。“挂到 Agent”会打开 V2 创建向导（新建 Harness 或 Strands Agent），或打开
    已有 Agent 的编辑器，并预填 `context_ns`／`context_name`；保存即普通的创建／重新发布。
  - `playground[&ns=<uuid>]`：每次向 COA 的 **Serve 运行时**提一个问题
    （`services/context_layer_playground.py`）。后端以 `stream: true`、成员的 bearer 和按成员
    + 命名空间固定的运行时会话 id（`lp-` + 40 位十六进制）代理
    `POST <serve invocations URL>`，并把 COA 的帧规范化为 `step`、`token`、`done`（答案、
    层级、置信度、最多 200 行结果、供下一轮使用的 COA `sessionId`）和 `error`
    （`context_layer.*`）事件；COA 静默时发送 `: keep-alive` 注释。后端从不设置 COA 的
    `includeDebugInfo`，也从不转发生成的 SQL（`queryUsed`）：COA 默认不返回它，因为它会暴露内部
    schema。未授权时只有一个
    `auth_required` 事件，与 Chat 的授权卡片相同。上游是响应生成器内部的
    `httpx.AsyncClient` 流，客户端断开时会关闭到 COA 的连接。读超时为 180 秒，COA 自身预算为
    170 秒。
  - COA REST 读取（`services/context_layer_api.py`）返回白名单投影
    （`schemas/context_layer.py`），从不透传。错误映射：COA 401 → `context_layer.reauthorize`
    （409），403 → `forbidden`，404 → `coa_not_found`，429／5xx／超时 → `upstream`，最多附带
    200 个字符的 COA 原始消息。
- **体验账号**（`services/context_layer_demo.py`）：多数成员没有 COA 账号（COA 用户只能由管理员
  创建），因此由运维用 `samples/coa-demo/demo_account.py` 创建一个共享的只读账号（Cognito 用户 +
  用户组 `launchpad-demo`，COA 授权给用户组，重建用户后仍然有效），并把
  `{username, password, sub}` 作为 SSM SecureString 存在 COA 区域的 `/<coa prefix>/launchpad/`
  之下。管理员在连接表单中填写参数名；账本行只存参数名，后端从不创建或修改 COA 用户。
  - 任何成员都可以在“我的授权”或该层 Connection 的 Chat 授权卡片上查看它
    （`POST …/demo-account/reveal`，`no-store`，按成员记录日志），然后通过普通授权流程，在 COA
    自己的登录页输入：Launchpad 从不代任何人登录，也从不悄悄回退到体验账号，每个成员各自保留
    自己的令牌库绑定。无论选择哪个账号，授权请求都不带 `customParameters`：令牌库按它们区分令牌，
    带 `login_hint` 完成的授权会落入令牌代理、Harness 覆盖、试用台和所有 Strands 运行时都读不到的
    令牌库槽位。因此 COA 登录页不会预填任何内容，请用面板上的复制按钮。
  - 浏览器中仍有 COA 会话时，会以该用户静默完成授权（COA 的经典托管登录页会忽略 `prompt=login`，
    而 Launchpad 本来也无法发送它）。
    因此状态会把令牌库中令牌的 `sub` 与体验账号的比较（`authorization.identity: demo | own`），
    页面引导切换：撤销、退出 COA 登录（`sign_out_url`，即 COA Web 客户端的 `/logout`，会清除该
    域名下所有客户端的会话）、重新授权。如果授权结果不是所选的账号，会自动打开这份引导。
  - 密码只存在于 SSM、后端内存（最多 300 秒，轮换后的密码 5 分钟内生效）、查看接口的响应，以及
    面板打开期间成员的浏览器中。`/<prefix>/launchpad/` 范围限制保证查看接口无法读取其他密钥。
- **托管 COA 网关**（`services/context_layer_gateway.py`，经 Gateway 接入）：按 Agent 选择启用
  （`context_layer.via = "gateway"`，即向导中的“接入方式”，仅在网关启用时可选；支持
  Harness 与 Strands），默认仍为直连。管理员在概览页的网关卡片上为每个
  工作区启用一个网关 `launchpad-coa-gw`，它与 `launchpad-gw` 相互独立，后者从不被修改。
  - `PUT /api/context-layer/gateway` 幂等且可续做。它先以管理员的控制台 COA 令牌读取 COA 的
    `tools/list`：未授权时返回 409，不创建任何资源。然后确保网关存在（MCP `2025-11-25` +
    `2025-03-26`，工作区用户池上的 CUSTOM_JWT，允许控制台与 M2M 客户端，因此满足
    `user_gateways.trusts_workspace_users`），把控制台返回 URL 加入网关自身的工作负载身份，并确保
    一个目标 `coa`：指向 COA 的 MCP 运行时，带**内联**工具 schema，出站为基于该层 Connection 的
    `OAUTH` `AUTHORIZATION_CODE`。没有内联 schema 的 3LO 目标会停在 `CREATE_PENDING_AUTH`。
  - 账本只存 `resources["gateway"] = {gateway_id, gateway_arn, gateway_url, target_id}`，网关一经
    创建就写入。`GET …/gateway` 从 AWS 读回状态、工具、MCP 版本、返回 URL 白名单与漂移
    （`issues`）；`GET /api/context-layer` 只带 `gateway: {enabled, gateway_id}`。
  - “刷新工具”把 COA 的工具重新写入内联 schema。删除时先删目标、再删网关，并删除以
    `gw:<gateway_id>` 为键的授权行与待完成会话；仍有 Agent 使用经 Gateway 接入时拒绝删除，网关
    存在时也拒绝断开上下文层。重新连接会保留网关。
  - **授权**（`gateway_turn_auth`，经 Gateway 接入的一轮对话在调用 Agent 之前先过这道关）：以成员的
    用户池 JWT 经网关预检一次 `coa___list_metrics`（MCP `2025-11-25`，`elicitation.url`）。
    JSON-RPC `-32042` 表示尚未授权：记录一条 `gw:<gateway_id>` 上的 `user_jwt` 待完成会话，并在调用
    模型之前返回常规的 `auth_required` 授权卡片。`/auth/return` 用同一个缓存的 JWT
    （`policy_identity.gateway_user_token`）完成授权。其他任何回答都表示已授权，按成员缓存 10 分钟。
    预检失败时放行。
  - 经网关完成的授权存放在网关自己的令牌库槽位中，无法在平台上撤销：撤销会跳过 `gw:` 行，
    我的授权将其标为“不可在平台撤销”，卡片上也会说明这一点（[identity.md](identity.md) §7.7）。
    网关角色需要 `GetWorkloadAccessTokenForJWT`（CDK 与 spoke 工作区的 `gateway_role_policy`
    均已包含）。teardown 按名称清理该网关。
- **限制**：COA 不允许被内嵌（`X-Frame-Options: DENY`），所以所有编写链接都在新标签页打开。
  COA 的 REST 数据层上限为 29 秒，因此提问走流式 Serve 运行时，而不是
  `POST /namespaces/{id}/query`。挂载 COA 的 Agent 在 `/v1` 上返回 409；金丝雀／A-B、评估回放
  与 Harness 转换都会拒绝它们，因为都没有可代表的控制台用户。COA 的开销记在 COA 的账号上：
  Playground 在计费表中是 `FREE`，Launchpad 不计量。

## 记忆控制台(控制台 05)

`/memory` 是共享 `launchpad_memory` 单例的**只读**视图
(`backend/app/services/memory_console.py`,接口位于 `/api/memory/*`)。它与
`app/services/memory.py` 刻意分离:后者位于聊天调用热路径上、保持精简;控制台
模块负责控制面读取、actor 解码、命名空间解析与分页,并从 `memory.py` 导入
`SCOPE_SEP` / `memory_id_or_none`,使分区契约只有一个来源。

**`long_term: false` 时不留下长期记录。** 默认记忆的策略会从写入的每个事件中抽取。平台生成的 Runtime（Strands HTTP 和 A2A、Claude Agent SDK）通过 Memory 会话上的参数钩子（模板中的 `_memory_session`）给每个事件带上 `extractionMode=SKIP`，并跳过长期读取。Harness 的事件由 AgentCore 写入，其 API 没有这个开关。因此，对关闭该标志且没有指定记忆的 Harness，`create_deployment` 会把两个标志都存为关闭（`memory_ownership.without_default_memory`），部署时发送 `memory: {"disabled": {}}`，也不授予记忆权限。指定带策略的记忆会被拒绝（`agent.memory_extracts_long_term`）。回滚传入 `keep_memory`，按旧 spec 原样运行；系统预置不处理，因为 Greenlight 助手保存的是同样的标志，它的专用记忆由部署作业补上。金丝雀对候选版本应用同一规则（`act_setup`），发布到其他工作区时在 resolve 阶段检查映射后的记忆。所有版本共用一个执行角色，因此发布时会保留仍在使用的版本所需的记忆授权（`dlc.releases.memory_specs_in_use`）；回滚到更早的版本时，先补回该版本的记忆授权，再切换 `live`（`agent_iam.allow_version`）。Agent 被移出的项目的记忆只留给之前版本的角色，与镜像的做法相同。没有记忆的 Harness 只在 Runtime 会话存活期间记得对话（默认空闲 900 秒）。对话页会说明这一点（`lib/chat.ts` 的 `useForgotten`），聊天记录和会话还原来自 ChatMessage 台账，评测会话则来自 Runtime 的内容日志。

只读是结构性的,而非界面层的拦截:两个文件中都不存在 `CreateEvent`、
`DeleteEvent`、`DeleteMemoryRecord`、`Batch*MemoryRecords`、
`StartMemoryExtractionJob`、`CreateMemory`、`UpdateMemory`、`DeleteMemory` 的
封装或处理函数,`tests/test_memory_console.py` 会断言这一点。唯一会写的界面——
`resources` 视图——因此放在**独立的一对模块**里(`services/memory_admin.py` +
`routers/memory_resources.py`,由 `tests/test_memory_resources.py` 覆盖):它只管理记忆
*资源*本身(创建/更新/删除),从不触碰事件或记录,控制台模块上的结构性保证保持不变。

| `?view=` | 展示内容 | AgentCore 操作 |
|---|---|---|
| `overview` | 资源配置(id/arn/状态/事件过期/KMS/执行角色)、每条长期策略及其 `namespaces` + `namespaceTemplates`、以及账号内其他记忆资源(标出平台单例) | `GetMemory`、`ListMemories`、`ListActors` |
| `short-term` | actor → session → event 三级下钻;事件以时间轴呈现对话轮次的角色/文本，JSON 载荷（`{json: {content}}`）显示为带标签、可展开的 JSON 块，blob 载荷只显示字节数 | `ListActors`、`ListSessions`、`ListEvents` |
| `long-term` | 解析出的命名空间下的记录,以及带相关度评分的语义检索 | `ListMemoryRecords`、`RetrieveMemoryRecords` |
| `resources` | 账号/区域内的全部记忆(标出工作区默认记忆,以及 spec 绑定了每个记忆的 Agent);创建记忆(名称、描述、事件过期、与引导布局一致的策略选择,以及——目前仅 API 可用——最多 5 个灵活命名空间变量键:CreateMemory `namespaceKeys`,控制台表单通过 `ResourcesTab.tsx` 的 `SHOW_NS_KEYS` 隐藏该编辑器);行内编辑描述与事件过期(7–365 天)——`UpdateMemory` 只发送 `memoryId` 加实际改动的字段,**绝不**发送 `namespaceKeys`(API 文档写明该字段整体替换现有集合,漏掉的键会被删除),随后用 `GetMemory` 读回详情;策略、命名空间变量与执行角色不可编辑,编辑不会被阻止,确认对话框会列出使用该记忆的 Agent(缩短过期窗口会影响它们全部);删除记忆——工作区默认记忆与仍被在线 Agent 引用的记忆受删除保护 | `ListMemories`、`GetMemory`、`CreateMemory`、`UpdateMemory`、`DeleteMemory` |

**约束 spec 可绑定范围的是归属,而不是账号**(issue #55)。spoke 角色在 `*` 上持有 `bedrock-agentcore:*`,否则只要填入 id,账号内任何记忆——包括其他团队的——都可被绑定。`services/memory_ownership.py` 定义*已纳管*:工作区的 bootstrap 记忆,或 `managed_memories` 账本行登记的记忆——该行只在本控制台创建记忆、或管理员纳管(`POST /api/memory/resources/{id}/adopt`)时写入，并记录是谁引入的（见*资源创建者*）。被绑定的 id 必须已纳管且为 `ACTIVE`:在创建、重新发布、转换时检查,`execute_deploy_job` 在任何阶段之前再查一次,因此无论哪条路径启动作业,执行角色授权与运行时绑定都不会见到外部 id。读回路径对绑定了未纳管 id 的旧 spec 直接拒绝,而不是去读它。生命周期路由把未纳管的记忆列为*未纳管*,所有按 id 的路由返回 `404 memory.not_managed`;写操作走可撤销的 `perm:memory.manage`。

**spec 里的技能只是一个待查的名字，不是可以直接读取的位置。** `spec.skills` 存的是 S3 前缀：后端用自己的凭证打包其中的内容（zip、容器），Agent 的角色也能读取它们（Harness、转换得到的 Runtime）。`services/skill_paths.py` 回答两个问题：

- *它是不是本工作区的一个技能？* `parse` 只接受平台自己在工作区产物存储桶中写入的格式：`skills/<name>/`、`agent-skills/<upload>/<name>/`、`system-skills/<name>/<release>/`、`assistant-skills/<digest>/`。上级目录、通配符、`..`、别的存储桶或其他功能的前缀返回 `422 agent.skill_path_invalid`；含有少数 ASCII 字符以外的任何字符也一样，包括空格、不可见字符和编码后的字符。
- *本项目能不能用？* `skills/` 与 `system-skills/` 由 Registry 决定，规则与它自己的列表相同：本项目的记录、共享给本项目的记录，或没有归属且已批准的记录。上传的技能和审批后的副本属于 `skill_paths` 表中登记的项目；记录被删除之后，或管理员把 Agent 移到别的项目之后，技能也靠这张表继续可用。其余一律返回 `404 agent.skill_not_found`，与技能不存在时的回答相同。如果本项目的 Agent 已带有某个技能、而它现在属于其他项目，则会明确告知：`409 agent.skill_other_project`。

每个条目只解析一次。`parse` 把它变成 `SkillFiles`，归属检查、下载和策略都使用这个对象；设置里保存的也是解析后的条目。解析前后都没有步骤会去空格、解码或补全条目。

技能名可以被重新注册，因此归属跟着文件走，而不只看名字。如果目录里还有其他项目的文件，就不能注册到该目录（`409 registry.skill_files_exist`）；空目录视为全新的技能，之前使用者的登记会被清除。被移动的 Agent 保留的是移动时的那条记录，而不是之后同名的记录。

`check` 在创建、重新发布、回滚、转换、启动金丝雀、实验晋级、隔离迁移、架构助手审批、资源映射以及发布的 resolve 阶段运行。`require_known` 在每个部署作业的第一个阶段之前运行，与由谁启动无关。角色策略要么只包含解析得到的前缀，要么不写入。金丝雀回滚从不会被拒绝：有问题的条目不打进包里。升级时会根据 Agent 已在使用的技能填充一次该表。

**角色策略中的取值都是字面量。** 策略从 spec 或请求中取用的每个值（模型、记忆、镜像仓库、挂载、知识库存储桶）都经过 `core/iam_literals.iam_literal`，含有 `*`、`?` 或 `${` 时拒绝。策略里的通配符都是平台自己写的，跟在这些值后面。

`ListEvents` 的载荷条目是一个标签联合：`conversational`、`blob`，以及自 2026 年 8 月
Memory 发布起新增的 `json`（`{json: {content: <任意 JSON 值>}}`）。控制台把每条投影为
`{kind, role, text, parts, blob_bytes}`：`json` 条目的 `role` 保持为 null（它是 Agent 存下的
数据，不是对话轮次），值原样序列化到 `text`，因此 `false`、`0`、`null`、`""`、数组与对象都
按其本身显示——投影检查的是 `content` 键是否存在，而不是值的真假。blob 字节仍不会离开服务端，
平台不认识的联合成员仍被省略。这只是**读取**投影：平台不会写入 JSON 事件。

**抽取不作为控制台视图**。把短期事件变成长期记录是 AgentCore Memory 服务**自己**按资源上
配置的策略异步跑的任务,平台从不触发。`ListMemoryExtractionJobs` 也不是任务历史:它的
`status` 枚举只有一个值(`FAILED`),因此列出的只是 `StartMemoryExtractionJob` 会去重试的
失败积压,健康资源返回空列表。把它做成一个标签页会被读成「什么都没抽取出来」,所以控制台
已移除该视图;`GET /api/memory/extraction-jobs` 仍保留用于排查。

两处投影承担了主要工作。**actor 解码:** AWS 返回的是 `scoped_actor` 构造的复合
`<agent_id>__<human>`,因此 `/actors` 按首个 `__` 拆分,并每页一次批量查询台账
解析 Agent 名称;若 Agent 行已删除,该 actor 仍为 `scoped: true` 但名称为
null —— 因为记忆分区的生命周期长于 Agent。**命名空间解析:**
`ListMemoryRecords`/`RetrieveMemoryRecords` 都要求具体命名空间,所以
`/namespaces` 在服务端把 `{actorId}` 代入每条策略模板,并将仍残留占位符
(如 `{sessionId}`)的模板标记为 `resolvable: false`,而不是把无效命名空间发给
AWS。

记录载荷的形状取决于策略:`SEMANTIC` 在 `content.text` 里存纯文本,而
`USER_PREFERENCE`/`SUMMARIZATION` 存的是 JSON 对象
(`{context, preference, categories}`)。`memory.decode_record_text`(控制台与
Chat 右栏共用)提取可读文本、以 `structured` 暴露解析后的对象、并在 `raw_text`
中保留原始载荷,因此两个界面都不会渲染出一坨序列化对象。

Chat Playground 的「会话记忆」右栏通过 `OPEN IN MEMORY ↗` 深链进入本页
(`/memory?view=short-term&actor=…&session=…`),与它的
`OPEN IN OBSERVABILITY ↗` 对称。`GET /api/chat/{agent_id}/memory` 会回显它实际
读取的复合 `actor_id`,链接直接使用该值:会话记录的 actor 可能与请求 actor 不同,
若在前端自行推导分区,链接会指向一个并不存在的分区。

这里没有 TTL 缓存 —— 与按扫描量计费、耗时数秒的可观测 Logs Insights 查询不同,
`GetMemory` 只是一次快速的控制面读取。所有列表接口都双向传递 `next_token`
(AWS 每页上限 100),概览的 actor 计数只统计一页并显式给出
`actor_count_truncated` 标志,而不是给一个静默错误的总数。在执行
`make bootstrap` 之前,`/overview` 返回 `configured: false`(页面统一渲染的软
状态),其余接口返回 `memory.not_configured`(409);botocore 失败映射为
`memory.unavailable`(502)。

## 可观测模块(控制台 06)

`/observability` 是一个只读的遥测控制台,数据来自三个来源
(`backend/app/services/observability.py`,接口位于 `/api/observability/*`):

| 来源 | 用途 | 方式 |
|---|---|---|
| 旧版 `aws/spans` + 统一的 `/aws/bedrock-agentcore/runtimes/*` 日志组 | 追踪/会话列表、仪表盘计数 + p50/p95 + 分时序列、热门工具、Span 树 | Logs Insights `SOURCE logGroups(namePrefix: ...)`,每个视图一组有界查询 |
| 在线评估结果日志组 `/aws/bedrock-agentcore/evaluations/results/<configId>` | 会话详情的「在线评估」区块(每个配置的分数 + judge 解释) | 一条前缀 `SOURCE` 的 Logs Insights 查询按 `attributes.session.id` 过滤,在缓存的会话构建内作为独立调用执行,失败时降级为 `unavailable` |
| `bedrock-agentcore` 指标命名空间 | 各模型 TOKEN 用量卡片与图表 | `ListMetrics`(发现维度)→ `GetMetricData` 对 `gen_ai.client.token.usage` 求和 |
| AgentCore Memory `ListEvents` + ChatMessage 台账 | 会话对话转录 | 通过 ChatSession 联结(`session_id → actor_id`);优先读取 Memory,并用精确渲染消息台账修复延迟、不完整或历史 actor 分区漂移;解码 harness 消息信封并丢弃工具结果轮次 |

每个视图都由 **60 秒 TTL 缓存**(按视图 + 时间范围)提供服务 —— Logs Insights
按扫描量计费 —— `force=true`(⟳ 刷新按钮)可绕过缓存。时间范围为白名单
(`1h/6h/24h/7d`);trace id(`^[0-9a-f]{32}$`)与 session id
(`^[A-Za-z0-9_\-#:.@]{8,256}$`,`#`/`:`/`.`/`@` 用于兼容外部调用方拼接的
`<ulid>#feishu#<chat_id>` 这类复合 id)在路由层校验,并在查询构造器中**再次校验**后才会
插入 Logs Insights 查询字符串。会话行的归属与时间只看 Agent 自己的 Span：AgentCore 自己写的 Span
（`aws.resource.type = AWS::BedrockAgentCore::*`）同样带着会话的 `session.id`，所以 Memory/Gateway
附带 Span（平台读取对话历史本身就是一次 Memory `ListEvents`）不决定该行的 `service`；它们和
`AgentCore.Runtime` 计费 Span（运行时会话存续期间每个计量周期一个 Span、一个 trace）都不计入
`traces` 与 `first`/`last`。会话里没有这类 Span 时逐级回退；成本、TOKEN 与错误仍汇总全部 Span。TOKEN 求和按框架只选择一个携带用量的 Span:
Strands 统计终端 LLM 操作(`chat` / `text_completion` /
`generate_content`),Claude Agent SDK 统计原生 OpenInference `AGENT`
根 Span。Strands 的 agent 级 `invoke_agent` Span 与框架 wrapper 会重复
子级/provider 用量,因此仍排除。
统一日志组还包含 prompt、OTel event、结构化日志和标准输出；所有基于 Span
的查询都要求存在 `startTimeUnixNano`，避免带 trace 关联信息的非 Span 记录
抬高 trace、延迟、错误、token 或工具调用统计。

成本为**参考估算**，每个数字都带 `cost_source` 标明来源。**优先采用 AgentCore
Observability 自己的估算**（agent cost visibility，2026-12 起预览，us-west-2 / us-east-1 /
us-east-2）：AgentCore 在它计价的每个 span 上写 `attributes.aws.cost.total`（美元，按公开价目，
记录后不再变动）——提供方的模型调用 span（从不写在 Strands 包装 span 或 `invoke_agent` 上，因此
把所有 span 的数字相加，每次调用只计一次，与 AgentCore 控制台的做法相同）、`AgentCore.Runtime`
计算 span（自成一条零时长的 trace，但带 `session.id`），以及 Gateway / Memory / 内置工具 span
（`attributes.aws.client.cloud.resource_id` 指明发起调用的运行时，由 `costs.client_service`
计到它名下）。查询用 `parse` 从 `@message` 中取出数字，而不是直接对字段求和：AgentCore 无法计价的
span 写的是**字符串** `unavailable`，只要有一行该字段是字符串，Logs Insights 的整个 stats 结果就会
变空。只有 AgentCore **未计价**的 LLM 调用 token——非 Bedrock 提供方（Mantle 只有包装 span）、
Claude Agent SDK 容器的手工遥测、AgentCore 不计价的 Nova 模型、启用成本可见性之前或不支持的
区域里的 span——才回退到价格表（`observability.blended_cost`）：`cost_source` 为 `aws`、
`estimate`（仅价格表）或 `mixed`，`cost_partial` 表示存在 `unavailable` span 或无法计价的回退
token。仪表盘把 AgentCore 计价的非模型花费（`cost_by_resource`：Runtime、Gateway、Memory、
Browser、Code Interpreter）在按模型的合计之上只加一次。Runtime / Gateway / Memory 的成本只在该
资源开启了 tracing 投递时出现（AgentCore Harness 自动开启；Runtime 及其他资源需在控制台
*Enable tracing*），否则只有模型调用被计价。V2 可观测性页面在每个成本旁标出来源（`AWS` /
`估算` / `AWS + 估算`，悬停提示说明）。

**只有 Memory Span 的轨迹不是 Agent 轨迹。** Memory 开启 tracing 后，AgentCore 会为每次 Memory
API 调用写一个 Span。Agent 调用内部的 Memory 请求并入该次调用的轨迹；没有 trace 上下文的请求（例如
Launchpad 后端读取会话事件或记忆记录）会成为一条独立、无父节点的轨迹，其 `service.name` 就是
memory id（`launchpad_memory-…`）。轨迹列表和会话列表会丢弃只由 Memory Span 组成的轨迹或会话
（带 `memory.id` 或资源类型为 `AWS::BedrockAgentCore::Memory`，见
`observability.MEMORY_SPAN_FIELD`）；`ROOT_SPAN_FILTER` 也不会把 Memory Span 当作根节点
（`NOT_MEMORY_SPAN`：filter 条件里不能用算术或 `strcontains()`），因此仪表盘的轨迹数同样不计这些读取。
仪表盘的 Agent 数与会话归属一样只看非附带 Span（`_SPAN_ROLE_FIELDS` 的 `s_agent_service`）。
Agent 轨迹里的 Memory Span 仍计入其步数与成本，`cost_by_resource` 仍完整报告 Memory 花费。

价格表回退为 token 数 × `config/launchpad.yaml` 中的 `model_prices`
(每百万 token 的美元价,按子串匹配 `gen_ai.request.model` 或原生
`llm.model_name`;未知模型只显示 token 数,成本为 `—`)。界面以
`≈ / EST` 标注。价格表通过 litellm 的公开
价格文件保持更新(`app/services/model_prices.py`):每日守护线程 + 仪表盘的
「⟳ 更新价格」按钮(`POST /api/observability/prices/refresh`)会为账户遥测中
出现过的每个模型拉取精确条目(含 Bedrock 区域溢价与缓存读写价),刷新运维
维护的短键,未匹配的键保持不动。来源 URL 与周期可配置
(`model_prices_source_url`、`model_prices_refresh_hours`,设 `0` 关闭守护线程)。

**各创建方式的遥测:** Strands(zip/studio)与 harness Agent 原生发射 gen_ai
span。Claude Agent SDK 容器安装 AgentCore 已支持的
`openinference-instrumentation-claude-agent-sdk`,并继续通过
`opentelemetry-instrument python main.py` 启动 ADOT。插桩会把 SDK 的
`query()` 调用记录为 `ClaudeAgentSDK.query`,原生发射 AGENT/TOOL
OpenInference span,并自动发射同 scope 的结构化 content event 承载输入输出消息;
模型、token、缓存 token、成本与工具数据保留在原生 span 上。
运行时用 `using_session(context.session_id)` 包住每次查询,因此原生 span 的
`session.id` 与 Chat、Evaluation、Observability 使用的平台 session 一致,不会
被 Claude CLI 内部 session id 替换。Evaluation readiness 按 span id 配对完整的
原生 span 与自动 content event;Strands 遥测继续使用相同的 root + content 契约。

页签结构:**仪表盘**(5 个统计卡片 + 流量/延迟/TOKEN/工具图表)·
**会话**(列表 → 含记忆转录与会话内追踪卡片的详情)·
**追踪**(可筛选列表 → 瀑布甘特图 + Span 抽屉:含缓存读写的 token 用量、
预估成本、工具 schema、原始属性)。交叉链接:深链
`/observability?trace=<id>` / `?session=<id>`;Chat 的追踪面板可跳到当前
会话详情(`在可观测中打开 ↗`),会话详情也可跳回(`在对话演练场打开 ↗`);
`service.name` 通过台账映射为平台 Agent 名称(`resource_id` 基名匹配,
回退为原始名称)。

**即时评分(SCORE NOW)。** 会话详情可以立刻用 1–5 个 evaluator(内置、第三方托管
或自定义——与运行向导同一份列表)对该会话打分,走的是 AgentCore **数据面
`Evaluate`** API——这是页面的第四个数据来源,也是该模块唯一的"类写入"调用。
`POST /api/observability/sessions/{id}/evaluate` 先对 `SPANS_SOURCE` 运行一条
Logs Insights 查询(`filter ispresent(scope.name) and attributes.session.id =
"<id>" | fields @message | sort @timestamp asc | limit 2000`),把每条
`@message` 解析为 span 文档(非 JSON 的行——与统一日志组共用的 stdout、结构化日志——
会被跳过),再**按 evaluator 逐个、顺序**调用
`evaluate(evaluatorId, evaluationInput={sessionSpans})`(每次调用都是一次 judge
模型推理;每次最多 10 条结果)。封装在 `services/agentcore/evaluation.py`,客户端就是
调用链使用的那个 `bedrock-agentcore` 数据面客户端。契约:同步、**不缓存也不持久化**
(面板会明确提示;台账永远看不到这些结果)、仅会话级(没有 `evaluationTarget`,
没有 ground truth),部分失败以**错误行**返回(每条结果自带
`error_code`/`error_message`)而不是整次请求失败;span 尚未落地的会话返回
**409 `observability.session_spans_missing`** 并附就绪提示(调用完成后 span 需要
几分钟才会到达 CloudWatch)。适合试跑自定义 evaluator 或排查某个会话;需要留档、
可复现的分数请用下文的批量运行。

### 花费归属与阈值告警

**花费。** 仪表盘已经能按 `model_prices` 价格表估算每个模型的花费，但回答不了*是谁花的*。
`services/costs.py` 在同一批 span（`SPANS_SOURCE`，沿用仪表盘的 `_IS_LLM_FIELDS` token
逻辑）上增加两种拆分：**按 Agent**——一条按 span 的运行时服务名分组的 Logs Insights 查询；
**按人**——按会话统计 token，再关联 `ChatSession.actor_id`。控制台从未打开过的会话（直接的
`/v1` 流量、评估回放）进入明确的“未归属”行，而不是被丢弃；与台账中任何 Agent 都不匹配的服务名
仍会列出（`known: false`）并计入总额——导入或已删除的 Agent、同一 AWS 账号上的另一套部署
（prod 与 prod2 共用一个账号）都真实花了钱。所有数字都是估算：每行按其最近一个模型的单价计价，
价格表里没有的模型只计 token、不计金额，并列在 `unpriced_models` 中（没有模型 id 的 token 记为
`(unknown model)`），因此总额不会悄悄偏少。AgentCore Observability 已计价的 span 以其数字代替
价格表（每行带 `cost_source`，见上文「成本」）：一个 Agent 的金额是它按模型的各行，加上 AgentCore
在模型调用之外计价的部分（`aws_component_usd`，其中 Runtime 计算为 `aws_runtime_usd`）；Gateway /
Memory / 工具 span 计到 `aws.client.cloud.resource_id` 指明的调用方运行时名下，而不是网关自己的
服务名。项目预算与 `cost_mtd_usd` 告警所用的本月花费采用同一口径。非 Bedrock 的提供方（Mantle `openai.*`）只产生 Strands
包装 span，而仪表盘的 token 逻辑会把它当作重复项丢弃；没有提供方 token 的行改按包装 span 的 token
计价，与仪表盘按模型统计 token 时的回退规则相同（2026-10-14 在 dev 上实测：30 天内有五个这样的服务
此前显示为 0 token）。按人统计的查询在 1000 个会话的上限之前先按输出 token 排序，因此被截掉的是用量最小的会话，而不是任意一批。
本月至今是从当月 1 日 00:00 UTC 起的相对窗口，最长 720 小时。结果走仪表盘的 60 秒缓存。查询扫描
整个账号，耗时随该区域全部 span 量增长，而不是随本控制台的 Agent 数量增长（2026-10-14 实测：
us-east-1 上 30 天范围耗时 34 秒，查询截止时间为 55 秒）。

**告警。** 一条 `alert_rules` 记录（按 Workspace 隔离）是对平台已能计算的某个值设定的阈值：
`error_rate` 与 `latency_p95_ms` 来自仪表盘汇总，`online_quality` 来自在线评估均值，
`spend_usd` 与 `cost_mtd_usd` 来自花费报表。没有新的遥测通路。关键性质：

- **永远不会触发的方向会被拒绝**（`alert.comparison_never_fires`）：质量是下降才算坏，错误率是
  上升才算坏。创建路由会自动取默认方向。
- **读不到的值记为 `unknown`，绝不记为 `ok`。** 窗口内无流量或查询失败时记为 `unknown` 并附原因。
- **通知的是状态变化，而不是状态本身。** `state` 保存在记录上，持续触发的规则不会反复通知。
- **每次转为 `firing` 都会通知一次，不论是谁先发现的。** 记录状态变化的同一次提交会把它加入该行的
  `owed_notices`（待发通知）；开启通知的检查按从旧到新的顺序发送。因此手动重新检查先发现、进程重启、
  发送失败或地址被拒绝，都只会推迟通知，不会丢失；已经结束的触发会如实说明（“was firing at …”）。
  待发通知保存在规则行上，规则被删除、清除或移动时随之处理。记录状态变化的 UPDATE 以
  该规则没有更新的检查结果为条件，
  发送前要先占用该行（`notify_claimed_at`），因此同时进行的检查（API 调用方与调度器）不会重复记录或
  重复发送。
  - *失败。* 对方没有接受（错误状态码、连不上、URL 被拒绝）时，每次开启通知的检查都会重试，最多
    `MAX_SEND_ATTEMPTS` = 12 次；重新保存 webhook 会重新计数。请求已发出但没有收到响应时不重试，否则
    响应慢的接收端会因为同一次触发每五分钟收到一条；这种情况按已放弃处理，重新保存 webhook 会再发一次。
    发送结果保留在 `last_detail` 中，直到送达或触发结束，不会掩盖告警本身。
  - *主机连不上时*，每个 Workspace 每次检查只尝试一次，因为一次尝试最多会占用唯一的调度线程 15 秒。
    指向它的其他规则留到下一次，不计入尝试次数，因此会依次放弃，每条约一小时。
  - *不再发送的情况。* 触发已经结束，并且已放弃重试、开始时间超过 24 小时（`LATE_NOTICE_MAX_AGE`：
    规则被停用或服务长时间停止），或规则没有 webhook。
  - *唯一可能重复的情况。* 发送结果没能记录下来：进程在提交之前退出，或其他写入占用台账超过一分钟
    （`SETTLE_RETRY_SECONDS`）。占用标记两分钟后失效，下一次检查会再发一次，宁可重复也不丢失。
- **投递方式是一个通用的 https JSON webhook**——Slack 或飞书的传入 webhook 本身就是这种形式，
  因此平台不保存任何渠道凭证。`services/webhook_safety.py` 在保存时和每次发送时都检查 URL（仅
  https、URL 中不带凭证、所有解析地址都必须是公网地址——IPv4 映射的 IPv6 按其 IPv4 地址判断），
  直接连接检查过的地址，不经过环境变量指定的代理，拒绝重定向，每个网络步骤 5 秒超时、整次发送
  最多 15 秒，且从不读取响应体。发送时检查不通过的 URL 不会被调用：记为一次发送失败
  `webhook refused (…)`，其他规则照常进行。已保存但不再合规的 URL 会原样保留，平台不会清除或
  改写，直到管理员替换它。
- **控制台的重新检查不发送通知。** “立即重新检查”调用 `POST /api/alerts/evaluate?notify=false`，
  只记录状态、从不发送，因此打开页面不会惊动任何人；API 调用方不传 `notify` 时按默认值 `true`
  处理，会发送。后台检查即 DLC 调度器的 60 秒心跳
  （`app/dlc/scheduler.py` 的 `evaluate_alerts`，每 5 分钟一次）：它在开启通知的情况下评估
  每个 Workspace 的规则，并通过 `scheduler_claims` 行保证同一台账上的第二个后端进程不会
  重复执行同一次检查。
- **检查途中被删除或修改的规则只影响它自己。** 检查会依次读取每条规则的值，时间窗口较长时每条
  要几十秒。每条规则在读取前后都会重新查询，并单独提交：已删除的规则会被跳过，不会写回，也不会
  发送通知；途中被停用或修改的规则按最新内容判断。台账错误只影响出错的那条规则（响应中的
  `failed`）。部门预算逐个提交，读取下一个部门的花费时不会占用写锁。

花费路由都是 **admin**：按人拆分会暴露谁花了多少钱。修改或评估规则的路由（`POST`、`PATCH`、
`DELETE`、`POST /api/alerts/evaluate`）同样是 **admin**。`GET /api/alerts` 是 **member**：项目中的
任何人都可以读取在监控什么、当前状态和最近一次的值——范围是 Workspace 级规则加本项目的规则——规则只
说明是否配置了 webhook，从不返回其 URL。

V2 页面为 `/v2/costs`（`?view=costs|alerts`）。

### 聊天渠道和分享页只读文字

Slack、飞书渠道和分享页只读文字。文件从不下载，文件名、标识和地址也不会离开适配器；`Inbound.unread`
只记录消息里有文字以外的内容。固定的回答是 `channels.UNREAD_TEXT`，和其他固定回答一样中英文一起发。

| 对方发来 | 回应 |
|---|---|
| Slack：任何文件（图片、语音和视频片段、代码片段），没写评论的转发消息 | 回这句话；不触发对话，不建会话，不调用模型 |
| 飞书：图片、文件、文件夹、语音、视频、位置、卡片、名片、日程分享、任务、投票、视频会议、红包、合并转发，以及以后新增的类型 | 同上 |
| Slack 文字带文件，飞书富文本（`post`）带图片或视频 | 照常回答文字，这句话放在回答前面；同时告诉智能体有它看不到的内容（`prompt_note`，在匹配固定问答之后才加上） |
| 飞书富文本，没有图片和视频 | 标题、文字、代码和链接（`[文字](网址)`）就是问题；@ 别人写成“@姓名”，@ 机器人本身去掉 |
| 飞书的表情贴图、系统消息、日程邀请和日程变更，只有一个表情的富文本，表情反应；Slack 的编辑、删除、加入频道；机器人发的消息 | 不回 |

群和频道里要 @ 机器人才回。飞书的文件消息不能 @ 人，所以群里发文件不会有回应，富文本可以。同一个人在同一个
聊天里，五分钟内只收到一次（`UNREAD_REPLY_EVERY_S`）；同一批的其他文件在计入链接限流之前就被丢弃，所以之后的
提问不会被挡住。没能发出去的回应不算已经回过。智能体已停用对外入口，或这一轮回答失败时，只发那边的固定提示，不再加这句。飞书事件按
`message_id` 去重，这是官方文档的要求：重复推送的 `event_id` 可能不同。分享页也没有上传功能：拖进来的文件不会
被打开，拖入或粘贴文件时页面显示同一句话（`share/files.ts`），不会向后端发送任何内容。给智能体的说明和问题一起发送，
而运行时保存的是它收到的整段内容，所以开启记忆时，这句说明也会进入 AgentCore Memory；控制台的对话记录里没有。

**飞书群里只回答 @ 了这个机器人的消息**，话题里也一样；@所有人、@ 别的机器人、没有 @ 的回复都不算。私聊不需要 @。
应用只有 `im:message.group_at_msg` 权限时，飞书只推送这类消息；有 `im:message.group_msg`（或
`im:message.group_msg.include_bot:read`）时会推送群里的每条消息，而事件只说明 @ 的是机器人，不说明是不是
这个应用的。所以用 `GET /open-apis/bot/v3/info` 查询机器人自己的 `open_id`（`feishu.identify`，不需要额外权限），
再和 `mentions[].id.open_id` 比较。接入时查询一次，保存在 `channel_config.bot_open_id`；以前保存的渠道，在群里第一次
有人 @ 机器人时在后台查询，然后重新读取这条消息（`Inbound.pending`）。查不到时群里一律不回，下次有人 @ 时再试，渠道会带上
`problem {reason: credentials | no_bot | unreachable, code?}`，分享对话框里会显示原因。不是给它的消息在计入链接限流
之前就被丢弃。Slack 不需要这样做：频道里只处理 `app_mention`，Slack 只在 @ 了这个应用时才发送它。

## Workspaces —— 多账号/多区域环境

控制台管理的每一个环境都是一个 **workspace**:一对 `(account_id, region)`（带 UNIQUE 约束），
在台账行（`workspaces` 表）上携带它自己的一整套 AgentCore 资源映射。中枢最初的那个环境作为
保留的 `default` workspace 存续，它的行在每次启动时镜像 `config/launchpad.yaml`;其他所有
workspace 都以台账行为权威，并由一个控制台驱动、可恢复的 **bootstrap 作业**
（`POST /api/workspaces/{id}/bootstrap`，十个幂等阶段:validate-access → iam → storage →
codebuild → cognito → gateway → memory → registry → observability → finalize）来开通。
`validate-access` 会拒绝一个已经承载了别人的 Launchpad 部署的区域，而 IAM 角色只有在带
`launchpad:workspace` 标签时才会被接管。位于**另一个账号**的 workspace 会带上 `role_arn` +
`external_id`:中枢扮演该角色（自动续期的一小时会话，按 `(account, region, role)` 缓存），
并且为该 workspace 发出的每一次调用——bootstrap、CodeBuild 构建、invoke、CloudWatch 读取
——都用它签名。spoke 角色以纯 CloudFormation 形式提供
（`infra/spoke/launchpad-workspace-role.yaml`）;开通流程与信任边界上的取舍见
[cross-account-workspaces.md](cross-account-workspaces.md)。`POST /api/workspaces/preflight`
（注册表单上的「测试访问」按钮）会在任何东西被记录之前，用一次 AssumeRole +
`GetCallerIdentity` 探测这一对参数——被拒绝时返回 `ok: false`，并附上与 bootstrap 阶段会打印
的同一条诊断信息，因此一个填错的 ExternalId 会在一秒内被发现，而不是等一次失败的开通运行。

**请求边界。** 控制台请求用 `X-Workspace` 头指明自己的 workspace（前端一个 `window.fetch`
包装器会全局盖上它;管理员回落到 `default`，成员回落到自己唯一的授权）。解析发生在应用级的
route-policy 依赖内部——授权检查（成员需要一条 `user_workspaces` 行;管理员绕过）、对变更类
方法的就绪度门禁，以及给处理函数用的 `request.state.workspace`。路由默认按 workspace 限定
范围;只有中枢全局的前缀（`/api/auth`、`/api/users`、`/api/workspaces`）豁免，并且有漂移
测试双向强制这个分类。所有按环境划分的台账表都带一个 `workspace_id` 列;查询按它过滤，因此
一个外部的资源 id 会返回 404。公开 `/v1` 接口完全忽略该头:一个 API 密钥只授权它自己所属的
那个 workspace。

**后台工作**（部署阶段、评估运行、实验、金丝雀、策略对齐）从它所属的那条持久化的行重新
构造 `WorkspaceContext`，绝不从环境中的设置里取;并且只要有任何一条按范围划分的行缺少
`workspace_id`，启动就会拒绝启动。用户与控制台认证保持中枢全局。授权可以从两侧编辑:在
Users 页面按账号编辑（审批时会分配授权，`PATCH /api/users/{id}` 会替换该账号的整份列表），
或在 Workspaces 详情视图按 workspace 编辑——它的成员表在服务端分页、搜索与过滤
（`GET /api/workspaces/{id}/grants`），并能在一次调用里对所选集合授予或撤销（同一路径上的
`PUT`）。两者都只写 `user_workspaces`;管理员从不作为其中的行存在，因为他们靠角色就能触达
每一个 workspace。

**成员资源可见性。** 每个 workspace 要么是 `shared`（默认——每个成员都能看到该 workspace 的全部
资源，与该设置出现之前的行为一致），要么是 `isolated`；它存于
`Workspace.settings["resource_visibility"]`，由管理员切换
（`PUT /api/workspaces/{id}/settings/visibility`，即 Workspaces 详情视图上的可见性卡片）。
在 `isolated` 下，成员能看到一个资源，当且仅当它的 `created_by`（见「资源创建者」）是该成员自己的
`users.id`、为 NULL（创建者未知：旧行、示例、配置 admin、在控制台之外创建的资源），或属于一位
**当前**的管理员——管理员相当于发布者，因此被降级的管理员的资源会转为私有，已删除创建者遗留的
悬空 id 只有管理员可见。管理员始终看到一切。覆盖的种类是：知识库、托管记忆、评估数据集（云端数据集
跟随与之关联的本地行；未关联的云端数据集为共享）、数据处理 pipeline、评估运行、在线评估配置
（`exp_<id8>_…` / `can_<id8>_…` 配置跟随其实验 / 灰度）、自定义评估器（内置与第三方始终可见）、
实验、运行时灰度，以及 Skill Lab 任务与任务集；bootstrap 记忆始终可见。唯一的模块
`app/services/visibility.py` 负责这条规则：一个 `Viewer`（只有 isolated workspace 中的成员
`filters` 为真），配一对行谓词与其 SQL 子句，由每个种类的收口函数（`_dataset_in`、`_run_in`、
`online.get_config`、`jobs.get_job` 等）通过仅限关键字、默认 `Viewer.ALL` 的 `viewer` 参数使用——
因此 worker、物化器、purge、pipeline 线程与部署路径都不受过滤，引用了隐藏资源的可见资源也能继续
工作。隐藏即处处隐藏：列表（在任何 count / offset / limit 之前于 SQL 中过滤）、选择器（读的是同样的
列表）、按 id 的路由以及创建时的引用都返回该种类普通的 not-found，不泄露资源是否存在。概览的平均评估得分 /
运行数与在线质量卡片只统计查看者能看到的内容（该卡片按查看者缓存），架构助手的目录只列出会话
**所有者**能看到的知识库。该设置随 workspace 行在每次请求时重新读取，因此切换会在下一次请求生效，
且不改动任何数据。

*Agent* 在 `Agent.created_by` 上遵循同一条规则（在 `POST /api/agents`、Harness → 运行时转换
——转换出的孪生 Agent 归转换者——以及架构助手审批——归审批人——时写入；发现导入的运行时与系统
预设不记录创建者，保持共享）。`app/services/agent_access.py` 是唯一的 Agent 收口：每个按 id 的
辅助函数（Agents 路由、Chat、评估运行 / 在线评估 / 日志流、实验就绪度 / 创建、灰度创建、注册表
A2A 演示与实时名片）都经由 `agent_in(..., viewer=)`，并各自保留原有的未命中答复（`agent.not_found`
404、`agent.not_active` / `canary.agent_not_active` 400、`registry.*`）；`agent_clause` 用于列表
（为所有选择器供数的 `GET /api/agents`、转换孪生列表、`/v1/agents`）；对只能通过派生键找到 Agent
的界面，则使用按请求构建的 `HiddenAgents` 快照。这些界面会丢弃隐藏 Agent 的可观测性 trace / 会话
（通过 span 的 `service.name` 解析器或账本中的聊天 / 评估运行会话 id 识别；详情、对话记录与即时
评分返回 `observability.*_not_found`）、它的记忆 actor `<agent>__<human>`（events / records /
namespaces / search / 抽取任务返回 `memory.actor_not_found`，共享的 `default` actor 也会去掉账本
归给它的会话）、它的 A2A 注册表记录（`aws.not_found`）、它的部署作业（`job.not_found`），并在知识库 /
记忆的“使用者”列表、Connections 引用、在线评估 `matched_agent`、发现结果 `managed_agent_*` 与导入
结果 `already_managed` 中去掉它的名字——计数保持真实，只隐去名字。概览的活跃会话数与 A2A 数量按
查看者统计；仪表盘图表仍是 workspace 合计。名称唯一性仍在整个 workspace 内生效；`agent.name_exists`
409 只有在调用者能看到占用者时才带上其 id。`/v1` 密钥跟随其**创建者**当前的可见性
（`visibility.viewer_for_key`）：成员的密钥只能触达该成员能看到的 Agent，管理员 / 配置 admin 创建的
密钥以及旧密钥不受限制。在 `/api/apikeys` 上，isolated workspace 中的成员只能列出和启停自己创建的
密钥（比资源规则更严：密钥是凭证）。Agent spec 只能固定调用者看得到的知识库 / 记忆
（`agent_access.check_pins`，在任何行变更与 AWS 调用之前）；重新发布只检查*新增*的固定项，因此在
共享期间固定过的 Agent 仍能继续重新发布。可见的评估运行、实验或灰度并不会让其 Agent 归调用者所有：
接受推荐，以及除 `verdict` / `cleanup` 以外的每个实验 / 灰度动作，都要求 Agent 对调用者可见。知识库
强制删除仍会从每个挂载它的 Agent 上移除该知识库（保证完整性）。部署管道、恢复、worker、purge、
可观测性解析器、名称占用与预设服务仍使用 `Viewer.ALL`。

**移除。** `DELETE /api/workspaces/{id}` 是一次解除关联——行与它的授权一起消失，AWS 不受
影响——并且只要还有任何按范围划分的行指向该 workspace，它就会被拒绝。这道门禁同时也会困住
一次*失败的*注册:它的 bootstrap 留下的那一行 job 会挡住解除关联，并占住那个
`(account, region)` 槽位，于是该环境无法被重新注册。`POST /api/workspaces/{id}/purge`
（管理员;`?dry_run=true` 预览各表行数）在一个事务里删除按范围划分的行、授权与那条行本身，
并且只对从未真正可用过的 workspace 允许执行:状态为 `registered` 或 `failed`、没有 Agent、
且不是 `default`。一次失败的运行已经开通出来的东西会留在目标账号里——响应中的
`resource_keys` 会说明那是哪些资源种类。

## 项目（Projects）——工作区内的数据与权限边界

工作区是一个 `(account, region)` 环境；**项目**是它内部的团队边界。每个 Agent 以及由 Agent
派生的每一行都只属于一个项目；成员通过项目角色进入项目；一个项目的数据对同一工作区里的其他项目
不可见。工作区的含义不变（每个账号和区域一个，用于 DEV / PROD，或用于需要账号级隔离的团队）；一个
项目可以绑定到多个工作区，所以 DEV → PROD 发布保持项目不变。设计见
`docs/design/projects.zh-CN.md`（阶段 1），路由见 [api.zh-CN.md](api.zh-CN.md)「控制台项目 API」。

阶段 1 隔离的是**控制台与 API 数据**，不是运行时凭据：同一工作区里所有项目的 Agent 仍共用工作区的
执行角色、网关角色和知识库角色、`launchpad-gw` / `launchpad-kb-gw` 的 M2M 客户端，以及只按 actor
分区的 bootstrap 记忆。今天需要运行时隔离的团队请使用独立的工作区（阶段 2 再加入按项目的 IAM 边界、
记忆与网关授权）。

### 模型

| 实体 | 表 | 含义 |
|---|---|---|
| 项目 | `projects` | 数据与权限边界。`id` 是 slug（`^[a-z0-9][a-z0-9-]{1,31}$`），`status` 为 `active` 或 `archived`，`settings`（`resource_visibility`、`sod_strict`）。保留的 `default` 项目（`is_default`）由迁移创建 |
| 项目 ↔ 工作区 | `project_workspaces` | 管理员允许项目在某个工作区运行。每个工作区有一条 `is_workspace_default` 绑定：不带 `X-Project` 的请求即指这个项目 |
| 成员 | `project_members` | 用户在项目中的直接角色（`role_key`）与按键的 `overrides` |
| 自定义角色 | `project_roles` | 基于内置模板、按项目定义的权限键集合 |
| 项目组 | `project_groups`、`group_members` | 访问捆绑：组成员在组内每个项目中获得一个内置模板。一个项目至多属于一个组 |
| 部门 | `departments`、`department_admins`、`department_workspaces` | 项目与项目组上的组织标签，不授予数据访问。部门管理员在向部门开放的工作区中管理其项目与项目组（见「部门管理员」） |
| 访问纪元 | `access_epoch` | 单行计数器，任何影响访问的写入都会加一（见「缓存」） |

这些都是平台级表（不带 `workspace_id`）。用户在项目中的有效权限是直接角色与项目组角色的权限键
并集，再叠加直接成员行的 `overrides`（`false` 删除、`true` 添加）。内置模板是
`app/services/access.py` 中的代码常量（`ROLE_TEMPLATES`：`project_owner`、`developer`、`biz_owner`、
`release_ops`、`sme`、`tool_steward`、`viewer`）。项目级权限键为 `project.use`、`project.write`、
`project.members`、`project.audit`、`project.share` 与 `mcp.approve`；它们不会出现在
`users.permissions` 或 `/api/auth/status` 中，那份 16 键列表的含义保持不变。平台管理员绕过成员资格
（`access.has_data_bypass`）并持有全部权限键，但仍被过滤到所选项目：除了多环境总览、成本、TTFA 与
审计这些在项目之外运行的路由，没有混合视图。

**`inherit` 与默认项目。** `inherit` 角色只存在于默认项目中，读取账号的全局权限（今天的 16 键计算）
再加上 `project.use` / `project.write`（账号持有 `promotion.approve` 时还有 `mcp.approve`）。它是
兼容层：迁移把每个持有工作区授权的非管理员账号以 `inherit` 加入该工作区的默认项目；之后每一次授权
写入（`POST` / `PATCH /api/users`、审批、`PUT /api/workspaces/{id}/grants`）都在同一事务里同步
`inherit` 行（`access.sync_default_membership`）；撤销授权会删除 `inherit` 行，显式角色不受影响。
`inherit` 行只能进入账号本身被授权的工作区。因此修改账号的全局权限芯片仍会改变它在默认项目中能做的
事，单项目部署的行为与以前完全相同。

### 数据行：`ProjectOwned`、`ProjectShared`、自动条件与盖章

`app/core/project_scope.py` 把边界放进 ORM，每一部分都失败即关闭：

- **Mixin。** 模型继承 `ProjectOwned`（总是属于一个项目：数据集、对话会话与消息、评估运行、判据、放行记录、API Key……）或 `ProjectShared`（`project_id` 可为 NULL，表示工作区级或平台级、所有项目可读：Agent（系统预置为 NULL）、Job、托管记忆、治理变更、审计事件、告警规则、资源映射、Connections）。`core/db.py` 把它们列为 `PROJECT_STRICT_TABLES` / `PROJECT_SHARED_TABLES`；每张表都有带索引的 `project_id` 列，热点列表另有 `(workspace_id, project_id)` 索引。
- **自动条件。** 当前有项目时，`do_orm_execute` 监听器给每一条 ORM SELECT、UPDATE、DELETE 追加 `project_id = :current`（共享表为 `OR project_id IS NULL`，`with_loader_criteria`，含别名）。列表因此在任何 count、offset、limit 之前就在 SQL 里过滤，总数不会泄露。
- **`ProjectSession`。** `Session.get` 命中身份映射时不发 SQL，监听器看不到。`db.SessionLocal` 构造的是 `ProjectSession`，它的 `get` 会复查返回的行，其他项目的行返回 `None`；`owned_get` 在任意会话上做同样的事。原始 `text()` SQL 不经过过滤，请求路径上的原始 SQL 自己加项目条件。
- **盖章。** `before_flush` 监听器为新行填写 `project_id`：先取父行（`__project_parent__`：评估运行取其 Agent，消息取其会话，分享链接取其 Agent 或标注任务……），再取当前项目，再取该行所在工作区——仅当该工作区恰好绑定一个项目时。否则 flush 抛出 `ProjectStampError`：没有项目的 owned 行在任何地方都不可见，而随便归入某个项目会造成泄露。已有行的项目只能通过 `POST /api/projects/{id}/transfer` 改变。
- **当前项目。** 一个上下文变量。`route_policy.bind_request_project`（异步的应用级依赖，所以同步处理函数和流式生成器都能继承）按请求的项目设置它；`/v1` 按 Key 设置，`/share/*` 按链接设置。后台线程起始时没有当前项目，因此 worker 能看到所有行，除非它进入 `project_context(<该行的 project_id>)`；部署流水线、Job 恢复、对话轮次、评估与调度器都用它们所处理的行的项目这样做。跨项目读取（名字唯一性、多环境总览、pperm 检查）显式进入 `project_context(None)`。

启动时 `assert_every_row_has_a_project` 与工作区检查并列执行：派生行取父行的项目，单项目工作区的行
被认领并记一条 WARNING；在绑定了多个项目的工作区里出现没有项目的严格行时拒绝启动（见「运维」）。

名字唯一性仍是工作区级：S3 键、ECR tag、网关目标与注册记录都用 Agent 名，所以同一工作区的两个项目不能
有同名 Agent。`agent.name_exists` 只在调用者能看到占用者时才给出它。

**新 Agent 必须归属业务项目。** 每条非系统的创建路径——`POST /api/agents`、Harness → Runtime 转换、
发现导入、架构助手批准、会创建目标 Agent 的晋级——都经过 `services/agent_project.py`：项目取请求体的
`project_id`（同时发送 `X-Project` 时两者必须一致，否则 `422 agent.project_mismatch`），否则取请求所在项目；
该项目必须是调用者可达、绑定到该工作区、`active`、不是工作区 `default` 项目且有 `department_id` 的项目，
调用者还要在其中持有该路由的权限键。拒绝均为 `422`：`agent.project_required` / `agent.project_not_found`
（不存在与不可达同码）/ `agent.project_default_not_allowed` / `agent.project_archived` /
`agent.project_no_department`，下一步指向项目页。`Agent` 设置了 `__project_no_default_stamp__`，所以
`before_flush` 不会再把一个新的非系统 Agent 静默归入 `default` 项目（抛 `ProjectStampError`）；系统预置仍是
平台行（`project_id` 为 NULL），已在 `default` 中的 Agent 保持不变。V3 创建表单的“所属项目”选择器读取
`GET /api/agents/eligible-projects`，它在服务端只列出调用者可以创建 Agent 的业务项目。

### 请求：路由策略与 `X-Project`

`ROUTE_POLICY`（`app/core/route_policy.py`）为每条路由分类。除 `public` / `member` / `admin` /
`perm:<key>` 外：

- `perm:project.use`（对话、调用、反馈、标注、本人的会话）与 `perm:project.write`（其他一般写入）是项目级权限键。所有成员写路由都已重新分类，所以普通的 `member` 条目只剩读路由和中枢全局路由。
- 项目作用域路由上的 `perm:<key>` 按请求所在项目的有效权限检查（`require_permission` 读 `request.state.project`），而不是账号的权限。
- `infra` / `infra+perm:<key>` 标记对工作区共享基础设施的写入（治理策略、注册中心的 MCP / 技能记录、网关 Lambda 与工具目标、模板市场发布、价格刷新）。工作区只有一个活跃项目时，`require_infra` 按 `project.write`（或 `<key>`）放行；有多个时只允许管理员（`403 auth.infra_admin_required`）：一个项目不能改变另一个项目所依赖的东西。有 Agent 在用的技能，修改文件的要求更高，见[谁能修改技能的文件](#谁能修改技能的文件)。
- `pperm:<key>` 用于中枢全局的 `/api/projects/{project_id}/…` 路由：在路径所指项目中持有 `<key>`（非成员得到 404）。
- `PROJECT_EXEMPT` 列出不需要项目的工作区作用域路由（目录、工作区设置、放行策略、`/api/costs`、`/api/inbox`、网络配置档写入……）。`HUB_GLOBAL_PREFIXES` 新增 `/api/projects`、`/api/role-templates`、`/api/me`、`/api/admins`、`/api/project-groups`、`/api/departments`。

`tests/test_route_policy.py` 保留漂移检查（每条实际路由都已分类且没有多余条目、没有工作区写路由留给
普通成员、每条 `infra` 路由都在项目作用域内、每个 `PROJECT_EXEMPT` 条目都是实际的工作区路由），
`scripts/check_api_docs.py` 列出 api.md 没有提到的路由。

`enforce_route_policy` 先解析工作区，对项目作用域路由再解析项目，然后**才**检查权限（权限键取决于
项目）：

1. `X-Project`（前端 fetch 包装器在 `X-Workspace` 旁一并加上，`lib/workspace-header.ts`；每个工作区在 `localStorage` 的 `launchpad_project:<workspace_id>` 记住上次的项目）。
2. 不带该头时：管理员得到工作区的默认项目；只有一个可达项目的成员得到该项目；有多个项目的成员在能进入工作区默认项目时得到它，否则 `400 project.header_required`（`detail.available`）。没有任何项目的成员得到 `403 project.none`。
3. 未绑定到该工作区或调用者无法进入的项目一律回答 **404 `project.not_found`**，而不是 403：项目的名字和存在本身可能是敏感的。其他项目的任何资源 id 同样回答该类资源自己的 not-found。在自己的项目里缺少权限键仍是 `403 auth.permission_required`。
4. 已归档项目中的非读请求回答 `409 project.archived`。

旧客户端、curl 和 workshop 种子脚本不带该头，落在默认项目里。`/api/auth/status` 与
`GET /api/me/access` 为前端提供数据：只有调用者在该工作区有多个项目时，V3 和 V2 顶栏才在工作区切换器旁显示
项目切换器；只有工作区绑定了多个项目时才显示只读的项目标签（V2：`v2/V2Shell.tsx` 的 `ProjectSelect`，分组与 `workspace/useProjectLabel.ts` 标签同 V3）；V3 命令面板在同样的条件下增加“切换项目”命令。新建流程（V2/V3 向导和 V3 快速创建）在**所选**项目里读取新 Agent 可挂载的目录——知识库、注册中心 Skill、记忆资源以及向导内新建的知识库（每个请求显式带 `X-Project`）；切换所选项目后去掉其他项目的选择；未选项目前不能在向导里新建知识库；新 Agent 归属的项目不是控制台当前项目时，跳转带上 `?project=<id>`。

### 缓存：访问纪元

每个请求都需要调用者可达的项目与权限键。`access.snapshot_for` 用一次查询加载用户的全部成员资格
（项目 × 绑定 × 直接成员行 × 项目组行，外加引用到的自定义角色），按用户缓存在进程内（LRU 上限 5,000，
兜底 TTL 60 秒）。每个请求先读 `access_epoch.value`（一次主键读）；纪元变化即丢弃缓存。每一次改变
“谁能进入什么”的写入——成员、组成员、组 ↔ 项目、绑定、项目状态、自定义角色、账号角色 / 权限 / 状态、
工作区授权——都在**同一事务**里递增纪元（`access.bump_epoch`），所以撤销在每个进程、每个共享台账的
实例上于下一个请求生效。工作区绑定以同样方式缓存（`workspace_bindings`）。

### API Key、链接、可观测、审计

- **`/v1` API Key** 带 `api_keys.project_id`（回填为默认项目）。每次 `/v1` 调用都以 Key 的项目运行并忽略任何请求头，所以 `/v1/agents` 与调用只能看到该项目的 Agent。Key 的项目被归档或从 Key 的工作区解绑、或其创建者不再能进入该项目时，Key 失效（`401`，并被永久停用）；成员资格写入在同一事务里停用这些 Key（`api_keys.disable_offboarded_keys*`）。签发 Key 需要 `project.write`。
- **分享、评审、标注与渠道链接**从目标对象取项目。`/share/*` 以链接的项目运行；目标移到其他项目或项目已归档的链接回答与已撤销令牌相同的 404，归档项目会撤销它的链接。
- **可观测。** CloudWatch span 不带项目，所以 `observability.ProjectAgents` 是一个允许集合：一行的会话或 `service.name` 经台账解析到当前项目的 Agent 或平台预置时才保留。在绑定多个项目的工作区里，无法归属的行只对管理员显示；单项目工作区里这个过滤不起作用。仪表盘与意图缓存按项目区分。`/api/costs` 仍只限管理员、豁免项目，带 `?project=` 过滤。
- **审计。** `audit_events` 增加 `project_id`（当前项目；工作区级动作为 NULL）与 `actor_user_id`。结构类事件（`project.*`、`project.members.*`、`group.*`、`department.*`、`admin.grant` / `.revoke`、`user.sessions.revoke`、`project.transfer`）是中枢全局的行。`GET /api/audit`（管理员）可按 `project` 与 `actor` 跨项目过滤。
- **后台任务。** `jobs.project_id` 从 Agent 盖章；流水线、恢复与发布执行都在该项目内运行。调度器以 Agent 的项目执行每个漂移监测、告警与 MCP 健康检查，并跳过已归档项目。
- **可见性。** 工作区的 `shared` / `isolated` 设置（见「成员资源可见性」）在项目过滤之内生效：按创建人的规则进一步收窄成员在自己项目里看到的内容。项目的 `settings.resource_visibility` 会被保存，负责人也可修改，但过滤仍读取工作区的设置（`visibility.Viewer.of_request`）。

### 职责分离

对象级检查不变——无论持有哪些角色，没有人能审批自己申请的发布（`promotion.self_approval`）、签发自己
申请的放行、批准自己的豁免或签署自己的判据。新的 SoD 列（`requested_by`、`reviewed_by`、`signed_by`……
旁的 `*_user_id`）优先比较，所以重新注册的同名账号不会被当成原来的行为人。另外：

- 除管理员外，没有人能修改自己的项目成员资格（`403 project.self_membership`），负责人因此不能给自己加签字权限；
- 成员视图会标出在同一项目里同时持有一对职责两端的人（`agents.deploy` + `release.sign`、`criteria.manage` + `criteria.sign`）；管理员专属设置 `settings.sod_strict` 打开时，这类写入被拒绝（`409 project.sod_conflict`）。

### 部门管理员

部门（`departments`）可以有**部门管理员**（`department_admins`，由平台管理员任命），以及一组向它**开放**的工作区
（`department_workspaces`）。对本部门的项目与项目组，部门管理员无需成为成员即可通过结构路由：创建项目（只能在已开放的
工作区中，且不超过 `settings.max_projects`）、改名、调整项目组、归档、绑定已开放的工作区（不能 `make_default`）、
管理成员与自定义角色，以及所有项目组路由（列表须带 `?department_id=`）。部门开启 `settings.can_create_users` 时，
他们还可以把新的 `member` 账户邀请进本部门的某个项目，有效期最长为 `settings.user_validity_max_days`。这一叠加规则是
`core/route_policy.py` 中的 `DEPARTMENT_ADMIN_ROUTES`，每次请求读取（不涉及访问纪元：它不授予数据访问）：其他部门的
项目或项目组返回 404，工作区范围的路由仍需成员身份，所以部门管理员能看到本部门的项目，却看不到其数据。
`GET /api/me/access` 返回 `managed_departments[{id, name, workspaces}]`，项目详情返回 `can_manage`，V3 控制台据此向他们
显示“配置”页面与选择器。

### 阶段 2：项目 IAM 边界

项目切换为 `isolated`（`PUT /api/projects/{id}/isolation`）后，预置任务的 `boundary` 阶段（`services/project_iam.py`）
为每个项目 × 工作区写入一个客户托管策略 `launchpad-project-<pid>`（必要时带 Region 后缀），项目的每个 Agent 都有自己的
执行角色，并以该策略作为**权限边界**。按 Agent 的身份策略仍按 spec 最小授权；边界是其上限，由项目标签
（`aws:ResourceTag/launchpad:project`）、名称前缀（记忆、S3、ECR、M2M 提供方）与显式 ARN（知识库、Connection）组成。
边界带版本（`agents.isolation_applied = boundary-v<N>`），spec 新增 Connection 或知识库时在部署时扩展。隔离项目的 Agent
从不使用共享执行角色：没有按 Agent 角色的部署被拒绝，返回 `409 project.isolation_requires_per_agent_role`；边界无法更新到
最新时返回 `409 project.boundary_unavailable`。

### 按项目的遥测与成本

对隔离项目的 Agent，部署器加上两种标记（`services/project_telemetry.py`）：`OTEL_RESOURCE_ATTRIBUTES` 带上
`launchpad.project`、`launchpad.agent` 与 `launchpad.workspace`（平台的条目在前；spec 不能设置 `launchpad.*` 键），
运行时 / Harness / 项目记忆创建时带上标签 `launchpad:project`、`launchpad:workspace`、`launchpad:agent-id`，二者由同一组属性
派生，因而不会不一致。可观测查询按 span 属性过滤，行中随之带上 `project`；没有该属性的 span（共享项目、自带 OTEL 设置的
BYOC 代码）退回账本解析。模型花费记在模型而非运行时名下，因此在 `LAUNCHPAD_PROJECT_INFERENCE_PROFILES`（默认关闭）开启时，
隔离项目的 Agent 按项目 × 工作区 × 模型使用带项目标签的**应用推理配置文件**，付款账户激活该成本分配标签后 Cost Explorer
即可按项目拆分。`/api/costs` 依次按 span 属性、模型 id 中的推理配置文件、账本中的 Agent 归属每一行（`project_source`），
并返回 `by_project` 汇总。共享项目的请求与现在完全相同。

### 预算：项目、部门与三级费用视图

预算只有**项目预算**，任何地方都没有个人预算（成员用户名可以记在用量行上用于下钻，但从不作为预算主体）。月份按 UTC 自然月计算。

- **项目预算**：`projects.settings.quotas.monthly_budget_usd`，由 `project_quotas.assert_budget` 在每个计费路由（`core/billing_policy.py`）和唯一的调用入口处执行，与项目在其预算口径（价格表估算或按 `launchpad:project` 计费的账单成本，缓存 60 秒）下的本月花费比较。**超支开关** `projects.settings.allow_overrun`（默认关闭）决定各条线：关闭时告警规则在 80% 与 100%，100% 拦截（`409 project.budget_exhausted`）；开启时告警在 80% 与 105%，110% 拦截（常量 `OVERRUN_ALERT_FRACTION` / `OVERRUN_BLOCK_FRACTION`）。告警规则是平台自动维护的普通 `cost_mtd_usd` 规则（`alerts.sync_budget_rule`）。
- **部门预算**：`departments.settings.budget{monthly_budget_usd, allow_overrun}`，只有平台管理员能设置（`PUT /api/departments/{id}/budget`）。它只是**分配上限**，本身从不拦截任何操作：部门内各项目预算（含已归档项目）之和不能超过它（`409 department.budget_overallocated`，`detail{budget_usd, allocated_usd, requested_usd, remaining_usd}`），不能降到已分配额以下（`409 department.budget_below_allocated`），带预算的项目也不能移入容纳不下它的部门。只检查*增加*分配的写入，因此历史上超额分配的部门总能被降回上限之内。部门的超支开关（默认关闭）约束其项目的开关（`409 department.overrun_disabled`）；仍有项目开着开关时关闭部门开关会被拒绝并列出这些项目（`409 department.overrun_in_use`）。
- **谁来分配**：层级由 `department_budgets.budget_scope` 决定。组织级需要账号级权限 `budget.manage`（「管理预算」，`users.PLATFORM_PERMISSIONS`；管理员按角色持有，组织管理员要由管理员在“用户”页授予），可设置部门预算与开关，以及所有项目的预算（包括没有部门的 `default`）。部门级随身份而来，不需要该权限：部门管理员可设置自己管理的部门下各项目的预算与开关（`PUT /api/projects/{id}/budget`，经 `dadmin` 叠加），取消其部门管理员身份即失去该能力；部门管理员不能设置部门本身的预算。其他人凡是走会改变预算的路径（预算接口、`PUT …/quotas`、项目设置）都返回 `403 budget.forbidden`。未设预算的部门不限制：其项目预算的分配没有上限。其他配额（`PUT …/quotas`）仍属平台结构管理。预算写入不在 `BILLABLE_PREFIXES` 之内，本身永不被拦截，并记为 `project.budget.update` / `department.budget.update`。
- **部门告警**：每次告警评估结束时，`department_budgets.evaluate_departments` 汇总每个有预算的部门下各项目的花费（与拦截读取的是同一缓存数字），每条线每月只记录一次越过 80% / 100% 的事件，存于一条 `platform_settings` 行（`budget.department.<id>`，同时保存用于趋势的每日历史），并记为 `department.budget.alert`。只通知不拦截。部门管理员与平台管理员从 `GET /api/budgets/me` 读取；之所以不做成告警规则，是因为工作区级规则对工作区的所有成员可见。
- **费用视图**（V3 `/v3/costs?view=project|department|platform`，导航只向能打开的人显示）：项目页读 `GET /api/projects/{id}/quotas`（成员；预算、开关、80/100 或 80/105/110 三条线）；部门页读 `GET /api/departments/{id}/budget`（部门管理员与平台管理员：预算、已分配、未分配、花费、各项目行、趋势）；平台页读 `GET /api/budgets/platform`（管理员，组织管理员不可：所有部门与项目，以及**平台 / 未归属**一行，即多项目工作区中不属于任何项目的本月估算，并列出共享组件）。
- **检查**：`backend/scripts/e2e_costs_dept_admin_browser.py`（无头浏览器，不调用 AWS；已纳入 `run_live_e2e.sh`）用一次性的部门管理员账号和管理员账号，在它自己的夹具部门上走一遍费用页。
- **COA 成本归属**：一轮对话中的 COA 工具调用（直连或网关模式）都在 Agent 的调用内执行，因此在网关预检、获取 COA 令牌或任何 COA 调用之前，先经过该 Agent 所在项目的 `assert_budget`；其模型 token 记在 Agent 自己的 span 上，归属该项目。COA 的固定成本归平台：托管网关 `launchpad-coa-gw` 由成本标签回填任务打上 `launchpad:project=shared`（`cost_tags.context_layer_infra`），其费用落在账单视图的共享行；COA 自身的运行时是外接部署，Launchpad 从不为其打标签。

### 管理

管理员在 V3 控制台的 **配置** 分组中管理结构：**用户管理**（项目与项目组成员资格、批量“加入项目”、通过
`users.session_epoch` 强制下线）、**管理员管理**（`/v3/admins`）、**项目**（成员、角色、工作区绑定、
设置、移动 Agent）、**项目组** 与 **部门**。项目负责人（`project.members`）可进入当前项目的 **项目设置**。
账号管理、项目结构以及项目组 / 部门路由都是中枢全局的；`access.can_manage_structure` 是唯一的判断
（阶段 3 的 steward 只需修改它）。

**组织管理员**（全局角色 `steward`，项目设计 §11.4）只管理结构，不访问项目数据。它在 V3 中的导航只有“配置”分组
的结构入口（用户管理、管理员管理、项目、项目组、部门、工作区、模型、网络、存储：`v3/nav.ts` 的 `STEWARD_ENTRIES`）；
其余页面显示 `StewardEmptyState`（`workspace/steward-paths.ts`），工作区与项目的入口检查也不会因它没有授权而拦下它。
它可在用户管理页创建、编辑账号，但不能创建或修改平台角色。它在项目中做的每次成员变更都会通知项目负责人；负责人在
项目“成员”页签顶部看到这些通知，开启二人规则时还可确认或拒绝待确认的变更（`/api/steward/*`）。

### 运维

**已有部署无需任何操作。** 本版本首次启动时 `init_db` 依次执行：`create_all`（新表）、`_migrate`
（为每张 owned 与 shared 表增量添加 `project_id` 列和索引、`users.session_epoch`、SoD 的
`*_user_id` 列）、`_seed_default_projects` 与启动检查。种子步骤是幂等的；一次性部分只在
`platform_settings` 标记 `migration.projects_v1` 不存在时执行：

1. 创建 `default` 项目并绑定到每个工作区（工作区还没有默认绑定时设为默认）；
2. 把 `agents`（系统预置除外）、`jobs`、`managed_memories`、`api_keys`、`resource_creators`、`eval_datasets`、`eval_pipelines`、`skill_lab_tasksets`、`assistant_conversations` 的行归入其工作区的默认项目，每个派生行归入父行的项目（孤儿行归入其工作区的默认项目）；
3. 把每个持有工作区授权的非管理员账号以 `inherit` 加入该工作区的默认项目，回填 SoD 用户 id，递增纪元，写入标记。

可空的行（治理、审计、告警、映射、Connections）保持 NULL，含义与以前一样是工作区级。没有
`resource_creators` 行的知识库属于其工作区的默认项目。每个工作区只有一个项目时，可见的东西都不变：
没有切换器，`/api/auth/status` 相同，页面相同，`infra` 路由的行为与 `project.write` 一样。首次启动前请
复制 `data/launchpad.db`（升级是增量的；旧版本二进制仍能在迁移后的台账上启动，因为漂移检查只看缺失的列）。

**演练升级**：在真实升级前，先在生产台账的副本上运行：

```bash
cd backend
uv run python scripts/rehearse_projects_migration.py /path/to/copy-of-launchpad.db [--keep] [--out /tmp/rehearsal.db]
```

源文件只读（SQLite 在线备份，只读打开）；`init_db` 在副本上运行且拒绝 AWS 客户端；脚本按表打印行数、
升级前后没有项目的行数、孤儿行数、`init_db` 耗时以及各项检查（无 schema 漂移、每行都有工作区、每个严格
行都有项目、标记已写入）。退出码 0 表示升级会成功；1 表示有检查失败（副本保留）。

**回滚后的遗留行。** 降级后旧版本写入的行没有 `project_id`。单项目工作区在启动时认领它们并记 WARNING。
绑定了多个项目的工作区会拒绝启动，并列出表与行数；停止后端后归档这些行：

```bash
cd backend
uv run python scripts/backfill_projects.py --dry-run                    # 只报告，在一次性副本上运行
uv run python scripts/backfill_projects.py --workspace prod --project payments
uv run python scripts/backfill_projects.py --db /path/to/launchpad.db   # 另一个台账文件
```

它执行与启动相同的结构步骤，把派生行归入父行，认领单项目工作区的行；带 `--workspace W --project P` 时
把 W 中其余的严格行归入 P（P 必须绑定到 W）。它不写审计行、不递增纪元、不调用任何 AWS API。退出码 0
表示启动会接受该台账。

**创建与拆分项目。** 以管理员身份：如有需要先建部门与项目组（**配置 → 部门 / 项目组**），然后在
**配置 → 项目 → 新建项目** 中填写 id、名称、要绑定的工作区和负责人（`POST /api/projects`）。第二个项目
首次绑定到某个工作区时，该工作区进入多项目模式：那里的 `infra` 写入变为仅管理员，无法归属的遥测对成员
隐藏。在项目的 **成员** 标签中添加成员（或在 **用户管理** 中逐个或批量添加）；有多个项目的成员在顶栏切换器
中选择项目。用 **移动 Agent**（`POST /api/projects/{id}/transfer`）把已有 Agent 移出 `default`：只改台账，在
一个事务里移动 Agent、所有派生行及其 Job；源项目中限定到它的 Key 会失去它。默认项目不能归档，也不能
从其工作区解绑；其他项目 **归档** 后变为只读，撤销其链接，并停用创建者已无法进入该项目的 Key。

## Agent-DLC —— 判据、黄金集、校准与放行门

完整设计见 [agent-dlc-design.zh-CN.md](agent-dlc-design.zh-CN.md)，英文版本节列出了逐个模块的实现细节。要点：

- **模块**：服务在 `app/dlc/`，统计函数在 `app/evaluation/stats.py`，模型在 `app/models/dlc.py`，路由在 `app/routers/dlc.py`（控制台）与 `app/routers/share_annotate.py`（公开）。控制台页面为 `/v2/eval/standards`，以 `?view=` 切换九个子页。
- **判据表**：按 `lineage_id` 版本化，发布即冻结，须由编辑人以外的人签署（`criteria.sign`）。红线不能交给大模型裁判；成本与性能必须是指标；裁判类判据在校准通过前实际档位为“观察”。判定方式为 `evaluator`、`metric` 或 `human`（「人工」，由人判定，没有自动结论；旧的 `manual` 保存时改为 `human`）。编辑器用仅在前端的行 id 作为 key，而不是可编辑的编号；保存或发布被 `422 criteria.invalid` 拒绝时，列出的是这份草稿的问题，而不是已保存版本的。
- **黄金集**：开发集 / 回归集 / 保留集三个切分。`POST /api/golden-sets/{id}/seed` 是唯一写入保留集的路径，写入后即封存。`GET /api/eval/datasets` 为每行返回 `role`、`split` 与 `criteria_lineage_id`；在任一评估任务向导里选择黄金集切分时，会预选该判据表最新**已发布**版本用到的评估器（运行正是按这个版本判定），尚无发布版本时给出提示。
- **放行门**：按固定顺序判定——红线 → 分母 → 各维度门限 → 观察项。证据不足判为 INVALID（无法判定），而不是不达标。
- **流量前置门控**：门控智能体通过具名 `live` 端点对外服务，新版本部署到 `candidate`；签署后才把 `live` 指过去，回滚即重新指回，不删除任何资源。平台版本 V2 上切换 `live` 要几分钟，而且是在请求里等待，代理可能等不到：`releases.moving` 保证每个 Agent 同时只有一次切换，并在进程里把结果保留一小时；应答丢失时，页面用 `lib/releaseMove.ts` 跟到结束。回滚前如果改过角色，会先等一分钟，切换失败再重试两次，合计不超过十分钟（`agent_images.move_endpoint`；实测 IAM 的结果最长有 42 秒前后不一致）。切换到具名端点（`release/migrate`）需要 `release.sign`——生产服务哪个版本是放行决定，不是构建动作。
- **遥测按端点区分**（真实 AWS e2e 发现）：每个 AgentCore 端点各写自己的内容日志组（`…-<endpoint>`）与 service name（`….<endpoint>`）。统一由 `evaluation.service.telemetry_endpoint(agent, qualifier)` 决定读哪个：钉住端点的运行读自己的，门控智能体读 `live`，其余读 `DEFAULT`。
- **端点删除是异步的，而且 harness 端点很慢**：AgentCore 不允许删除仍带端点的 runtime / harness，删除端点只是把它置为 DELETING（实测可达数分钟）。四条删除路径都先调 `releases.delete_endpoints`，先发出两个删除再分别等待一个**短**上限（45 秒，够 runtime 端点用）。若 AWS 仍握着 harness，`delete_agent_resources` 抛 `agent.teardown_pending`，路由照常把台账行标记为已删除并返回 `aws_resource_deleted: false`，由 `dlc.scheduler.sweep_deleted_resources` 持续重试直到 AWS 放手——而不是让一个 HTTP 删除请求挂几分钟，或者让运维对着异步状态机手动重试。该 sweep 在删除前先调 `GetHarness`，因为 **AgentCore 对已经不存在的 harness 执行 `DeleteHarness` 返回的是 `AccessDenied`，而不是 `ResourceNotFound`**：从删除错误去推断“已经没了”，要么会永远重试一个早已消失的资源，要么会把真实的权限问题吞掉。被延后的行会打上 `teardown_pending_at`，sweep 重试每个带此标记的行，不论 `endpoint_mode`——被 Runtime Canary 端点占住的 default 模式 harness 同样会被重试：对尚未 DELETING 的命名端点重新发起删除，然后删除资源本身、其执行角色与 A2A 记录。完成标记是 `teardown_pending_at` 清空且 `endpoint_mode` 回到 `default`（该列出现之前延后的行仍按 `live` 找到），这样 `resource_id` 作为历史指针得以保留（其他已删除行同样保留它）。
- **成本是强制的，不只是展示**：`POST /api/eval/runs` 与放行门的 `start_evaluation` 都会调 `cost.assert_allowed`，`eval_cost_max_usd` / `eval_cost_confirm_usd` 在花掉第一个会话之前就拒绝。
- **校准与标注链接**：标注期间对标注人隐藏裁判判定；数据不支持时拒绝判定为“一致”。标注链接（`/r/annotate/<token>`）让无账号的专家参与标注，prod 级工作区拒绝生成。
- **权限**：新增 `criteria.manage`、`criteria.sign`、`golden.admit`、`judge.calibrate`、`waiver.approve`、`release.sign` 六项，关键写操作均在 `PROD_PROTECTED` 之列——包括把样本**移出**门控（`move` / `retire` 会让它离开放行门的分母，这和新增样本一样是在改标准）以及校准 `decide`（`not_aligned` 会把正在拦人的裁判降级为观察）。
- **安全审查发现并已在服务端修掉的三处一致性缺口**（规则本来就有，只是某条路径没照着做）：（1）`GET /api/annotation-tasks` 把 `privileged` 写死为 `True`，于是列表把详情接口刻意隐藏的裁判判定直接给了每个标注人——现在两处用同一套判断；（2）监测配置的 `dataset_id` 未经校验就落库，别的工作区封存的保留集可能被拿来跑在调用方自己控制的智能体上——写入与执行时都改为经 `golden.get_parent(db, ws.id, …)` 解析；（3）单个标注人的票曾被当成共识，且没有第二位标注人时会跳过人类上限项，于是一个人可以照着裁判标注再自行认证——现在一条样本需要两位标注人一致才计入，`aligned` 需要真实的 `human_human_kappa`，并且 `decide` 拒绝该任务的标注人。样本准入也改为自己计算个人信息脱敏（不再依赖“详情页被打开过”），并把脱敏状态记在样本上（工作区没有护栏时，覆盖视图给出 `unscreened_items`）。

## Skill Lab —— 技能评估与训练（SkillOpt 集成）

Skill Lab 闭合了一个其他控制台界面都不提供的环路:一条 Registry 技能记录在真实的 AgentCore
Runtime microVM 上，针对一个携带评分量表的任务集接受评估，由内置的
[SkillOpt](https://github.com/xiehust/SkillEvalOpt_Studio) 训练环路（rollout → reflect →
aggregate → select → update → gate）优化，改进后的 SKILL.md 再作为一个次版本号递增的版本
发布回同一条记录——随后即可挂载给 Agent。

**内置引擎，只走子进程。** `vendor/skillopt/` 是 SkillOpt 研究框架的一个裁剪子集（上游 pin
与每一处本地补丁都记录在 `vendor/skillopt/LAUNCHPAD_DEVIATIONS.md` 中;值得一提的补丁:一个
基于 Converse API 的 `bedrock_chat` 评审/优化器后端，让 LLM 评审零密钥地跑在实例角色上;以及
一个 pin 了 claude CLI 的 worker Dockerfile）。后端进程**从不 import** 这棵内置的树——
`evaluate_skill.py` / `train.py` 以子进程形式跑在单独的环境（`data/skill-lab-venvs/`，由
`skill_lab/venv.py` 按 `backend/app/skill_lab/requirements-lock.txt` 安装）里，环境变量走白名单。锁文件变化后，
会在使用中的环境旁边装一个新的，验证通过后新作业才改用它
（[upgrade.zh-CN.md](upgrade.zh-CN.md#skill-lab主机上的软件包)）。一条守卫测试强制这条边界;任务集校验会 shell 出去调用
CLI 用的同一个 `load_tasks`，因此 API 的接受标准永远不会与 CLI 的接受标准漂移。

**执行拓扑。** 编排子进程留在后端主机上（评审与优化器调用直接打到 Bedrock）;每个任务的
Agent rollout 各自跑在 `launchpad_skill_lab_worker` runtime 上自己的 AgentCore Runtime
microVM 会话中（托管会话存储，5 分钟空闲 / 8 小时生命周期，镜像按内容寻址进共享的
`launchpad-agents` ECR 仓库，由共享的 CodeBuild 项目构建）。在此能力出现之前 bootstrap 过的
workspace 只会把 Skill Lab 显示为未开通——worker 的 resource key 刻意是可选的。

**沙箱能访问什么。** 技能自己的代码跑在 microVM 里，可以使用 worker 角色
（`launchpad-skill-lab-worker`），所以这个角色只限于单个会话。任务的文件放在
`skill-lab/exec-jobs/<会话 id>/` 下，角色只能读写该前缀下的
`${aws:AgentCoreRuntimeSourceSid}/`：AgentCore 会把会话 id 写进发给该会话的凭证，仅限平台版本 V2。
因此沙箱不能读取、列举、替换别的任务的文件，也不能替别的任务返回结果，无论它属于同一个作业还是别的项目。
角色的其他权限是：调用任意 Bedrock 模型、写 worker 自己的日志组、从共享 ECR 仓库拉取镜像（其中有该工作区所有 Agent
的镜像，也就包含它们的代码；给 worker 单独的镜像库后就没有了，见 [ADR-0007](adr/0007-one-image-repository-per-project.md)）。会话 id 由调用方指定，因此授权范围是 `runtime/*` 的 Agent 角色都带有针对 worker 的拒绝语句
（`NoPlatformRuntimes`），worker 也不能列出日志流，因为日志流名称里带有会话 id。
`backend/scripts/check_skill_lab_sandbox.py` 可以在真实 AWS 上验证这几点。
作业被取消或中断后，后端会停掉它留下的会话。升级前就有的角色仍能访问整个 `skill-lab/` 前缀，直到运维人员运行
`backend/scripts/scope_skill_lab_worker.py --apply`
（[upgrade.zh-CN.md](upgrade.zh-CN.md#skill-lab收窄-worker-角色)、
[ADR-0006](adr/0006-skill-lab-sandboxes-are-scoped-by-session-id.md)）。作业引用技能时遵守 Registry 的规则：
别的项目的记录或对调用者隐藏的记录视为不存在，上传的技能只属于检查它时所在的项目。

**microVM 传回的产物**是一个压缩包，由子进程在后端主机上解包。凡是会解包的内置脚本都由
`skill_lab/vendored_cli.py` 启动（它在导入时替换几个内置函数，不需要改 vendor 里的代码），它在任何受支持的 Python 上都只接受普通文件和目录：只要含有
链接、硬链接、特殊文件，或指向任务目录之外的文件名，就在写入任何内容之前拒收整个压缩包。任务目录内部的
链接也不例外，包括评分时本来会跳过的 `.agents`、`.claude`、`.codex` 和 `.git` 目录里的链接。此时评估或训练任务
记 0 分，结果行会写明被拒收的条目。该任务的产物不保留，智能体的回复、执行记录和 token 用量会保留；任务生成作业则以
同样的信息失败，并保留执行记录。训练作业只有在 `out/` 里全是普通文件和目录时才能续跑
（否则返回 `400 skill_lab.job_not_resumable` 并列出这些条目，不删除任何内容）。

**打开传回的文件。** 任务产出的图片、PDF 和 Office 文件只在后端主机上的评审沙箱里解码
（`skill_lab_judge_sandbox`，即 `bwrap`）：没有网络，没有凭证，除该任务的产物外看不到其他文件。agentic
评审的工具，以及不需要模型的检查（`image_dimensions`、`opens`、`xlsx_cell` 等）都在里面运行；后一类在内置
评审里原本由它自己的进程执行，由启动器移进沙箱。沙箱以空的环境变量启动，它的回答只用作该任务各项检查的
通过或不通过。所以，利用解码器漏洞的文件只能伪造自己的得分。沙箱外仍会判断文件类型（用 `file`，以及查看
Office 压缩包里的文件列表），并读取文本文件交给评审。

**传回内容的上限**（`skill_lab_max_*`，见 [setup.zh-CN.md](setup.zh-CN.md#skill-lab)）：压缩包大小、文件总大小
（稀疏文件按完整大小计算）、文件和目录数量，以及带有回复和执行记录的 `result.json`。压缩包分块写入磁盘，从不整个装进内存；
条目边列出边计数，超限的压缩包不会被解包；只出现在文件名里的目录也计数。压缩包头部的大小有上限，
作用于整个压缩包的头部会被拒收，读取压缩包在单独的进程里进行，该进程最多使用 512 MB 内存。超限的任务记 0 分并写明原因，其他任务继续。超过 256K 字符的回复会略去中间部分，
结果行、评审和训练看到的都是这一版本。

**剩余磁盘空间。** 每台主机同一时间只解一个压缩包，而且直接在作业目录里解，因此每次都按真实剩余空间计算。低于
`skill_lab_min_free_disk_mb` 时，新建和续跑作业会被拒绝（`507 skill_lab.disk_low`），运行中的作业也不再启动下一次智能体运行。
因此失败的任务标为 `score_valid: false`：它不能说明技能的好坏。

**任务 id** 用作目录名。新任务的 id 以字母或数字开头，只能包含任意文字的字母和数字、`.`、`_` 和 `-`，自动生成的 id 也一样。
任务集里已有的 id 只有在有害或无法运行时才会被拒绝：`.`、`..`、路径分隔符、控制字符、评估自己使用的名称
（`claude_raw.txt`、`….agentcore-old`），以及超出目录名长度的 id。这样的任务集要先改名才能保存或运行；其他旧 id 照常可用。

**控制台界面**（`/skill-lab`，`?view=tasksets|eval|train`）:任务集（train/val/test 划分，
行级校验直接用内置校验器自己的定位信息）、评估作业（任意状态的 Registry 技能或临时上传的
zip，日志实时跟随，逐任务的硬/软评审结果，产物浏览器）、训练作业（实时分数曲线与带
ACCEPT/REJECT 闸门判定的步骤时间轴，SEED→BEST 差异对比，为被中断的运行提供从 checkpoint
恢复），以及发布（经记录更新路径做次版本号递增;记录会落回 DRAFT——界面上给出可选的
重新批准）。Registry 抽屉通过「在 Skill Lab 中评估」链接到这里。

**保存前审阅生成的任务。** 生成作业成功后写出不可变的 `out/generated_tasks.json`；控制台把它渲染为
可编辑的审阅列表（每行：`id`、`question`、`rubric`、可选的 `task_type`、排除/恢复开关，以及只读的
「documents」标记），**操作员点击保存之前不会写入任何内容**——保存为新任务集
（`POST …/import-taskset`）或追加到扩展目标（`POST …/apply-expansion`）。保存请求只携带一份*选择*：
`tasks: [{index, id?, question?, rubric?, task_type?}]`，其中 `index` 是该行在 `generated_tasks.json`
中的位置，四个字段是唯一接受的作者编辑（`extra="forbid"`，`index` 为严格整数、不做类型强转，各字段有
长度上限，行数不超过 `MAX_TASKS_PER_SPLIT`）。未出现在选择中的行被排除；省略的字段保留生成值；
`task_type: ""` 清除该字段。服务端从作业自己的产物重建其余所有字段——`files`、`target_skills`、
`attachments` 声明——然后走原有流水线（剥离派生字段 → 绑定快照附件 → 校验器子进程 → 暂存区交换），
因此客户端无法借审阅植入文件描述符、路径或评审契约。错误的选择（为空、索引越界或重复、编辑后 id 重复），
以及扩展时与**任一**现有分割冲突的 id，都会在写入前被拒绝并保持作业未导入状态；不带 `tasks` 的请求
（或旧的无请求体 apply）仍会原样保存全部生成行。草稿只存在于客户端：切换作业会重置，状态轮询或切换语言不会；
保存进行中时编辑器、重置与保存按钮均被锁定；操作员切换作业、离开该界面或回到同一作业之后才返回的结果会被丢弃
（按视图代数计数器判断，作业副作用每次运行与清理时都会递增），不会驱动控制台导航；服务端写入本身保留。
**保存之后作业页展示的是生成器的原始输出，只读并明确标注**——控制台不保存选择的回执；被排除或编辑过的行只存在于
任务集中，页面会链接到它（`imported_taskset_id`，或扩展目标）。被拒绝的保存按错误码加结构化 `detail` 本地化
（重复/冲突为 `{ids}`，错误引用为 `{reason, index, count}`），因此中文界面不会显示英文的服务端句子，也不会丢失其中的 id。

台账:`skill_lab_tasksets` + `skill_lab_jobs`（按 workspace 限定范围）;产物存放在
`data/skill-lab/` 之下（任务文件、作业日志、CLI 的 out/ 目录树——内容的事实来源是这些文件，
不是台账）。

**产物浏览器。** `GET /api/skill-lab/jobs/{job_id}/artifacts?path=`（目录列表，或上限
512 KB 的文本读取）与 `GET /api/skill-lab/jobs/{job_id}/artifacts/raw?path=`（逐字节下载）
对调用方 workspace 所拥有的任意作业开放，不限状态：尚未写出
`out/` 的作业返回空的根目录列表，已消失的子路径则是 404。服务端的路径守卫（`_safe_resolve`：
拒绝绝对路径、`~`、反斜杠与 NUL，两侧都做完整的 resolve，因此被植入的符号链接无法扩大窗口；
随后 `_open` 打开时不跟随任何链接，检查之后才出现的链接同样无效）是唯一
权威；控制台从不请求其之外的任何路径。控制台对排队中、运行中与已结束的作业都显示浏览器，
并且**从不轮询目录树**——列表与打开的文件都带有「已于 … 刷新」的时间戳和手动刷新按钮，刷新
失败时保留上一次成功加载的内容并标注其加载时间，而不是清空。每个响应都会与其发出时的作业、
路径和请求代次核对（结果接口逐行读取 `results.json`；单行或其他结果文件超过 32 MiB 时返回
`413 skill_lab.results_too_large`），因此上一个作业、目录或文件的迟到响应不可能落到当前选择上（包括查看器
已关闭之后）。`.md` 产物提供「预览／源码」切换：预览复用 Chat 的渲染栈（GFM 表格、围栏代码
高亮、不加载 `rehype-raw`——产物中的 HTML 是惰性文本），但在 `skillLab/ArtifactMarkdown.tsx`
中采用更严格的链接策略——相对链接以当前文件所在目录为基准在 `out/` 内解析
（`artifactLinks.ts`）并经同一受 workspace 限定的 API 打开，http/https/mailto 链接在新标签页
打开并带 `rel="noreferrer noopener"`，其他协议、绝对路径、越出根目录、百分号编码格式错误或
暗含编码分隔符（`%2F`、`%5C`、`%00`）的链接一律渲染为惰性文本，图片从不抓取（以占位文字标出
来源；树内图片作为产物打开）。源码模式逐字显示服务端截断后、按 UTF-8 解码的文本（不做渲染）；
只有原始下载才是逐字节精确的。截断提示在两种模式下都会显示。

**评估 token 用量。** CLI 写出的 `results.json` 每一行可能携带内置生产者实际观测到的 token
计数：目标 rollout 的 `usage`（来自 exec transcript——claude transcript 给出 `input` /
`cache_write` / `cache_read` / `output` 以及一个 `total`；codex transcript **只**给出总数，
四个分项计数是字面上的零）与评审方的 `judge_usage`（仅 `input` / `output`——agentic 评审
worker 把缓存读写折算进 `input`，chat 评审根本看不到缓存计数）。后端
（`skill_lab/artifacts.py`）逐行校验后投影为 `token_usage.{target, judge}`，再按侧汇总到
summary 上，**不改动**任何评分语义（score 无效的行仍被排除在通过率分母之外，但它们的用量照常
计入——token 确实消耗了）。这层投影刻意从严：没有任何一行上报的计数为 `null`（未知，绝不是
0）；bool、负数、NaN/inf、小数或非数值的计数会被丢弃并把该行标为 `malformed`，而不是折算成零；
`total` 超出分项之和的部分记为 `unattributed`（codex 的仅总数形态，此时其零占位符按未知上报；
只上报 `total: 0` 也仍是一次上报），低于分项之和的 total 则被忽略。原始的 `usage` /
`judge_usage` 保留在行上，仅在文件带有 `NaN`/`Infinity` 字面量时做可序列化处理。summary 侧
区分**上报覆盖度**（`reports_complete`：每一行都干净上报——`rows` / `reported_rows` /
`missing_rows` / `malformed_rows`）与**拆分完整性**（`complete`：上报完整，且凡有任何一行上报过
的计数都被每一行上报了；逐计数的 `counter_rows` / `counter_complete`）。只有部分行上报的计数是
部分求和，控制台标出 `k/n`——一行 claude 加一行 codex 仅总数，永远不会显示为完整拆分。`scope`
恒为 `reported`：这是对上报了用量的任务的观测统计——不是计费总额，控制台也不给出任何费用估算。
控制台在结果磁贴下方以「TOKEN 用量」表格展示，并在展开的任务行中逐任务展示，未知计数一律显示为
破折号。

## Agent IDE —— 基于 AgentCore 上 codex 的远程 Web IDE

第五种构建 Agent 的方式（父任务 `10-19-coding-agent`）：成员在浏览器 IDE（`/v2/coding`，`?view=repo&id=`）中打开代码仓库，与在 AgentCore microVM 内编写、运行和测试代码的 codex Agent 对话，然后把完成的代码仓库交给 Launchpad，通过现有的 `byoc` 管道部署——结果是一个普通的、受治理的 Agent。

**运行时（平台所有，管理员安装）。** 每个 workspace 一个 AgentCore Runtime `launchpad_coding_runtime`，镜像源码在 `backend/app/coding/image/`（零依赖的 Node 22 服务，通过 stdio JSON-RPC 驱动 `codex app-server`；codex 版本固定，内置 Agent Toolkit for AWS 插件）。模型走 codex 内置的 `amazon-bedrock-runtime` provider（bedrock-runtime `/openai/v1`，SigV4——不走 Mantle）；可选模型为 `Settings.coding_models`，每个回合可选推理强度。执行角色只授予 ECR 拉取、自己的日志组以及对编码模型和 `project/default` 的 `bedrock:InvokeModel*`：microVM 中的任何 shell 都能读到这些凭证，所以角色**没有 S3 权限**。会话存储挂载在 `/mnt/workspace`（1 GB；运行时版本更新后以及闲置 14 天后会被清空）；codex 的 SQLite 和依赖目录放在本地磁盘。只由管理员安装、修复和卸载（`/api/coding/runtime*`，一个 `Job`），绝不在启动或读取时安装；资源键 `coding_runtime_*`（不在 `REQUIRED_RESOURCE_KEYS` 中）。

**动作协议。** 后端的每次调用都是一次短的 `InvokeAgentRuntime`（`app/coding/runtime_client.call`），请求为 `{action, …}`，应答为 `{ok, result | error{code}}`：`status`、`start_turn`、`interrupt`、`events`（按 seq 编号的事件日志长轮询，`compact` 会丢弃已完成条目的增量）、`tree`、`read_file`（`rev: head | turn`）、`write_file`（`expected_sha256`）、`changes`、`diff`、`snapshot` / `export` / `upload_file`（上传到预签名 PUT）。每条 app-server 通知都写入会话存储上的 `.launchpad/events.jsonl`，读取方按 seq 获取，因此刷新、重连或后端重启都不会丢失任何内容。

**代码仓库（`backend/app/coding/`）。** 台账 `coding_repos` + `coding_turns`（workspace 作用域）。代码仓库在**任何可见性模式下都只属于创建者**——刻意比 `resource_visibility` 更严格，因为代码仓库是一个在线 shell 加代码：所有权绑定到不可变的主体（`assistant/principal.principal_of` → `user:<id>` | `config-admin` | `local-operator`），所有按 id 访问的路由都经过 `repos.repo_in`（他人的或不存在的 → `404 coding.repo_not_found`）。管理员可以列出全部代码仓库（`?all=1`）并删除任意代码仓库，但绝不能打开他人代码仓库的 IDE、读取文件、订阅事件或运行回合。每个代码仓库拥有一个稳定的 `runtimeSessionId`（64 个字符，创建时生成）；代码仓库之间从不共享会话。代码仓库是成员在编码运行时上的 git 工作目录，不是组织架构里的项目。在 microVM 内它仍位于 `/mnt/workspace/project`（运行时镜像的目录布局，为已安装的运行时及其快照保持不变）；改名之前的台账（`coding_projects`、`coding_turns.project_id`）会在启动时原地改名（`core/db._migrate_coding_repo_rename`）。

**回合是异步的。** `POST …/turns` 认领代码仓库（`UPDATE … WHERE status='idle'`——每个代码仓库同时只有一个回合），在 microVM 中启动回合并立即返回 `running` 状态的回合行；回合在 `/ping HealthyBusy` 下运行（≤ 8 小时），所以离开或刷新页面、重启后端都不会中断它。`POST …/interrupt` 中断回合。台账丢失的运行时回合（后端在运行时应答与提交之间崩溃）会在下一次启动时被接管。

**事件流（SSE）。** `GET …/events?after=<seq>`（或 `Last-Event-ID`）先发送 `status` 帧，然后以 `id: <seq>` / `event: event` 发送每条事件日志记录，空闲时发送 keep-alive 注释，25 分钟后发送 `reconnect`，失败时发送 `error {code, message}`（`app/coding/stream.py`）。**空闲模式：**回放读完且运行时没有在跑回合后，事件流每 2 秒轮询一次*台账*而不是运行时，这样打开着的 IDE 标签页不会让空闲的 microVM（按内存计费）在 15 分钟空闲超时后继续存活；一旦有新回合被认领，就切回运行时长轮询。路由以异步响应体提供事件流：阻塞的步骤在工作线程中执行，空闲时的等待则在事件循环上进行，所以打开着的空闲标签页不会占用共享工作线程池中的线程。

**结算与持久化。** 回合结束后，运行时立即追加 `launchpad/turnUsage`（或 `launchpad/turnAbandoned`）。先看到它的一方——SSE 代理或 **watcher**（`app/coding/watcher.py`，一个守护线程，每 15 秒一次，`LAUNCHPAD_CODING_WATCHER_ENABLED`）——用 `UPDATE coding_turns SET settled_at=…, usage=… WHERE … AND settled_at IS NULL` 结算；只有胜出者请求快照。回合行按 codex 上报的原样记录计数（`inputTokens` 包含缓存命中和缓存写入的 token，`outputTokens` 包含推理 token）。watcher 还会把运行时已不再运行的回合（会话存储从较旧的快照恢复）或超过 8 小时生命周期的回合标记为 abandoned，释放失效的启动认领，并为保存过的文件做快照（30 秒防抖）。快照通过后端签发的预签名 URL 写到 `s3://<artifacts>/coding/<ws>/<repo>/snapshots/<ts>.tgz`（保留最新 3 份）；每个动作都携带最新快照的预签名 GET 作为 `restore_url`，所以会话存储被清空的 microVM 会先恢复代码仓库再做其他事。

**文件。** IDE 读取目录树、文件内容（工作区、`HEAD` 或最近一个回合的基线）、变更列表和统一 diff，并以乐观的 `expected_sha256` 保存文件（`409 coding.file_conflict` 携带当前哈希）；回合运行期间拒绝保存。路径在任何调用前先由后端检查（绝对路径、`..`、NUL、`.git`），运行时的路径守卫是最终判定。

**下载。** `POST …/download`（仅所有者，回合运行期间也可用）把单个文件（`{path}`，文本或二进制，≤ 200 MB）或整个代码仓库打包成 `<repo>.zip`（不传 `path`：与部署导出相同的文件集合，≤ 50 MB）交给浏览器。字节从不经过 `InvokeAgentRuntime`：后端在 `coding/<ws>/<repo>/downloads/<ts>-<rand>/` 下签发预签名 PUT，运行时把文件（`upload_file`）或 zip（`export`）上传上去，后端再返回一个有效期 5 分钟、带 `Content-Disposition: attachment`（ASCII 的 `filename` 加 RFC 5987 的 UTF-8 `filename*`）的预签名 GET，浏览器就地保存文件（`app/coding/downloads.py`）。超过 15 分钟的下载对象会在该代码仓库下一次下载时清理；删除代码仓库会删除其整个前缀。

**部署交接。** `POST …/deploy`（`perm:agents.deploy`）先为代码仓库做快照，让运行时把代码仓库文件打成 zip 上传到预签名 PUT，再下载并用 `byoc_uploads.stage_upload` 暂存（与成员上传相同的检查），然后创建一个以调用者为创建者的 `byoc` Agent（`routers.agents.start_create`，即 `POST /api/agents` 背后的代码），或重新发布该代码仓库已有的 Agent（`republish_agent`，即重新部署背后的代码）。下载导出文件前会先按 250 MiB 的 BYOC zip 上限检查其大小（microVM 中运行的是任意代码）。仓库根目录有 `Dockerfile` 时选 `container_source`，否则选 `code_zip`（`main.py`）。代码仓库的 `AGENTS.md` 会告诉编码 Agent BYOC 约定。

## SQLite 台账与 job/event 模型

廉价且本地的状态存放在 `data/launchpad.db` 的 SQLite 台账中
(`backend/app/models/ledger.py` 加评估/优化模型):

| 表 | 内容 |
|---|---|
| `agents` | Agent 记录——name、method、status、ARN、resource id、registry record id、version、spec |
| `deployments` | 每次部署一行——五阶段数组,含各阶段 status/detail/时间戳 |
| `jobs` | 异步工作(type `deploy_agent`)——status + 阶段事件的 JSONL `log` |
| `chat_sessions` | Chat 交互 session——轮次、actor、最近活跃时间、显式结束 runtime 会话后的 `ended_at` |
| `mcp_tool_reviews` | 托管 MCP 服务器、Lambda 工具目标与已纳管外部目标的工具审批——工具清单快照及其哈希、相对已批准清单的差异、提示、状态（`reviewing`/`approved`/`rejected`/`superseded`）、来源（`deploy`/`drift`/`baseline`/`rollback`）、申请人、审批人、备注，以及批准后的重新发布状态 |
| `mcp_servers` | 每个托管 MCP 服务器一行——其网关目标调用的端点（`DEFAULT` / `live`）、固定的 `live_version`、最近一次健康检查与最近一次后台操作（回滚、Cedar 脚手架） |
| `lambda_tool_targets` | 控制台创建的 Lambda 网关目标——Lambda ARN、目标名与 id、内联工具 Schema、状态（`reviewing`/`publishing`/`live`/`failed`/`rejected`）、创建者 |
| `external_mcp_targets` | 纳入工具审批的手动创建 MCP 服务器网关目标——目标 id 与名称、端点、纳管人、最近一次漂移检查 |
| `users` | 注册创建的控制台账户——用户名/邮箱、pbkdf2 密码哈希、角色、状态(`pending`/`active`/`disabled`)、`expires_at`(审批前为空)、最近登录与登录次数(内置 admin 仅来自配置,不入表) |
| `api_keys` | 公开 API 密钥——sha256 哈希 + 前缀(从不存明文)、创建者(`created_by` 用户 id + `created_by_name`,旧密钥为 NULL)、`last_used_at` |
| `policy_decisions` | 治理决策日志——principal、tool、ALLOW/DENY、原因 |
| `eval_datasets` / `eval_runs` | 评估数据集(legacy prompt 或 devguide scenario + 描述 + 最近一次 AWS 同步信息)与运行状态(分数或 insight 树;窗口运行以 `dataset_name="window:<N>h"` 编码范围) |
| `online_eval_configs` | 控制台为某个 agent 创建的在线评估配置——只存标识(config id/ARN/名称、agent、service name、源日志组);状态、rule 与 evaluators 始终从 `GetOnlineEvaluationConfig` 读回。没有行的配置在读取时按名称归类(`exp_*`/`can_*` → 实验持有,其余为外部) |
| `experiments` | 优化闭环——阶段 + 各阶段产物,可恢复 |
| `resource_creators` | 通过控制台创建的纯 AWS 资源的创建者——(workspace、`kind` = `knowledge_base` \| `evaluator`、AWS 资源 id)→ `created_by` / `created_by_name`;控制台删除资源时一并删除 |

**资源创建者。** 每个用户管理的资源都记录创建它的控制台主体，语义与 API 密钥相同：
`created_by` 是创建者的 `users.id`（归属键；配置 admin 与关闭认证时的本地操作员没有
`users` 行，记为 NULL），`created_by_name` 是创建时的用户名（仅用于展示）。台账型资源在
各自的行上带这两列——`eval_datasets`、`eval_pipelines`、`eval_runs`、
`online_eval_configs`、`experiments`、`runtime_canaries`、`skill_lab_jobs`、
`skill_lab_tasksets`、`managed_memories` 与 `agents`（其原有的 `owner` 列仍只是来源标签）；
知识库与自定义评估器只存在于 AWS，改用
`resource_creators`。唯一的模块 `app/services/creators.py` 负责写入（路由中用
`Creator.of_request`，服务函数接收仅限关键字的 `creator`）并输出这两个响应字段，因此每个
列表与详情响应都带有它们。代表某人执行的进程内路径：评估资产物化器为其创建的数据集与评估器
记录计划的审批人，pipeline 运行为其创建的数据集记录发起运行的人，在线评估报告运行记录
`/reports` 的调用者。没有人类主体的路径——Skill Lab 示例、bootstrap 记忆、实验/灰度持有的
在线评估配置、发现的资源——不记录任何创建者。旧行不回填（两个字段均为 NULL，控制台显示
"—"），也没有任何请求体可以携带创建者。被纳管（adopt）的记忆保留执行纳管的管理员的
名字，但没有 `created_by`：它在 AWS 中早已存在。`created_by` 也是 workspace 可见性隔离所依据的
归属键（见「Workspaces —— 成员资源可见性」）。

**Job/event 模型。** 创建 Agent 返回 `202` 并带一个 `job_id`。部署 job 在后台线程
运行,每次阶段切换向 `Job.log` 追加一条 JSONL 事件;`GET /api/jobs/{id}` 返回这些
事件,`GET /api/agents/{id}` 返回 `Deployment.stages` 数组。随 job 完成,Agent 从
`deploying → active`(或 `failed`)。在任何阶段之外抛出的失败（job 的 workspace 行已不
存在、方式未注册、台账行缺失）会以同样的方式落到 Agent 上:`Job`、`Deployment` 与
`Agent` 三者都被标记为 `failed` 并带上错误，一条 `error` 事件被追加到 `Job.log`，而管道
的 `launchpad.deploy` logger 会把每一次阶段失败或 job 失败都报告到进程日志。权威的资源
状态(runtime 状态、注册记录状态、评估/trace 数据)始终存放在 AWS;台账只保存标识符与
派生的进度。

## 控制台布局断点

控制台以桌面为主,但在 `frontend/src/theme/app.css` 中有两个刻意设计的响应式
层级。**1180 px** 以下,所有双栏网格(`.grid-2`、`.reg-grid`、`.chat-grid`、
`.eval-grid`、治理/可观测网格以及 `.mem-grid-3`)折叠为单栏,其子元素获得
`min-width:0`,因此过宽的子元素(curl `<pre>` 块、很长的键值行)会在自己的面板内
滚动,而不是把网格轨道撑宽。**720 px** 以下,侧栏变为横向导航条,顶栏隐藏身份文字,
并且页面整体绝不允许横向滚动:过宽的内容要在自身容器内滚动或换行。表格是宽度的
主要来源,因此共享的 `DataTable` 组件以及所有不是 `.panel` 直接子元素的原生
`<table>` 都包在 `.table-scroll` 容器中(`overflow-x:auto;min-width:0`,表格放得下
时不产生任何效果);直接位于面板下的表格由 `.panel:has(> table)` 规则覆盖。
工具栏(`.tabs`、`.tabs-actions`)、筛选选择器(`.filters .fsel`、`.fsearch`)、
创建向导步骤条(`.steps`)和列表行(`.histrow`)在该断点下换行或收敛到面板宽度。
新页面应复用 `DataTable` 或 `.table-scroll` 容器,而不是设置页面级宽度;
两个层级都不影响 ≥ 1180 px 的布局。

## 错误信封与 AWS `ClientError` 映射

所有错误都经 `app/core/errors.register_error_handlers` 注册的处理器以 `{code, message, detail}`
信封离开后端;控制台通过 `apiErrors.*` i18n 块(`lib/api.ts` 的 `localizedMessage`)翻译 `code`,
无对应文案时回退到 `message`。服务层预见到的失败以自有错误码抛出 `AppError`(`kb.not_found`、
`agent.not_found`、`memory.unavailable`),它们永远优先——因为在 `ClientError` 逃逸之前就已抛出。

没人预见的 AWS `ClientError`——URL 里写错的 id、IAM 缺口、限流——会在正在签名请求的任意路由上
爆炸,所以只在一处映射而不是逐路由处理:全局 `ClientError` 处理器把 `ResourceNotFoundException`
→ 404 `aws.not_found`、`ValidationException` → 400 `aws.validation`、`AccessDeniedException` /
`UnauthorizedException` → 403 `aws.access_denied`、`ThrottlingException` /
`TooManyRequestsException` / `ServiceQuotaExceededException` → 429 `aws.throttled`、
`ConflictException` / `ResourceInUseException` / `RetryableConflictException` → 409 `aws.conflict`;`message` 去掉 botocore 的
`An error occurred (…) when calling the … operation:` 前缀,`detail` 携带
`{aws_error_code, operation}`。映射是刻意封闭的列表(`AWS_ERROR_MAP`):其他错误码原样重抛,
仍是带完整堆栈的未处理 500,确保真正意外的 AWS 失败依然醒目。跨账号 `AssumeRole` 失败先行判定,
保留 502 `workspace.assume_role_failed` 诊断。Memory 路由的 `memory.unavailable` 包装会放行
可映射的 `ClientError` 到此处理器,因此未知 actor 的 toast 显示本地化的"未找到"文案而不是 boto
原文。`tests/test_errors_aws.py` 固定了这张表;不要为这些错误码再加逐路由的 `except ClientError`。

## 控制台故障态(后端不可达)

控制台绝不会把"读不到"呈现为"账户为空"。两条规则是关键:

- **顶栏健康芯片绑定 `/api/health`。** `useHealth` 在挂载时、每 30 s、以及 `window`
  的 `online` / `focus` 事件时立即探测,并返回
  `{ health, status: "loading" | "ok" | "down", refresh }`。`Topbar` 只在
  `status === "ok"` 时渲染绿色 LED 与 `topbar.allSystemsGo`;探测失败(无响应、5xx、
  开发代理返回的非 JSON 正文)或尚未返回时,渲染同尺寸的芯片、`crit` LED 与
  `topbar.backendDown`。上一次成功的载荷会在故障期间保留,后端重启时区域 / 账户芯片
  不会变空。
- **列表加载失败渲染共享的错误态,而不是空态文案。**
  `components/LoadError.tsx`(也可通过 `DataTable` 的 `error` / `onRetry` 属性使用)
  是唯一的"加载失败:… · 重试"区块;概览(指标卡、发布动态、健康行)、注册表、知识库、
  对话(智能体选择器)、评估运行与实验列表都使用它,与既有的可观测 / 治理错误区块一致。
  "创建你的第一个 …" / "暂无记录" 文案只在 200 返回空列表后渲染;已加载过的行在之后的
  轮询失败时保留,重试按钮会重新发起请求。按路径 fetch 的页面使用 `lib/api.ts` 中的
  `getJson` / `responseMessage` / `errorMessage`,使消息遵循 `apiErrors.*` 本地化规则
  (未收到 HTTP 响应的请求对应 `apiErrors.network`)。

## 失效的深链接会说明资源已不存在

id 不再能解析的深链接绝不会静默回退。共享的 `components/StaleLink.tsx` 是唯一的提示
区块("`<类型>` `<id>` 在当前工作区已不存在 —— 请从下方表格中选择。",`staleLink.*`,
可关闭),`components/useStaleParam.ts` 是与之配套的 hook:调用方传入参数的当前值与
自己的判定 —— 只有列表已加载而其中没有该 id、或详情请求返回 4xx(上文 `ClientError`
映射中的 `aws.not_found` / `aws.validation` / `aws.access_denied`)时才为真 —— hook 记下
id 供提示使用,并通过 `setSearchParams(..., { replace: true })` 一次性去掉该参数,同一
链接不会再次触发,页面随后就是一次普通访问。列表加载失败*不是*判定:该状态归
`LoadError`,参数保留以便重试。已接入的界面:评估 `?view=datasets&ds=`(本地行在本地
列表加载后判定,`cloud:` 行在云端列表加载后判定)、`?view=evaluators&ev=`、
`?view=online&oe=`、`?view=experiment&exp=`,对话 `?agent=`(连同其伴随的 `?session=`
一并去掉),以及知识库 `?view=detail&kb=` —— 缺少 `kb` 时以同样方式提示
(`staleLink.bodyMissing`),而不是永久 LOADING。对话是唯一不得挑选替代品的界面:选择器
停在 `chatPage.pickAgent` 占位项(`value=""`)直到用户选择,因为自动选中的智能体会静默
接收下一条提示词。有效链接仍像以前一样精确选中对应的行 / 智能体。

## 禁用的主操作说明缺了什么

表单的主操作按钮绝不会只是"变暗"。共享的 `components/Btn.tsx` 接受可选的
`disabledReason`;按钮处于 `disabled` 且给出了原因时,渲染 `title={reason}`,并在旁边
渲染一个同级的 `.btn-hint`(等宽字体、`--ink-3`,与 `.dim` 辅助文字同一视觉权重),按钮
通过 `aria-describedby` 指向它。按钮可用时,或未给出原因时,不渲染任何提示元素。原因由
计算 `disabled` 的*同一组*谓词按顺序推导,第一个未满足的谓词即为提示内容;该属性从不
改变按钮*何时*被禁用,只改变控制台对此说了什么。所有原因都是 i18n 键(en + zh-CN)。
目前接入的表单:注册表登记(`▲ REGISTER` — 名称规则 / MCP URL / SKILL.md)、注册表编辑
(`▲ SAVE` — 无更改 / bundle 无效)、知识库创建(`▲ CREATE` — 名称规则 / 无文件 / 无存储桶)、
在线评估创建
(`▸ CREATE` — 未选智能体 / 未选评估器 / 未选洞察)以及工作区详情的 `RUN BOOTSTRAP`
(hub 工作区 / 正在运行 / 已为 READY)。忙碌态(`saving`、`busy`)刻意不带原因:按钮文字
本身已经说明正在发生什么。

## 本地进程拓扑

`./start.py` 启动平台的两个后台进程,等待全部 HTTP 健康检查通过,并把进程归属
信息和日志写入 `.run/`。`./stop.sh` 只会优雅停止这些已记录的进程组。默认模式
使用开发服务器;`./start.py --prod` 会构建平台前端,提供生产构建预览,并关闭后端
自动重载。`bash scripts/dev.sh`(`make dev`)仍是绑定当前终端的前台运行方式；它默认也只绑定
loopback，并读取与 `start.py` 相同的两个绑定地址变量。

| 服务 | 端口 | 覆盖变量 |
|---|---|---|
| platform backend | 8000 | `PLATFORM_API_PORT` |
| platform frontend | 5173 | `PLATFORM_UI_PORT` |

生命周期脚本会在配置端口已被占用时立即失败。开发模式默认仅绑定 loopback;
生产模式把 UI 与 API 服务都绑定到 `0.0.0.0`。可通过 `LAUNCHPAD_HOST` 和
`LAUNCHPAD_API_HOST` 覆盖绑定地址。
