# Cindy Cloud Images：Agent 工作入口

本仓库是 Cindy 云主机的镜像配方：把干净的 Ubuntu 24.04 制作成桌面版或 Host 镜像、离线封存，并准备首次开机。面向人的说明见 [README](README.zh-CN.md) 和 [贡献指南](CONTRIBUTING.zh-CN.md)；本文件是 Agent 动手前必须遵守的规则。

## 仓库边界

- 本仓库只负责镜像配方、首次开机与激活脚本、封存和 SSH 访问闸门。
- Cindy 桌面客户端和 Cindy Host 发行包在 [makecindy/cindy](https://github.com/makecindy/cindy)；各地区镜像 ID、目录、计费、云主机注册与交付在部署服务（cindy-server）。需要那两边配合的改动，在各自仓库另发 PR，并在 PR 正文里互相链接；不要在本仓库里替它们打补丁。
- 镜像对已经交付的云主机没有影响，只作用于用新镜像创建或重装的机器。

## 安全底线

- 凭据、租户配置、私有镜像 ID、云主机上的用户数据、二进制包和磁盘镜像不得写进仓库或任何可能被 Git 跟踪的路径。制镜身份的密钥只在维护用 Mac 的钥匙串里，脚本运行时读取，不落文件、不进日志。
- 未经用户明确授权，不对云资源做任何操作：开关机、重装、执行自动化助手命令、制作/复制/删除镜像、改镜像登记都算。只读查询也只针对制镜机和本仓库相关的镜像。
- 不登录、不操作任何用户或同事的云主机。
- 封存检查只增不减：新增会落到镜像里的用户态文件、凭据或身份材料时，要同时让 `common/seal-offline-image.py` 拒绝它，并补测试。
- 首次开机的任何下载、校验或升级失败，都必须保留镜像里已经装好的版本继续启动，不能让机器变成无法使用。

## 开始工作

- 先看工作区状态，不覆盖、不回退已有改动。新工作从最新的 `origin/main` 切分支；已有任务分支或 worktree 直接复用，不嵌套创建。
- 先读实际脚本和旁边的测试，再决定实现；README 和 docs 描述的行为以代码为准，发现不一致一并修正。

## 验证

- 每次提交前运行 `make test`（需要 Bash、Make、Python 3.9+ 和 Node.js 20+）。新增 shell 脚本要加进 `Makefile` 的语法检查；新增 Python 逻辑在同目录写 `test_*.py`。测试只用临时目录，不需要也不得读取云凭据。
- 影响制作出来的镜像行为的改动（安装、首次开机、激活、封存、SSH 闸门），合并前要在一次性机器上实际制作并冷启动，镜像支持的每个版本（`cn`、`global`）各一次，按 [Cindy 交付验收清单](docs/cindy-readiness.md) 记录。做不了时在 PR 里写清楚缺了哪一步，不得写成已验证。
- 行为或制作步骤变化时，同步更新英文和中文 README（`README.md`、`README.zh-CN.md`）以及 `docs/` 里对应的说明。

## Git 与交付

- 默认 PR-first：`main` 的改动一律走 PR，按 [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) 填写。仓库规则本身不授权 commit、push 或合并；合并要用户明确同意。
- 每个提交都必须带与 author 或 committer 一致的 DCO 签名（全文见根目录 [`DCO`](DCO)）：
  - **推荐一次安装本地自动签名 Hook**：运行 `make install-dco-hook`（把 [`.githooks/prepare-commit-msg`](.githooks/prepare-commit-msg) 装入当前仓库 hooks 目录，多 worktree 共享，此后每次 `git commit` 含 Agent 提交都会自动追加 `Signed-off-by`，跳过 merge commit）；未安装时务必使用 `git commit -s`。
  - 推送前运行 `make check-dco` 自查 `origin/main..HEAD` 所有提交的签名与邮箱格式；PR 上的权威门禁是 DCO GitHub App。
  - 漏签时**追加补签提交**（remediation commit，格式见 [贡献指南](CONTRIBUTING.zh-CN.md#提交签名dco)），不要为补签改写历史。
- GitHub 仓库已开启网页提交自动 DCO 签名（`web_commit_signoff_required`）。
- 不强推 `main`。改写已推送分支的历史（含 `--force-with-lease`）需要用户针对该分支的明确同意。
- DCO 配置在 [`.github/dco.yml`](.github/dco.yml)，只有默认分支上的那份生效。
- GitHub 上的 `main-pr-first` 规则集保护 `main`：不能删除、不能强推，必须经 PR 合并，需至少 1 名 [CODEOWNERS](.github/CODEOWNERS) 批准（推送新提交后旧批准自动作废），评审讨论须全部解决，`DCO` 与 `check`（`make test`）两项检查必须通过；仓库管理员（Repository Admin）仅允许通过 PR 绕过（`pull_request` 模式，可合并自己提交的 PR，仍不能直推、强推或删除 `main`）。合并后自动删除分支。调整这些设置先问用户，并同步更新本节和贡献指南。
