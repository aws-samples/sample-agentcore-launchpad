# 青桔试验店｜2.1 主线版

本入口随 Launchpad 仓库提供。检出或下载后在本机浏览器打开下面两份手册，可离线阅读，无外部图像或脚本。GitHub 网页只显示 HTML 源码。课堂总时长安排为 30 + 25 + 35 分钟。只在获准的新实验账号使用，禁止真实交易。原 Dev 实测和 2026 年 12 月 17 日的新账号实测都已结束，不要在那两套环境重复执行。

| 用途 | 文件 |
|---|---|
| 学员手册 | [`guides/student-2.1-main.zh.html`](guides/student-2.1-main.zh.html)，三段学员操作，内嵌六张已脱敏的 Launchpad 图片和原 Dev 的完整网关实测附录 |
| 讲师指南 | [`guides/instructor-2.1-main.zh.html`](guides/instructor-2.1-main.zh.html)，开课准备、带课、审阅和清理，另含四个补录取景框、验证记录（含新账号实测摘要）和同一份附录，只有文字 |
| 样例说明与离线检查 | [`README.md`](README.md)，英文 |
| 课堂输入 | [`cases.json`](cases.json)、[`rule.zh.md`](rule.zh.md)、空白记分表 [`results.csv`](results.csv)、初始资料 [`data/initial/`](data/initial/) 和增量文件 [`data/supplement.md`](data/supplement.md) |
| 向导导入 | `refund-recipe.json` 不入库。按 README 的命令从本目录导出，或在同版向导中导出，请保持原样。每次均需手动重绑 |
| 离线审阅 | `refund-template.zip` 不入库。按 README 用 `export_template.py` 导出，不可直接导入 |
| 讲师脚本 | [`instructor/`](instructor/)，默认只做本地预览 |

讲师需另备完整 Launchpad 主线源码、安装依赖、个人实验环境、官方插件和禁重试测试客户端。仓库未附登录资料、插件项目或审批状态。讲师脚本已含 #429 和 #430 的修复，无需旧补丁。这是教学材料，未发布产品版本。

## 本修订

两份手册按 2026 年 12 月 17 日在一个新账号上的端到端实测修订，与 12 月 16 日分发包中的同名文件不再逐字节相同。实测走的是替代路径：对话用一个独立测试 Runtime，退款经对话触发。学员自建 Agent Context、课堂向导部署出的 Agent 和连续 90 分钟计时仍未验证。讲师指南的验证记录列出了验证过的内容、路径、用时和未验证项。

手册提到的 `learner-kit.zip`、`instructor-kit.zip`、`MAIN.SHA256` 和分发包的校验清单由活动方另行分发，仓库不收录。

## 核对手册中的哈希

手册在 PR #428 合并前定稿，合并提交号当时无法确定，所以手册不印提交号，改用下面这些在合并前就能确定的值。在含本修订的检出上，从仓库根目录运行：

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
| `backend/` 树 | `d98b8e04600abd2d3046a66d253d9f934dd5397d` |
| `frontend/` 树 | `d978aa2cc38cdc5c9f02282149d7ab9f72793867` |
| `refund-recipe.json` | `420360c0af7f3f5faa80bcfd0d1b7e3acb1a71264373588a1fd2802a2f41dec5` |
| `refund-template.zip` | `1c034c16abffcf183149edd9e3002e0cd9e7da290b065ad0976a2129af5fc380` |

`check_template.py` 同时用本目录的 `SHA256SUMS` 核对 12 个输入文件。讲师包里的 `MAIN.SHA256`（SHA-256 为 `0eba514b510f3d9bd25e2e09c539e4bb844773a0fa01cbe1d3bef21571df2f60`）列出 26 个样例文件和前后端 4 个依赖文件，在仓库根目录执行 `sha256sum -c MAIN.SHA256` 即可核对。主线之后若再改 `backend/` 或 `frontend/`，较新的提交与这些树值不符，请使用合入本修订的那个提交。

## 待补录的 AWS 控制台画面

以下四处仍待讲师在获准的新实验账号中补录。学员仍需在自己的实验账号中创建 Agent Context。两份手册各有四个对应的取景框，锚点为 `AWS-01` 至 `AWS-04`。

| 待补录 | 手册中的取景框 |
|---|---|
| [待补录 · AWS-01] 进入 AWS Context 并创建 Agent Context | AWS-01｜讲师待补录 · 进入创建 |
| [待补录 · AWS-02] 选择讲师预置的数据源 | AWS-02｜讲师待补录 · 选择资料并完成绑定 |
| [待补录 · AWS-03] 确认数据可查询 | AWS-03｜讲师待补录 · 核对就绪状态 |
| [待补录 · AWS-04] 核对退款依据并切回 Launchpad | AWS-04｜讲师待补录 · 带引用问答与交接 |

补录后保留编号。后续如需其他 AWS 控制台画面，按相同方式增加编号和待补录标记。
