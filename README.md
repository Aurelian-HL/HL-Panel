<p align="center">
  <img src="assets/hl-panel-cover.webp" alt="HL-Panel · 多节点转发与订阅管理 · TCP、VLESS + Reality、SOCKS5" width="100%">
</p>

<p align="center"><strong>一个面板管理多台 VPS，按组下发规则，批量生成订阅。</strong></p>

<p align="center">
  <a href="https://cscs.hfjl.top/"><strong>在线演示</strong></a> ·
  <a href="#快速开始"><strong>安装</strong></a> ·
  <a href="https://github.com/Aurelian-HL/HL-Panel/releases/latest"><strong>最新版</strong></a> ·
  <a href="https://github.com/Aurelian-HL/HL-Panel/releases">更新记录</a>
</p>

| 控制台 | 规则 | 探针 |
| :---: | :---: | :---: |
| [![系统总览，查看资源占用、连接数与总流量](assets/hl-panel-overview.webp)](assets/hl-panel-overview.webp) | [![转发规则，查看线路、端口与用量](assets/hl-panel-rules.webp)](assets/hl-panel-rules.webp) | [![设备探针，查看机器负载、限额与连通性](assets/hl-panel-probe.webp)](assets/hl-panel-probe.webp) |

<p align="center"><sub>正式版界面 · 示例数据 · 点击图片查看大图</sub></p>

## 一组节点，一个域名

假设香港组有 3 台 VPS，用户统一连接 `hk.example.com`。你只需在面板里创建一次规则，就能看到组内各台节点的应用结果。以后扩容，新机器入组后会收到这组规则，用户仍可使用原来的订阅地址。

<table>
  <thead><tr><th width="154">功能</th><th width="696">使用场景</th></tr></thead>
  <tbody>
    <tr><td align="center"><strong>转发</strong></td><td>专线可用 TCP 透明转发，也可用 VLESS + Reality 入口搭配 SOCKS5 出口。</td></tr>
    <tr><td align="center"><strong>导入</strong></td><td>每行一条 SOCKS5，自动分配端口，支持按行编号、批量分组、暂停和恢复。</td></tr>
    <tr><td align="center"><strong>订阅</strong></td><td>单条线路可保存二维码，多条线路可合并订阅，也能导出链接或下载导入包。</td></tr>
    <tr><td align="center"><strong>权限</strong></td><td>为子账号指定设备组，分别设置规则数量、速率和总流量额度。</td></tr>
    <tr><td align="center"><strong>限额</strong></td><td>探针按机器统计上下行总量，达到限额后暂停该机转发，手动清零后恢复。</td></tr>
    <tr><td align="center"><strong>容灾</strong></td><td>启用 <a href="deploy/dns-authority.md">自建 DNS</a> 后，面板自动从解析中摘除故障入口，确认恢复后重新加入。</td></tr>
  </tbody>
</table>

<details>
<summary><strong>批量导入后，线路怎么编号？</strong></summary>

在 **转发规则 → 批量创建** 里填写规则名称 `香港专线`，勾选 **按导入顺序编号**，起始编号设为 `1`。按顺序粘贴 10 条 SOCKS5 后，第一行对应「香港专线1」，第二行对应「香港专线2」，依次到「香港专线10」。

确认节点已应用配置，再勾选需要交付的规则，点击 **导出链接**，选择节点链接或订阅链接。

</details>

<details>
<summary><strong>5 TB 的机器怎么预留 200 GB？</strong></summary>

打开 **设备探针 → 限额**，设为 `4.8 TB`。这里按 1 TB = 1000 GB 计量，上传和下载合并计算。如果本期已消耗部分流量，首次设置时填入机房显示的已用量。

达到阈值后，面板撤回该机的转发配置，并将它移出可选节点。等机房进入新计费周期，点击 **清零并恢复**。探针按间隔采样，速率越高，建议预留的流量越多。

</details>

<details>
<summary><strong>入口掉线，需要换订阅吗？</strong></summary>

使用设备组域名时，先完成一次 NS 委派，在 **设备组 → 灾容切换** 中开启自动登记，并确保组内有其他可用节点。面板确认某个入口异常后，会从解析中撤下它的 IP。

域名和订阅地址可以保持不变。旧连接中断后需要重新连接，切换速度也受 DNS 缓存影响。只有一台入口时，请先补充备用节点。

</details>

## 快速开始

推荐使用 **Debian 12+** 或 **Ubuntu 22.04+** 的 `x86_64` 服务器。

> 免费版每个面板支持 **1 个设备组、2 条规则**，暂停的规则也计入额度。

### 1. 安装面板

将管理域名的 A 记录直接指向面板公网 IPv4，不设 AAAA 记录，放行 TCP 80 和 443。

<details>
<summary><strong>一键安装命令</strong>（仅限新装）</summary>

在面板服务器上以 root 执行，按提示填写管理域名和管理员信息。安装完成后，打开终端显示的 HTTPS 地址登录。

```bash
(set +x; set -e; test "$(id -u)" = 0 || { echo '请使用 root 执行' >&2; exit 1; }; p=''; command -v curl >/dev/null 2>&1 || p='curl'; test -s /etc/ssl/certs/ca-certificates.crt || p="$p ca-certificates"; if test -n "$p"; then command -v apt-get >/dev/null 2>&1 || { echo '请先安装 curl 和 ca-certificates' >&2; exit 1; }; export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l; apt-get -qq -o Acquire::Retries=2 update; apt-get -qq -o DPkg::Lock::Timeout=60 --reinstall install -y --no-install-recommends $p; fi; f=$(mktemp); trap 'rm -f -- "$f"' EXIT; curl -fsSL --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 15 --max-time 60 https://raw.githubusercontent.com/Aurelian-HL/HL-Panel/main/install.sh -o "$f"; bash -n "$f"; bash "$f")
```

</details>

### 2. 安装节点并入组

创建设备组，打开 **对接 → 自动探测线路**。为每台节点单独生成命令，在对应机器上以 root 执行。

### 3. 创建第一条规则

在 **转发规则 → 添加规则** 中选择入口组，填写目标并放行业务端口。节点应用配置后，扫码或导入订阅测试连接。

## 更新与排障

<details>
<summary><strong>更新已有面板或节点</strong></summary>

先备份面板数据和配置。面板与节点分开更新，节点更新会中断当前连接，建议逐台操作并验证转发。

**面板**　从首页更新，或在面板机上以 root 执行

```bash
curl -fsSL https://raw.githubusercontent.com/Aurelian-HL/HL-Panel/main/update.sh | bash
```

**节点**　从设备探针更新，或在节点机上以 root 执行

```bash
curl -fsSL https://raw.githubusercontent.com/Aurelian-HL/HL-Panel/main/update-node.sh | bash
```

手动下载请选择 `hl-panel-linux-amd64.tar.gz`，GitHub 自动生成的 Source code 不含安装包。

</details>

<details>
<summary><strong>节点在线，线路却连不上？</strong></summary>

1. 查看规则状态和节点应用回执，核对域名解析是否指向预期入口。
2. 检查实际业务端口的监听、云安全组和系统防火墙。
3. 从入口节点核对目标服务是否可达、SOCKS5 认证是否成功，最后用客户端验证。

反馈时请附面板与节点版本、发生时间和脱敏日志。请勿公开密码、令牌或订阅地址。

</details>

---

<p align="center">
  <a href="https://github.com/Aurelian-HL/HL-Panel/issues">问题反馈</a> ·
  <a href="deploy/dns-authority.md">DNS 指南</a> ·
  <a href="https://github.com/Aurelian-HL/HL-Panel/releases">历史版本</a>
</p>

<p align="center"><sub>仅供学习与合法授权使用。感谢 <a href="https://github.com/XTLS/Xray-core">Xray-core</a> 和 <a href="https://github.com/go-gost/gost">GOST</a>，随包组件保留各自的许可证。</sub></p>

<!-- hl-panel:release-links-only -->
