# 云主机制镜机维护

Cindy 在腾讯云新加坡长期保留一台包月制镜机，Host 和桌面版共用，按月自动续费。发布后保留实例供下次更新使用。用户开通云主机时，交付服务使用所在地区已经发布的镜像，制镜机可以独立停机维护。

## 更新镜像

日常按版本更新可以直接使用[自动化镜像构建工作流](automated-image-builds.md)（`.github/workflows/build-images.yml` + `automation/build_images.py`），定时从官方发布地址拉取最新 `cn` 与 `global` 的桌面和 Host 发行包，复用 `common/seal-on-next-boot.py` 在腾讯云 Lighthouse 和 AWS Lightsail 上自动完成重装/建机、安装、自封存关机和出图，省去手工救援模式步骤。手工执行或排查异常时按以下流程：

1. 更新 Ubuntu、Cindy Host、桌面或预装浏览器时，分别从干净的 Ubuntu 24.04 系统制作对应版本。每个镜像同时带国内版和国际版 Cindy，任一区域发布新版本都可以重新制镜；同一个镜像发布到国内和国际交付，区域由交付服务写入机器的 `/etc/cindy-cloud/region` 决定。复用实例，每次准备干净的构建盘。系统盘大小应兼容该版本支持的最小套餐，并容得下两个区域的发行包：每台机器在 Cindy 首次登录成功后才删掉没选中的那一套。
2. 按[构建说明](../README.zh-CN.md)验证两个区域发行包的摘要，在停止写入的构建盘上封存。正式镜像使用正式服的认证和设备注册配置。分别用国内和国际交付验证新主机能绑定购买者自己的企业账号，桌面版还要验证浏览器可以打开。
3. 从新加坡将通过验收的镜像复制到产品支持的全部地区。逐地区核对 Host 和桌面的镜像状态、系统盘兼容性及免费配额，在部署系统登记每个地区的镜像 ID、版本和验收结果。保留上一版供新订单回滚。

## 日常维护

- 在腾讯云按制镜机名称和实例 ID 核对资产、套餐金额、自动续费状态及下次到期日。维护负责人交接时一并移交这项检查。
- 每月核对续费和镜像配额，检查 Ubuntu、Cindy 和浏览器是否有需要重新制镜的更新。发生续费失败、镜像失效或地区缺少任一版本时，记录具体实例或地区，及时处理。
- 用户试用机按各自订单管理。制镜机从日常试用资源清理中排除；需要退役时单独决定。凭据和生产资产编号保存在相应的凭据库和部署记录中。

## 制镜身份与流程要点

- 制镜使用腾讯云子用户 `cindy-image-builder`（策略 `CindyImageBuilder`）的 API 密钥，只开编程访问。密钥保存在维护用 Mac 的登录钥匙串，服务名 `cindy-tencent-image-builder`，账户名 `secret-id` 和 `secret-key`。脚本从钥匙串读取，不把密钥写进文件或日志。
- 这个身份可以对制镜机开关机、重启、重装和执行自动化助手命令，可以制作、改名、删除和跨地域复制私有镜像，可以查询实例和镜像。它不能购买、续费或销毁实例，也不能操作其他实例。改名和删除对账号内全部私有镜像有效，操作前核对镜像 ID。
- 救援模式没有 API，进入和退出要在控制台点击。救援系统里自动化助手在线，离线封存可以用制镜身份执行。
- 每个地域有 5 个免费自定义镜像，超出部分按小时计费。复制前先查各地区现有数量。
- 询价和免费创建预检需要目录或交付权限，制镜身份没有。新镜像复制到各地区后，用有权限的身份逐地区确认套餐、价格和可用区，再登记到服务端的镜像清单。
- Host 镜像使用客户端仓 `host-release` 工作流产出的国内版和国际版官方发行包，按发行记录核对 `SHA256SUMS.json` 摘要后再制作，步骤见 [README](../README.zh-CN.md) 的「制作 Host 镜像」。

## AWS Lightsail

AWS 上的 Host 和桌面镜像是 Lightsail 实例快照。Lightsail 只能用本账号 Lightsail 实例打的快照开机，不能导入腾讯云或其他来源的镜像，所以 AWS 要单独制镜；配方与腾讯云相同。

1. **制镜机**。在新加坡（`ap-southeast-1`）用 Ubuntu 24.04（`ubuntu_24_04`）开 Lightsail 实例，打上 `Project=CindyImageBuilder` 标签，只用于制镜。快照只能开磁盘不小于它的套餐，所以按产品支持的最小套餐制镜：Host 用 2 GB 内存 / 60 GB SSD，桌面用 4 GB 内存 / 80 GB SSD。用自己导入的 SSH 公钥登录。
2. **制作**。仓库检出和下载的发行包放在 `/tmp`、`/var/tmp`、`/root` 或 `/home/ubuntu` 下。桌面按 [README](../README.zh-CN.md#制作桌面镜像) 在制镜机上运行安装脚本；Host 先运行 `install-host-dependencies.sh`，再把 `/` bind-mount 到单独的挂载点，对它运行 `prepare-host-image.py --root`。配方会让 sshd 只认机主公钥、不认任何用户证书：重启以后，制镜机自己的公钥和 Lightsail 控制台的网页 SSH 都登不进来，所以在同一个会话里接着布置封存。
3. **封存**。按 [README](../README.zh-CN.md#没有救援系统的云aws-lightsail) 运行 `common/seal-on-next-boot.py` 并重启。制镜机在下一次开机的最早阶段封存并关机；实例显示已停止后，对它打实例快照。封存被拒绝时制镜机照常开机，按 `/var/lib/cindy-cloud-seal-refused` 修好后，删掉 `~ubuntu/.ssh/cindy-owner-authorized-keys` 再重新布置。
4. **验收**。用快照在同一地区开一台一次性测试机（同样打 `Project=CindyImageBuilder`），按[交付验收清单](cindy-readiness.md)检查，其中包括：机器标识和 SSH 主机密钥是新生成的，`sudo sshd -T` 里是 `trustedusercakeys none`，控制台的网页 SSH 连不进去。AWS 上的机器注册时，Cindy 通过实例元数据服务（IMDSv2）取身份证明，测试机不要关掉元数据服务。验收完删掉测试机。
5. **发布**。用 Lightsail 的跨地区复制（`CopySnapshot`）把通过验收的快照复制到其他开放地区。每份快照（包括复制出来的）的 ARN 都要先加进交付身份的 `CreateFromApprovedCindyImage` 授权，再到 Platform「云主机镜像」登记启用；顺序反过来，用它开机会被 AWS 拒绝。保留上一版快照供新订单回滚。
6. **费用与清理**。Lightsail 快照按存储量计费，没有腾讯云那样的免费额度，不再使用的快照及时删除。制镜机按小时计费，做完可以删掉；停机保留下次再用也照收套餐费。

- **制镜身份**。建议和腾讯云一样，用只开编程访问的专用 IAM 用户：只能创建、开关和删除带 `Project=CindyImageBuilder` 标签的实例，制作、复制和删除快照，并显式拒绝操作带 `DesktopEntitlement` 标签的用户主机。密钥放在维护用 Mac 的钥匙串，脚本运行时读取。
- **已交付 Host 的更新**。腾讯云上的 Host 通过自动化助手原地更新；Lightsail 没有对应的执行通道，AWS 上的 Host 换版本只能重装。
