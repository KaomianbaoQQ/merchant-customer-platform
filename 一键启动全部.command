#!/bin/bash
# 测试商城一键启动全部：Dify（Docker）+ MongoDB + 后端 + 集群 + 三个网页
#
#   - Dify：进入 DIFY_DIR 执行 docker compose up -d（已在跑则秒过，Docker 没开会自动拉起来）
#   - MongoDB：容器 testmall-mongo 没在跑就启动（聊天记录存在这里，NoSQL）
#   - 后端：8000 端口没在跑就启动（本窗口关闭时会一并停掉）
#   - 集群：A 的种子服务（8899）+ 本机 Worker 没在跑就后台拉起，之后可在平台管理页增减节点
#   - 三个网页：顾客商城 / 商家后台 / 平台管理 各开一个标签页
#   - 公网访问：常驻隧道没在跑就后台开启，前台打印对外地址
#
# 可临时换位置/端口： DIFY_DIR=/别的/dify/docker PORT=8001 双击前先 export
cd "$(dirname "$0")" || exit 1

# 本机服务一律不走系统 HTTP 代理：开了 Clash 之类的全局代理时，
# 发往 localhost 的请求会被代理拦下并返回 502，容易误判成「Dify 挂了」。
export NO_PROXY="${NO_PROXY:+$NO_PROXY,}localhost,127.0.0.1,::1"
export no_proxy="$NO_PROXY"

PORT="${PORT:-8000}"
DIFY_DIR="${DIFY_DIR:-$HOME/dify/docker}"
DIFY_URL="${DIFY_URL:-http://localhost/}"
LOCAL="http://127.0.0.1:${PORT}"

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "❌ 未找到 python3，请先安装 Python 3"
  read -r -p "按回车键关闭…" _
  exit 1
fi

PID=""
cleanup() { [ -n "${PID}" ] && kill ${PID} 2>/dev/null; }
trap cleanup EXIT INT TERM

# ---------- 1. Docker ----------
if ! command -v docker >/dev/null 2>&1; then
  echo "❌ 未找到 docker，请先安装并启动 Docker Desktop"
  read -r -p "按回车键关闭…" _
  exit 1
fi

if ! docker info >/dev/null 2>&1; then
  echo "Docker 没在运行，正在启动 Docker Desktop…"
  open -a Docker >/dev/null 2>&1
  for _ in $(seq 1 60); do
    docker info >/dev/null 2>&1 && break
    sleep 2
  done
fi

if ! docker info >/dev/null 2>&1; then
  echo "❌ Docker 仍未就绪，请手动打开 Docker Desktop 后重试"
  read -r -p "按回车键关闭…" _
  exit 1
fi

# ---------- 2. Dify ----------
if [ ! -f "${DIFY_DIR}/docker-compose.yaml" ]; then
  echo "❌ 找不到 Dify 的 compose 文件：${DIFY_DIR}/docker-compose.yaml"
  echo "   如 Dify 装在别处，请先执行： export DIFY_DIR=/你的/dify/docker"
  read -r -p "按回车键关闭…" _
  exit 1
fi

echo "正在启动 Dify（${DIFY_DIR}）…"
if ! (cd "${DIFY_DIR}" && docker compose up -d); then
  echo "❌ Dify 启动失败，请到 ${DIFY_DIR} 手动执行 docker compose up -d 查看原因"
  read -r -p "按回车键关闭…" _
  exit 1
fi

echo -n "等待 Dify 就绪"
DIFY_OK=""
for _ in $(seq 1 90); do
  if [ "$(curl -s --noproxy '*' -o /dev/null -w '%{http_code}' -m 3 "${DIFY_URL}")" != "000" ]; then
    DIFY_OK="1"
    break
  fi
  echo -n "."
  sleep 2
done
echo ""
if [ -n "${DIFY_OK}" ]; then
  echo "✅ Dify 已就绪：${DIFY_URL}"
else
  echo "⚠️ Dify 还没响应，客服功能可能暂时不可用，可稍后再试。"
fi

# ---------- 3. MongoDB（聊天记录）----------
MONGO_NAME="testmall-mongo"
if docker inspect -f '{{.State.Running}}' "${MONGO_NAME}" 2>/dev/null | grep -q true; then
  echo "✅ MongoDB 已在运行"
else
  echo "正在启动 MongoDB（${MONGO_NAME}）…"
  if docker inspect "${MONGO_NAME}" >/dev/null 2>&1; then
    docker start "${MONGO_NAME}" >/dev/null
  else
    docker run -d --name "${MONGO_NAME}" -p 127.0.0.1:27017:27017 \
      -v testmall_mongo_data:/data/db --restart unless-stopped mongo:7 >/dev/null
  fi
  for _ in $(seq 1 30); do
    docker inspect -f '{{.State.Running}}' "${MONGO_NAME}" 2>/dev/null | grep -q true && break
    sleep 1
  done
fi

if docker inspect -f '{{.State.Running}}' "${MONGO_NAME}" 2>/dev/null | grep -q true; then
  echo "✅ MongoDB 已就绪（聊天记录 / NoSQL）"
else
  echo "⚠️ MongoDB 未就绪，聊天记录写不进去（只告警，不影响下单与客服）。"
fi

# ---------- 4. 后端 ----------
if curl -s --noproxy '*' -m 2 "${LOCAL}/api/health" >/dev/null 2>&1; then
  echo "✅ 后端已在运行（不在本窗口，关掉本窗口不影响它）"
else
  echo "正在启动后端（端口 ${PORT}）…"
  "$PY" -u main.py &
  PID=$!

  BACKEND_OK=""
  for _ in $(seq 1 30); do
    if curl -s --noproxy '*' -m 2 "${LOCAL}/api/health" >/dev/null 2>&1; then
      BACKEND_OK="1"
      break
    fi
    sleep 1
  done
  if [ -z "${BACKEND_OK}" ]; then
    echo "❌ 后端启动超时，请检查数据库（MySQL cs 库）是否可用，或手动执行：${PY} main.py"
    read -r -p "按回车键关闭…" _
    exit 1
  fi
  echo "✅ 后端已就绪"
fi

# ---------- 5. 集群（A 的种子服务 + 本机 Worker）----------
CLUSTER_HEALTH="http://127.0.0.1:8899/health"
CLUSTER_OK=""
check_cluster() { curl -s --noproxy '*' -m 2 "${CLUSTER_HEALTH}" >/dev/null 2>&1; }

if check_cluster; then
  echo "✅ 种子服务已在运行，正在核对本机 Worker 的地址与镜像…"
else
  echo "正在启动集群（种子服务 + A 本机 Worker）…"
fi
# 幂等：已在跑时只核对 Worker；换了 Wi-Fi / IP 变了会自动按新地址重建
( bash ./集群 up < /dev/null >> 集群日志.txt 2>&1 & ) || true
for _ in $(seq 1 30); do
  check_cluster && { CLUSTER_OK="1"; break; }
  sleep 2
done
if [ -n "${CLUSTER_OK}" ]; then
  echo "✅ 集群服务已就绪（http://127.0.0.1:8899/）"
else
  echo "⏳ 集群仍在后台启动（首次建镜像可能要几分钟），可稍后在平台管理 →「集群数据」查看。"
  echo "   随时执行： 集群 status"
fi

# ---------- 6. 公网访问（常驻隧道）----------
# 已经在跑就直接读地址；没跑则开启（Cloudflare 快速隧道，约 10–60 秒）
echo "正在检查公网通道…"
PUB_URL="$("$PY" 工具/公网服务.py start 2>/dev/null | tail -n 1)"
if [ -n "${PUB_URL}" ]; then
  echo "✅ 公网已发布：${PUB_URL}"
else
  echo "⚠️ 公网通道没开起来（原因见 公网日志.txt），稍后可双击 工具/公网访问.command 重试"
fi

# ---------- 6.5 压测网关（Node 3000 + 第二条隧道）----------
# 压测页必须和下单接口同源，否则浏览器读不到状态码、统计不出结果，
# 所以由网关托管 /load 并把 /api/v2/orders 转发给后端。
# 注意：上面那条隧道指向 8000（商城），是另一个域名，它下面没有 /load。
LOAD_LINK=""
GW_DIR="$(cd ../分布 2>/dev/null && pwd || true)"
if [ -n "${GW_DIR}" ] && [ -f "${GW_DIR}/server.js" ]; then
  echo "正在准备压测网关…"
  if ! lsof -nP -iTCP:3000 -sTCP:LISTEN >/dev/null 2>&1; then
    (cd "$GW_DIR" && nohup node server.js > /tmp/poc_gateway.log 2>&1 &)
    for _ in 1 2 3 4 5; do
      sleep 1
      lsof -nP -iTCP:3000 -sTCP:LISTEN >/dev/null 2>&1 && break
    done
  fi
  if lsof -nP -iTCP:3000 -sTCP:LISTEN >/dev/null 2>&1; then
    # 已有隧道就复用，别再起一个（否则每次都多留一个 cloudflared 进程）
    if ! pgrep -f "cloudflared tunnel.*127.0.0.1:3000" >/dev/null 2>&1; then
      (nohup cloudflared tunnel --no-autoupdate --protocol http2 \
        --url http://127.0.0.1:3000 > /tmp/poc_gw_tunnel.log 2>&1 &)
    fi
    GW_TUN=""
    for _ in $(seq 1 40); do
      GW_TUN=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' /tmp/poc_gw_tunnel.log 2>/dev/null | head -1)
      [ -n "${GW_TUN}" ] && break
      sleep 1
    done
    if [ -n "${GW_TUN}" ]; then
      bash 伙伴压测包/准备.sh "$GW_TUN" > /tmp/poc_prep.log 2>&1
      LOAD_LINK=$(head -n 1 伙伴压测包/压测链接.txt 2>/dev/null | tr -d '[:space:]')
    else
      echo "⚠️ 压测隧道没建起来（Cloudflare 限流时常见），看 /tmp/poc_gw_tunnel.log"
    fi
  else
    echo "⚠️ 压测网关没起来，看 /tmp/poc_gateway.log"
  fi
fi

# ---------- 7. 三个网页 ----------
open "${LOCAL}/" "${LOCAL}/merchant" "${LOCAL}/platform"

echo ""
echo "顾客商城： ${LOCAL}/"
echo "商家后台： ${LOCAL}/merchant"
echo "平台管理： ${LOCAL}/platform   （管理员 admin / 12345，内含「集群数据」页）"
echo "集群状态： http://127.0.0.1:8899/"
echo "Dify：     ${DIFY_URL}"
echo "公网访问： ${PUB_URL:-未开启（双击 工具/公网访问.command 可重试）}"
if [ -n "${LOAD_LINK}" ]; then
  echo "秒杀压测： ${LOAD_LINK}"
  echo "           ↑ 这条发给伙伴，浏览器打开就能压测（不是商城首页）"
  printf '%s' "${LOAD_LINK}" | pbcopy 2>/dev/null && echo "           （已复制到剪贴板）"
else
  echo "秒杀压测： 未生成，看 /tmp/poc_prep.log"
fi
echo ""

if [ -n "${PID}" ]; then
  echo "全部已启动，本窗口是后端进程，关闭本窗口即可停止后端（Dify 容器不受影响）。"
  wait ${PID}
else
  echo "全部已启动（后端由别的窗口负责）。"
fi