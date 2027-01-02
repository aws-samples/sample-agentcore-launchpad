# 故障排查 / Troubleshooting

在 AWS 上构建与运行本平台时遇到的真实、已验证的坑。以下每一条都在实现过程中被
实际观察到——没有一条是臆测。

English: [troubleshooting.md](troubleshooting.md)

## 账号与环境

- **AgentCore 预览需按账号开启。** Runtime、Harness、Gateway、Policy 与
  Evaluation 都是预览功能，必须先在 `us-west-2` 为你的账号开启，bootstrap 才能
  成功。Agent Registry 已 GA（自 2026-08-06 起使用 `agent-registry` 命名空间，见
  [registry-ga-migration.md](registry-ga-migration.md)），无需开启预览。
- **新建 Agent 的默认模型是 `global.moonshotai.kimi-k3`**（`agent_default_model_id`，
  环境变量 `LAUNCHPAD_AGENT_DEFAULT_MODEL_ID`）。新建 Agent 默认使用该
  inference profile；其他模型仍可选择，已有 Agent 保留各自的 `model_id`。可在
  AgentSpec 中用 `model_id` 逐个覆盖，或按
  [setup.zh-CN.md → 切换模型](setup.zh-CN.md#切换模型) 修改默认值。
- **账号里没有 OpenAI / Anthropic 模型。** 平台自己调用的模型默认是 OpenAI 与
  Anthropic 的（评审 `global.openai.gpt-6.1-sol`，意图与建议问题
  `global.anthropic.claude-sonnet-5-5`，以及 actor、架构师、架构助手等），这类账号
  会看到评估器创建被拒、意图视图降级，或这些功能报 `AccessDeniedException`。管理员在
  **admin → 配置 → 模型设置** 里切换（选模型、**测试**、**保存**，立即生效）；或在
  主机上用 `scripts/switch_models.py` 探测账号，把能用的替代模型写进
  `/etc/launchpad-models.env`（见 [setup.zh-CN.md → 切换模型](setup.zh-CN.md#切换模型)）。
  Claude Agent SDK 和 Skill Lab 的 claude / codex 路径不能换成其他
  家族。换评审模型会改变评估分数。
- **`make bootstrap` 停在 `UpdateTraceSegmentDestination`，报
  `AccessDeniedException: XRay does not have permission to call PutLogEvents on
  the aws/spans Log Group`。** 该账号/区域从未开启过 Transaction Search，没有任何
  CloudWatch Logs 资源策略允许 X-Ray 写入 `aws/spans`。bootstrap 现在会在更新之前放置
  `TransactionSearchXRayAccess`；旧版本请先更新代码，再重新运行 `make bootstrap`（它是
  幂等的，已部署的栈和已创建的资源都会复用）。
- **`config/launchpad.yaml` 已 gitignore。** 它包含账号 id 与演示凭证,因此从不
  提交。若缺失(全新 clone,或你删了它),重新运行 `make bootstrap`——它是幂等的,
  会从既有资源重写该文件。
- **uv 管理的 venv 需要 `uv run`。** 后端/基础设施命令请通过 `uv run …` 运行
  (如 Makefile 所示)。zip package 阶段还需要 venv 内的 `pip`——uv venv 不自带,
  因此它被声明为显式依赖。

## 部署耗时与行为

- **部署耗时因方式而异:** harness ≈ 30 秒(无构建),zip ≈ 1–3 分钟(含 ARM64
  wheels 的 `pip install`),container ≈ 2–4 分钟(CodeBuild docker build + push)。
  通过 `GET /api/jobs/{id}` 或 Agent 的 `deployment.stages` 查看进度。
- **Harness 发布可能需要数分钟。** 重新发布 harness 会重建其底层 runtime;一次实测
  的 `UpdateHarness` 约 6 分钟才到 `READY`,因此部署会等待 `harness_ready_timeout_s`
  （默认 1200 秒），期间 Agent 保持 `deploying`。超过后 AWS 仍是 `UPDATING`，Agent
  会以 `HarnessPublishTimeout … AWS may still finish it` 失败。这不是 AWS 报告的失败：
  加载或刷新 Agent 时会重新读取该 harness——`READY` 则从 `deploy` 之后的阶段继续部署
  （注册表记录、版本戳）并把 Agent 置为 active；`*_FAILED` 则保持失败并显示 AWS 给出的
  原因；仍是 `UPDATING` 则保持原状，等下一次刷新。
- **有的调用正常，有的约 130 秒后报 `Runtime initialization time exceeded` 或
  `Runtime health check failed or timed out`，没有别的错误。** 请检查 Agent 的执行角色是否
  还能拉取该端点所服务版本的镜像：对它的镜像库有 `ecr:BatchGetImage` 和
  `ecr:GetDownloadUrlForLayer`，对 `*` 有 `ecr:GetAuthorizationToken`。AgentCore 的这个报错
  不会提到权限。已经启动的实例还会继续应答几分钟甚至更久，所以单次测试可能成功；请同时
  发起十几个新会话来判断。重新部署 Agent 会重新写入角色。
- **容器镜像以非 root 用户运行。** 方式A 镜像以用户 `agent` 构建并运行——你自定义
  Dockerfile 时请保留这一点。
- **分享链接、IM 渠道或 `/v1` 回答智能体暂时不能使用**（`403 share.paused`、
  `403 agent.external_entry_paused`）。这个智能体能运行命令，或会把问题转给能运行命令的智能体，
  而管理员还没有放行。原因见它详情页的“对外访问”。见
  [upgrade.zh-CN.md](upgrade.zh-CN.md#控制台以外的人和能运行命令的智能体)。
- **分享链接、Slack 或飞书回答“目前只支持文字”。** 那里不读文件、图片、语音等内容，同一条消息里的文字照常
  回答。Slack 频道和飞书群里，只有 @ 了机器人的消息才会回；飞书的文件消息不能 @ 人，所以群里不回。同一个人在
  同一个聊天里，五分钟内只收到一次。控制台的对话页可以添加附件。
- **飞书机器人在群里不回答。** 群里只回答 @ 了它的消息，话题里也一样；@所有人和 @ 别的机器人不算。如果 @ 了仍然
  没有回答，请打开 V2 对话页的分享对话框：如果 Launchpad 查不到哪个机器人属于这个应用，那里会提示原因和处理办法。
  应用还需要有接收群消息的权限。
- **Claude Agent SDK 智能体不再运行技能的脚本。** 它能读技能的说明和文件，但没有命令行；部署日志会
  列出带脚本的技能。请改用勾选了 Shell 的 Harness，或 Strands 的沙箱工具。

## Registry

- **记录异步落定。** 新记录先是 `CREATING`,片刻后转为 `DRAFT`——若立即回读,请
  轮询。
- **`DEPRECATED` 为终态。** 没有 `PUBLISHED` 状态;`APPROVED` 即为上线状态。
  生命周期为 `DRAFT → PENDING → APPROVED`,禁用记录会将其置为 `DEPRECATED`,且不可
  再返回。
- Descriptor schema 版本要求严格(MCP `2025-07-09`,skills `0.1.0`)——平台发送
  服务所期望的确切版本。
- **从 git 或 URL 导入技能被拒绝。** 后端只连接检查过的公网地址
  （见 [architecture.zh-CN.md](architecture.zh-CN.md#技能下载可以连接到哪里)）：
  - `host '…' does not resolve`：域名必须能在后端主机上解析；只有 git 导入且该域名走代理时例外。
  - `importing from git needs git 2.37 or newer`：旧版 git 无法固定到检查过的地址。请升级 git，
    或把技能打成 `.zip` 上传。
  - `A private repository needs an access token`：不使用服务器 git 配置里的凭证助手、
    `http.extraHeader` 和 cookie 文件，请在 Registry 的 git 导入里填写访问令牌。创建 Agent 向导和
    **重新导入**没有令牌输入框：请改用 `.zip`，或把凭证写进运行后端的用户的 `~/.netrc`，git 仍会读取它。
  - 服务器上的 `url.<base>.insteadOf` 改写同样不生效，请直接填写镜像自己的地址。
  - `服务器上的 git 代理配置里没有主机名`：像 `http://` 这样的值会被 git 悄悄忽略并改为直连，
    所以导入会停止。请修正或删除该配置。
  - 只能经代理出网的主机上，URL 导入会失败：它从不使用 `HTTPS_PROXY`。git 导入会使用。
    `NO_PROXY` 列出的主机按直连处理。
- **重新导入时提示技能来自带用户名或密码的 URL。** 它们不会保存，所以无法再次下载。请在记录的编辑页上传
  `.zip` 替换文件，或用带用户名和密码的 URL 再导入一次（换个名称，或先删除此记录）。来源显示为
  `https://***@…` 的记录是在此之前保存的，仍留有密码；重新导入一次或删除记录即可清除。
- **`'…' is a symbolic link — refused`。** 技能只能包含普通文件。请在仓库里把链接换成真实文件，或把技能
  打成不含链接的 `.zip` 上传。仓库根目录本身就是技能、又有 `CLAUDE.md` 指向 `AGENTS.md` 这类链接时也一样。
- **技能文件的内容是 `version https://git-lfs.github.com/spec/v1`。** Git LFS 文件不会下载，
  只保留指针。请把含真实文件的技能打成 `.zip` 上传。

## 评估与优化

- **每账号仅一个活跃 batch evaluation。** 运行在一个账号锁后串行;已提交的运行会
  报告其 `queue_position`,并在锁释放后开始。这是预期行为,不是卡住。
- **batch evaluation 约 3–5 分钟;insights 约 15–20 分钟。** 一个快速的 2 条目
  打分运行数分钟内完成;失败归因 insights 运行则长得多。在 CloudWatch trace 被
  打分之前,运行会一直处于 `evaluating`。
- **小样本下 A/B 各臂指标滞后 > 30 分钟。** online-evaluation 指标需要时间填充,
  因此在只有少量调用时,verdict 会如实报告为 *insufficient-data*,而不是强行给出。
  要得到真实的显著性判定,请用更大的流量(或等待)。
- **需要参考答案的 judge 会在运行开始前被拒绝。** 自定义 LLM judge 的 prompt 若
  引用 `{expected_response}`、`{expected_tool_trajectory}` 或 `{assertions}`,这些
  值来自数据集场景。若运行范围是时间窗口 / 会话 id,或数据集本身不带这些内容,
  AgentCore 会对每个 (会话 × 评估器) 组合抛出
  `ValueError: Evaluator prompt requires: 'expected_response'`,整个 batch 在约
  10 分钟后以 FAILED 结束;因此控制台会直接以 `run.judge_needs_ground_truth`
  拒绝提交。修复方式:给数据集场景补上参考答案
  (`turns[].expected_response` / `expected_trajectory` / `assertions`),或编辑
  judge prompt 去掉该占位符。
- **失败的运行会写明原因。** batch 的 `errorDetails` 只统计伤亡("All 30 sessions
  failed");每条 trace 的真实原因只写在该 batch 自己的结果日志流里
  (`/aws/bedrock-agentcore/evaluations/batch-evaluations/results/<workspace>`,
  流名 `run-<batchEvaluationId>`)。现在运行记录的 error 同时带上两者,先读运行行,
  只在需要看其余 trace 时才去翻日志流。
- **「AWS 无法解析追踪数据」：是 Agent 的追踪问题，不是评估器出错。** 原始错误为
  `ToolSpanMappingException`、`AgentSpanMappingException` 或
  `SpanEventParsingException`：AgentCore Evaluations 收到了 span，但读不出所需的值，
  所以这些会话未能完整评分。其余会话照常评分；如果没有剩下任何会话，运行失败。这样的
  运行不能在架构助手中作为优化建议的来源。

  | 原始消息（[AWS 文档](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/diagnose-evaluation-skill-source.html)） | 读不出的内容 |
  |---|---|
  | `Failed to parse tool_output from tool-span with spanId: X and scope: Y` | 工具调用的结果 |
  | `Failed to parse user_query from agent-span with spanId: X and scope: Y` | Agent span 上的用户问题 |
  | `Failed to parse event body for span with id: X` | 该 span 事件记录的正文 |

  `Failed to parse` 后面的词是读不出的值，`spanId` 是要查看的 span，`scope` 是写入它的
  追踪库。AWS 文档只列出了上面这些名称；遇到其他名称时按同样方式理解。

  处理方法：检查该 Agent 使用的追踪库，重新部署，然后评估**新的**会话。已记录会话的
  追踪数据不会改变。如果是自有或导入的代码，请升级其 OpenInference 插桩库，或改用
  Agent SDK 自带的追踪。[服务从哪里读取每个值](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/supported-frameworks-generic.html)
  在 AWS 文档中按规范分别列出。

  已知缺口：`openinference-instrumentation-strands-agents` 在 0.1.10 及更早版本中，
  工具以空输入被调用时（例如没有参数的工具）不写 `input.value`。对于 OpenInference
  span，服务先从这个属性读取参数，没有时再读该 span 事件记录正文里的 `input`。
  从 0.1.11 起会写入 `{}`。以上是在本地检查该库写出的 span 得到的结果
  （0.1.0、0.1.2–0.1.6、0.1.8 和 0.1.10 有此缺口；0.1.11 和之后测过的八个版本没有，
  最高到 0.1.26），没有对服务实测。Launchpad 的模板不使用这个包。
- **Harness Agent 不参与 batch evaluation。** Managed-harness Agent 不暴露用于
  trace 范围限定的 span service name,因此 batch eval 面向 runtime 型 Agent
  (`zip_runtime` / `studio` / `container`)。UI 会说明这一限制。

## 知识库

- **创建返回 `202`，数据源在几分钟后才出现。** 托管知识库需要 1.5–3 分钟才离开
  `CREATING`，而它的数据源必须等到 `ACTIVE` 之后才能创建，所以
  `POST /api/knowledge-bases` 会立即返回，由后端线程
  （`knowledge._start_source_completion`）随后轮询并创建数据源。若后端在这个窗口内
  重启，线程随之消失，就会留下一个 `ACTIVE` 但**没有任何数据源**的知识库。详情页会
  把这件事说清楚并给出修复入口：「数据源还没建好。后端会在知识库变为 ACTIVE 后自动
  创建（通常 1–3 分钟）；若长时间没有出现，点右侧按钮补建——重复点击不会创建多个
  数据源。」（`knowledge.detail.sources.missingSource`），旁边是「补建数据源」按钮，
  它发出 `POST /api/knowledge-bases/{kb_id}/data-sources`。多点几次也安全：
  `_find_data_source_at` 会对同一桶/前缀返回既有连接器，而不是再建一个。
- **过早触发的同步会以 `409 kb.sync_not_ready` 被拒。** 数据源仍在预置（还不是
  `AVAILABLE`）时 `StartIngestionJob` 抛 `ValidationException`，已有同步在跑时抛
  `ConflictException`；`knowledge.start_sync` 把两者一起捕获，统一答以
  `409 kb.sync_not_ready`（「数据源可能仍在预置，或已有同步在运行」）。等数据源报告
  `AVAILABLE` 即可——控制台随后会自行发起首次 ingestion。在知识库的*其他*路由上，
  这两个 AWS 异常并不在本地捕获，而是经全局映射到达控制台，即 `400 aws.validation`
  与 `409 aws.conflict`（见 [api.zh-CN.md](api.zh-CN.md) 的错误码表）。
- **`kb_role_arn` 填错只会在 ingestion 时才失败。** `CreateKnowledgeBase` 不校验
  `roleArn`，因此用错误或权限不足的角色创建的知识库照样会变成 `ACTIVE`；问题要等到
  ingestion 作业失败时才暴露（其 `failure_reasons` 按数据源展示）。为自带桶授予
  `s3:GetObject`/`s3:ListBucket` 的按知识库内联策略，也是放到同一个 ARN 指向的角色上
  （`knowledge._sync_kb_policy`），所以同样会落到错误的角色。而该键完全缺失时会被提前
  拦住：`create_kb` 直接以「kb_role_arn missing from this workspace's resource map —
  run its bootstrap」拒绝，而不是创建一个不可用的知识库。

## 本地开发

- **Vite 自动切换前端端口。** 若 `5173` 被占用,平台前端会落到 `5174`(或下一个
  空闲端口)。设置 `PLATFORM_UI_PORT` 可固定它。后端保持在 `8000`。此行为适用于
  `make dev`;`start.py` 使用严格端口,任一配置端口被占用时会在启动前失败。
- **返回 `422 agent.studio_retired`，或 `/create/studio` 打开的是创建页。** Strands Studio
  画布已下线。已有的 Studio 智能体照常运行；新建请用 Strands（`zip_runtime`）、自带代码（`byoc`）
  或托管 Harness。见 [upgrade.zh-CN.md](upgrade.zh-CN.md#strands-studio-画布下线)。
- **启动时出现 `Ignoring settings of removed features: …`。** 不影响使用：列出的是
  `config/launchpad.yaml` 或环境变量里属于已移除功能的设置，删除即可。

## 治理

- **Cedar 的 deny 会带上作出判定的 policy id。** 当网关在 `ENFORCE` 模式下拦截
  一次工具调用时,决策(以及决策日志)会指明产生 DENY 的策略——用它追溯是哪条
  语句触发的。
- **引擎被删除后,网关上的引用还在。** 策略引擎本身被删除后,AWS 仍保留
  `policyEngineConfiguration.arn`。治理页面会把它显示为 `引擎已删除` 并保留失效
  ARN(而不是显示"未挂载"),策略类变更返回 `governance.policy_engine_deleted`,
  同时提供创建并挂载表单——确认时会新建引擎并覆盖该失效引用。

## 身份

- **对话、`/v1`、调用或评估返回 `agent.inbound_issuer_mismatch`（409）。**
  该智能体的 JWT 授权器信任的不是工作区 Cognito 用户池，而平台的所有调用都携带
  工作区 Cognito 令牌。这是限制而非故障：请用该 IdP 签发的令牌从外部调用
  （`samples/inbound-jwt/`），或在智能体页面切换为 Cognito 预设或 IAM。错误详情
  会列出两个签发者（[identity.md §8.1](identity.md#81-inbound-auth-iam-sigv4-vs-jwt-bearer)）。
- **创建 obo 目标时出现签发者警告。** 连接的 IdP 不是网关的入站签发者。只有该
  IdP 信任网关签发者的令牌作为主体令牌时，交换才会成功；请在 IdP 侧配置该信任，
  或选择同一签发者的连接（[identity.md §8.3](identity.md#83-obo-on-behalf-of-token-exchange)）。
- **只能通过代理访问外网的主机上出现 `422 identity.discovery_unreachable`** ——
  后端读取 OIDC 发现文档（入站 JWT、OBO Connection）时直接连接检查过的公网地址，不使用
  `HTTPS_PROXY` / `ALL_PROXY`：代理会自行建立连接，绕过这项检查。告警 webhook 也是如此。请放通后端
  主机到 IdP 和 webhook 主机的直连出站 HTTPS（443）；没有让这些请求走代理的设置。

## Agent-DLC：判据、黄金集与放行门

这里多数情况是**有意的拒绝**——报错信息会说明该怎么做。

| 你看到的 | 含义 → 怎么处理 |
|---|---|
| 部署在 `register` 阶段报 `ConflictException: Concurrent update detected` | AgentCore Registry 在消化刚提交的记录时的瞬态冲突——它本身不属于 Agent-DLC，但正是它会让一次门控部署在放行记录开出之前就失败。`registry.submit_record` 会按 AWS 自己的“请重试”措辞重试三次（1 秒 / 3 秒 / 7 秒）；**其他**冲突（例如记录已是 PENDING_APPROVAL）仍会上报，因为那是真实的状态冲突 |
| `422 criteria.invalid`，带 `detail.findings` | 判据表违反了方法论的规则。`criteria.redline_judge`：红线不能交给大模型裁判——改用代码断言、轨迹匹配或指标。`criteria.dimension_uncovered`：每个维度要么有判据、要么写明 `n/a:<dimension>`。`criteria.no_redline`：没有红线的表不能发布 |
| 某条门限判据显示“声明为门限 · 仅观察” | 裁判类判据在校准通过前不拦人。去「判据 → 裁判校准」跑一次标注任务并记录 `aligned`；在那之前它只记录，不强制 |
| `409 calibration.not_supported` | 数据不支持把裁判判定为一致。detail 里带着裁判—人 κ、人—人 κ、样本量与下限。如果**人之间**就判不一致，请改写判据——写不下来的规则换裁判也救不了 |
| 放行判定为 `INVALID` | 这不是“不达标”：是证据判不了。`provenance.issues` 会说明原因——判据版本未签署、运行用的是别的版本或端点、没有评估保留集——每行的 `reason` 会指出判定缺失或无法判定占比超过 5%。该修的是证据；豁免是用错了工具，而红线永不可豁免 |
| `409 golden.holdout_sealed` | 保留集只编制一次，之后封存。正是这一点让它成为保留集；新用例请加到 `dev` 或 `regression` |
| `409 golden.holdout_closed` | 样本准入与样本编辑永不写入保留集。请用 `dev` 或 `regression` |
| `409 release.nothing_pending` | 没有等待判定的候选版本。`gated` 工作区里一次部署就会开出放行记录；`direct` 工作区根本不做门控（`PUT /api/release-policies/{workspace}` 的 `release_mode`） |
| 签核、回滚或首次切换到 `live` 要几分钟，或以网关超时（`504`）结束 | 平台版本 V2 上，AWS 会先为端点准备该版本的快照：us-west-2 实测约 200 秒，V1 只要几秒。如果回滚前要给角色补权限，还会再等一分钟。代理放弃等待后（CloudFront 为 60 秒或更短），请求仍在后端继续，页面会一直跟到结束：不要重复操作，请查看生产版本。`GET /api/agents/{id}/release` 的 `operation` 也会说明 |
| `409 release.in_progress` / `release.changed_meanwhile` | 另一个请求正在切换这个 Agent 的 `live`，或者页面打开之后 `live` 已经变了。请查看生产版本后重新决定；没有做任何改动 |
| `502 release.endpoint_failed` / `504 release.endpoint_slow` | AWS 没能切换 `live`，或超过 10 分钟还没完成。账本没有变化。请查看生产版本：如果后来切换成功了，再执行一次即可记入账本；直接回滚也会退到它前一个版本，无论签核有没有记入账本 |
| `409 release.not_gateable` 并附原因 | A2A 运行时不接受端点限定符；系统预置由平台放行；尚未部署的智能体没有可指向的版本 |
| 放行报告显示“2 次放行运行未完成”，且是遥测超时 | 评估根本没看到这些会话。每个端点写自己的日志组，所以这通常是一个从未被调用过的新端点：先在该端点上调用一次，再重跑放行门 |
| `409 run.cost_over_limit` / `run.cost_confirm_required` | 工作区的成本闸门。detail 带预估值；超过上限的运行只有管理员能发起，`confirm_cost: true` 表示已确认成本 |
| `422 run.repeats_scope` | pass^k 是对智能体回放数据集用例——它无法重复历史会话或日志源 |
| `409 watch.over_cost_ceiling` | 排程重评的预估成本超过上限，于是被跳过并上报，而不是先花掉。调高 `max_cost_usd` 或缩小切分 |
| 新区域的工作区显示 `ready`，但追踪、可观测性和评估都是空的；bootstrap 的 observability 阶段显示 `unavailable · AccessDeniedException` | 该区域的 Transaction Search 没有开启。用当前 `infra/spoke/` 模板更新工作区角色（或 hub 角色）——模板已补齐 `UpdateTraceSegmentDestination` 代表调用方执行操作所需的权限——然后由管理员调用 `POST /api/workspaces/{id}/observability/repair` 只重跑这一阶段，无需重新 bootstrap |
| 批量评估报 `FAS credentials do not have permission to create CloudWatch log groups` | 角色早于 `EvaluationResultLogGroups` 这条权限：AgentCore 用调用方的凭证创建评估结果日志组。用当前 `infra/spoke/` 模板更新角色 |
| `409 annotation.links_not_allowed` | prod 级工作区不发放无账号标注链接：那里的标注会接触真实客户会话。请把标注人邀请为成员并授予 `judge.calibrate` |
| 标注链接返回 `404 share.not_found` | 所有不可用状态刻意返回同一个答案（未知、已撤销、已过期、任务已删，或工作区升为 prod）。重新生成一个链接 |
| `403 calibration.own_labels` | 你参与产生了这个任务的标注（作为标注人、仲裁人，或发放过它的标注链接），因此不能同时裁定它的裁判。请让另一位持 `judge.calibrate` 的人（或管理员）记录结论 |
| `409 calibration.not_supported` 且 `human_human_kappa: null` | 只有一个人做了标注。裁判是对照「彼此一致的人」来认证的，只有单人标注的样本不计入——请让第二位标注人完成 |
| `409 admission.redaction_blocked` | 个人信息护栏拒绝了这段会话，它不能进入黄金集。准入接口自己会做脱敏检测，所以即使没打开过候选详情，答案也是这个 |
| 签署 / 准入 / 校准时 `403 auth.permission_required` | `criteria.sign`、`golden.admit`、`judge.calibrate` 只授予具体的人，不按角色给——它们决定“什么叫好”。由管理员按用户授予 |
| 删除智能体返回 `aws_resource_deleted: false`（门控智能体，或带 Runtime Canary 端点的智能体） | 这是预期行为，不是失败。harness 端点可能 DELETING 数分钟，而 AgentCore 不允许删除仍带端点的资源，所以控制台的行立即删除，AWS 侧由后台 sweep（`dlc.teardown`，每个 tick 执行）收尾。无需处理；已删除行的 `teardown_pending_at` 清空（且 `endpoint_mode` 回到 `default`）就是 sweep 的回执 |
