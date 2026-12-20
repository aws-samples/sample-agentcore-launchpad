# 青桔试验店｜2.1 主线版

本入口随 Launchpad 仓库提供。检出或下载后在本机浏览器打开下面两份手册，可离线阅读，无外部图像或脚本。GitHub 网页只显示 HTML 源码。课堂总时长安排为 30 + 25 + 35 分钟。只在获准的新实验账号使用，禁止真实交易。原 Dev 实测和 2026 年 12 月 17 日的新账号实测都已结束，不要在那两套环境重复执行。

| 用途 | 文件 |
|---|---|
| 学员手册 | [`guides/student-2.1-main.zh.html`](guides/student-2.1-main.zh.html)，三段学员操作，内嵌六张已脱敏的原 Dev Launchpad 图片、四个取景框里的九张脱敏截图和原 Dev 的完整网关实测附录 |
| 讲师指南 | [`guides/instructor-2.1-main.zh.html`](guides/instructor-2.1-main.zh.html)，开课准备、带课、审阅和清理，另含四个取景框（九张脱敏截图）、验证记录（含新账号实测摘要）和同一份附录 |
| 样例说明与离线检查 | [`README.md`](README.md)，英文 |
| 课堂输入 | [`cases.json`](cases.json)、[`rule.zh.md`](rule.zh.md)、空白记分表 [`results.csv`](results.csv)、初始资料 [`data/initial/`](data/initial/) 和增量文件 [`data/supplement.md`](data/supplement.md) |
| 向导导入 | `refund-recipe.json` 不入库。按 README 的命令从本目录导出，或在同版向导中导出，请保持原样。每次均需手动重绑 |
| 离线审阅 | `refund-template.zip` 不入库。按 README 用 `export_template.py` 导出，不可直接导入 |
| 讲师脚本 | [`instructor/`](instructor/)，默认只做本地预览 |
| 签名 MCP 客户端 | [`refund_client.py`](refund_client.py)，第三段直连专用 Gateway 的三次退款请求用它发出，每次运行只发一次 `tools/call`。离线测试为 [`test_refund_client.py`](test_refund_client.py) |

讲师需另备完整 Launchpad 主线源码、安装依赖、个人实验环境和官方插件。禁重试的签名 MCP 客户端已随样例提供。仓库未附登录资料、插件项目或审批状态。讲师脚本已含 #429 和 #430 的修复，无需旧补丁。这是教学材料，未发布产品版本。

## 签名 MCP 客户端

`refund_client.py` 需要 Python 3.10 或更高版本和 `botocore`，用 `python3 -m pip install botocore` 安装。也可以在 `backend/` 用 `uv run python ../samples/refund-workshop/refund_client.py ...` 运行，后端的锁定环境已含 botocore。客户端只用默认 AWS 凭证链签名（SigV4，服务名 `bedrock-agentcore`），不读取、打印或保存凭证和签名。学员在第三段用自己的凭证运行它，需要对本人专用 Gateway 的 `bedrock-agentcore:InvokeGateway` 权限，资源限定为该网关的 ARN。把下面的 `<网关 ID>` 和 `<区域>` 换成资源卡上的专用 Gateway 和实验区域（`us-east-1` 或 `us-west-2`）：

```bash
python3 refund_client.py --gateway-id <网关 ID> --region <区域> --list-tools
python3 refund_client.py --gateway-id <网关 ID> --region <区域> --case first
```

第一行只发 `initialize` 和 `tools/list`，不调用工具。`--case` 取 `first`、`retry` 或 `above`，对应 `cases.json` 的三个退款用例。每次运行新建一个 MCP 会话和一个新的策略会话，只发一次 `tools/call`，不重试、不跟随重定向。退出码 0 为放行，3 为网关拒绝（JSON-RPC `-32002`），4 为其他错误或未发出，5 为结果不明。能否重跑看输出的 `outcome` 行，不看退出码。`outcome=NOT_SENT` 表示请求没有发出，没有调用网关的权限时 403 出现在 `initialize`，也是 `NOT_SENT`，修正后可以重跑。`outcome=ERROR` 且 `tools_call_http_status` 为 4xx、没有 `jsonrpc_error_code` 时，网关在 HTTP 层拒绝，工具没有执行，修正后可以重跑。其他 `ERROR` 和所有 `UNKNOWN` 可能已到达工具，先只读核对调用收据，不要再发同一用例。

## 本修订

两份手册按 2026 年 12 月 17 日在一个新账号上的端到端实测修订，与 12 月 16 日分发包中的同名文件不再逐字节相同。实测走的是替代路径：对话用一个独立测试 Runtime，退款经对话触发。同日讲师在该账号代学员把第一段在 AWS Context Console 里做了一次，只问一次，截图脱敏后放进四个取景框，第一段的操作文字按截图里的界面改过。课堂向导选中 Context 后的部署、部署出的 Agent 和连续 90 分钟计时仍未验证。讲师指南的验证记录列出了验证过的内容、路径、用时和未验证项。

PR #432 让实验在 us-east-1 和 us-west-2 两个区域都能运行，只改了手册中与区域有关的文字和核对值。手册截图来自 us-west-2，在 us-east-1 中界面和操作相同。PR #433 加入学员运行的签名 MCP 客户端。同一版本还合入了共享生产控制台 #435 和知识库页面区域文案 #436，讲师指南的验证记录写了它们改动的内容。PR #437 把实验中由讲师做的核对和判分改为学员用自己的只读权限自查，并对照证据表判分，讲师课中只答疑和排查。讲师指南列出学员需要的只读权限和一份占位策略，另补了客户端的重跑规则和共享生产控制台的开课形态。本修订（PR #438）修复部署前的连接比对：AWS Context 把 Agent Context 映射的连接读回成完整 ARN，原检查只认连接 ID，学员部署因此返回 422 `agent.workshop_mismatch`。本修订改了后端的课堂绑定检查、讲师 `cleanup` 中的同类检查和对应测试，并重新生成两册。样例 `README.md`、`SHA256SUMS`、客户端和课堂输入不变。

手册提到的 `learner-kit.zip`、`instructor-kit.zip`、`MAIN.SHA256` 和分发包的校验清单由活动方另行分发，仓库不收录。

## 核对手册中的哈希

手册在 PR #438 合并前定稿，合并提交号当时无法确定，所以手册不印提交号，改用下面这些在合并前就能确定的值。在含本修订的检出上，从仓库根目录运行：

```bash
git rev-parse HEAD:backend HEAD:frontend
cd backend
sample=../samples/refund-workshop
out=$(mktemp -d)
uv run --offline --frozen python "$sample/check_template.py"
uv run --offline --frozen python "$sample/export_template.py" --recipe "$out/refund-recipe.json"
uv run --offline --frozen python "$sample/export_template.py" "$out/refund-template.zip"
sha256sum "$out/refund-recipe.json" "$out/refund-template.zip"
```

应得到：

| 对象 | 值 |
|---|---|
| `backend/` 树 | `048b14b33d079eef582ec7422da841fb861977ff` |
| `frontend/` 树 | `63bc89b6d0c2835a4a5a5f8c69df7d85204ced62` |
| `refund-recipe.json` | `3df785cc7cd1928651aa1ff60321ee82fc655b01473c9822e98bbd08b6488a89` |
| `refund-template.zip` | `aefedba0faf52d544673fc8fd89a64667e216a82889a5befc5feb83257bdf261` |

`check_template.py` 同时用本目录的 `SHA256SUMS` 核对 12 个输入文件。讲师包里的 `MAIN.SHA256`（SHA-256 为 `6867f53a81d0844e87da542a78ce040dce97bbb95d8428a82d6b8fb332bc5060`）列出 30 个样例文件和前后端 4 个依赖文件，在仓库根目录执行 `sha256sum -c MAIN.SHA256` 即可核对。主线之后若再改 `backend/` 或 `frontend/`，较新的提交与这些树值不符，请使用合入本修订的那个提交。

## AWS 控制台取景框

两份手册各有四个取景框，锚点为 `AWS-01` 至 `AWS-04`，框内是讲师在获准的新实验账号代学员操作一次时的截图。顶栏已裁掉，账号、资源 ID、连接名和知识库标识用实色块盖住。学员仍需在自己的实验账号中创建 Agent Context。

| 编号 | 手册中的取景框 |
|---|---|
| AWS-01 | AWS-01｜讲师已补录 · 进入创建 |
| AWS-02 | AWS-02｜讲师已补录 · 选择资料并完成绑定 |
| AWS-03 | AWS-03｜讲师已补录 · 核对就绪状态 |
| AWS-04 | AWS-04｜讲师已补录 · 带引用问答与交接 |

后续如需其他 AWS 控制台画面，按相同方式增加编号。
