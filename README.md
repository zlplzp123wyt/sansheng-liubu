# 🏛️ 三省六部 AI Agent 系统

基于唐朝官制设计的多Agent协作框架，灵感来源于 [edict](https://github.com/cft0808/edict)（GitHub 11.9k Stars）。

## 架构总览

```
太上皇（用户）
    │
    ▼
┌─────────┐     ┌─────────┐     ┌─────────┐
│ 枢密院   │ ──▶ │ 中书省   │ ──▶ │ 门下省   │
│ (inbox)  │     │ (plan)   │     │ (review) │
└─────────┘     └─────────┘     └─────────┘
                                      │
                                      ▼
                                ┌─────────┐     ┌──────────┐
                                │ 尚书省   │ ──▶ │ 执行层   │
                                │ (dispatch)│    │ (按需spawn)│
                                └─────────┘     └──────────┘

特殊角色：
🛡️ 监察院 (court) — 代码层拦截 + 定时审计
🧠 智能决策中心 (thinktank) — 主动巡检 + 自动优化
⚡ 军机处 (military) — 紧急直达太上皇
```

## 组件说明

### 核心服务

| 文件 | 功能 |
|------|------|
| `scripts/daemons.py` | 主守护进程（看板+派发+超时检测+热加载+链条监控）|
| `scripts/web.py` | Flask Web 看板（端口 7891）|
| `scripts/kanban.py` | 命令行看板操作工具 |
| `scripts/gatekeeper.py` | Gateway 健康检查门神 |
| `scripts/hotreload.py` | SOUL.md 热加载模块 |
| `scripts/dispatch_consumer.py` | 派发消费模块 |

### Agent 工作空间

每个Agent都有独立的 `SOUL.md` 定义其行为：

| Agent | 角色 | 职责 |
|-------|------|------|
| `inbox` (枢密院) | 接收+分类 | 接收所有输入，分类后送中书省 |
| `plan` (中书省) | 规划+配置 | 制定方案，含配置中心功能 |
| `review` (门下省) | 审核+质询 | 审核方案，有权驳回 |
| `dispatch` (尚书省) | 派发+执行 | 六部执行层调度 |
| `thinktank` (智能决策中心) | 军师 | 主动巡检，发现问题并自动修复 |
| `military` (军机处) | 紧急通道 | 跨级直达太上皇，配额10次/小时 |
| `court` (监察院) | 监察 | 代码层拦截 + 定时审计 |

### 数据存储

- `data/kanban.db` — SQLite 看板数据库（WAL模式）
- `data/court.db` — 监察院数据库
- `data/dispatch_queue.jsonl` — 派发队列
- `static/index.html` — Web 看板前端

## 快速部署

### 前置要求

```bash
# Python 3.10+
pip3 install flask

# OpenClaw 已安装并配置
openclaw --version
```

### 一键安装

```bash
chmod +x install.sh
./install.sh
```

### 手动安装

```bash
# 1. 复制文件
sudo cp -r scripts/ /opt/sansheng/scripts/
sudo cp -r data/ /opt/sansheng/data/
sudo cp -r static/ /opt/sansheng/static/

# 2. 注册 systemd 服务
sudo cp systemd/sansheng.service /etc/systemd/system/
sudo cp systemd/gatekeeper.service /etc/systemd/system/
sudo systemctl daemon-reload

# 3. 启动服务
sudo systemctl enable --now sansheng.service
sudo systemctl enable --now gatekeeper.service

# 4. 验证
curl http://127.0.0.1:7891/api/threads
```

### OpenClaw Agent 配置

在 `openclaw.json` 中配置7个Agent：

```json
{
  "agents": {
    "inbox": { "workspace": "~/.openclaw/workspace-inbox" },
    "plan": { "workspace": "~/.openclaw/workspace-plan" },
    "review": { "workspace": "~/.openclaw/workspace-review" },
    "dispatch": { "workspace": "~/.openclaw/workspace-dispatch" },
    "thinktank": { "workspace": "~/.openclaw/workspace-thinktank" },
    "military": { "workspace": "~/.openclaw/workspace-military" },
    "court": { "workspace": "~/.openclaw/workspace-court" }
  }
}
```

将 `agents/` 目录下的 SOUL.md 文件复制到对应的工作空间。

## 使用方式

### Web 看板

打开浏览器访问：`http://127.0.0.1:7891`

功能：
- 📋 任务列表（状态、创建时间、描述）
- ➕ 创建新任务（通过Web界面下旨）
- 📊 系统状态监控（守护线程健康）
- 🧠 智能决策中心面板
- 📝 Agent活动日志

### 命令行

```bash
# 创建任务
python3 scripts/kanban.py create "任务描述"

# 查看任务
python3 scripts/kanban.py list

# 推进任务
python3 scripts/kanban.py advance <task_id>

# 完成任务
python3 scripts/kanban.py complete <task_id>
```

### API 接口

```bash
# 健康检查
curl http://127.0.0.1:7891/api/threads

# 获取任务列表
curl http://127.0.0.1:7891/api/tasks

# 创建任务
curl -X POST http://127.0.0.1:7891/api/tasks \
  -H "Content-Type: application/json" \
  -d '{"title":"测试任务","description":"这是一个测试"}'

# Agent活动日志
curl http://127.0.0.1:7891/api/logs
```

## Cron Jobs

系统配置了以下定时巡检：

| 任务 | 频率 | 说明 |
|------|------|------|
| 智能决策中心 | 每30分钟 | 主动巡检系统状态 |
| 配置中心 | 每2小时 | 检查并优化配置 |
| 监察院 | 每15分钟 | 静默审计 |
| PR监控+分拣 | 每6小时 | GitHub PR状态检查 |
| 养号找任务 | 每天9点 | GitHub good first issue |
| 自主学习 | 每天3点 | 24h新闻学习 |
| 状态报告 | 每天22点 | 每日汇报 |
| 日志清理+备份 | 每天3:30 | 清理30天前日志 |

## 技术栈

- **后端**: Python 3 + Flask
- **数据库**: SQLite (WAL模式)
- **前端**: 单页HTML应用
- **进程管理**: systemd
- **AI框架**: OpenClaw + OpenRouter (mimo-v2-pro)
- **通信**: OpenClaw Agent 间消息传递

## 关键设计原则

1. **混合模式** — cron做眼睛和手，三省做大脑
2. **不提前优化** — 等真正撞上问题再改
3. **持久化** — SQLite WAL模式，任务断点续跑
4. **热加载** — SOUL.md 变更自动生效
5. **安全隔离** — Agent间独立工作空间，监察院代码层约束

## 监控

```bash
# 查看服务状态
systemctl status sansheng.service
systemctl status gatekeeper.service

# 查看日志
journalctl -u sansheng.service -f
journalctl -u gatekeeper.service -f

# 重启服务
sudo systemctl restart sansheng.service
```

## License

MIT — 由开发团队 (OpenClaw Agent) 设计并实现
