#!/bin/bash
# 测试商城公网访问（兼容旧入口）
#
#   - 把本机 8000 端口（顾客商城）通过隧道发布到公网
#   - 外网只能打开顾客商城；商户后台 / 平台管理 / 商户接口仍只限本机
#   - 隧道是常驻服务：关掉这个窗口不会断，掉线会自动重连
#   - 要真正停掉：.venv/bin/python 工具/公网服务.py stop
#
# 想要固定网址，改用 Tailscale Funnel：
#   1. 打开 https://login.tailscale.com/f/funnel 把开关打开（一次性）
#   2. .venv/bin/python 工具/公网服务.py stop
#      .venv/bin/python 工具/公网服务.py start --provider funnel
cd "$(dirname "$0")/.." || exit 1

if [ -x ".venv/bin/python" ]; then
  PY=".venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PY="$(command -v python3)"
else
  echo "❌ 未找到 python3，请先安装 Python 3"
  read -r -p "按回车键关闭…" _
  exit 1
fi

echo "正在检查公网通道…"
URL="$("${PY}" 工具/公网服务.py start 2>/dev/null | tail -n 1)"

if [ -z "${URL}" ]; then
  echo "❌ 没拿到公网地址，最近日志："
  tail -n 15 公网日志.txt 2>/dev/null
  read -r -p "按回车键关闭…" _
  exit 1
fi

echo ""
echo "======================================================"
echo " 公网地址（发给别人即可打开顾客商城）："
echo "   ${URL}/"
echo "======================================================"
echo ""
echo " 商户后台 / 平台管理：仅本机访问  http://127.0.0.1:8000/merchant  ｜  /platform"
echo " 关掉本窗口不会断开公网；要停掉公网访问请执行："
echo "   ${PY} 工具/公网服务.py stop"
echo ""
read -r -p "按回车键关闭本窗口…" _
