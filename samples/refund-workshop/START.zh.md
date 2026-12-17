# 青桔试验店｜2.1 主线版

本入口随 Launchpad 仓库提供，对应主线提交 `2d061d949cbbe3a894822a695dc992ceb293e97b`。检出或下载后在本机浏览器打开下面两份手册，可离线阅读，无外部图像或脚本。GitHub 网页只显示 HTML 源码。课堂总时长安排为 30 + 25 + 35 分钟。只在获准的新实验账号使用，禁止真实交易。原 Dev 实测已结束，不要重复执行。

| 用途 | 文件 |
|---|---|
| 学员手册 | [`guides/student-2.1-main.zh.html`](guides/student-2.1-main.zh.html)，三段学员操作，内嵌六张已脱敏的 Launchpad 图片和原 Dev 的完整网关实测附录 |
| 讲师指南 | [`guides/instructor-2.1-main.zh.html`](guides/instructor-2.1-main.zh.html)，开课准备、带课、审阅和清理，另含四个补录取景框、验证记录和同一份附录，只有文字 |
| 样例说明与离线检查 | [`README.md`](README.md)，英文 |
| 课堂输入 | [`cases.json`](cases.json)、[`rule.zh.md`](rule.zh.md)、空白记分表 [`results.csv`](results.csv)、初始资料 [`data/initial/`](data/initial/) 和增量文件 [`data/supplement.md`](data/supplement.md) |
| 向导导入 | `refund-recipe.json` 不入库。按 README 的命令从本目录导出，或在同版向导中导出，请保持原样。每次均需手动重绑 |
| 离线审阅 | `refund-template.zip` 不入库。按 README 用 `export_template.py` 导出，不可直接导入 |
| 讲师脚本 | [`instructor/`](instructor/)，默认只做本地预览 |

[查看固定提交源码](https://github.com/aws-samples/sample-agentcore-launchpad/tree/2d061d949cbbe3a894822a695dc992ceb293e97b)　·　[下载该提交的完整源码 ZIP](https://github.com/aws-samples/sample-agentcore-launchpad/archive/2d061d949cbbe3a894822a695dc992ceb293e97b.zip)　·　[查看同版退款样例说明](https://github.com/aws-samples/sample-agentcore-launchpad/blob/2d061d949cbbe3a894822a695dc992ceb293e97b/samples/refund-workshop/README.md)

讲师需另备完整 Launchpad 主线源码 `2d061d949cbbe3a894822a695dc992ceb293e97b`、安装依赖、个人实验环境、官方插件和禁重试测试客户端。仓库未附登录资料、插件项目或审批状态。三个 PR 已合入 main，无需旧补丁。这是教学材料，未发布产品版本，也没有部署新环境。

## 手册与仓库的对应

两份手册按课堂分发包编写，内容与分发包中的同名文件逐字节相同。

- 手册提到的 `learner-kit.zip`、`instructor-kit.zip`、`MAIN.SHA256` 和分发包的校验清单由活动方另行分发，仓库不收录。
- 手册中的固定提交、哈希和核对命令都针对 `2d061d949cbbe3a894822a695dc992ceb293e97b`。本入口加入仓库时，`README.md` 增加了指向这里的链接，本目录的 `SHA256SUMS` 随之更新。在含本入口的检出上，这两个文件与 `MAIN.SHA256` 不再相符，重新导出的 `refund-template.zip` 也与讲师指南列出的哈希不同。`refund-recipe.json` 不受影响。要逐项复核手册中的哈希，请使用上面的固定提交。

## 待补录的 AWS 控制台画面

以下四处仍待讲师在获准的新实验账号中补录。学员仍需在自己的实验账号中创建 Agent Context。两份手册各有四个对应的取景框，锚点为 `AWS-01` 至 `AWS-04`。

| 待补录 | 手册中的取景框 |
|---|---|
| [待补录 · AWS-01] 进入 AWS Context 并创建 Agent Context | AWS-01｜讲师待补录 · 进入创建 |
| [待补录 · AWS-02] 选择讲师预置的数据源 | AWS-02｜讲师待补录 · 选择资料并完成绑定 |
| [待补录 · AWS-03] 确认数据可查询 | AWS-03｜讲师待补录 · 核对就绪状态 |
| [待补录 · AWS-04] 核对退款依据并切回 Launchpad | AWS-04｜讲师待补录 · 带引用问答与交接 |

补录后保留编号。后续如需其他 AWS 控制台画面，按相同方式增加编号和待补录标记。
