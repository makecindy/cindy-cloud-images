<p align="center">
  <a href="https://cindy.app"><img src=".github/assets/hero-zh.webp" width="100%" alt="CINDY Cloud Images — 开箱即用的 Cindy 操作系统环境。面向 Cindy 云电脑的 Ubuntu 24.04 镜像配方。"></a>
</p>

<p align="center">
  <a href="README.md">English</a> · <strong>简体中文</strong>
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue.svg" alt="许可证" /></a>
  <a href="https://github.com/makecindy/cindy-cloud-images/actions/workflows/check.yml"><img src="https://github.com/makecindy/cindy-cloud-images/actions/workflows/check.yml/badge.svg" alt="镜像配方检查" /></a>
  <img src="https://img.shields.io/badge/Ubuntu-24.04-E95420.svg?logo=ubuntu&logoColor=white" alt="Ubuntu 24.04" />
  <img src="https://img.shields.io/badge/arch-x64%20%7C%20arm64-555.svg" alt="x64 和 arm64" />
</p>

<p align="center">
  <a href="https://github.com/makecindy/cindy">Cindy</a> &nbsp;·&nbsp; <a href="https://cindy.app">官网</a> &nbsp;·&nbsp; <a href="docs/cindy-readiness.md">交付验收清单</a> &nbsp;·&nbsp; <a href="docs/builder-maintenance.md">制镜机维护</a>
</p>

# Cindy Cloud Images

**开箱即用的 Cindy 操作系统环境。** 这里是 Cindy 云电脑背后的 Ubuntu 24.04 镜像配方。用它做出来的机器，开机时 [Cindy](https://github.com/makecindy/cindy) 已经装好并在运行，机主从自己的 Cindy 账号里就能直接给它派任务。

| 镜像 | 运行什么 | 在哪里定制 |
| --- | --- | --- |
| **桌面** | Cindy 加 XFCE 桌面，带认证的 X11 显示，默认浏览器是 Chrome，另有 Firefox | [桌面安装脚本和首次开机设置](desktop/install-desktop.sh) |
| **Host** | 以 systemd 用户服务运行的 Cindy Host，每台机器有独立的凭据库 | [Host 安装脚本](host/prepare-host-image.py)和[密钥环设置](host/host-keyring.sh) |

## 镜像里有什么

| | 桌面镜像 | Host 镜像 |
| --- | --- | --- |
| **开机自启** | XFCE 开机启动 Cindy | systemd 用户服务先完成注册，再启动 Cindy Host |
| **一台 Cindy 能操作的电脑** | 独立的 X11 会话，带 XTest 输入、剪贴板工具、AT-SPI 和用户 D-Bus | 终端和后台任务 |
| **浏览器** | Chrome Stable 处理网页链接，Firefox 可选 | 由具体任务按需安装 |
| **文件与开发** | Thunar、Mousepad、PDF 查看器、压缩包管理、Git、ripgrep、rsync、curl、jq | 随 Host 发行包提供 Node 运行时 |
| **语言与显示** | 十种界面语言，中日韩字体和 emoji 字体，1600 × 1000 或 1920 × 1080 | 随 Ubuntu 基础环境 |
| **区域** | 同一镜像服务国内和国际机器，启动交付指定区域的 Cindy，首次登录成功后删除另一个区域的发行包 | 同左 |
| **Cindy 更新** | 首次开机装上最新正式版，之后空闲时自动安装更新 | 默认用内置版，保留数据重装时先检查兼容性 |
| **机器状态** | 每分钟向交付服务上报 CPU、内存和磁盘，Cindy 停止运行或磁盘写满时照常上报（[见下文](#机器状态上报)） | 同左 |
| **外观** | Cindy Whisper 壁纸、深色窗口，底栏固定 Cindy、Chrome、文件和终端 | — |

每台机器都有自己的身份。封存镜像时会清除制镜机身份、SSH 主机密钥和 cloud-init 状态，镜像里还留着注册文件、密钥环状态或浏览器配置时拒绝封存。SSH 只接受机主设备的公钥，由机器上的 Cindy 维护，也不认任何用户证书颁发机构签发的证书（比如 Lightsail 网页 SSH 用的那个）。两套配方都会禁用 `ubuntu` 的系统密码登录（`usermod -p '*' ubuntu`，保留 SSH 公钥登录和免密 sudo）并默认开启 `ufw` 防火墙（默认拒绝所有入站、放行出站、仅放行 TCP 22），用户在机内启动的服务默认不对外暴露，需要对外开放端口时可自行用 `ufw` 放行；封存时会校验这两项基线。

## 机器状态上报

两套配方都会安装 `cindy-cloud-metrics.service`（[`common/cloud_metrics.py`](common/cloud_metrics.py)）。这是一个以 root 运行、和 Cindy 互相独立的系统服务，让机主和所在组织看到机器的运行状况，也便于排查 Cindy 为什么停了。它每分钟采样一次：CPU（繁忙、等待磁盘和被宿主机占用的比例）、内存和交换区、根文件系统的空间和 inode、负载、开机时长，以及 Cindy 的进程是否在运行、占了多少内存。采样只读 `/proc` 和文件系统计数，样本先存在内存里（连不上交付服务时最多保留三小时），再通过 HTTPS 发出，所以磁盘写满也不影响它工作。服务以低优先级运行，最多占用 10% 的 CPU 和 64 MiB 内存。

交付服务开通机器或更新 Host 时写入 `/etc/cindy-cloud/metrics.json`（`endpoint`、`requestId`、`identity`）。在此之前服务只等待，所以制镜机和没有交付的镜像不会上报。每次上报都用交付服务认得的 Ed25519 密钥签名：腾讯云 Lighthouse（`instance-key`）用开机引导生成的 `/etc/cindy-cloud/instance-key.pem`；AWS Lightsail（`aws-iid`）没有这把密钥，由服务在 `/var/lib/cindy-cloud-metrics`（仅 root 可读）生成一次，交付服务要求时（HTTP 428）用 AWS 签名的实例身份文档绑定。签名内容依次是 `cindy-metrics-v1`、类型（`metrics` 或 `key`）、订单、时间戳和请求体的 SHA-256，每项一行。运行 `sudo /usr/local/lib/cindy-cloud-metrics/agent sample` 可打印一次样本。

## 从干净的 Ubuntu 到开箱即用

```mermaid
flowchart LR
  base["干净的 Ubuntu 24.04"] --> recipe["运行桌面<br>或 Host 配方"]
  recipe --> seal["关机后<br>离线封存"]
  seal --> verify["用一次性克隆机<br>验收"]
  verify --> publish["发布镜像"]
  publish --> boot["新机器<br>首次开机"]
  boot --> ready["机主从自己的<br>Cindy 连上"]
```

两套配方都以干净的 Ubuntu 镜像为起点，要求系统里有 `ubuntu` 用户和 systemd。每个镜像同时带有国内版（`cn`）和国际版（`global`）**两个**可信的 Cindy Linux 发行包，它们要支持云端注册，并与目标机器的架构和服务环境一致。每个发行包的 SHA-256 摘要取自各自已批准的发布记录。本仓库只包含构建说明和测试；镜像 ID、计费和一次性的机器注册由交付服务负责，交付服务还告诉每台机器它属于哪个区域。

## 区域文件

同一个镜像同时服务国内和国际交付。交付服务按机器决定区域：桌面版在激活之前、Host 在启用服务之前写入 `/etc/cindy-cloud/region`：

| | |
| --- | --- |
| 路径 | `/etc/cindy-cloud/region`，普通文件（不能是符号链接），所在目录也不能是链接 |
| 属主与权限 | `root:root`，`0444` |
| 内容 | 只能是 `cn` 或 `global`，后面可以跟一个换行。交付服务为非国内机器执行 `(umask 222;printf global>/etc/cindy-cloud/region)` |
| 文件不存在 | 按 `cn` 处理，不写这个文件的国内交付照常可用 |
| 其他任何情况 | 不启动 Cindy，并输出说明原因的信息；绝不改用另一个区域 |

两种镜像用同一个读取脚本 [`common/region.sh`](common/region.sh)，安装为 `/usr/local/lib/cindy-cloud/region`。这个文件只能来自交付；镜像里有它时拒绝封存。

### 删除没选中的区域

一台机器只会运行交付指定区域的 Cindy。为了给用户省磁盘，Cindy 在这台机器上第一次登录成功后，会删掉另一个区域的发行包：桌面版是 `~ubuntu/.local/opt/cindy-<另一个区域>`，Host 是 `/opt/cindy-cloud-host/<摘要>`。

- **时机。** `cindy-cloud-remove-unselected.timer` 在开机 2 分钟后运行，之后每 2 分钟一次，对应的服务以 root 运行 `/usr/local/lib/cindy-cloud/remove-unselected`（[`common/remove-unselected.py`](common/remove-unselected.py)）。Cindy 的登录标记以这台机器的注册请求命名，path 单元监视不到，所以用定时器。
- **只在登录成功后。** 只有区域文件有效、指定区域的发行包还在、并且 Cindy 已写入登录标记时才删。标记是 `~ubuntu/.local/state/cindy-cloud/<requestId>/signed-in`，内容是 `/etc/cindy-cloud/enrollment.json` 里的 `membershipId`。在此之前，或区域文件无效时，两套都保留，交付仍可改正区域。
- **只删另一套。** 只删另一个区域的发行包目录，不跟随链接：桌面版以 `ubuntu` 用户删除，Host 以 root 删除。保留的发行包、`~/.config/Cindy*` 和其他用户数据一律不碰。
- **不碍事。** 这两个单元与 Cindy 的单元互不依赖，服务总是以成功退出。删除失败只记进日志（`journalctl -u cindy-cloud-remove-unselected`），下一次运行再试。删完后写入 `/var/lib/cindy-cloud/unselected-removed` 并停止，之后开机什么都不做。

封存时要求镜像为它的两个发行包装好这一步，并删除 `unselected-removed`，让每台克隆机都保留两套，直到它自己第一次登录成功。

共用的包月制镜机、续费检查和各地区镜像发布，见[制镜机维护](docs/builder-maintenance.md)。

## 制作桌面镜像

以下命令在**干净的 Ubuntu 24.04 构建机**上运行。把 `CN_DEB` 和 `GLOBAL_DEB` 设为两个区域的官方 `.deb`，`CN_SHA256` 和 `GLOBAL_SHA256` 设为它们已批准的摘要。制镜会修改 SSH 配置并安装系统包，请通过带外通道管理构建机。

```sh
sudo bash desktop/install-desktop.sh --prepare-image "$CN_SHA256" "$GLOBAL_SHA256" "$CN_DEB" "$GLOBAL_DEB"
```

不给两个安装包路径时，脚本从各区域的 CDN（`hotfix.cindy.com.cn` 和 `hotfix.cindy.app` 的 `manifest-linux-<arch>.json`）下载当前正式版，摘要与给定值不符时拒绝继续。每个安装包都先核对摘要和包内的构建身份，再**以 `ubuntu` 用户**用该发行包自带的 `install-user.sh` 装进 `~ubuntu/.local/opt/cindy-cn` 和 `~ubuntu/.local/opt/cindy-global`。这是 Cindy 的用户级安装布局，自己更新、不需要 `pkexec`；镜像不再安装 Cindy 系统包。安装包声明的依赖库从 APT 安装；一条 AppArmor 规则允许这两个目录下的 Cindy 创建 Electron 沙箱在 Ubuntu 24.04 上需要的用户命名空间。

用户安装脚本不接受开发版（`cindydev`）。`--prepare-dev-image DEV_SHA256 DEV_DEB` 为开发版保留原来的单个系统包流程，包括其更新程序需要的 `pkexec` 和 polkit 规则；这样的镜像忽略区域文件，首次开机也不更新。

安装脚本会准备 XFCE、凭据库、Ubuntu 桌面语言包（`en-US`、`zh-CN`、`zh-TW`、`ja-JP`、`ko-KR`、`de-DE`、`fr-FR`、`es-ES`、`pt-BR`、`pt-PT`）和 Cindy 的自启动项。它从 Google 的签名 APT 源安装 Google Chrome Stable，并设为网页链接的系统默认程序。Firefox 仍然可用，另外还有文本编辑器、PDF 查看器、压缩包管理和基础命令行工具。安装完成后关闭构建机，把系统盘挂载到另一台 Linux 机器上。

每台交付出去的机器上：

- **激活。** 交付引导程序先写入区域文件，再调用 `/usr/local/lib/cindy-cloud-desktop/activate`，传入语言、分辨率和时区，例如 `en-US 1920x1080 America/Los_Angeles`，离线写入会话默认值和 `/etc/default/locale`。
- **区域。** 激活时选中交付指定区域的安装，为它注册菜单项和 `cindy://` 链接，并让 XFCE 自启动项和底栏启动器指向它。另一个安装永远不会启动，Cindy 第一次登录成功后删除（[见上文](#删除没选中的区域)）。区域文件无效时既不启动 Cindy 也不启动桌面会话，以状态 1 退出；改正区域文件后再次激活，仍会运行首次开机更新。
- **无人值守更新。** 激活时还会打开 Cindy 的「空闲时安装更新」，用户已经自己选过的不改（`cn` 写在 `~/.config/Cindy`，`global` 写在 `~/.config/CindyGlobal`）。用户级安装更新时不弹密码框。
- **首次启动不提问。** Cindy 连上设备之前没有人能进入云桌面，启动时弹出对话框就会一直停在那里。激活时会写入默认的 Claude Code 和 Codex 目录（同一目录下的 `managed-engine-root.json`），已经选过的不改；机主之后可以在 Cindy 设置里更换。
- **保持 Cindy 运行。** 会话只打开一次 Cindy，而云桌面上没有人能再去把它打开。因此每次会话都会用已安装的版本（`resources/linux/cloud-keepalive.sh`）装好用户服务 `cindy-keepalive.service`：每分钟检查一次，Cindy 停了就重新启动；新版一直起不来、且还没打开过数据库时，退回上一版。不带这个脚本的旧版本照原样运行。Cindy 自己也会安装这个服务，所以旧镜像开出的机器同样适用。运行 `systemctl --user disable --now cindy-keepalive.service` 可以永久关闭。
- **首次开机。** 选好区域后，激活启动 `cindy-cloud-desktop-update.service`：在桌面会话启动 Cindy 之前，从该区域的 CDN 取得该区域的最新正式版，先用 APT 装好新包声明的依赖库，再交给选中安装的 `install-user.sh` 安装。已是最新时不安装任何东西；下载、依赖库或任何一项校验失败时保留镜像里的版本。
- **会话。** 桌面会话使用该用户的 systemd 会话总线。启动 XFCE 前会确认默认钥匙环已解锁。每次检查失败只记录错误类别。每次重试前先结束该用户正在运行的钥匙环进程，因为 `--unlock` 只会另起一个进程，不会解锁已在总线上应答的那个。四次尝试都失败时，桌面服务以状态码 78 停止。还原登录钥匙环时须保留原来的解锁文件。

请在仓库检出目录里运行安装脚本，它要读取 [XFCE 默认配置和壁纸](desktop/appearance/README.md)。新建的桌面配置默认使用 Cindy Whisper 壁纸、深色窗口，底栏固定 Cindy、Chrome、文件和终端。用户可以在 XFCE 设置里自行调整外观。

## 制作 Host 镜像

在干净的 Ubuntu 24.04 构建机上运行 `sudo sh host/install-host-dependencies.sh`，安装密钥环、AppArmor、Python 3 和 Chromium 运行库。关闭构建机，把系统盘挂载到另一台 Linux 机器上。把 `IMAGE_ROOT` 设为挂载点，`CN_RELEASE` 和 `GLOBAL_RELEASE` 设为两个版本解压后的发行包目录，`CN_INVENTORY_SHA256` 和 `GLOBAL_INVENTORY_SHA256` 设为各自 `SHA256SUMS.json` 的摘要。两个发行包的架构（`x64` 或 `arm64`）都要一致。

```sh
sudo python3 host/prepare-host-image.py --root "$IMAGE_ROOT" --arch x64 \
  --cn-release "$CN_RELEASE" --cn-inventory-sha256 "$CN_INVENTORY_SHA256" \
  --global-release "$GLOBAL_RELEASE" --global-inventory-sha256 "$GLOBAL_INVENTORY_SHA256"
```

安装脚本先核对每份清单和其中列出的每个文件，以及每个发行包的版本和架构，再把两个发行包并排装到 `/opt/cindy-cloud-host/<摘要>`。服务运行 `/usr/local/lib/cindy-cloud-host/run`，这个属主为 root 的脚本记录了每个区域对应的发行包。每次启动时它读取区域文件，运行该发行包的 `cindy-host login --cloud-guest --region=<区域>`，再运行 `cindy-host serve`；区域文件无效时以非零状态退出，服务启动失败。新购和清空数据重装直接使用内置版本。Host 第一次登录成功后删除另一个区域的发行包（[见上文](#删除没选中的区域)）。在仓库之外运行安装脚本时，要把 `restore_host.py`、`ssh_access_gate.py`、`cloud_metrics.py`、`region.sh`、`unselected_release.py` 和 `remove-unselected.py` 放在它旁边。交付引导程序为机器准备好注册材料、写入区域文件后，启用 `cindy-cloud-host.service`。

安装器还会为两套发行包的 Chromium 各写入只匹配确切可执行文件路径的 AppArmor profile。发布镜像前，在国内版和国际版的一次性克隆机上分别运行 `sudo -u ubuntu /usr/local/lib/cindy-cloud-host/check-chromium "<对应区域发行清单摘要>"`。自检核对对应发行包的 Chromium 动态库和 AppArmor 全局用户命名空间限制，再用发行包内的 Node 和 Playwright，以用户命名空间沙箱打开测试页，在时限内读取文字、截图并关闭浏览器。升级和回滚顺序见[Host Chromium 验收](docs/cindy-readiness.md#host-chromium)。

开通方应把用户开通时起的名字传给交付引导。**启用 Host 用户服务之前**，在新机器上调用：

```sh
sudo /usr/local/lib/cindy-cloud-host/set-device-name --name="$PROVISIONED_DEVICE_NAME"
```

写入器清理控制字符，将名字限制为 Agent-Net 可上报的 64 个字符单位，并以 systemd 环境文件语法
原子写入 `/etc/cindy-cloud-host/device-name.env`。用户单元通过可选的 `EnvironmentFile=` 读取它；
空名字不生成文件，Host 沿用 `CINDY_HOST_DEVICE_NAME` 或「主机名 · Cindy Host」的原有默认值。
用户在设备设置里手动改过的名字优先于 Host 上报的默认名。每机名字文件不能进入黄金镜像，封存时
发现该文件会拒绝继续。已交付实例不会随新镜像自动改名；若需要更名，由交付方在该实例上单独处理。

此次不从云厂商元数据取名：实测有轻量云主机的实例名接口只返回机器生成的通用名，不能代表
用户开通时的命名。将来若能确认某云的元数据确实保存用户起的名字，再评估作为缺少开通配置时的
补充来源；Host 自身不请求元数据。

## 更新已交付的 Host

已交付的 Host 不用重装、不清数据，也能换成新版本。机主在自己的 Cindy 里点更新后，交付服务通过云厂商的自动化助手，以 root 在那台机器上运行 `host/update-host.py`：

1. 下载发行包，核对压缩包摘要和清单里的每个文件，把新版装在正在运行的版本旁边。
2. 补上新版需要的镜像内容：镜像配方里有、老镜像缺的系统包（先模拟安装，连同 APT 为它们需要的依赖升级一起装，结果里列出升级了哪些；会删除任何包时不装），Chromium 的 AppArmor profile、辅助脚本、只认机主的 sshd 设置和 SSH 访问闸门。再以服务用户跑一遍 Chromium 沙箱自检。到这一步为止，正在运行的 Host 不受影响。
3. 先记下这次更新，再停止 Host，备份 `~/.config/CindyHost`（它是链接时拒绝更新），把服务指向新版并启动。从这里起更新被中途打断，都能用 `--rollback` 恢复；备份没做完时只重启原版本，不动数据。
4. 服务保持运行、运行时就绪并重新连上 Device Link 才算成功，否则自动换回上一版和备份的数据。

Host 正在跑任务时不会被停下，除非传 `--force`。判断时既看 Host 服务里有没有任务进程，也问 Host 自己（0.1.166 起能回答），所以在别的设备上执行、本机没有进程的任务也算。

交付服务自己发起、没有人点击的更新要传 `--unattended`：只有 Host 回答自己在线并且空闲才更新，下载前和切换前各问一次。Host 掉登录、离线或不回答时结果为 `not-ready`，什么都不改：新版要重新连上 Device Link 才算成功，本来就不在线的 Host 换了也会被退回。0.1.166 之前的 Host 结果也是 `not-ready`：它答不出有没有任务，而引擎在另一台设备上的任务在本机没有进程，看不出来；它的下一次更新要由机主发起。它不能和 `--force` 一起用。

Host 上已经是比待装版本更新的版本时什么都不改，结果为 `already-current`：调用方可以用 `--version` 告知待装版本号，在下载前就判断；解包后还会按发行包里记录的版本号再核对一次。确实要装旧版时传 `--allow-downgrade`。回滚前 Host 必须先停下来，停不下来时什么都不改，更新记录保留给 `--rollback`。清理旧版本或旧备份失败只在结果里提示，不会撤销已经成功的更新。`--rollback` 回到上一次更新之前的版本和数据，更新之后产生的数据另存在 `/var/backups/cindy-cloud-host/`。机器上保留当前和上一版两个发行目录。

`host/build-update-command.py` 把更新脚本和它用到的文件打成一条自包含的 shell 命令，Base64 后不超过自动化助手的 64 KiB 上限，机器上只需下载发行包：

```sh
python3 host/build-update-command.py --output update.sh -- \
  --archive "$HOST_ARCHIVE_URL" --archive-sha256 "$ARCHIVE_SHA256" \
  --inventory-sha256 "$INVENTORY_SHA256" --version "$HOST_VERSION" --archive-size "$ARCHIVE_SIZE"
```

传了 `--archive-size` 时，磁盘放不下安装包和解包后的文件就在下载前停下；下载一超过声明的大小就中止，异常或过大的响应不会写满磁盘。

除 `--rollback` 外，每次运行无论 Host 更新结果如何，都会安装或刷新[机器状态上报](#机器状态上报)，并写入交付服务传来的 `--metrics-config`。它不会停止 Host，所以 Host 正忙或已是最新版本时也会装上。安装结果单独记在 `metrics` 里，不影响更新结果：`installed` 表示装上了新代码或新的服务定义并重启了服务；`current` 表示没有变化，服务只在没运行时才启动，不重启，交付服务连不上期间它暂存的采样不会丢（它每分钟重新读取 `metrics.json`）；`masked` 表示管理员屏蔽了 `cindy-cloud-metrics.service`，不去动它；出错时为 `failed: …`。

输出的最后一行是 `CINDY_HOST_UPDATE_RESULT {json}`，退出码的含义见 `host/update-host.py` 里的 `EXIT`。

## 封存与验证

两种镜像都要在另一台机器上对**已关机的镜像**做封存。这一步单独使用一块新的构建盘。

```sh
sudo python3 common/seal-offline-image.py --offline-root "$IMAGE_ROOT"
```

两种镜像都把 sshd 限制为只认 `~ubuntu/.ssh/cindy-owner-authorized-keys`，这个文件由机器上的 Cindy 为机主的设备维护，并设置 `TrustedUserCAKeys none`，云厂商的用户证书也登不进来；镜像还装有一个开机闸门（`common/ssh_access_gate.py`），在 Cindy 重新核对设备名单之前，先扣住 Cindy 写入的公钥列表。sshd 设置会接受机主公钥以外的登录方式时拒绝封存；发现已知的 Cindy 注册文件（包括 `metrics.json`）、密钥环状态、浏览器配置、Snap 凭据或区域文件会拒绝继续；没有启用机器状态服务，或者 `/var/lib/cindy-cloud-metrics`（机器存放签名密钥的地方）里有任何文件，也会拒绝封存。桌面镜像必须带有两个用户级安装（`cindy-cn` 和 `cindy-global`），标记和构建身份与区域一致，里面只有发行文件，并且没有注册过的 Cindy 菜单项；Host 镜像的服务必须在一个 `cn` 和一个 `global` 发行包之间选择；两种镜像都必须装好「首次登录成功后才删除没选中的发行包」。封存会清除制镜机身份、SSH 主机密钥和 cloud-init 状态，让每台新机器都以自己的身份启动。打快照前先卸载封存好的卷。用 [Cindy 交付验收清单](docs/cindy-readiness.md)验收一次性克隆机，并记录发布凭据。

### 没有救援系统的云（AWS Lightsail）

Lightsail 的系统盘不能拆下来挂到别的机器，也没有救援系统，找不到另一台机器来封存。改为让制镜机在自己的下一次开机里封存。把仓库检出和下载的发行包放在 `/tmp`、`/var/tmp`、`/root` 或 `/home/ubuntu` 下，在制镜机上准备好镜像（Host 镜像把 `/` bind-mount 到单独的挂载点，对它运行 `prepare-host-image.py --root`），然后布置封存并重启：

```sh
sudo python3 common/seal-on-next-boot.py --remove /tmp/cindy-cloud-images --remove /tmp/cindy-release
sudo reboot
```

下一次开机时，在刷新随机种子之后、cloud-init、网络和任何会话启动之前，一个一次性单元先删掉自己和列出的构建残留，把根文件系统 bind-mount 到单独的挂载点，在那里运行 `seal-offline-image.py`，然后不停止任何服务直接关机。对关机状态的实例打快照。封存拒绝镜像时，制镜机照常开机，原因写在 `/var/lib/cindy-cloud-seal-refused`。准备好的镜像里 sshd 只认机主公钥列表，所以这个单元会把制镜机自己的 `authorized_keys` 复制到 `~ubuntu/.ssh/cindy-owner-authorized-keys`，让你还能登录修复；修好后先删掉这个文件，再重新布置封存。AWS 的完整步骤见[制镜机维护](docs/builder-maintenance.md#aws-lightsail)。

## 仓库结构

```text
desktop/   桌面镜像：安装脚本、首次开机的激活与更新、XFCE 外观
host/      Host 镜像：发行包安装脚本、已交付机器的原地更新和每台机器独立的密钥环设置
common/    两种镜像共用：离线封存（或在制镜机下次开机时封存）、SSH 访问闸门、区域读取脚本、没选中区域的清理和机器状态上报
automation/ 自动化制镜：官方双区发布清单解析与校验、机内制备脚本、腾讯云 Lighthouse 与 AWS Lightsail 编排入口，以及镜像自动上线前必须通过的开机测试
scripts/   本地开发辅助工具（DCO 签名 Hook 安装与提交自查）
docs/      交付验收清单、制镜机维护与自动化制镜运维指南
```

每个目录的测试和它覆盖的代码放在一起。

## 本地检查

在开发机上用 Bash、Make、Python 3.9+ 和 Node.js 20+ 运行 `make test`。测试只使用临时目录，不需要任何云端凭据。GitHub Actions 在 Ubuntu 上运行同样的检查。完整安装和机器启动属于单独的镜像验收步骤。

## 文档

- [Cindy 交付验收清单](docs/cindy-readiness.md)：每种镜像准备了哪些能力、权限由谁授予，以及首次开机的验收项。
- [自动化镜像构建工作流](docs/automated-image-builds.md)：定时拉取官方双区桌面与 Host 发布包并自动出图的工作流、运行机所需密钥清单与运维接入步骤。
- [制镜机维护](docs/builder-maintenance.md)：共用的制镜机、制镜身份、续费检查和各地区发布。
- [桌面外观](desktop/appearance/README.md)（英文）：壁纸、主题和底栏的默认配置。
- [参与贡献](CONTRIBUTING.zh-CN.md)：哪些内容属于这里、改动怎样验证，以及提交怎样签名（DCO）。

## 发布须知

凭据、租户配置、私有镜像标识、用户机器上的数据、二进制安装包和磁盘镜像，都保存在各自的发布或部署系统里。计划发布的各项制品，发布前先审阅它的分发条款。

## 许可证

除非另有说明，本仓库的源代码依据 [Apache License 2.0](LICENSE) 授权。源文件不单独携带许可证头，统一以仓库根目录的 `LICENSE` 为准。本项目的版权信息见 [`NOTICE`](NOTICE)。

Cindy 名称、Logo 和字标，[Cindy Whisper 壁纸](desktop/appearance/cindy-whisper.jpg)，以及 [`.github/assets/`](.github/assets/) 下的图片属于品牌素材，不在根目录 Apache-2.0 的授权范围内。配方安装的软件（如 Ubuntu 软件包、Google Chrome 和 Firefox）保留各自的版权与许可条款。

### 保留数据重装 Host

制镜时核对国内版和国际版截至 0183 的已发布迁移历史。交付服务另行固定并下发 `host/restore_host.py`，已有 x64 镜像也能使用。重装前和主目录恢复后，以 ubuntu 身份只读检查数据库实际迁移记录和运行时清单。内置版不兼容时，用核验过的本地区发行包切换启动入口，无需先绑定设备。没有兼容版本时保留原系统或备份，等待重试。

旧镜像的 systemd 用户服务可能直接指向某个 Host 版本。若 ubuntu 的用户服务管理器正在运行，恢复脚本在报告成功前会让它重新读取配置。即使启动文件已写好，重试时也会再次刷新。管理器尚未运行时，下次启动会读取新配置。按区域选择版本的启动脚本沿用原服务配置，无需刷新。
