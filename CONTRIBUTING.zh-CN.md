<p align="right">
  <a href="CONTRIBUTING.md">English</a> · <strong>简体中文</strong>
</p>

# 参与贡献 Cindy Cloud Images

感谢你帮助改进 Cindy 云主机的镜像。本指南说明哪些内容属于这个仓库、改动怎样验证，以及提交怎样签名。

## 哪些内容属于这里

这个仓库存放**镜像配方**：把一台干净的 Ubuntu 24.04 制作成 Cindy 桌面版或 Host 镜像、封存，并准备首次开机的脚本。

| 内容 | 所在位置 |
| --- | --- |
| 镜像配方、首次开机脚本、封存、SSH 访问闸门 | 本仓库 |
| Cindy 桌面客户端和 Cindy Host 发行包 | [makecindy/cindy](https://github.com/makecindy/cindy) |
| 各地区镜像 ID、目录、计费、云主机注册与交付 | 部署服务，不在本仓库 |

不要提交凭据、租户配置、私有镜像 ID、云主机上的用户数据、二进制包或磁盘镜像，它们留在各自的发布或部署系统里。

## 提交改动

1. 从最新的 `main` 创建分支，一个 PR 只解决一个清楚的问题。
2. 运行本地检查：

   ```sh
   make test
   ```

   需要 Bash、Make、Python 3.9+ 和 Node.js 20+。测试只用临时目录，不需要云账号凭据。GitHub Actions 会跑同一套检查。
3. 如果改动会影响制作出来的镜像的行为，例如安装脚本、首次开机或激活脚本、封存、SSH 闸门，还要在一次性机器上制作镜像，按镜像支持的每个版本（`cn` 和 `global`）各冷启动一次，步骤见 [Cindy 交付验收清单](docs/cindy-readiness.md)。在 PR 里写明实际做了哪些验证、哪些没做。
4. 按 [PR 模板](.github/PULL_REQUEST_TEMPLATE.md) 填写，请人评审前自己先看一遍完整 diff。

`main` 的改动一律走 PR：`main` 受保护，不能删除、不能强推，需经 [CODEOWNERS](.github/CODEOWNERS) 批准（推送新提交后旧批准自动作废），评审讨论须全部解决，且 `DCO` 和 `check`（`make test`）两项检查通过后才能合并。仓库管理员在 `main-pr-first` 规则集上拥有仅限 PR 的绕过权限（可合并自己提交的 PR，但直推、强推与删除 `main` 依然禁止）。

## 提交签名（DCO）

每个提交都要带 [Developer Certificate of Origin](https://developercertificate.org/) 签名（全文见根目录 [`DCO`](DCO)）。提交时用 `git commit -s`，会在末尾加上：

```text
Signed-off-by: 你的名字 <你的邮箱>
```

为避免日常提交或 AI Agent 忘记加 `-s`，推荐在本地装一次自动补签 Hook：

```sh
make install-dco-hook
```

该命令会把 [`.githooks/prepare-commit-msg`](.githooks/prepare-commit-msg) 复制进仓库 hooks 目录（多 worktree 共享、不覆盖其他已有 hook），此后每次非 merge 的 `git commit` 都会自动补上 `Signed-off-by`。本仓库也已开启 GitHub 网页提交自动签名（`web_commit_signoff_required`）。推送前可运行本地自查：

```sh
make check-dco
```

签名里的名字**和**邮箱都必须与该提交的 author（或 committer）一致。这一行是你本人的声明，表示你有权提交这份改动，不能替别人签。每个 PR 上的 **DCO 检查**会核对每个提交，merge commit 和 bot 提交豁免。

### 漏签了怎么补

**推荐：追加一个补签提交（remediation commit）**，不用改写历史。推一个后续提交，正文里原样包含下面这行，其中 sha 是被补签提交的完整 40 位 sha。补签提交本身也要带签名。

```sh
git commit --allow-empty -s -m "chore: add DCO sign-off for <短 sha>" \
  -m "I, 你的名字 <你的邮箱>, hereby add my Signed-off-by to this commit: <40 位完整 sha>"
```

两个提交的 author，以及这行里的名字和邮箱，必须完全一致。替别人的提交补签用：

```text
On behalf of 原作者 <原作者邮箱>, I, 你的名字 <你的邮箱>, hereby add my Signed-off-by to this commit: <40 位完整 sha>
```

一个补签提交里可以写多行，每行补一个提交。

**改写历史**（只差最后一个提交用 `git commit --amend -s --no-edit`，多个用 `git rebase --signoff <base>`，再 `git push --force-with-lease`）只适用于没有其他人基于它工作的分支，而且会让已有的评审意见全部过时。PR 进入评审后，优先用补签提交。

## 安全问题

不要在公开的 issue 或 PR 里披露漏洞、凭据或可直接利用的细节，请按 [Cindy 安全政策](https://github.com/makecindy/cindy/blob/main/SECURITY.md) 私下报告。

## 许可

本仓库采用 [Apache-2.0](LICENSE) 许可证。按照其第 5 条，你有意提交的贡献默认按同样的条款授权，无需另签 CLA。[README](README.zh-CN.md) 里列出的品牌素材不在这项授权范围内。
