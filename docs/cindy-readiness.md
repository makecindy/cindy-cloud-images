# Cindy 云主机镜像与交付验收

用户从自己的 Cindy 账号打开新主机后，应能立即发任务。选了桌面版的用户还应该能直接打开远程桌面、点击链接、在浏览器中工作，以及查看任务下载的文件。

## 随镜像准备的能力

| 能力 | 桌面镜像 | Host 镜像 |
| --- | --- | --- |
| 自动登录和开机启动 | XFCE 启动 Cindy，交付时绑定购买者的账号 | systemd 用户服务先完成注册，再启动 Host |
| 操作电脑 | 独立的 X11 会话，包含 XTest 输入、剪贴板工具、AT-SPI 和用户 D-Bus | 终端和后台任务 |
| 浏览器 | Chrome Stable 预装并处理网页链接，Firefox 可选。Cindy 可发现本机 Chrome | 由具体任务安装所需浏览器 |
| 文件与开发 | Thunar、Mousepad、PDF 查看器、压缩包管理、Git、ripgrep、rsync、curl、jq | 随 Host 制品提供 Node 运行时，项目工具按任务准备 |
| 语言与显示 | 交付参数决定初始语言、时区和分辨率。预装中文字体和 emoji 字体 | 随 Ubuntu 基础环境 |
| 区域 | 同一镜像带国内版和国际版，按交付写入的区域文件启动其一，首次登录成功后删除另一个，见下文 | 每次启动运行区域文件指定的发行包，首次登录成功后删除另一个 |
| Cindy 更新 | 首次开机装上最新正式版；之后由 Cindy 自己更新，无人值守时空闲安装，见下文 | 保留数据重装时检查内置版本与数据库的兼容性 |
| 机器状态 | `cindy-cloud-metrics.service` 以 root 独立于 Cindy 运行，每分钟上报 CPU、内存、磁盘和 Cindy 进程状态 | 同左 |

一个镜像同时服务国内和国际交付。交付服务只为非国内机器写入区域文件：`(umask 222;printf global>/etc/cindy-cloud/region)`，即内容 `global`（可以有一个换行）、`root:root`、权限 `0444`；国内机器不写，文件不存在按 `cn` 处理。文件存在但内容、属主、权限或类型（如符号链接）不对时不启动 Cindy，并输出原因，绝不改用另一个区域。两种镜像都用 `/usr/local/lib/cindy-cloud/region` 读取它；封存时镜像里不能有这个文件。

桌面版用 Cindy 自带的用户级安装布局：制镜时以 `ubuntu` 用户把两个区域的官方 `.deb` 分别装进 `~/.local/opt/cindy-cn` 和 `~/.local/opt/cindy-global`，不再安装系统包。用户级安装由 Cindy 自己原子切换版本，不需要 `pkexec`，所以镜像不再带 `pkexec` 和放行它的 polkit 规则（只有开发版镜像仍沿用系统包和这条规则）。用户级安装没有 setuid 沙箱助手，Ubuntu 24.04 又只允许有 AppArmor 配置的程序创建用户命名空间，所以镜像用 `/etc/apparmor.d/cindy-cloud-desktop` 只为这两个目录下的 `releases/*/Cindy` 放开 `userns`，不加别的权限。

交付引导程序写好区域文件后调用 `activate`。它选中该区域的安装（另一个暂时保留，见下文），以 `ubuntu` 用户运行该安装的 `register-desktop.sh` 注册菜单项和 `cindy://` 链接，并把 XFCE 自启动项和底栏启动器指向它。区域文件无效或该区域的安装不完整时，`activate` 不启动 Cindy 和桌面会话、以状态 1 退出，同时写入 `update.done`，不让任何东西等待；改正后再次激活时，第一次选中区域会清掉这个标记，首次开机更新照常运行。云主机平时没人点「重启以更新」，`activate` 还会在 Cindy 启动前为桌面用户写入 `auto-update-settings.json`，打开空闲时自动安装；文件已存在时不改，用户关掉后保持关闭。同时写入 `managed-engine-root.json`（内容 `{"root": ""}`，即默认目录），文件已存在时同样不改：没有它时，Cindy 0.1.206 之后的版本首次启动会弹框询问 Claude Code 和 Codex 的下载目录，而设备连上之前没有人能进来点，开通和重装会一直停在「绑定设备」。国内版写在 `~/.config/Cindy`，国际版写在 `~/.config/CindyGlobal`。

桌面会话启动 XFCE 前，先检查 `gnome-keyring-daemon --unlock` 的退出码，再通过用户会话总线确认默认钥匙环的 `Locked` 为 `false`。解锁和查询分别限时 10 秒和 5 秒。首次失败后依次等 2、4、8 秒再试，四次都失败则以状态码 78 退出，`cindy-cloud-desktop.service` 不自动重启，避免 Cindy 一直等无人处理的解锁弹窗。

每次重试前先换掉旧的钥匙环进程。`gnome-keyring-daemon --unlock` 不会解锁已在运行的进程，只会另起一个；先启动的那个仍占着总线名称，查询到的一直是它的锁定状态，单纯重试没有用。会话先停掉 `gnome-keyring-daemon` 的用户级 socket 和服务，再向本用户的同名进程发 `TERM`，5 秒内没退出再发 `KILL`，确认都已退出后才重新解锁。这一步不读写钥匙环文件和解锁文件；两者确实不匹配时，四次尝试后照常以 78 停止。

每次检查失败只记录固定类别，不记录命令输出或解锁文件内容。`unlock-failed` 和 `unlock-timeout` 表示解锁命令失败或超时。`default-collection-unavailable` 表示无法访问默认钥匙环，`collection-locked` 表示它仍上锁。`secret-service-unavailable`、`session-bus-query-failed`、`status-timeout` 和 `unexpected-lock-state` 分别表示服务不可用、总线查询失败、查询超时和返回格式异常。`old-daemon-running` 表示旧的钥匙环进程没能结束，这次没有再尝试解锁。

首次启动时生成仅机主可读写的解锁文件。保留数据重装要一起还原登录钥匙环和解锁文件。已有登录钥匙环时，解锁文件缺失或为空也会以状态码 78 停止。排查时核对服务退出状态和文件是否成对，保留原文件，不输出文件内容。

镜像里的 Cindy 停在制镜时的版本。为了不让新开的机器先打开旧版、用不了多久又因更新重启，`activate` 选好区域后启动 `cindy-cloud-desktop-update.service`，先装好最新正式版，桌面会话等它结束再启动 Cindy，最多等 20 分钟。它重新校验区域文件，只读取该区域的更新清单，只接受包名为 `cindy`、同架构、版本号与清单一致的 `.deb`，并核对清单给出的 SHA-256，用 APT 装好新包声明的依赖库，再交给选中安装自带的 `install-user.sh --install`；依赖库装不上时保留镜像里的版本；已是最新时不下载、不安装，国际版机器的开机时间与国内版相同。下载停滞、校验不符或开机 10 分钟内没下载完时保留镜像里的版本，之后交给 Cindy 自己更新。安装只在开机 10 分钟内开始，不会被时限打断；安装失败时 `current` 仍指向原来的版本。完成后写入 `/var/lib/cindy-cloud-desktop/update.done`，之后开机不再运行；中途重启时，因为已有 `region.selected` 标记，开机会继续这次检查。封存镜像时会删除这两个标记，原地重装后的新系统盘也会重新检查。

两种镜像都在 Cindy 第一次登录成功后删除没选中的区域，给用户省磁盘。`cindy-cloud-remove-unselected.timer` 开机 2 分钟后起每 2 分钟检查一次：区域文件有效、指定区域的发行包还在，并且 `~ubuntu/.local/state/cindy-cloud/<requestId>/signed-in` 的内容等于 `/etc/cindy-cloud/enrollment.json` 里的 `membershipId`（Cindy 登录成功时写入）时，才删除另一个区域的发行包：桌面版是 `~/.local/opt/cindy-<另一个区域>`（以 `ubuntu` 用户删除），Host 是 `/opt/cindy-cloud-host/<摘要>`（以 root 删除）。登录前和区域文件无效时两套都保留；保留的发行包和用户数据一律不碰。删除失败只记日志、下次再试，不影响 Cindy 启动和注册；删完写入 `/var/lib/cindy-cloud/unselected-removed`，之后开机不再运行。封存时会删除这个标记。

Chrome 从 Google 的签名 APT 源安装，信任只用于该源。制镜时会记录浏览器初装版本。用户可修改自己的默认浏览器。Cindy 管理的浏览器配置和用户日常 Chrome 配置都在来宾内首次创建。

## 权限由谁授予

- **系统会话**。X11 屏幕、输入、剪贴板和无障碍接口准备在当前桌面用户的会话内。X11 使用会话认证，关闭 TCP 监听。Chrome 以桌面用户运行，保留浏览器沙箱。Cindy 和浏览器的密钥环由每台机器独立创建。
- **账号与设备**。内测客户端在确认开通凭证、企业及成员归属后，按用户选择的可控桌面打开同账号控制和远程桌面。镜像内保持空账号和空设备状态。撤销权限通过 Cindy 设备设置生效。
- **数据与第三方应用**。浏览器原有会话、第三方账号、模型凭据、共享目录及浏览器插件授权都随实际用户和任务。遇到权限请求时走 Cindy 或对应网站的正常授权。
- **SSH 与主机防火墙基线**。sshd 只认 `~ubuntu/.ssh/cindy-owner-authorized-keys`，不接受密码和 root 登录。机主的设备公钥由机器上的 Cindy 写进这个文件，文件第一行带 Cindy 的标记；没有标记的文件视为手动维护，镜像不动它。`ExposeAuthInfo yes` 让每个会话带上它用的公钥，设备被撤权时 Cindy 能只断开那台设备的会话。开机时 `cindy-ssh-access-gate.service` 在 sshd 接受连接前把 Cindy 写的公钥列表暂存为 `.held`，Cindy 重新核对设备名单后写回并删除暂存；开机 10 分钟后 Cindy 仍未写回时，`cindy-ssh-access-release.timer` 恢复暂存的列表，机主仍能登录修复。两个单元都以 ubuntu 用户运行。两套镜像构建时都会执行 `common/configure-host-baseline.sh`：用 `usermod -p '*' ubuntu` 禁用 `ubuntu` 密码登录（保留 SSH 公钥登录与免密 sudo），并启用 `ufw`（默认拒绝入站、放行出站、仅放行 TCP 22）且设为开机自启；用户后续可在机内按需用 `ufw` 自行开关端口。封存脚本会拒绝未禁用 `ubuntu` 密码或未按此启用 `ufw` 的镜像。
- **后续单独验收**。音频转发、麦克风和摄像头、中文输入法、办公套件及开发语言工具链按场景增加。桌面代理是否能读取和操作无障碍树，取决于客户端能力以及具体应用的支持，需要使用实际发布包验证。

## 构建与发布

1. CI 运行 `make test`。制镜使用干净的 Ubuntu 24.04 构建机，固定源提交和两个区域的 Cindy 发行包摘要。记录架构、基础镜像版本和实装软件版本。
2. 按[构建说明](../README.zh-CN.md)在关机并单独挂载的系统盘上执行封存；系统盘拆不下来的云（AWS Lightsail）在制镜机下一次开机的最早阶段封存，见[没有救援系统的云](../README.zh-CN.md#没有救援系统的云aws-lightsail)。封存后的镜像里两个区域的发行包都在。用封存镜像克隆两台一次性验收机，分别检查冷启、重启、设备密钥及系统身份各自生成。浏览器试用应在克隆机进行。
3. 对每个拟开放的架构和运行形态，使用目标环境发布的客户端走下面的验收项。国内（不写区域文件）和国际（`global`）两种交付都要验收，再用一个内容无效的区域文件确认 Cindy 不启动。记录镜像仓提交、两个发行包摘要（`/usr/local/lib/cindy-cloud-desktop/installer.sha256`）、Chrome 版本、云厂商镜像 ID、区域和验收结果。
4. 自动构建的镜像通过[开机测试](automated-image-builds.md#开机测试与自动上线)后由交付服务自动上线，本清单里需要登录 Cindy 的项目在正式开出的机器上补验；手工制作的镜像验收通过后，在 Platform「云主机镜像」页登记。回滚时把**新订单**指回已验收的上一版镜像，同时保留版本记录。已交付的桌面由 Cindy 在空闲时自行更新。已交付的 Host 原地更新，由机主在自己的 Cindy 里发起，或由交付服务在 Host 空闲时自动发起。重装由用户发起。

### Host Chromium

镜像在 `/opt/cindy-cloud-host/<发行清单 SHA-256>/` 分别安装国内版和国际版完整发行包。AppArmor 的 `userns` 许可分别只匹配两个版本 Chromium 的确切路径。可执行文件、资源和各级父目录由 root 所有，服务用户不可写。服务用户可写的路径会让替换进去的同名程序取得同样的许可。Host 可以使用管理员配置的 Chromium 路径，AppArmor 许可仍绑定已加载 profile 指定的路径。

每次升级由管理员按以下顺序操作：

1. 核对新发行清单的预期 SHA-256 和每个文件的摘要。用 root 把完整新版安装到新的摘要目录，并保留发行清单。先保留旧目录和旧 profile。
2. 安装匹配新版本确切路径的 AppArmor profile，用 `apparmor_parser -r /etc/apparmor.d/cindy-host-chromium-<摘要>` 加载。保持全局 `kernel.apparmor_restrict_unprivileged_userns=1`。
3. 分别在国内版和国际版的一次性克隆机上运行 `sudo -u ubuntu /usr/local/lib/cindy-cloud-host/check-chromium <对应区域摘要>`。它检查 `ldd` 没有缺库和全局限制仍开启，再用对应发行包内的 Node 和 Playwright，以用户命名空间沙箱启动 Chromium，在时限内打开测试页、读取文字、截图并关闭浏览器。两个区域都通过后才可发布。
4. 切换服务到新发行目录。如果服务单独配置 Chromium 路径，同时切换到对应的已校验版本。确认新服务和沙箱正常后，卸载旧 profile 并清理旧目录。失败时保持或切回旧版本。

已交付的机器由 `host/update-host.py` 按这个顺序执行，失败时自动换回旧版本和备份的数据，见[更新已交付的 Host](../README.zh-CN.md#更新已交付的-host)。两种发起方式的条件不同：

- **机主发起**。Host 正在执行任务时返回 `busy`，不做改动；机主可以选择强制更新（`--force`）。Host 不回答时，只按本机的任务进程判断。
- **自动发起（`--unattended`）**。只有 Host 自己回答在线并且空闲才继续，下载前和切换前各确认一次。有任务时返回 `busy`；没有登录、离线、没有应答，或是 0.1.166 之前、答不出有没有任务的版本，返回 `not-ready`（退出码 8）。两种结果都没有停止或更换 Host。不能与 `--force` 同时使用。

## 首次开机验收

- **Host**。从购买者自己的设备列表打开新 Host，让它执行一条命令、创建并回读文件。重启后确认同一个设备身份回到在线状态，已有登录仍可用。`journalctl --user -u cindy-cloud-host` 中登录命令带的 `--region=` 应与交付区域一致。登录成功后几分钟内，`/opt/cindy-cloud-host` 下只剩交付区域的发行包，`journalctl -u cindy-cloud-remove-unselected` 记录删掉了另一个。
- **无人值守**。新开和重装（清空、保留数据）各一次，全程不连接远程桌面、不点击任何窗口，确认主机自己完成登录并在设备列表里上线。
- **桌面**。从同账号手机或电脑连接，确认真实画面、点击、滚动、中文输入和双向文本剪贴板。打开一个 PDF、一个 ZIP 和包含中文及 emoji 的网页。重启后重复连接。
- **桌面外观**。用新建用户配置验证两种交付分辨率下的 Cindy 壁纸、深色窗口和底栏。依次打开 Cindy、Chrome、文件和终端。修改一次主题或壁纸后重启，确认能保留个人设置。
- **Chrome**。从 Cindy 或终端使用普通 HTTPS 链接打开默认浏览器，检查 Chrome 正常显示真实网页。再用 Cindy 的浏览器工具打开测试页、读取标题、填写表单和下载文件。用 Firefox 再打开同一页作为备用浏览器验收。首次运行出现的浏览器条款由用户处理。
- **Cindy 自动拉起**。发行包带 `resources/linux/cloud-keepalive.sh` 时，`systemctl --user is-active cindy-keepalive` 为 `active`。结束 Cindy 主进程，约两分钟内设备重新在线；`journalctl --user -u cindy-keepalive` 记录了这次启动。
- **区域与 Cindy 更新**。登录之前 `~/.local/opt` 下两套都在；Cindy 登录成功后几分钟内只剩交付区域的 `cindy-cn` 或 `cindy-global`，`journalctl -u cindy-cloud-remove-unselected` 记录删掉了另一个，`~/.config` 下的用户数据不变。确认 Cindy 进程从它的 `releases/` 下运行且沙箱正常（没有 `--no-sandbox`，启动日志里没有 SUID sandbox 报错）。确认 `~/.config/Cindy/auto-update-settings.json`（国际版为 `CindyGlobal`）内容为 `{"autoRelaunchOnIdle": true}`、权限 600；同目录的 `managed-engine-root.json` 内容为 `{"root": ""}`、权限 600。用 `journalctl -u cindy-cloud-desktop-update` 确认首次开机已检查该区域的更新：清单版本高于镜像时记录装好的版本，否则记录当前已是最新。在「设置 → 关于」里应能看到空闲时自动安装更新的开关，再验收空闲时自动装好新版本。
- **权限与隔离**。确认购买者能操作、其他账号访问失败。撤销远程控制后复测。断开后再连接，确认服务恢复和输入状态正常。检查镜像克隆中没有构建账号、浏览器历史、已有设备身份或调试端口。`sudo sshd -T | grep -iE '^(authorizedkeysfile|trustedusercakeys) '` 应输出 `authorizedkeysfile .ssh/cindy-owner-authorized-keys` 和 `trustedusercakeys none`；在 AWS Lightsail 上还要确认控制台的网页 SSH 连不进去。
- **机器状态上报**。交付后 `systemctl is-active cindy-cloud-metrics` 为 `active`，`/etc/cindy-cloud/metrics.json` 存在，`sudo /usr/local/lib/cindy-cloud-metrics/agent sample` 输出合理的 CPU、内存和磁盘数字，交付服务几分钟内收到样本（AWS 首次上报会先绑定签名密钥，之后 `/var/lib/cindy-cloud-metrics/key.pem` 为 root 所有、权限 600）。再分别验证三种情况下样本仍按分钟到达，且数字能反映问题：停止 Cindy（`cindy.running` 变为 `false`）；以 `ubuntu` 用户写满磁盘（例如 `fallocate -l <剩余空间> ~/fill`；`disk.available` 接近 0）；用 `stress-ng --vm` 占满内存。验收完删掉填充文件。
- **交付耗时**。记录从开通到设备可用、首次打开桌面和浏览器的耗时。首次可用以用户能连接、完成操作为准。

在云桌面的 XFCE 终端中可以先做系统检查，再走完整用户流程。

```sh
google-chrome --version
xdg-mime query default x-scheme-handler/https
xdpyinfo -queryExtensions | grep XTEST
gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus --method org.a11y.Bus.GetAddress
```

## Host 跨版本重装验收

- 制镜时检查国内版、国际版两个发行包的 SQL 和脚本历史，允许在已发布历史之后追加迁移。运行 `make test` 覆盖 182 到 183、同序号内容冲突、WAL 和断网。回归只用合成库。
- `host/fixtures/restore-history-0183.json` 保存 `makecindy/cindy` 提交 `3cf4b5c1e32076ef5d5f9317ca4cbe41bf72a6ba` 下 `apps/desktop/drizzle` 的迁移身份。每行依次记录序号、SQL 文件名、SQL 摘要和同名 TypeScript 脚本摘要（无脚本时为 `null`）。按迁移序号排列，将 CRLF 统一为 LF 后计算 SHA-256。追加迁移不修改这份基线。
- 在直接引用发行目录的旧镜像上，先让 ubuntu 的用户服务管理器加载旧配置，再执行恢复。核对用户级 `daemon-reload` 完成后登录和服务启动使用同一新版。刷新失败不应报告恢复成功，重试应重新刷新。另测用户服务管理器尚未启动时，恢复无需提前启动它。
- 发布前在一次性测试机分别验证国内版和国际版的 AWS 换机、腾讯云原地重装。用含最新迁移的合成库重装到仍在售的上一版镜像，确认先检查后启动、服务绑定和持续在线，重启一次后无需重复安装。
- 验证下载失败和清单错误时旧机或备份仍可用，恢复网络后重试成功。记录版本、迁移序号、结果，不记录账户、数据库内容或凭证。
