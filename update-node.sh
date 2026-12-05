#!/usr/bin/env bash
set -Eeuo pipefail
set +x
# Download updater and verifier from one immutable tag. No enrollment token.
[[ $(id -u) == 0 ]] || { echo '请使用 root 执行节点更新。' >&2; exit 1; }
version=""
repair=()
while (($#)); do
  case "$1" in
    --repair) repair=(--repair); shift ;;
    --version) (($# >= 2)) || { echo '--version 缺少参数' >&2; exit 2; }; version="$2"; shift 2 ;;
    *) echo '用法：update-node.sh [--version vX.Y.Z] [--repair]' >&2; exit 2 ;;
  esac
done
bootstrap_packages=()
command -v curl >/dev/null || bootstrap_packages+=(curl)
command -v python3 >/dev/null || bootstrap_packages+=(python3)
[[ -s /etc/ssl/certs/ca-certificates.crt ]] || bootstrap_packages+=(ca-certificates)
if ((${#bootstrap_packages[@]})); then
  command -v apt-get >/dev/null || { echo '请预装 curl、python3、ca-certificates。' >&2; exit 1; }
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get -o Acquire::Retries=2 update
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get -o DPkg::Lock::Timeout=60 --reinstall install -y --no-install-recommends "${bootstrap_packages[@]}"
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else "需要 Python 3.9 或更新版本")'
if [[ -z "$version" ]]; then
  version=$(python3 - <<'PY'
import json,ssl,urllib.request
from pathlib import Path
p=Path('/etc/hl-panel/edge-agent.json')
if not p.is_file() or p.is_symlink() or p.stat().st_uid!=0 or p.stat().st_mode&0o022:
    raise SystemExit('缺少安全的受管节点配置')
c=json.loads(p.read_text())
ctx=ssl.create_default_context(cafile=c.get('ca_file') or None)
with urllib.request.urlopen(c['control_plane_url']+'/api/v1/public/site-info',context=ctx,timeout=15) as r:
    print(json.load(r)['platform_version'])
PY
  )
fi
[[ "$version" =~ ^v[0-9]+\.[0-9]+(\.[0-9]+)?$ ]] || { echo '面板未运行正式版本。' >&2; exit 1; }
temporary=$(mktemp -d)
trap 'rm -rf -- "$temporary"' EXIT
for source in update-node.py update.py; do
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --retry 2 --connect-timeout 15 --max-time 60 \
    "https://raw.githubusercontent.com/Aurelian-HL/HL-Panel/$version/deploy/$source" -o "$temporary/$source"
done
# Check the runner's accounting rollback support before importing its code.
python3 -I - "$temporary/update-node.py" <<'PY'
import ast, pathlib, sys
p = pathlib.Path(sys.argv[1])
try:
    tree = ast.parse(p.read_bytes())
    assignments = {n.targets[0].id: n.value.value for n in tree.body
                   if isinstance(n, ast.Assign) and len(n.targets) == 1
                   and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Constant)}
    guard = assignments.get('USAGE_ROLLBACK_GUARD')
    if type(guard) is not int or guard < 4:
        raise ValueError('incompatible accounting rollback')
except (OSError, SyntaxError, ValueError):
    raise SystemExit('该版本的更新器不支持当前计量回滚保护，当前节点未改变。')
PY
python3 -I - "$temporary/update-node.py" --version "$version" "${repair[@]}" <<'PY'
import pathlib, runpy, sys
script = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(script.parent))
sys.argv = sys.argv[1:]
runpy.run_path(str(script), run_name='__main__')
PY
