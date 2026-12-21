# 自建权威 DNS 副本

面板根据设备组成员及健康状态发布解析快照。独立的权威 DNS 副本通过 HTTPS 拉取快照并保存在本机，面板暂时失联时继续提供最后一份有效快照。解析需要至少两台网络独立、可从公网访问的 DNS 机器，并开放 TCP 和 UDP 53 端口。托管父域完成一次 NS 委派后，其下的多个设备组域名共用同一套解析服务。NS 主机名及地址必须在托管域之外正常解析。自建 DNS 不需要云厂商解析 API，域名委派仍需由域名现有管理方完成。已有递归解析缓存会影响切换时间。

## 设备组自动登记

在设备组页面打开“灾容切换”，切到“解析服务”，填写自建 DNS 的 NS 主机名、同步密钥和自动托管域名，并开启“自动登记设备组”。新账户默认勾选，已有账户保留保存的选择。同步密钥由面板加密保存。

例如，将 `routes.example.com` 委派给两台自建权威 DNS，并将其填入自动托管域名。设备组 A 的连接域名使用 `a.routes.example.com`，设备组 B 使用 `b.routes.example.com`。后续保存设备组域名、加入成员、修改节点公网 IP、调整权重或移除成员时，面板会自动同步。一个设备组对应一个连接域名，轮询分配返回组内多个健康 IP，按权重分配每次返回一个健康 IP。

节点或组成员的拨号地址是公网 IP 时，面板自动跟随该地址。拨号地址是域名或内网 IP 时，在成员中指定公网 IP，之后可用“跟随节点 IP”恢复自动跟随。人工退出解析、手动指定 IP 和主动关闭设备组调度会保留。

健康检查继续使用部署回执和协议探测。默认连续三次失败退出，连续两次成功并经过六十秒冷却后恢复。后台按约十五秒的组检查间隔处理，实际时间还受检查耗时、副本同步和递归 DNS 缓存影响。修改设备组域名会撤回原域名发布，删除设备组会释放其托管状态。

先在隔离测试组中验证两台入口首次自动加入、成员增删、公网 IP 修改和人工退出恢复，再停止一台入口服务核对自动摘除。分别查询每台权威 DNS 的 TCP 和 UDP 应答，并用客户端重新连接核对访问。

## 安装解析副本

以下步骤适用于 Linux systemd 环境。先核对 DNS 机器的 TCP、UDP 53 端口未被其他服务占用。不要在尚未完成连通验证前修改现有域名的 NS 委派。

1. 取得并校验对应版本的 HL 发布包，在已解压且通过 `sha256sum -c SHA256SUMS` 的发布目录下操作。不要使用验证专用构建作为正式发布包。
2. 如果系统中尚无 `hl-dns` 系统账户，创建无登录权限的账户。将程序、配置目录和 systemd 单元安装到独立路径。

   ```sh
   sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin hl-dns
   sudo install -d -m 0755 /opt/hl-panel
   sudo install -m 0755 bin/dns-authority /opt/hl-panel/dns-authority
   sudo install -d -m 0750 -o root -g hl-dns /etc/hl-panel-dns
   sudo install -m 0644 deploy/env/dns-authority.env.example /etc/hl-panel-dns/dns-authority.env
   sudo install -m 0644 deploy/systemd/hl-panel-dns-authority.service /etc/systemd/system/hl-panel-dns-authority.service
   sudo install -m 0640 -o root -g hl-dns /dev/null /etc/hl-panel-dns/replica.token
   ```

3. 编辑 `/etc/hl-panel-dns/dns-authority.env`，填写面板的 HTTPS 地址、DNS 监听地址和该副本对应的 `HL_DNS_NAMESERVER` 主机名。不同副本填写面板中各自配置的 NS 主机名。在面板自建 DNS 账户中设置复制密钥，再通过受保护的编辑器将同一密钥单独写入 `/etc/hl-panel-dns/replica.token`。密钥不得放入命令行、配置示例或日志。多台副本使用同一面板账户时使用同一密钥。
4. 执行 `sudo systemctl daemon-reload`，再执行 `sudo systemctl enable --now hl-panel-dns-authority.service`。用 `systemctl status hl-panel-dns-authority.service` 和 `journalctl -u hl-panel-dns-authority.service` 检查启动结果。面板的 DNS 设置显示各 NS 的自报状态，自报使用共享同步密钥，不能独立证明上报机器身份。每台副本分别通过公网的 TCP 和 UDP 查询设备组域名及 SOA 记录，确认实际回答，再安排 NS 委派。

升级前保存当前二进制、单元、配置和 `/var/lib/hl-panel-dns/snapshot.json`。校验新包后替换二进制并重启该副本，确认查询正常后再逐台处理其他副本。需要回滚时恢复备份的程序和对应单元，再重启并查询验证。保留复制密钥和快照，除非已确认替换流程。停止副本会影响委派给该副本的查询。

## 随面板自动安装

新版 deploy/install.sh 在全新安装面板时自动部署第一台权威 DNS。安装器创建独立的 hl-dns 服务账号、随机同步密钥、受限配置和缓存目录，首次启动控制面时幂等初始化自建解析账户。已有解析账户、管理员修改及密钥轮换在重启时保留。

第一台 NS 主机名使用安装时填写的面板管理域名，其 A 记录需要直接指向面板公网 IP。管理域名必须在所托管设备组域名之外。DNS 使用本机 IP 的 TCP/UDP 53，自动避开常见的回环 DNS 服务。公网 IP 通过 NAT 映射时选择本地出站网卡，也可通过 --dns-listen-ip 指定本机地址。若该地址的 TCP 或 UDP 53 被占用，安装停止并给出提示。

安装完成前检查当前 DNS 进程的实际程序、同步快照及 TCP/UDP DNS 应答。安全组和防火墙需允许公网 TCP/UDP 53，NAT 需映射这两个端口。安装完成提示属于本机验收，公网应答和父域委派需另行核验。

安装器注册的 DNS 程序链接到面板当前发行目录。后续面板更新会备份独立的 DNS 配置和缓存，重新启动原先运行的自动部署 DNS，并验证新进程及 DNS 查询。升级失败时随面板回滚程序和 DNS 缓存。管理员停止的服务保持停止，手动部署的其他 DNS 按其原部署方式维护。旧面板升级不会自动接管或新建 DNS 服务。

### 使用 css.hongle.cc 作为美国组入口

假设域名为 hongle.cc，面板管理域名为 panel.hongle.cc，美国设备组使用 css.hongle.cc。

1. 保留 hongle.cc 当前注册商和父域 DNS。将 panel.hongle.cc 的 A 记录直接指向面板公网 IP。使用此管理域名安装新版面板，安装器显示的首台 NS 为 panel.hongle.cc。
2. 在设备组页面打开“灾容切换 → 解析服务”，选择自建 DNS，保留自动初始化的专用密钥和首台 NS，添加托管范围 css.hongle.cc 并开启设备组自动登记。
3. 将美国设备组的连接域名设置为 css.hongle.cc，确认组内入口的公网 IP、在线和下发验证状态。自动登记后直接查询该权威 DNS 的 css.hongle.cc A/AAAA 和 SOA，核对答案。
4. 若需要权威 DNS 自身故障时仍可查询，在另一台独立机器部署同一面板的副本。例如 ns2.hongle.cc，将其 A 记录指向第二台公网 IP，加入解析账户 NS，并完成两台的公网 TCP/UDP 查询。
5. 在父域 hongle.cc 的当前解析服务商添加主机记录 css、类型 NS，记录值填实际部署的权威 DNS 主机名，例如 panel.hongle.cc 和 ns2.hongle.cc。已有同名 A/AAAA/CNAME 需先备份，待新权威的答案验证后安排切换，避免记录冲突。
6. 从外部查询递归解析和委派，再在隔离测试组进行人工退出、自动恢复和入口故障测试，最后验证客户端重新连接。

之后面板随美国组的成员和健康状态自动维护地址答案。其他二级域名仍由原服务商管理。单台面板附带的首个 DNS 是一个权威实例，两个 NS 名称指向同一机器时仍受该机器故障影响。

