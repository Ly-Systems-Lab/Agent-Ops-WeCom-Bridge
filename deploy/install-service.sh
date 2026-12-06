#!/usr/bin/env bash
# Agent-Ops WeCom Bridge · systemd 安装脚本（Linux）
#
# 用法（在仓库根目录）：
#   sudo bash deploy/install-service.sh install      # 安装并启动
#   sudo bash deploy/install-service.sh status       # 看状态
#   sudo bash deploy/install-service.sh logs         # 看最近日志
#   sudo bash deploy/install-service.sh uninstall    # 停掉并删除 unit
#
# 只做一件事：把 app/bridge.py 变成一个常驻服务。
# 不改 .env、不动 data/、不动任何 Agent 配置。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE="agent-ops-bridge.service"
UNIT="/etc/systemd/system/$SERVICE"
TEMPLATE="$ROOT/deploy/$SERVICE.in"
ACTION="${1:-install}"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "需要 root：sudo bash deploy/install-service.sh $ACTION" >&2
    exit 1
fi

# sudo 下取真实用户；没走 sudo 就用当前用户
RUN_USER="${SUDO_USER:-$(id -un)}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
if [[ -z "$RUN_HOME" || ! -d "$RUN_HOME" ]]; then
    echo "取不到用户 $RUN_USER 的 HOME" >&2
    exit 1
fi

case "$ACTION" in
  install)
    if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
        echo "找不到 $ROOT/.venv/bin/python —— 先建 venv 并装依赖：" >&2
        echo "  cd $ROOT && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
        exit 1
    fi
    if [[ ! -f "$TEMPLATE" ]]; then
        echo "找不到模板 $TEMPLATE" >&2
        exit 1
    fi
    sed -e "s|__ROOT__|$ROOT|g" \
        -e "s|__USER__|$RUN_USER|g" \
        -e "s|__HOME__|$RUN_HOME|g" \
        "$TEMPLATE" > "$UNIT"
    chmod 644 "$UNIT"
    systemctl daemon-reload
    systemctl enable --now "$SERVICE"
    echo "已安装并启动：$SERVICE（用户 $RUN_USER，目录 $ROOT）"
    systemctl --no-pager --lines=20 status "$SERVICE" || true
    ;;
  status)
    systemctl is-enabled "$SERVICE" || true
    systemctl --no-pager --lines=40 status "$SERVICE" || true
    ;;
  logs)
    journalctl -u "$SERVICE" -n 200 --no-pager
    ;;
  uninstall)
    systemctl disable --now "$SERVICE" || true
    rm -f "$UNIT"
    systemctl daemon-reload
    echo "已卸载 $SERVICE（.env / data/ 未动）"
    ;;
  *)
    echo "用法：sudo bash deploy/install-service.sh {install|status|logs|uninstall}" >&2
    exit 2
    ;;
esac
