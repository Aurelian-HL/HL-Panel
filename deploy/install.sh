#!/usr/bin/env bash
set -Eeuo pipefail
set +x

REPOSITORY="${HL_PANEL_REPOSITORY:-Aurelian-HL/HL-Panel}"
VERSION="latest"
ARCHIVE_FILE=""
DOMAIN="hl-panel.invalid"
DOMAIN_EXPLICIT=false
HOSTED_DOMAIN=""
HOSTED_DOMAIN_EXPLICIT=false
ADMIN_USERNAME="admin"
ADMIN_USERNAME_EXPLICIT=false
ADMIN_DEFAULT_PASSWORD=false
PASSWORD_STDIN=false
MIGRATION_RECEIVER=""
EMAIL=""
PUBLIC_IP=""
DNS_LISTEN_IP=""
DNS_CONFIG_DIR="/etc/hl-panel-dns"
DNS_STATE_DIR="/var/lib/hl-panel-dns"
API_PORT="8080"
IP_HTTPS_PORT="8443"
LICENSE_ISSUER_URL=""
LICENSE_CODE_FILE=""
LICENSE_TIER=""
LICENSE_STATE_DIR="/var/lib/hl-panel-license"
LICENSE_DOMAIN=""
LICENSE_INSTANCE_ID=""
INSTALL_ROOT="/opt/hl-panel"
CONFIG_DIR="/etc/hl-panel"
STATE_DIR="/var/lib/hl-panel"
NGINX_AVAILABLE="/etc/nginx/sites-available/hl-panel.conf"
NGINX_ENABLED="/etc/nginx/sites-enabled/hl-panel.conf"
ACME_WEBROOT="/var/lib/hl-panel-acme"
RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
WORK_DIR=""

log() { printf '[HL-panel] %s\n' "$*"; }
fail() { printf '[HL-panel] 错误：%s\n' "$*" >&2; exit 1; }

prepare_local_archive() {
  [[ -f "$ARCHIVE_FILE" && ! -L "$ARCHIVE_FILE" ]] || fail "本地安装包必须是普通文件"
  [[ -f "$ARCHIVE_FILE.sha256" && ! -L "$ARCHIVE_FILE.sha256" ]] || fail "本地安装包缺少普通 SHA256 文件"
  cp -- "$ARCHIVE_FILE" "$ARCHIVE"
  cp -- "$ARCHIVE_FILE.sha256" "$ARCHIVE.sha256"
}

check_nginx_capabilities() {
  local probe_dir module_include=""
  probe_dir="$(mktemp -d /tmp/hl-panel-nginx-check.XXXXXX)" || fail "无法创建 Nginx 检查目录"
  if [[ -d /etc/nginx/modules-enabled ]]; then
    module_include='include /etc/nginx/modules-enabled/*.conf;'
  fi
  # Parse an isolated configuration; never bind ports or reload existing sites.
  cat > "$probe_dir/nginx.conf" <<EOF
$module_include
error_log stderr;
pid $probe_dir/nginx.pid;
events {}
http {
  access_log off;
  client_body_temp_path $probe_dir/client;
  proxy_temp_path $probe_dir/proxy;
  limit_req_zone \$binary_remote_addr zone=hl_panel_probe:1m rate=5r/m;
  ssl_protocols TLSv1.2 TLSv1.3;
  server {
    listen 127.0.0.1:19993 http2;
    location / {
      limit_req zone=hl_panel_probe burst=4 nodelay;
      limit_req_status 429;
      proxy_pass http://127.0.0.1:19994;
    }
  }
}
EOF
  # Distro load_module paths are relative to Nginx's compiled prefix.
  if ! NGINX_CHECK_OUTPUT="$(nginx -t -c "$probe_dir/nginx.conf" 2>&1)"; then
    rm -rf -- "$probe_dir"
    return 1
  fi
  rm -rf -- "$probe_dir"
  log "Nginx 模块检查通过（登录限流、SSL、HTTP/2、反向代理）"
}

ensure_nginx_compatibility() {
  local nginx_binary backup_dir active_before=false enabled_before adaptation_ok=false
  if check_nginx_capabilities; then return 0; fi
  nginx_binary="$(command -v nginx)"
  if ! dpkg-query -S "$nginx_binary" 2>/dev/null | grep -Fxq "nginx-light: $nginx_binary"; then
    printf '%s\n' "$NGINX_CHECK_OUTPUT" >&2
    fail "现有 Nginx 不满足面板模块要求，且不是可自动适配的发行版 nginx-light；请安装支持限流、SSL、HTTP/2 和代理的版本后重试。尚未创建面板文件或数据库。"
  fi
  log "检测到 nginx-light 模块不足，自动适配为 nginx-core，保留现有站点配置"
  systemctl is-active --quiet nginx && active_before=true || true
  enabled_before="$(systemctl is-enabled nginx 2>/dev/null || true)"
  install -d -o root -g root -m 0700 /var/backups/hl-panel
  backup_dir="$(mktemp -d /var/backups/hl-panel/nginx-adapt.XXXXXX)"
  chmod 0700 "$backup_dir"
  tar -C / -cpf "$backup_dir/nginx-config.tar" etc/nginx
  dpkg-query -W 'nginx*' 'libnginx*' > "$backup_dir/package-versions.txt" 2>/dev/null || true
  {
    printf '#!/usr/bin/env bash\nset -Eeuo pipefail\n'
    declare -f log
    declare -f restore_unit_state
    printf 'active_before=%q\nenabled_before=%q\n' "$active_before" "$enabled_before"
    cat <<'ROLLBACK'
backup_dir="$(cd -- "$(dirname -- "$0")" && pwd)"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y --no-install-recommends -o Dpkg::Options::=--force-confold nginx-light
if [[ -d /etc/nginx && ! -e "$backup_dir/failed-nginx-config" ]]; then
  mv /etc/nginx "$backup_dir/failed-nginx-config"
fi
tar -C / -xpf "$backup_dir/nginx-config.tar"
nginx -t
systemctl stop nginx
restore_unit_state nginx "$active_before" "$enabled_before"
if [[ "$active_before" == true ]]; then systemctl is-active --quiet nginx; fi
ROLLBACK
  } > "$backup_dir/rollback.sh"
  chmod 0700 "$backup_dir/rollback.sh"
  log "Nginx 适配备份：$backup_dir"
  if apt-get install -y --no-install-recommends -o Dpkg::Options::=--force-confold nginx-core \
    && check_nginx_capabilities && nginx -t; then
    if [[ "$active_before" == true ]]; then
      if systemctl restart nginx && systemctl is-active --quiet nginx; then adaptation_ok=true; fi
    else
      adaptation_ok=true
    fi
  fi
  if [[ "$adaptation_ok" == true ]]; then
    restore_unit_state nginx "$active_before" "$enabled_before"
    log "Nginx 自动适配完成，原站点配置已保留，继续安装面板"
    return 0
  fi
  log "Nginx 适配失败，正在恢复原软件包类型、站点配置和服务状态"
  if bash "$backup_dir/rollback.sh"; then
    fail "Nginx 适配未成功，已恢复原站点；备份位于 $backup_dir。请检查软件源或上方错误后重试。"
  fi
  fail "Nginx 自动恢复未完成；备份位于 $backup_dir，恢复命令：bash $backup_dir/rollback.sh"
}

resolve_domain_records() {
  python3 - "$DOMAIN" "$1" <<'PY'
import socket
import sys

domain, record_type = sys.argv[1:]
family = socket.AF_INET if record_type == "A" else socket.AF_INET6
try:
    # Explicit family and flags=0 prevent synthesizing IPv4-mapped AAAA records.
    answers = socket.getaddrinfo(domain, None, family, socket.SOCK_STREAM, 0, 0)
except socket.gaierror as error:
    no_records = {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}
    if error.errno not in no_records:
        print(f"[HL-panel DNS] {domain} {record_type} 查询失败：{error}", file=sys.stderr)
        sys.exit(1)
    answers = []
print("\n".join(sorted({answer[4][0] for answer in answers})))
PY
}

read_install_domains() {
  if [[ "$DOMAIN_EXPLICIT" != true ]]; then
    read -r -p "设置面板访问域名 [登录与授权，必填]：" DOMAIN_INPUT </dev/tty
    DOMAIN="$DOMAIN_INPUT"
    unset DOMAIN_INPUT
  fi
  [[ "$DOMAIN" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$ ]] || fail "面板访问域名格式无效"
  if [[ "$PASSWORD_STDIN" != true && "$HOSTED_DOMAIN_EXPLICIT" != true ]]; then
    read -r -p "准备交给面板托管的根域 [可选，如 example.com；回车后在网页填写]：" HOSTED_DOMAIN </dev/tty
  fi
  if [[ -n "$HOSTED_DOMAIN" ]]; then
    ((${#HOSTED_DOMAIN} <= 253)) && [[ "$HOSTED_DOMAIN" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$ ]] || fail "托管根域格式无效"
    HOSTED_DOMAIN="${HOSTED_DOMAIN,,}"
  fi
}

show_domain_setup() {
  log "面板访问域名（登录与授权）：$DOMAIN"
  log "请在当前解析商添加 A 记录：完整记录名 $DOMAIN，记录值 $PUBLIC_IP；放行公网 TCP 80、443"
  if [[ -n "$HOSTED_DOMAIN" ]]; then
    log "准备托管的根域：$HOSTED_DOMAIN；安装后在网页向导确认并保存"
  else
    log "托管根域可在首次进入网页时填写"
  fi
  log "整域接入时，网页会列出本机真实 NS 和接入检查；检查通过后在域名注册商完成一次 NS 设置"
}

usage() {
  cat <<'EOF'
用法：install.sh [--repo OWNER/REPOSITORY] [--version TAG|latest]
                 [--domain DOMAIN] [--hosted-domain ROOT_DOMAIN] [--public-ip IPv4] [--api-port PORT]
                 [--ip-https-port PORT]
                 [--admin-username NAME] [--email EMAIL] [--password-stdin]
                 [--license-tier free|licensed] [--license-code-file /root/hl-license-code]

选项：
  --repo              GitHub 仓库；默认 Aurelian-HL/HL-Panel
  --archive-file      使用本地构建包，需同时提供同名 .sha256 文件
  --version           发布标签；默认 latest
  --domain            面板访问域名，用于登录与授权；必填，未指定时在终端询问
  --hosted-domain     待托管根域，可选；首次网页向导预填，确认后接管
  --public-ip         指定本机公网 IPv4；自动检测失败时必须提供
  --dns-listen-ip     DNS 本机监听 IPv4，可选；默认选择公网 IP 或 NAT 对应网卡
  --api-port          API 本机监听端口；默认 8080，已有服务占用时可指定 8081
  --ip-https-port     IP HTTPS 独立监听端口；默认 8443，不得使用 80、443 或 API 端口
  --admin-username    首次管理员账号；默认 admin
  --email             Let's Encrypt 证书通知邮箱，可选
  --password-stdin    从标准输入读取一行管理员密码；须明确指定域名和账号
  --license-tier      默认免费 free，自动验证并登记 HT；licensed 使用 HT 授权码
  --license-code-file  正式授权从受限文件读取授权码；licensed 省略文件时在终端隐藏输入
  --migration-receiver TASK_ID  自动迁移专用：首次启动前隔离新机业务写入
  -h, --help          显示帮助

免费安装无需授权码或 TXT；管理域名须指向本机且公网 80 端口可访问。
正式授权使用 HT 授权码并验证 DNS TXT；授权信任由发行包固定。
安装只创建 HL-panel 独立实例，不导入或删除其他面板数据。
安装会询问管理员账号、密码；回车采用 admin / 123456。
交互安装可填写待托管根域，回车留待网页填写；--password-stdin 不增加交互询问。
面板访问域先添加指向本机的 A 记录；整域托管的首次 NS 设置由网页向导核验后完成。
使用默认密码时首次登录必须在个人中心修改；自定义密码至少 8 个字符。
EOF
}

while (($#)); do
  case "$1" in
    --repo) (($# >= 2)) || fail "--repo 缺少参数"; REPOSITORY="$2"; shift 2 ;;
    --version) (($# >= 2)) || fail "--version 缺少参数"; VERSION="$2"; shift 2 ;;
    --archive-file) (($# >= 2)) || fail "--archive-file 缺少参数"; ARCHIVE_FILE="$2"; shift 2 ;;
    --domain) (($# >= 2)) || fail "--domain 缺少参数"; DOMAIN="$2"; DOMAIN_EXPLICIT=true; shift 2 ;;
    --hosted-domain) (($# >= 2)) || fail "--hosted-domain 缺少参数"; HOSTED_DOMAIN="$2"; HOSTED_DOMAIN_EXPLICIT=true; shift 2 ;;
    --public-ip) (($# >= 2)) || fail "--public-ip 缺少参数"; PUBLIC_IP="$2"; shift 2 ;;
    --dns-listen-ip) (($# >= 2)) || fail "--dns-listen-ip 缺少参数"; DNS_LISTEN_IP="$2"; shift 2 ;;
    --api-port) (($# >= 2)) || fail "--api-port 缺少参数"; API_PORT="$2"; shift 2 ;;
    --ip-https-port) (($# >= 2)) || fail "--ip-https-port 缺少参数"; IP_HTTPS_PORT="$2"; shift 2 ;;
    --admin-username) (($# >= 2)) || fail "--admin-username 缺少参数"; ADMIN_USERNAME="$2"; ADMIN_USERNAME_EXPLICIT=true; shift 2 ;;
    --email) (($# >= 2)) || fail "--email 缺少参数"; EMAIL="$2"; shift 2 ;;
    --password-stdin) PASSWORD_STDIN=true; shift ;;
    --license-code-file) (($# >= 2)) || fail "--license-code-file 缺少参数"; LICENSE_CODE_FILE="$2"; shift 2 ;;
    --license-tier) (($# >= 2)) || fail "--license-tier 缺少参数"; LICENSE_TIER="$2"; shift 2 ;;
    --license-issuer|--license-code|--license-domain|--license-instance-id) fail "旧授权参数已停用；请使用 --domain 和 --license-code-file，签发服务由正式发行包固定" ;;
    --migration-receiver) (($# >= 2)) || fail "--migration-receiver 缺少参数"; MIGRATION_RECEIVER="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) fail "未知参数：$1" ;;
  esac
done

normalize_port() {
  local option="$1" value="$2" port
  [[ "$value" =~ ^[0-9]{1,5}$ ]] || fail "$option 必须是 1 到 65535 的十进制 TCP 端口"
  port="$((10#$value))"
  ((port >= 1 && port <= 65535)) || fail "$option 必须是 1 到 65535 的十进制 TCP 端口"
  printf '%d\n' "$port"
}
API_PORT="$(normalize_port --api-port "$API_PORT")"
IP_HTTPS_PORT="$(normalize_port --ip-https-port "$IP_HTTPS_PORT")"
((IP_HTTPS_PORT != 80 && IP_HTTPS_PORT != 443)) || fail "--ip-https-port 不得使用 80 或 443；请使用独立端口（默认 8443）"
((IP_HTTPS_PORT != API_PORT)) || fail "--ip-https-port 不得与 --api-port 相同"
((IP_HTTPS_PORT != 53)) || fail "--ip-https-port 不得占用权威 DNS 的 TCP 53 端口"
check_tcp_port_available() {
  local port="$1" option="$2" example="$3" port_hex occupied
  local socket_files=(/proc/net/tcp)
  [[ -r /proc/net/tcp ]] || fail "无法读取本机 TCP 监听状态；未执行安装"
  if [[ -r /proc/net/tcp6 ]]; then socket_files+=(/proc/net/tcp6); fi
  printf -v port_hex '%04X' "$port"
  occupied="$(awk -v port_hex="$port_hex" '
    $4 == "0A" {
      split($2, address, ":")
      if (toupper(address[2]) == port_hex) { print $2; exit }
    }
  ' "${socket_files[@]}")" || fail "读取本机 TCP 监听状态失败；未执行安装"
  [[ -z "$occupied" ]] || fail "TCP 端口 $port 已被其他服务监听；不会停止现有服务，请用 $option 指定空闲端口（例如 $example）"
}
check_api_port_available() { check_tcp_port_available "$API_PORT" --api-port 8081; }
check_ip_https_port_available() { check_tcp_port_available "$IP_HTTPS_PORT" --ip-https-port 9443; }
[[ $EUID -eq 0 ]] || fail "请使用 root 运行，例如 curl ... | sudo bash"
check_api_port_available
check_ip_https_port_available
command -v flock >/dev/null 2>&1 || fail "缺少 flock；请先安装 util-linux"
exec {INSTALL_LOCK_FD}>/run/lock/hl-panel-install.lock
flock -n "$INSTALL_LOCK_FD" || fail "检测到另一份 HL-panel 安装正在运行"
[[ -n "$REPOSITORY" ]] || fail "未配置 GitHub 仓库；请通过 --repo OWNER/REPOSITORY 指定"
[[ "$REPOSITORY" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || fail "GitHub 仓库格式应为 OWNER/REPOSITORY"
[[ "$VERSION" == "latest" || "$VERSION" =~ ^[A-Za-z0-9._-]+$ ]] || fail "版本标签格式无效"
[[ "$DOMAIN" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$ ]] || fail "域名格式无效"
if [[ "$HOSTED_DOMAIN_EXPLICIT" == true ]]; then
  [[ -n "$HOSTED_DOMAIN" && ${#HOSTED_DOMAIN} -le 253 && "$HOSTED_DOMAIN" =~ ^([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$ ]] || fail "托管根域格式无效"
fi
[[ "$ADMIN_USERNAME" =~ ^[A-Za-z0-9._@-]{1,128}$ ]] || fail "管理员账号仅支持字母、数字、点、下划线、@ 和连字符"
[[ -z "$EMAIL" || "$EMAIL" =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]] || fail "邮箱格式无效"
valid_public_ipv4() {
  local address="$1" a b c d octet
  [[ "$address" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || return 1
  IFS=. read -r a b c d <<<"$address"
  for octet in "$a" "$b" "$c" "$d"; do
    ((10#$octet <= 255)) || return 1
  done
  ((10#$a > 0 && 10#$a < 224)) || return 1
  ((10#$a != 10 && 10#$a != 127)) || return 1
  ((10#$a != 169 || 10#$b != 254)) || return 1
  ((10#$a != 172 || 10#$b < 16 || 10#$b > 31)) || return 1
  ((10#$a != 192 || 10#$b != 168)) || return 1
  ((10#$a != 100 || 10#$b < 64 || 10#$b > 127)) || return 1
  ((10#$a != 192 || 10#$b != 0 || (10#$c != 0 && 10#$c != 2))) || return 1
  ((10#$a != 198 || (10#$b != 18 && 10#$b != 19))) || return 1
  ((10#$a != 198 || 10#$b != 51 || 10#$c != 100)) || return 1
  ((10#$a != 203 || 10#$b != 0 || 10#$c != 113)) || return 1
  return 0
}
if [[ -n "$PUBLIC_IP" ]]; then
  valid_public_ipv4 "$PUBLIC_IP" || fail "--public-ip 必须是公网 IPv4 地址"
fi
if ! command -v apt-get >/dev/null 2>&1; then fail "当前仅支持 Debian/Ubuntu 的 apt 安装流程"; fi
if [[ ! -r /etc/os-release ]] || ! grep -Eq '^(ID=debian|ID=ubuntu|ID_LIKE=.*debian)' /etc/os-release; then
  fail "当前系统不是受支持的 Debian/Ubuntu"
fi
ARCH="$(uname -m)"
[[ "$ARCH" == "x86_64" ]] || fail "当前版本只提供 Linux amd64，检测到 $ARCH"
id hlpanel >/dev/null 2>&1 && fail "系统账号 hlpanel 已存在；安装器不会接管它"
id hl-dns >/dev/null 2>&1 && fail "系统账号 hl-dns 已存在；请保留其现有 DNS 服务并检查安装目标"
if getent group hl-dns >/dev/null 2>&1; then fail "系统组 hl-dns 已存在；请检查现有 DNS 安装"; fi

if [[ "$PASSWORD_STDIN" == true ]]; then
  [[ "$DOMAIN_EXPLICIT" == true && "$ADMIN_USERNAME_EXPLICIT" == true ]] || fail "--password-stdin 需要明确指定 --domain 和 --admin-username"
else
  [[ -r /dev/tty && -w /dev/tty ]] || fail "安装需要交互式终端，以安全接收管理员密码"
fi
[[ -z "$MIGRATION_RECEIVER" || "$MIGRATION_RECEIVER" =~ ^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$ ]] || fail "迁移任务编号无效"
[[ -z "$MIGRATION_RECEIVER" || "$PASSWORD_STDIN" == true ]] || fail "迁移接收端需要 --password-stdin"
[[ ! -e "$INSTALL_ROOT" && ! -L "$INSTALL_ROOT" ]] || fail "$INSTALL_ROOT 已存在；为保护现有数据，安装器不会覆盖它"
[[ ! -e "$CONFIG_DIR" && ! -L "$CONFIG_DIR" ]] || fail "$CONFIG_DIR 已存在；为保护现有配置，安装器不会覆盖它"
[[ ! -e "$STATE_DIR" && ! -L "$STATE_DIR" ]] || fail "$STATE_DIR 已存在；为保护现有数据，安装器不会覆盖它"
for existing_path in "$DNS_CONFIG_DIR" "$DNS_STATE_DIR" /etc/systemd/system/hl-panel-dns-authority.service; do
  [[ ! -e "$existing_path" && ! -L "$existing_path" ]] || fail "已有 DNS 安装路径 $existing_path，请检查安装目标"
done
[[ ! -e "$ACME_WEBROOT" && ! -L "$ACME_WEBROOT" ]] || fail "$ACME_WEBROOT 已存在；为保护现有文件，安装器不会覆盖它"
[[ ! -e "$NGINX_AVAILABLE" && ! -L "$NGINX_AVAILABLE" && ! -e "$NGINX_ENABLED" && ! -L "$NGINX_ENABLED" ]] || fail "检测到已有 HL-panel Nginx 配置，未做任何覆盖"
[[ ! -e /etc/systemd/system/hl-panel-control-api.service && ! -L /etc/systemd/system/hl-panel-control-api.service ]] || fail "检测到已有 HL-panel 服务，未做任何覆盖"
for existing_path in \
  /etc/nginx/conf.d/hl-panel-rate-limit.conf \
  /etc/nginx/snippets/hl-panel-security-headers.conf \
  /etc/nginx/snippets/hl-panel-api-proxy.conf \
  /etc/nginx/snippets/hl-panel-migration-proxy.conf \
  /etc/nginx/snippets/hl-panel-app-locations.conf \
  /usr/local/sbin/hl-panel-enable-domain-tls \
  /usr/local/sbin/hl-panel-update \
  /usr/local/sbin/hl-panel-configure-reality \
  /etc/letsencrypt/renewal-hooks/deploy/hl-panel-copy-certificate; do
  [[ ! -e "$existing_path" && ! -L "$existing_path" ]] || fail "检测到已有 HL-panel 文件 $existing_path，未做任何覆盖"
done

check_database_names() {
  id postgres >/dev/null 2>&1 || return 0
  command -v psql >/dev/null 2>&1 || return 0
  if runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_roles WHERE rolname = 'hl_panel_app'" 2>/dev/null | grep -qx 1; then
    fail "PostgreSQL 已有 hl_panel_app 角色；安装器不会复用或重置既有数据库"
  fi
  if runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_database WHERE datname = 'hl_panel_control'" 2>/dev/null | grep -qx 1; then
    fail "PostgreSQL 已有 hl_panel_control 数据库；安装器不会复用或重置既有数据库"
  fi
}
check_database_names
command -v systemctl >/dev/null 2>&1 || fail "缺少 systemctl；当前系统不支持 systemd 服务管理"

ensure_time_synchronization() {
  local synchronized provider unit
  if ! command -v timedatectl >/dev/null 2>&1; then
    log "警告：系统没有 timedatectl，无法自动确认时间同步；请手动配置 NTP"
    return 0
  fi
  synchronized="$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)"
  if [[ "$synchronized" == yes ]]; then
    log "系统时间已同步（NTP）"
    return 0
  fi
  timedatectl set-ntp true >/dev/null 2>&1 || true
  provider=""
  for unit in systemd-timesyncd.service chrony.service ntp.service; do
    if systemctl list-unit-files "$unit" --no-legend 2>/dev/null | awk '{print $1}' | grep -Fxq "$unit"; then
      provider="$unit"
      break
    fi
  done
  if [[ -z "$provider" ]]; then
    log "警告：未找到可用的 NTP 服务，安装继续；请安装 systemd-timesyncd 或 chrony 后执行 timedatectl set-ntp true"
    return 0
  fi
  systemctl enable --now "$provider" >/dev/null 2>&1 || log "警告：无法启动 $provider，安装继续；请检查 systemd 服务状态"
  for _ in {1..12}; do
    synchronized="$(timedatectl show -p NTPSynchronized --value 2>/dev/null || true)"
    if [[ "$synchronized" == yes ]]; then
      log "系统时间同步已启用：$provider"
      return 0
    fi
    sleep 1
  done
  log "警告：$provider 尚未报告已同步；安装继续，但 TLS、节点租约和订阅有效期可能受时钟漂移影响"
}

POSTGRESQL_ACTIVE_BEFORE=false
NGINX_ACTIVE_BEFORE=false
POSTGRESQL_ENABLED_BEFORE="$(systemctl is-enabled postgresql 2>/dev/null || true)"
NGINX_ENABLED_BEFORE="$(systemctl is-enabled nginx 2>/dev/null || true)"
systemctl is-active --quiet postgresql && POSTGRESQL_ACTIVE_BEFORE=true || true
systemctl is-active --quiet nginx && NGINX_ACTIVE_BEFORE=true || true

declare -A OWNED_FILES=()
declare -A OWNED_SYMLINKS=()
install_new_file() {
  local source_file="$1" destination="$2" owner="$3" group="$4" mode="$5"
  local destination_dir temp_file digest
  destination_dir="$(dirname -- "$destination")"
  [[ -d "$destination_dir" && ! -L "$destination_dir" ]] || fail "安装目标目录不存在或是链接：$destination_dir"
  temp_file="$(mktemp "$destination_dir/.hl-panel-install.XXXXXX")"
  if ! install -o "$owner" -g "$group" -m "$mode" "$source_file" "$temp_file"; then
    rm -f -- "$temp_file"
    return 1
  fi
  if ! ln -- "$temp_file" "$destination"; then
    rm -f -- "$temp_file"
    fail "文件路径在安装期间被占用：$destination"
  fi
  digest="$(sha256sum "$temp_file" | awk '{print $1}')"
  OWNED_FILES["$destination"]="$digest"
  rm -f -- "$temp_file"
}
remove_owned_files() {
  local path digest current_digest
  for path in "${!OWNED_SYMLINKS[@]}"; do
    [[ -L "$path" && "$(readlink -- "$path")" == "${OWNED_SYMLINKS[$path]}" ]] && rm -f -- "$path"
  done
  for path in "${!OWNED_FILES[@]}"; do
    [[ -f "$path" && ! -L "$path" ]] || continue
    digest="${OWNED_FILES[$path]}"
    current_digest="$(sha256sum -- "$path" 2>/dev/null | awk '{print $1}')"
    [[ "$current_digest" == "$digest" ]] && rm -f -- "$path"
  done
}

restore_unit_state() {
  local unit="$1" active_before="$2" enabled_before="$3"
  case "$enabled_before" in
    enabled) systemctl enable "$unit" >/dev/null 2>&1 || log "警告：无法恢复 $unit 的开机启用状态" ;;
    enabled-runtime) systemctl enable --runtime "$unit" >/dev/null 2>&1 || log "警告：无法恢复 $unit 的临时启用状态" ;;
    masked) systemctl mask "$unit" >/dev/null 2>&1 || log "警告：无法恢复 $unit 的屏蔽状态" ;;
    masked-runtime) systemctl mask --runtime "$unit" >/dev/null 2>&1 || log "警告：无法恢复 $unit 的临时屏蔽状态" ;;
    disabled|not-found|'') systemctl disable "$unit" >/dev/null 2>&1 || true ;;
  esac
  if [[ "$active_before" == true ]]; then
    systemctl start "$unit" >/dev/null 2>&1 || log "警告：无法恢复 $unit 的运行状态"
  else
    systemctl stop "$unit" >/dev/null 2>&1 || true
  fi
}

nginx_server_name_matches() {
  local host="${1,,}" name="$2" suffix prefix remainder regex regex_status nocasematch_was_set=false matched=false
  if [[ "$name" == '~*'* ]]; then
    regex="${name:2}"
    if ! shopt -q nocasematch; then
      shopt -s nocasematch
      nocasematch_was_set=true
    fi
  elif [[ "$name" == '~'* ]]; then
    regex="${name:1}"
  else
    regex=""
  fi
  if [[ "$name" == '~'* ]]; then
    if [[ "$host" =~ $regex ]]; then matched=true; else regex_status=$?; fi
    if [[ "$nocasematch_was_set" == true ]]; then shopt -u nocasematch; fi
    [[ "$matched" == true ]] && return 0
    ((regex_status == 2)) && return 0
    return 1
  fi
  name="${name,,}"
  if [[ "$name" == .* ]]; then
    suffix="${name#.}"
    [[ "$host" == "$suffix" || "$host" == *."$suffix" ]]
    return
  fi
  if [[ "$name" == \*.* ]]; then
    suffix="${name#*.}"
    [[ "$host" == *."$suffix" && "$host" != "$suffix" ]]
    return
  fi
  if [[ "$name" == *.\* ]]; then
    prefix="${name%.*}"
    [[ "$host" == "$prefix".* ]] || return 1
    remainder="${host#"$prefix".}"
    [[ -n "$remainder" ]]
    return
  fi
  if [[ "$name" == *\** ]]; then return 0; fi
  [[ "$host" == "$name" ]]
}

find_nginx_name_conflicts() {
  local line directive name target collecting=false
  directive=""
  NGINX_CONFLICTS=()
  while IFS= read -r line; do
    line="${line%%#*}"
    if [[ "$collecting" == false ]]; then
      [[ "$line" =~ ^[[:space:]]*server_name([[:space:]]|$)(.*)$ ]] || continue
      directive="${BASH_REMATCH[2]}"
      collecting=true
    else
      directive+=" $line"
    fi
    [[ "$directive" == *';'* ]] || continue
    directive="${directive%%;*}"
    for name in $directive; do
      name="${name#\"}"; name="${name%\"}"
      name="${name#\'}"; name="${name%\'}"
      for target in "$DOMAIN" "$PUBLIC_IP"; do
        if nginx_server_name_matches "$target" "$name"; then
          NGINX_CONFLICTS+=("$name matches $target")
        fi
      done
    done
    collecting=false
    directive=""
  done <<< "$1"
}

read_install_domains
if [[ "$ADMIN_USERNAME_EXPLICIT" != true ]]; then
  read -r -p "设置 HL-panel 管理员账号 [admin]：" ADMIN_USERNAME_INPUT </dev/tty
  ADMIN_USERNAME="${ADMIN_USERNAME_INPUT:-admin}"
  unset ADMIN_USERNAME_INPUT
fi
[[ "$ADMIN_USERNAME" =~ ^[A-Za-z0-9._@-]{1,128}$ ]] || fail "管理员账号仅支持字母、数字、点、下划线、@ 和连字符"
if [[ "$PASSWORD_STDIN" == true ]]; then
  IFS= read -r ADMIN_PASSWORD || fail "无法从标准输入读取管理员密码"
  [[ -n "$ADMIN_PASSWORD" && "$ADMIN_PASSWORD" != "123456" ]] || fail "自动安装必须设置非默认管理员密码"
else
  read -r -s -p "设置 HL-panel 管理员密码 [回车使用 123456]：" ADMIN_PASSWORD </dev/tty
  printf '\n' >/dev/tty
fi
if [[ -z "$ADMIN_PASSWORD" || "$ADMIN_PASSWORD" == "123456" ]]; then
  ADMIN_PASSWORD="123456"
  ADMIN_DEFAULT_PASSWORD=true
  log "初始密码：123456；首次登录后必须在个人中心修改密码"
else
  ((${#ADMIN_PASSWORD} >= 8 && ${#ADMIN_PASSWORD} <= 256)) || fail "自定义管理员密码需为 8 到 256 个字符"
  if [[ "$PASSWORD_STDIN" != true ]]; then
    read -r -s -p "再次输入管理员密码：" ADMIN_PASSWORD_CONFIRM </dev/tty
    printf '\n' >/dev/tty
    [[ "$ADMIN_PASSWORD" == "$ADMIN_PASSWORD_CONFIRM" ]] || fail "两次输入的管理员密码不一致"
    unset ADMIN_PASSWORD_CONFIRM
  fi
fi

ROLLBACK_REQUIRED=true
INSTALL_ROOT_CREATED=false
CONFIG_DIR_CREATED=false
STATE_DIR_CREATED=false
ACME_WEBROOT_CREATED=false
USER_CREATED=false
DB_ROLE_CREATED=false
DB_CREATE_STARTED=false
DB_CREATED=false
SYSTEMD_UNIT_CREATED=false
UPDATE_UNITS_CREATED=false
DNS_UNIT_CREATED=false
DNS_USER_CREATED=false
DNS_CONFIG_CREATED=false
DNS_STATE_CREATED=false
NGINX_RELOAD_ATTEMPTED=false
DB_OWNERSHIP_TOKEN=""
cleanup() {
  local status=$?
  trap - EXIT
  set +e
  if [[ "$ROLLBACK_REQUIRED" == true ]]; then
    log "安装未完成，正在撤销本次新建的 HL-panel 资源"
    if [[ "${DNS_UNIT_CREATED:-false}" == true ]]; then
      systemctl disable --now hl-panel-dns-authority.service >/dev/null 2>&1 || true
      systemctl stop hl-panel-dns-authority.service >/dev/null 2>&1 || true
    fi
    if [[ "$SYSTEMD_UNIT_CREATED" == true ]]; then
      systemctl disable --now hl-panel-control-api.service >/dev/null 2>&1 || true
      systemctl stop hl-panel-control-api.service >/dev/null 2>&1 || true
    fi
    if [[ "$UPDATE_UNITS_CREATED" == true ]]; then
      systemctl disable --now hl-panel-update.socket >/dev/null 2>&1 || true
      systemctl stop hl-panel-update.service >/dev/null 2>&1 || true
    fi
    remove_owned_files
    systemctl daemon-reload >/dev/null 2>&1 || true
    restore_unit_state nginx "$NGINX_ACTIVE_BEFORE" "$NGINX_ENABLED_BEFORE"
    if [[ "$NGINX_RELOAD_ATTEMPTED" == true ]] && command -v nginx >/dev/null 2>&1 && systemctl is-active --quiet nginx; then
      nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1 || true
    fi
    if [[ "$DB_CREATE_STARTED" == true ]]; then
      role_marker="$(runuser -u postgres -- psql -XAtqc "SELECT shobj_description(oid, 'pg_authid') FROM pg_roles WHERE rolname = 'hl_panel_app'" 2>/dev/null || true)"
      database_owner="$(runuser -u postgres -- psql -XAtqc "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'hl_panel_control'" 2>/dev/null || true)"
      # createdb succeeds only after the preflight confirmed the database did
      # not exist. The role marker and owner then identify this install even if
      # a later COMMENT or migration step failed before the database marker was
      # written. Never use an "empty database" heuristic: migrations can have
      # created tables before the installer reports an error.
      if [[ "$DB_CREATED" == true && -n "$DB_OWNERSHIP_TOKEN" && "$database_owner" == hl_panel_app && "$role_marker" == "HL-panel installer $DB_OWNERSHIP_TOKEN" ]]; then
        runuser -u postgres -- dropdb --if-exists hl_panel_control >/dev/null 2>&1 || log "警告：本次新建数据库 hl_panel_control 未能自动删除"
      fi
    fi
    if [[ "$DB_ROLE_CREATED" == true ]]; then
      if [[ -n "$DB_OWNERSHIP_TOKEN" ]] && runuser -u postgres -- psql -XAtqc "SELECT shobj_description(oid, 'pg_authid') FROM pg_roles WHERE rolname = 'hl_panel_app'" 2>/dev/null | grep -Fqx "HL-panel installer $DB_OWNERSHIP_TOKEN"; then
        runuser -u postgres -- dropuser --if-exists hl_panel_app >/dev/null 2>&1 || log "警告：本次新建角色 hl_panel_app 未能自动删除"
      fi
    fi
    # New machines had PostgreSQL stopped before installation. Keep it alive
    # until this install's marked database/role are removed, then restore it.
    restore_unit_state postgresql "$POSTGRESQL_ACTIVE_BEFORE" "$POSTGRESQL_ENABLED_BEFORE"
    if [[ "$CONFIG_DIR_CREATED" == true ]]; then rm -rf -- "$CONFIG_DIR"; fi
    if [[ "$STATE_DIR_CREATED" == true ]]; then rm -rf -- "$STATE_DIR"; fi
    if [[ "$ACME_WEBROOT_CREATED" == true ]]; then rm -rf -- "$ACME_WEBROOT"; fi
    if [[ "$INSTALL_ROOT_CREATED" == true ]]; then rm -rf -- "$INSTALL_ROOT"; fi
    if [[ "${DNS_CONFIG_CREATED:-false}" == true ]]; then rm -rf -- "$DNS_CONFIG_DIR"; fi
    if [[ "${DNS_STATE_CREATED:-false}" == true ]]; then rm -rf -- "$DNS_STATE_DIR"; fi
    if [[ "$USER_CREATED" == true ]]; then
      if declare -F license_state_permissions >/dev/null && [[ -d "$LICENSE_STATE_DIR" && ! -L "$LICENSE_STATE_DIR" ]]; then license_state_permissions "$LICENSE_STATE_DIR" root; fi
      userdel hlpanel >/dev/null 2>&1 || true
    fi
    if [[ "${DNS_USER_CREATED:-false}" == true ]]; then
      userdel hl-dns >/dev/null 2>&1 || true
      groupdel hl-dns >/dev/null 2>&1 || true
    fi
  fi
  if [[ -n "$WORK_DIR" && -d "$WORK_DIR" ]]; then
    rm -rf -- "$WORK_DIR"
  fi
  if [[ -n "${ADMIN_PASSWORD:-}" ]]; then unset ADMIN_PASSWORD; fi
  exit "$status"
}
trap cleanup EXIT
WORK_DIR="$(mktemp -d /tmp/hl-panel-install.XXXXXX)"

export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
log "安装运行依赖"
apt-get -o Acquire::Retries=2 update
TIME_SYNC_PACKAGE=""
if ! systemctl list-unit-files --type=service --no-legend 2>/dev/null \
  | awk '{print $1}' \
  | grep -Eq '^(systemd-timesyncd|chrony|ntp)\.service$'; then
  TIME_SYNC_PACKAGE="systemd-timesyncd"
fi
if command -v nginx >/dev/null 2>&1; then
  apt-get -o DPkg::Lock::Timeout=60 install -y --no-install-recommends ca-certificates curl openssl tar python3 certbot postgresql postgresql-client $TIME_SYNC_PACKAGE
else
  apt-get -o DPkg::Lock::Timeout=60 install -y --no-install-recommends ca-certificates curl openssl tar python3 nginx-core certbot postgresql postgresql-client $TIME_SYNC_PACKAGE
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else "需要 Python 3.9 或更新版本；尚未创建面板实例")'
ensure_time_synchronization
ensure_nginx_compatibility
systemctl enable --now postgresql
check_database_names

if [[ -z "$PUBLIC_IP" ]]; then
  PUBLIC_IP="$(curl --ipv4 --fail --silent --show-error --max-time 8 https://api.ipify.org 2>/dev/null || true)"
  valid_public_ipv4 "$PUBLIC_IP" || fail "无法确认本机公网 IPv4；请重新运行并传入 --public-ip 公网IPv4"
fi
show_domain_setup

[[ "$DOMAIN" != "hl-panel.invalid" ]] || fail "授权安装必须提供管理域名，不能仅使用 IP"
LICENSE_DOMAIN="$DOMAIN"

if [[ -x /usr/sbin/nginx ]]; then
  NGINX_CONFIG="$(/usr/sbin/nginx -T 2>/dev/null)" || fail "现有 Nginx 配置检查失败，未创建 HL-panel 文件"
  find_nginx_name_conflicts "$NGINX_CONFIG"
  if ((${#NGINX_CONFLICTS[@]})); then
    fail "现有 Nginx server_name 可能匹配目标域名或 IP：${NGINX_CONFLICTS[*]}"
  fi
fi

log "准备安装包并校验摘要"
ARCHIVE="$WORK_DIR/hl-panel-linux-amd64.tar.gz"
if [[ -n "$ARCHIVE_FILE" ]]; then
  prepare_local_archive
else
  if [[ "$VERSION" == "latest" ]]; then
    RELEASE_BASE="https://github.com/$REPOSITORY/releases/latest/download"
  else
    RELEASE_BASE="https://github.com/$REPOSITORY/releases/download/$VERSION"
  fi
  curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --retry 3 --connect-timeout 15 --max-time 300 --max-filesize 268435456 "$RELEASE_BASE/hl-panel-linux-amd64.tar.gz" -o "$ARCHIVE"
  curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --retry 3 --connect-timeout 15 --max-time 60 --max-filesize 4096 "$RELEASE_BASE/hl-panel-linux-amd64.tar.gz.sha256" -o "$ARCHIVE.sha256"
fi
EXPECTED_SHA="$(awk 'NR == 1 {print $1}' "$ARCHIVE.sha256")"
[[ "$EXPECTED_SHA" =~ ^[a-fA-F0-9]{64}$ ]] || fail "release SHA256 文件格式无效"
ACTUAL_SHA="$(sha256sum "$ARCHIVE" | awk '{print $1}')"
[[ "${ACTUAL_SHA,,}" == "${EXPECTED_SHA,,}" ]] || fail "release 压缩包 SHA256 不匹配"

mkdir -p "$WORK_DIR/release"
python3 - "$ARCHIVE" "$WORK_DIR/release" <<'PY'
import hashlib, pathlib, re, sys, tarfile
archive, target = map(pathlib.Path, sys.argv[1:])
def require(condition, message):
    if not condition: raise SystemExit(message)
def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024*1024), b''): h.update(block)
    return h.hexdigest()
require(archive.stat().st_size <= 256*1024*1024, '安装包过大；未创建面板实例')
names = set()
with tarfile.open(archive, 'r:gz') as source:
    total = 0
    entries = source.getmembers()
    require(len(entries) <= 20000, '安装包文件数量过多')
    for entry in entries:
        name = entry.name.removeprefix('./').rstrip('/')
        if name in ('', '.') and entry.isdir(): continue
        require(name and not name.startswith('/') and all(p not in ('', '.', '..') for p in name.split('/')) and ':' not in name and '\\' not in name, '安装包路径不安全')
        require(entry.isfile() or entry.isdir(), '安装包包含链接或特殊文件')
        require(name not in names, '安装包包含重复路径')
        names.add(name)
        total += entry.size
        require(total <= 1024*1024*1024, '安装包解压大小过大')
        entry.mode &= 0o777
        entry.uid = entry.gid = 0
        entry.uname = entry.gname = ''
    if sys.version_info >= (3,12): source.extractall(target, filter='data')
    else: source.extractall(target)
require((target/'SHA256SUMS').is_file(), '缺少文件校验清单')
verified = set()
for line in (target/'SHA256SUMS').read_text().splitlines():
    fields = line.split('  ', 1)
    require(len(fields) == 2, '文件摘要清单无效')
    expected, name = fields
    name = name.removeprefix('./')
    require(re.fullmatch('[0-9a-f]{64}', expected) and name in names and name not in verified, '文件摘要清单无效')
    require((target/name).is_file() and digest(target/name) == expected, '文件摘要校验失败')
    verified.add(name)
require({p.relative_to(target).as_posix() for p in target.rglob('*') if p.is_file()} == verified | {'SHA256SUMS'}, '存在未校验文件')
PY
RELEASE_DIR="$WORK_DIR/release"
[[ -x "$RELEASE_DIR/bin/control-api" ]] || fail "release 缺少 bin/control-api"
[[ -x "$RELEASE_DIR/bin/usage-migrate" ]] || fail "release 缺少 bin/usage-migrate"
[[ -x "$RELEASE_DIR/bin/edge-agent" ]] || fail "release 缺少 bin/edge-agent"
[[ -s "$RELEASE_DIR/web-admin/index.html" ]] || fail "release 缺少管理端页面"
grep -Fq '__HL_PANEL_IP_HTTPS_PORT__' "$RELEASE_DIR/deploy/nginx/hl-panel.conf.template" \
  || fail "所选 release 不支持独立 IP HTTPS 端口；请使用包含此功能的新版 release 和同标签 install.sh"

[[ -f "$RELEASE_DIR/deploy/activate-panel-license.sh" ]] || fail "所选发行包缺少授权安装组件"
source "$RELEASE_DIR/deploy/activate-panel-license.sh"
[[ -x "$RELEASE_DIR/bin/dns-authority" ]] || fail "所选发行包缺少 DNS 程序，请使用包含自动 DNS 安装的同标签新版"
[[ -f "$RELEASE_DIR/deploy/check-panel-dns.py" && -f "$RELEASE_DIR/deploy/systemd/hl-panel-dns-authority.service" ]] || fail "所选发行包缺少 DNS 安装组件"
DNS_LISTEN_IP="$(python3 "$RELEASE_DIR/deploy/check-panel-dns.py" select-address --public-ip "$PUBLIC_IP" --listen-ip "$DNS_LISTEN_IP")" || fail "DNS TCP/UDP 53 预检未通过，请核对上方端口或网卡信息"
if [[ -z "$LICENSE_TIER" ]]; then
  if [[ -n "$LICENSE_CODE_FILE" ]]; then LICENSE_TIER=licensed; else LICENSE_TIER=free; fi
fi
activate_panel_license "$RELEASE_DIR/bin/control-api" "$DOMAIN" "$LICENSE_STATE_DIR" "$LICENSE_CODE_FILE" "$LICENSE_TIER" true

log "创建 HL-panel 独立目录和服务账号"
useradd --system --home-dir "$STATE_DIR" --no-create-home --shell /usr/sbin/nologin hlpanel
USER_CREATED=true
useradd --system --user-group --home-dir "$DNS_STATE_DIR" --no-create-home --shell /usr/sbin/nologin hl-dns
DNS_USER_CREATED=true
usermod -a -G hl-dns hlpanel
mkdir "$DNS_CONFIG_DIR"
DNS_CONFIG_CREATED=true
chown root:hl-dns "$DNS_CONFIG_DIR"
chmod 0750 "$DNS_CONFIG_DIR"
mkdir "$DNS_STATE_DIR"
DNS_STATE_CREATED=true
chown hl-dns:hl-dns "$DNS_STATE_DIR"
chmod 0700 "$DNS_STATE_DIR"
openssl rand -hex 32 > "$WORK_DIR/dns-replica.token"
install_new_file "$WORK_DIR/dns-replica.token" "$DNS_CONFIG_DIR/replica.token" root hl-dns 0640
cat > "$WORK_DIR/dns-authority.env" <<EOF
HL_DNS_PANEL_URL=http://127.0.0.1:$API_PORT
HL_DNS_LISTEN=$DNS_LISTEN_IP:53
HL_DNS_NAMESERVER=${DOMAIN,,}
EOF
install_new_file "$WORK_DIR/dns-authority.env" "$DNS_CONFIG_DIR/dns-authority.env" root hl-dns 0640
license_state_permissions "$LICENSE_STATE_DIR" hlpanel
mkdir "$INSTALL_ROOT"
INSTALL_ROOT_CREATED=true
chown root:root "$INSTALL_ROOT"
chmod 0755 "$INSTALL_ROOT"
install -d -o root -g root -m 0755 "$INSTALL_ROOT/releases"
mkdir "$STATE_DIR"
STATE_DIR_CREATED=true
chown hlpanel:hlpanel "$STATE_DIR"
chmod 0750 "$STATE_DIR"
mkdir "$CONFIG_DIR"
CONFIG_DIR_CREATED=true
chown root:hlpanel "$CONFIG_DIR"
chmod 0750 "$CONFIG_DIR"
install -d -o root -g hlpanel -m 0750 "$CONFIG_DIR/tls"
install -d -o root -g root -m 0700 "$INSTALL_ROOT/backups"
RELEASE_ID="${VERSION//[^A-Za-z0-9._-]/_}-$RUN_ID"
FINAL_RELEASE="$INSTALL_ROOT/releases/$RELEASE_ID"
install -d -o root -g root -m 0755 "$FINAL_RELEASE"
cp -a "$RELEASE_DIR/." "$FINAL_RELEASE/"
chown -R root:root "$FINAL_RELEASE"
# File-only archives inherit the caller's umask for their parent directories.
# Publish only immutable program/web assets; private state stays outside here.
chmod -R a+rX,a-w "$FINAL_RELEASE"

log "创建新的 PostgreSQL 角色和空数据库"
DB_PASSWORD="$(openssl rand -hex 32)"
DB_OWNERSHIP_TOKEN="$(openssl rand -hex 24)"
DB_ROLE_CREATED=true
check_database_names
printf "BEGIN; CREATE ROLE hl_panel_app LOGIN PASSWORD '%s'; COMMENT ON ROLE hl_panel_app IS 'HL-panel installer %s'; COMMIT;\n" "$DB_PASSWORD" "$DB_OWNERSHIP_TOKEN" | runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 >/dev/null
DB_CREATE_STARTED=true
if runuser -u postgres -- createdb --owner=hl_panel_app hl_panel_control; then
  DB_CREATED=true
  runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -c "COMMENT ON DATABASE hl_panel_control IS 'HL-panel installer $DB_OWNERSHIP_TOKEN'" >/dev/null
else
  DB_CREATE_STARTED=false
  fail "创建新的 PostgreSQL 数据库失败；已有同名数据库不会被删除"
fi
DATABASE_URL="postgresql://hl_panel_app:${DB_PASSWORD}@127.0.0.1:5432/hl_panel_control?sslmode=disable"
printf '%s\n' "$DATABASE_URL" > "$CONFIG_DIR/database-url"
unset DB_PASSWORD DATABASE_URL
chown root:hlpanel "$CONFIG_DIR/database-url"
chmod 0640 "$CONFIG_DIR/database-url"

printf '%s\n' "$(openssl rand -base64 48)" > "$CONFIG_DIR/customer-password-fingerprint-key"
chown root:hlpanel "$CONFIG_DIR/customer-password-fingerprint-key"
chmod 0640 "$CONFIG_DIR/customer-password-fingerprint-key"

ADMIN_HASH="$(printf '%s\n' "$ADMIN_PASSWORD" | "$FINAL_RELEASE/bin/control-api" hash-password)"
unset ADMIN_PASSWORD
cat > "$WORK_DIR/control-api.env" <<EOF
CONTROL_LISTEN_ADDRESS=127.0.0.1:$API_PORT
CONTROL_ALLOW_INSECURE_HTTP=false
CONTROL_ALLOW_VOLATILE_STORE=false
CONTROL_DATABASE_URL_FILE=$CONFIG_DIR/database-url
CONTROL_BOOTSTRAP_ADMIN_USERNAME=$ADMIN_USERNAME
CONTROL_BOOTSTRAP_ADMIN_PASSWORD_HASH="$ADMIN_HASH"
CONTROL_CUSTOMER_PASSWORD_FINGERPRINT_KEY_FILE=$CONFIG_DIR/customer-password-fingerprint-key
CONTROL_INSTALLED_DNS_NAMESERVER=${DOMAIN,,}
CONTROL_INSTALLED_DNS_TOKEN_FILE=$DNS_CONFIG_DIR/replica.token
EOF
cat >> "$WORK_DIR/control-api.env" <<EOF
CONTROL_LICENSE_V2=true
CONTROL_LICENSE_DOMAIN=$LICENSE_DOMAIN
CONTROL_LICENSE_INSTANCE_ID=$LICENSE_INSTANCE_ID
CONTROL_LICENSE_STATE_DIR=$LICENSE_STATE_DIR
EOF
unset ADMIN_HASH
install -o root -g hlpanel -m 0640 "$WORK_DIR/control-api.env" "$CONFIG_DIR/control-api.env"

log "初始化 usage 数据结构"
"$FINAL_RELEASE/bin/usage-migrate" apply -dsn-file "$CONFIG_DIR/database-url"
"$FINAL_RELEASE/bin/usage-migrate" verify -dsn-file "$CONFIG_DIR/database-url"

log "配置 IP HTTPS 入口和 Nginx 反向代理"
install -d -o root -g root -m 0755 "$CONFIG_DIR/tls/domain-certificates/self-signed"
openssl req -x509 -nodes -newkey rsa:3072 -days 365 -sha256 \
  -keyout "$CONFIG_DIR/tls/domain-certificates/self-signed/privkey.pem" \
  -out "$CONFIG_DIR/tls/domain-certificates/self-signed/fullchain.pem" \
  -subj "/CN=$DOMAIN" \
  -addext "subjectAltName=DNS:$DOMAIN" >/dev/null 2>&1
openssl req -x509 -nodes -newkey rsa:3072 -days 365 -sha256 \
  -keyout "$CONFIG_DIR/tls/ip-privkey.pem" \
  -out "$CONFIG_DIR/tls/ip-fullchain.pem" \
  -subj "/CN=$PUBLIC_IP" \
  -addext "subjectAltName=IP:$PUBLIC_IP" >/dev/null 2>&1
chown root:root "$CONFIG_DIR/tls/"*.pem
chmod 0600 "$CONFIG_DIR/tls/"*-privkey.pem
chmod 0644 "$CONFIG_DIR/tls/"*-fullchain.pem
chown root:root "$CONFIG_DIR/tls/domain-certificates/self-signed/"*.pem
chmod 0600 "$CONFIG_DIR/tls/domain-certificates/self-signed/privkey.pem"
chmod 0644 "$CONFIG_DIR/tls/domain-certificates/self-signed/fullchain.pem"
CERTBOT_CERT_NAME="hl-panel-${DOMAIN//./-}-$RUN_ID"
ln -s "$CONFIG_DIR/tls/domain-certificates/self-signed" "$CONFIG_DIR/tls/domain-current"

mkdir "$ACME_WEBROOT"
ACME_WEBROOT_CREATED=true
chown root:root "$ACME_WEBROOT"
chmod 0755 "$ACME_WEBROOT"
install -d -o root -g root -m 0755 "$ACME_WEBROOT/.well-known/acme-challenge"
install_new_file "$FINAL_RELEASE/deploy/nginx/conf.d/hl-panel-rate-limit.conf" /etc/nginx/conf.d/hl-panel-rate-limit.conf root root 0644
install_new_file "$FINAL_RELEASE/deploy/nginx/snippets/hl-panel-security-headers.conf" /etc/nginx/snippets/hl-panel-security-headers.conf root root 0644
sed -e "s|http://127.0.0.1:8080;|http://127.0.0.1:$API_PORT;|" \
  "$FINAL_RELEASE/deploy/nginx/snippets/hl-panel-api-proxy.conf" > "$WORK_DIR/hl-panel-api-proxy.conf"
grep -Fxq "proxy_pass http://127.0.0.1:$API_PORT;" "$WORK_DIR/hl-panel-api-proxy.conf" || fail "HL-panel API 代理端口渲染失败"
install_new_file "$WORK_DIR/hl-panel-api-proxy.conf" /etc/nginx/snippets/hl-panel-api-proxy.conf root root 0644
sed "s/127.0.0.1:8080/127.0.0.1:$API_PORT/" "$FINAL_RELEASE/deploy/nginx/snippets/hl-panel-migration-proxy.conf" > "$WORK_DIR/hl-panel-migration-proxy.conf"
install_new_file "$WORK_DIR/hl-panel-migration-proxy.conf" /etc/nginx/snippets/hl-panel-migration-proxy.conf root root 0644
install_new_file "$FINAL_RELEASE/deploy/nginx/snippets/hl-panel-app-locations.conf" /etc/nginx/snippets/hl-panel-app-locations.conf root root 0644
sed -e "s|__HL_PANEL_DOMAIN__|$DOMAIN|g" -e "s|__HL_PANEL_IP__|$PUBLIC_IP|g" \
  -e "s|__HL_PANEL_IP_HTTPS_PORT__|$IP_HTTPS_PORT|g" \
  "$FINAL_RELEASE/deploy/nginx/hl-panel.conf.template" > "$WORK_DIR/hl-panel.conf"
install_new_file "$WORK_DIR/hl-panel.conf" "$NGINX_AVAILABLE" root root 0644
if ! ln -s "$NGINX_AVAILABLE" "$NGINX_ENABLED"; then fail "Nginx 启用路径在安装期间被占用：$NGINX_ENABLED"; fi
OWNED_SYMLINKS["$NGINX_ENABLED"]="$NGINX_AVAILABLE"
install_new_file "$FINAL_RELEASE/deploy/systemd/hl-panel-control-api.service" /etc/systemd/system/hl-panel-control-api.service root root 0644
SYSTEMD_UNIT_CREATED=true
install_new_file "$FINAL_RELEASE/deploy/systemd/hl-panel-dns-authority.service" /etc/systemd/system/hl-panel-dns-authority.service root root 0644
DNS_UNIT_CREATED=true
ln -s "$INSTALL_ROOT/current/bin/dns-authority" "$INSTALL_ROOT/dns-authority"
OWNED_SYMLINKS["$INSTALL_ROOT/dns-authority"]="$INSTALL_ROOT/current/bin/dns-authority"
for update_unit in hl-panel-update.socket hl-panel-update.service; do
  install_new_file "$FINAL_RELEASE/deploy/systemd/$update_unit" "/etc/systemd/system/$update_unit" root root 0644
  UPDATE_UNITS_CREATED=true
done
printf 'DOMAIN=%s\nPUBLIC_IP=%s\nIP_HTTPS_PORT=%s\nCERTBOT_CERT_NAME=%s\n' "$DOMAIN" "$PUBLIC_IP" "$IP_HTTPS_PORT" "$CERTBOT_CERT_NAME" > "$CONFIG_DIR/domain.conf"
chown root:hlpanel "$CONFIG_DIR/domain.conf"
chmod 0640 "$CONFIG_DIR/domain.conf"
install_new_file "$FINAL_RELEASE/deploy/enable-domain-tls.sh" /usr/local/sbin/hl-panel-enable-domain-tls root root 0755
install_new_file "$FINAL_RELEASE/deploy/update.sh" /usr/local/sbin/hl-panel-update root root 0755
install_new_file "$FINAL_RELEASE/deploy/configure-reality.sh" /usr/local/sbin/hl-panel-configure-reality root root 0755

TEMP_LINK="$INSTALL_ROOT/.current-$RUN_ID"
ln -s "$FINAL_RELEASE" "$TEMP_LINK"
mv -Tf "$TEMP_LINK" "$INSTALL_ROOT/current"
systemctl daemon-reload
nginx -t
check_api_port_available
check_ip_https_port_available
if [[ -n "$MIGRATION_RECEIVER" ]]; then
  install -d -o hlpanel -g hlpanel -m 0700 "$STATE_DIR/automatic-migration"
  printf '{"role":"receiver","id":"%s"}\n' "$MIGRATION_RECEIVER" > "$STATE_DIR/automatic-migration/fence.json"
  chown hlpanel:hlpanel "$STATE_DIR/automatic-migration/fence.json"
  chmod 0600 "$STATE_DIR/automatic-migration/fence.json"
fi
systemctl enable --now hl-panel-control-api.service
systemctl enable --now hl-panel-update.socket

log "等待 API 本机健康检查（127.0.0.1:$API_PORT）"
HEALTH_RESPONSE=""
for attempt in {1..20}; do
  if systemctl is-active --quiet hl-panel-control-api.service \
    && HEALTH_RESPONSE="$(curl --fail --silent --show-error --connect-timeout 2 --max-time 5 "http://127.0.0.1:$API_PORT/healthz")" \
    && systemctl is-active --quiet hl-panel-control-api.service; then
    if [[ -z "$LICENSE_ISSUER_URL" || "$HEALTH_RESPONSE" =~ \"license_active\"[[:space:]]*:[[:space:]]*true || "${LICENSE_AWAITING_REGISTRATION:-false}" == true ]]; then break; fi
  fi
  if ((attempt == 20)); then
    systemctl --no-pager --full status hl-panel-control-api.service || true
    fail "API 未通过本机健康检查"
  fi
  sleep 1
done

log "启动自建权威 DNS，并核验当前程序、同步快照和 TCP/UDP 53 查询"
systemctl enable --now hl-panel-dns-authority.service
python3 "$FINAL_RELEASE/deploy/check-panel-dns.py" verify \
  --panel-url "http://127.0.0.1:$API_PORT" --token-file "$DNS_CONFIG_DIR/replica.token" \
  --state-file "$DNS_STATE_DIR/snapshot.json" --listen "$DNS_LISTEN_IP:53" \
  --nameserver "${DOMAIN,,}" --identity-mode installed --expected-binary "$FINAL_RELEASE/bin/dns-authority"
NGINX_RELOAD_ATTEMPTED=true
systemctl enable --now nginx
systemctl reload nginx
python3 "$FINAL_RELEASE/deploy/install-backup-retention.py" --release "$FINAL_RELEASE" --backup "$WORK_DIR/retention-install"
ROLLBACK_REQUIRED=false

if [[ "${LICENSE_AWAITING_REGISTRATION:-false}" == true ]]; then
  log "等待免费版自动验证域名并登记 HT（最多 60 秒，未完成将在后台重试）"
  LICENSE_WAIT_DEADLINE=$((SECONDS + 60))
  while ((SECONDS < LICENSE_WAIT_DEADLINE)); do
    if HEALTH_RESPONSE="$(curl --fail --silent --connect-timeout 2 --max-time 3 "http://127.0.0.1:$API_PORT/healthz")" \
      && [[ "$HEALTH_RESPONSE" =~ \"license_active\"[[:space:]]*:[[:space:]]*true ]]; then
      LICENSE_AWAITING_REGISTRATION=false
      log "免费版已自动登记 HT（整个面板共享 1 个设备组 / 2 条规则）"
      break
    fi
    sleep 2
  done
fi

if [[ "$DOMAIN" == "hl-panel.invalid" ]]; then
  log "未设置域名；使用 IP 入口 https://$PUBLIC_IP:$IP_HTTPS_PORT/（自签名证书）"
else
log "检测域名解析；只在 A 记录指向本机时尝试签发证书"
DNS_MATCH=false
DNS_LOOKUP_OK=true
if ! DNS_A_RECORDS="$(resolve_domain_records A)"; then DNS_LOOKUP_OK=false; fi
if ! DNS_AAAA_RECORDS="$(resolve_domain_records AAAA)"; then DNS_LOOKUP_OK=false; fi
if [[ "$DNS_LOOKUP_OK" == true && "$DNS_A_RECORDS" == "$PUBLIC_IP" && -z "$DNS_AAAA_RECORDS" ]]; then DNS_MATCH=true; fi
if [[ "$DNS_MATCH" == true ]]; then
  if /usr/local/sbin/hl-panel-enable-domain-tls --email "$EMAIL"; then
    log "域名证书已启用"
  else
    log "域名证书申请未成功；已保留 IP HTTPS 入口，可之后运行 hl-panel-enable-domain-tls 重试"
  fi
else
  if [[ "$DNS_LOOKUP_OK" != true ]]; then log "提醒：DNS 查询失败，未申请域名证书；解析恢复后可重试"; fi
  log "提醒：$DOMAIN 的 A 记录必须全部指向本机 $PUBLIC_IP，且不能存在未经核对的 AAAA 记录；本次未修改 DNS，也未申请证书"
  log "当前 IP 入口：https://$PUBLIC_IP:$IP_HTTPS_PORT/（使用自签名证书）"
  log "DNS 指向本机后运行：hl-panel-enable-domain-tls"
fi
fi

DOMAIN_DISPLAY="$DOMAIN"
[[ "$DOMAIN" != "hl-panel.invalid" ]] || DOMAIN_DISPLAY="未设置（使用 IP 入口）"
DNS_SETUP_PATH="/device-groups?setup=dns"
if [[ -n "$HOSTED_DOMAIN" ]]; then DNS_SETUP_PATH+="&hostedDomain=$HOSTED_DOMAIN"; fi

cat <<EOF

HL-panel 安装完成
  版本：$RELEASE_ID
  面板访问域名（登录与授权）：$DOMAIN_DISPLAY
  管理员：$ADMIN_USERNAME
  IP 入口：https://$PUBLIC_IP:$IP_HTTPS_PORT/
  API 本机监听：127.0.0.1:$API_PORT
  服务：hl-panel-control-api.service
  DNS 服务：hl-panel-dns-authority.service（已通过本机 TCP/UDP 查询）
  首台 NS 主机名：${DOMAIN,,}（A 记录应直接指向 $PUBLIC_IP）
  DNS 监听：$DNS_LISTEN_IP:53

首次托管向导：https://$DOMAIN$DNS_SETUP_PATH
IP 入口向导：https://$PUBLIC_IP:$IP_HTTPS_PORT$DNS_SETUP_PATH
登录后进入“设备组管理 → 灾容切换 → 域名管理”，确认托管根域和现有记录。
请在防火墙和云安全组放行公网 TCP/UDP 53，按网页的真实 NS 和检查结果，在域名注册商完成一次 NS 设置。
托管保存并完成接入后，设备组域名、节点加入退出与健康摘除由面板自动维护。

EOF
if [[ -n "$HOSTED_DOMAIN" ]]; then
  log "向导预填根域：$HOSTED_DOMAIN（待网页确认保存）"
fi
if [[ -n "$LICENSE_ISSUER_URL" ]]; then
  if [[ "${LICENSE_AWAITING_REGISTRATION:-false}" == true ]]; then
    printf '  授权：免费版自动登记待完成（%s）；服务已保留，将自动重试。\n' "$LICENSE_DOMAIN"
    printf '  请确认域名指向本机且公网 80 端口可访问；无需授权码或手动 TXT。\n'
  else
    printf '  授权：已激活（绑定 %s，安装器不会输出授权码）。\n' "$LICENSE_DOMAIN"
  fi
fi
if [[ "$ADMIN_DEFAULT_PASSWORD" == true ]]; then
  printf '  初始密码：123456\n  首次登录后必须到个人中心修改密码（新密码至少 8 个字符）。\n'
else
  printf '  密码：安装时设置的自定义密码（隐藏，不写入日志）。\n'
fi
