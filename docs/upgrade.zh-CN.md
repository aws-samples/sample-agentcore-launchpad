# 升级 / Upgrade

本文说明如何把正在运行的 Launchpad 控制台从旧版本升级到新版本：代码、后端与前端依赖，以及 SQLite 台账（`data/launchpad.db`）。开始之前请先完整读一遍。

English: [upgrade.md](upgrade.md)

> 本示例未针对生产环境加固（见 [setup.zh-CN.md](setup.zh-CN.md#托管部署)）。下面的步骤能保护你已有的数据，但在用户依赖它之前，请先在你自己的主机上验证升级。

## 升级会改变什么

| 部分 | 位置 | 升级方式 |
|---|---|---|
| 代码 | git 检出目录 | `git merge --ff-only` 到新提交 |
| 后端依赖 | `backend/uv.lock` → `backend/.venv` | `uv sync --frozen` |
| Skill Lab 软件包（仅当本机装了 Skill Lab） | `backend/app/skill_lab/requirements-lock.txt` → `data/skill-lab-venvs/` | `skill_lab_env.py update`，见[下文](#skill-lab主机上的软件包) |
| 前端 | `frontend/package-lock.json` → `node_modules`，构建到 `frontend/dist` | `npm ci && npm run build` |
| 台账 | `data/launchpad.db`（SQLite） | **在下一次后端启动时自动迁移**，没有单独的迁移命令 |
| 配置 | `config/launchpad.yaml`、systemd 单元的环境变量、`/etc/launchpad-*.env` | 不受影响；`config/` 和 `data/` 都被 git 忽略 |

台账迁移在 `init_db`（`backend/app/core/db.py`）中执行，后端每次启动都会运行。它创建新增的表（`create_all`），添加新的列和索引（`_migrate`，幂等的 `ALTER TABLE … ADD COLUMN`），写入 `default` 工作区和 `default` 项目，把已有的每一行一次性归入 `default` 项目（由 `platform_settings` 中的 `migration.projects_v1` 标记保证只执行一次），然后检查表结构与模型一致、每一行都有工作区、每一个项目所属的行都有项目。任何检查失败，后端都会拒绝启动，并在日志中说明原因。再次重启不会重复执行：每一步都是幂等的。

AWS 仍是事实来源：台账只保存标识符和派生的进度。升级不会创建、修改或删除 AWS 资源。

## 选择升级方式

| 方式 | 适用场景 |
|---|---|
| [一键升级](#一键升级) | 推荐的第一次升级方式：用一条命令执行下面的手动升级步骤，并在新版本起不来时自动回滚。 |
| [手动升级](#手动升级) | 任何时候都可用。从没有 **配置 → 系统更新** 页面的版本（在线更新功能之前的所有版本）**第一次升级时必须手动**（或用一键升级）。 |
| [在线更新](#在线更新配置--系统更新) | 当前版本已带在线更新，并已安装 root 更新器。管理员在控制台中准备、排期，必要时回滚。 |

下面的步骤以 workshop 的参考主机为例：Ubuntu EC2 实例，检出目录 `/home/ubuntu/agentcore_launchpad`，属主 `ubuntu`，systemd 单元 `launchpad-backend` 在 `backend/` 下运行 `uv run uvicorn app.main:app`，nginx 直接提供 `frontend/dist`。请换成你自己的路径、属主和单元。如果你的主机还运行 `launchpad-frontend` 单元（`vite preview`，见 [setup.zh-CN.md](setup.zh-CN.md#托管部署)），本文每次重启 `launchpad-backend` 时都要一并重启它。

## 一键升级

`backend/scripts/upgrade.sh` 按顺序执行下面[手动升级](#手动升级)的每一步，并在任何一步失败时停下。它随**新**版本发布，所以从发布分支取出来再运行，不要用旧检出目录里的（旧版本没有它）：

```bash
cd /home/ubuntu/agentcore_launchpad
git fetch origin
git show origin/main:backend/scripts/upgrade.sh > /tmp/lp-upgrade.sh
sudo bash /tmp/lp-upgrade.sh --repo "$PWD" --dry-run      # 只做检查、备份和演练，不改任何东西
sudo bash /tmp/lp-upgrade.sh --repo "$PWD"                # 正式升级
sudo bash /tmp/lp-upgrade.sh --repo "$PWD" --install-updater   # 同上，并安装在线更新器
```

| 步骤 | 内容 | 失败时 |
|---|---|---|
| 1. 预检查 | 检出目录属主、没有本地修改、能快进到目标、磁盘空闲（`--min-free-gb`，默认 3）、找到 `uv` 和 `npm`、systemd 单元存在 | 停下，什么都没改 |
| 2. 进行中的任务 | 运行中版本的 `inflight.py`；退出码 `3` 时停下，除非加 `--yes` | 停下，什么都没改 |
| 3. 备份台账 | 用**目标版本**的 `ledger_backup.py` 在线备份并校验，改名为 `….bak-<时间>-preupgrade-<旧 sha>`（不参与轮换），旁边复制 `config/launchpad.yaml` 和 `data/sso-secret.key` | 停下，什么都没改 |
| 4. 演练迁移 | 在临时 worktree 中用目标版本的 `rehearse_projects_migration.py` 迁移备份副本 | 停下，什么都没改 |
| 5. 更新 | `git merge --ff-only`、`uv sync --frozen`、`npm ci && npm run build`（旧构建保留为 `frontend/dist.prev`），然后更新 [Skill Lab 软件包](#skill-lab主机上的软件包) | 自动回滚；只有 Skill Lab 软件包失败时保持原样，升级继续 |
| 6. 重启并验证 | 重启单元（台账在这次启动时迁移），等待 `/api/auth/status` 返回目标的 `version.sha`（`--health-timeout`，默认 180 秒） | 自动回滚 |

`--dry-run` 在第 4 步后结束。自动回滚会把代码和 `frontend/dist` 恢复到升级前的提交、执行 `uv sync --frozen`、重启并确认控制台恢复响应。台账保持迁移后的状态（旧版本能在上面启动，见[回滚](#回滚)），第 3 步的备份仍在。

退出码：`0` 已升级（或已经是目标版本）；`1` 停在第 1–4 步，什么都没改；`2` 升级失败并已回滚；`3` 回滚也失败，请按[回滚](#回滚)手工处理；`64` 参数错误。每次运行的完整日志在 `data/upgrade/upgrade-<UTC 时间>.log`。其他参数见 `bash /tmp/lp-upgrade.sh --help`（`--target` 指定提交或分支，`--services` 指定要重启的单元，`--health-url` 指定健康检查地址）。

## 手动升级

**以检出目录的属主**（这里是 `ubuntu`）执行每一条命令，不要用 root：以 root 运行 `git`、`uv`、`npm` 会在 `.git`、`.venv`、`node_modules`、`dist` 里留下 root 所有的文件，服务和以后的升级都无法改写它们。只有 `systemctl` 需要 `sudo`。非交互式 SSH 会话的 `PATH` 里可能没有 `uv`，请用绝对路径（`/home/ubuntu/.local/bin/uv`）。

### 1. 预检查

```bash
cd /home/ubuntu/agentcore_launchpad
stat -c %U .                                   # 属主：下面的命令都以该用户执行
git status --short                             # 必须没有输出：本地修改会阻止快进
git rev-parse HEAD | tee ~/launchpad-prev-sha  # 回滚目标提交，务必保存
df -h .                                        # 空闲磁盘（见下文）
(cd backend && uv run python scripts/inflight.py); echo "inflight exit=$?"   # 如果你的版本带有该脚本
```

- **磁盘。** 升级需要空间存放台账备份（与 `data/launchpad.db` 一样大）、新的 Python 包、`node_modules` 和新的 `dist`。请保留几 GB 空闲；在线更新在空闲空间低于 `LAUNCHPAD_UPDATE_MIN_FREE_GB`（默认 3）时拒绝准备。
- **进行中的任务。** 重启会中断后台任务：尚未开始批处理的评测运行、Skill Lab 作业、架构助手正在进行的对话轮次、运行中的数据流水线。部署和工作区引导会从检查点继续。`scripts/inflight.py` 以只读方式读取台账，列出每一项以及重启对它的影响。退出码 `0`（没有任务）或 `2`（只有可续跑的任务）：继续。退出码 `3`：有任务会失败或被清除，请等待后重新运行，或者知情后重启，并告知相关人员需要重新提交哪些任务。各结果的含义见 [agent-runbook-prod.md](agent-runbook-prod.md#update-recipe-verified-sequence)。在线更新会要求同样的确认（见下文）。`inflight.py` 看不到正在进行的签核、发布回滚和首次切换到 `live`（可能要几分钟），因为只有后端进程知道；在线更新会列出它们。请先确认没有人在做这些操作。如果被中断，请查看生产版本，然后重复同一个操作。
- **工具链。** `uv` ≥ 0.8、Node.js ≥ 20，与 [setup.zh-CN.md](setup.zh-CN.md#前置条件) 一致。后端需要 Python ≥ 3.12，由 `uv` 提供。另请检查 `git --version`：低于 2.37 时，升级后从 git 导入技能会被拒绝，除非 git 走代理。
- **网络。** 主机需要能访问 git 远端、PyPI 和 npm 源。前端锁文件还会从 `https://cdn.sheetjs.com` 下载 `xlsx`，如果出站流量受限，请放行该地址。

### 2. 备份台账

```bash
(cd backend && uv run python scripts/ledger_backup.py); echo "backup exit=$?"   # 不是 0 就停下
```

`ledger_backup.py` 用 SQLite 的在线备份 API 复制正在使用的台账，后端运行时也安全（直接 `cp` 正在使用的文件则不安全）。它写出 `data/launchpad.db.bak-<UTC YYYYmmdd-HHMMSS>`，对副本运行 `PRAGMA integrity_check`，并打印路径、大小以及 `agents` / `jobs` / `eval_runs` 的行数。退出码 `0` = 已写出并校验通过；`1` = 没有备份；`2` = 副本未通过完整性检查（保留为 `….corrupt`），弄清原因之前不要继续。副本只有属主能读（权限 600，`upgrade.sh` 放在旁边的配置副本也一样）。旧版本留下的备份可能对主机上所有用户可读，请执行一次 `chmod 600 data/launchpad.db.bak-*`。

- **没有该脚本的旧版本**可以用系统自带的 `python3` 运行新版本中的脚本（带 `--db` 时不需要虚拟环境）：

  ```bash
  git fetch origin
  git show origin/main:backend/scripts/ledger_backup.py | python3 - --db data/launchpad.db
  ```

- **让这份备份不参与轮换。** 在线更新器会删除最新 10 份之外的 `launchpad.db.bak-<stamp>` 文件（`--keep 10`）；带后缀的文件名永远不会被删除。请给升级前的这份备份改名，例如 `mv data/launchpad.db.bak-<stamp> data/launchpad.db.bak-<stamp>-preupgrade`，并保留到新版本稳定运行一段时间之后。
- **同时复制不在台账里的文件：** `config/launchpad.yaml`，以及存在时的 `data/sso-secret.key`（加密台账中单点登录客户端密钥的密钥；带 SSO 的版本在未设置 `LAUNCHPAD_SSO_SECRET_KEY` 时会在首次使用时创建它）。恢复台账而没有对应的密钥，这些密钥就无法解密。

### 3. 在备份上演练迁移

先在副本上运行新版本的迁移。`rehearse_projects_migration.py` 随新版本发布，所以把新提交检出到运行中检出目录旁边的临时 worktree，运行中的服务不受影响：

```bash
git fetch origin
git merge-base --is-ancestor HEAD origin/main && echo "fast-forward: ok"
git log --oneline HEAD..origin/main | wc -l          # 落后的提交数
git worktree add --detach /tmp/launchpad-rehearsal origin/main
cd /tmp/launchpad-rehearsal/backend
uv sync --frozen
uv run python scripts/rehearse_projects_migration.py \
  /home/ubuntu/agentcore_launchpad/data/launchpad.db.bak-<stamp>-preupgrade
cd /home/ubuntu/agentcore_launchpad
git worktree remove --force /tmp/launchpad-rehearsal
```

传入的台账只会被读取。脚本把它复制到临时目录，在副本上执行与后端启动时完全相同的 `init_db`（禁止创建 AWS 客户端），并按表打印行数、迁移前后没有项目的行数、孤儿行数（父行已不存在的派生行，归入所在工作区的默认项目），然后打印 `init_db` 用时和结果：

```text
table                          kind         rows  null before  null after  orphans
api_keys                       strict          …            …           0        …
…
init_db took 0.53s
OK every row has a workspace, every strict row a project; no drift
```

退出码 `0` = 正式升级会成功。退出码 `1` = 有检查失败；迁移后的副本会保留并打印路径。此时不要升级，保存输出并提交 issue。`--out /tmp/rehearsal.db` 可以保留迁移后的副本供检查。在 workshop 主机上 `init_db` 用时 0.53 秒（us-west-2）和 0.62 秒（us-east-1），新版本首次启动不会明显变慢。

如果新版本没有 `rehearse_projects_migration.py`（它随项目功能发布），跳过这一步；第 2 步的备份仍是你的保障。

### 4. 更新代码

```bash
cd /home/ubuntu/agentcore_launchpad
git fetch origin
git merge --ff-only origin/main
git log --oneline -1
```

`main` 是发布分支，也是在线更新默认跟随的分支。还在跟随旧 `console-v3` 分支的主机，用同一条命令即可切换：`console-v3` 的所有提交都是 `main` 的祖先，合并是快进。跟随其他分支或指定提交的方法相同（`git merge --ff-only <sha>`）。`--ff-only` 会拒绝任何不是当前提交快进的情况，例如本地提交或历史被改写；请先解决这些问题再继续，不要强制覆盖。

### 5. 后端依赖

```bash
cd backend && uv sync --frozen && cd ..
```

`--frozen` 严格按 `backend/uv.lock` 安装，失败时不会重新解析依赖。例如从 a7f550d 升级到项目版本时，锁文件新增了 `authlib` 和 `python3-saml`（单点登录），它们会带来 `xmlsec` 和 `lxml`。锁文件中有 `xmlsec` 的预编译 wheel，覆盖 glibc 2.28 及以上的 Linux x86_64 与 aarch64（Ubuntu 20.04+、Amazon Linux 2023）、macOS 和 Windows。在更旧的 Linux 上（Amazon Linux 2 的 glibc 是 2.26），`uv` 会从源码编译 `xmlsec`，需要先安装系统库，Debian / Ubuntu 上是 `sudo apt-get install -y pkg-config libxml2-dev libxmlsec1-dev libxmlsec1-openssl`。

systemd 单元运行的是 `uv run`，它在启动时也会同步依赖；自己先运行 `uv sync --frozen`，可以在重启之前而不是之后发现失败。

然后更新 [Skill Lab 的软件包](#skill-lab主机上的软件包)。没有装 Skill Lab，或软件包没有变化时，这条命令什么都不做：

```bash
(cd backend && uv run --frozen python scripts/skill_lab_env.py update)
```

### 6. 前端

```bash
rm -rf frontend/dist.prev && cp -a frontend/dist frontend/dist.prev   # 保留旧构建，便于快速回滚
cd frontend && npm ci && npm run build && cd ..
```

`npm ci` 严格按 `package-lock.json` 安装。nginx（或 `vite preview`）提供的是 `frontend/dist`，所以**必须构建**，否则浏览器拿到的仍是旧控制台，却在调用新 API。nginx 无需重启。

### 7. 重启：台账自动迁移

```bash
sudo systemctl restart launchpad-backend          # 如果运行了 launchpad-frontend 单元，一并重启
sudo journalctl -u launchpad-backend --since "2 min ago" -q
```

这次启动时 `init_db` 按 [升级会改变什么](#升级会改变什么) 中的描述迁移台账。项目版本首次启动时会创建 `default` 项目并绑定到每个工作区，把已有的每个智能体、作业、数据集及其派生行归入该项目，并把每个拥有工作区授权的非管理员账号以 `inherit` 身份加入该工作区的默认项目。每个工作区只有一个项目时，用户看到的一切都不变。详见 [architecture.zh-CN.md](architecture.zh-CN.md#运维)。

### 8. 验证

```bash
curl -s http://127.0.0.1:8000/api/auth/status        # 公开接口；包含 "version": {"sha": …}
git rev-parse HEAD                                   # 必须与 version.sha 相同
systemctl is-active launchpad-backend
sudo journalctl -u launchpad-backend --since "5 min ago" -q | grep -icE "error|traceback"   # 期望 0
```

`version.sha` 是运行中的进程加载的提交；如果仍是旧提交，说明重启没有生效。然后在浏览器中以管理员身份登录，打开几个页面（智能体、评测、**配置 → 项目**），确认你的智能体和历史记录都在。一切正常后删除旧构建：`rm -rf frontend/dist.prev`。

## 在线更新（配置 → 系统更新）

主机运行带在线更新的版本后，管理员可以在控制台中完成之后的升级。先在检出目录中以 root 安装一次更新器：

```bash
sudo backend/scripts/install_updater.sh                 # 默认值取自当前检出目录
# workshop 主机没有 launchpad-frontend 单元（nginx 直接提供 dist/）：
sudo backend/scripts/install_updater.sh --user ubuntu --services "launchpad-backend"
systemctl status launchpad-updater.path                 # 预期 active (waiting)
```

安装脚本把 `backend/scripts/apply_update.sh` 复制到 `/usr/local/lib/launchpad/`（更新不会替换执行它的脚本），写入 `/etc/launchpad-updater.env` 以及 `launchpad-updater.path` / `launchpad-updater.service` 两个单元。只有在你明确想用更新的 `apply_update.sh` 时才需要重新运行。在 [Skill Lab 软件包](#skill-lab主机上的软件包)有锁文件之前安装的更新器不会更新它们：请重新运行一次安装脚本，或在每次更新后手工执行那条命令。

页面上的流程：

1. **检查**：比较运行中的提交和 `LAUNCHPAD_UPDATE_REPO`（默认 `https://github.com/aws-samples/sample-agentcore-launchpad`）中 `LAUNCHPAD_UPDATE_BRANCH`（默认 `main`）的最新提交。只接受快进：如果主机所在的提交不是该分支的祖先，就无法在线更新，请先手动升级一次到该分支。`console-v3` 合入 `main` 后，默认值从 `console-v3` 改成了 `main`。如果主机的环境里显式设置了 `LAUNCHPAD_UPDATE_BRANCH=console-v3`，它会继续跟随那个分支；删掉这一行（或改成 `main`）并重启后端即可切换。
2. **准备更新**：在 `data/updates/stage-<sha>` 中构建新提交（`uv sync --frozen`、`npm ci`、`npm run build`、导入自检，以及用一次性台账在临时端口上的启动自检）。运行中的控制台不受影响。
3. **排期重启**（一分钟后，或 7 天内的指定时间）会发布公告。**如果重启会中断进行中的任务，页面会列出这些任务，必须先确认才能排期**（否则 API 返回 `update.inflight_unacknowledged`）。到点后，更新器备份台账（`ledger_backup.py --keep 10`），快进检出目录，换入构建好的 `dist`，执行 `uv sync --frozen`，更新 Skill Lab 软件包，重启单元，并最多等待 120 秒，直到 `/api/auth/status` 返回新的 `version.sha`。如果失败，它会重置到上一个提交，恢复旧的 `dist`，再次重启，并报告 `rolled_back`。
4. **回滚**：准备上一次更新所替换的提交，再像更新一样排期。

未安装更新器时，页面仍可检查和准备，然后显示手工应用暂存目录的命令。完整说明见 [setup.zh-CN.md](setup.zh-CN.md#托管部署) 中“托管部署”的第 4 步。

## 回滚

新版本无法启动或行为异常时，回滚代码：

```bash
cd /home/ubuntu/agentcore_launchpad
git reset --hard "$(cat ~/launchpad-prev-sha)"
cd backend && uv sync --frozen && cd ..
test ! -f backend/scripts/skill_lab_env.py || (cd backend && uv run --frozen python scripts/skill_lab_env.py update)
rm -rf frontend/dist && mv frontend/dist.prev frontend/dist      # 或者：cd frontend && npm ci && npm run build
sudo systemctl restart launchpad-backend
git rev-parse HEAD; systemctl is-active launchpad-backend
```

在线更新之前的版本不会返回 `version.sha`；用 `git rev-parse HEAD` 确认提交，用 `systemctl` 和日志确认服务。

**尽量保留迁移后的台账。** 迁移只添加表、列和索引并填充新列，而旧版后端的启动检查只查看它自己的模型需要的列，所以旧版本通常仍能在迁移后的台账上启动（已对 a7f550d 验证：它的 `init_db` 能在项目版本迁移过的台账上正常运行）。新版本写入的数据仍留在台账中，旧代码只是不显示它不认识的内容（`default` 之外的项目、SSO 身份提供商、网络配置）。一个例外：项目版本会把智能体的内联 VPC 网络（子网 + 安全组，只有挂载了 S3 Files / EFS 的智能体才有）改写为对网络配置的引用。旧代码读不懂这种引用，这类智能体在旧版本中可能无法加载。

回滚后再次升级时，只要每个工作区只有一个项目，旧版本写入的、没有项目的行会在启动时被归入该工作区的项目（日志中有 WARNING）。在绑定了多个项目的工作区中，启动会拒绝并列出相关表；请先停止后端，再用 `backend/scripts/backfill_projects.py` 归档这些行（见 [architecture.zh-CN.md](architecture.zh-CN.md#运维)）。

**只在必要时恢复备份**：迁移后的台账已损坏，或旧版本无法使用它，并且你接受丢失备份之后写入的所有数据（新的智能体、运行、用户、审计记录）。如果在旧版本上彻底删除过项目，那之后做的备份没有用：里面同样有一条没有工作区的 `jobs` 行（见[故障排查](#故障排查)），旧版本在它上面起不来，请保留新版本修复过的台账。服务停止时直接复制是安全的：

```bash
sudo systemctl stop launchpad-backend
mv data/launchpad.db data/launchpad.db.failed-upgrade
cp -a data/launchpad.db.bak-<stamp>-preupgrade data/launchpad.db
sudo systemctl start launchpad-backend
```

如果复制过 `data/sso-secret.key`，请与它所属的台账一起恢复。

## Skill Lab：主机上的软件包

Skill Lab 在后端主机上运行评估和训练脚本，用的是单独的解释器和软件包，与 `backend/.venv` 无关。以前它们由 `make bootstrap` 装一次，之后就停在当时的版本，包括当时的安全修复。现在 `backend/app/skill_lab/requirements-lock.txt` 写明每个软件包的版本和哈希，`upgrade.sh`、在线更新和 `make bootstrap` 都按它安装。控制台运行不依赖它们，所以失败不会中断升级，也不影响后端启动。没有装 Skill Lab 的主机不会安装任何东西。

**本机是不是最新的？** 下面的命令只读，也不需要 AWS 权限；退出码 `0` = 是（或本机没有 Skill Lab），`1` = 列出不一致的软件包：

```bash
(cd backend && uv run --frozen python scripts/skill_lab_env.py check)      # 供程序读取时加 --json
```

退出码 `2` 表示读不出来或用不了，例如它是别的用户装的。不一致时，管理员在 Skill Lab 页面上会看到同样的列表。

**更新是怎么做的。** `skill_lab_env.py update` 在 `data/skill-lab-venvs/` 下安装一个新环境（约 110 MB），与锁文件比对，用它打开每种格式的测试文件，并把每个脚本启动一次。全部通过后，`data/skill-lab-venvs/current` 才指向它。新作业使用新环境；正在运行的作业继续用启动时的那个。任何一步失败，退出码为 `2`，新环境会被删除，继续使用原来的。上一个环境会保留，更早的在没有进程使用后删除。只删除它自己建的环境，不动这个目录里的其他内容。

- **用哪个用户执行：** `data/` 的属主，也就是运行后端的用户。其他用户一律拒绝，包括 root，因为别的用户装出来的环境，后端可能读不了。如果已经发生，Skill Lab 会继续用原来的环境；换成正确的用户再执行一次，就会装好新的。`make bootstrap` 里的这一步也一样。
- **要多久：** 一般 10 到 60 秒，约下载 45 MB；最长 5 分钟，到时停止。升级过程中，在此期间旧版本一直在运行。已下载的内容留在 uv 的缓存里，再执行一次可以接着往下走。
- **位置：** `data/skill-lab-venvs` 必须是真实的目录，如果是链接就拒绝执行。要放到另一块盘上，请把那块盘挂载到这里。

**退回** Launchpad 旧版本时：代码退回后再执行同一条命令，它会重新使用保留的环境，不用下载。本版本之前的版本使用 `data/skill-lab-venv/`，这个目录从不改动。确定不再退回那么早的版本后，可以删除它。

**你自己的更新脚本**需要加上下面两行，用 `data/` 的属主执行，不要用 root。失败时不应中断脚本：

```bash
# 放在 `uv sync` 之后、重启之前；代码回滚之后也要再执行一次
test ! -f backend/scripts/skill_lab_env.py || (cd backend && uv run --frozen python scripts/skill_lab_env.py update) \
  || echo "WARNING: Skill Lab packages not updated, the previous ones stay in use"
```

**Skill Lab worker 的镜像**里也有软件包（从这个版本起是 Pillow 13.0.0 和 pypdf 7.2.0）。更新脚本都不会构建镜像：请在没有 Skill Lab 作业运行时执行 `make bootstrap`，并对其他有 worker 的工作区重新执行引导。在此之前旧镜像照常可用。

## Skill Lab：收窄 worker 角色

只适用于已经有 Skill Lab worker 的安装；新安装一开始就是收窄的。完成之前，沙箱里的技能代码可以读取和修改该工作区所有 Skill Lab 作业的文件，包括别的项目的。升级本身不改动任何 AWS 权限。每个有 worker 的工作区都要做第 2、3 步。

1. **升级并重启后端。** 新后端同时兼容新旧角色和新旧 worker 镜像。只要还有旧版后端在用，就不要继续：它配上新角色后，所有作业都会失败。
2. **重新部署能调用账号内所有 runtime 的 Agent。** AgentCore 会把调用方带进它所指定的会话，也就是正在运行的那个沙箱。这个版本写出的角色排除了 Skill Lab worker 和编码 runtime，但角色只在部署 Agent 时写入。有三类 Agent 需要处理：

   - A2A Agent；
   - 启用了委派但没有白名单的 Agent；
   - 仍在使用**共享执行角色**的 Agent，它们创建于每个 Agent 都有自己的角色之前。共享角色仍可调用所有 runtime，所以不论这类 Agent 的设置如何，都要换成自己的角色。

   前两类看配置就能认出。第三类用下面的脚本列出，在 `backend/` 下运行，它不做任何改动：

   ```bash
   uv run python scripts/migrate_agent_roles.py
   ```

   把 `still on the shared role` 下的每个 Agent 在控制台重新部署，或调用 `POST /api/agents/{id}/redeploy`，然后再运行一次脚本，直到这个列表为空。`could not read the live role` 下的 Agent 需要自己核实。重新部署会拒绝没有写版本号的 Python 依赖，可以先用 `scripts/migrate_pin_requirements.py --apply` 补上版本号。脚本只检查 `default` 工作区；如果设置了 `per_agent_execution_roles: false`，就没有可以换的角色，请先打开它。两个脚本的说明见 [setup.zh-CN.md](setup.zh-CN.md)。
3. **先查看**，在 `backend/` 下运行。这一步不写任何东西，只打印角色的状态、现有策略与收窄策略的 diff、下面的确认清单，以及阻碍（正在进行的作业、2026-09-26 之前的 worker 镜像）：

   ```bash
   uv run python scripts/scope_skill_lab_worker.py --workspace default
   ```

4. **逐项确认。**
   - 后端运行的是这个版本，没有旧版后端在用。脚本看不出这一点。
   - 脚本从后端自己的检出目录运行：它从那份台账读取正在进行的作业，路径会打印出来。
   - 完成之前没有人提交 Skill Lab 作业，并且在 `tmux` 或 `screen` 里运行。
   - 平台版本为 V1 的 worker 会迁到 V2，需要几分钟；检查失败时不会退回 V1。
   - diff 的起点是你预期的策略。如果手工改过，脚本会把它保存到 `data/skill-lab/worker-role/`，需要放回时原样放回。
5. **执行。** 这一步会改动 AWS 权限，使用运行引导的凭证即可。

   ```bash
   uv run python scripts/scope_skill_lab_worker.py --workspace default --apply
   ```

   它让一个真实的 worker 会话分别访问自己的文件和别的会话的文件，不调用模型，直到连续三次都是“自己的允许、别人的拒绝”。如果五分钟内做不到，或脚本被中止，就放回原来的策略并报告失败。
6. **几分钟后再运行一次 `--apply`。** 它会重新检查一遍。
7. **各跑一个小评估**，覆盖你使用的每种 CLI（`claude` 和 `codex`），并确认 worker 的日志组仍有新日志。

如果想事先在真实 AWS 上验证这些步骤所依赖的行为，又不碰现有的 worker，可以用 `scripts/check_skill_lab_sandbox.py`。不带参数时，它只打印会创建什么、费用多少、最后删除什么。

**中途断掉之后**（例如主机宕机），再查看一次：脚本能从角色本身看出停在哪一步。`--apply` 从那里继续，`--restore` 退回。

角色失去的权限：`s3:DeleteObject` 和 `s3:ListBucket`、会话以外的整个 `skill-lab/`、worker 自己以外的所有日志组、`logs:DescribeLogGroups` 和 `logs:DescribeLogStreams`、X-Ray 和 CloudWatch 指标、Bedrock Mantle。保留的权限：调用任意 Bedrock 模型、从共享 ECR 仓库拉取镜像。**这个仓库里有该工作区所有 Agent 的镜像，包含其他项目的代码**，镜像标签可以由 Agent 名称推出。要连这一项也去掉，请给 worker 单独的镜像库，见[每个项目一个镜像库](#每个项目一个镜像库)第 5 步。

**引导不会收窄已有的角色。** 升级后 `make bootstrap` 会重建 worker 镜像，因为有一个内置文件变了；上面的步骤不需要重建。**进行中的作业**和以往一样会被重启中断；训练作业可以续跑，续跑时使用新的存放方式。已完成的作业存在后端主机上，不受影响；`skill-lab/exec-jobs/` 下的旧传输文件七天后过期。

**回滚。** 退回旧版本之前，先用 `--restore` 运行脚本，否则旧版本上的作业会全部失败。如果旧版本已经在运行，从本版本的检出目录运行 `--restore`。旧版本自己的引导也能让作业恢复，但角色上仍留着“已收窄”的标记，`--restore` 会更正它。

## 每个项目一个镜像库

可选；如果一个工作区由多个项目共用，建议执行。AgentCore 用 Agent 自己的角色拉取镜像，而 ECR 不支持按标签授权。只要所有镜像都放在 `launchpad-agents` 里，由镜像部署的 Agent，其代码就能拉取其他任何项目的镜像。完成下面的步骤后，它只能拉取本项目的镜像。升级本身不改动这部分。每个工作区都要各做一遍。

1. **升级并重启后端**，等首次启动完成。如果工作区在其他账号，请先用 `infra/spoke/` 更新它的角色堆栈。更新之前控制台会显示该堆栈已过期。这只是提示，不会改动任何权限；除了这里的步骤，没有别的功能需要这次更新。
2. **先查看**，在 `backend/` 下运行。这一步不写任何东西，只列出由镜像部署的 Agent、每个 Agent 还需要做什么，以及有什么阻碍：

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default
   ```

3. **切换。** 为每个项目创建一个镜像库，之后新的构建、发布和自带镜像都进入那里。正在运行的 Agent 不受影响。期间请不要部署。如果无法更新负责构建镜像的角色，它会停下，因为那样切换后所有构建都会失败；如果该角色本来就能推送到 `launchpad-agents/*`，加上 `--build-role-checked`。

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default --apply
   ```

4. **把列出的每个 Agent 重新部署一次**，在控制台操作即可，由 Agent 的负责人完成。有发布闸门的 Agent 还需要签核。然后从角色中去掉共享镜像库，重复执行，直到不再列出任何 Agent。如果某个 Agent 的上一次发布还能撤回到共享镜像库里的版本，它会保留该镜像库，直到再下一次发布：

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default --narrow
   ```

   如果列出的 Agent 没有自己的角色，请先用 `scripts/migrate_agent_roles.py` 处理；在此之前它一直使用共享执行角色，而那个角色能读共享镜像库。
5. **移动平台自有的 Runtime**（如果工作区有）。这两个 Runtime 运行的都不是平台自己的代码。镜像是复制过去的，不会重新构建；随后更新 Runtime，约 5 分钟：脚本会先等一分钟，让 AWS 看到角色的变化；如果仍因此被拒绝，会再试。期间不能有正在运行的作业或对话。角色里只改镜像库这一项：Skill Lab worker 是否已[收窄](#skill-lab收窄-worker-角色)保持不变，两个脚本可以按任意顺序执行。

   ```bash
   uv run python scripts/scope_agent_images.py --workspace default --platform skill-lab
   uv run python scripts/scope_agent_images.py --workspace default --platform coding
   ```

**以前的镜像**留在 `launchpad-agents` 里，任何步骤都不会删除它们。不再列出任何 Agent 之后，就没有在用的版本需要它们，管理员可以删除。不要提前删除：AgentCore 每次启动一个版本都可能重新拉取镜像，新建端点和回滚时也一样。填写了这些镜像地址的 Agent，会继续使用重新部署时复制的那份。删除之后，下面两种情况需要换一个镜像，在此之前会返回 `byoc.image_not_available`：

- 回滚到更早的设置快照，而快照里的镜像此后没有再部署过；
- 执行 `--restore` 之后，所有填写了已删除镜像的 Agent。如果还可能退回旧版本，请先保留这些镜像。

镜像删除之后再把 Agent 移到另一个项目时，要改填原项目镜像库里的那份副本，部署时会从那里复制过来。

**费用。** ECR 不按镜像库数量收费，只收存储费（多数区域为每 GB 每月 0.10 美元）。镜像层在每个镜像库里各存一份，所以每个项目的基础层会再算一次：基础层为 0.5 GB 时，每个项目每月约 0.05 美元。旧镜像在删除之前仍按现在的方式计费。

**只接收发布的工作区**不能在自己的镜像仓库内部复制镜像。那里如果还有 Agent 填写的是 `launchpad-agents` 中的镜像，需要重新发布。

**中途断掉或失败之后**，把同一步再运行一次，它会补完剩下的部分。失败的步骤会写明原因，退出码为 1。

**回滚。** 旧版本会构建到共享镜像库，并且只给普通项目的角色写入共享镜像库，所以退回之前要先做：

1. 用 `--restore` 运行脚本。它会让新的构建回到共享镜像库，把共享镜像库重新加入正在使用项目镜像库的角色和每个权限边界，并把平台自有的 Runtime 移回去，每个约 5 分钟。从来没有用过这两类镜像库的 Agent 不会得到新权限。如果有步骤失败，再运行一次，直到显示 `done`。
2. 它会列出仍在运行项目镜像库中版本的 Agent。用**本版本**重新部署它们，有发布闸门的还要签核。这期间本版本会在角色里同时保留两个镜像库，旧版本不会。重复执行，直到不再列出。
3. 然后再退回旧版本。不会删除任何镜像库。`--apply` 加在 CodeBuild 项目角色上的内联策略 `launchpad-agent-builder` 也会保留：CodeBuild 仍能推送到 `launchpad-agents/*`。CDK 堆栈在它自己的策略里给了同样的权限；如果角色上有那一份，可以删除这条内联策略。

## 多实例与多区域

每个部署（例如每个区域一个）都是独立的控制台，有自己的检出目录、台账和工作区，彼此不共享任何东西。请逐个升级：先对第一个完成备份、演练、升级和验证，让它运行一段时间，再升级下一个。每台主机演练一次的成本很低（在 workshop 台账上 `init_db` 远不到一秒），而且能发现只有那份台账才有的数据问题。

## Strands Studio 画布下线

这个版本移除了 Strands Studio 画布（方式C，`studio`）：`/create/studio` 页面、部署前的试运行和本地对话，以及 AI 修复。不能再用它创建智能体。**已有的 Studio 智能体照常运行，升级不会改动它们，也不会改动台账。**

| 对已有的 Studio 智能体 | 以前 | 现在 |
|---|---|---|
| 列表、详情、对话、`/v1` API、评估、门控发布、版本、可观测、删除 | 可用 | 不变 |
| 不改代码，重新部署 | 在画布上操作，画布会重新生成代码 | **编辑** → **重新部署**：使用已保存的代码，角色只授权代码调用的模型 |
| 带 OpenAI 或 Mantle 节点的流程：重新部署、入站认证、回滚、金丝雀、晋级 | 自 2026-08-03 起被拒绝：保存的依赖没有版本号 | 可用：依赖采用平台安装的版本，已保存旧版本号的也一样 |
| 其他流程：入站认证、回滚、金丝雀、晋级 | 可用，但节点没写模型时，角色可能按较新的默认模型授权，与代码不一致 | 可用，按代码中的模型授权 |
| 重新部署、入站认证、回滚、晋级，代码没有写明某个模型时 | 部署成功，调用可能被拒绝 | 部署前拒绝，填写模型后即可继续 |
| 以上操作和金丝雀，智能体没有保存代码时 | 部署成平台的通用模板 | 拒绝；智能体照常运行 |
| 没有部署该智能体的权限时，修改金丝雀的代码 | 有 `project.write` 就可以 | 拒绝（`403 canary.code_needs_deploy`）：金丝雀使用已保存的代码。改代码需要 `agents.deploy`；提示词仍可以改 |
| 金丝雀候选的代码新增了模型 | 能启动，但调用被拒绝 | 拒绝；请改为用这份代码重新部署 |
| 更改网络或模型服务的 API 密钥 | 在画布上操作；带 OpenAI 或 Mantle 节点的流程自 2026-08-03 起被拒绝 | **编辑**（`BEDROCK_API_KEY` 只在已保存过时出现）。旧密钥也会从已保存的流程中清除 |
| 生成的代码 | 查看、复制、下载 | 在 **编辑** 中查看、复制、下载；已部署的包在 **代码** 中查看 |
| 在智能体的设置、快照或导出中查看模型服务密钥 | 会显示 | 只显示 `******`。通过 API 向 `/redeploy` 提交整份设置时，要填入真实的密钥 |
| 更改流程、节点提示词或模型 | 在画布上操作 | 控制台不再提供。金丝雀和 `POST /api/agents/{id}/redeploy` 仍接受修改后的 `code` |
| 新建（包括通过 `POST /api/agents`） | 可用 | 返回 `422 agent.studio_retired`。请改用 Strands（`zip_runtime`）、自带代码（`byoc`）或托管 Harness |

只有一种情况还会新出现 `studio` 智能体：把已有的 Studio 智能体晋级到还没有它的工作区。

升级前：画好但从未发布的流程只保存在当时使用的浏览器里。需要保留代码的话，请先发布。带 OpenAI 或 Mantle 节点的流程在上一个版本里发布不了，请从画布上复制它的代码。

升级后：

- **遗留的设置会被忽略。** `config/launchpad.yaml` 或环境变量里还有这些设置时，后端照常启动，并打印一条列出名称的警告：`studio_exec_*`、`studio_local_exec_enabled`、`studio_ai_fix_enabled`、`execute_timeout_s`、`container_cli`、`codegen_*`、`studio_fallback_model_id`。方便时删除即可。
- **更换过模型服务密钥？** 请到服务商处作废旧密钥。快照仍保留它（显示时隐藏），因为回滚到那个快照时会再次用它发布。
- **重新部署时返回 `agent.stored_spec_invalid`**，表示另有依赖保存时没有版本号，只有通过 API 才会出现。在 `backend/` 下运行 `uv run python scripts/migrate_pin_requirements.py --skip-registry` 列出它们，加 `--apply` 锁定版本。它不会修改快照。
- **清理执行沙箱**（如果搭建过）。现在没有功能使用它，升级也不会改动主机：

  ```bash
  rm -rf data/exec-venv data/exec-runs
  docker ps -aq --filter name=strands-exec- | xargs -r docker rm -f
  docker image rm launchpad-studio-exec:latest
  docker network rm launchpad-exec                       # setup_exec_docker.sh --harden-net
  sudo iptables -D DOCKER-USER -s 172.30.100.0/24 -d 169.254.169.254 -j REJECT
  # setup_exec_env.sh --hardened：nft，没有 nft 的主机用 iptables；最后删除账户
  sudo nft delete table inet launchpad_exec
  sudo iptables -D OUTPUT -m owner --uid-owner launchpad-exec -d 169.254.169.254 -j REJECT
  sudo ip6tables -D OUTPUT -m owner --uid-owner launchpad-exec -d fd00:ec2::254 -j REJECT
  sudo userdel launchpad-exec
  ```

  没有搭建过的部分跳过对应的行；改过网段或名称的，换成你自己的。如果安装过开机时重新添加 `iptables` 规则的单元，也请停用。请先确认主机上没有其他程序使用 Docker 或这个账户。
- 调用 `/api/execute*`、`/api/conversations*`、`/api/fix-code/stream` 和 `/api/generate-code/status` 的客户端现在会收到 `404`。

[回滚](#回滚)代码后画布会恢复，台账不需要改动。

## 检查 Agent 使用的技能

Agent 只能使用所属项目可用的技能（见 [architecture.zh-CN.md](architecture.zh-CN.md) 中“spec 里的技能只是一个待查的名字”）。现有 Agent 继续运行；使用本项目技能、共享技能、工作区级技能或预置技能的 Agent，部署和回滚与以前一样：首次启动时会登记每个项目的 Agent 已在使用的技能。首次启动只起一个后端进程，因为这时会建新表。

旧版本已经部署的内容不会自动改变，包括代码包和角色。升级后，在 `backend/` 下使用后端的环境变量运行，列出需要查看的 Agent：

```bash
uv run python scripts/check_agent_skill_paths.py
```

它不做任何修改，只打印工作区编号、Agent 编号和原因（含义见 `--help`）。它会读取 Registry 和各 Agent 自己的角色；加 `--ledger-only` 则不调用 AWS。退出码 0 表示没有需要查看的。对列出的每个 Agent：移除该技能条目后重新部署（会重新生成代码包和角色），或删除该 Agent。仍在使用共享执行角色的 Agent 没有自己的角色可查，见 `scripts/migrate_agent_roles.py`。

**2026-10-17 至 2026-10-22 之间创建的 Agent。** 从提交 `9b4b39d6` 起、到 `c2d481d8` 之前（不含）的版本，会在创建页列出所有项目的技能。在有多个项目的工作区里，用这些版本创建或编辑过的 Agent 可能带有其他项目注册的技能。它会继续运行，但下一次部署、回滚或金丝雀会被拒绝，返回 `409 agent.skill_other_project` 并写明是哪个技能。上面的检查会以原因 `other_project` 列出这些 Agent。逐个处理：移除该技能；或向对方项目索取文件，在 Agent 设置中上传后再部署。已注册的技能目前还不能在项目之间共享。管理员移动到其他项目的 Agent 不受影响。

升级前在创建页上传、但还没有部署的技能需要重新上传。回滚到旧版本期间上传的技能，再次升级后也一样。

知识库：已有的数据源不受影响；新的数据源不能再指向平台自己的存储桶。

### 修改 Agent 正在使用的技能

修改注册技能的文件，现在需要能部署每个使用它的 Agent（[谁可以](architecture.zh-CN.md#谁能修改技能的文件)）。已保存的内容都不变。

| 谁 | 以前 | 现在 |
|---|---|---|
| `biz_owner`、`release_ops`，以及有 `project.write` 但没有 `agents.deploy` 的自定义角色 | 可以编辑、重新导入、删除、从 Skill Lab 发布 | 只能处理没有 Agent 使用的技能 |
| `developer`、`project_owner` | 项目里的任何技能 | 共享技能被其他项目的 Agent 使用时，还要在那些项目里有 `agents.deploy` |
| `prod` 工作区的成员 | 项目里的任何技能 | 只能处理没有 Agent 使用的技能，其余由管理员修改 |
| 管理员 | 所有技能 | 不变 |

还能回滚到的旧版本也算使用。如果某人需要继续修改技能，请在项目里授予 `agents.deploy`，或请对方换一个名称注册自己的技能。

## 关闭长期记忆后真的不记

新建智能体默认不开启长期记忆；关闭后，平台不再为这个智能体读取或写入长期记录。升级本身不会改变正在运行的智能体，新行为从它下一次发布开始。之前已经抽取的记录仍留在记忆资源里。

| 已保存的 `memory` | 下一次发布之后 |
|---|---|
| `long_term: true`，或在控制台编辑时没有 `memory.long_term` 字段 | 不变 |
| `long_term: false`，Strands（HTTP、A2A）或 Claude Agent SDK 容器 | 对话照常保存和恢复。每个事件都带 `extractionMode=SKIP` 写入，也不读取长期记录 |
| `long_term: false`，Harness，没有 `memory_id` | 不挂载 AgentCore Memory（保存为 `short_term: false`）。Runtime 会话存活期间能接上前文，默认空闲约 15 分钟、最长 8 小时后忘掉前文，不会报错。记忆页没有记录，聊天记录仍保留 |
| `long_term: false`，Harness，`memory_id` 指向不带长期记忆策略的记忆 | 不变，对话保存在该记忆里 |
| `long_term: false`，Harness，`memory_id` 指向带长期记忆策略的记忆 | 创建和发布返回 `422 agent.memory_extracts_long_term`：请设置 `"memory": {"long_term": true}`，或改用不带策略的记忆 |

- **API 调用方。** 省略 `memory.long_term` 等于 `false`。`POST /api/agents` 创建 Harness 时，如果指定了带策略的记忆又省略这个字段，以前会成功，现在返回上面的 `422`。
- **把 Harness 回滚到旧快照**会带上当时的记忆发布；如果仍会产生长期记录，部署日志会写明。之后的下一次普通发布按上表处理。Strands 或 Claude Agent SDK 智能体回滚到 `long_term: false` 的快照时，保留记忆，但以 `SKIP` 写入。
- **由 Harness 转换来的智能体**按 Harness 的规则处理，金丝雀发布也一样。它的代码使用智能体指定的记忆；以前总是使用工作区记忆。
- **发布到其他工作区**时，如果 Harness 关闭了长期记忆，而它的记忆映射到带策略的记忆，发布会被拒绝。发布的回滚不会被拒绝。
- **执行角色**：只要还有版本可能用某个记忆回答，角色就保留对它的授权，包括正在被替换的版本、`live` 端点上的版本，以及发布回滚会退回的版本。之后的第一次发布会收回授权。回滚到更早的版本时，会先补回该版本的授权，再切换 `live`。
- **系统预置**（架构助手、Greenlight 助手）不变。Greenlight 助手保留自己的专用记忆。
- **已在 AWS 上验证**（us-west-2，2026-12-28）：不挂载记忆的 Harness 空闲 5 分钟和 9 分钟后仍能接上前文，空闲 17 分钟后回答“不知道”，没有报错。带 `SKIP` 写入的事件在 17 分钟内四个命名空间都没有长期记录；不带 `SKIP` 的同样内容四个都有。
- Launchpad 不设置 Harness 的空闲时间。AgentCore 的默认值是 900 秒（`idleRuntimeSessionTimeout`）；在 Launchpad 之外给 Harness 设置的值会保留。

## 检查 Agent 使用的容器镜像

Agent 只能用所属项目有权使用的镜像部署（见 [architecture.zh-CN.md](architecture.zh-CN.md) 中“spec 里的镜像地址只是一个待查的名字”）。现有 Agent 继续运行，升级不改变 AWS 里的任何东西。本项目 Agent 构建的镜像、你自己镜像库里的镜像、发布时复制过来的镜像，部署和回滚与以前一样。首次启动时会登记那些手工推送到 `launchpad-agents` 且正在使用的镜像。首次启动只起一个后端进程，因为这时会建一张新表和一个新列。

可能需要你处理的情况：

- **`launchpad-agents` 里属于其他项目、或查不到归属的镜像**，下一次部署会被拒绝（`byoc.image_not_available`）。请把自己的镜像推送到自己的镜像库。
- **资源标签 `launchpad:project` 写明属于其他项目的镜像库**也会被拒绝。没有这个标签的镜像库仍对所有项目开放。
- **以私有 ECR 镜像为基础的 Dockerfile** 不能再构建（`byoc.private_base_image`）。请改用公共基础镜像（`docker.io`、`public.ecr.aws`）。如果基础镜像必须保持私有，可由管理员在 Launchpad 之外构建好镜像，推送到自己的镜像库，再让 Agent 以“现有镜像”方式使用。已经部署的 Agent 不受影响。
- **前后有空格、或同时带标签和摘要的地址**，保存 Agent 时会被拒绝。

升级后，在 `backend/` 下使用后端的环境变量运行，列出需要查看的 Agent：

```bash
uv run python scripts/check_agent_images.py
```

它不做任何修改，只打印工作区编号、Agent 编号和原因（含义见 `--help`）。退出码 0 表示没有需要查看的。对列出的每个 Agent：换一个镜像后重新部署，或删除该 Agent。`in_use_earlier` 可以继续使用，请确认镜像是谁推送的。`foreign_repository` 重新部署一次即可，有发布闸门的还要签核。

**被移到另一个项目的 Agent** 会继续服务。如果它的镜像在原项目的镜像库里，或使用了原项目的记忆，下一次部署会给新版本一个单独的角色，名称以 `-2` 结尾；之前的版本保留原来的角色，仍能启动，也能回滚回去。不需要做任何操作。两个角色都随 Agent 一起删除。所以移动 Agent 也就交出了它旧版本能访问的内容：新项目可以回滚到这样的版本，它仍能读取原项目的镜像和记忆，也不受隔离项目权限边界的限制。请只移动给可以接触这些内容的项目，并尽快重新部署。

**发布回滚会被拒绝**，如果角色缺少目标版本需要的权限、又补不上：`release.role_not_updated`（请重试）或 `release.version_of_another_project`（请改为回滚设置）。`live` 保持不动。在其他账号的工作区里，要等角色堆栈更新到第 7 版模板（`infra/spoke/`）才能读取角色；在此之前，连续回滚多个发布时会直接切换，不补权限，后端日志会写明。

在其他账号的工作区里，只有当工作区角色获得权限后，才会读取你自己镜像库的 `launchpad:project` 标签；在此之前，这类镜像库和以前一样对所有项目开放。

退回旧版本时，旧版后端会忽略这张新表和这个新列。有第二个角色的 Agent，在旧版本下一次部署时会用回第一个角色；第二个角色留在 IAM 里，带有 `launchpad:agent-id` 标签。旧版本运行期间由发布复制的镜像，再次升级后需要重新发布。

## 控制台以外的人和能运行命令的智能体

**变化。** 控制台以外的人通过分享链接、Slack 或飞书渠道、`/v1` API 使用智能体。从这个版本起，能运行命令的智能体默认不回答他们，直到管理员放行。链接、渠道和 API 密钥都保留，放行后、或智能体不再能运行命令后，可以继续用。控制台里的使用不受影响。升级不会重新部署任何智能体。

**升级后会停用对外入口的：**

| 智能体 | 原因 | 怎么恢复 |
|---|---|---|
| 所有已有的 Claude Agent SDK 智能体 | 旧模板没有限制工具 | 重新发布 |
| 勾选了 Shell 或文件读写的托管 Harness | 它自己的工具 | 去掉后重新发布，或放行 |
| 在“逐个选择原生工具”之前最后一次发布的托管 Harness | 它有全部原生工具 | 选好工具后重新发布，或放行 |
| 自带代码、旧画布（Studio）、由 Harness 转换的智能体，导入的 Runtime 和 Harness | 平台看不出代码能做什么 | 放行 |
| 有自定义 Python 工具、并在自己运行环境里执行的 Strands 智能体 | 工具的代码 | 改到 Code Interpreter 里执行后重新发布，或放行 |
| 有环境变量会决定加载哪些程序的任何智能体：`PATH`、`HOME`、`PYTHONPATH`、`NODE_OPTIONS`、`LD_PRELOAD`、`AWS_CONFIG_FILE` 等，以及除数量上限和 `CLAUDE_CODE_DISABLE_…` 之外的 `CLAUDE_…` | 平台看不出会加载什么 | 去掉这个变量后重新发布，或放行 |
| 智能体工具或委派能到达以上任何一种的智能体，隔着别的智能体也算。没有限定名单的委派，按它能找到的所有智能体算 | 它会把问题转过去 | 放行它，或放行它会转给的那个，或给委派限定名单 |

其余的照常回答：使用内置工具、沙箱工具和 Gateway 工具的 Strands 智能体，以及没有 Shell 和文件读写的 Harness。

**要做什么。**

1. 用管理员账号登录。首页的待办会列出对外入口已停用的智能体和原因，点开就能处理。列出的是状态为“运行中”、并且有链接、渠道或 API 密钥的智能体。系统预置不在里面：方案架构师有 Shell，也会停用，请在它自己的详情页放行。
2. 重新发布 Claude Agent SDK 智能体（智能体列表里带“需要重新发布”标签）。请先看下一节。有发布门禁的智能体，要等这次发布**签署放行**后，对外服务的版本才会换，在那之前仍然停用。
3. 确实要让控制台以外的人使用、又必须运行命令的智能体：在详情页的“对外访问”（V3 在“访问与集成”页签）点 **放行…**。对话框会写明后果。放行可以随时收回，两者都记入审计（`external_entry.allow`、`external_entry.revoke`）。

**放行什么时候自动失效。** 放行针对的是智能体当时能做的事。发布的新版本能做的更多、运行的代码变了（自带代码、自定义工具、本地 MCP 程序），或会把问题转给另一个能运行命令的智能体时，放行失效，对外入口重新停用。只改提示词、模型或知识库不会失效。管理员自己发布时，可以在同一步勾选“继续放行控制台以外的人”；其他人不能勾选，不勾选就不会保留。

**按哪个版本、哪些智能体判断。** 用正式入口（`live`）的智能体，按 AWS 确认正在服务的版本判断。切换正在进行、失败或超时的时候，以及升级后的一分钟内，入口可能在用的每个版本都算；平台每分钟会再问一次 AWS，打开发布页面时也会问。已经确认的版本每小时复查一次。从控制台移除的智能体，只要 AWS 上可能还在运行，对会调用它的智能体就仍然算数；导入的智能体总是这样。请从那些智能体的设置里去掉它，再重新发布；或者先在 AWS 确认它的 Runtime 或 Harness 已经删除，再放行它们。自带的镜像按摘要区分：同一个标签换了镜像，放行就失效。

**退回旧版本**后，这些限制都不再起作用：所有智能体的旧链接、渠道和密钥会立刻恢复回答。

**不包括的。** 用 AWS 凭证或 JWT 直接调用 AgentCore 的系统不经过 Launchpad，它们的权限由 IAM 策略或身份提供方决定；请针对上面这些智能体检查一遍。

### Claude Agent SDK 智能体：重新发布后的变化

新模板只给智能体你选的工具，没有命令行：子智能体、MCP 服务器、知识库、委派；选了技能时，还有技能和技能里的文件。

- 消息就是原文。消息、子智能体的任务和技能里用 `@` 写的文件，不会自动放进对话；智能体只能在允许的目录里用文件工具去读。以 `/` 开头的消息不再当作命令，要用技能就直接说。`CLAUDE.md` 不会被加载，挂载目录里的也一样。
- 镜像固定使用 `claude-agent-sdk` 0.2.205，也就是测试所用的版本，不再装最新的 0.2.x。
- 技能自带的脚本不再运行。请改用勾选了 Shell 的 Harness，或 Strands 的沙箱工具。
- 技能头部只有描述性字段会进入镜像，`hooks` 和 `allowed-tools` 不会。部署日志会列出去掉了什么。
- 你挂载的目录（S3 Files、EFS、会话输出文件夹）可以用文件工具读，读写挂载还可以写。目录里的链接、以及有多个名字的文件不能用。托管会话存储没有文件工具。
- 用命令启动的 MCP 服务器仍能读到智能体的环境，所以这样的智能体要管理员放行才能对外使用。

共享存储里的内容，别的会话和智能体也能写。智能体从那里读到的内容和网页一样是输入，不是你下的指令。

### 新建的 Harness 默认没有 Shell 和文件读写

创建页面和架构助手都默认不勾选。已有的 Harness 保持原样；转换为代码时，沿用 Harness 原来的选择。已经安装的架构助手在更新预置（技能 1.5.9，系统预置页面会提示有更新）之前，仍会在方案里带上这两个工具。

## 飞书群里要 @ 机器人才回答

**变化。** 在飞书或 Lark 的群里，智能体只回答 @ 了它的机器人的消息，话题里也一样。@所有人、@ 别的机器人、没有 @ 的回复都不回答。以前，飞书应用如果能读取群里的所有消息（`im:message.group_msg` 或 `im:message.group_msg.include_bot:read`），群里的每条文字都会被回答；只接收 @ 消息的应用没有变化。私聊和 Slack 不变；Slack 频道一直需要 @。

**要做什么。** 不用重新配置，已接入的渠道继续工作。Launchpad 会向飞书查询一次这个应用的机器人是谁，已有的渠道在群里第一次有人 @ 机器人时查询；用的是已保存的应用 ID 和密钥，不需要新的权限。查询失败时，群里不会有回答，V2 对话页的分享对话框会显示原因：凭证已失效（请撤销后重新接入）、应用没有开启机器人能力，或服务器连不上飞书。请告诉群里的人，现在需要 @ 机器人。

**退回旧版本**后，恢复以前的行为。

## 新增的可选设置

下面的设置都有默认值，升级时一个都不需要设置。每一项都是 `config/launchpad.yaml` 中的键，或单元环境中加 `LAUNCHPAD_` 前缀的大写名称。自 a7f550d 起新增（`backend/app/core/config.py`）：

| 设置 | 默认值 | 作用 |
|---|---|---|
| `update_repo` / `update_branch` | `https://github.com/aws-samples/sample-agentcore-launchpad` / `main` | 在线更新的来源。 |
| `update_enabled` | 未设置 | `false` 关闭在线更新；未设置时，只有安装了更新器的主机才能排期。 |
| `update_min_free_gb` / `update_stage_max_gb` | `3` / `6` | 准备所需的空闲磁盘；暂存目录的大小上限。 |
| `eval_cost_prices` | `{}` | 覆盖评测成本估算使用的单价；未列出的键保持默认值。 |
| `project_inference_profiles` | `false` | 为隔离项目使用按项目的 Bedrock 应用推理配置文件（按项目计费）。 |
| `assistant_digest_model_id` | `""` | 架构助手“已确认事项”摘要使用的模型；为空时使用工作区的默认模型。 |
| `assistant_context_window_tokens`、`assistant_replay_max_tokens`、`assistant_replay_max_turns` | `0`、`200000`、`12` | 架构助手的回放预算。 |
| `model_context_windows` | `{}` | 按模型 ID 子串配置输入上下文窗口，用于价格表中没有该值的模型。 |
| `skill_lab_max_output_mb`、`skill_lab_max_output_files`、`skill_lab_max_reply_mb`、`skill_lab_min_free_disk_mb` | `512`、`20000`、`8`、`1024` | Skill Lab 单个任务传回内容的上限，以及作业要保留的剩余磁盘空间；见 [setup.zh-CN.md](setup.zh-CN.md#skill-lab)。 |

仅环境变量：`LAUNCHPAD_SSO_SECRET_KEY`（加密 SSO 客户端密钥的 Fernet 密钥；未设置时创建密钥文件 `data/sso-secret.key`）和 `LAUNCHPAD_PUBLIC_BASE_URL`（浏览器访问地址，单点登录需要）。单点登录、成本标签、网络配置和存储在各自的 **配置** 页面中设置，不在设置项里；见 [setup.zh-CN.md](setup.zh-CN.md) 和 [sso-identity-center.zh-CN.md](sso-identity-center.zh-CN.md)。

## 故障排查

| 现象 | 处理 |
|---|---|
| `git merge --ff-only` 拒绝 | 检出目录有本地提交或修改（`git status`、`git log origin/main..HEAD`）。把它们移走，或在干净的检出目录中切到发布分支；不要用强制重置覆盖你需要的内容。 |
| `uv sync --frozen` 编译 `xmlsec` / `lxml` 失败 | 你的平台没有预编译 wheel：安装 `pkg-config` 以及 `libxml2` / `libxmlsec1` 的开发包（第 5 步）后重试。 |
| `npm ci` 失败 | 检查能否访问 npm 源和 `cdn.sheetjs.com`（`xlsx` 包），以及 Node.js 版本（≥ 20）。`npm ci` 会先删除 `node_modules`；中途失败时重新运行即可。 |
| 重启后页面没有变化 | 跳过了 `npm run build` 或构建失败，`frontend/dist` 仍是旧构建。重新构建，并在浏览器中强制刷新。 |
| 服务起不来 | `sudo journalctl -u launchpad-backend -n 200 --no-pager`，找第一个 `Traceback`。`ImportError` / `ModuleNotFoundError` 表示依赖没有同步：以属主运行 `uv sync --frozen`。`.venv`、`node_modules` 或 `data/` 下的 `Permission denied` 表示某一步用 root 执行过：`sudo chown -R ubuntu: <路径>`。 |
| `ledger schema is behind the models` | 代码需要的某一列没有被 `_migrate` 添加。不要手工修改台账：回滚代码（台账仍可使用），并报告日志中列出的 `ALTER TABLE` 行。 |
| `ledger rows with no workspace_id` / `ledger rows with no project_id` | 启动检查无法归属的行。如果是多项目工作区中的 `project_id`，停止后端后运行 `backend/scripts/backfill_projects.py --workspace <id> --project <id>`。如果是 `workspace_id`，回滚代码没有用：这一行在台账里，旧版本同样拒绝启动。彻底删除过项目之后出现的 `jobs=<n>`，本版本首次启动时会自动修复，因此应当升级而不是回滚。其他情况：保留这行日志并报告；在修复版本发布之前，只有这一行写入之前的台账备份能启动，之后写入的数据会丢失。 |
| 其他迁移错误，或演练失败 | 停下。保存日志或演练输出，回滚代码；只有当迁移后的台账无法在旧版本上使用时才恢复备份。 |
| 告警规则的详情以 `webhook refused (…)` 结尾 | 该规则的 webhook URL 是在平台加入检查之前保存的，现在不合规：不是 https、带有用户名或密码、主机名无法解析，或解析到非公网地址。平台不再向它发送，但没有改动 URL 本身。用 `PATCH /api/alerts/{id}`（`webhook_url`）改成公网 https 地址，或删除规则后重新创建。规则若仍在触发，改好后会补发之前没发出去的通知。 |
| 升级后不久，收到一条已触发一段时间的规则的 webhook | 正常现象，每条规则最多一次。以前如果是“立即重新检查”先发现了触发，webhook 就不会发送；升级会标记正在触发但从未通知过的规则，由第一次后台检查补发。以前通知过的规则视为已经通知，下次重新触发时才会再发。 |
| 重新导入技能时提示它来自带用户名或密码的 URL | 从 URL 导入的技能不再保存它们。升级前保存的记录不会被改写：控制台把来源显示为 `https://***@…`，密码仍在 Registry 记录里，直到该技能重新导入一次（仍然可用）或被删除。如果其他人能读到这些记录，请更换密码。之后请在编辑页上传 `.zip` 更新这类技能。 |
| 技能不能再从 git 导入或重新导入 | 见 [troubleshooting.zh-CN.md](troubleshooting.zh-CN.md)：技能目录里有符号链接、私有仓库依赖服务器的 git 凭证助手，或 git 低于 2.37。已注册的技能不受影响。 |
| Skill Lab 页面提示本机软件包与要求的版本不一致，或升级日志说没有更新它们 | 新软件包安装失败，常见原因是访问不了 PyPI 或你的镜像源；或者在线更新器比这一步旧。作业继续用原来的软件包运行。请用 `data/` 的属主在 `backend/` 目录执行 `uv run python scripts/skill_lab_env.py update`，它会打印原因。见 [Skill Lab：主机上的软件包](#skill-lab主机上的软件包)。 |
| Skill Lab 任务失败并提示 `the checks could not run in the sandbox` | 打开图片和文档的检查现在在评审的沙箱里运行（`skill_lab_judge_sandbox`）。提示里有原因。这一行不计入得分。 |
| PDF、`.doc`、`.xls` 或 `.ppt` 文件的检查没有计分，提示 `the judge's sandbox cannot run …` | 沙箱只能运行 `/usr` 下的程序，而本机把提示里的那个程序装在了别处，例如 `/opt`、`/snap` 或某个用户的主目录。请安装操作系统自带的软件包：PDF 用 `poppler-utils`，旧版 Office 文件用 `libreoffice`。管理员在 Skill Lab 页面上也能看到。 |
| Skill Lab 任务得 0 分并提示 `the sandbox output was refused`，或任务生成作业因此失败 | 任务在工作目录里留下了链接、硬链接或特殊文件，例如来自 `npm install`、Python 虚拟环境或本地 `git clone`。现在只接受普通文件和目录。技能自己目录（`.agents`）里的链接也算，这类任务以前可以得分。请让技能或任务把它们建在工作目录之外，或在结束前删除，然后重新运行作业。 |
| 续跑 Skill Lab 训练作业被拒绝，提示 `entries that are not plain files or directories` | 它的 `out/` 目录里有链接，来自压缩包开始检查之前，或来自会建硬链接的工具（例如某些备份工具）。没有删除任何内容。请重新提交训练作业，并在删除旧作业之前查清链接的来源。`find data/skill-lab/jobs \( -type l -o -type f -links +1 \)` 会列出所有作业里的链接，正常应该没有输出。 |
| Skill Lab 任务失败，提示 `larger than … MB`、`more than … files and directories` 或 `not enough free disk space` | 这是以前没有的上限，提示里写明是哪一项。如果确实需要这些产物，请调高对应设置（见 [setup.zh-CN.md](setup.zh-CN.md#skill-lab)）；否则让技能删掉不需要的内容。磁盘空间不足时，请删除旧作业或扩容。 |
| 因为某个任务的 `id`，Skill Lab 任务集无法保存或运行 | 这个 id 用作目录名，但无法使用，例如 `.` 或 `claude_raw.txt`：请给任务改名。任务集里已有的其他 id 照常可用；只有新 id 限定为字母、数字、`.`、`_` 和 `-`。 |
| 退回旧版本后，每个 Skill Lab 任务都失败并提示 `produced no result.json` | worker 角色已经收窄，而旧版后端不按这种方式使用它。运行 `scope_skill_lab_worker.py --restore`，见 [Skill Lab：收窄 worker 角色](#skill-lab收窄-worker-角色)。 |
| 成员看到环境变量显示为 `‹launchpad:hidden›`，或部署失败只有简短原因；API 客户端把读到的 spec 送回时收到 `agent.hidden_values` | 这些内容只给能部署该 Agent 的人看：在项目里有 `agents.deploy`；`prod` 工作区里只有管理员。请授予权限，或请有权限的人查看。已保存的值和已部署的 Agent 都不变。 |
| 保存 Agent 时提示 `agent.hidden_credentials`，或工具、MCP 记录的 URL 显示为 `https://***@…` | 这类 URL 里的用户名和密码不再显示，已部署的 Agent 仍在使用它们。URL 不变，或只改路径和查询参数时，保存会沿用；其他情况，以及新建 Agent 和画布（Studio）Agent，请填写完整的 URL。带 REST 工具的 Agent 需要**重新部署**：在此之前，运行中的版本在调用失败时会把工具的完整 URL 写进运行日志，也会写进模型看到的默认描述。升级后生成的发布包和项目导出里也不再包含它们。 |
| 部署或回滚 Agent 时返回 `agent.skill_path_invalid`、`agent.skill_not_found` 或 `agent.skill_other_project` | 某个技能条目不是本工作区的一个技能，或本项目不能使用它。正在运行的版本不受影响。打开该 Agent，移除这个技能，再从列表中选择或重新上传。见[检查 Agent 使用的技能](#检查-agent-使用的技能)。 |
| 编辑、重新导入或删除技能的按钮变灰，或返回 `registry.skill_in_use` | 有你不能部署的 Agent 在用这个技能。见[修改 Agent 正在使用的技能](#修改-agent-正在使用的技能)。 |
| 保存、部署或回滚 BYOC Agent 时返回 `byoc.image_not_available` 或 `byoc.image_invalid` | 镜像不是本项目可用的，或不存在，或地址不是恰好一个 ECR 镜像。正在运行的版本不受影响。见[检查 Agent 使用的容器镜像](#检查-agent-使用的容器镜像)。 |
| Dockerfile 构建失败，提示使用了私有 ECR 镜像库中的镜像 | 构建时不能使用私有基础镜像，请改用公共镜像，见[检查 Agent 使用的容器镜像](#检查-agent-使用的容器镜像)。 |
| `curl /api/auth/status` 返回旧的 `version.sha` | 进程没有重启，或运行的是另一个检出目录：用 `systemctl cat launchpad-backend` 检查 `WorkingDirectory`。 |

## 参考：2026-10-16 的升级

us-west-2 的 workshop 主机从 `a7f550d` 升级到项目版本（`0c70391`，252 个提交），步骤与上面的手动升级完全相同：在线备份到 `data/launchpad.db.bak-<UTC 时间戳>-preprojects`，在副本上演练（`init_db` 0.53 秒；us-east-1 的台账为 0.62 秒；“OK every row has a workspace, every strict row a project; no drift”），`git fetch` 并检出，`uv sync --frozen`（新增 `python3-saml`、`xmlsec`、`lxml`），`npm ci && npm run build`，`systemctl restart launchpad-backend`，`/api/auth/status` 返回的 `version.sha` 为新提交。
