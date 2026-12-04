#!/usr/bin/env bash
# 自动安装 / 加入 Tailscale，供 C/D/E/F 计算节点使用（macOS / Linux，含无 systemd 的 Redstar）
#
# 用法：
#   bash 分布式/安装Tailscale.sh --auth-key tskey-xxxx --hostname node-c --seed a-host
#   bash 分布式/安装Tailscale.sh --check --seed 100.120.133.27
#
# 参数：
#   --auth-key <key>     一次性 auth key（也可用环境变量 KB_TS_AUTHKEY）
#   --hostname <name>    节点名，默认本机 hostname（也可用 KB_NODE_NAME）
#   --seed <host|ip>     A 的 Tailscale 名称或 100.x 地址，装完验证能否连到 A
#   --login-server <url> 自建控制面（Headscale 等，可选）
#   --check              只体检，不安装、不加入
#   --no-install         已安装时只做加入，不尝试安装
#   --force              已登录也重新 tailscale up
#   -h, --help           显示帮助
#
# 退出码：0 成功；2 权限/系统不支持；3 缺少 auth key；4 安装失败；5 加入失败；6 连不上 A
set -u

SEED_PORT=8899
AUTH_KEY="${KB_TS_AUTHKEY:-}"
NODE_NAME="${KB_NODE_NAME:-}"
SEED="${KB_SEED_HOST:-}"
LOGIN_SERVER=""
CHECK_ONLY=0
NO_INSTALL=0
FORCE=0

usage() {
  sed -n '2,26p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --auth-key) AUTH_KEY="${2:-}"; shift 2 ;;
    --hostname) NODE_NAME="${2:-}"; shift 2 ;;
    --seed) SEED="${2:-}"; shift 2 ;;
    --login-server) LOGIN_SERVER="${2:-}"; shift 2 ;;
    --check) CHECK_ONLY=1; shift ;;
    --no-install) NO_INSTALL=1; shift ;;
    --force) FORCE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1（用 --help 看用法）" >&2; exit 2 ;;
  esac
done

if [ -t 1 ]; then
  C_OK=$'\033[32m'; C_WARN=$'\033[33m'; C_ERR=$'\033[31m'; C_DIM=$'\033[2m'; C_END=$'\033[0m'
else
  C_OK=''; C_WARN=''; C_ERR=''; C_DIM=''; C_END=''
fi
say()  { printf '%s\n' "$*"; }
ok()   { printf '%s✅ %s%s\n' "$C_OK" "$*" "$C_END"; }
warn() { printf '%s⚠️  %s%s\n' "$C_WARN" "$*" "$C_END"; }
die()  { printf '%s❌ %s%s\n' "$C_ERR" "$*" "$C_END" >&2; exit "${2:-1}"; }
dim()  { printf '%s%s%s\n' "$C_DIM" "$*" "$C_END"; }

# ---------- 系统识别 ----------
OS_RAW="$(uname -s 2>/dev/null || echo unknown)"
ARCH_RAW="$(uname -m 2>/dev/null || echo unknown)"
case "$OS_RAW" in
  Darwin) OS="macos" ;;
  Linux)  OS="linux" ;;
  *)      OS="unsupported" ;;
esac
case "$ARCH_RAW" in
  x86_64|amd64) ARCH="amd64" ;;
  arm64|aarch64) ARCH="arm64" ;;
  armv7l|armv7) ARCH="arm" ;;
  i386|i686) ARCH="386" ;;
  *) ARCH="$ARCH_RAW" ;;
esac

say "================ Tailscale 自动安装 ================"
dim "系统：$OS_RAW ($ARCH_RAW)    节点名：${NODE_NAME:-<自动>}    A 地址：${SEED:-<未提供>}"

if [ "$OS" = "unsupported" ]; then
  die "当前系统 $OS_RAW 不在支持范围（仅 macOS / Linux）" 2
fi
if [ "$OS" = "linux" ] && [ ! -e /dev/net/tun ]; then
  warn "没有 /dev/net/tun，Tailscale 的透明网络模式可能无法工作。"
  warn "Docker / MySQL 需要真实 TCP，不能用 SOCKS 模式代替；请优先走局域网直连，"
  warn "或在宿主机开启 TUN（modprobe tun）后重试。"
fi

# ---------- 代理 / 梯子提示 ----------
PROXY_NAMES=""
for v in http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY; do
  eval "pv=\${$v:-}"
  [ -n "$pv" ] && PROXY_NAMES="$PROXY_NAMES $v"
done
if [ -n "$PROXY_NAMES" ]; then
  warn "检测到代理环境变量：$PROXY_NAMES"
  warn "下载 Tailscale 会继续走代理；Tailscale 自己的 100.x 数据面会绕过代理。"
fi
if ps -ax 2>/dev/null | grep -Eiq 'clash|surge|sing-box|v2ray|xray|proxifier'; then
  warn "检测到 Clash / Surge / sing-box 等代理进程。"
  warn "如果开了 TUN/增强模式，请把 100.64.0.0/10 和 A 的局域网段设为 DIRECT，"
  warn "否则会出现 Tailscale 已连接但 8899/3306 连不上的情况。"
fi

# ---------- 权限 ----------
SUDO=""
ensure_sudo() {
  [ "$(id -u)" -eq 0 ] && return 0
  command -v sudo >/dev/null 2>&1 || die "需要 root 权限，但系统没有 sudo" 2
  if sudo -n true 2>/dev/null; then
    SUDO="sudo -n"
  elif [ -t 0 ]; then
    say "需要管理员权限安装 Tailscale，请输入本机密码："
    sudo -v || die "sudo 授权失败" 2
    SUDO="sudo"
  else
    die "需要管理员权限。请用：sudo bash $0 ${*:-}（或先手动安装 Tailscale）" 2
  fi
}
[ "$CHECK_ONLY" -eq 1 ] || ensure_sudo

# ---------- 定位 tailscale ----------
TS=""
find_ts() {
  if command -v tailscale >/dev/null 2>&1; then
    TS="$(command -v tailscale)"
    return 0
  fi
  if [ -x /usr/local/bin/tailscale ]; then
    TS="/usr/local/bin/tailscale"
    return 0
  fi
  if [ "$OS" = "macos" ] && [ -x "/Applications/Tailscale.app/Contents/MacOS/Tailscale" ]; then
    TS="/Applications/Tailscale.app/Contents/MacOS/Tailscale"
    return 0
  fi
  return 1
}
fetch_to() {
  # 下载到文件：curl 优先，其次 wget（部分精简版 Linux 只有其中一个）
  if command -v curl >/dev/null 2>&1; then
    curl -fL --retry 3 --connect-timeout 15 -o "$2" "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -q --timeout=15 --tries=3 -O "$2" "$1"
  else
    return 127
  fi
}
fetch_text() {
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --retry 3 --connect-timeout 15 "$1"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- --timeout=15 --tries=3 "$1"
  else
    return 127
  fi
}
ts_run() {
  # Tailscale 的 100.x / 控制面连接不走系统代理
  env -u http_proxy -u https_proxy -u all_proxy -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
    NO_PROXY="100.64.0.0/10,localhost,127.0.0.1,::1" "$TS" "$@"
}
run_timeout() {
  # macOS 默认没有 timeout 命令，这里做兼容（优先 timeout/gtimeout，否则自己计时 kill）
  local secs="$1"; shift
  if command -v timeout >/dev/null 2>&1; then timeout "$secs" "$@"; return $?; fi
  if command -v gtimeout >/dev/null 2>&1; then gtimeout "$secs" "$@"; return $?; fi
  "$@" & local pid=$!
  ( sleep "$secs"; kill -TERM "$pid" 2>/dev/null ) >/dev/null 2>&1 & local watcher=$!
  wait "$pid" 2>/dev/null; local rc=$?
  kill -TERM "$watcher" 2>/dev/null
  return $rc
}

# ---------- 安装 ----------
install_macos() {
  local pkg tmp
  tmp="${TMPDIR:-/tmp}/Tailscale-latest-macos.pkg"
  say "下载 macOS 安装包（约 22MB）..."
  fetch_to "$tmp" "https://pkgs.tailscale.com/stable/Tailscale-latest-macos.pkg" \
    || die "下载失败：请检查网络/代理后重试（也可 brew install --cask tailscale）" 4
  say "安装到 /Applications（需要管理员权限）..."
  $SUDO installer -pkg "$tmp" -target / >/dev/null || die "macOS 安装包执行失败" 4
  rm -f "$tmp"
  # macOS 版 Tailscale 是 GUI + 系统扩展，必须把 App 跑起来
  if [ -n "${SUDO_USER:-}" ]; then
    sudo -u "$SUDO_USER" open -a Tailscale >/dev/null 2>&1 || true
  else
    open -a Tailscale >/dev/null 2>&1 || true
  fi
  say "已启动 Tailscale。若弹出「允许 VPN 配置」，请点 Allow/允许。"
}

install_linux() {
  say "使用官方脚本安装（自动识别 Debian/Ubuntu/Fedora/Arch 等）..."
  if fetch_text https://tailscale.com/install.sh | $SUDO sh; then
    :
  else
    warn "官方脚本安装失败，改用静态二进制（适合 Redstar 等老发行版）..."
    install_linux_static
  fi
  if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
    $SUDO systemctl enable --now tailscaled >/dev/null 2>&1 || $SUDO systemctl start tailscaled >/dev/null 2>&1 || true
  else
    warn "没有 systemd，改为后台直接运行 tailscaled"
    mkdir -p /var/lib/tailscale /var/run/tailscale 2>/dev/null || true
    $SUDO mkdir -p /var/lib/tailscale /var/run/tailscale
    if ! ps -ef 2>/dev/null | grep -v grep | grep -q '[t]ailscaled'; then
      $SUDO sh -c 'nohup tailscaled --state=/var/lib/tailscale/tailscaled.state \
        --socket=/var/run/tailscale/tailscaled.sock >/var/log/tailscaled.log 2>&1 &'
    fi
  fi
}

install_linux_static() {
  local tgz tmp
  tgz="$(fetch_text https://pkgs.tailscale.com/stable/?mode=json \
        | grep -o "tailscale_[0-9.]*_${ARCH}\.tgz" | head -n 1)"
  [ -n "$tgz" ] || die "拿不到 ${ARCH} 的静态包地址，请检查网络" 4
  tmp="$(mktemp -d)"
  say "下载 $tgz ..."
  fetch_to "$tmp/$tgz" "https://pkgs.tailscale.com/stable/$tgz" || die "静态包下载失败" 4
  tar -xzf "$tmp/$tgz" -C "$tmp" || die "静态包解压失败" 4
  $SUDO install -m 0755 "$tmp"/tailscale_*/tailscale /usr/local/bin/tailscale || die "安装 tailscale 失败" 4
  $SUDO install -m 0755 "$tmp"/tailscale_*/tailscaled /usr/local/bin/tailscaled || die "安装 tailscaled 失败" 4
  rm -rf "$tmp"
  ok "静态二进制已安装到 /usr/local/bin"
}

# ---------- 状态 ----------
backend_state() {
  ts_run status --json 2>/dev/null \
    | tr -d ' \t\r\n' | sed -n 's/.*"BackendState":"\([^"]*\)".*/\1/p'
}
tailnet_ip() {
  ts_run ip -4 2>/dev/null | head -n 1 | tr -d '\r'
}

if find_ts; then
  ok "已安装 Tailscale：$TS"
else
  if [ "$CHECK_ONLY" -eq 1 ] || [ "$NO_INSTALL" -eq 1 ]; then
    die "未安装 Tailscale（当前为 --check/--no-install，不执行安装）" 4
  fi
  if ! command -v curl >/dev/null 2>&1 && ! command -v wget >/dev/null 2>&1; then
    die "系统里既没有 curl 也没有 wget，无法下载 Tailscale。请先安装其中一个，或手动安装 Tailscale 后加 --no-install。" 4
  fi
  say "未检测到 Tailscale，开始安装..."
  if [ "$OS" = "macos" ]; then
    install_macos
  else
    install_linux
  fi
  # 安装后等待 CLI 出现（macOS 系统扩展需要几秒）
  for _ in $(seq 1 30); do
    find_ts && break
    sleep 2
  done
  find_ts || die "安装完成但仍找不到 tailscale 命令，请重启终端后重试" 4
  ok "安装完成：$TS"
fi

VER="$(ts_run version 2>/dev/null | head -n 1 | tr -d '\r')"
[ -n "$VER" ] && dim "$VER"

STATE="$(backend_state)"
IP="$(tailnet_ip)"
dim "当前状态：BackendState=${STATE:-未知}  TailnetIP=${IP:-无}"

if [ "$CHECK_ONLY" -eq 1 ]; then
  if [ -n "${SEED}" ] && [ -n "$IP" ]; then
    if run_timeout 12 "$TS" ping -c 1 "${SEED}" >/dev/null 2>&1; then
      ok "能连到 A（${SEED}）"
    else
      warn "当前连不上 A（${SEED}）：确认 A 在线、Tailscale 已登录、代理 TUN 已放行 100.64.0.0/10"
    fi
  fi
  say "体检结束（--check 不安装、不加入）"
  exit 0
fi

# ---------- 加入 ----------
if [ "$STATE" = "Running" ] && [ -n "$IP" ] && [ "$FORCE" -eq 0 ]; then
  ok "已登录 Tailscale，跳过加入（要重新加入加 --force）"
else
  if [ -z "$AUTH_KEY" ]; then
    cat >&2 <<'EOF'
❌ 缺少 auth key，无法自动加入 Tailscale。

在 A（已登录同一 tailnet）的 Tailscale 后台生成一枚一次性 key：
  https://login.tailscale.com/admin/settings/keys
  → Generate auth key → 勾选 Ephemeral / Reusable（按需）→ 复制

然后重跑：
  sudo bash 分布式/安装Tailscale.sh --auth-key tskey-xxxx --hostname node-c --seed a-host

临时手工加入也可以：
  sudo tailscale up --hostname node-c
  按提示打开打印出来的登录链接，在浏览器里登录同一 tailnet。
EOF
    exit 3
  fi
  [ -n "$NODE_NAME" ] || NODE_NAME="$(hostname 2>/dev/null | tr -cd 'A-Za-z0-9._-')"
  say "加入 Tailscale（节点名：${NODE_NAME:-auto}）..."
  UP_ARGS=(up --hostname="$NODE_NAME" --accept-routes=false)
  [ -n "$LOGIN_SERVER" ] && UP_ARGS+=(--login-server="$LOGIN_SERVER")
  # auth key 用环境变量传，避免出现在 ps / 终端历史里
  if [ -n "$SUDO" ]; then
    $SUDO env TS_AUTHKEY="$AUTH_KEY" NO_PROXY="100.64.0.0/10,localhost,127.0.0.1,::1" \
      "$TS" "${UP_ARGS[@]}" \
      || die "tailscale up 失败：请确认 auth key 未过期、与本机 tailnet 一致" 5
  else
    env TS_AUTHKEY="$AUTH_KEY" NO_PROXY="100.64.0.0/10,localhost,127.0.0.1,::1" \
      "$TS" "${UP_ARGS[@]}" \
      || die "tailscale up 失败：请确认 auth key 未过期、与本机 tailnet 一致" 5
  fi

  for _ in $(seq 1 30); do
    IP="$(tailnet_ip)"
    [ -n "$IP" ] && break
    sleep 2
  done
  [ -n "$IP" ] || die "已执行 up，但没拿到 100.x 地址：检查 Tailscale 是否被系统策略拦截" 5
  ok "已加入 Tailscale，Tailnet IP：$IP"
fi

# ---------- 验证 A ----------
if [ -n "${SEED}" ]; then
  say "验证到 A（${SEED}）的连通性..."
  REACHED=0
  for _ in $(seq 1 10); do
    if run_timeout 12 "$TS" ping -c 1 "${SEED}" >/dev/null 2>&1; then REACHED=1; break; fi
    sleep 2
  done
  if [ "$REACHED" -eq 1 ]; then
    ok "Tailnet 内可以到达 A（${SEED}）"
  else
    warn "暂时 ping 不通 A（${SEED}）。"
    warn "1) A 是否在线且 Tailscale Connected；2) 两台机器是否在同一 tailnet；"
    warn "3) 代理 TUN 是否把 100.64.0.0/10 劫持了（设为 DIRECT）；"
    warn "4) A 的防火墙是否放行 Tailscale 网段。"
    exit 6
  fi
fi

say ""
ok "Tailscale 就绪"
say "   节点名：${NODE_NAME:-$(hostname 2>/dev/null)}"
say "   Tailnet IP：${IP:-未知}"
[ -n "$LOGIN_SERVER" ] && say "   控制面：$LOGIN_SERVER"
say ""
say "下一步：回到 A 执行计算节点加入命令（会下发 MySQL/Redis 地址并启动 Worker）。"
