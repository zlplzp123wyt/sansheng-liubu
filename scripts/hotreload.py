#!/usr/bin/env python3
"""
三省六部 · 热加载守护进程
- 监控 openclaw.json 的 agents.list 变化 → 自动重启 Gateway
- 监控 Agent workspace 的 SOUL.md 变化 → 自动重启 Gateway
- 防抖：5秒内多次变化只触发一次重启

启动: python3 hotreload.py
"""
import json
import os
import sys
import time
import hashlib
import subprocess
import logging
import signal
from pathlib import Path

logging.basicConfig(level=logging.INFO, format='%(asctime)s [热加载] %(message)s', datefmt='%H:%M:%S')
log = logging.getLogger('热加载')

OPENCLAW_JSON = os.path.expanduser('~/.openclaw/openclaw.json')
OPENCLAW_HOME = os.path.expanduser('~/.openclaw')
OPENCLAW_BIN = os.path.expanduser('~/.nvm/versions/node/v24.14.0/bin/openclaw')
WATCH_INTERVAL = 3          # 检查间隔（秒）
DEBOUNCE_SEC = 30           # 防抖时间（秒）—— 改多个文件时只重启一次

# 状态跟踪
last_agents_hash = ''
last_soul_hashes = {}
pending_restart_at = None
restart_reason = ''

def file_hash(path):
    """计算文件内容的 MD5"""
    try:
        with open(path) as f:
            return hashlib.md5(f.read().encode()).hexdigest()
    except:
        return ''

def get_agents_hash():
    """提取 openclaw.json 中 agents.list 的 hash"""
    try:
        with open(OPENCLAW_JSON) as f:
            cfg = json.load(f)
        agents = cfg.get('agents', {}).get('list', [])
        stable = [(a.get('id', ''), a.get('workspace', '')) for a in agents]
        stable.sort()
        return hashlib.md5(json.dumps(stable).encode()).hexdigest()
    except Exception as e:
        log.error(f'读取配置失败: {e}')
        return ''

def find_soul_files():
    """找到所有 workspace 中的 SOUL.md"""
    souls = {}
    for item in os.listdir(OPENCLAW_HOME):
        if item.startswith('workspace-'):
            soul_path = os.path.join(OPENCLAW_HOME, item, 'SOUL.md')
            if os.path.exists(soul_path):
                agent_id = item.replace('workspace-', '')
                souls[agent_id] = soul_path
    main_soul = os.path.join(OPENCLAW_HOME, 'workspace', 'SOUL.md')
    if os.path.exists(main_soul):
        souls['main'] = main_soul
    return souls

def trigger_restart(reason):
    """触发 Gateway 重启"""
    global pending_restart_at, restart_reason
    target = time.time() + DEBOUNCE_SEC
    pending_restart_at = target
    restart_reason = reason
    log.info(f'⏳ 检测到变化: {reason}，{DEBOUNCE_SEC}秒后重启...')

def find_gateway_pids():
    """找 Gateway 进程 PID"""
    try:
        # 精确匹配 openclaw-gateway 进程
        result = subprocess.run(
            ['pgrep', '-f', 'openclaw-gateway'],
            capture_output=True, text=True, timeout=5
        )
        pids = [int(p.strip()) for p in result.stdout.strip().split('\n') if p.strip()]
        return pids
    except:
        return []

def do_restart(reason):
    """执行 Gateway 重启（SIGUSR1 信号）"""
    log.info(f'🔄 正在重启 Gateway（原因: {reason}）...')
    
    pids = find_gateway_pids()
    if not pids:
        log.warning('⚠️ 未找到 Gateway 进程')
        return
    
    sent = 0
    for pid in pids:
        try:
            os.kill(pid, signal.SIGUSR1)
            log.info(f'✅ SIGUSR1 → PID {pid}')
            sent += 1
        except ProcessLookupError:
            continue
        except PermissionError:
            log.warning(f'⚠️ 无权发送信号到 PID {pid}')
    
    if sent > 0:
        log.info(f'✅ 已向 {sent} 个进程发送重启信号')
    else:
        log.warning('⚠️ 未能发送任何重启信号')

def init():
    """初始化 hash 状态"""
    global last_agents_hash, last_soul_hashes
    last_agents_hash = get_agents_hash()
    log.info(f'初始 agents hash: {last_agents_hash[:12]}...')
    souls = find_soul_files()
    for agent_id, path in souls.items():
        last_soul_hashes[agent_id] = file_hash(path)
    log.info(f'监控 {len(souls)} 个 SOUL.md: {", ".join(souls.keys())}')

def watch():
    """主监控循环"""
    global last_agents_hash, last_soul_hashes, pending_restart_at, restart_reason
    
    init()
    log.info(f'👀 热加载守护已启动 (间隔{WATCH_INTERVAL}秒, 防抖{DEBOUNCE_SEC}秒)')
    
    while True:
        try:
            now = time.time()
            
            # 处理待执行的重启
            if pending_restart_at and now >= pending_restart_at:
                do_restart(restart_reason)
                pending_restart_at = None
                restart_reason = ''
                time.sleep(3)
                init()
            
            # 检查 agents.list 变化
            agents_hash = get_agents_hash()
            if agents_hash and agents_hash != last_agents_hash:
                log.info(f'📋 agents.list 变化: {last_agents_hash[:8]} → {agents_hash[:8]}')
                last_agents_hash = agents_hash
                trigger_restart('agents.list 变化')
            
            # 检查 SOUL.md 变化
            souls = find_soul_files()
            for agent_id, path in souls.items():
                h = file_hash(path)
                old_h = last_soul_hashes.get(agent_id, '')
                if h and h != old_h:
                    log.info(f'📝 SOUL.md 变化: {agent_id}')
                    last_soul_hashes[agent_id] = h
                    trigger_restart(f'{agent_id}/SOUL.md 变化')
            
            # 检测新 Agent workspace
            for agent_id in souls:
                if agent_id not in last_soul_hashes:
                    log.info(f'🆕 新 Agent workspace: {agent_id}')
                    last_soul_hashes[agent_id] = file_hash(souls[agent_id])
                    trigger_restart(f'新 Agent workspace: {agent_id}')
            
            # 清理已删除的 workspace
            gone = set(last_soul_hashes.keys()) - set(souls.keys())
            for agent_id in gone:
                log.info(f'🗑️ Agent workspace 已删除: {agent_id}')
                del last_soul_hashes[agent_id]
                trigger_restart(f'Agent workspace 删除: {agent_id}')
            
        except Exception as e:
            log.error(f'监控异常: {e}')
        
        time.sleep(WATCH_INTERVAL)

if __name__ == '__main__':
    watch()
