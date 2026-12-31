# 自动化镜像构建工作流（运维配置指南）

本仓库提供完整的定时与按需自动化制镜能力，自动从官方发布地址拉取最新的国内版（`cn`）与国际版（`global`）桌面包和 Host 包，在腾讯云 Lighthouse 与 AWS Lightsail 上完成制作、自封存并产出私有镜像/快照：

- **GitHub Actions 工作流**：[`.github/workflows/build-images.yml`](../.github/workflows/build-images.yml)（每日 `02:00 UTC` / 北京时间 `10:00` 定时检查，支持手动触发、`dry_run` 与 `force` 重建）
- **编排入口**：[`automation/build_images.py`](../automation/build_images.py)（既可由 GitHub Actions 调用，也可由运维机 `systemd timer` / `cron` 直接定时运行）
- **机内制备脚本**：[`automation/prepare_builder.py`](../automation/prepare_builder.py)（在干净 Ubuntu 24.04 制镜机内执行，下载校验双区官方包并布置 `common/seal-on-next-boot.py`）

## 架构与安全边界

```mermaid
flowchart LR
  cdn["官方发布地址<br>hotfix.cindy.com.cn<br>hotfix.cindy.app"] --> runner["运维运行机 / Self-Hosted Runner<br>持有云 API 密钥，运行 automation/build_images.py"]
  runner -->|"ResetInstance + TAT RunCommand<br>+ RebootInstances + CreateBlueprint"| tencent["腾讯云 Lighthouse 制镜机<br>构建 → 下次开机自封存关机 → 打镜像"]
  runner -->|"临时实例 + 一次性 SSH 密钥<br>+ RebootInstance + CreateInstanceSnapshot"| aws["AWS Lightsail 临时制镜机<br>构建 → 下次开机自封存关机 → 打快照 → 自动销毁"]
```

- **密钥只放在运维运行机，绝不进入仓库或目标镜像**：被制镜的 Ubuntu 机器每次都会重置为干净系统并在封存后关机，云 API 密钥只配置在运行工作流的运维控机（Self-Hosted Runner 或独立调度机）上。
- **公开仓库安全防护**：`.github/workflows/build-images.yml` 只允许 `schedule` 与 `workflow_dispatch` 触发，**不监听 `pull_request`**，配合仓库的 `main-pr-first` 保护规则，确保外部 PR 代码不会被 self-hosted runner 执行。
- **幂等跳过**：脚本把 `(runtime, arch, cn 版本与摘要, global 版本与摘要, 配方摘要)` 计算为 8 位指纹（`fp`）并编入镜像/快照名称（如 `cindy-host-cn-global-0.1.160-261211-a1b2c3d4`，长度严格 `<= 60` 字符，同时满足腾讯云、Lightsail 和交付服务的命名解析规则）。配方摘要覆盖 `common/`、对应的 `host/` 或 `desktop/` 和 `automation/prepare_builder.py`（不含测试、文档和已交付 Host 的更新程序），所以 Cindy 没发新版、只改了配方时也会重新打包。当新加坡构建区已存在相同指纹的可用镜像/快照时自动跳过；如需拉取 Ubuntu/Chrome 更新后重打，触发时勾选 `force`（或加 `--force`）。
- **开机测试通过后自动上线**：每个新镜像都会真正开机测试，国内版和国际版各一次。通过后复制到腾讯云各开放地区，最后打上「测试通过」标记；cindy-server 只会自动上线带标记的镜像。测试失败的镜像留在构建区，不复制、不打标记、不上线，任务以失败结束，下次运行会重新测试。详见[开机测试与自动上线](#开机测试与自动上线)。

---

## 运维需要配置的密钥与变量

运行机默认自动加载 `/etc/cindy-image-builder/credentials.env`（也可通过环境变量、`CINDY_BUILDER_ENV_FILE`、`--env-file`、本机 `~/.aws/credentials` / IAM 角色或 macOS 钥匙串提供）。

> 权限要求：`/etc/cindy-image-builder/credentials.env` 必须设为 `chmod 600`，属主为运行 runner 或定时任务的专用系统用户，禁止提交到任何 Git 仓库。

### 1. 腾讯云 Lighthouse 所需密钥与参数

| 变量名 | 必填 | 说明 |
| --- | --- | --- |
| `TENCENTCLOUD_SECRET_ID` | 是（启用腾讯云时） | 腾讯云制镜子用户 `cindy-image-builder` 的 API SecretId（macOS 维护机也可继续从钥匙串 `cindy-tencent-image-builder` 读取） |
| `TENCENTCLOUD_SECRET_KEY` | 是（启用腾讯云时） | 对应的 API SecretKey |
| `TENCENTCLOUD_TOKEN` | 否 | 仅使用临时 STS 凭据时填写 |
| `TENCENT_BUILDER_INSTANCE_ID` | 是（启用腾讯云时） | 专用制镜机实例 ID（如 `lhins-xxxxxxxx`）。脚本会校验并拒绝操作任何带 `DesktopEntitlement` / `CindyOrder` 标签或用户主机命名的实例 |
| `TENCENT_BUILDER_REGION` | 否 | 构建区，默认 `ap-singapore` |
| `TENCENT_BASE_BLUEPRINT_ID` | 否 | 重装用的干净 Ubuntu 24.04 系统镜像 ID；留空时自动从 `PURE_OS` 列表中匹配 Ubuntu 24.04 |
| `TENCENT_COPY_REGIONS` | 否 | 逗号分隔的跨区同步目标地域；留空时为 cindy-server 开放的其余 9 个地区，填 `none` 不同步。同步只在打标记之前做一次：腾讯云同步期间源镜像不是正常状态，已上线的镜像不能再同步，缺少的地区只写进构建报告 |

**腾讯云 CAM 子用户最小权限（策略 `CindyImageBuilder`）**：
- 实例（限定仅允许操作上述制镜机实例）：`lighthouse:DescribeInstances`、`lighthouse:ResetInstance`、`lighthouse:RebootInstances`
- 镜像：`lighthouse:DescribeBlueprints`（含各目标地区）、`lighthouse:CreateBlueprint`、`lighthouse:SyncBlueprint`、`lighthouse:ModifyBlueprintAttribute`（写入「测试通过」标记）
- 自动化助手 TAT（限定仅允许操作上述制镜机实例）：`tat:RunCommand`、`tat:DescribeInvocationTasks`
- 禁止授予购买/销毁实例、操作其他实例或修改用户主机的权限。

### 2. AWS Lightsail 所需密钥与参数

AWS 凭据支持三种配置方式（按以下优先级生效）：
1. **推荐（本机已安装 AWS CLI）**：运行机在 AWS 上绑定 IAM Role，或执行 `aws configure` 写入 `~/.aws/credentials`（可配合 `AWS_PROFILE`）。
2. **环境变量 / `credentials.env`**：未配置 AWS CLI Profile 时，直接读取下表环境变量（即使未安装 AWS CLI，脚本也会用内置 SigV4 直接调用 Lightsail API）。

| 变量名 | 必填 | 说明 |
| --- | --- | --- |
| `AWS_ACCESS_KEY_ID` | 视认证方式而定 | 专用 IAM 用户 `CindyImageBuilder` 的 Access Key ID（使用 IAM Role 或 `~/.aws/credentials` 时无需设置） |
| `AWS_SECRET_ACCESS_KEY` | 视认证方式而定 | 对应的 Secret Access Key |
| `AWS_SESSION_TOKEN` | 否 | 仅使用临时 STS 凭据时填写 |
| `AWS_PROFILE` | 否 | 使用 `~/.aws/credentials` 多 profile 时指定 |
| `AWS_BUILDER_REGION` | 否 | 构建区，默认 `ap-southeast-1` |
| `AWS_BUILDER_AZ` | 否 | 可用区，默认 `<AWS_BUILDER_REGION>a`（如 `ap-southeast-1a`） |
| `AWS_HOST_BUNDLE_ID` | 否 | Host 制镜机最小套餐，默认 `small_3_0`（2 GB / 60 GB SSD） |
| `AWS_DESKTOP_BUNDLE_ID` | 否 | 桌面制镜机最小套餐，默认 `medium_3_0`（4 GB / 80 GB SSD） |
| `AWS_COPY_REGIONS` | 否 | 可选，逗号分隔的跨区复制目标地域；默认留空不自动复制。设置后，即使新加坡快照已是最新，每次运行也会补齐缺失地区的复制 |

**AWS IAM 最小权限策略参考**（仅允许在指定构建区创建/操作带 `Project=CindyImageBuilder` 标签的临时制镜机，显式拒绝接触用户云主机）：

- `TagResource` 限构建区（如 `ap-southeast-1`）内的 `Instance/*`，仅允许写入 `Project=CindyImageBuilder` 与 `["Project", "CindyBuilderRuntime"]` 标签键，并通过 `DenyTaggingExistingCindyInstances` 与 `DenyEntitledUserInstances` 显式拒绝改写任何已带 `Project=Cindy` 或 `DesktopEntitlement` 标签的实例（AWS `lightsail:CreateInstances` 会在带入待创建标签的情况下校验 `TagResource` 且不传递 `aws:CalledViaLast`，因此不能用 `aws:CalledViaLast` 或 `Null: aws:ResourceTag/Project=false`）。
- **账号隔离边界**：由于 AWS `lightsail:CreateInstances` 会在无 `aws:CalledViaLast` 的情况下校验 `lightsail:TagResource`，若同一 AWS 账号和构建区里存在**未打 `Project=Cindy` / `DesktopEntitlement` 标签的其它 Lightsail 实例**，该制镜身份理论上仍能为其补打 `Project=CindyImageBuilder` 标签。生产环境建议将 `CindyImageBuilder` 放在**独立 AWS 账号**，或确保同一账号的构建区内不存在其它无关的未标记 Lightsail 实例。
- `GetInstanceAccessDetails` 用来从 Lightsail 读取临时制镜机的 SSH 主机公钥，脚本只连接公钥对得上的机器；同一个返回里的临时登录凭据不使用、不落盘。
- 按本文旧版本建过策略的，要按下面替换 `CreateTaggedBuilderInstance`，新增或更新 `TagBuilderOnCreation`（不带 `aws:CalledViaLast`），并将旧的 `DenyTaggingExistingProjectInstances` 整条替换为下面的 `DenyTaggingExistingCindyInstances`（不要保留旧拒绝语句，否则仍会阻止 `CreateInstances`）；尚无旧拒绝语句的则新增该语句。同时在 `OperateAndSnapshotTaggedBuilderInstance` 中加上 `lightsail:GetInstanceAccessDetails`。

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "ReadLightsailSnapshotsAndInstances",
      "Effect": "Allow",
      "Action": [
        "lightsail:GetInstance",
        "lightsail:GetInstanceState",
        "lightsail:GetInstanceSnapshot",
        "lightsail:GetInstanceSnapshots"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ManageEphemeralBuilderKeyPairs",
      "Effect": "Allow",
      "Action": [
        "lightsail:ImportKeyPair",
        "lightsail:DeleteKeyPair"
      ],
      "Resource": "*"
    },
    {
      "Sid": "CreateTaggedBuilderInstance",
      "Effect": "Allow",
      "Action": "lightsail:CreateInstances",
      "Resource": "*",
      "Condition": {
        "StringEquals": {
          "aws:RequestedRegion": "ap-southeast-1",
          "aws:RequestTag/Project": "CindyImageBuilder"
        },
        "ForAllValues:StringEquals": {
          "aws:TagKeys": ["Project", "CindyBuilderRuntime"]
        }
      }
    },
    {
      "Sid": "TagBuilderOnCreation",
      "Effect": "Allow",
      "Action": "lightsail:TagResource",
      "Resource": "arn:aws:lightsail:ap-southeast-1:<账号ID>:Instance/*",
      "Condition": {
        "StringEquals": {
          "aws:RequestTag/Project": "CindyImageBuilder"
        },
        "ForAllValues:StringEquals": {
          "aws:TagKeys": ["Project", "CindyBuilderRuntime"]
        }
      }
    },
    {
      "Sid": "OperateAndSnapshotTaggedBuilderInstance",
      "Effect": "Allow",
      "Action": [
        "lightsail:GetInstanceAccessDetails",
        "lightsail:RebootInstance",
        "lightsail:DeleteInstance",
        "lightsail:CreateInstanceSnapshot"
      ],
      "Resource": "arn:aws:lightsail:ap-southeast-1:<账号ID>:Instance/*",
      "Condition": {
        "StringEquals": {
          "aws:ResourceTag/Project": "CindyImageBuilder"
        }
      }
    },
    {
      "Sid": "StartTaggedBootTestInstance",
      "Effect": "Allow",
      "Action": "lightsail:CreateInstancesFromSnapshot",
      "Resource": "*",
      "Condition": {
        "StringEquals": {
          "aws:RequestedRegion": "ap-southeast-1",
          "aws:RequestTag/Project": "CindyImageBuilder"
        },
        "ForAllValues:StringEquals": {
          "aws:TagKeys": ["Project", "CindyBuilderRuntime"]
        }
      }
    },
    {
      "Sid": "MarkTestedSnapshots",
      "Effect": "Allow",
      "Action": "lightsail:TagResource",
      "Resource": "arn:aws:lightsail:ap-southeast-1:<账号ID>:InstanceSnapshot/*",
      "Condition": {
        "ForAllValues:StringEquals": {
          "aws:TagKeys": ["CindyBootTest"]
        },
        "Null": {
          "aws:TagKeys": "false"
        }
      }
    },
    {
      "Sid": "CopyBuilderSnapshots",
      "Effect": "Allow",
      "Action": [
        "lightsail:CopySnapshot"
      ],
      "Resource": "*"
    },
    {
      "Sid": "DenyTaggingExistingCindyInstances",
      "Effect": "Deny",
      "Action": "lightsail:TagResource",
      "Resource": "*",
      "Condition": {
        "StringEquals": {
          "aws:ResourceTag/Project": "Cindy"
        }
      }
    },
    {
      "Sid": "DenyEntitledUserInstances",
      "Effect": "Deny",
      "Action": "lightsail:*",
      "Resource": "*",
      "Condition": {
        "Null": {
          "aws:ResourceTag/DesktopEntitlement": "false"
        }
      }
    }
  ]
}
```

### 3. 运行机配置文件示例

在运维运行机创建 `/etc/cindy-image-builder/credentials.env`（仅填需要启用的云）：

```sh
sudo install -d -m 700 -o cindy-builder -g cindy-builder /etc/cindy-image-builder
sudo install -m 600 -o cindy-builder -g cindy-builder /dev/null /etc/cindy-image-builder/credentials.env
```

写入内容模板（替换占位符为实际值）：

```dotenv
# 腾讯云 Lighthouse（如启用 tencent）
TENCENTCLOUD_SECRET_ID=REPLACE_WITH_SECRET_ID
TENCENTCLOUD_SECRET_KEY=REPLACE_WITH_SECRET_KEY
TENCENT_BUILDER_INSTANCE_ID=lhins-xxxxxxxx
TENCENT_BUILDER_REGION=ap-singapore

# AWS Lightsail（如未使用 IAM Role 或 ~/.aws/credentials）
AWS_ACCESS_KEY_ID=REPLACE_WITH_ACCESS_KEY_ID
AWS_SECRET_ACCESS_KEY=REPLACE_WITH_SECRET_ACCESS_KEY
AWS_BUILDER_REGION=ap-southeast-1
```

运行机前置软件：Python 3.9+；启用 AWS 构建时还需本机有 OpenSSH 客户端（`ssh`、`ssh-keygen`，用于向临时制镜机推送当前检出的配方并读取日志），以及可选的 AWS CLI v2。

---

## 接入方式

### 方式一：GitHub Actions Self-Hosted Runner（推荐）

1. 在上述已配置好密钥的运维运行机上，按 GitHub 仓库 `Settings -> Actions -> Runners -> New self-hosted runner` 安装 runner，并添加自定义标签 `cindy-image-builder`（以 `cindy-builder` 用户作为 systemd 服务常驻）。
2. 如需修改 runner 标签或非敏感构建地域，可在仓库 `Settings -> Secrets and variables -> Actions -> Variables` 中按需设置（均非必填）：
   - `IMAGE_BUILDER_RUNNER`：JSON 数组，默认 `["self-hosted", "cindy-image-builder"]`
   - `TENCENT_BUILDER_REGION`、`AWS_BUILDER_REGION`、`AWS_BUILDER_AZ`
   - `TENCENT_COPY_REGIONS`、`AWS_COPY_REGIONS`
3. 首次验证：打开 `Actions -> Build Cloud Images -> Run workflow`，选择 `dry_run: true` 运行一次，确认 Step Summary 正确列出最新双区版本、云端现有镜像检测结果且无鉴权错误。
4. 之后每天北京时间 10:00 会自动检查官方发布地址：有新版本即自动打镜像/快照，无变化则跳过并输出摘要报告（附 30 天保留的 JSON/Markdown 构建报告 Artifact）。

### 方式二：运维机 `systemd timer` / `cron` 直接调度

如果不想接入 GitHub Actions Runner，可以直接在运维机检出本仓库并用 `systemd timer` 定时执行：

```sh
# 仅检查官方双区最新清单（不访问任何云 API）
python3 automation/build_images.py --check-only

# 试跑（检查清单 + 云端现有镜像，不重置/创建任何实例）
python3 automation/build_images.py --provider both --runtime both --dry-run

# 实际构建（自动加载 /etc/cindy-image-builder/credentials.env）
python3 automation/build_images.py --provider both --runtime both \
  --summary-json /var/log/cindy-image-builder/latest.json \
  --summary-markdown /var/log/cindy-image-builder/latest.md
```

示例 `systemd` 单元（`/etc/systemd/system/cindy-image-builder.service` 与 `.timer`）：

```ini
[Unit]
Description=Build updated Cindy cloud images from official releases
After=network-online.target

[Service]
Type=oneshot
User=cindy-builder
WorkingDirectory=/opt/cindy-cloud-images
ExecStartPre=/usr/bin/git pull --ff-only origin main
ExecStart=/usr/bin/python3 /opt/cindy-cloud-images/automation/build_images.py --provider both --runtime both --summary-json /var/log/cindy-image-builder/latest.json --summary-markdown /var/log/cindy-image-builder/latest.md
```

```ini
[Unit]
Description=Daily Cindy cloud image build check

[Timer]
OnCalendar=*-*-* 02:00:00 UTC
Persistent=true

[Install]
WantedBy=timers.target
```

---

## 腾讯云命令的下发与报错

制镜和开机测试都经自动化助手（TAT）在制镜机上执行命令，脚本处理了它的两个限制：

- **命令没送达会重发**：制镜机刚重装完时，TAT 可能已经接受命令，却没能送到机器上（状态 `DELIVER_FAILED`，退出码仍为 `0`）。命令确定没有开始执行时，脚本会在 5 分钟内重发；可能执行过的命令不会重发。
- **报错取输出的末尾**：TAT 只保留命令输出的前 24 KB。脚本把完整输出写到制镜机的 `/run/cindy-tat/output.log`，去掉 APT 逐个软件包的进度行后回传最后 20 KB，失败时写进日志和 `latest.json`。`/run` 在内存里，不会进镜像；制镜机重启或重装后，这份完整日志就没有了。

---

## 开机测试与自动上线

打包成功只说明配方跑完了。镜像上线前，脚本用它真正开一台机器，国内版和国际版各开一次，以 root 运行 [`automation/boot_test.py`](../automation/boot_test.py) 里的检查：

| 检查 | Host | 桌面 |
| --- | --- | --- |
| 能识别交付写入的区域 | ✓ | ✓ |
| 机器状态采集程序在运行，并能取到 CPU、内存、磁盘数据 | ✓ | ✓ |
| Cindy | 该区域的 Host 不登录也能启动并正常应答，密钥环能打开 | 激活并装完首次更新后，同一个 Cindy 主进程和桌面会话连续运行 1 分钟；发行包带自动拉起脚本时，强行结束 Cindy 后 5 分钟内要自己回来，并连续运行 1 分钟 |
| 自带浏览器 | Chromium 在沙箱里渲染页面 | — |

刚从镜像开出的机器，磁盘内容要到第一次读取时才逐块取回，头几次读取很慢。Host 的 Chromium 检查因此最多试 10 次，Host 启动也留了更长的时间；一直不通过才算失败。

**测不到的**：制镜身份没有订单和开通凭证，所以不包含登录 Cindy、注册设备和向交付服务上报。这些按 [Cindy 交付验收清单](cindy-readiness.md)在正式开出的机器上检查。

- **腾讯云**：用新镜像重装专用制镜机，经自动化助手运行检查，不另外买机器。
- **AWS**：封存后的镜像不能 SSH 登录，所以用快照开一台临时机器，把检查作为 user data 运行，全部通过才关机，脚本等到它关机即判定通过。没通过或卡住时，机器停掉 SSH 服务，改在 22 端口给出检查输出的最后一段；脚本读到后立即判失败，把原因写进日志，最后删除机器。既没关机也没给出原因的，到时限判失败。

通过后打上标记，cindy-server 据此识别：腾讯云镜像描述的第一个词为 `tested`，AWS 快照带标签 `CindyBootTest=passed`。**不要手工给没测过的镜像加这个标记。**

之后由 cindy-server 完成：正式服的交付 Worker 在新加坡找到最新的带标记镜像，预检通过后设为当前镜像，再带到其他地区（腾讯云使用已同步好的同名镜像，AWS 由交付 Worker 复制快照）。

- **暂停和回滚**：在 Platform「云主机镜像」页切回旧镜像，自动上线随即暂停，直到有人在该页恢复。
- **合并即上线**：合入 `main` 的配方改动，会在下一次构建并测试通过后进入正式服的新机器。
- **旧镜像不会自动删除**：腾讯云每个地区有 5 个免费镜像额度，超出按小时计费。清理前先确认没有订单在用，见[制镜机维护](builder-maintenance.md)。
- 只想出图、不上线时加 `--skip-boot-test`，镜像不会带标记。
