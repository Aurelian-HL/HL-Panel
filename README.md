<h1 align="center">HL-Panel</h1>

<p align="center"><strong>一个面板，管理多台 VPS</strong></p>

<p align="center">
  <a href="https://cscs.hfjl.top/">在线演示</a> ·
  <a href="#快速开始">安装</a> ·
  <a href="https://github.com/Aurelian-HL/HL-Panel/releases/latest">最新版</a> ·
  <a href="https://github.com/Aurelian-HL/HL-Panel/releases">更新记录</a>
</p>

- **线路管理**　按组下发专线 TCP 透明转发规则，也支持 VLESS + Reality 入口搭配 SOCKS5 出口。
- **批量开通**　按行导入 SOCKS5，可按顺序编号，生成订阅链接和二维码。
- **设备探针**　查看节点负载和上下行流量，按节点设置限额。
- **故障切换**　完成 NS 委派并启用 [自建 DNS](deploy/dns-authority.md) 后，自动摘除故障入口，恢复后重新加入。

## 快速开始

支持 Debian 12+ 和 Ubuntu 22.04+（x86_64）。免费版全站 **1 个设备组、2 条规则**，含暂停的规则。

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

### 3. 创建规则并使用

在 **转发规则** 中选择入口组，填写目标并放行业务端口。节点应用配置后，扫码或导入订阅测试连接。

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

1. 检查节点是否已应用最新规则，确认域名解析到预期的入口 IP。
2. 核对节点监听端口、云安全组和系统防火墙，再检查目标服务或 SOCKS5 认证。
3. 故障切换后，DNS 缓存可能还保留旧地址。确认解析更新后重新连接。

提交问题时请附版本、发生时间和脱敏日志。请勿公开密码、令牌或订阅地址。

</details>

---

[问题反馈](https://github.com/Aurelian-HL/HL-Panel/issues) · 仅供学习与合法授权使用。感谢 [Xray-core](https://github.com/XTLS/Xray-core) 和 [GOST](https://github.com/go-gost/gost)，随包组件保留各自的许可证。

<!-- hl-panel:release-links-only -->
