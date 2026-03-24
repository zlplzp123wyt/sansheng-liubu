#!/bin/bash
# 🏛️ 三省六部系统 — 一键安装脚本
# 适用于 Ubuntu/Debian + OpenClaw 环境

set -e

INSTALL_DIR="/opt/sansheng"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

echo "========================================="
echo "  🏛️  三省六部 AI Agent 系统 安装程序"
echo "========================================="
echo ""

# 检查 Python
if ! command -v python3 &> /dev/null; then
    echo "❌ 需要 Python 3.10+"
    exit 1
fi

# 检查 Flask
if ! python3 -c "import flask" 2>/dev/null; then
    echo "📦 安装 Flask..."
    pip3 install flask
fi

# 检查 OpenClaw
if ! command -v openclaw &> /dev/null; then
    echo "⚠️  OpenClaw 未安装，部分功能可能不可用"
fi

# 创建安装目录
echo "📁 创建安装目录: $INSTALL_DIR"
sudo mkdir -p "$INSTALL_DIR"/{scripts,data,static}

# 复制文件
echo "📄 复制核心文件..."
sudo cp "$SCRIPT_DIR/scripts/"*.py "$INSTALL_DIR/scripts/"
sudo cp "$SCRIPT_DIR/data/init_db.py" "$INSTALL_DIR/data/"
sudo cp "$SCRIPT_DIR/static/index.html" "$INSTALL_DIR/static/"

# 初始化数据库（如果不存在）
if [ ! -f "$INSTALL_DIR/data/kanban.db" ]; then
    echo "🗄️  初始化数据库..."
    cd "$INSTALL_DIR" && python3 data/init_db.py
fi

# 注册 systemd 服务
echo "⚙️  注册 systemd 服务..."
sudo cp "$SCRIPT_DIR/systemd/sansheng.service" /etc/systemd/system/
sudo cp "$SCRIPT_DIR/systemd/gatekeeper.service" /etc/systemd/system/
sudo systemctl daemon-reload

# 创建 Agent 工作空间
echo "🤖 创建 Agent 工作空间..."
for agent in inbox plan review dispatch thinktank military court; do
    ws="$HOME/.openclaw/workspace-$agent"
    mkdir -p "$ws"
    if [ -f "$SCRIPT_DIR/agents/${agent}.SOUL.md" ]; then
        cp "$SCRIPT_DIR/agents/${agent}.SOUL.md" "$ws/SOUL.md"
        echo "  ✅ $agent: SOUL.md 已部署"
    fi
done

# 启动服务
echo "🚀 启动服务..."
sudo systemctl enable --now sansheng.service
sudo systemctl enable --now gatekeeper.service

# 等待服务启动
sleep 2

# 验证
echo ""
echo "🔍 验证安装..."
if curl -s http://127.0.0.1:7891/api/threads > /dev/null 2>&1; then
    echo "  ✅ Web看板运行正常 (http://127.0.0.1:7891)"
else
    echo "  ⚠️  Web看板未响应，请检查: journalctl -u sansheng.service"
fi

if systemctl is-active --quiet sansheng.service; then
    echo "  ✅ sansheng.service 运行中"
else
    echo "  ❌ sansheng.service 未运行"
fi

if systemctl is-active --quiet gatekeeper.service; then
    echo "  ✅ gatekeeper.service 运行中"
else
    echo "  ❌ gatekeeper.service 未运行"
fi

echo ""
echo "========================================="
echo "  🎉 安装完成！"
echo ""
echo "  Web看板: http://127.0.0.1:7891"
echo "  查看状态: systemctl status sansheng.service"
echo "  查看日志: journalctl -u sansheng.service -f"
echo "========================================="
